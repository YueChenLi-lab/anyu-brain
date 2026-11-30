"""Server-side P08 Mock semantics shared by native ROS and wire-only tests."""

from dataclasses import replace
from datetime import timedelta
from enum import StrEnum
from itertools import count
from threading import Lock

from .contracts import SCHEMA_VERSION, ErrorCode, Outcome
from .mock import MockBackend
from .ros2_protocol import (
    ACTION_SKILLS, STATE_SKILL, Invocation, Reply, SampleCall, SampleReply,
    empty_result, encode, mock_namespace, pack_result, timestamp, wall_time,
)
from .safety import require
from .schema import SKILL_SPECS, parse_timestamp


class WireFault(StrEnum):
    NONE = "none"
    MISSING_OBSERVE = "missing_observe"
    GOAL_REJECTED = "goal_rejected"
    NO_FEEDBACK = "no_feedback"
    TIMEOUT = "timeout"
    CONFIRM_CANCEL = "confirm_cancel"
    CANCEL_UNCONFIRMED = "cancel_unconfirmed"
    CONFLICTING_STATE = "conflicting_state"
    STALE_STATE = "stale_state"


class MockEndpoint:
    def __init__(self, mock_id: str, fault: WireFault = WireFault.NONE):
        mock_namespace(mock_id)
        self.mock_id, self.fault = mock_id, WireFault(fault)
        self.backend = MockBackend()
        self._read_ids = count(1)
        self._lock = Lock()
        self._seen_goals: set[str] = set()
        self._admitted: Invocation | None = None

    def admit(self, call: Invocation) -> bool:
        with self._lock:
            call.check(self.mock_id, ACTION_SKILLS)
            if (self.fault == WireFault.GOAL_REJECTED or self._admitted is not None
                    or call.execution_id in self._seen_goals):
                return False
            self._seen_goals.add(call.execution_id)
            self._admitted = call
            return True

    def run(self, call: Invocation) -> Reply:
        with self._lock:
            request = call.check(self.mock_id, ACTION_SKILLS)
            require(self._admitted == call, ErrorCode.FORBIDDEN, "goal was not admitted")
            self._admitted = None
            result = self.backend.execute(request)
            return pack_result(self.mock_id, result, stopped=result["status"] == Outcome.CANCELLED)

    def query(self, call: Invocation) -> Reply:
        with self._lock:
            request = call.check(self.mock_id, frozenset({STATE_SKILL}))
            require(self._admitted is None, ErrorCode.CAPABILITY_UNAVAILABLE, "Mock action owns the skill slot")
            return pack_result(self.mock_id, self.backend.execute(request), service=True)

    def stopped(self, call: Invocation) -> Reply:
        """Called only before the Mock world has been mutated by this invocation."""
        with self._lock:
            request = call.check(self.mock_id, ACTION_SKILLS)
            require(self._admitted == call, ErrorCode.FORBIDDEN, "goal was not admitted")
            self._admitted = None
            result = empty_result(request, parse_timestamp(self.backend.timestamp), Outcome.CANCELLED, ErrorCode.CANCELLED)
            return pack_result(self.mock_id, result, stopped=True)

    def observe(self, call: SampleCall) -> SampleReply:
        with self._lock:
            call.check(self.mock_id)
            completed = None
            if call.execution_id:
                executed = [event for event in self.backend.events() if not event["diagnostic"]]
                if executed:
                    latest = executed[-1]
                    if (latest["request_id"], latest["task_id"], latest["status"], latest["dispatched"]) == (
                        call.execution_id, call.task_id, Outcome.COMPLETED, True,
                    ):
                        completed = latest
                if completed is None:
                    return SampleReply(call, timestamp(wall_time()), "")
            result = self.backend.observe_state({
                "schema_version": SCHEMA_VERSION, "task_id": call.task_id, "step_id": "observe",
                "request_id": f"ros-observe-{next(self._read_ids)}", "skill": STATE_SKILL,
                "timestamp": self.backend.timestamp, "timeout_ms": 1000, "parameters": {"category": "all"},
            })
            snapshot = self.backend.snapshot()
            state = snapshot["robot"]
            if completed is not None and self.fault == WireFault.CONFLICTING_STATE:
                state["state_consistency"] = "conflicting"
            if self.fault == WireFault.STALE_STATE:
                state["observed_at"] = timestamp(parse_timestamp(snapshot["timestamp"]) - timedelta(seconds=10))
            return SampleReply(call, timestamp(wall_time()), encode({
                "clock_at": snapshot["timestamp"], "state": state, "available_skills": sorted(SKILL_SPECS),
                "evidence": result["evidence"], "object_observation": snapshot["object_observation"],
                "object_surfaces": snapshot["object_surfaces"],
                "speech_finished": True if completed is not None and completed["skill"] == "speak" else None,
            }))

    @property
    def feedback_enabled(self) -> bool:
        return self.fault != WireFault.NO_FEEDBACK

    @property
    def delay(self) -> float:
        if self.fault in {WireFault.TIMEOUT, WireFault.CONFIRM_CANCEL, WireFault.CANCEL_UNCONFIRMED}:
            return 1.0
        return 0.03
