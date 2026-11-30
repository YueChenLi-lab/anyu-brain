"""The six-phase, single-dispatch task Runtime."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from itertools import count
from typing import Protocol

from .contracts import (
    ContractError, ErrorCode, ObjectObservation, Outcome, Phase, PlanStep,
    RobotState, SkillRequest, SkillResult, StateConsistency, TaskPlan,
)
from .recovery_policy import RecoveryAction, decide
from .runtime_backend import Feedback, Observation, RuntimeBackend
from .safety import MOCK_POLICY, SafetyPolicy, require
from .safety_guard import SafetyGuard
from .schema import SKILL_SPECS, validate_shape
from .trace_logger import TraceLogger
from .verifier import verify


class Planner(Protocol):
    async def propose(self, state: RobotState) -> TaskPlan: ...


class FixedPlanner:
    def __init__(self, plan: TaskPlan):
        self._plan = deepcopy(plan)

    async def propose(self, state: RobotState) -> TaskPlan:
        return deepcopy(self._plan)


Replanner = Callable[[tuple[PlanStep, ...], ErrorCode, RobotState], Awaitable[Sequence[PlanStep] | None]]

_TRANSITIONS = {
    None: {Phase.OBSERVE},
    Phase.OBSERVE: {Phase.PLAN, Phase.PREFLIGHT},
    Phase.PLAN: {Phase.PREFLIGHT},
    Phase.PREFLIGHT: {Phase.EXECUTE, Phase.RECOVER},
    Phase.EXECUTE: {Phase.VERIFY, Phase.RECOVER},
    Phase.VERIFY: {Phase.OBSERVE, Phase.RECOVER},
    Phase.RECOVER: {Phase.OBSERVE},
}
_ALL_SKILLS = frozenset(SKILL_SPECS)


@dataclass(frozen=True)
class RuntimeLimits:
    max_steps: int = 16
    task_timeout_ms: int = 5000
    recovery_budget: int = 1
    cancel_grace_ms: int = 100

    def __post_init__(self):
        for value, minimum in ((self.max_steps, 1), (self.task_timeout_ms, 1),
                               (self.recovery_budget, 0), (self.cancel_grace_ms, 1)):
            if type(value) is not int or value < minimum:
                raise ValueError("invalid Runtime limit")


@dataclass(frozen=True)
class VerifiedPlacement:
    step_id: str
    object_id: str
    zone: str
    surface: str
    observed_at: str


@dataclass(frozen=True)
class TaskReport:
    task_id: str
    status: Outcome
    error_code: ErrorCode
    state_consistency: StateConsistency
    verified_steps: tuple[str, ...]
    recoveries_used: int
    manual_review: bool
    placements: tuple[VerifiedPlacement, ...] = ()

    def summary(self) -> dict:
        fields = asdict(self)
        del fields["placements"]
        return fields


@dataclass(frozen=True)
class _Issue:
    status: Outcome
    code: ErrorCode
    consistency: StateConsistency = StateConsistency.UNVERIFIED
    result: SkillResult | None = None
    verification_failed: bool = False


class _Stop(Exception):
    def __init__(self, issue: _Issue):
        self.issue = issue


@dataclass
class _Task:
    task_id: str
    started: float
    deadline: float
    cancel: asyncio.Event
    cancel_waiter: asyncio.Task
    permissions: frozenset[str]
    phase: Phase | None = None
    step: PlanStep | None = None
    verified: list[str] = field(default_factory=list)
    observations: dict[str, ObjectObservation] = field(default_factory=dict)
    side_effect_steps: set[str] = field(default_factory=set)
    placements: dict[str, VerifiedPlacement] = field(default_factory=dict)
    recoveries: int = 0
    manual_review: bool = False


def _now() -> float:
    return asyncio.get_running_loop().time()


def _consume(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def _check_control(task: _Task) -> None:
    if task.cancel.is_set():
        raise _Stop(_Issue(Outcome.CANCELLED, ErrorCode.CANCELLED))
    if _now() >= task.deadline:
        raise _Stop(_Issue(Outcome.TIMED_OUT, ErrorCode.TIMEOUT))


async def _wait_stage(task: _Task, awaitable: Awaitable):
    operation = asyncio.ensure_future(awaitable)
    operation.add_done_callback(_consume)
    try:
        done, _ = await asyncio.wait(
            {operation, task.cancel_waiter}, timeout=max(0, task.deadline - _now()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        _check_control(task)
        if operation not in done:
            raise _Stop(_Issue(Outcome.TIMED_OUT, ErrorCode.TIMEOUT))
        if operation.cancelled():
            raise _Stop(_Issue(Outcome.FAILED, ErrorCode.BACKEND_FAILURE))
        return operation.result()
    finally:
        if not operation.done():
            operation.cancel()


class Runtime:
    """Own one backend for the lifetime of this Runtime, with one active task at a time."""

    def __init__(self, backend: RuntimeBackend, *, policy: SafetyPolicy = MOCK_POLICY,
                 limits: RuntimeLimits = RuntimeLimits(), trace: TraceLogger | None = None):
        self._backend = backend
        self._guard = SafetyGuard(policy)
        self._limits = limits
        self.trace = trace if trace is not None else TraceLogger()
        self._task_ids: set[str] = set()
        self._executions = count(1)
        self._running = False
        self._inflight: asyncio.Task | None = None
        self._blocked: ErrorCode | None = None

    async def run(self, task_id: str, planner: Planner, *, cancel: asyncio.Event | None = None,
                  permissions: frozenset[str] = _ALL_SKILLS, replan: Replanner | None = None) -> TaskReport:
        validate_shape("Identifier", task_id)
        if self._blocked is not None:
            return self._reject(task_id, self._blocked, manual_review=self._blocked == ErrorCode.STATE_UNAVAILABLE)
        if self._running or (self._inflight is not None and not self._inflight.done()):
            return self._reject(task_id, ErrorCode.CAPABILITY_UNAVAILABLE)
        if task_id in self._task_ids:
            return self._reject(task_id, ErrorCode.INVALID_ARGUMENT)
        allowed = frozenset(permissions)
        signal = cancel if cancel is not None else asyncio.Event()
        started = _now()
        task = _Task(task_id, started, started + self._limits.task_timeout_ms / 1000,
                     signal, asyncio.create_task(signal.wait()), allowed)
        self._task_ids.add(task_id)
        self._running = True
        try:
            observation = await self._observe(task)
            plan = await self._plan(task, planner, observation)
            index = 0
            first = True
            while index < len(plan["steps"]):
                task.step = plan["steps"][index]
                if not first:
                    observation = await self._observe(task)
                first = False
                issue = await self._step(task, observation)
                if issue is None:
                    task.verified.append(task.step["step_id"])
                    index += 1
                else:
                    plan = await self._recover(task, plan, index, issue, replan)
            return self._finish(task, _Issue(Outcome.COMPLETED, ErrorCode.OK, StateConsistency.CONSISTENT))
        except _Stop as stop:
            return self._finish(task, stop.issue)
        except asyncio.CancelledError:
            self._finish(task, _Issue(
                Outcome.UNKNOWN if task.manual_review else Outcome.CANCELLED,
                ErrorCode.EXECUTION_UNKNOWN if task.manual_review else ErrorCode.CANCELLED,
                StateConsistency.UNKNOWN if task.manual_review else StateConsistency.UNVERIFIED,
            ))
            raise
        finally:
            task.cancel_waiter.cancel()
            self._running = False

    def _reject(self, task_id: str, code: ErrorCode, *, manual_review: bool = False) -> TaskReport:
        consistency = StateConsistency.UNKNOWN if manual_review else StateConsistency.UNVERIFIED
        self.trace.record(task_id, None, 0, status=Outcome.REJECTED, code=code, consistency=consistency,
                          recovery="manual_review" if manual_review else None)
        return TaskReport(task_id, Outcome.REJECTED, code, consistency, (), 0, manual_review)

    def _finish(self, task: _Task, issue: _Issue) -> TaskReport:
        if issue.code == ErrorCode.ESTOP_ACTIVE:
            self._blocked = ErrorCode.ESTOP_ACTIVE
        elif task.manual_review:
            self._blocked = ErrorCode.STATE_UNAVAILABLE
        task.phase = None
        self._record(task, task.started, issue=issue, recovery="manual_review" if task.manual_review else None)
        return TaskReport(task.task_id, issue.status, issue.code, issue.consistency, tuple(task.verified),
                          task.recoveries, task.manual_review,
                          tuple(task.placements.values()) if issue.status == Outcome.COMPLETED else ())

    def _enter(self, task: _Task, phase: Phase) -> float:
        if phase not in _TRANSITIONS[task.phase]:
            raise RuntimeError("invalid Runtime phase transition")
        task.phase = phase
        return _now()

    def _record(self, task: _Task, started: float, *, issue: _Issue | None = None, **fields) -> None:
        if issue is not None:
            fields.update(status=issue.status, code=issue.code, consistency=issue.consistency)
        self.trace.record(
            task.task_id, task.phase, int((_now() - started) * 1000),
            step_id=task.step["step_id"] if task.step is not None else None,
            skill=task.step["skill"] if task.step is not None else None, **fields,
        )

    async def _read(self, task: _Task, execution_id: str | None = None) -> Observation:
        _check_control(task)
        try:
            observation = await _wait_stage(task, self._backend.observe(task.task_id, execution_id))
            observation = replace(
                observation, state=deepcopy(observation.state), evidence=deepcopy(observation.evidence),
                object_observation=deepcopy(observation.object_observation),
                object_surfaces=dict(observation.object_surfaces) if observation.object_surfaces is not None else None,
            )
            context = self._guard.context(observation, self._backend.now, task.permissions, task.cancel.is_set())
            self._guard.check_state(context)
        except _Stop:
            raise
        except ContractError as error:
            raise _Stop(_Issue(Outcome.REJECTED, error.error_code)) from error
        except Exception as error:
            raise _Stop(_Issue(Outcome.REJECTED, ErrorCode.STATE_UNAVAILABLE)) from error
        return observation

    async def _observe(self, task: _Task) -> Observation:
        started = self._enter(task, Phase.OBSERVE)
        try:
            observation = await self._read(task)
        except _Stop as stop:
            self._record(task, started, issue=stop.issue)
            raise
        self._record(task, started, state=observation.state, consistency=StateConsistency.CONSISTENT)
        return observation

    async def _plan(self, task: _Task, planner: Planner, observation: Observation) -> TaskPlan:
        started = self._enter(task, Phase.PLAN)
        try:
            _check_control(task)
            candidate = await _wait_stage(task, planner.propose(deepcopy(observation.state)))
            plan = self._guard.validate_plan(candidate, task.task_id, self._limits.max_steps)
        except _Stop as stop:
            self._record(task, started, issue=stop.issue)
            raise
        except Exception as error:
            code = error.error_code if isinstance(error, ContractError) else ErrorCode.INVALID_PLAN
            issue = _Issue(Outcome.REJECTED, code)
            self._record(task, started, issue=issue)
            raise _Stop(issue) from error
        self._record(task, started)
        return plan

    async def _step(self, task: _Task, before: Observation) -> _Issue | None:
        started = self._enter(task, Phase.PREFLIGHT)
        execution_id = f"execute-{next(self._executions)}"
        try:
            _check_control(task)
            require(task.step["step_id"] not in task.side_effect_steps, ErrorCode.INVALID_PLAN,
                    "a dispatched side-effecting step cannot be repeated")
            context = self._guard.context(before, self._backend.now, task.permissions, task.cancel.is_set())
            request = self._guard.prepare(
                task.task_id, task.step, execution_id, int((task.deadline - _now()) * 1000),
                context, task.observations,
            )
        except (_Stop, ContractError) as error:
            issue = error.issue if isinstance(error, _Stop) else _Issue(
                Outcome.TIMED_OUT if error.error_code == ErrorCode.TIMEOUT else Outcome.REJECTED, error.error_code,
            )
            self._record(task, started, issue=issue, state=before.state)
            return issue
        self._record(task, started, state=before.state, consistency=StateConsistency.CONSISTENT)
        result = await self._execute(task, request, execution_id)
        if isinstance(result, _Issue):
            return result
        if result["status"] != Outcome.COMPLETED:
            return _Issue(Outcome(result["status"]), ErrorCode(result["error_code"]),
                          StateConsistency(result["state_consistency"]), result)
        return await self._verify(task, request, result, before, execution_id)

    async def _cancel(self, execution_id: str, skill: str) -> bool:
        if not self._guard.registry.lookup(skill).cancellable:
            return False
        operation = asyncio.create_task(self._backend.cancel(execution_id))
        operation.add_done_callback(_consume)
        try:
            done, _ = await asyncio.wait({operation}, timeout=self._limits.cancel_grace_ms / 1000)
            return operation in done and not operation.cancelled() and operation.result() is True
        except Exception:
            return False
        finally:
            if not operation.done():
                operation.cancel()

    async def _execute(self, task: _Task, request: SkillRequest, execution_id: str) -> SkillResult | _Issue:
        started = self._enter(task, Phase.EXECUTE)
        feedback: list[Feedback] = []
        ack = None
        try:
            _check_control(task)
        except _Stop as stop:
            self._record(task, started, issue=stop.issue, dispatched=False)
            return stop.issue

        def on_feedback(value: Feedback) -> None:
            if isinstance(value, Feedback) and value not in feedback:
                feedback.append(value)

        deadline = min(task.deadline, _now() + request["timeout_ms"] / 1000)
        launched = False

        async def dispatch() -> SkillResult:
            nonlocal launched
            _check_control(task)
            if _now() >= deadline:
                raise _Stop(_Issue(Outcome.TIMED_OUT, ErrorCode.TIMEOUT))
            if not self._guard.registry.lookup(request["skill"]).read_only:
                task.side_effect_steps.add(request["step_id"])
            launched = True
            return await self._backend.execute(deepcopy(request), execution_id, on_feedback)

        operation = asyncio.create_task(dispatch())
        self._inflight = operation
        operation.add_done_callback(_consume)
        try:
            done, _ = await asyncio.wait(
                {operation, task.cancel_waiter}, timeout=max(0, deadline - _now()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not launched:
                operation.cancel()
                value = (_Issue(Outcome.CANCELLED, ErrorCode.CANCELLED) if task.cancel.is_set() else
                         _Issue(Outcome.TIMED_OUT, ErrorCode.TIMEOUT))
            elif task.cancel.is_set() or operation not in done or _now() >= deadline:
                cancelled = task.cancel.is_set()
                ack = await self._cancel(execution_id, request["skill"])
                if cancelled:
                    issue = (_Issue(Outcome.CANCELLED, ErrorCode.CANCELLED) if ack else
                             _Issue(Outcome.UNKNOWN, ErrorCode.CANCEL_UNCONFIRMED, StateConsistency.UNKNOWN))
                else:
                    issue = _Issue(Outcome.TIMED_OUT, ErrorCode.TIMEOUT, StateConsistency.UNKNOWN)
                value = issue
            elif operation.cancelled():
                value = _Issue(Outcome.UNKNOWN, ErrorCode.EXECUTION_UNKNOWN, StateConsistency.UNKNOWN)
            else:
                value = self._guard.registry.validate_result(operation.result(), request)
        except asyncio.CancelledError:
            if launched:
                task.manual_review = True
                self._blocked = ErrorCode.STATE_UNAVAILABLE
                ack = await self._cancel(execution_id, request["skill"])
                interruption = _Issue(Outcome.UNKNOWN, ErrorCode.EXECUTION_UNKNOWN, StateConsistency.UNKNOWN)
            else:
                operation.cancel()
                interruption = _Issue(Outcome.CANCELLED, ErrorCode.CANCELLED)
            self._record(task, started, issue=interruption, execution_id=execution_id, feedback=tuple(feedback),
                         timeout_ms=request["timeout_ms"], cancel_confirmed=ack, dispatched=launched)
            raise
        except Exception:
            value = _Issue(Outcome.UNKNOWN, ErrorCode.EXECUTION_UNKNOWN, StateConsistency.UNKNOWN)
        issue = value if isinstance(value, _Issue) else _Issue(
            Outcome(value["status"]), ErrorCode(value["error_code"]), StateConsistency(value["state_consistency"]),
        )
        if ack is None and not isinstance(value, _Issue):
            if issue.status == Outcome.CANCELLED:
                ack = True
            elif issue.code == ErrorCode.CANCEL_UNCONFIRMED:
                ack = False
        self._record(task, started, issue=issue, execution_id=execution_id, feedback=tuple(feedback),
                     timeout_ms=request["timeout_ms"], cancel_confirmed=ack, dispatched=launched)
        return value

    async def _verify(self, task: _Task, request: SkillRequest, result: SkillResult,
                      before: Observation, execution_id: str) -> _Issue | None:
        started = self._enter(task, Phase.VERIFY)
        after = None
        try:
            after = await self._read(task, execution_id)
            confirmed = verify(request, result, before.state, after, self._backend.now, self._guard.policy)
            _check_control(task)
        except asyncio.CancelledError:
            if not self._guard.registry.lookup(request["skill"]).read_only:
                task.manual_review = True
            raise
        except Exception as error:
            code = ErrorCode.STATE_UNAVAILABLE
            if isinstance(error, _Stop):
                code = error.issue.code
            elif isinstance(error, ContractError):
                code = error.error_code
            status = {ErrorCode.CANCELLED: Outcome.CANCELLED, ErrorCode.TIMEOUT: Outcome.TIMED_OUT}.get(
                code, Outcome.FAILED,
            )
            issue = _Issue(status, code, verification_failed=True)
            self._record(task, started, issue=issue, execution_id=execution_id,
                         state=after.state if after else None, evidence=after.evidence if after else ())
            return issue
        if confirmed is not None:
            task.observations[request["step_id"]] = deepcopy(confirmed)
        if request["skill"] == "place_object":
            object_id = before.state["holding"]
            task.placements[object_id] = VerifiedPlacement(
                request["step_id"], object_id, after.state["zone"], request["parameters"]["target_surface"],
                after.state["observed_at"],
            )
        elif request["skill"] == "pick_object":
            task.placements.pop(request["parameters"]["object_id"], None)
        self._record(task, started, state=after.state, execution_id=execution_id, evidence=after.evidence,
                     consistency=StateConsistency.CONSISTENT, status=Outcome.COMPLETED)
        return None

    async def _recover(self, task: _Task, plan: TaskPlan, index: int, issue: _Issue,
                       replan: Replanner | None) -> TaskPlan:
        started = self._enter(task, Phase.RECOVER)
        spec = self._guard.registry.lookup(task.step["skill"])
        action = decide(spec, issue.status, issue.code, issue.result,
                        verification_failed=issue.verification_failed,
                        remaining=self._limits.recovery_budget - task.recoveries, can_replan=replan is not None)
        if issue.result is None and not issue.verification_failed and issue.status == Outcome.TIMED_OUT:
            # A pre-dispatch deadline does not leave an uncertain physical execution.
            if issue.consistency != StateConsistency.UNKNOWN:
                action = RecoveryAction.STOP
        if action == RecoveryAction.MANUAL_REVIEW:
            task.manual_review = True
        if action not in {RecoveryAction.RETRY_READ, RecoveryAction.REPLAN}:
            self._record(task, started, issue=issue, recovery=action.value)
            raise _Stop(issue)
        task.recoveries += 1
        if action == RecoveryAction.RETRY_READ:
            self._record(task, started, issue=issue, recovery=action.value)
            return plan

        try:
            observation = await self._read(task)
            suffix = await _wait_stage(task, replan(
                deepcopy(tuple(plan["steps"][index:])), issue.code, deepcopy(observation.state),
            ))
            if suffix is None:
                self._record(task, started, issue=issue, recovery="replan_declined")
                raise _Stop(issue)
            candidate = self._guard.validate_plan(
                {**plan, "steps": [*plan["steps"][:index], *suffix]}, task.task_id, self._limits.max_steps,
            )
            require(len(candidate["steps"]) > index and all(
                step["step_id"] not in task.side_effect_steps for step in candidate["steps"][index:]
            ), ErrorCode.INVALID_PLAN, "revised suffix must replace the failed motion step")
        except _Stop as stop:
            if stop.issue is not issue:
                self._record(task, started, issue=stop.issue, recovery="replan_stopped")
            raise
        except Exception as error:
            code = error.error_code if isinstance(error, ContractError) else ErrorCode.INVALID_PLAN
            rejected = _Issue(Outcome.REJECTED, code)
            self._record(task, started, issue=rejected, recovery="replan_rejected")
            raise _Stop(rejected) from error
        self._record(task, started, issue=issue, recovery=action.value)
        return candidate
