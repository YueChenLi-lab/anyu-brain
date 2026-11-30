"""Run the fixed toy transfer entirely in the Mock home."""

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

from .contracts import SCHEMA_VERSION, Outcome, SkillResult
from .mock import MockBackend
from .mock_scenarios import SCENARIOS


def run_demo(backend: MockBackend) -> list[SkillResult]:
    steps = (
        ("observe", "get_robot_state", {"category": "all"}),
        ("to-living-room", "navigate_to", {"target_zone": "living_room"}),
        ("find", "find_object", {"object_name": "玩具"}),
        ("pick", "pick_object", None),
        ("to-study", "navigate_to", {"target_zone": "study"}),
        ("place", "place_object", {"target_surface": "study_table"}),
        ("speak", "speak", {"text": "玩具已送到书房桌上。", "tone": "friendly"}),
    )
    results: list[SkillResult] = []
    for step_id, skill, parameters in steps:
        if parameters is None:
            found = results[-1]["data"]
            assert found is not None  # P01 requires a payload for a successful detection.
            parameters = {"object_id": found["object_id"], "pose_3d": found["pose_3d"]}
        request = {
            "schema_version": SCHEMA_VERSION, "task_id": "toy-transfer", "step_id": step_id,
            "request_id": f"demo-{step_id}", "skill": skill, "timestamp": backend.timestamp,
            "timeout_ms": 1000, "parameters": parameters,
        }
        submit = backend.observe_state if step_id == "observe" else backend.execute
        result = submit(request)
        results.append(result)
        if result["status"] != Outcome.COMPLETED:
            break
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline toy transfer in a Mock home")
    parser.add_argument("--scenario", choices=SCENARIOS, default="success")
    parser.add_argument("--event-log", type=Path, help="Write Mock events to a JSONL file")
    args = parser.parse_args(argv)

    backend = MockBackend(args.scenario)
    results = run_demo(backend)
    if args.event_log is not None:
        args.event_log.parent.mkdir(parents=True, exist_ok=True)
        with args.event_log.open("w", encoding="utf-8", newline="\n") as event_log:
            for event in backend.events():
                event_log.write(json.dumps(event, ensure_ascii=False) + "\n")
    last_result = results[-1]
    print(json.dumps({
        "mode": "mock", "scenario": args.scenario, "status": last_result["status"],
        "steps_reported": len(results), "last_result": last_result, "snapshot": backend.snapshot(),
    }, ensure_ascii=False, indent=2))
    return 0 if last_result["status"] == Outcome.COMPLETED else 1


if __name__ == "__main__":
    raise SystemExit(main())
