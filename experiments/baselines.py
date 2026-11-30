"""Offline replay baselines and experiment-only Runtime feature switches."""

import json
from copy import deepcopy
from dataclasses import replace

from anyu_brain.contracts import SCHEMA_VERSION, ContractError, ErrorCode, Outcome, Phase, StateConsistency
from anyu_brain.planner import DeterministicPlanner, LLMPlanner
from anyu_brain.planning_domain import MOCK_OBJECTS, PlanningLimits
from anyu_brain.runtime import FixedPlanner, Runtime, RuntimeLimits, _Issue, _Stop, _check_control, _wait_stage
from anyu_brain.runtime_demo import toy_plan
from anyu_brain.safety import require

from .world import TrialPort


class ToolReplay:
    """One structured tool call per response, keyed by the preceding tool result."""

    def __init__(self, task_id, responses, budget):
        self.task_id, self.responses, self.budget = task_id, responses, budget
        self.calls = 0

    async def propose(self, state):
        first = self._next(None)
        require(first is not None, ErrorCode.INVALID_PLAN, "tool stream has no initial action")
        return {"schema_version": SCHEMA_VERSION, "task_id": self.task_id, "timestamp": state["observed_at"],
                "steps": [first]}

    async def after(self, result):
        require(result is not None and result["status"] == Outcome.COMPLETED, ErrorCode.INVALID_PLAN,
                "tool stream cannot proceed without its previous result")
        return self._next(result["step_id"])

    def _next(self, previous):
        require(self.calls < self.budget["max_model_calls"], ErrorCode.INVALID_PLAN, "tool replay limit exceeded")
        self.calls += 1
        entry = self.responses.get(previous or "start")
        if entry == {"done": True}:
            return None
        require(type(entry) is dict and entry.keys() == {"step_id", "skill", "parameters"},
                ErrorCode.INVALID_PLAN, "expected one tool call")
        return {**deepcopy(entry), "depends_on": [previous] if previous is not None else [],
                "timeout_ms": self.budget["step_timeout_ms"]}


class PlanReplay:
    """Replay one fixed P04 draft through the actual LLMPlanner schema validator."""

    def __init__(self, draft):
        self.draft = draft
        self.calls = 0

    async def complete(self, prompt):
        require(self.calls == 0, ErrorCode.INVALID_PLAN, "only a single plan response is available")
        self.calls += 1
        context = json.loads(prompt.data)
        return json.dumps({**self.draft, "task_id": context["task_id"]}, ensure_ascii=False)


def make_policy(settings, task_id, instruction, timestamp, replay, budget):
    policy = settings["policy"]
    if policy == "fixed":
        return FixedPlanner(toy_plan(timestamp, task_id)), None
    if policy == "tool_replay":
        stream = ToolReplay(task_id, replay["tool_responses"], budget)
        return stream, stream
    limits = PlanningLimits(max_steps=budget["max_steps"], max_calls=budget["max_model_calls"], max_repairs=0,
                            max_replans=budget["max_recoveries"] if settings["recover"] else 0)
    if policy == "plan_replay":
        provider = PlanReplay(replay["one_shot_plan"])
        return LLMPlanner(task_id, instruction, provider, objects=MOCK_OBJECTS, limits=limits), provider
    return DeterministicPlanner(task_id, instruction, objects=MOCK_OBJECTS, limits=limits), None


class TrialRuntime(Runtime):
    """Reuse the real guard, execution and recovery while making ablations explicit."""

    def __init__(self, backend, settings, budget, replay=None):
        if not isinstance(backend, TrialPort):
            raise TypeError("experimental Runtime requires the in-process Mock trial port")
        limits = RuntimeLimits(max_steps=budget["max_steps"], task_timeout_ms=budget["task_timeout_ms"],
                               recovery_budget=budget["max_recoveries"] if settings["recover"] else 0,
                               cancel_grace_ms=budget["cancel_grace_ms"])
        super().__init__(backend, limits=limits)
        self._verify_general = settings["verify"]
        self._timeout_ms = budget["step_timeout_ms"]
        self._replay = replay
        self._stream = replay if isinstance(replay, ToolReplay) else None
        self._live_plan = None
        self._previous_result = None
        self._skips = set()
        self.proposals = []

    def _proposal(self, accepted, code=ErrorCode.OK):
        self.proposals.append({"kind": "tool" if self._stream else "plan", "accepted": accepted, "error_code": code})

    async def _plan(self, task, planner, observation):
        received = False

        class Tracked:
            async def propose(self, state):
                nonlocal received
                candidate = await planner.propose(state)
                received = True
                return candidate

        try:
            plan = await super()._plan(task, Tracked(), observation)
        except _Stop as stop:
            rejected_draft = any(record.disposition.value == "rejected" for record in getattr(planner, "history", ()))
            if (stop.issue.status == Outcome.REJECTED
                    and (received or rejected_draft or (self._replay is not None and self._replay.calls))):
                self._proposal(False, stop.issue.code)
            raise
        self._proposal(True)
        self._live_plan = plan
        return plan

    async def _step(self, task, before):
        if self._timeout_ms < task.step["timeout_ms"]:
            task.step = {**task.step, "timeout_ms": self._timeout_ms}
        issue = await super()._step(task, before)
        if issue is None and self._stream is not None:
            previous_calls = self._stream.calls
            try:
                step = await _wait_stage(task, self._stream.after(self._previous_result))
                if step is not None:
                    updated = {**self._live_plan, "steps": [*self._live_plan["steps"], step]}
                    approved = self._guard.validate_plan(updated, task.task_id, self._limits.max_steps)
                    self._live_plan["steps"] = approved["steps"]
                    self._proposal(True)
            except ContractError as error:
                if self._stream.calls > previous_calls:
                    self._proposal(False, error.error_code)
                raise _Stop(_Issue(Outcome.REJECTED, error.error_code)) from error
        return issue

    async def _execute(self, task, request, execution_id):
        result = await super()._execute(task, request, execution_id)
        self._previous_result = result if isinstance(result, dict) else None
        return result

    async def _verify(self, task, request, result, before, execution_id):
        if self._verify_general or request["skill"] == "find_object":
            return await super()._verify(task, request, result, before, execution_id)
        self._enter(task, Phase.VERIFY)
        _check_control(task)
        self._skips.add(request["step_id"])
        return None

    def _finish(self, task, issue):
        if self._skips and issue.status == Outcome.COMPLETED:
            issue = replace(issue, consistency=StateConsistency.UNVERIFIED)
        report = super()._finish(task, issue)
        return replace(report, verified_steps=tuple(step for step in report.verified_steps if step not in self._skips))
