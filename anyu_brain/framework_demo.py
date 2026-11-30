"""Demonstrate the P05 interaction bridge without importing ROS or EmbodiedAgents."""

import asyncio
import json

from .interaction_bridge import InteractionSession
from .mock import MockBackend


async def _run() -> int:
    tasks = (
        ("state", "success", "查询状态", "state", "completed"),
        ("chat", "success", "你好", "chat", "completed"),
        ("clarification", "success", "把那个拿到书房桌", "clarify", "rejected"),
        ("transfer", "success", "请把客厅桌上的玩具拿到书房桌", "task", "completed"),
        ("recovery", "path_blocked", "请把客厅桌上的玩具拿到书房桌", "task", "completed"),
    )
    passed = True
    for name, scenario, instruction, expected_kind, expected_status in tasks:
        backend = MockBackend(scenario)
        session = InteractionSession(backend, status_only=name == "state")
        reply = await session.handle_text(instruction)
        snapshot = backend.snapshot()
        if name in {"transfer", "recovery"}:
            passed &= snapshot["object_surfaces"]["toy-1"] == "study_table"
        if name == "recovery":
            passed &= reply["runtime"]["recoveries_used"] == 1
        passed &= (reply["kind"], reply["status"]) == (expected_kind, expected_status)
        print(json.dumps({"transport": "offline", "case": name, "feedback": reply,
                          "toy_surface": snapshot["object_surfaces"]["toy-1"]}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))
