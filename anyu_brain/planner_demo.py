"""Run an offline natural-language request through P04 and the P03 Mock Runtime."""

import argparse
import asyncio
import json

from .contracts import ContractError, Outcome
from .mock import MockBackend
from .mock_runtime_backend import MockRuntimeBackend
from .mock_scenarios import SCENARIOS
from .model_provider import ChatCompletionsProvider, ProviderConfig
from .planner import DeterministicPlanner, LLMPlanner
from .planning_domain import MOCK_OBJECTS, Disposition
from .runtime import Runtime


async def _run(args) -> int:
    mock = MockBackend(args.scenario)
    task_id = "planner-demo"
    if args.planner == "llm":
        provider = ChatCompletionsProvider(ProviderConfig.from_env())
        planner = LLMPlanner(task_id, args.instruction, provider, objects=MOCK_OBJECTS)
    else:
        planner = DeterministicPlanner(task_id, args.instruction, objects=MOCK_OBJECTS)

    decision = await planner.decide(mock.snapshot()["robot"])
    summary = {
        "mode": "mock", "planner": args.planner, "disposition": decision.disposition,
        "error_code": decision.error_code, "reply": decision.reply,
    }
    if decision.plan is not None:
        report = await Runtime(MockRuntimeBackend(mock)).run(task_id, planner, replan=planner.replan)
        summary["runtime"] = report.summary()
        summary["toy_surface"] = mock.snapshot()["object_surfaces"]["toy-1"]
        final_decision = planner.latest_decision
        if final_decision.disposition == Disposition.CLARIFY:
            summary["reply"] = final_decision.reply
            summary["planning_error_code"] = final_decision.error_code
        succeeded = report.status == Outcome.COMPLETED
    else:
        succeeded = decision.disposition in {Disposition.CHAT, Disposition.ANSWER}
    summary["model_calls"] = planner.model_calls
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if succeeded else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Plan a Chinese instruction and use the offline Mock Runtime")
    parser.add_argument("--instruction", default="请把客厅桌上的玩具拿到书房桌上")
    parser.add_argument("--planner", choices=("deterministic", "llm"), default="deterministic")
    parser.add_argument("--scenario", choices=SCENARIOS, default="success")
    try:
        return asyncio.run(_run(parser.parse_args()))
    except ContractError as error:
        print(json.dumps(error.to_dict(), ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
