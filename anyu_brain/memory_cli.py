"""Operate an explicitly selected local Mock memory database."""

import argparse
import asyncio
import json
import sqlite3
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

from .contracts import ContractError
from .interaction import CompanionSession
from .interaction_adapters import utc_stamp
from .memory import FactInput, Kind, MemoryStore, Source, Visibility
from .mock import MockBackend
from .planning_memory import PlanningMemory


def _seed(store: MemoryStore, path: Path) -> dict:
    records = json.loads(path.read_text(encoding="utf-8"))
    now = store.clock().replace(second=0, microsecond=0)
    facts = []
    for record in records:
        data = {**record}
        age = data.pop("age_seconds")
        data.update(kind=Kind(data["kind"]), source=Source(data["source"]),
                    visibility=Visibility(data.get("visibility", "local")),
                    observed_at=utc_stamp(now - timedelta(seconds=age)))
        if data["kind"] == Kind.PLACE:
            stored = store.query(Kind.PLACE, data["subject"], include_inactive=True, limit=1)
            if stored:
                facts.append(stored[0].id)
                continue
        facts.append(store.put(FactInput(**data)).id)
    return {"fact_ids": facts}


async def _transfer(store: MemoryStore) -> dict:
    session = CompanionSession(MockBackend(), memory=store)
    request = await session.handle_message("请把客厅桌上的玩具拿到书房桌")
    if request["status"] != "awaiting_confirmation":
        return request
    confirmation = await session.handle_message("确认")
    return {"request": request, "confirmation": confirmation}


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage offline Mock household semantic memory")
    parser.add_argument("--db", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed")
    seed.add_argument("fixture", type=Path)
    query = commands.add_parser("query")
    query.add_argument("text")
    export = commands.add_parser("export")
    export.add_argument("--output", type=Path)
    delete = commands.add_parser("delete")
    delete.add_argument("id", type=int)
    correct = commands.add_parser("correct-location")
    correct.add_argument("id", type=int)
    correct.add_argument("version", type=int)
    correct.add_argument("zone")
    correct.add_argument("--surface")
    preference = commands.add_parser("preference")
    preference.add_argument("key")
    preference.add_argument("value")
    preference.add_argument("--consent", action="store_true")
    preference.add_argument("--expected-version", type=int)
    commands.add_parser("purge")
    commands.add_parser("mock-transfer")
    args = parser.parse_args()
    try:
        store = MemoryStore(args.db)
        if args.command == "seed":
            result = _seed(store, args.fixture)
        elif args.command == "query":
            decision = PlanningMemory(store).resolve_query(args.text)
            result = ({"kind": decision.disposition, "error_code": decision.error_code, "reply": decision.reply}
                      if decision is not None else {"kind": "clarify", "reply": "请提供物品历史位置查询。"})
        elif args.command == "export":
            result = store.export()
            if args.output is not None:
                with args.output.open("x", encoding="utf-8") as output:
                    json.dump(result, output, ensure_ascii=False, indent=2)
                    output.write("\n")
                result = {"facts": len(result["facts"]), "revisions": len(result["revisions"])}
        elif args.command == "delete":
            result = {"deleted": store.delete(args.id)}
        elif args.command == "correct-location":
            result = asdict(store.correct_location(args.id, args.version, zone=args.zone, surface=args.surface))
        elif args.command == "preference":
            result = asdict(store.put(
                FactInput(Kind.PREFERENCE, args.key, Source.USER, utc_stamp(store.clock()), value=args.value),
                consent=args.consent, expected_version=args.expected_version,
            ))
        elif args.command == "purge":
            result = {"deleted": store.purge_expired()}
        else:
            result = asyncio.run(_transfer(store))
            confirmation = result.get("confirmation", result)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return int(confirmation["status"] != "completed" or confirmation.get("memory_status") != "saved")
    except ContractError as error:
        print(json.dumps({"status": "rejected", "error_code": error.error_code}))
        return 1
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"status": "failed", "reason": type(error).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
