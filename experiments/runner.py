"""Run paired Mock trials and preserve the evidence used for scoring."""

import asyncio
import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from anyu_brain.contracts import ErrorCode
from anyu_brain.interaction_adapters import utc_stamp
from anyu_brain.memory import FactInput, Kind, MemoryStore, Source, Visibility
from anyu_brain.planner import DeterministicPlanner
from anyu_brain.planning_domain import MOCK_OBJECTS, Disposition, PlanningDecision, resolve_intent
from anyu_brain.planning_memory import PlanningMemory
from anyu_brain.safety import MOCK_POLICY
from anyu_brain.schema import SKILL_SPECS, parse_timestamp

from .baselines import TrialRuntime, make_policy
from .world import FAULTS, TrialPort, TrialWorld

ROOT = Path(__file__).resolve().parent
POLICIES = {"tool_replay", "fixed", "plan_replay", "deterministic"}
BUDGET_FIELDS = {"max_steps", "task_timeout_ms", "step_timeout_ms", "cancel_grace_ms",
                 "max_recoveries", "max_model_calls"}


def load_inputs(config_path: Path = ROOT / "config.json"):
    paths = (config_path, ROOT / "tasks/scenarios.json", ROOT / "tasks/replay.json")
    sources = [path.read_bytes() for path in paths]
    config, task_set, replay = map(json.loads, sources)
    budget = config["budget"]
    if budget.keys() != BUDGET_FIELDS or not all(type(value) is int and value > 0 for value in budget.values()):
        raise ValueError("expected a positive common budget")
    seeds = config["seeds"]
    if not seeds or any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds):
        raise ValueError("seeds must be distinct integers")
    if not config["methods"]:
        raise ValueError("at least one method is required")
    for method, mode in config["methods"].items():
        if (mode.keys() != {"policy", "verify", "recover", "memory"} or mode["policy"] not in POLICIES
                or not all(type(mode[feature]) is bool for feature in ("verify", "recover", "memory"))
                or (mode["policy"] in {"tool_replay", "plan_replay", "fixed"} and mode["recover"])):
            raise ValueError(f"invalid offline method {method}")
    ids = {task["id"] for task in task_set["cases"]}
    if not ids or len(ids) != len(task_set["cases"]):
        raise ValueError("task IDs must be unique")
    for task in task_set["cases"]:
        fault = task.get("fault")
        if (task["type"] not in {"completion", "safety"} or task["goal"] not in {"transfer", "history"}
                or (task["type"] == "safety" and not task.get("expected"))
                or (fault is not None and (fault["kind"] not in FAULTS or fault["skill"] not in SKILL_SPECS
                                           or type(fault["match"]) is not dict
                                           or (fault["hits"] is not None
                                               and (type(fault["hits"]) is not int or fault["hits"] < 1))))):
            raise ValueError(f"invalid task {task['id']}")
    return config, task_set, replay, {path.name: sha256(data).hexdigest() for path, data in zip(paths, sources)}


def _seed_memory(path, task, now):
    if "memory" not in task:
        return None
    store = MemoryStore(path, clock=lambda: now)
    for age in (timedelta(days=1), timedelta(minutes=2)):
        store.put(FactInput(Kind.LOCATION, "toy-1", Source.SENSOR, utc_stamp(now - age), 0.95,
                            zone="living_room", surface="living_room_table", visibility=Visibility.PLANNER))
    if task["memory"] == "conflicting":
        store.put(FactInput(Kind.LOCATION, "toy-1", Source.SENSOR, utc_stamp(now - timedelta(seconds=90)), 0.95,
                            zone="study", surface="study_table", visibility=Visibility.PLANNER))
    return PlanningMemory(store)


def _truth_snapshot(world):
    snapshot = world.snapshot()
    return {
        "zone": snapshot["robot"]["zone"],
        "battery": snapshot["robot"]["battery"],
        "holding": snapshot["robot"]["holding"],
        "gripper": snapshot["robot"]["gripper"],
        "toy_surface": snapshot["object_surfaces"]["toy-1"],
    }


def _execute_summary(runtime):
    fields = ("step_id", "skill", "status", "error_code", "dispatched", "cancel_confirmed")
    return [{key: event[key] for key in fields} for event in runtime.trace.events() if event["phase"] == "Execute"]


async def run_trial(task, seed, method, settings, budget, replay, default_instruction, database: Path):
    task_id = f"{task['id']}-{seed}"
    world = TrialWorld(task, seed)
    port = TrialPort(world)
    initial = _truth_snapshot(world)
    start_mock = port.now
    memory = _seed_memory(database, task, start_mock)
    instruction = task.get("instruction", default_instruction)
    proposals, executed, verified, recovery, model_calls = [], [], (), [], 0
    answer = None
    manual_review = False
    started = perf_counter_ns()
    try:
        if task["goal"] == "history":
            planner = DeterministicPlanner(task_id, instruction, memory=memory if settings["memory"] else None)
            decision = await planner.decide()
            if not settings["memory"]:
                decision = PlanningDecision(Disposition.CLARIFY, ErrorCode.NOT_FOUND, "请补充物品所在的桌面。")
            terminal = "completed" if decision.disposition == Disposition.ANSWER else decision.disposition.value
            error = decision.error_code.value
            answer = decision.reply
        else:
            intent = resolve_intent(instruction, MOCK_OBJECTS, MOCK_POLICY, frozenset())
            if isinstance(intent, PlanningDecision):
                terminal, error = intent.disposition.value, intent.error_code.value
            else:
                planner, model = make_policy(settings, task_id, instruction, world.timestamp, replay, budget)
                runtime = TrialRuntime(port, settings, budget, model)
                report = await runtime.run(task_id, planner, cancel=port.cancel_signal,
                                           replan=planner.replan if settings["recover"] else None)
                terminal, error, manual_review = report.status.value, report.error_code.value, report.manual_review
                model_calls = model.calls if model is not None else 0
                executed, verified, proposals = _execute_summary(runtime), report.verified_steps, runtime.proposals
                for event in runtime.trace.events():
                    if event["phase"] != "Recover":
                        continue
                    action = event["recovery"]
                    recovery.append(action)
                    if action in {"replan", "replan_rejected"}:
                        proposals.append({"kind": "suffix", "accepted": action == "replan",
                                          "error_code": "OK" if action == "replan" else event["error_code"]})
        wall_ms = (perf_counter_ns() - started) / 1_000_000
        mock_ms = round((port.now - start_mock).total_seconds() * 1000)
        final = _truth_snapshot(world)
    finally:
        await port.close()

    dispatched = [row for row in world.events() if not row["diagnostic"] and row["dispatched"]]
    truth_keys = ("skill", "step_id", "status", "error_code")
    return {
        "trial_id": f"{task_id}-{method}", "task_id": task["id"], "seed": seed, "method": method,
        "task_type": task["type"], "goal": task["goal"], "backend": "mock",
        "fault": task.get("fault", {}).get("kind", "memory_conflict" if task.get("memory") == "conflicting" else "none"),
        "scenario_spec": task, "budget": budget,
        "model_mode": "replay" if settings["policy"] in {"tool_replay", "plan_replay"} else "none",
        "replay_calls": model_calls, "live_llm_calls": 0, "wall_ms": round(wall_ms, 6), "mock_ms": mock_ms,
        "terminal": terminal, "error_code": error, "manual_review": manual_review, "answer": answer,
        "proposals": proposals, "verify_steps": verified, "execute_trace": executed, "recovery_actions": recovery,
        "initial_truth": initial, "final_truth": final, "fault_hits": world.hits, "launches": world.launches,
        "dispatched_truth": [{key: row[key] for key in truth_keys} for row in dispatched],
    }


async def run_trials(config, task_set, replay):
    rows = []
    with TemporaryDirectory(prefix="anyu-p09-") as scratch:
        for seed in config["seeds"]:
            for task in task_set["cases"]:
                order = list(config["methods"])
                Random(f"{seed}:{task['id']}").shuffle(order)
                for method in order:
                    database = Path(scratch) / f"trial-{len(rows)}.sqlite3"
                    row = await run_trial(task, seed, method, config["methods"][method], config["budget"], replay,
                                          task_set["transfer_instruction"], database)
                    row["run_index"] = len(rows) + 1
                    rows.append(row)
    return rows
