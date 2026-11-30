"""Run the six-step toy transfer through the asynchronous Runtime."""

import argparse
import asyncio
import json
from pathlib import Path

from .contracts import SCHEMA_VERSION, Outcome, TaskPlan
from .mock import MockBackend
from .mock_runtime_backend import MockRuntimeBackend
from .mock_scenarios import SCENARIOS
from .runtime import FixedPlanner, Runtime, RuntimeLimits


def toy_plan(timestamp: str, task_id: str = "runtime-toy-transfer") -> TaskPlan:
    actions = (
        ("to-living-room", "navigate_to", {"target_zone": "living_room"}),
        ("find", "find_object", {"object_name": "玩具"}),
        ("pick", "pick_object", {"observation_step_id": "find"}),
        ("to-study", "navigate_to", {"target_zone": "study"}),
        ("place", "place_object", {"target_surface": "study_table"}),
        ("speak", "speak", {"text": "玩具已送到书房桌上。", "tone": "friendly"}),
    )
    return {
        "schema_version": SCHEMA_VERSION, "task_id": task_id, "timestamp": timestamp,
        "steps": [
            {"step_id": step_id, "skill": skill, "parameters": parameters, "timeout_ms": 1000,
             "depends_on": [actions[index - 1][0]] if index else []}
            for index, (step_id, skill, parameters) in enumerate(actions)
        ],
    }


async def _demo(scenario: str, trace: Path | None) -> int:
    mock = MockBackend(scenario)
    runtime = Runtime(MockRuntimeBackend(mock), limits=RuntimeLimits(recovery_budget=1))
    plan = toy_plan(mock.timestamp)
    report = await runtime.run(plan["task_id"], FixedPlanner(plan))
    if trace is not None:
        runtime.trace.write_jsonl(trace)
    snapshot = mock.snapshot()
    summary = {
        "mode": "mock", "scenario": scenario, **report.summary(),
        "zone": snapshot["robot"]["zone"], "holding": snapshot["robot"]["holding"],
        "toy_surface": snapshot["object_surfaces"]["toy-1"],
    }
    if report.manual_review:
        summary["operator_action"] = "请人工确认本次模拟动作结果及状态。"
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report.status == Outcome.COMPLETED else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Run six-phase skill execution in the offline Mock home")
    parser.add_argument("--scenario", choices=SCENARIOS, default="success")
    parser.add_argument("--trace", type=Path, help="Write the runtime trace to a JSONL file")
    args = parser.parse_args()
    return asyncio.run(_demo(args.scenario, args.trace))


if __name__ == "__main__":
    raise SystemExit(main())
