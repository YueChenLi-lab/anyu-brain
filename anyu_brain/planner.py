"""Deterministic and model-backed policies for the P03 Planner interface."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, replace

from .contracts import ContractError, ErrorCode, PlanStep, RobotState, TaskPlan
from .model_provider import ModelProvider
from .plan_validator import PlanValidator, decode_draft, default_draft
from .planner_prompts import make_prompt
from .planning_domain import (
    Disposition, Intent, KnownObject, PlanningDecision, PlanningLimits, clarify, resolve_intent,
)
from .registry import SkillRegistry, build_default_registry
from .safety import MOCK_POLICY, SafetyPolicy, require
from .schema import SKILL_SPECS, validate_shape
from .planning_memory import PlanningMemory

_ALL_SKILLS = frozenset(SKILL_SPECS)


@dataclass(frozen=True)
class PlanningRecord:
    task_id: str
    stage: str
    disposition: Disposition
    error_code: ErrorCode
    failure_reason: ErrorCode | None
    completed_steps: tuple[str, ...]
    proposed_steps: tuple[str, ...]
    model_calls: int


@dataclass(frozen=True)
class _Revision:
    original: dict
    completed_count: int
    failed_step: str
    reason: ErrorCode

    @property
    def completed_steps(self) -> tuple[str, ...]:
        return tuple(step["step_id"] for step in self.original["steps"][:self.completed_count])


class _Planner:
    _allows_repair = False

    def __init__(self, task_id: str, instruction: str, *, objects: tuple[KnownObject, ...] = (),
                 unreachable_zones: frozenset[str] = frozenset(), policy: SafetyPolicy = MOCK_POLICY,
                 registry: SkillRegistry | None = None, permissions: frozenset[str] = _ALL_SKILLS,
                 limits: PlanningLimits = PlanningLimits(), memory: PlanningMemory | None = None):
        validate_shape("Identifier", task_id)
        require(type(instruction) is str, ErrorCode.INVALID_ARGUMENT, "instruction must be text")
        self.task_id = task_id
        self._instruction = instruction
        self._objects = tuple(objects)
        self._unreachable = frozenset(unreachable_zones)
        self._policy = policy
        self._limits = limits
        self._memory = memory
        self._validator = PlanValidator(
            registry if registry is not None else build_default_registry(policy), policy, self._objects,
            limits.max_steps, frozenset(permissions),
        )
        self._lock = asyncio.Lock()
        self._decision: PlanningDecision | None = None
        self._plan: TaskPlan | None = None
        self._draft: dict | None = None
        self._intent: Intent | None = None
        self._initial_zone: str | None = None
        self._history: list[PlanningRecord] = []
        self._retired: set[str] = set()
        self._model_calls = 0
        self._replans = 0

    @property
    def history(self) -> tuple[PlanningRecord, ...]:
        return tuple(self._history)

    @property
    def model_calls(self) -> int:
        return self._model_calls

    @property
    def latest_decision(self) -> PlanningDecision | None:
        return deepcopy(self._decision)

    async def decide(self, state: RobotState | None = None) -> PlanningDecision:
        async with self._lock:
            if self._decision is None:
                local = self.resolve_local(self._instruction, self._objects, self._policy, self._unreachable,
                                           self._memory)
                if isinstance(local, PlanningDecision):
                    self._remember(local, None)
                else:
                    state = deepcopy(state)
                    self._intent = local
                    try:
                        self._check_state(state)
                        require(bool(self._validator.skills), ErrorCode.FORBIDDEN, "no planner skill is permitted")
                        self._initial_zone = state["zone"]
                    except ContractError as error:
                        self._remember(clarify("cannot_plan", error.error_code), None)
                    else:
                        await self._generate(state)
            return deepcopy(self._decision)

    @staticmethod
    def resolve_local(instruction: str, objects: tuple[KnownObject, ...], policy: SafetyPolicy,
                      unreachable: frozenset[str], memory: PlanningMemory | None = None) -> Intent | PlanningDecision:
        local = resolve_intent(instruction, objects, policy, unreachable)
        if memory is None or not isinstance(local, PlanningDecision) or local.error_code == ErrorCode.FORBIDDEN:
            return local
        answer = memory.resolve_query(instruction)
        if answer is not None:
            return answer
        if local.disposition == Disposition.CLARIFY and local.error_code == ErrorCode.OBJECT_NOT_ALLOWED:
            hint = memory.hint_for_request(instruction)
            if hint is not None:
                return replace(local, reply=f"{local.reply}{hint}")
        return local

    async def propose(self, state: RobotState) -> TaskPlan:
        """P03 accepts only a plan. Non-action decisions remain available to the caller."""
        decision = await self.decide(state)
        code = decision.error_code if decision.error_code != ErrorCode.OK else ErrorCode.INVALID_PLAN
        require(decision.plan is not None, code, "planner has no executable plan")
        return decision.plan

    async def replan(self, remaining: tuple[PlanStep, ...], reason: ErrorCode,
                     state: RobotState) -> list[PlanStep] | None:
        async with self._lock:
            if (reason != ErrorCode.PATH_BLOCKED or not self._plan or not remaining
                    or remaining[0]["skill"] != "navigate_to" or self._replans >= self._limits.max_replans):
                return None
            completed_count = len(self._plan["steps"]) - len(remaining)
            require(completed_count >= 0 and list(remaining) == self._plan["steps"][completed_count:],
                    ErrorCode.INVALID_PLAN, "remaining steps are not the current plan suffix")
            state = deepcopy(state)
            try:
                self._check_state(state)
            except ContractError as error:
                revision = _Revision(self._draft, completed_count, remaining[0]["step_id"], reason)
                self._remember(clarify("cannot_plan", error.error_code), revision)
                return None
            self._replans += 1
            revision = _Revision(self._draft, completed_count, remaining[0]["step_id"], reason)
            decision = await self._generate(state, revision)
            if decision.plan is None:
                return None
            return deepcopy(decision.plan["steps"][completed_count:])

    @staticmethod
    def _check_state(state: RobotState | None) -> None:
        require(state is not None, ErrorCode.STATE_UNAVAILABLE, "planner state is missing")
        validate_shape("RobotState", state)
        require(state["estop"] is not True, ErrorCode.ESTOP_ACTIVE, "emergency stop is active")
        require(state["estop"] is False and state["online"] is True and state["state_consistency"] == "consistent",
                ErrorCode.STATE_UNAVAILABLE, "planner state is unavailable or inconsistent")

    def _remember(self, decision: PlanningDecision, revision: _Revision | None) -> None:
        self._decision = deepcopy(decision)
        self._record(decision.disposition, decision.error_code, revision, decision.plan)

    def _record(self, disposition: Disposition, code: ErrorCode, revision: _Revision | None,
                plan: TaskPlan | None = None) -> None:
        completed = revision.completed_steps if revision is not None else ()
        steps = tuple(step["step_id"] for step in plan["steps"][len(completed):]) if plan is not None else ()
        self._history.append(PlanningRecord(
            self.task_id, "replan" if revision is not None else "initial", disposition, code,
            revision.reason if revision is not None else None, completed, steps, self._model_calls,
        ))

    async def _generate(self, state: RobotState, revision: _Revision | None = None) -> PlanningDecision:
        failure = None
        repairs = self._limits.max_repairs if self._allows_repair else 0
        for _ in range(repairs + 1):
            try:
                output = await self._candidate(state, revision, failure)
                self._validator.check_draft(output, self.task_id)
                if output["disposition"] == "clarify":
                    decision = clarify(output["clarification"]["reason"])
                else:
                    draft = self._merge(output, revision)
                    plan = self._validator.compile(draft, self.task_id, state["observed_at"],
                                                   self._intent, self._initial_zone)
                    self._draft, self._plan = deepcopy(draft), deepcopy(plan)
                    if revision is not None:
                        self._retired.add(revision.failed_step)
                    decision = PlanningDecision(Disposition.PLAN, plan=plan, subgoals=tuple(draft["subgoals"]))
            except ContractError as error:
                failure = error.error_code
                self._record(Disposition.REJECTED, failure, revision)
                if failure == ErrorCode.BACKEND_FAILURE or self._model_calls >= self._limits.max_calls:
                    break
            else:
                self._remember(decision, revision)
                return decision
        decision = clarify("cannot_plan", failure or ErrorCode.INVALID_PLAN)
        self._remember(decision, revision)
        return decision

    def _merge(self, output: dict, revision: _Revision | None) -> dict:
        if revision is None:
            return output
        require(output["subgoals"] == revision.original["subgoals"], ErrorCode.INVALID_PLAN,
                "replan changed the resolved subgoals")
        reserved = self._retired | {revision.failed_step}
        require(not any(step["step_id"] in reserved for step in output["steps"]),
                ErrorCode.INVALID_PLAN, "replan reused a retired step ID")
        return {**output, "steps": [*revision.original["steps"][:revision.completed_count], *output["steps"]]}


class DeterministicPlanner(_Planner):
    async def _candidate(self, state: RobotState, revision: _Revision | None,
                         repair_code: ErrorCode | None) -> dict:
        if revision is None:
            draft = default_draft(self.task_id, self._intent, self._policy,
                                  include_speech="speak" in self._validator.skills)
            if self._intent.object is not None and state["zone"] == self._intent.object.zone:
                draft["steps"] = draft["steps"][1:]
                draft["steps"][0]["depends_on"] = []
            return draft
        draft = deepcopy(revision.original)
        suffix = draft["steps"][revision.completed_count:]
        replacement = f"route-revision-{self._replans}"
        suffix[0]["step_id"] = replacement
        for step in suffix:
            step["depends_on"] = [replacement if item == revision.failed_step else item for item in step["depends_on"]]
        return {**draft, "steps": suffix}


class LLMPlanner(_Planner):
    _allows_repair = True

    def __init__(self, task_id: str, instruction: str, provider: ModelProvider, **options):
        super().__init__(task_id, instruction, **options)
        self._provider = provider

    async def _candidate(self, state: RobotState, revision: _Revision | None,
                         repair_code: ErrorCode | None) -> dict:
        require(self._model_calls < self._limits.max_calls, ErrorCode.INVALID_PLAN, "model call budget exhausted")
        context = {
            "task_id": self.task_id, "instruction": self._instruction,
            "mode": "replan" if revision is not None else "initial",
            "schema": self._validator.schema,
            "confirmed_subgoals": (
                revision.original["subgoals"] if revision is not None else
                default_draft(self.task_id, self._intent, self._policy)["subgoals"]
            ),
            "allowed_zones": sorted(self._policy.zones - self._unreachable),
            "allowed_surfaces": {surface: zone for surface, zone in self._policy.surface_zones.items()
                                 if zone not in self._unreachable},
            "known_objects": [{"reference": item.reference, "name": item.name, "zone_hint": item.zone}
                              for item in self._objects],
            "current_state": {"zone": state["zone"] if state["zone"] in self._policy.zones else None,
                              "battery": state["battery"], "holding": state["holding"] is not None,
                              "camera_online": state["camera_online"], "observed_at": state["observed_at"]},
        }
        if revision is not None:
            context["failure"] = {"error_code": revision.reason.value, "step_id": revision.failed_step}
            context["completed_steps"] = list(revision.completed_steps)
            context["remaining_steps"] = revision.original["steps"][revision.completed_count:]
            context["retired_step_ids"] = sorted(self._retired | {revision.failed_step})
        prompt = make_prompt(context, repair_code.value if repair_code else None)
        self._model_calls += 1
        try:
            text = await self._provider.complete(prompt)
        except ContractError:
            raise
        except Exception:
            raise ContractError(ErrorCode.BACKEND_FAILURE, "model provider failed") from None
        return decode_draft(text)
