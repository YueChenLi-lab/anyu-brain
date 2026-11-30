"""Paired, semantic fault injection on the existing offline Mock world."""

import asyncio
from dataclasses import replace
from random import Random

from anyu_brain.contracts import Outcome
from anyu_brain.mock import MockBackend
from anyu_brain.mock_runtime_backend import MockRuntimeBackend
from anyu_brain.mock_scenarios import Fault
from anyu_brain.runtime_backend import Feedback

PORT_FAULTS = frozenset({"network_timeout", "user_cancel"})
FAULTS = frozenset(fault.value for fault in Fault) | PORT_FAULTS | {"false_success"}


def _matches(fault, request):
    return fault is not None and fault["skill"] == request["skill"] and all(
        request["parameters"].get(key) == value for key, value in fault["match"].items()
    )


class TrialWorld(MockBackend):
    def __init__(self, task, seed):
        super().__init__()
        rng = Random(seed)
        self._home = replace(self._home, zone=rng.choice(("charging_area", "study")), battery=rng.randint(60, 85))
        self.fault = task.get("fault")
        self.hits = []
        self.launches = []

    def hit(self, request):
        if _matches(self.fault, request) and (self.fault["hits"] is None or len(self.hits) < self.fault["hits"]):
            kind = self.fault["kind"]
            self.hits.append({"kind": kind, "dispatch_index": len(self.launches), "step_id": request["step_id"]})
            return kind
        return None

    def _select_fault(self, request):
        if self.fault is None or self.fault["kind"] in PORT_FAULTS:
            return None
        kind = self.hit(request)
        return Fault(kind) if kind is not None and kind != "false_success" else None

    def _record(self, request, before, attempt, fault, *, diagnostic):
        if (not diagnostic and self.hits and self.hits[-1]["kind"] == "false_success"
                and self.hits[-1]["dispatch_index"] == len(self.launches) and attempt.status == Outcome.COMPLETED):
            # Simulate a valid-looking placement receipt with no actual release in the world.
            attempt = replace(attempt, home=replace(attempt.home, surfaces=before.surfaces, holding=before.holding))
        return super()._record(request, before, attempt, fault, diagnostic=diagnostic)


class TrialPort(MockRuntimeBackend):
    def __init__(self, world: TrialWorld):
        super().__init__(world)
        self.world = world
        self.cancel_signal = asyncio.Event()
        self._paused: asyncio.Task | None = None
        self._cancel_id: str | None = None

    async def execute(self, request, execution_id, feedback):
        self.world.launches.append({"skill": request["skill"], "step_id": request["step_id"], "id": execution_id})
        fault = self.world.fault
        kind = self.world.hit(request) if fault and fault["kind"] in PORT_FAULTS else None
        if kind == "user_cancel":
            # An accepted Mock call waits without mutating state while the operator cancels it.
            self._cancel_id = execution_id
            feedback(Feedback.ACCEPTED)
            self.cancel_signal.set()
            self._paused = asyncio.current_task()
            return await asyncio.Future()
        if kind == "network_timeout":
            # The Mock action already happened. The response is unavailable to the controller.
            def transport_feedback(value):
                if value != Feedback.RESULT:
                    feedback(value)

            await super().execute(request, execution_id, transport_feedback)
            self._paused = asyncio.current_task()
            return await asyncio.Future()
        return await super().execute(request, execution_id, feedback)

    async def cancel(self, execution_id):
        if execution_id == self._cancel_id and self._paused is not None:
            self._paused.cancel()
            await asyncio.gather(self._paused, return_exceptions=True)
            self._cancel_id = None
            return True
        return await super().cancel(execution_id)

    async def close(self):
        if self._paused is not None and not self._paused.done():
            self._paused.cancel()
            await asyncio.gather(self._paused, return_exceptions=True)
