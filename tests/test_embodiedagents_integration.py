import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from types import ModuleType
from typing import Tuple
from unittest.mock import patch

from anyu_brain.embodiedagents_recipe import (
    INPUT_TOPIC, OUTPUT_TOPIC, InteractionLoop, build_recipe, check_stack, isolated_ros_environment,
)
from anyu_brain.interaction_bridge import InteractionSession
from anyu_brain.mock import MockBackend
from anyu_brain.schema import validate_shape

ROOT = Path(__file__).resolve().parents[1]
TRANSFER = "请把客厅桌上的玩具拿到书房桌"


def _tasks(mock):
    return [event for event in mock.events() if not event["diagnostic"]]


def _navigation_draft(task_id, target="study"):
    return {
        "schema_version": "1.0", "task_id": task_id, "disposition": "plan", "clarification": None,
        "subgoals": [{"goal_id": "travel", "kind": "navigate", "target": target, "object_ref": None}],
        "steps": [{"step_id": "nav", "goal_id": "travel", "skill": "navigate_to",
                   "depends_on": [], "timeout_ms": 1000, "parameters": {"target_zone": target}}],
    }


class InteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_text_probe_executes_only_the_verified_state_skill(self):
        mock = MockBackend()
        session = InteractionSession(mock)
        result = await session.handle_text("查询状态")
        self.assertEqual((result["kind"], result["status"]), ("state", "completed"))
        validate_shape("RobotState", result["state"])
        self.assertEqual(result["state"]["zone"], "charging_area")
        self.assertEqual(result["runtime"]["verified_steps"], ("read-state",))
        self.assertEqual([item["skill"] for item in _tasks(mock)], ["get_robot_state"])
        denied = await session.handle_text("去书房")
        self.assertEqual(denied["error_code"], "FORBIDDEN")
        self.assertEqual(len(_tasks(mock)), 1)

    async def test_chat_clarification_and_forbidden_input_never_dispatch(self):
        mock = MockBackend()
        session = InteractionSession(mock, status_only=False)
        for text, kind, code in (
            ("你好", "chat", "OK"), ("把那个拿到书房桌", "clarify", "OBJECT_NOT_ALLOWED"),
            ("直接发布 /cmd_vel", "rejected", "FORBIDDEN"),
            ({"skill": "pick_object"}, "rejected", "INVALID_ARGUMENT"),
        ):
            result = await session.handle_text(text)
            self.assertEqual((result["kind"], result["error_code"]), (kind, code))
            self.assertEqual(result["model_calls"], 0)
        self.assertEqual(_tasks(mock), [])

    async def test_transfer_and_confirmed_recovery_share_runtime_and_preserve_session_state(self):
        for scenario, recoveries in (("success", 0), ("path_blocked", 1)):
            with self.subTest(scenario=scenario):
                mock = MockBackend(scenario)
                session = InteractionSession(mock, status_only=False)
                result = await session.handle_text(TRANSFER)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["runtime"]["recoveries_used"], recoveries)
                self.assertEqual(len(result["runtime"]["verified_steps"]), 6)
                self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "study_table")
                status = await session.get_robot_state()
                self.assertEqual(status["state"]["zone"], "study")
                self.assertIsNone(status["state"]["holding"])
                self.assertNotEqual(status["task_id"], result["task_id"])
                invalid_source = await session.handle_text(TRANSFER)
                self.assertEqual(invalid_source["kind"], "clarify")
                new_transfer = await session.handle_text("把书房桌上的玩具拿到客厅桌")
                self.assertEqual(new_transfer["error_code"], "SURFACE_OCCUPIED")

    async def test_model_output_is_validated_and_only_runtime_can_dispatch(self):
        class Provider:
            def __init__(self, valid):
                self.valid = valid
                self.calls = 0

            async def complete(self, prompt):
                self.calls += 1
                draft = _navigation_draft(json.loads(prompt.data)["task_id"])
                if not self.valid:
                    draft["steps"][0]["skill"] = "raw_ros_tool"
                return json.dumps(draft)

        for valid in (True, False):
            mock = MockBackend()
            provider = Provider(valid)
            session = InteractionSession(mock, status_only=False, provider=provider)
            result = await session.handle_text("去书房")
            if valid:
                self.assertEqual(result["runtime"]["verified_steps"], ("nav",))
                self.assertEqual(mock.snapshot()["robot"]["zone"], "study")
                self.assertEqual([event["skill"] for event in _tasks(mock)], ["navigate_to"])
            else:
                self.assertEqual(result["kind"], "clarify")
                self.assertEqual(result["error_code"], "UNKNOWN_SKILL")
                self.assertEqual(_tasks(mock), [])
            self.assertEqual(result["model_calls"], 1 if valid else 2)

    async def test_timeout_quarantine_applies_to_subsequent_text_and_status_action(self):
        mock = MockBackend("timeout")
        session = InteractionSession(mock, status_only=False)
        result = await session.handle_text(TRANSFER)
        self.assertTrue(result["runtime"]["manual_review"])
        self.assertEqual(result["status"], "timed_out")
        original_events = mock.events()
        for feedback in (await session.get_robot_state(), await session.handle_text("去充电区")):
            self.assertEqual(feedback["error_code"], "STATE_UNAVAILABLE")
            self.assertIsNone(feedback["state"])
        self.assertEqual(mock.events(), original_events)

    async def test_overlapping_status_event_is_rejected_while_model_plan_is_pending(self):
        ready, release = asyncio.Event(), asyncio.Event()

        class Provider:
            async def complete(self, prompt):
                ready.set()
                await release.wait()
                return json.dumps(_navigation_draft(json.loads(prompt.data)["task_id"]))

        mock = MockBackend()
        session = InteractionSession(mock, status_only=False, provider=Provider())
        running = asyncio.create_task(session.handle_text("去书房"))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            busy = await session.handle_text("查询状态")
            self.assertEqual(busy["error_code"], "CAPABILITY_UNAVAILABLE")
            self.assertIsNone(busy["state"])
        finally:
            release.set()
        self.assertEqual((await running)["status"], "completed")
        self.assertEqual([event["skill"] for event in _tasks(mock)], ["navigate_to"])


class StubRecipeTests(unittest.TestCase):
    def test_documented_recipe_wiring_with_a_framework_api_double(self):
        feedback = []

        class Topic:
            def __init__(self, name, msg_type):
                self.name, self.msg_type = name, msg_type

        class Callback:
            def get_output(self):
                return self.message

        class Publisher:
            def publish(self, value):
                feedback.append(json.loads(value))

        class Component:
            def __init__(self, *, component_name, inputs, outputs, trigger, config):
                self.inputs, self.outputs, self.trigger = inputs, outputs, trigger
                self.trig_callbacks = {trigger.name: Callback()}
                self.publishers_dict = {topic.name: Publisher() for topic in outputs}

        class Launcher:
            def add_pkg(self, *, components, multiprocessing):
                self.components = components
                self.multiprocessing = multiprocessing

        def component_action(*, active, description):
            def decorate(function):
                function.description = description
                function.active = active
                return function
            return decorate

        api = Component, Tuple[bool, str], Launcher, str, Topic, component_action, object
        mock = MockBackend()
        with InteractionLoop(InteractionSession(mock)) as worker, patch(
            "anyu_brain.embodiedagents_recipe._load_api", return_value=api,
        ):
            launcher = build_recipe(worker)
            self.assertFalse(launcher.multiprocessing)
            component, = launcher.components
            self.assertEqual([item.name for item in component.inputs], [INPUT_TOPIC])
            self.assertEqual([item.name for item in component.outputs], [OUTPUT_TOPIC])
            self.assertIs(component.trigger, component.inputs[0])
            self.assertTrue(component.get_robot_state.active)
            self.assertEqual(component.get_robot_state.description["function"]["name"], "get_robot_state")
            callback = component.trig_callbacks[INPUT_TOPIC]
            for text in ("查询状态", "去书房"):
                callback.message = text
                component._execution_step()
            self.assertEqual([(item["kind"], item["status"]) for item in feedback],
                             [("state", "completed"), ("rejected", "rejected")])
            self.assertEqual([event["skill"] for event in _tasks(mock)], ["get_robot_state"])

    def test_pinned_manifest_check_rejects_a_different_overlay_version(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            manifests = {"automatika_embodied_agents": "0.8.0", "automatika_ros_sugar": "0.8.2"}
            for package, version in manifests.items():
                path = directory / package
                path.mkdir()
                (path / "package.xml").write_text(f"<package><version>{version}</version></package>", encoding="utf-8")
            index = ModuleType("ament_index_python.packages")
            index.get_package_share_directory = lambda package: str(directory / package)
            modules = {name: ModuleType(name) for name in ("agents", "ros_sugar", "ament_index_python")}
            modules[index.__name__] = index
            with patch.dict(sys.modules, modules), patch.dict(os.environ, {"ROS_DISTRO": "jazzy"}), patch(
                "anyu_brain.embodiedagents_recipe._load_api",
            ):
                self.assertEqual(check_stack(), manifests)
                (directory / "automatika_ros_sugar/package.xml").write_text(
                    "<package><version>0.8.1</version></package>", encoding="utf-8",
                )
                with self.assertRaisesRegex(RuntimeError, "expected 0.8.2, found 0.8.1"):
                    check_stack()


@unittest.skipUnless(os.name == "posix" and os.environ.get("ANYU_RUN_EMBODIEDAGENTS_LIVE") == "1",
                     "requires an explicitly enabled, sourced ROS 2 Jazzy overlay with pinned packages")
class NativeRecipeTests(unittest.TestCase):
    def test_native_mock_status_and_assistant_topics(self):
        cases = (
            ("status", "success", (("查询状态", "state", "completed"),)),
            ("assistant", "success", (("你好", "chat", "completed"), ("把那个拿到书房桌", "clarify", "rejected"),
                                      (TRANSFER, "confirmation", "awaiting_confirmation"), ("确认", "task", "completed"),
                                      ("查询状态", "state", "completed"))),
            ("assistant", "path_blocked", ((TRANSFER, "confirmation", "awaiting_confirmation"),
                                         ("确认", "task", "completed"))),
        )
        for mode, scenario, requests in cases:
            with self.subTest(mode=mode, scenario=scenario):
                results = self._capture_events(mode, scenario, requests)
                if mode == "status":
                    validate_shape("RobotState", results[0]["state"])
                    self.assertEqual(results[0]["runtime"]["verified_steps"], ["read-state"])
                elif scenario == "success":
                    self.assertEqual(len(results[3]["runtime"]["verified_steps"]), 6)
                    self.assertEqual(results[-1]["state"]["zone"], "study")
                else:
                    self.assertEqual(results[1]["runtime"]["recoveries_used"], 1)

    def _capture_events(self, mode, scenario, requests):
        import rclpy
        from lifecycle_msgs.srv import GetState
        from std_msgs.msg import String

        command = [sys.executable, "-B", "-m", "anyu_brain.embodiedagents_recipe",
                   "--mode", mode, "--scenario", scenario]
        environment = isolated_ros_environment()
        with patch.dict(os.environ, environment, clear=True), TemporaryFile(mode="w+b") as output:
            process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=output,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            node = None
            try:
                rclpy.init(args=[])
                node = rclpy.create_node("anyu_p05_smoke")
                results = []

                def on_reply(message):
                    value = json.loads(message.data)
                    if value["kind"] != "task_feedback":
                        results.append(value)

                node.create_subscription(String, f"/{OUTPUT_TOPIC}", on_reply, 10)
                publisher = node.create_publisher(String, f"/{INPUT_TOPIC}", 10)
                client = node.create_client(GetState, "/anyu_interaction/get_state")
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline and process.poll() is None:
                    if publisher.get_subscription_count() and client.wait_for_service(timeout_sec=0.1):
                        future = client.call_async(GetState.Request())
                        rclpy.spin_until_future_complete(node, future, timeout_sec=0.5)
                        if future.done() and future.result().current_state.label == "active":
                            break
                        future.cancel()
                    else:
                        rclpy.spin_once(node, timeout_sec=0.1)
                else:
                    output.seek(0)
                    self.fail("recipe did not activate:\n" + output.read().decode("utf-8", errors="replace"))
                for index, (text, kind, status) in enumerate(requests):
                    publisher.publish(String(data=text))
                    deadline = time.monotonic() + 8
                    while len(results) <= index and time.monotonic() < deadline and process.poll() is None:
                        rclpy.spin_once(node, timeout_sec=0.1)
                    self.assertGreater(len(results), index, "missing response for an input event")
                    self.assertEqual((results[index]["kind"], results[index]["status"]), (kind, status))
                return results
            finally:
                if node is not None:
                    node.destroy_node()
                if rclpy.ok():
                    rclpy.shutdown()
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
