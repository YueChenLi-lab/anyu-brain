"""Optional EmbodiedAgents 0.8.0 recipe for the local Mock interaction bridge."""

import argparse
import asyncio
import importlib
import json
import os
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from threading import Thread
from xml.etree import ElementTree

from .contracts import ContractError
from .interaction import CompanionSession, InteractionConfig
from .interaction_bridge import STATUS_SKILL, InteractionSession, is_status_text
from .memory import MemoryStore
from .mock import MockBackend
from .mock_scenarios import SCENARIOS
from .model_provider import ChatCompletionsProvider, ProviderConfig
from .ros_environment import mock_ros_environment

INPUT_TOPIC = "anyu/p05/text"
OUTPUT_TOPIC = "anyu/p05/feedback"
_LOCK_FILE = Path(__file__).with_name("embodiedagents.lock.json")


def isolated_ros_environment() -> dict[str, str]:
    return mock_ros_environment(77)


def check_stack() -> dict[str, str]:
    """Resolve the activated overlay and check its two framework manifest versions."""
    importlib.import_module("agents")
    importlib.import_module("ros_sugar")
    from ament_index_python.packages import get_package_share_directory

    lock = json.loads(_LOCK_FILE.read_text(encoding="utf-8"))
    if os.environ.get("ROS_DISTRO") != lock["ros_distro"]:
        raise RuntimeError(f"expected a sourced ROS 2 {lock['ros_distro']} environment")
    versions = {}
    for package, entry in lock["packages"].items():
        expected = entry["manifest_version"]
        manifest = Path(get_package_share_directory(package)) / "package.xml"
        actual = ElementTree.parse(manifest).getroot().findtext("version")
        if actual != expected:
            raise RuntimeError(f"{package}: expected {expected}, found {actual}")
        versions[package] = actual
    _load_api()
    return versions


def _load_api():
    from agents.components.component_base import Component
    from agents.ros import ActionReturnType, Launcher, String, Topic, component_action
    from ros_sugar.config import BaseComponentConfig

    return Component, ActionReturnType, Launcher, String, Topic, component_action, BaseComponentConfig


class InteractionLoop:
    """Use one asyncio loop for the lifetime of the synchronous ROS callbacks."""

    def __init__(self, session: InteractionSession | CompanionSession):
        self._session = session
        self._loop = asyncio.new_event_loop()
        self._thread = Thread(target=self._serve, name="anyu-interaction", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        finally:
            self._loop.close()

    def handle_text(self, text: object) -> dict:
        return asyncio.run_coroutine_threadsafe(self._session.handle_text(text), self._loop).result()

    def get_robot_state(self) -> dict:
        return asyncio.run_coroutine_threadsafe(self._session.get_robot_state(), self._loop).result()

    def submit_message(self, message: str, publish) -> None:
        def on_progress(event):
            publish(asdict(event))

        def on_done(future):
            if future.cancelled():
                return
            try:
                reply = future.result()
            except Exception:
                reply = {"mode": "mock", "task_id": "interaction-error", "kind": "rejected", "status": "failed",
                         "error_code": "BACKEND_FAILURE", "reply": "交互暂不可用。", "state": None,
                         "runtime": None, "model_calls": 0}
            publish(reply)

        future = asyncio.run_coroutine_threadsafe(
            self._session.handle_message(message, progress=on_progress), self._loop,
        )
        future.add_done_callback(on_done)


def build_recipe(worker: InteractionLoop, *, companion: bool = False):
    Component, ActionReturnType, Launcher, String, Topic, component_action, BaseComponentConfig = _load_api()
    text_topic = Topic(name=INPUT_TOPIC, msg_type="String")
    feedback_topic = Topic(name=OUTPUT_TOPIC, msg_type="String")

    class AnyuInteractionComponent(Component):
        def __init__(self):
            self.allowed_inputs = {"Required": [String]}
            self.allowed_outputs = {"Required": [String]}
            super().__init__(
                component_name="anyu_interaction", inputs=[text_topic], outputs=[feedback_topic],
                trigger=text_topic, config=BaseComponentConfig(),
            )

        @component_action(active=True, description={
            "type": "function",
            "function": {
                "name": STATUS_SKILL,
                "description": "Read independently verified robot state from the Anyu Mock Runtime.",
                "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            },
        })
        def get_robot_state(self) -> ActionReturnType:
            result = worker.get_robot_state()
            return result["status"] == "completed", json.dumps(result, ensure_ascii=False)

        def _execution_step(self, **kwargs):
            text = self.trig_callbacks[text_topic.name].get_output()
            if text is None:
                return
            if companion:
                worker.submit_message(text, self._publish_feedback)
                return
            if is_status_text(text):
                _, reply = self.get_robot_state()
            else:
                reply = json.dumps(worker.handle_text(text), ensure_ascii=False)
            self.publishers_dict[feedback_topic.name].publish(reply)

        def _publish_feedback(self, feedback: dict) -> None:
            self.publishers_dict[feedback_topic.name].publish(json.dumps(feedback, ensure_ascii=False))

    launcher = Launcher()
    launcher.add_pkg(components=[AnyuInteractionComponent()], multiprocessing=False)
    return launcher


def main() -> int:
    parser = argparse.ArgumentParser(description="EmbodiedAgents text recipe on the local Mock backend")
    parser.add_argument("--check", action="store_true", help="Check imports and pinned package versions")
    parser.add_argument("--mode", choices=("status", "assistant"), default="status")
    parser.add_argument("--scenario", choices=SCENARIOS, default="success")
    parser.add_argument("--planner", choices=("deterministic", "llm"), default="deterministic")
    parser.add_argument("--interaction-config", type=Path, help="Override Mock interaction thresholds")
    parser.add_argument("--memory-db", type=Path, help="Enable local Mock household memory in assistant mode")
    args = parser.parse_args()
    if args.mode == "status" and args.planner == "llm":
        parser.error("the read-only status recipe uses the deterministic planner")
    if args.mode == "status" and args.memory_db is not None:
        parser.error("memory requires assistant mode")
    env = isolated_ros_environment()
    for name in os.environ.keys() - env.keys():
        os.environ.pop(name)
    os.environ.update(env)
    try:
        versions = check_stack()
        if args.check:
            print(json.dumps({"stack_check": "passed", "packages": versions}))
            return 0
        provider = ChatCompletionsProvider(ProviderConfig.from_env()) if args.planner == "llm" else None
        backend = MockBackend(args.scenario)
        if args.mode == "assistant":
            config = InteractionConfig.from_file(args.interaction_config) if args.interaction_config else InteractionConfig()
            memory = MemoryStore(args.memory_db) if args.memory_db is not None else None
            session = CompanionSession(backend, config=config, provider=provider, memory=memory)
        else:
            session = InteractionSession(backend)
        with InteractionLoop(session) as worker:
            build_recipe(worker, companion=args.mode == "assistant").bringup()
        return 0
    except (ImportError, RuntimeError, LookupError, OSError, ElementTree.ParseError, ContractError, sqlite3.Error) as error:
        print(f"EmbodiedAgents recipe: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
