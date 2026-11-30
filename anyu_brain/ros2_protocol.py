"""P08 wire envelopes and validation, with no ROS dependency."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .contracts import ErrorCode, Outcome, Recoverability, SkillRequest, SkillResult, StateConsistency
from .registry import build_default_registry
from .runtime_backend import Observation
from .safety import MOCK_POLICY, require
from .schema import SKILL_SPECS, parse_timestamp, utc_now as wall_time, utc_stamp as timestamp, validate_shape

STATE_SKILL = "get_robot_state"
ACTION_SKILLS = frozenset(SKILL_SPECS) - {STATE_SKILL}
MAX_JSON = 16384
REGISTRY = build_default_registry()


def mock_namespace(mock_id: str) -> str:
    require(type(mock_id) is str and re.fullmatch(r"[0-9a-f]{32}", mock_id) is not None,
            ErrorCode.INVALID_ARGUMENT, "expected a 32-character lowercase hexadecimal Mock session ID")
    return f"/anyu_p08_mock/run_{mock_id}"


def encode(value: dict) -> str:
    encoded = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    require(len(encoded) <= MAX_JSON, ErrorCode.INVALID_ARGUMENT, "ROS Mock payload is too large")
    return encoded


def _unique_pairs(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), ErrorCode.INVALID_ARGUMENT, "duplicate JSON field")
    return result


def _nonfinite(_value: str) -> None:
    require(False, ErrorCode.INVALID_ARGUMENT, "non-finite JSON number")


def decode(payload: str) -> dict:
    require(type(payload) is str and len(payload.encode("utf-8")) <= MAX_JSON,
            ErrorCode.INVALID_ARGUMENT, "invalid ROS Mock payload size")
    value = json.loads(payload, object_pairs_hook=_unique_pairs, parse_constant=_nonfinite)
    require(type(value) is dict, ErrorCode.INVALID_ARGUMENT, "expected JSON object")
    return value


class Terminal(StrEnum):
    SERVICE = "service"
    SUCCEEDED = "succeeded"
    ABORTED = "aborted"
    CANCELED = "canceled"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Invocation:
    mock_id: str
    execution_id: str
    request_json: str

    def check(self, mock_id: str, skills: frozenset[str]) -> SkillRequest:
        require(self.mock_id == mock_id, ErrorCode.FORBIDDEN, "unexpected Mock session")
        request = REGISTRY.validate_request_shape(decode(self.request_json))
        require(request["request_id"] == self.execution_id, ErrorCode.INVALID_ARGUMENT, "execution ID mismatch")
        require(request["skill"] in skills, ErrorCode.FORBIDDEN, "skill belongs to another endpoint")
        return request


@dataclass(frozen=True)
class Reply:
    mock_id: str
    execution_id: str
    result_json: str
    terminal: Terminal
    stopped: bool = False


@dataclass(frozen=True)
class Progress:
    mock_id: str
    execution_id: str
    phase: str


@dataclass(frozen=True)
class SampleCall:
    mock_id: str
    call_id: str
    task_id: str
    execution_id: str

    def check(self, mock_id: str) -> None:
        require(self.mock_id == mock_id, ErrorCode.FORBIDDEN, "unexpected Mock session")
        mock_namespace(self.call_id)
        validate_shape("Identifier", self.task_id)
        if self.execution_id:
            validate_shape("Identifier", self.execution_id)


@dataclass(frozen=True)
class SampleReply:
    call: SampleCall
    sent_at: str
    snapshot_json: str


def unpack_observation(payload: str, connected: frozenset[str]) -> tuple[datetime, Observation]:
    value = decode(payload)
    require(value.keys() == {"clock_at", "state", "available_skills", "evidence", "object_observation",
                            "object_surfaces", "speech_finished"}, ErrorCode.INVALID_ARGUMENT, "invalid snapshot fields")
    validate_shape("Timestamp", value["clock_at"])
    simulated_now = parse_timestamp(value["clock_at"])
    state, evidence, obj = value["state"], value["evidence"], value["object_observation"]
    validate_shape("RobotState", state)
    require(parse_timestamp(state["observed_at"]) <= simulated_now, ErrorCode.STALE_STATE, "state in the future")
    require(type(evidence) is list and len(evidence) <= 32, ErrorCode.INVALID_ARGUMENT, "invalid observation evidence")
    for entry in evidence:
        validate_shape("Evidence", entry)
        require(parse_timestamp(entry["observed_at"]) <= simulated_now, ErrorCode.STALE_STATE, "evidence in the future")
    if obj is not None:
        validate_shape("ObjectObservation", obj)
        require(parse_timestamp(obj["pose_3d"]["observed_at"]) <= simulated_now,
                ErrorCode.STALE_STATE, "object observation in the future")
    surfaces, speech = value["object_surfaces"], value["speech_finished"]
    if surfaces is not None:
        require(type(surfaces) is dict and len(surfaces) <= 32, ErrorCode.INVALID_ARGUMENT, "invalid surface state")
        for object_id, surface in surfaces.items():
            validate_shape("Identifier", object_id)
            require(surface is None or (type(surface) is str and surface in MOCK_POLICY.surface_zones),
                    ErrorCode.INVALID_ARGUMENT, "unrecognized surface in evidence")
    require(speech is None or type(speech) is bool, ErrorCode.INVALID_ARGUMENT, "invalid speech receipt")
    skills = value["available_skills"]
    require(type(skills) is list and len(skills) <= len(SKILL_SPECS)
            and all(type(skill) is str and skill in SKILL_SPECS for skill in skills) and len(set(skills)) == len(skills),
            ErrorCode.INVALID_ARGUMENT, "invalid capability list")
    return simulated_now, Observation(state, frozenset(skills) & connected, tuple(evidence), obj, surfaces, speech)


def terminal_for(status: str) -> Terminal:
    return {
        Outcome.COMPLETED: Terminal.SUCCEEDED, Outcome.CANCELLED: Terminal.CANCELED,
    }.get(status, Terminal.ABORTED)


def pack_result(mock_id: str, result: SkillResult, *, service: bool = False, stopped: bool = False) -> Reply:
    return Reply(mock_id, result["request_id"], encode(result),
                 Terminal.SERVICE if service else terminal_for(result["status"]), stopped)


def unpack_result(reply: Reply, invocation: Invocation, request: SkillRequest) -> SkillResult:
    require((reply.mock_id, reply.execution_id) == (invocation.mock_id, invocation.execution_id),
            ErrorCode.INVALID_ARGUMENT, "result does not match dispatch")
    result = REGISTRY.validate_result(decode(reply.result_json), request)
    expected = Terminal.SERVICE if request["skill"] == STATE_SKILL else terminal_for(result["status"])
    require(reply.terminal == expected and reply.stopped == (reply.terminal == Terminal.CANCELED),
            ErrorCode.INVALID_ARGUMENT, "ROS terminal and P01 result disagree")
    return result


def empty_result(request: SkillRequest, now: datetime, status: Outcome, code: ErrorCode) -> SkillResult:
    uncertain = status in {Outcome.UNKNOWN, Outcome.TIMED_OUT}
    consistency = {
        Outcome.UNKNOWN: StateConsistency.UNKNOWN, Outcome.TIMED_OUT: StateConsistency.UNKNOWN,
        Outcome.CANCELLED: StateConsistency.CONSISTENT,
    }.get(status, StateConsistency.UNVERIFIED)
    return {
        **{field: request[field] for field in ("schema_version", "request_id", "task_id", "step_id", "skill")},
        "timestamp": timestamp(max(now, parse_timestamp(request["timestamp"]))),
        "status": status.value, "error_code": code.value, "data": None, "message": "", "evidence": [],
        "state_consistency": consistency.value,
        "recoverability": (Recoverability.MANUAL_REVIEW if uncertain else Recoverability.NONE).value,
    }
