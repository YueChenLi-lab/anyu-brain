"""Prepare requests and apply the P01 preflight to trusted observations."""

from datetime import datetime

from .contracts import SCHEMA_VERSION, ErrorCode, ObjectObservation, PlanStep, SkillRequest, TaskPlan
from .registry import build_default_registry
from .runtime_backend import Observation
from .safety import MOCK_POLICY, SafetyPolicy, SkillAccess, ValidationContext, check_task_state, require
from .schema import utc_stamp


class SafetyGuard:
    def __init__(self, policy: SafetyPolicy = MOCK_POLICY):
        self.policy = policy
        self.registry = build_default_registry(policy)

    def context(self, observation: Observation, now: datetime, permitted: frozenset[str],
                cancelled: bool) -> ValidationContext:
        access = SkillAccess(permitted, observation.available_skills)
        return ValidationContext(now, access, cancelled, observation.state, observation.object_observation)

    def check_state(self, context: ValidationContext) -> None:
        check_task_state(context, self.policy)

    def validate_plan(self, candidate: object, task_id: str, max_steps: int) -> TaskPlan:
        plan = self.registry.validate_plan(candidate)
        require(plan["task_id"] == task_id and len(plan["steps"]) <= max_steps,
                ErrorCode.INVALID_PLAN, "task ID or step limit does not match")
        return plan

    def prepare(self, task_id: str, step: PlanStep, execution_id: str, remaining_ms: int,
                context: ValidationContext, observations: dict[str, ObjectObservation]) -> SkillRequest:
        parameters = step["parameters"]
        if step["skill"] == "pick_object":
            verified = observations.get(parameters["observation_step_id"])
            require(verified is not None, ErrorCode.POSE_UNTRUSTED, "verified find result is missing")
            parameters = {"object_id": verified["object_id"], "pose_3d": verified["pose_3d"]}
        require(remaining_ms > 0, ErrorCode.TIMEOUT, "task deadline elapsed")
        request = {
            "schema_version": SCHEMA_VERSION, "task_id": task_id, "step_id": step["step_id"],
            "request_id": execution_id, "skill": step["skill"],
            "timestamp": utc_stamp(context.now),
            "timeout_ms": min(step["timeout_ms"], remaining_ms), "parameters": parameters,
        }
        return self.registry.validate_request(request, context)
