"""Deterministic preflight checks against trusted, caller-supplied snapshots."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType

from .contracts import ContractError, ErrorCode, ObjectObservation, RobotState, SkillSpec
from .schema import parse_timestamp, validate_shape


@dataclass(frozen=True)
class SafetyPolicy:
    zones: frozenset[str]
    object_names: frozenset[str]
    surface_zones: Mapping[str, str]
    pose_frames: frozenset[str]
    state_max_age: timedelta
    pose_max_age: timedelta
    minimum_battery: float
    minimum_confidence: float

    def __post_init__(self):
        object.__setattr__(self, "zones", frozenset(self.zones))
        object.__setattr__(self, "object_names", frozenset(self.object_names))
        object.__setattr__(self, "surface_zones", MappingProxyType(dict(self.surface_zones)))
        object.__setattr__(self, "pose_frames", frozenset(self.pose_frames))
        for identifier in (*self.zones, *self.surface_zones, *self.pose_frames):
            validate_shape("Identifier", identifier)
        for name in self.object_names:
            validate_shape("Name", name)
        if not set(self.surface_zones.values()) <= self.zones:
            raise ContractError(ErrorCode.INVALID_ARGUMENT, "surface zone must be allowed")
        for duration in (self.state_max_age, self.pose_max_age):
            if not isinstance(duration, timedelta) or duration <= timedelta(0):
                raise ContractError(ErrorCode.INVALID_ARGUMENT, "max age must be a positive timedelta")
        for value, maximum in ((self.minimum_battery, 100), (self.minimum_confidence, 1)):
            if type(value) not in (int, float) or not 0 <= value <= maximum:
                raise ContractError(ErrorCode.INVALID_ARGUMENT, "policy threshold is outside its range")


# Demonstration parameters only. No hardware thresholds are defined by P01.
MOCK_POLICY = SafetyPolicy(
    zones=frozenset({"living_room", "study", "charging_area"}),
    object_names=frozenset({"玩具", "toy"}),
    surface_zones={"living_room_table": "living_room", "study_table": "study"},
    pose_frames=frozenset({"base_link"}),
    state_max_age=timedelta(seconds=2),
    pose_max_age=timedelta(seconds=3),
    minimum_battery=20,
    minimum_confidence=0.80,
)


@dataclass(frozen=True)
class SkillAccess:
    permitted_skills: frozenset[str]
    available_skills: frozenset[str]

    def __post_init__(self):
        object.__setattr__(self, "permitted_skills", frozenset(self.permitted_skills))
        object.__setattr__(self, "available_skills", frozenset(self.available_skills))


@dataclass(frozen=True)
class ValidationContext:
    now: datetime
    access: SkillAccess
    cancelled: bool | None
    state: RobotState | None
    observation: ObjectObservation | None = None


def require(condition: bool, code: ErrorCode, message: str) -> None:
    if not condition:
        raise ContractError(code, message)


def check_access(skill: str, access: SkillAccess) -> None:
    require(skill in access.permitted_skills, ErrorCode.FORBIDDEN, "skill permission is missing")
    require(skill in access.available_skills, ErrorCode.CAPABILITY_UNAVAILABLE,
            "backend capability is unavailable")


def check_semantic_parameters(skill: str, parameters: dict, policy: SafetyPolicy) -> None:
    if skill == "navigate_to":
        require(parameters["target_zone"] in policy.zones, ErrorCode.ZONE_NOT_ALLOWED,
                "target zone is outside the allowlist")
    elif skill == "find_object":
        require(parameters["object_name"] in policy.object_names, ErrorCode.OBJECT_NOT_ALLOWED,
                "object name is outside the allowlist")
    elif skill == "place_object":
        require(parameters["target_surface"] in policy.surface_zones, ErrorCode.SURFACE_NOT_ALLOWED,
                "target surface is outside the allowlist")


def check_pose(pose: dict, now: datetime, policy: SafetyPolicy) -> None:
    age = now - parse_timestamp(pose["observed_at"])
    require(timedelta(0) <= age <= policy.pose_max_age, ErrorCode.POSE_STALE,
            "pose observation is expired or in the future")
    require(pose["frame_id"] in policy.pose_frames, ErrorCode.FRAME_NOT_ALLOWED,
            "pose frame is outside the allowlist")


def check_task_state(context: ValidationContext, policy: SafetyPolicy) -> RobotState:
    require(context.cancelled is not True, ErrorCode.CANCELLED, "task cancellation is active")
    require(context.cancelled is False, ErrorCode.STATE_UNAVAILABLE, "task cancellation state is unknown")
    require(isinstance(context.now, datetime) and context.now.utcoffset() == timedelta(0),
            ErrorCode.INVALID_ARGUMENT, "context clock must be an aware UTC datetime")
    state = context.state
    require(state is not None, ErrorCode.STATE_UNAVAILABLE, "robot state is missing")
    try:
        validate_shape("RobotState", state)
    except ContractError as error:
        raise ContractError(ErrorCode.STATE_UNAVAILABLE, str(error)) from error
    require(state["estop"] is not True, ErrorCode.ESTOP_ACTIVE, "emergency stop is active")
    require(state["state_consistency"] != "conflicting", ErrorCode.STATE_CONFLICT,
            "robot state sources conflict")
    require(state["state_consistency"] == "consistent", ErrorCode.STATE_UNAVAILABLE,
            "robot state is unverified or unknown")
    age = context.now - parse_timestamp(state["observed_at"])
    require(timedelta(0) <= age <= policy.state_max_age, ErrorCode.STALE_STATE,
            "robot state is expired or in the future")
    require(state["estop"] is False and state["online"] is not None, ErrorCode.STATE_UNAVAILABLE,
            "emergency stop or online status is unknown")
    require(state["online"], ErrorCode.ROBOT_OFFLINE, "robot is offline")
    gripper = state["gripper"]
    if gripper != "unknown":
        require((gripper == "empty") == (state["holding"] is None), ErrorCode.STATE_CONFLICT,
                "gripper and holding fields disagree")
    return state


def _check_pick(parameters: dict, context: ValidationContext, state: RobotState,
                policy: SafetyPolicy) -> None:
    require(state["gripper"] == "empty", ErrorCode.PRECONDITION_FAILED, "gripper is already holding an object")
    pose = parameters["pose_3d"]
    check_pose(pose, context.now, policy)
    observation = context.observation
    require(observation is not None, ErrorCode.POSE_UNTRUSTED, "trusted object observation is missing")
    try:
        validate_shape("ObjectObservation", observation)
    except ContractError as error:
        raise ContractError(ErrorCode.POSE_UNTRUSTED, str(error)) from error
    require(
        observation["object_id"] == parameters["object_id"] and observation["pose_3d"] == pose
        and observation["zone"] == state["zone"],
        ErrorCode.POSE_UNTRUSTED, "object, pose or zone differs from the trusted observation",
    )
    require(observation["object_name"] in policy.object_names, ErrorCode.OBJECT_NOT_ALLOWED,
            "observed object name is outside the allowlist")
    require(observation["confidence"] >= policy.minimum_confidence, ErrorCode.LOW_CONFIDENCE,
            "trusted observation confidence is below the configured threshold")


def check_preflight(spec: SkillSpec, parameters: dict, context: ValidationContext,
                    policy: SafetyPolicy) -> None:
    check_access(spec.name, context.access)
    state = check_task_state(context, policy)
    check_semantic_parameters(spec.name, parameters, policy)
    if spec.motion or spec.name == "find_object":
        require(state["zone"] is not None, ErrorCode.STATE_UNAVAILABLE, "current zone is unknown")
        require(state["zone"] in policy.zones, ErrorCode.ZONE_NOT_ALLOWED,
                "current zone is outside the allowlist")
    if spec.motion:
        require(state["battery"] is not None, ErrorCode.STATE_UNAVAILABLE, "battery is unknown")
        require(state["battery"] >= policy.minimum_battery, ErrorCode.LOW_BATTERY,
                "battery is below the configured minimum")
    if spec.name in {"find_object", "pick_object"}:
        require(state["camera_online"] is not None, ErrorCode.STATE_UNAVAILABLE, "camera state is unknown")
        require(state["camera_online"], ErrorCode.CAPABILITY_UNAVAILABLE, "camera is offline")
    if spec.name in {"pick_object", "place_object"}:
        require(state["gripper"] != "unknown", ErrorCode.STATE_UNAVAILABLE, "gripper state is unknown")
    if spec.name == "pick_object":
        _check_pick(parameters, context, state, policy)
    elif spec.name == "place_object":
        require(state["gripper"] == "holding", ErrorCode.PRECONDITION_FAILED, "gripper is empty")
        target_zone = policy.surface_zones[parameters["target_surface"]]
        require(state["zone"] == target_zone, ErrorCode.PRECONDITION_FAILED,
                "robot is not in the target surface zone")
