"""Adapt the deterministic in-process Mock to the async Runtime interface."""

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime
from itertools import count
from typing import cast

from .contracts import SCHEMA_VERSION, ErrorCode, ObjectObservation, RobotState, SkillRequest, SkillResult
from .mock import MockBackend
from .runtime_backend import Feedback, Observation
from .schema import SKILL_SPECS, parse_timestamp


class MockRuntimeBackend:
    def __init__(self, backend: MockBackend):
        self._mock = backend
        self._reads = count(1)
        self._pending: set[str] = set()

    @property
    def now(self) -> datetime:
        return parse_timestamp(self._mock.timestamp)

    async def observe(self, task_id: str, execution_id: str | None = None) -> Observation:
        await asyncio.sleep(0)
        result = self._mock.observe_state({
            "schema_version": SCHEMA_VERSION, "task_id": task_id, "step_id": "observe",
            "request_id": f"observe-{next(self._reads)}", "skill": "get_robot_state",
            "timestamp": self._mock.timestamp, "timeout_ms": 1000, "parameters": {"category": "all"},
        })
        if result["error_code"] != ErrorCode.OK:
            return Observation(None, frozenset())
        snapshot = self._mock.snapshot()
        speech = None if execution_id is None else any(
            event["request_id"] == execution_id and event["skill"] == "speak"
            and event["dispatched"] and event["status"] == "completed"
            for event in self._mock.events()
        )
        return Observation(
            cast(RobotState, result["data"]), frozenset(SKILL_SPECS), tuple(result["evidence"]),
            cast(ObjectObservation | None, snapshot["object_observation"]),
            cast(Mapping[str, str | None], snapshot["object_surfaces"]), speech,
        )

    async def execute(self, request: SkillRequest, execution_id: str,
                      feedback: Callable[[Feedback], None]) -> SkillResult:
        self._pending.add(execution_id)
        try:
            feedback(Feedback.ACCEPTED)
            await asyncio.sleep(0)
            if execution_id not in self._pending:
                return {
                    **{field: request[field] for field in ("schema_version", "task_id", "step_id", "request_id", "skill")},
                    "timestamp": self._mock.timestamp, "status": "cancelled", "error_code": "CANCELLED",
                    "message": "", "state_consistency": "unverified", "recoverability": "none",
                    "evidence": [], "data": None,
                }
            result = self._mock.execute(request)
            feedback(Feedback.RESULT)
            return result
        finally:
            self._pending.discard(execution_id)

    async def cancel(self, execution_id: str) -> bool:
        if execution_id not in self._pending:
            return False
        self._pending.remove(execution_id)
        return True
