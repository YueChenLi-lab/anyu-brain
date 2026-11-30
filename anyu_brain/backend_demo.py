"""Run the same P08 contract exercise using either isolated Mock backend."""

import argparse
import asyncio
import json
from contextlib import contextmanager
from pathlib import Path

from .contracts import SCHEMA_VERSION, ContractError, Outcome
from .mock import MockBackend
from .mock_runtime_backend import MockRuntimeBackend
from .planner import DeterministicPlanner
from .planning_domain import MOCK_OBJECTS
from .ros2_backend import Ros2MockBackend
from .ros2_protocol import decode, mock_namespace, timestamp
from .runtime import FixedPlanner, Runtime, RuntimeLimits
from .runtime_backend import RuntimeBackend

BACKENDS = ("mock", "ros2_mock")
TRANSFER = "请把客厅桌上的玩具拿到书房桌"


@contextmanager
def open_backend(kind: str = "mock", mock_id: str | None = None):
    if kind == "mock" and mock_id is None:
        yield MockRuntimeBackend(MockBackend())
    elif kind == "ros2_mock":
        mock_namespace(mock_id)
        from .ros2_native import open_transport

        with open_transport(mock_id) as wire:
            yield Ros2MockBackend(wire, mock_id)
    else:
        raise ValueError("select mock or ros2_mock with the appropriate session ID")


async def exercise_backend(backend: RuntimeBackend) -> dict:
    runtime = Runtime(backend, limits=RuntimeLimits(cancel_grace_ms=500))
    read = await runtime.run("p08-read", FixedPlanner({
        "schema_version": SCHEMA_VERSION, "task_id": "p08-read", "timestamp": timestamp(backend.now),
        "steps": [{
            "step_id": "read-state", "skill": "get_robot_state", "depends_on": [], "timeout_ms": 1000,
            "parameters": {"category": "all"},
        }],
    }))
    report = {"state_query": read.summary(), "transfer": None, "final_zone": None, "toy_surface": None}
    if read.status == Outcome.COMPLETED:
        task_id = "p08-transfer"
        planner = DeterministicPlanner(task_id, TRANSFER, objects=MOCK_OBJECTS)
        transfer = await runtime.run(task_id, planner, replan=planner.replan)
        report["transfer"] = transfer.summary()
        if transfer.status == Outcome.COMPLETED:
            sample = await backend.observe(task_id)
            report["final_zone"] = sample.state["zone"] if sample.state is not None else None
            report["toy_surface"] = (sample.object_surfaces or {}).get("toy-1")
    return report


async def _demo(backend: RuntimeBackend) -> dict:
    if isinstance(backend, Ros2MockBackend):
        await backend.wait_ready(4)
    return await exercise_backend(backend)


def main() -> int:
    parser = argparse.ArgumentParser(description="P08 isolated backend contract exercise")
    parser.add_argument("--backend", choices=BACKENDS)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--mock-id")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        selected = "mock"
        if args.config is not None:
            config = decode(args.config.read_text(encoding="utf-8"))
            if config.keys() != {"backend"} or config["backend"] not in BACKENDS:
                raise ValueError("config must select mock or ros2_mock")
            selected = config["backend"]
        selected = args.backend or selected
        if args.check:
            if selected == "ros2_mock":
                from .ros2_native import check_stack

                print(json.dumps({"backend": selected, "packages": check_stack()}))
            else:
                print(json.dumps({"backend": selected}))
            return 0
        with open_backend(selected, args.mock_id) as backend:
            result = asyncio.run(_demo(backend))
        print(json.dumps({"backend": selected, **result}, ensure_ascii=False))
        return int(result["toy_surface"] != "study_table" or result["final_zone"] != "study")
    except (ImportError, OSError, RuntimeError, LookupError, ValueError) as error:
        code = error.error_code.value if isinstance(error, ContractError) else None
        print(json.dumps({"status": "unavailable", "type": type(error).__name__, "detail": str(error),
                          "error_code": code}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
