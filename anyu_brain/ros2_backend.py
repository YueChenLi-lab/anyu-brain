"""Translate the proposed ROS Mock endpoints to the existing RuntimeBackend port."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from uuid import uuid4

from .contracts import ErrorCode, Outcome, SkillRequest, SkillResult
from .ros2_protocol import (
    ACTION_SKILLS, STATE_SKILL, Invocation, Progress, Reply, SampleCall, SampleReply, Terminal,
    empty_result, encode, mock_namespace, unpack_observation, unpack_result, wall_time,
)
from .runtime_backend import Feedback, Observation
from .safety import MOCK_POLICY, require
from .schema import parse_timestamp, validate_shape


class Goal(Protocol):
    async def result(self) -> Reply: ...
    async def request_cancel(self) -> bool: ...


class MockTransport(Protocol):
    def observe_ready(self) -> bool: ...
    def connected_skills(self) -> frozenset[str]: ...
    async def observe(self, call: SampleCall) -> SampleReply: ...
    async def query(self, call: Invocation) -> Reply: ...
    async def start(self, call: Invocation, feedback: Callable[[Progress], None]) -> Goal | None: ...


@dataclass
class _Pending:
    call: Invocation
    request: SkillRequest
    accepted: asyncio.Task
    terminal: asyncio.Task | None = None

    async def wait_terminal(self, goal: Goal) -> Reply:
        if self.terminal is None:
            self.terminal = asyncio.create_task(goal.result())
        return await asyncio.shield(self.terminal)


class Ros2MockBackend:
    """Only the P08 local Mock transport can be selected by the composition root."""

    def __init__(self, transport: MockTransport, mock_id: str, *, clock: Callable[[], datetime] = wall_time):
        mock_namespace(mock_id)
        self._transport, self._mock_id, self._wall_clock = transport, mock_id, clock
        self._clock: datetime | None = None
        self._sample_received_at: float | None = None
        self._skills: frozenset[str] = frozenset()
        self._active: _Pending | None = None
        self._quarantined = False

    @property
    def now(self) -> datetime:
        return self._clock if self._clock is not None else self._wall_clock()

    async def wait_ready(self, seconds: float) -> bool:
        deadline = asyncio.get_running_loop().time() + seconds
        while asyncio.get_running_loop().time() < deadline:
            if self._transport.observe_ready() and self._transport.connected_skills() == ACTION_SKILLS | {STATE_SKILL}:
                return True
            await asyncio.sleep(0.025)
        return False

    async def observe(self, task_id: str, execution_id: str | None = None) -> Observation:
        self._sample_received_at = None
        self._skills = frozenset()
        if self._quarantined:
            return Observation(None, frozenset())
        try:
            if not self._transport.observe_ready():
                return Observation(None, frozenset())
            call = SampleCall(self._mock_id, uuid4().hex, task_id, execution_id or "")
            reply = await asyncio.wait_for(self._transport.observe(call), 0.6)
            require(reply.call == call, ErrorCode.INVALID_ARGUMENT, "observation correlation mismatch")
            validate_shape("Timestamp", reply.sent_at)
            age = self._wall_clock() - parse_timestamp(reply.sent_at)
            require(timedelta(0) <= age <= MOCK_POLICY.state_max_age, ErrorCode.STALE_STATE, "stale wire snapshot")
            clock, observation = unpack_observation(reply.snapshot_json, self._transport.connected_skills())
            require(self._clock is None or self._clock <= clock, ErrorCode.STALE_STATE, "simulation clock regressed")
            self._clock = clock
            self._sample_received_at = asyncio.get_running_loop().time()
            self._skills = observation.available_skills
            return observation
        except Exception:
            return Observation(None, frozenset())

    async def execute(self, request: SkillRequest, execution_id: str, feedback: Callable[[Feedback], None]) -> SkillResult:
        skill = request["skill"]
        received = self._sample_received_at
        if (self._quarantined or self._active is not None or received is None
                or asyncio.get_running_loop().time() - received > MOCK_POLICY.state_max_age.total_seconds()
                or skill not in self._skills or skill not in self._transport.connected_skills()):
            return empty_result(request, self.now, Outcome.REJECTED, ErrorCode.CAPABILITY_UNAVAILABLE)

        call = Invocation(self._mock_id, execution_id, encode(request))
        call.check(self._mock_id, ACTION_SKILLS | {STATE_SKILL})

        def on_progress(progress: Progress) -> None:
            if (self._active is not None and self._active.call == call
                    and progress == Progress(self._mock_id, execution_id, "running")):
                feedback(Feedback.ACCEPTED)

        try:
            if skill == STATE_SKILL:
                reply = await self._transport.query(call)
            else:
                pending = _Pending(call, request, asyncio.create_task(self._transport.start(call, on_progress)))
                self._active = pending
                goal = await asyncio.shield(pending.accepted)
                if goal is None:
                    return empty_result(request, self.now, Outcome.REJECTED, ErrorCode.CAPABILITY_UNAVAILABLE)
                reply = await pending.wait_terminal(goal)
            result = unpack_result(reply, call, request)
            if result["status"] in {Outcome.TIMED_OUT, Outcome.UNKNOWN}:
                self._quarantined = True
            feedback(Feedback.RESULT)
            return result
        except asyncio.CancelledError:
            self._quarantined = True
            if self._active is not None:
                self._active.accepted.cancel()
                if self._active.terminal is not None:
                    self._active.terminal.cancel()
            raise
        except Exception:
            self._quarantined = True
            return empty_result(request, self.now, Outcome.UNKNOWN, ErrorCode.EXECUTION_UNKNOWN)
        finally:
            self._active = None

    async def cancel(self, execution_id: str) -> bool:
        pending = self._active
        if pending is None or execution_id != pending.call.execution_id:
            return False
        try:
            goal = await asyncio.shield(pending.accepted)
            if goal is not None and await goal.request_cancel():
                reply = await pending.wait_terminal(goal)
                result = unpack_result(reply, pending.call, pending.request)
                if reply.terminal == Terminal.CANCELED and result["status"] == Outcome.CANCELLED:
                    return True
        except asyncio.CancelledError:
            self._quarantined = True
            raise
        except Exception:
            pass
        self._quarantined = True
        return False
