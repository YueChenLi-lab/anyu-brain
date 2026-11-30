"""Public wire types for skill requests, results, state, plans and traces."""

from dataclasses import dataclass
from enum import Enum
from typing import Literal, TypedDict

SCHEMA_VERSION = "1.0"


class ErrorCode(str, Enum):
    OK = "OK"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
    UNKNOWN_SKILL = "UNKNOWN_SKILL"
    DUPLICATE_SKILL = "DUPLICATE_SKILL"
    INVALID_PLAN = "INVALID_PLAN"
    FORBIDDEN = "FORBIDDEN"
    CAPABILITY_UNAVAILABLE = "CAPABILITY_UNAVAILABLE"
    CANCELLED = "CANCELLED"
    STATE_UNAVAILABLE = "STATE_UNAVAILABLE"
    STALE_STATE = "STALE_STATE"
    STATE_CONFLICT = "STATE_CONFLICT"
    ESTOP_ACTIVE = "ESTOP_ACTIVE"
    ROBOT_OFFLINE = "ROBOT_OFFLINE"
    LOW_BATTERY = "LOW_BATTERY"
    ZONE_NOT_ALLOWED = "ZONE_NOT_ALLOWED"
    OBJECT_NOT_ALLOWED = "OBJECT_NOT_ALLOWED"
    SURFACE_NOT_ALLOWED = "SURFACE_NOT_ALLOWED"
    PRECONDITION_FAILED = "PRECONDITION_FAILED"
    POSE_STALE = "POSE_STALE"
    POSE_UNTRUSTED = "POSE_UNTRUSTED"
    FRAME_NOT_ALLOWED = "FRAME_NOT_ALLOWED"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    PATH_BLOCKED = "PATH_BLOCKED"
    NOT_FOUND = "NOT_FOUND"
    UNREACHABLE = "UNREACHABLE"
    SLIP = "SLIP"
    SURFACE_OCCUPIED = "SURFACE_OCCUPIED"
    BACKEND_FAILURE = "BACKEND_FAILURE"
    TIMEOUT = "TIMEOUT"
    CANCEL_UNCONFIRMED = "CANCEL_UNCONFIRMED"
    EXECUTION_UNKNOWN = "EXECUTION_UNKNOWN"


class Outcome(str, Enum):
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class StateConsistency(str, Enum):
    CONSISTENT = "consistent"
    UNVERIFIED = "unverified"
    CONFLICTING = "conflicting"
    UNKNOWN = "unknown"


class Recoverability(str, Enum):
    NONE = "none"
    READ_ONLY_RETRY = "read_only_retry"
    MANUAL_REVIEW = "manual_review"


class Phase(str, Enum):
    OBSERVE = "Observe"
    PLAN = "Plan"
    PREFLIGHT = "Preflight"
    EXECUTE = "Execute"
    VERIFY = "Verify"
    RECOVER = "Recover"


class ContractError(ValueError):
    """One error shape for malformed envelopes and local rejections."""

    def __init__(self, error_code: ErrorCode, message: str):
        super().__init__(message)
        self.error_code = error_code

    def to_dict(self) -> dict[str, str]:
        return {"error_code": self.error_code.value, "message": str(self)}


class Pose3D(TypedDict):
    x: float
    y: float
    z: float
    frame_id: str
    unit: Literal["m"]
    observed_at: str


class RobotState(TypedDict):
    battery: float | None
    zone: str | None
    holding: str | None
    gripper: Literal["empty", "holding", "unknown"]
    estop: bool | None
    online: bool | None
    camera_online: bool | None
    observed_at: str
    state_consistency: str


class ObjectObservation(TypedDict):
    """Observation supplied independently of the requested arguments."""

    object_id: str
    object_name: str
    zone: str
    pose_3d: Pose3D
    confidence: float


class Evidence(TypedDict):
    source: str
    reference: str
    observed_at: str


class SkillRequest(TypedDict):
    schema_version: str
    request_id: str
    task_id: str
    step_id: str
    skill: str
    timestamp: str
    timeout_ms: int
    parameters: dict[str, object]


class SkillResult(TypedDict):
    schema_version: str
    request_id: str
    task_id: str
    step_id: str
    skill: str
    timestamp: str
    status: str
    error_code: str
    message: str
    evidence: list[Evidence]
    state_consistency: str
    recoverability: str
    data: dict[str, object] | None


class PlanStep(TypedDict):
    step_id: str
    skill: str
    depends_on: list[str]
    timeout_ms: int
    parameters: dict[str, object]


class TaskPlan(TypedDict):
    schema_version: str
    task_id: str
    timestamp: str
    steps: list[PlanStep]


class TraceEvent(TypedDict):
    schema_version: str
    task_id: str
    step_id: str | None
    request_id: str | None
    timestamp: str
    phase: str
    status: str | None
    error_code: str
    state_consistency: str
    evidence: list[Evidence]


@dataclass(frozen=True)
class SkillSpec:
    name: str
    cancellable: bool
    read_only: bool
    motion: bool
    preconditions: tuple[str, ...]
    postconditions: tuple[str, ...]
    recoverability: Recoverability
