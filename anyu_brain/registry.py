"""Registration and validation for the six skill contracts. No dispatch occurs here."""

from copy import deepcopy
from typing import cast

from .contracts import (
    SCHEMA_VERSION, ContractError, ErrorCode, SkillRequest, SkillResult, SkillSpec, TaskPlan,
)
from .safety import (
    MOCK_POLICY, SafetyPolicy, SkillAccess, ValidationContext,
    check_access, check_preflight, check_semantic_parameters, require,
)
from .schema import SKILL_SPECS, parse_timestamp, validate_shape


_FAILURE_CODES = frozenset({
    ErrorCode.PATH_BLOCKED, ErrorCode.NOT_FOUND, ErrorCode.LOW_CONFIDENCE,
    ErrorCode.UNREACHABLE, ErrorCode.SLIP, ErrorCode.SURFACE_OCCUPIED, ErrorCode.BACKEND_FAILURE,
})
_SKILL_FAILURE_CODES = {
    "navigate_to": {ErrorCode.PATH_BLOCKED},
    "find_object": {ErrorCode.NOT_FOUND, ErrorCode.LOW_CONFIDENCE},
    "pick_object": {ErrorCode.UNREACHABLE, ErrorCode.SLIP},
    "place_object": {ErrorCode.SURFACE_OCCUPIED, ErrorCode.UNREACHABLE, ErrorCode.SLIP},
    "speak": set(),
    "get_robot_state": set(),
}
_REJECTION_CODES = frozenset(ErrorCode) - _FAILURE_CODES - {
    ErrorCode.OK, ErrorCode.TIMEOUT, ErrorCode.CANCEL_UNCONFIRMED, ErrorCode.EXECUTION_UNKNOWN,
}
_STATUS_CODES = {
    "completed": frozenset({ErrorCode.OK}),
    "rejected": _REJECTION_CODES | {ErrorCode.LOW_CONFIDENCE},
    "failed": _FAILURE_CODES,
    "timed_out": frozenset({ErrorCode.TIMEOUT}),
    "cancelled": frozenset({ErrorCode.CANCELLED}),
    "unknown": frozenset({ErrorCode.CANCEL_UNCONFIRMED, ErrorCode.EXECUTION_UNKNOWN}),
}
_SUCCESS_FIELDS = {
    "navigate_to": "arrived",
    "find_object": "found",
    "pick_object": "grasped",
    "place_object": "placed",
    "speak": "finished",
}


def _validate_envelope(name: str, value: object) -> None:
    if type(value) is dict:
        version = value.get("schema_version")
        if type(version) is str and version != SCHEMA_VERSION:
            raise ContractError(ErrorCode.UNSUPPORTED_VERSION, "unsupported schema_version")
    validate_shape(name, value)


class SkillRegistry:
    def __init__(self, policy: SafetyPolicy = MOCK_POLICY):
        self._policy = policy
        self._registered: dict[str, SkillSpec] = {}

    def register(self, skill_name: str) -> SkillSpec:
        require(type(skill_name) is str and skill_name in SKILL_SPECS, ErrorCode.UNKNOWN_SKILL,
                "skill is outside the six supported contracts")
        require(skill_name not in self._registered, ErrorCode.DUPLICATE_SKILL,
                "skill is already registered")
        spec = SKILL_SPECS[skill_name]
        self._registered[skill_name] = spec
        return spec

    def lookup(self, skill_name: str) -> SkillSpec:
        require(type(skill_name) is str and skill_name in self._registered, ErrorCode.UNKNOWN_SKILL,
                "skill is not registered")
        return self._registered[skill_name]

    def export_metadata(self) -> tuple[SkillSpec, ...]:
        return tuple(self._registered.values())

    def check_availability(self, skill_name: str, access: SkillAccess) -> SkillSpec:
        """Check registration, permission and the reported backend capability."""
        spec = self.lookup(skill_name)
        check_access(skill_name, access)
        return spec

    def _request(self, value: object) -> tuple[SkillSpec, SkillRequest]:
        _validate_envelope("RequestEnvelope", value)
        request = cast(SkillRequest, value)
        spec = self.lookup(request["skill"])
        validate_shape(f"{spec.name}_request", request)
        return spec, request

    def validate_request_shape(self, value: object) -> SkillRequest:
        """Check the wire format and registration before a backend handles a request."""
        _, request = self._request(value)
        return deepcopy(request)

    def validate_request(self, value: object, context: ValidationContext) -> SkillRequest:
        """Validate a task request immediately before dispatch by a later Runtime."""
        spec, request = self._request(value)
        check_preflight(spec, request["parameters"], context, self._policy)
        return deepcopy(request)

    def validate_observation_request(self, value: object, access: SkillAccess) -> SkillRequest:
        """Read an initial or diagnostic state snapshot outside task dispatch."""
        spec, request = self._request(value)
        require(spec.name == "get_robot_state", ErrorCode.FORBIDDEN,
                "the observation entry point permits only a state query")
        check_access(spec.name, access)
        return deepcopy(request)

    def validate_plan(self, value: object) -> TaskPlan:
        _validate_envelope("PlanEnvelope", value)
        plan = cast(TaskPlan, value)
        preceding_skills: dict[str, str] = {}
        for step in plan["steps"]:
            spec = self.lookup(step["skill"])
            validate_shape(f"{spec.name}_step", step)
            step_id, dependencies = step["step_id"], step["depends_on"]
            require(step_id not in preceding_skills, ErrorCode.INVALID_PLAN, "duplicate plan step ID")
            require(len(dependencies) == len(set(dependencies)), ErrorCode.INVALID_PLAN,
                    "duplicate step dependency")
            require(set(dependencies) <= preceding_skills.keys(), ErrorCode.INVALID_PLAN,
                    "dependencies must identify preceding steps")
            parameters = step["parameters"]
            check_semantic_parameters(spec.name, parameters, self._policy)
            if spec.name == "pick_object":
                source = parameters["observation_step_id"]
                require(source in dependencies and preceding_skills.get(source) == "find_object",
                        ErrorCode.INVALID_PLAN, "pick must depend on the referenced find_object step")
            preceding_skills[step_id] = spec.name
        return deepcopy(plan)

    def validate_result(self, value: object, request: SkillRequest) -> SkillResult:
        spec, checked_request = self._request(request)
        _validate_envelope("ResultEnvelope", value)
        result = cast(SkillResult, value)
        validate_shape(f"{spec.name}_result", result)
        for field in ("request_id", "task_id", "step_id"):
            require(result[field] == checked_request[field], ErrorCode.INVALID_ARGUMENT,
                    f"result {field} does not match the request")
        reported_at = parse_timestamp(result["timestamp"])
        require(reported_at >= parse_timestamp(checked_request["timestamp"]),
                ErrorCode.INVALID_ARGUMENT, "result predates the request")
        for evidence in result["evidence"]:
            require(parse_timestamp(evidence["observed_at"]) <= reported_at,
                    ErrorCode.INVALID_ARGUMENT, "result evidence is in the future")
        self._check_result(spec, result)
        return deepcopy(result)

    def _check_result(self, spec: SkillSpec, result: SkillResult) -> None:
        status, data = result["status"], result["data"]
        consistency, recovery = result["state_consistency"], result["recoverability"]
        require(result["error_code"] in _STATUS_CODES[status], ErrorCode.INVALID_ARGUMENT,
                "error_code does not match status")
        if status == "failed":
            require(result["error_code"] in _SKILL_FAILURE_CODES[spec.name] | {ErrorCode.BACKEND_FAILURE},
                    ErrorCode.INVALID_ARGUMENT, "failure code does not apply to this skill")
        if status == "cancelled":
            require(spec.cancellable, ErrorCode.INVALID_ARGUMENT, "skill does not support cancellation")
        if status in {"timed_out", "unknown"}:
            require(data is None and consistency in {"unknown", "conflicting"} and recovery == "manual_review",
                    ErrorCode.INVALID_ARGUMENT, "uncertain execution requires no payload and manual review")
        if status == "rejected":
            require(data is None and recovery == "none", ErrorCode.INVALID_ARGUMENT,
                    "rejection requires no payload or retry")
        if recovery == "read_only_retry":
            require(spec.read_only and status == "failed" and consistency == "consistent",
                    ErrorCode.INVALID_ARGUMENT, "only a confirmed read-only failure can allow a retry")

        success_field = _SUCCESS_FIELDS.get(spec.name)
        if status != "completed":
            if data is not None and success_field is not None:
                require(data[success_field] is not True, ErrorCode.INVALID_ARGUMENT,
                        "non-completed result cannot claim success")
            return
        require(data is not None and bool(result["evidence"]) and recovery == "none",
                ErrorCode.INVALID_ARGUMENT, "completion requires payload, evidence and no retry")
        if success_field is not None:
            require(data[success_field] is True and consistency in {"consistent", "unverified"},
                    ErrorCode.INVALID_ARGUMENT, "completed action requires success and a non-conflicting result")
        if spec.name == "navigate_to":
            require(data["pose"] is not None, ErrorCode.INVALID_ARGUMENT, "arrival pose is missing")
            self._check_observed_at(data["pose"]["observed_at"], result)
        elif spec.name == "find_object":
            require(all(data[key] is not None for key in ("object_id", "pose_3d", "confidence")),
                    ErrorCode.INVALID_ARGUMENT, "found object requires ID, pose and confidence")
            require(data["confidence"] >= self._policy.minimum_confidence, ErrorCode.LOW_CONFIDENCE,
                    "found object confidence is below the configured threshold")
            self._check_observed_at(data["pose_3d"]["observed_at"], result)
        elif spec.name == "get_robot_state":
            self._check_observed_at(data["observed_at"], result)

    @staticmethod
    def _check_observed_at(observed_at: str, result: SkillResult) -> None:
        require(parse_timestamp(observed_at) <= parse_timestamp(result["timestamp"]),
                ErrorCode.INVALID_ARGUMENT, "result observation is in the future")


def build_default_registry(policy: SafetyPolicy = MOCK_POLICY) -> SkillRegistry:
    registry = SkillRegistry(policy)
    for skill in SKILL_SPECS:
        registry.register(skill)
    return registry
