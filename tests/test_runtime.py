import asyncio
import json
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from anyu_brain.contracts import ErrorCode, Outcome, StateConsistency
from anyu_brain.mock import MockBackend
from anyu_brain.mock_runtime_backend import MockRuntimeBackend
from anyu_brain.runtime import FixedPlanner, Runtime, RuntimeLimits
from anyu_brain.runtime_backend import Feedback
from anyu_brain.runtime_demo import toy_plan


def _plan(mock, task_id="task-1", *, first_only=False):
    plan = toy_plan(mock.timestamp, task_id)
    if first_only:
        plan["steps"] = plan["steps"][:1]
    return plan


def _result(request, status, code, *, data=None, recoverability="none", state="consistent", evidence=()):
    return {
        **{key: request[key] for key in ("schema_version", "task_id", "step_id", "request_id", "skill")},
        "timestamp": request["timestamp"], "status": status, "error_code": code,
        "data": data, "evidence": list(evidence), "state_consistency": state,
        "recoverability": recoverability, "message": "private-backend-message",
    }


class RecordingBackend(MockRuntimeBackend):
    def __init__(self, mock):
        super().__init__(mock)
        self.dispatched = []
        self.reads = []

    async def observe(self, task_id, execution_id=None):
        self.reads.append(execution_id)
        return await super().observe(task_id, execution_id)

    async def execute(self, request, execution_id, feedback):
        self.dispatched.append((request["step_id"], execution_id))
        return await super().execute(request, execution_id, feedback)


class GateBackend(RecordingBackend):
    def __init__(self, mock, *, acknowledge=False):
        super().__init__(mock)
        self.acknowledge = acknowledge
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        self.cancels = []

    async def execute(self, request, execution_id, feedback):
        feedback(Feedback.ACCEPTED)
        self.started.set()
        try:
            await self.release.wait()
            if self.acknowledge and execution_id in self.cancels:
                return _result(request, "cancelled", "CANCELLED")
            return await super().execute(request, execution_id, feedback)
        finally:
            self.finished.set()

    async def cancel(self, execution_id):
        self.cancels.append(execution_id)
        if self.acknowledge:
            self.release.set()
        return self.acknowledge


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, runtime, plan, **options):
        return await runtime.run(plan["task_id"], FixedPlanner(plan), **options)

    async def test_six_steps_are_independently_verified_and_traced(self):
        mock = MockBackend()
        backend = RecordingBackend(mock)
        runtime = Runtime(backend)
        plan = _plan(mock)
        report = await self._run(runtime, plan)
        self.assertEqual(report.status, Outcome.COMPLETED)
        self.assertEqual(report.state_consistency, StateConsistency.CONSISTENT)
        self.assertEqual(report.verified_steps, tuple(step["step_id"] for step in plan["steps"]))
        self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "study_table")
        self.assertIsNone(mock.snapshot()["robot"]["holding"])
        self.assertEqual([key for key in backend.reads if key], [key for _, key in backend.dispatched])
        phases = [event["phase"] for event in runtime.trace.events()]
        self.assertEqual(phases, ["Observe", "Plan", "Preflight", "Execute", "Verify"]
                         + ["Observe", "Preflight", "Execute", "Verify"] * 5 + ["Terminal"])
        self.assertTrue(all(
            event["verification_evidence"] for event in runtime.trace.events() if event["phase"] == "Verify"
        ))

    async def test_plan_and_preflight_reject_unregistered_illegal_and_unauthorized_actions(self):
        for expected, edit, permissions in (
            (ErrorCode.UNKNOWN_SKILL, {"skill": "motor_command"}, None),
            (ErrorCode.ZONE_NOT_ALLOWED, {"parameters": {"target_zone": "outside"}}, None),
            (ErrorCode.INVALID_ARGUMENT, {"parameters": {"target_zone": "study", "speed": 1}}, None),
            (ErrorCode.FORBIDDEN, {}, frozenset()),
        ):
            with self.subTest(expected=expected):
                mock = MockBackend()
                backend = RecordingBackend(mock)
                plan = _plan(mock, first_only=True)
                plan["steps"][0].update(edit)
                options = {"permissions": permissions} if permissions is not None else {}
                report = await self._run(Runtime(backend), plan, **options)
                self.assertEqual((report.status, report.error_code), (Outcome.REJECTED, expected))
                self.assertEqual(backend.dispatched, [])

    async def test_plan_step_limit_and_dependencies_prevent_dispatch(self):
        mock = MockBackend()
        backend = RecordingBackend(mock)
        runtime = Runtime(backend, limits=RuntimeLimits(max_steps=2))
        report = await self._run(runtime, _plan(mock))
        self.assertEqual(report.error_code, ErrorCode.INVALID_PLAN)
        bad = _plan(mock, "bad-dependency", first_only=True)
        bad["steps"][0]["depends_on"] = ["unknown"]
        report = await self._run(runtime, bad)
        self.assertEqual(report.error_code, ErrorCode.INVALID_PLAN)
        self.assertEqual(backend.dispatched, [])

    async def test_stale_missing_conflicting_and_estopped_observations_fail_closed(self):
        class FaultyState(RecordingBackend):
            def __init__(self, mock, override):
                super().__init__(mock)
                self.override = override

            async def observe(self, task_id, execution_id=None):
                sample = await super().observe(task_id, execution_id)
                return replace(sample, state={**sample.state, **self.override} if self.override is not None else None)

        for expected, override in (
            (ErrorCode.STALE_STATE, {"observed_at": "2026-11-29T05:00:00Z"}),
            (ErrorCode.STATE_UNAVAILABLE, None),
            (ErrorCode.STATE_CONFLICT, {"state_consistency": "conflicting"}),
            (ErrorCode.ESTOP_ACTIVE, {"estop": True}),
            (ErrorCode.LOW_BATTERY, {"battery": 10}),
        ):
            with self.subTest(expected=expected):
                mock = MockBackend()
                backend = FaultyState(mock, override)
                runtime = Runtime(backend)
                report = await self._run(runtime, _plan(mock, first_only=True))
                self.assertEqual((report.status, report.error_code), (Outcome.REJECTED, expected))
                self.assertEqual(backend.dispatched, [])
                if expected == ErrorCode.ESTOP_ACTIVE:
                    backend.override = {}
                    again = await self._run(runtime, _plan(mock, "after-estop", first_only=True))
                    self.assertEqual(again.error_code, ErrorCode.ESTOP_ACTIVE)
                    self.assertEqual(backend.dispatched, [])

    async def test_unavailable_backend_capability_is_detected_in_preflight(self):
        class MissingNavigation(RecordingBackend):
            async def observe(self, task_id, execution_id=None):
                sample = await super().observe(task_id, execution_id)
                return replace(sample, available_skills=sample.available_skills - {"navigate_to"})

        mock = MockBackend()
        backend = MissingNavigation(mock)
        report = await self._run(Runtime(backend), _plan(mock, first_only=True))
        self.assertEqual(report.error_code, ErrorCode.CAPABILITY_UNAVAILABLE)
        self.assertEqual(backend.dispatched, [])

    async def test_fake_grasp_and_placement_success_are_not_verified(self):
        class FalseSuccess(RecordingBackend):
            def __init__(self, mock, skill, field):
                super().__init__(mock)
                self.skill, self.field = skill, field

            async def execute(self, request, execution_id, feedback):
                if request["skill"] != self.skill:
                    return await super().execute(request, execution_id, feedback)
                self.dispatched.append((request["step_id"], execution_id))
                feedback(Feedback.ACCEPTED)
                return _result(
                    request, "completed", "OK", data={self.field: True}, state="unverified",
                    evidence=[{"source": "mock", "reference": "claimed-success", "observed_at": request["timestamp"]}],
                )

        for skill, flag, verified_count in (("pick_object", "grasped", 2), ("place_object", "placed", 4)):
            with self.subTest(skill=skill):
                mock = MockBackend()
                backend = FalseSuccess(mock, skill, flag)
                runtime = Runtime(backend)
                report = await self._run(runtime, _plan(mock))
                self.assertEqual((report.status, report.error_code), (Outcome.FAILED, ErrorCode.STATE_CONFLICT))
                self.assertEqual(report.state_consistency, StateConsistency.UNVERIFIED)
                self.assertEqual(len(report.verified_steps), verified_count)
                self.assertTrue(report.manual_review)
                self.assertEqual(runtime.trace.events()[-2]["recovery"], "manual_review")
                self.assertNotIn("speak", [step for step, _ in backend.dispatched])

    async def test_independent_placement_evidence_is_required_even_when_holding_clears(self):
        class NoPlaceEvidence(RecordingBackend):
            async def observe(self, task_id, execution_id=None):
                sample = await super().observe(task_id, execution_id)
                return replace(sample, object_surfaces=None)

        mock = MockBackend()
        runtime = Runtime(NoPlaceEvidence(mock))
        report = await self._run(runtime, _plan(mock))
        self.assertEqual(report.error_code, ErrorCode.STATE_UNAVAILABLE)
        self.assertTrue(report.manual_review)
        self.assertNotIn("place", report.verified_steps)
        self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "study_table")

    async def test_read_recovery_is_bounded_and_refreshes_observation(self):
        mock = MockBackend("not_found")
        backend = RecordingBackend(mock)
        runtime = Runtime(backend, limits=RuntimeLimits(recovery_budget=2))
        report = await self._run(runtime, _plan(mock))
        self.assertEqual((report.status, report.error_code, report.recoveries_used),
                         (Outcome.FAILED, ErrorCode.NOT_FOUND, 2))
        reads = [event for event in runtime.trace.events() if event["phase"] == "Observe" and event["step_id"] == "find"]
        self.assertEqual(len(reads), 3)
        executions = [key for step, key in backend.dispatched if step == "find"]
        self.assertEqual(len(set(executions)), 3)
        self.assertEqual([event["recovery"] for event in runtime.trace.events() if event["phase"] == "Recover"],
                         ["retry_read", "retry_read", "budget_exhausted"])
        self.assertEqual(report.verified_steps, ("to-living-room",))

    async def test_one_confirmed_read_failure_can_recover_and_finish(self):
        class OneMiss(RecordingBackend):
            async def execute(self, request, execution_id, feedback):
                if request["skill"] == "find_object" and not any(step == "find" for step, _ in self.dispatched):
                    self.dispatched.append(("find", execution_id))
                    return _result(request, "failed", "NOT_FOUND", recoverability="read_only_retry")
                return await super().execute(request, execution_id, feedback)

        mock = MockBackend()
        backend = OneMiss(mock)
        report = await self._run(Runtime(backend), _plan(mock))
        self.assertEqual((report.status, report.recoveries_used), (Outcome.COMPLETED, 1))
        self.assertEqual(sum(step == "pick" for step, _ in backend.dispatched), 1)

    async def test_local_replan_can_replace_only_the_unverified_suffix(self):
        for replace_prefix in (False, True):
            with self.subTest(replace_prefix=replace_prefix):
                mock = MockBackend("path_blocked")
                backend = RecordingBackend(mock)
                runtime = Runtime(backend)
                plan = _plan(mock)
                prefix = deepcopy(plan["steps"][-1])
                prefix.update(step_id="intro", depends_on=[])
                plan["steps"][0]["depends_on"] = ["intro"]
                plan["steps"].insert(0, prefix)

                async def replan(remaining, code, state):
                    self.assertEqual(code, ErrorCode.PATH_BLOCKED)
                    self.assertNotIn("intro", [step["step_id"] for step in remaining])
                    suffix = list(remaining)
                    suffix[0]["step_id"] = "alternative"
                    suffix[1]["depends_on"] = ["alternative"]
                    return [prefix, *suffix] if replace_prefix else suffix

                report = await self._run(runtime, plan, replan=replan)
                self.assertEqual(sum(step == "intro" for step, _ in backend.dispatched), 1)
                self.assertEqual(sum(step == "to-living-room" for step, _ in backend.dispatched), 1)
                self.assertEqual(report.verified_steps[0], "intro")
                if replace_prefix:
                    self.assertEqual(report.error_code, ErrorCode.INVALID_PLAN)
                    self.assertEqual(len(backend.dispatched), 2)
                else:
                    self.assertEqual(report.status, Outcome.COMPLETED)
                    self.assertIn("alternative", report.verified_steps)

    async def test_mock_timeout_and_unconfirmed_cancel_quarantine_the_runtime(self):
        for scenario, outcome, code in (
            ("timeout", Outcome.TIMED_OUT, ErrorCode.TIMEOUT),
            ("cancel_unconfirmed", Outcome.UNKNOWN, ErrorCode.CANCEL_UNCONFIRMED),
        ):
            with self.subTest(scenario=scenario):
                mock = MockBackend(scenario)
                backend = RecordingBackend(mock)
                runtime = Runtime(backend)
                report = await self._run(runtime, _plan(mock))
                self.assertEqual((report.status, report.error_code), (outcome, code))
                self.assertTrue(report.manual_review)
                self.assertEqual(report.recoveries_used, 0)
                again = await self._run(runtime, _plan(mock, "new-task"))
                self.assertEqual(again.error_code, ErrorCode.STATE_UNAVAILABLE)
                self.assertEqual([step for step, _ in backend.dispatched], ["to-living-room", "find", "pick", "to-study"])

    async def test_side_effect_failure_with_unknown_state_requires_manual_review(self):
        class UnknownState(RecordingBackend):
            async def execute(self, request, execution_id, feedback):
                self.dispatched.append((request["step_id"], execution_id))
                return _result(request, "failed", "BACKEND_FAILURE", state="unknown")

        mock = MockBackend()
        backend = UnknownState(mock)
        runtime = Runtime(backend)
        report = await self._run(runtime, _plan(mock, first_only=True))
        self.assertEqual((report.status, report.error_code), (Outcome.FAILED, ErrorCode.BACKEND_FAILURE))
        self.assertTrue(report.manual_review)
        self.assertEqual(report.recoveries_used, 0)
        blocked = await self._run(runtime, _plan(mock, "after-unknown", first_only=True))
        self.assertEqual(blocked.error_code, ErrorCode.STATE_UNAVAILABLE)
        self.assertEqual(len(backend.dispatched), 1)

    async def test_real_async_timeout_records_feedback_and_cannot_start_another_action(self):
        mock = MockBackend()
        backend = GateBackend(mock)
        runtime = Runtime(backend)
        plan = _plan(mock, first_only=True)
        plan["steps"][0]["timeout_ms"] = 150
        try:
            report = await asyncio.wait_for(self._run(runtime, plan), timeout=2)
            self.assertEqual(report.status, Outcome.TIMED_OUT)
            self.assertTrue(report.manual_review)
            self.assertEqual(backend.cancels, ["execute-1"])
            execution = next(event for event in runtime.trace.events() if event["phase"] == "Execute")
            self.assertEqual(execution["feedback"], ["accepted"])
            self.assertFalse(execution["cancel_confirmed"])
            self.assertEqual(mock.snapshot()["robot"]["zone"], "charging_area")
            again = await self._run(runtime, _plan(mock, "while-inflight", first_only=True))
            self.assertEqual(again.error_code, ErrorCode.STATE_UNAVAILABLE)
        finally:
            backend.release.set()
            await asyncio.wait_for(backend.finished.wait(), timeout=2)
        self.assertEqual(mock.snapshot()["robot"]["zone"], "living_room")
        self.assertFalse(report.verified_steps)

    async def test_operator_cancel_during_execution_requires_confirmation(self):
        for acknowledge in (True, False):
            with self.subTest(acknowledge=acknowledge):
                mock = MockBackend()
                backend = GateBackend(mock, acknowledge=acknowledge)
                runtime = Runtime(backend)
                cancel = asyncio.Event()
                running = asyncio.create_task(self._run(runtime, _plan(mock), cancel=cancel))
                try:
                    await asyncio.wait_for(backend.started.wait(), timeout=2)
                    cancel.set()
                    report = await asyncio.wait_for(running, timeout=2)
                    self.assertEqual(report.status, Outcome.CANCELLED if acknowledge else Outcome.UNKNOWN)
                    self.assertEqual(report.error_code, ErrorCode.CANCELLED if acknowledge else ErrorCode.CANCEL_UNCONFIRMED)
                    self.assertEqual(report.manual_review, not acknowledge)
                    self.assertEqual(backend.cancels, ["execute-1"])
                    self.assertEqual(report.verified_steps, ())
                    self.assertEqual(mock.snapshot()["robot"]["zone"], "charging_area")
                finally:
                    backend.release.set()
                    await asyncio.wait_for(backend.finished.wait(), timeout=2)

    async def test_external_coroutine_cancellation_does_not_unlock_a_pending_execution(self):
        mock = MockBackend()
        backend = GateBackend(mock)
        runtime = Runtime(backend)
        running = asyncio.create_task(self._run(runtime, _plan(mock)))
        try:
            await asyncio.wait_for(backend.started.wait(), timeout=2)
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, timeout=2)
            self.assertEqual(backend.cancels, ["execute-1"])
            terminal = runtime.trace.events()[-1]
            self.assertEqual((terminal["status"], terminal["error_code"]), ("unknown", "EXECUTION_UNKNOWN"))
            self.assertEqual((await self._run(runtime, _plan(mock, "new-task"))).error_code, ErrorCode.STATE_UNAVAILABLE)
        finally:
            backend.release.set()
            await asyncio.wait_for(backend.finished.wait(), timeout=2)
    async def test_cancellation_before_run_and_total_deadline_during_plan_never_dispatch(self):
        class WaitingPlanner:
            async def propose(self, state):
                await asyncio.Event().wait()

        mock = MockBackend()
        backend = RecordingBackend(mock)
        runtime = Runtime(backend, limits=RuntimeLimits(task_timeout_ms=80))
        cancel = asyncio.Event()
        cancel.set()
        stopped = await self._run(runtime, _plan(mock, "already-cancelled"), cancel=cancel)
        self.assertEqual(stopped.status, Outcome.CANCELLED)
        self.assertEqual(backend.reads, [])
        timed_out = await asyncio.wait_for(runtime.run("long-plan", WaitingPlanner()), timeout=2)
        self.assertEqual(timed_out.status, Outcome.TIMED_OUT)
        self.assertFalse(timed_out.manual_review)
        self.assertEqual(backend.dispatched, [])

    async def test_concurrent_task_rejected_and_task_id_cannot_be_replayed(self):
        mock = MockBackend()
        backend = GateBackend(mock)
        runtime = Runtime(backend)
        first = _plan(mock, first_only=True)
        running = asyncio.create_task(self._run(runtime, first))
        try:
            await asyncio.wait_for(backend.started.wait(), timeout=2)
            conflicting = _plan(mock, "conflicting", first_only=True)
            conflicting["steps"][0].update(skill="speak", parameters={"text": "hello", "tone": "friendly"})
            busy = await self._run(runtime, conflicting)
            self.assertEqual(busy.error_code, ErrorCode.CAPABILITY_UNAVAILABLE)
        finally:
            backend.release.set()
        self.assertEqual((await asyncio.wait_for(running, timeout=2)).status, Outcome.COMPLETED)
        replay = await self._run(runtime, first)
        self.assertEqual(replay.error_code, ErrorCode.INVALID_ARGUMENT)
        self.assertEqual(len(backend.dispatched), 1)

    async def test_jsonl_uses_safe_summaries_for_speech_feedback_and_evidence(self):
        class PrivateEvidence(RecordingBackend):
            async def observe(self, task_id, execution_id=None):
                sample = await super().observe(task_id, execution_id)
                evidence = tuple({
                    **entry, "source": "family camera", "reference": "secret-token-123",
                } for entry in sample.evidence)
                return replace(sample, evidence=evidence)

            async def execute(self, request, execution_id, feedback):
                feedback("private-camera-frame")
                return await super().execute(request, execution_id, feedback)

        mock = MockBackend()
        runtime = Runtime(PrivateEvidence(mock))
        plan = _plan(mock)
        plan["steps"][-1]["parameters"]["text"] = "private home conversation"
        self.assertEqual((await self._run(runtime, plan)).status, Outcome.COMPLETED)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "trace.jsonl"
            runtime.trace.write_jsonl(path)
            raw = path.read_text(encoding="utf-8")
        for private in ("private home conversation", "private-camera-frame", "family camera", "secret-token-123"):
            self.assertNotIn(private, raw)
        events = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(events[-1]["status"], "completed")
        self.assertTrue(any(event["verification_evidence"] for event in events))
        self.assertEqual(len([event for event in events if event["phase"] == "Execute"]), 6)
