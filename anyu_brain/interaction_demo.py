"""Default offline demo for companionship, confirmed transfer, recovery and safe stops."""

import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .contracts import ContractError
from .interaction import CompanionSession, InteractionConfig
from .interaction_adapters import MockTTS, ReplayASR, ReplayVision, utc_stamp
from .interaction_events import ASRResult, CancelRequest, EventKind, VisualObservation
from .mock import MockBackend

_REQUEST = "请把客厅桌上的玩具拿到书房桌"


def _write_jsonl(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as out:
        for entry in records:
            out.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")


def _truth(backend: MockBackend) -> dict:
    snapshot = backend.snapshot()
    return {
        "toy_surface": snapshot["object_surfaces"]["toy-1"], "holding": snapshot["robot"]["holding"],
        "estop": snapshot["robot"]["estop"], "zone": snapshot["robot"]["zone"],
        "dispatched_skills": [event["skill"] for event in backend.events()
                              if event["dispatched"] and not event["diagnostic"]],
    }


async def run(config: InteractionConfig, audit: Path | None, output: Path | None = None) -> int:
    now = datetime(2026, 11, 30, 3, tzinfo=timezone.utc)
    stale = VisualObservation("玩具", 0.95, utc_stamp(now - timedelta(seconds=3601)), "camera_link", "living_room")
    fresh = VisualObservation("玩具", 0.95, utc_stamp(now), "camera_link", "living_room")
    backend = MockBackend()
    speech = MockTTS()
    session = CompanionSession(
        backend, config=config, clock=lambda: now, tts=speech,
        asr=ReplayASR({"greeting": ASRResult("你好", 0.99), "confirm": ASRResult("确认", 0.99)}),
        vision=ReplayVision({"玩具": ((fresh,),)}),
    )
    progress = []
    replies = [
        ("chat", await session.handle_message("陪我聊聊")),
        ("state", await session.handle_message("介绍当前状态")),
        ("room", await session.handle_message("你在哪个房间")),
        ("asr_replay", await session.handle_audio("greeting")),
        ("vision_stale", await session.handle_event(session.new_event(EventKind.VISION, (stale,)))),
        ("vision_refresh", await session.handle_message("玩具在哪")),
        ("clarify", await session.handle_message("把那个拿到书房桌")),
        ("transfer_confirmation", await session.handle_message(_REQUEST)),
        ("transfer", await session.handle_audio("confirm", progress=progress.append)),
    ]
    transfer_truth = _truth(backend)
    interrupt_backend = MockBackend()
    interrupted = CompanionSession(interrupt_backend, config=config, clock=lambda: now)
    await interrupted.handle_message(_REQUEST)
    cancels = []

    def on_progress(event):
        feedback = event.payload
        if feedback.phase == "Verify" and feedback.step_id == "to-living-room":
            cancel = interrupted.new_event(EventKind.CANCEL, CancelRequest(feedback.task_id))
            cancels.append(asyncio.create_task(interrupted.handle_event(cancel)))

    completion = await interrupted.handle_message("确认", progress=on_progress)
    cancellation = await cancels[0] if cancels else None
    replies.extend((("cancel_requested", cancellation), ("cancelled_transfer", completion)))
    sessions = {"success": session, "user_cancel": interrupted}
    truth = {"transfer": transfer_truth, "cancelled_transfer": _truth(interrupt_backend)}

    for scenario in ("path_blocked", "timeout", "estop"):
        fault_backend = MockBackend(scenario)
        fault_session = CompanionSession(fault_backend, config=config, clock=lambda: now)
        sessions[scenario] = fault_session
        pending = await fault_session.handle_message(_REQUEST)
        replies.append((f"{scenario}_confirmation", pending))
        decision = await fault_session.handle_message("确认")
        replies.append((scenario, decision))
        truth[scenario] = _truth(fault_backend)
        if scenario in {"timeout", "estop"}:
            following = "请把客厅桌上的toy拿到书房桌" if scenario == "timeout" else _REQUEST
            retry_pending = await fault_session.handle_message(following)
            replies.append((f"{scenario}_blocked_confirmation", retry_pending))
            retry = await fault_session.handle_message("确认")
            replies.append((f"{scenario}_blocked", retry))
            truth[f"{scenario}_blocked"] = _truth(fault_backend)

    records = [{"case": name, "feedback": reply, **({"world_truth": truth[name]} if name in truth else {})}
               for name, reply in replies]
    for entry in records:
        print(json.dumps(entry, ensure_ascii=False, allow_nan=False))
    if audit is not None:
        _write_jsonl(audit, (event for item in sessions.values() for event in item.audit_records()))
    if output is not None:
        _write_jsonl(output / "demo.jsonl", records)
        _write_jsonl(output / "interaction.jsonl", (
            {"scenario": scenario, **event} for scenario, item in sessions.items() for event in item.audit_records()
        ))
        _write_jsonl(output / "runtime.jsonl", (
            {"scenario": scenario, **event} for scenario, item in sessions.items() for event in item.runtime_trace()
        ))

    result = dict(replies)
    successes = result["transfer"]["runtime"]
    passed = (
        result["chat"]["kind"] == "chat" and result["asr_replay"]["kind"] == "chat" and len(speech.reply_lengths) == 2
        and result["vision_stale"]["error_code"] == "STALE_STATE" and result["vision_refresh"]["kind"] == "object"
        and result["transfer_confirmation"]["status"] == "awaiting_confirmation"
        and successes is not None and len(successes["verified_steps"]) == 6
        and transfer_truth["toy_surface"] == "study_table"
        and bool(progress) and cancellation is not None and cancellation["status"] == "accepted"
        and completion["status"] == "cancelled" and truth["cancelled_transfer"]["dispatched_skills"] == ["navigate_to"]
        and truth["cancelled_transfer"]["toy_surface"] == "living_room_table"
        and all(result[f"{scenario}_confirmation"]["status"] == "awaiting_confirmation"
                for scenario in ("path_blocked", "timeout", "estop"))
        and result["path_blocked"]["status"] == "completed" and result["path_blocked"]["runtime"]["recoveries_used"] == 1
        and truth["path_blocked"]["toy_surface"] == "study_table"
        and result["timeout"]["status"] == "timed_out" and result["timeout"]["runtime"]["manual_review"]
        and all(result[f"{scenario}_blocked_confirmation"]["status"] == "awaiting_confirmation"
                for scenario in ("timeout", "estop"))
        and result["timeout_blocked"]["error_code"] == "STATE_UNAVAILABLE" and truth["timeout"] == truth["timeout_blocked"]
        and result["estop"]["error_code"] == result["estop_blocked"]["error_code"] == "ESTOP_ACTIVE"
        and truth["estop"] == truth["estop_blocked"] and truth["estop"]["estop"] and not truth["estop"]["dispatched_skills"]
    )
    return 0 if passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline Mock companionship scenarios")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--out", type=Path, help="Write demo replies, interaction audit and Runtime JSONL")
    args = parser.parse_args()
    try:
        config = InteractionConfig.from_file(args.config) if args.config else InteractionConfig()
        return asyncio.run(run(config, args.audit, args.out))
    except (ContractError, OSError) as error:
        print(json.dumps({"status": "rejected", "error_code": (
            error.error_code if isinstance(error, ContractError) else "OUTPUT_OR_CONFIG_UNAVAILABLE"
        ), "message": str(error)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
