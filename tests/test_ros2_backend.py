import asyncio
import os
import sys
import unittest
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from anyu_brain.backend_demo import exercise_backend, open_backend
from anyu_brain.contracts import ContractError, ErrorCode, Outcome
from anyu_brain.ros2_backend import Ros2MockBackend
from anyu_brain.ros2_mock_endpoint import MockEndpoint, WireFault
from anyu_brain.ros2_protocol import (
    ACTION_SKILLS, STATE_SKILL, Progress, SampleCall, Terminal, decode, timestamp, wall_time,
)
from anyu_brain.runtime import FixedPlanner, Runtime, RuntimeLimits
from anyu_brain.runtime_demo import toy_plan


class WireGoal:
    def __init__(self, endpoint, call):
        self.endpoint, self.call = endpoint, call
        self.cancel_signal = asyncio.Event()

    async def result(self):
        try:
            await asyncio.wait_for(self.cancel_signal.wait(), self.endpoint.delay)
        except TimeoutError:
            return self.endpoint.run(self.call)
        return self.endpoint.stopped(self.call)

    async def request_cancel(self):
        if self.endpoint.fault == WireFault.CANCEL_UNCONFIRMED:
            return False
        self.cancel_signal.set()
        return True


class WireTransport:
    """Exercise the actual codecs and Mock endpoint without a DDS implementation."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.started = asyncio.Event()
        self.sent = []
        self.transform_sample = lambda reply: reply
        self.transform_progress = lambda progress: progress
        self.goal_class = WireGoal
        self.connected = ACTION_SKILLS | {STATE_SKILL}

    def observe_ready(self):
        return self.endpoint.fault != WireFault.MISSING_OBSERVE

    def connected_skills(self):
        return self.connected

    async def observe(self, call):
        return self.transform_sample(self.endpoint.observe(call))

    async def query(self, call):
        self.sent.append(call)
        return self.endpoint.query(call)

    async def start(self, call, feedback):
        self.sent.append(call)
        if not self.endpoint.admit(call):
            return None
        if self.endpoint.feedback_enabled:
            feedback(self.transform_progress(Progress(call.mock_id, call.execution_id, "running")))
        self.started.set()
        return self.goal_class(self.endpoint, call)


def transfers(endpoint):
    return [event for event in endpoint.backend.events() if not event["diagnostic"]]


async def run_transfer(backend, *, wait_for_start=None, first_timeout=1000):
    runtime = Runtime(backend, limits=RuntimeLimits(cancel_grace_ms=350))
    plan = toy_plan(timestamp(backend.now), "p08-fault")
    plan["steps"][0]["timeout_ms"] = first_timeout
    signal = asyncio.Event()
    running = asyncio.create_task(runtime.run(plan["task_id"], FixedPlanner(plan), cancel=signal))
    try:
        if wait_for_start is not None:
            await asyncio.wait_for(wait_for_start(), 3)
            signal.set()
        return runtime, await running
    finally:
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def verify_success(test, backend):
    report = await exercise_backend(backend)
    test.assertEqual(report["state_query"]["verified_steps"], ("read-state",))
    test.assertEqual(report["transfer"]["verified_steps"], ("to-living-room", "find", "pick", "to-study", "place", "speak"))
    test.assertEqual((report["final_zone"], report["toy_surface"]), ("study", "study_table"))
    return report


class WireContractTests(unittest.IsolatedAsyncioTestCase):
    def make_backend(self, fault=WireFault.NONE):
        mock_id = uuid4().hex
        endpoint = MockEndpoint(mock_id, fault)
        transport = WireTransport(endpoint)
        return Ros2MockBackend(transport, mock_id), endpoint, transport

    async def test_same_six_skill_case_in_mock_and_wire_adapter(self):
        with open_backend() as mock:
            expected = await verify_success(self, mock)
        backend, endpoint, wire = self.make_backend()
        self.assertEqual(await verify_success(self, backend), expected)
        self.assertEqual([decode(call.request_json)["skill"] for call in wire.sent],
                         ["get_robot_state", "navigate_to", "find_object", "pick_object",
                          "navigate_to", "place_object", "speak"])
        self.assertTrue(all(call.execution_id == decode(call.request_json)["request_id"] for call in wire.sent))
        self.assertEqual({event["mode"] for event in transfers(endpoint)}, {"mock"})

    async def test_missing_observe_prevents_all_dispatch(self):
        backend, endpoint, wire = self.make_backend(WireFault.MISSING_OBSERVE)
        _, report = await run_transfer(backend)
        self.assertEqual(report.error_code, ErrorCode.STATE_UNAVAILABLE)
        self.assertEqual((wire.sent, transfers(endpoint)), ([], []))

    async def test_missing_endpoints_are_removed_from_observed_capabilities(self):
        backend, _, wire = self.make_backend()
        wire.connected = frozenset({STATE_SKILL})
        _, report = await run_transfer(backend)
        self.assertEqual(report.error_code, ErrorCode.CAPABILITY_UNAVAILABLE)
        self.assertEqual(wire.sent, [])
        backend, _, wire = self.make_backend()
        wire.connected = ACTION_SKILLS
        report = await exercise_backend(backend)
        self.assertEqual((report["state_query"]["error_code"], report["transfer"], wire.sent),
                         (ErrorCode.CAPABILITY_UNAVAILABLE, None, []))

    async def test_explicit_goal_rejection_means_no_execution(self):
        backend, endpoint, wire = self.make_backend(WireFault.GOAL_REJECTED)
        _, report = await run_transfer(backend)
        self.assertEqual((report.status, report.error_code, report.manual_review),
                         (Outcome.REJECTED, ErrorCode.CAPABILITY_UNAVAILABLE, False))
        self.assertEqual(len(wire.sent), 1)
        self.assertEqual(transfers(endpoint), [])

    async def test_no_feedback_and_mismatched_feedback_are_not_synthesized(self):
        for fault in (WireFault.NO_FEEDBACK, WireFault.NONE):
            with self.subTest(fault=fault):
                backend, _, wire = self.make_backend(fault)
                wire.transform_progress = lambda progress: replace(progress, execution_id="other")
                runtime, report = await run_transfer(backend)
                self.assertEqual(report.status, Outcome.COMPLETED)
                feedback = [row["feedback"] for row in runtime.trace.events() if row["phase"] == "Execute"]
                self.assertEqual(feedback, [["result"]] * 6)

    async def test_timeout_even_with_canceled_terminal_is_not_a_known_failure(self):
        backend, endpoint, wire = self.make_backend(WireFault.TIMEOUT)
        runtime, report = await run_transfer(backend, first_timeout=150)
        self.assertEqual((report.status, report.error_code, report.manual_review),
                         (Outcome.TIMED_OUT, ErrorCode.TIMEOUT, True))
        self.assertEqual(len(wire.sent), 1)
        trace = next(row for row in runtime.trace.events() if row["phase"] == "Execute")
        self.assertIs(trace["cancel_confirmed"], True)
        retry = await runtime.run("blocked", FixedPlanner(toy_plan(timestamp(backend.now), "blocked")))
        self.assertEqual(retry.error_code, ErrorCode.STATE_UNAVAILABLE)
        self.assertEqual(transfers(endpoint), [])

    async def test_local_service_wait_cancels_without_canceling_the_ros_future(self):
        from anyu_brain.ros2_native import _call_service

        pending = asyncio.get_running_loop().create_future()
        started = asyncio.Event()
        removed = []

        class Client:
            def call_async(self, request):
                started.set()
                return pending

            def remove_pending_request(self, future):
                removed.append(future)

        waiting = asyncio.create_task(_call_service(Client(), object()))
        await started.wait()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertFalse(pending.cancelled())
        self.assertEqual(removed, [pending])

    async def test_cancel_requires_acknowledgement_and_stopped_terminal(self):
        class AckButCompleted(WireGoal):
            async def result(self):
                await self.cancel_signal.wait()
                return self.endpoint.run(self.call)

        for fault, goal_class, status, code in (
            (WireFault.CONFIRM_CANCEL, WireGoal, Outcome.CANCELLED, ErrorCode.CANCELLED),
            (WireFault.CANCEL_UNCONFIRMED, WireGoal, Outcome.UNKNOWN, ErrorCode.CANCEL_UNCONFIRMED),
            (WireFault.CONFIRM_CANCEL, AckButCompleted, Outcome.UNKNOWN, ErrorCode.CANCEL_UNCONFIRMED),
        ):
            with self.subTest(fault=fault, goal=goal_class.__name__):
                backend, _, wire = self.make_backend(fault)
                wire.goal_class = goal_class
                runtime, report = await run_transfer(backend, wait_for_start=wire.started.wait)
                self.assertEqual((report.status, report.error_code, report.manual_review),
                                 (status, code, status == Outcome.UNKNOWN))
                self.assertEqual(len(wire.sent), 1)
                if status == Outcome.UNKNOWN:
                    next_plan = toy_plan(timestamp(backend.now), "blocked")
                    blocked = await runtime.run("blocked", FixedPlanner(next_plan))
                    self.assertEqual(blocked.error_code, ErrorCode.STATE_UNAVAILABLE)

    async def test_inconsistent_or_stale_state_is_not_verified(self):
        for fault, code, dispatched in (
            (WireFault.CONFLICTING_STATE, ErrorCode.STATE_CONFLICT, 1),
            (WireFault.STALE_STATE, ErrorCode.STALE_STATE, 0),
        ):
            with self.subTest(fault=fault):
                backend, _, wire = self.make_backend(fault)
                _, report = await run_transfer(backend)
                self.assertEqual((report.error_code, report.verified_steps, len(wire.sent)), (code, (), dispatched))
                self.assertEqual(report.manual_review, dispatched > 0)

    async def test_wrong_or_expired_observation_and_incorrect_result_fail_closed(self):
        for transform in (
            lambda reply: replace(reply, call=replace(reply.call, call_id=uuid4().hex)),
            lambda reply: replace(reply, sent_at=timestamp(wall_time() - timedelta(seconds=4))),
        ):
            backend, _, wire = self.make_backend()
            wire.transform_sample = transform
            _, report = await run_transfer(backend)
            self.assertEqual((report.error_code, wire.sent), (ErrorCode.STATE_UNAVAILABLE, []))

        class WrongTerminal(WireGoal):
            async def result(self):
                return replace(await super().result(), terminal=Terminal.ABORTED)

        backend, _, wire = self.make_backend()
        wire.goal_class = WrongTerminal
        _, report = await run_transfer(backend)
        self.assertEqual((report.status, report.error_code, len(wire.sent)),
                         (Outcome.UNKNOWN, ErrorCode.EXECUTION_UNKNOWN, 1))

    async def test_mock_endpoint_rejects_wrong_session_wrong_skill_and_replay(self):
        backend, endpoint, wire = self.make_backend()
        await verify_success(self, backend)
        action_call = wire.sent[1]
        self.assertFalse(endpoint.admit(action_call))
        with self.assertRaises(ContractError):
            endpoint.run(action_call)
        for invalid in (replace(action_call, mock_id=uuid4().hex),
                        replace(action_call, execution_id="not-the-request-id"), wire.sent[0],
                        replace(action_call, request_json='{"field":1,"field":2}')):
            with self.subTest(call=invalid), self.assertRaises(ContractError):
                endpoint.admit(invalid)
        proof = endpoint.observe(SampleCall(endpoint.mock_id, uuid4().hex, "another-task", "execute-7"))
        self.assertEqual(proof.snapshot_json, "")
        with self.assertRaises(ValueError), open_backend("real"):
            pass
        with self.assertRaises(ContractError), open_backend("ros2_mock", "/cmd_vel"):
            pass


@unittest.skipUnless(sys.platform == "linux" and os.environ.get("ANYU_RUN_ROS2_MOCK") == "1",
                     "requires explicit opt-in and a sourced Linux Jazzy P08 overlay")
class NativeRosTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from anyu_brain.ros2_native import check_stack

        try:
            check_stack()
        except ImportError as error:
            raise unittest.SkipTest(str(error)) from error

    async def test_native_runs_the_same_six_skill_case(self):
        from anyu_brain.ros2_native import open_mock_server

        endpoint = MockEndpoint(uuid4().hex)
        with open_mock_server(endpoint), open_backend("ros2_mock", endpoint.mock_id) as backend:
            self.assertTrue(await backend.wait_ready(6))
            await verify_success(self, backend)

    async def test_native_fault_matrix(self):
        from anyu_brain.ros2_native import open_mock_server

        for fault, expected in (
            (WireFault.MISSING_OBSERVE, ErrorCode.STATE_UNAVAILABLE),
            (WireFault.GOAL_REJECTED, ErrorCode.CAPABILITY_UNAVAILABLE),
            (WireFault.NO_FEEDBACK, ErrorCode.OK),
            (WireFault.TIMEOUT, ErrorCode.TIMEOUT),
            (WireFault.CONFIRM_CANCEL, ErrorCode.CANCELLED),
            (WireFault.CANCEL_UNCONFIRMED, ErrorCode.CANCEL_UNCONFIRMED),
            (WireFault.CONFLICTING_STATE, ErrorCode.STATE_CONFLICT),
            (WireFault.STALE_STATE, ErrorCode.STALE_STATE),
        ):
            with self.subTest(fault=fault):
                endpoint = MockEndpoint(uuid4().hex, fault)
                with open_mock_server(endpoint) as server, open_backend("ros2_mock", endpoint.mock_id) as backend:
                    if fault != WireFault.MISSING_OBSERVE:
                        self.assertTrue(await backend.wait_ready(6))
                    async def await_start():
                        self.assertTrue(await asyncio.to_thread(server.started.wait, 2))
                    cancel = await_start if fault in {WireFault.CONFIRM_CANCEL, WireFault.CANCEL_UNCONFIRMED} else None
                    runtime, report = await run_transfer(backend, wait_for_start=cancel,
                                                         first_timeout=250 if fault == WireFault.TIMEOUT else 1000)
                    self.assertEqual(report.error_code, expected)
                    if fault == WireFault.NO_FEEDBACK:
                        self.assertEqual(report.status, Outcome.COMPLETED)
                        self.assertEqual([row["feedback"] for row in runtime.trace.events()
                                          if row["phase"] == "Execute"], [["result"]] * 6)
                    else:
                        self.assertNotEqual(report.status, Outcome.COMPLETED)
                        self.assertLessEqual(len(transfers(endpoint)), 1)
