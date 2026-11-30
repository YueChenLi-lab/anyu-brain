"""Verify skill postconditions using observations independent of the execution reply."""

from datetime import datetime

from .contracts import ErrorCode, ObjectObservation, RobotState, SkillRequest, SkillResult
from .runtime_backend import Observation
from .safety import SafetyPolicy, check_pose, require
from .schema import parse_timestamp, validate_shape


def verify(request: SkillRequest, result: SkillResult, before: RobotState, after: Observation,
           now: datetime, policy: SafetyPolicy) -> ObjectObservation | None:
    state = after.state
    require(state is not None and bool(after.evidence), ErrorCode.STATE_UNAVAILABLE,
            "independent state or evidence is missing")
    result_time = parse_timestamp(result["timestamp"])
    require(result_time <= parse_timestamp(state["observed_at"]) <= now, ErrorCode.STALE_STATE,
            "independent state does not follow the execution")
    for evidence in after.evidence:
        validate_shape("Evidence", evidence)
    require(any(result_time <= parse_timestamp(item["observed_at"]) <= now for item in after.evidence),
            ErrorCode.STATE_UNAVAILABLE, "post-execution evidence is missing")

    skill, params = request["skill"], request["parameters"]
    if skill == "find_object":
        observation = after.object_observation
        require(observation is not None, ErrorCode.STATE_UNAVAILABLE, "independent detection is missing")
        validate_shape("ObjectObservation", observation)
        check_pose(observation["pose_3d"], now, policy)
        require(parse_timestamp(request["timestamp"]) <= parse_timestamp(observation["pose_3d"]["observed_at"]),
                ErrorCode.STALE_STATE, "detection predates the request")
        data = result["data"]
        require(observation["zone"] == state["zone"] and observation["object_name"] == params["object_name"]
                and all(observation[key] == data[key] for key in ("object_id", "pose_3d", "confidence")),
                ErrorCode.STATE_CONFLICT, "detection differs from independent observation")
        return observation

    if skill == "navigate_to":
        consistent = state["zone"] == params["target_zone"] and state["holding"] == before["holding"]
    elif skill == "pick_object":
        consistent = (
            state["gripper"] == "holding" and state["holding"] == params["object_id"]
            and state["zone"] == before["zone"]
        )
    elif skill == "place_object":
        require(after.object_surfaces is not None and before["holding"] in after.object_surfaces,
                ErrorCode.STATE_UNAVAILABLE, "independent placement observation is missing")
        consistent = (
            state["gripper"] == "empty" and state["holding"] is None
            and after.object_surfaces[before["holding"]] == params["target_surface"]
            and state["zone"] == policy.surface_zones[params["target_surface"]]
        )
    elif skill == "speak":
        require(after.speech_finished is not None, ErrorCode.STATE_UNAVAILABLE, "speech receipt is missing")
        consistent = after.speech_finished is True
    else:
        consistent = all(state[key] == value for key, value in result["data"].items() if key != "observed_at")
    require(consistent, ErrorCode.STATE_CONFLICT, "postcondition conflicts with independent observation")
    return None
