"""Local, structured household facts. The store never accepts executable poses."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from urllib.parse import quote

from .contracts import ErrorCode, Outcome, StateConsistency
from .planning_domain import MOCK_OBJECTS
from .runtime import TaskReport
from .safety import MOCK_POLICY, SafetyPolicy, require
from .schema import parse_timestamp, utc_now as utc_time, utc_stamp, validate_shape

SCHEMA_VERSION = 1
PREFERENCES = MappingProxyType({
    "speech_tone": frozenset({"neutral", "friendly", "gentle"}),
    "reply_length": frozenset({"brief", "standard"}),
})


class Kind(StrEnum):
    PLACE = "place"
    LOCATION = "location"
    PREFERENCE = "preference"


class Source(StrEnum):
    MAP = "map_config"
    USER = "user_statement"
    SENSOR = "sensor_observation"
    TASK = "verified_task"


class Visibility(StrEnum):
    LOCAL = "local"
    PLANNER = "planner"


def _stamp(value: datetime | str) -> str:
    if isinstance(value, str):
        validate_shape("Timestamp", value)
        value = parse_timestamp(value)
    require(isinstance(value, datetime) and value.utcoffset() == timedelta(0),
            ErrorCode.INVALID_ARGUMENT, "memory requires a UTC timestamp")
    return utc_stamp(value)


@dataclass(frozen=True)
class Retention:
    location_days: int = 30
    place_days: int = 365
    preference_days: int = 180

    def __post_init__(self):
        require(all(type(days) is int and 1 <= days <= 3650 for days in asdict(self).values()),
                ErrorCode.INVALID_ARGUMENT, "invalid memory retention")

    def age(self, kind: Kind) -> timedelta:
        return timedelta(days=getattr(self, f"{kind.value}_days"))


@dataclass(frozen=True)
class FactInput:
    kind: Kind
    subject: str
    source: Source
    observed_at: str
    confidence: float = 1.0
    zone: str | None = None
    surface: str | None = None
    value: str | None = None
    visibility: Visibility = Visibility.LOCAL
    valid_until: str | None = None


@dataclass(frozen=True)
class Fact:
    id: int
    kind: str
    subject: str
    source: str
    observed_at: str
    confidence: float
    zone: str | None
    surface: str | None
    value: str | None
    visibility: str
    valid_until: str
    updated_at: str
    version: int
    invalidated_at: str | None
    source_ref: str | None
    evidence_at: str | None


_FIELDS = tuple(Fact.__dataclass_fields__)
_COLUMNS = ", ".join(_FIELDS)
_INPUT_FIELDS = tuple(FactInput.__dataclass_fields__)


class MemoryStore:
    """A database per Mock household. Connections and transactions are operation-scoped."""

    def __init__(self, path: Path, *, clock: Callable[[], datetime] = utc_time,
                 retention: Retention = Retention(), policy: SafetyPolicy = MOCK_POLICY,
                 object_ids: frozenset[str] = frozenset(item.reference for item in MOCK_OBJECTS)):
        self.path = Path(path).resolve()
        self.clock, self.retention, self.policy = clock, retention, policy
        self.object_ids = frozenset(object_ids)
        for object_id in self.object_ids:
            validate_shape("Identifier", object_id)
        with self._database() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                sql = Path(__file__).with_name("memory_schema.sql").read_text(encoding="utf-8")
                # Execute each migration statement in the already locked transaction.
                for statement in sql.split(";"):
                    if statement.strip():
                        db.execute(statement)
            elif version != SCHEMA_VERSION:
                require(False, ErrorCode.INVALID_ARGUMENT, f"unsupported memory schema version {version}")

    @contextmanager
    def _database(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=0.25, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _check(self, data: FactInput, now: str, *, consent: bool = False, verified: bool = False) -> dict:
        require(isinstance(data.kind, Kind) and isinstance(data.source, Source)
                and isinstance(data.visibility, Visibility), ErrorCode.INVALID_ARGUMENT, "invalid memory type")
        validate_shape("Identifier", data.subject)
        require(type(data.confidence) in (int, float) and 0 <= data.confidence <= 1,
                ErrorCode.INVALID_ARGUMENT, "invalid memory confidence")
        out = asdict(data)
        observed = _stamp(data.observed_at)
        require(observed <= now, ErrorCode.STALE_STATE, "future memory observation")
        limit = _stamp(parse_timestamp(observed) + self.retention.age(data.kind))
        expires = limit if data.valid_until is None else _stamp(data.valid_until)
        require(observed < expires <= limit, ErrorCode.INVALID_ARGUMENT, "memory expiry is outside retention")
        out.update(observed_at=observed, valid_until=expires, updated_at=now)
        require(data.source != Source.TASK or verified, ErrorCode.FORBIDDEN, "verified task proof is required")
        if data.kind == Kind.PLACE:
            zone = self.policy.surface_zones.get(data.subject, data.subject)
            require(data.source == Source.MAP and zone == data.zone and zone in self.policy.zones
                    and data.surface is None, ErrorCode.INVALID_ARGUMENT, "invalid semantic place mapping")
            validate_shape("Identifier", data.value)
        elif data.kind == Kind.LOCATION:
            require(data.subject in self.object_ids, ErrorCode.OBJECT_NOT_ALLOWED, "unknown memory object")
            require(data.source != Source.MAP and data.value is None
                    and type(data.zone) is str and data.zone in self.policy.zones
                    and (data.surface is None or (type(data.surface) is str
                                                  and self.policy.surface_zones.get(data.surface) == data.zone)),
                    ErrorCode.INVALID_ARGUMENT, "invalid historical location")
        else:
            require(consent is True, ErrorCode.FORBIDDEN, "explicit consent is required")
            require(data.source == Source.USER and data.visibility == Visibility.LOCAL and data.zone is None
                    and data.surface is None and type(data.value) is str and data.value in PREFERENCES.get(data.subject, ()),
                    ErrorCode.INVALID_ARGUMENT, "only allowlisted non-sensitive preferences may be retained")
        return out

    def put(self, data: FactInput, *, consent: bool = False, expected_version: int | None = None) -> Fact:
        """Write a new fact or replace a place/preference using its current version."""
        row = self._check(data, _stamp(self.clock()), consent=consent)
        with self._database() as db:
            return self._write(db, row, expected_version=expected_version)

    def _write(self, db: sqlite3.Connection, row: dict, *, expected_version: int | None = None) -> Fact:
        key = [row["kind"], row["subject"]]
        if row["source"] == Source.TASK:
            key += [row["source"], row["source_ref"]]
        elif row["kind"] == Kind.LOCATION:
            key += [row["source"], row["observed_at"], row["zone"], row["surface"]]
        row["dedupe_key"] = json.dumps(key, separators=(",", ":"), ensure_ascii=True)
        old = db.execute(f"SELECT {_COLUMNS} FROM memory_fact WHERE dedupe_key = ?", (row["dedupe_key"],)).fetchone()
        if old is not None:
            if row["kind"] == Kind.LOCATION or (
                old["invalidated_at"] is None and all(old[key] == row[key] for key in _INPUT_FIELDS)
            ):
                return Fact(**old)
            self._version(old, expected_version)
            require(row["observed_at"] >= old["observed_at"], ErrorCode.STALE_STATE, "older memory update")
            return self._replace(db, old, dict(row, invalidated_at=None), "updated")
        require(expected_version is None, ErrorCode.STATE_CONFLICT, "memory fact no longer exists")
        cursor = db.execute(f"INSERT INTO memory_fact ({', '.join(row)}, version) "
                            f"VALUES ({', '.join('?' for _ in row)}, 1)", tuple(row.values()))
        return self._revision(db, cursor.lastrowid, "created")

    @staticmethod
    def _version(old: sqlite3.Row, expected: int | None) -> None:
        require(type(expected) is int and old["version"] == expected, ErrorCode.STATE_CONFLICT,
                "memory changed since it was read")

    def _replace(self, db: sqlite3.Connection, old: sqlite3.Row, row: dict, operation: str) -> Fact:
        db.execute(f"UPDATE memory_fact SET {', '.join(f'{key} = ?' for key in row)}, version = version + 1 "
                   "WHERE id = ?", (*row.values(), old["id"]))
        return self._revision(db, old["id"], operation)

    @staticmethod
    def _revision(db: sqlite3.Connection, fact_id: int, operation: str) -> Fact:
        row = db.execute(f"SELECT {_COLUMNS} FROM memory_fact WHERE id = ?", (fact_id,)).fetchone()
        db.execute("INSERT INTO memory_revision VALUES (?, ?, ?, ?, ?, ?)", (
            fact_id, row["version"], operation, row["source"], row["source_ref"], row["updated_at"],
        ))
        return Fact(**row)

    @staticmethod
    def _by_id(db: sqlite3.Connection, fact_id: int) -> sqlite3.Row:
        row = db.execute(f"SELECT {_COLUMNS} FROM memory_fact WHERE id = ?", (fact_id,)).fetchone()
        require(row is not None, ErrorCode.NOT_FOUND, "memory fact does not exist")
        return row

    def correct_location(self, fact_id: int, expected_version: int, *, zone: str, surface: str | None = None,
                         confidence: float = 1.0) -> Fact:
        """Replace a wrong location with an explicit user statement, keeping revision provenance."""
        now = _stamp(self.clock())
        with self._database() as db:
            old = self._by_id(db, fact_id)
            self._version(old, expected_version)
            require(old["kind"] == Kind.LOCATION, ErrorCode.INVALID_ARGUMENT, "location fact expected")
            corrected = self._check(FactInput(Kind.LOCATION, old["subject"], Source.USER, now, confidence,
                                              zone, surface, visibility=Visibility(old["visibility"])), now)
            return self._replace(db, old, dict(corrected, source_ref=None, evidence_at=None, invalidated_at=None),
                                 "corrected")

    def invalidate(self, fact_id: int, expected_version: int) -> Fact:
        now = _stamp(self.clock())
        with self._database() as db:
            old = self._by_id(db, fact_id)
            self._version(old, expected_version)
            if old["invalidated_at"] is not None:
                return Fact(**old)
            return self._replace(db, old, {"invalidated_at": now, "updated_at": now}, "invalidated")

    def query(self, kind: Kind | None = None, subject: str | None = None, *, planner_only: bool = False,
              include_inactive: bool = False, limit: int = 100) -> tuple[Fact, ...]:
        require(type(limit) is int and 1 <= limit <= 1000, ErrorCode.INVALID_ARGUMENT, "invalid memory query limit")
        filters, args = [], []
        if kind is not None:
            filters.append("kind = ?")
            args.append(kind)
        if subject is not None:
            filters.append("subject = ?")
            args.append(subject)
        if not include_inactive:
            filters.extend(("invalidated_at IS NULL", "valid_until > ?", "observed_at <= ?"))
            now = _stamp(self.clock())
            args.extend((now, now))
        if planner_only:
            filters.append("visibility = 'planner'")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self._database(write=False) as db:
            rows = db.execute(f"SELECT {_COLUMNS} FROM memory_fact{where} "
                              "ORDER BY observed_at DESC, id DESC LIMIT ?", (*args, limit))
            return tuple(Fact(**row) for row in rows)

    def delete(self, fact_id: int) -> bool:
        """Erase the fact and its revisions. Intentional repeated deletion is harmless."""
        with self._database() as db:
            return db.execute("DELETE FROM memory_fact WHERE id = ?", (fact_id,)).rowcount == 1

    def purge_expired(self) -> int:
        with self._database() as db:
            return db.execute("DELETE FROM memory_fact WHERE valid_until <= ?", (_stamp(self.clock()),)).rowcount

    def export(self) -> dict:
        with self._database(write=False) as db:
            return {
                "schema_version": SCHEMA_VERSION,
                "facts": [dict(row) for row in db.execute(f"SELECT {_COLUMNS} FROM memory_fact ORDER BY id")],
                "revisions": [dict(row) for row in db.execute("SELECT * FROM memory_revision ORDER BY fact_id, version")],
            }

    def record_verified_task(self, report: TaskReport) -> tuple[Fact, ...]:
        if (report.status != Outcome.COMPLETED or report.error_code != ErrorCode.OK or report.manual_review
                or report.state_consistency != StateConsistency.CONSISTENT or not report.placements):
            return ()
        validate_shape("Identifier", report.task_id)
        now = _stamp(self.clock())
        with self._database() as db:
            written = []
            for position in report.placements:
                require(position.step_id in report.verified_steps, ErrorCode.STATE_CONFLICT,
                        "placement is missing from verified task steps")
                validate_shape("Identifier", position.step_id)
                source_ref = f"{quote(report.task_id, safe='')}/{quote(position.step_id, safe='')}"
                # The task was observed locally now. Retain the independent backend clock separately.
                row = self._check(FactInput(Kind.LOCATION, position.object_id, Source.TASK, now, 1.0,
                                            position.zone, position.surface, visibility=Visibility.PLANNER),
                                  now, verified=True)
                row.update(source_ref=source_ref, evidence_at=_stamp(position.observed_at))
                written.append(self._write(db, row))
            return tuple(written)
