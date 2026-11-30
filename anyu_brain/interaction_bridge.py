"""Connect text interactions to the one project Runtime in a Mock session."""

import asyncio
import sqlite3
from collections.abc import Callable
from itertools import count
from typing import NotRequired, TypedDict

from .contracts import SCHEMA_VERSION, ContractError, ErrorCode, Outcome, RobotState, TaskPlan
from .memory import MemoryStore
from .mock import MockBackend
from .mock_runtime_backend import MockRuntimeBackend
from .model_provider import ModelProvider
from .planner import DeterministicPlanner, LLMPlanner
from .planning_domain import MOCK_OBJECTS, Disposition, KnownObject, normalize
from .planning_memory import PlanningMemory
from .registry import SkillRegistry
from .runtime import FixedPlanner, Runtime, TaskReport
from .safety import MOCK_POLICY
from .schema import SKILL_SPECS, validate_shape
from .trace_logger import TraceLogger

STATUS_SKILL = "get_robot_state"
_STATUS_STEP = "read-state"
_STATUS_TEXTS = frozenset({"查询状态", "查看状态", "机器人状态", "查询机器人状态", STATUS_SKILL})
_STATUS_ONLY = frozenset({STATUS_SKILL})


class InteractionFeedback(TypedDict):
    mode: str
    task_id: str
    kind: str
    status: str
    error_code: str
    reply: str
    state: RobotState | None
    runtime: dict | None
    model_calls: int
    memory_status: NotRequired[str]


def is_status_text(text: object) -> bool:
    return type(text) is str and len(text) <= 512 and normalize(text) in _STATUS_TEXTS


class InteractionSession:
    """A single authority for both framework events and the status action."""

    def __init__(self, backend: MockBackend, *, status_only: bool = True, provider: ModelProvider | None = None,
                 on_trace: Callable[[dict[str, object]], None] | None = None, memory: MemoryStore | None = None):
        self._backend = backend
        self._runtime = Runtime(MockRuntimeBackend(backend), trace=TraceLogger(on_trace))
        self._status_registry = SkillRegistry()
        self._status_registry.register(STATUS_SKILL)
        self._provider = provider
        self._memory = memory
        self._status_only = status_only
        self._ids = count(1)
        self._active = asyncio.Lock()

    def known_objects(self) -> tuple[KnownObject, ...]:
        surfaces = self._backend.snapshot()["object_surfaces"]
        return tuple(
            KnownObject(item.reference, item.name, MOCK_POLICY.surface_zones[surfaces[item.reference]])
            for item in MOCK_OBJECTS if surfaces[item.reference] is not None
        )

    def runtime_trace(self) -> list[dict]:
        return self._runtime.trace.events()

    async def handle_text(self, text: object, *, task_id: str | None = None, cancel: asyncio.Event | None = None,
                          objects: tuple[KnownObject, ...] | None = None) -> InteractionFeedback:
        if is_status_text(text):
            return await self.get_robot_state()
        task_id = self._next_task() if task_id is None else task_id
        if type(text) is not str or not text.strip() or len(text) > 512:
            return self._feedback(task_id, "rejected", Outcome.REJECTED, ErrorCode.INVALID_ARGUMENT, "请输入有效文本。")
        if self._status_only:
            return self._feedback(task_id, "rejected", Outcome.REJECTED, ErrorCode.FORBIDDEN, "请发送“查询状态”。")
        if self._active.locked():
            return self._busy(task_id)
        async with self._active:
            objects = self.known_objects() if objects is None else objects
            memory = PlanningMemory(self._memory) if self._memory is not None else None
            if self._provider is None:
                planner = DeterministicPlanner(task_id, text, objects=objects, memory=memory)
            else:
                planner = LLMPlanner(task_id, text, self._provider, objects=objects, memory=memory)
            report = await self._runtime.run(
                task_id, planner, cancel=cancel, permissions=frozenset(SKILL_SPECS), replan=planner.replan,
            )
            decision = planner.latest_decision
            if report.verified_steps == () and decision is not None and decision.disposition != Disposition.PLAN:
                status = Outcome.COMPLETED if decision.disposition in {Disposition.CHAT, Disposition.ANSWER} else report.status
                return self._feedback(task_id, decision.disposition.value, status, decision.error_code,
                                      decision.reply or "", model_calls=planner.model_calls)
            if decision is not None and decision.disposition == Disposition.CLARIFY:
                reply = decision.reply or ""
            elif report.manual_review:
                reply = "请人工确认本次模拟任务状态。"
            else:
                reply = "模拟任务已完成。" if report.status == Outcome.COMPLETED else "模拟任务已停止。"
            feedback = self._feedback(task_id, "task", report.status, report.error_code, reply,
                                      report=report, model_calls=planner.model_calls)
            if self._memory is not None and report.placements:
                try:
                    self._memory.record_verified_task(report)
                except (ContractError, sqlite3.Error):
                    feedback["memory_status"] = "unavailable"
                    feedback["reply"] += " 本次位置记忆未保存。"
                else:
                    feedback["memory_status"] = "saved"
            return feedback

    async def get_robot_state(self) -> InteractionFeedback:
        task_id = self._next_task()
        if self._active.locked():
            return self._busy(task_id)
        async with self._active:
            plan: TaskPlan = {
                "schema_version": SCHEMA_VERSION, "task_id": task_id, "timestamp": self._backend.timestamp,
                "steps": [{
                    "step_id": _STATUS_STEP, "skill": STATUS_SKILL, "depends_on": [], "timeout_ms": 1000,
                    "parameters": {"category": "all"},
                }],
            }
            checked = self._status_registry.validate_plan(plan)
            report = await self._runtime.run(task_id, FixedPlanner(checked), permissions=_STATUS_ONLY)
            state = None
            if report.status == Outcome.COMPLETED and report.verified_steps == (_STATUS_STEP,):
                state = self._backend.snapshot()["robot"]
                validate_shape("RobotState", state)
            return self._feedback(task_id, "state", report.status, report.error_code,
                                  "已获取模拟状态。" if state is not None else "模拟状态未获验证。",
                                  state=state, report=report)

    def _next_task(self) -> str:
        return f"interaction-{next(self._ids)}"

    def _busy(self, task_id: str) -> InteractionFeedback:
        return self._feedback(task_id, "rejected", Outcome.REJECTED, ErrorCode.CAPABILITY_UNAVAILABLE,
                              "当前模拟任务仍在运行。")

    @staticmethod
    def _feedback(task_id: str, kind: str, status: Outcome, code: ErrorCode, reply: str, *,
                  state: RobotState | None = None, report: TaskReport | None = None,
                  model_calls: int = 0) -> InteractionFeedback:
        return {
            "mode": "mock", "task_id": task_id, "kind": kind, "status": status.value, "error_code": code.value,
            "reply": reply, "state": state, "runtime": report.summary() if report is not None else None,
            "model_calls": model_calls,
        }
