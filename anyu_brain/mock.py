"""In-memory home and skill backend. All timestamps and state changes are simulated."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from threading import Lock

from .contracts import ContractError, ErrorCode, ObjectObservation, Outcome, Pose3D, RobotState, SkillResult
from .mock_scenarios import SCENARIOS, Fault
from .registry import build_default_registry
from .safety import MOCK_POLICY, SkillAccess, ValidationContext, require
from .schema import SKILL_SPECS, parse_timestamp


_START = datetime(2026, 11, 29, 6, tzinfo=timezone.utc)
_DURATION_MS = 100
_ALL_SKILLS = frozenset(SKILL_SPECS)
_ZONE_POSITIONS = {"charging_area": (0, 0, 0), "living_room": (2, 1, 0), "study": (4, 1, 0)}
_OBJECT_NAMES = {"toy-1": "玩具", "toy-2": "toy"}
_OBJECT_POSITIONS = {"toy-1": (0.45, 0.1, 0.25), "toy-2": (0.45, -0.1, 0.25)}
_STATE_FAULTS = frozenset({Fault.CAMERA_OFFLINE, Fault.STALE_STATE, Fault.LOW_BATTERY, Fault.ESTOP})


@dataclass(frozen=True)
class _Home:
    surfaces: dict[str, str]
    now: datetime = _START
    observed_at: datetime = _START
    zone: str = "charging_area"
    battery: int = 72
    camera_online: bool = True
    holding: str | None = None
    estop: bool = False
    cancelled: bool = False
    pending_manual_review: bool = False
    state_frozen: bool = False
    observation: ObjectObservation | None = None


@dataclass(frozen=True)
class _Attempt:
    home: _Home
    status: Outcome
    code: ErrorCode
    data: dict[str, object] | None = None
    message: str = ""


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _pose(frame: str, position: tuple[float, float, float], now: datetime) -> Pose3D:
    x, y, z = position
    return {"frame_id": frame, "unit": "m", "x": x, "y": y, "z": z, "observed_at": _timestamp(now)}


def _robot(home: _Home) -> RobotState:
    return {
        "battery": home.battery, "zone": home.zone, "holding": home.holding,
        "gripper": "holding" if home.holding is not None else "empty",
        "estop": home.estop, "online": True, "camera_online": home.camera_online,
        "observed_at": _timestamp(home.observed_at),
        "state_consistency": "unknown" if home.pending_manual_review else "consistent",
    }


def _apply_state_fault(home: _Home, fault: Fault) -> _Home:
    if fault == Fault.STALE_STATE:
        old_sample = home.now - MOCK_POLICY.state_max_age - timedelta(milliseconds=1)
        return replace(home, observed_at=old_sample, state_frozen=True, observation=None)
    changes = {
        Fault.ESTOP: {"estop": True},
        Fault.LOW_BATTERY: {"battery": 10},
        Fault.CAMERA_OFFLINE: {"camera_online": False},
    }
    return replace(home, **changes[fault], observation=None)


def _rejected(home: _Home, error: ContractError) -> _Attempt:
    return _Attempt(home, Outcome.REJECTED, error.error_code, message=str(error))


def _find(home: _Home, name: str, fault: Fault | None) -> _Attempt:
    object_id = next((
        item for item, surface in sorted(home.surfaces.items())
        if MOCK_POLICY.surface_zones[surface] == home.zone and _OBJECT_NAMES[item] == name
    ), None)
    if object_id is None or fault in {Fault.NOT_FOUND, Fault.LOW_CONFIDENCE}:
        low_confidence = object_id is not None and fault == Fault.LOW_CONFIDENCE
        return _Attempt(
            replace(home, observation=None), Outcome.FAILED,
            ErrorCode.LOW_CONFIDENCE if low_confidence else ErrorCode.NOT_FOUND,
            {"found": False, "object_id": None, "pose_3d": None,
             "confidence": 0.4 if low_confidence else None},
        )
    observation = ObjectObservation(
        object_id=object_id, object_name=name, zone=home.zone, confidence=0.95,
        pose_3d=_pose("base_link", _OBJECT_POSITIONS[object_id], home.now),
    )
    return _Attempt(replace(home, observation=observation), Outcome.COMPLETED, ErrorCode.OK, {
        "found": True, "object_id": object_id, "pose_3d": observation["pose_3d"],
        "confidence": observation["confidence"],
    })


def _pick(home: _Home, object_id: str, fault: Fault | None) -> _Attempt:
    surface = home.surfaces.get(object_id)
    if surface is None or MOCK_POLICY.surface_zones[surface] != home.zone:
        return _Attempt(replace(home, observation=None), Outcome.FAILED,
                        ErrorCode.UNREACHABLE, {"grasped": False})
    if fault == Fault.GRASP_FAILURE:
        return _Attempt(replace(home, observation=None), Outcome.FAILED, ErrorCode.SLIP, {"grasped": False})
    remaining = {item: surface for item, surface in home.surfaces.items() if item != object_id}
    updated = replace(home, holding=object_id, surfaces=remaining, observation=None)
    return _Attempt(updated, Outcome.COMPLETED, ErrorCode.OK, {"grasped": True})


def _place(home: _Home, surface: str) -> _Attempt:
    if surface in home.surfaces.values():
        return _Attempt(home, Outcome.FAILED, ErrorCode.SURFACE_OCCUPIED, {"placed": False})
    assert home.holding is not None  # The preflight requires a held object.
    updated = replace(home, holding=None, surfaces={**home.surfaces, home.holding: surface}, observation=None)
    return _Attempt(updated, Outcome.COMPLETED, ErrorCode.OK, {"placed": True})


def _perform(home: _Home, skill: str, parameters: dict, fault: Fault | None) -> _Attempt:
    if skill == "navigate_to":
        if fault == Fault.PATH_BLOCKED:
            return _Attempt(home, Outcome.FAILED, ErrorCode.PATH_BLOCKED, {"arrived": False, "pose": None})
        zone = parameters["target_zone"]
        updated = replace(home, zone=zone, observation=None)
        return _Attempt(updated, Outcome.COMPLETED, ErrorCode.OK, {
            "arrived": True, "pose": _pose("map", _ZONE_POSITIONS[zone], home.now),
        })
    if skill == "find_object":
        return _find(home, parameters["object_name"], fault)
    if skill == "pick_object":
        return _pick(home, parameters["object_id"], fault)
    if skill == "place_object":
        return _place(home, parameters["target_surface"])
    if skill == "speak":
        return _Attempt(home, Outcome.COMPLETED, ErrorCode.OK, {"finished": True})
    assert skill == "get_robot_state"
    return _Attempt(home, Outcome.COMPLETED, ErrorCode.OK, dict(_robot(home)))


def _dispatch(home: _Home, request: dict, fault: Fault | None) -> _Attempt:
    budget = request["timeout_ms"]
    timed_out = fault == Fault.TIMEOUT or budget < _DURATION_MS
    elapsed = budget if timed_out else _DURATION_MS
    try:
        now = home.now + timedelta(milliseconds=elapsed)
    except OverflowError:
        return _rejected(home, ContractError(ErrorCode.INVALID_ARGUMENT, "timeout exceeds the Mock clock range"))
    observed_at = home.observed_at if home.state_frozen else now
    updated = replace(home, now=now, observed_at=observed_at)
    if timed_out:
        stopped = replace(updated, pending_manual_review=True, observation=None)
        return _Attempt(stopped, Outcome.TIMED_OUT, ErrorCode.TIMEOUT)
    if fault == Fault.CANCELLED:
        return _Attempt(replace(updated, cancelled=True, observation=None), Outcome.CANCELLED, ErrorCode.CANCELLED)
    if fault == Fault.CANCEL_UNCONFIRMED:
        stopped = replace(updated, cancelled=True, pending_manual_review=True, observation=None)
        return _Attempt(stopped, Outcome.UNKNOWN, ErrorCode.CANCEL_UNCONFIRMED)
    return _perform(updated, request["skill"], request["parameters"], fault)


class MockBackend:
    """Execute P01 requests in a serial deterministic simulation."""

    def __init__(self, scenario: str = "success"):
        self._scenario = SCENARIOS[scenario]
        self._registry = build_default_registry()
        self._lock = Lock()
        self.reset()

    def reset(self) -> None:
        """Explicitly restart the selected test fixture from its initial state."""
        with self._lock:
            self._home = _Home({
                "toy-1": "living_room_table", "toy-2": self._scenario.second_toy_surface,
            })
            self._events: list[dict[str, object]] = []
            self._request_ids: set[str] = set()

    @property
    def timestamp(self) -> str:
        with self._lock:
            return _timestamp(self._home.now)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            home = self._home
            return {
                "mode": "mock", "scenario": self._scenario.name, "timestamp": _timestamp(home.now),
                "robot": _robot(home), "cancelled": home.cancelled,
                "pending_manual_review": home.pending_manual_review,
                "object_surfaces": {item: home.surfaces.get(item) for item in _OBJECT_NAMES},
                "object_observation": deepcopy(home.observation),
            }

    def events(self) -> list[dict[str, object]]:
        with self._lock:
            return deepcopy(self._events)

    def execute(self, request: object, *, permitted_skills: frozenset[str] = _ALL_SKILLS) -> SkillResult:
        with self._lock:
            return self._handle(request, permitted_skills, diagnostic=False)

    def observe_state(self, request: object, *, permitted_skills: frozenset[str] = _ALL_SKILLS) -> SkillResult:
        """Read initial or stopped state through the P01 read-only observation entry point."""
        with self._lock:
            return self._handle(request, permitted_skills, diagnostic=True)

    def _select_fault(self, request: dict) -> Fault | None:
        if (request["step_id"], request["skill"]) == (self._scenario.trigger_step, self._scenario.trigger_skill):
            return self._scenario.fault
        return None

    def _handle(self, value: object, permitted_skills: frozenset[str], *, diagnostic: bool) -> SkillResult:
        request = self._registry.validate_request_shape(value)
        before = self._home
        require(request["request_id"] not in self._request_ids, ErrorCode.INVALID_ARGUMENT,
                "request_id was already used in this Mock run")
        require(parse_timestamp(request["timestamp"]) <= before.now, ErrorCode.INVALID_ARGUMENT,
                "request timestamp is ahead of the Mock clock")
        skill = request["skill"]
        access = SkillAccess(permitted_skills, _ALL_SKILLS)
        fault = None
        candidate = before
        try:
            if diagnostic:
                self._registry.validate_observation_request(request, access)
            else:
                self._registry.check_availability(skill, access)
                active = not (before.estop or before.cancelled or before.pending_manual_review)
                if active:
                    fault = self._select_fault(request)
                if fault in _STATE_FAULTS:
                    candidate = _apply_state_fault(before, fault)
                context = ValidationContext(
                    candidate.now, access, candidate.cancelled, _robot(candidate), candidate.observation,
                )
                self._registry.validate_request(request, context)
        except ContractError as error:
            attempt = _rejected(candidate, error)
        else:
            attempt = _dispatch(candidate, request, fault)
        return self._record(request, before, attempt, fault, diagnostic=diagnostic)

    def _record(self, request: dict, before: _Home, attempt: _Attempt, fault: Fault | None,
                *, diagnostic: bool) -> SkillResult:
        home = attempt.home
        status = attempt.status
        timestamp = _timestamp(home.now)
        reference = f"mock-event-{len(self._events) + 1:04}"
        consistency = _robot(home)["state_consistency"]
        if status == Outcome.COMPLETED and request["skill"] != "get_robot_state":
            consistency = "unverified"
        review = status in {Outcome.TIMED_OUT, Outcome.UNKNOWN}
        retry = status == Outcome.FAILED and attempt.code in {ErrorCode.NOT_FOUND, ErrorCode.LOW_CONFIDENCE}
        recovery = "manual_review" if review else "read_only_retry" if retry else "none"
        result = self._registry.validate_result({
            **{key: request[key] for key in ("schema_version", "request_id", "task_id", "step_id", "skill")},
            "timestamp": timestamp, "status": status.value, "error_code": attempt.code.value,
            "message": attempt.message or ("" if status == Outcome.COMPLETED else attempt.code.value),
            "state_consistency": consistency, "recoverability": recovery,
            "evidence": [{"source": "mock", "reference": reference, "observed_at": timestamp}],
            "data": attempt.data,
        }, request)
        self._home = home
        self._request_ids.add(request["request_id"])
        self._events.append({
            "mode": "mock", "scenario": self._scenario.name, "event_id": reference,
            **{key: result[key] for key in ("request_id", "task_id", "step_id", "skill", "timestamp", "status", "error_code")},
            "dispatched": status != Outcome.REJECTED, "diagnostic": diagnostic,
            "matched_fault": fault.value if fault is not None else None,
            "zone_before": before.zone, "zone_after": home.zone,
            "holding_before": before.holding, "holding_after": home.holding,
        })
        return result
