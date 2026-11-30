import asyncio
import json
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue
from unittest.mock import patch

from anyu_brain.embodiedagents_recipe import InteractionLoop
from anyu_brain.interaction import CompanionSession, InteractionConfig
from anyu_brain.interaction_adapters import MockTTS, ReplayASR, ReplayVision, utc_stamp
from anyu_brain.interaction_events import ASRResult, CancelRequest, EventKind, InteractionEvent, VisualObservation
from anyu_brain.mock import MockBackend
from anyu_brain.mock_runtime_backend import MockRuntimeBackend
from anyu_brain.plan_validator import default_draft
from anyu_brain.planning_domain import Intent, MOCK_OBJECTS
from anyu_brain.safety import MOCK_POLICY

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 30, 3, tzinfo=timezone.utc)
REQUEST = "请把客厅桌上的玩具拿到书房桌"


def submitted(mock):
    return [event for event in mock.events() if not event["diagnostic"]]


def sample(*, confidence=0.95, zone="living_room", age=0, frame="camera_link"):
    return VisualObservation("玩具", confidence, utc_stamp(NOW - timedelta(seconds=age)), frame, zone)


class CompanionTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_status_room_and_known_object_query_use_no_motion(self):
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW)
        for text, kind in (("陪我聊聊", "chat"), ("你好", "chat"), ("介绍当前状态", "state"),
                           ("你在哪个房间", "room"), ("玩具在哪", "object")):
            with self.subTest(kind=kind):
                reply = await session.handle_message(text)
                self.assertEqual((reply["kind"], reply["status"]), (kind, "completed"))
        self.assertEqual([event["skill"] for event in submitted(mock)], ["get_robot_state", "get_robot_state"])
        self.assertEqual((await session.handle_message("那个在哪"))["kind"], "clarify")
        self.assertEqual((await session.handle_message("去书房"))["error_code"], "FORBIDDEN")

    async def test_voice_replay_and_tts_obey_final_and_confidence_rules(self):
        mock, tts = MockBackend(), MockTTS()
        asr = ReplayASR({
            "greeting": ASRResult("你好", 0.95), "partial": ASRResult("确认", 0.99, False),
            "unclear": ASRResult("确认", 0.20), "confirm": ASRResult("确认", 0.95),
        })
        session = CompanionSession(mock, asr=asr, tts=tts, clock=lambda: NOW)
        self.assertEqual((await session.handle_audio("greeting"))["kind"], "chat")
        self.assertEqual((await session.handle_message(REQUEST))["kind"], "confirmation")
        self.assertEqual((await session.handle_audio("partial"))["status"], "ignored")
        self.assertEqual((await session.handle_audio("unclear"))["error_code"], "LOW_CONFIDENCE")
        self.assertEqual(submitted(mock), [])
        reply = await session.handle_audio("confirm")
        self.assertEqual(reply["status"], "completed")
        self.assertEqual(len(tts.reply_lengths), 3)
        self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "study_table")
        self.assertEqual((await session.handle_audio("missing"))["error_code"], "CAPABILITY_UNAVAILABLE")

    async def test_stale_low_confidence_conflicting_and_bad_frame_vision_refresh(self):
        for evidence, code in (
            ((sample(age=5),), "STALE_STATE"),
            ((sample(age=-1),), "STALE_STATE"),
            ((sample(confidence=0.4),), "LOW_CONFIDENCE"),
            ((sample(), sample(zone="study")), "STATE_CONFLICT"),
            ((sample(frame="unknown_frame"),), "FRAME_NOT_ALLOWED"),
        ):
            with self.subTest(code=code):
                mock = MockBackend()
                vision = ReplayVision({"玩具": ((sample(),),)})
                session = CompanionSession(mock, vision=vision, clock=lambda: NOW)
                first = await session.handle_event(session.new_event(EventKind.VISION, evidence))
                self.assertEqual((first["kind"], first["error_code"]), ("clarify", code))
                reply = await session.handle_message("玩具在哪里")
                self.assertEqual((reply["kind"], reply["error_code"]), ("object", "OK"))
                self.assertIn("客厅", reply["reply"])
                older = session.new_event(EventKind.VISION, (sample(age=5),))
                self.assertEqual((await session.handle_event(older))["error_code"], "STALE_STATE")
                self.assertEqual(submitted(mock), [])

    async def test_unresolved_vision_conflict_blocks_confirmation_and_motion(self):
        mock = MockBackend()
        vision = ReplayVision({"玩具": ((sample(), sample(zone="study")),)})
        session = CompanionSession(mock, vision=vision, clock=lambda: NOW)
        reply = await session.handle_message(REQUEST)
        self.assertEqual((reply["kind"], reply["error_code"]), ("clarify", "STATE_CONFLICT"))
        self.assertEqual((await session.handle_message("确认"))["error_code"], "PRECONDITION_FAILED")
        self.assertEqual(submitted(mock), [])

    async def test_conflicting_vision_received_while_refreshing_is_not_overwritten(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        class Vision:
            async def refresh(self, object_name):
                entered.set()
                await release.wait()
                return (sample(),)

        mock = MockBackend()
        session = CompanionSession(mock, vision=Vision(), clock=lambda: NOW)
        pending = asyncio.create_task(session.handle_message(REQUEST))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await session.handle_event(session.new_event(EventKind.VISION, (sample(zone="study"),)))
        finally:
            release.set()
        self.assertEqual((await pending)["error_code"], "STATE_CONFLICT")
        self.assertEqual(submitted(mock), [])

    async def test_confirmation_expires_and_older_confirmation_cannot_authorize_new_request(self):
        mock = MockBackend()
        current = [NOW]
        listening, release = asyncio.Event(), asyncio.Event()

        class DelayedASR:
            async def transcribe(self, sample_ref):
                listening.set()
                await release.wait()
                return ASRResult("确认", 0.99)

        session = CompanionSession(mock, clock=lambda: current[0], config=InteractionConfig(confirmation_timeout_s=3),
                                   asr=DelayedASR())
        old_confirmation = session.new_event(EventKind.TEXT, "确认")
        audio = asyncio.create_task(session.handle_audio("older-voice"))
        try:
            await asyncio.wait_for(listening.wait(), timeout=2)
            current[0] += timedelta(seconds=1)
            self.assertEqual((await session.handle_message(REQUEST))["status"], "awaiting_confirmation")
        finally:
            release.set()
        self.assertEqual((await session.handle_event(old_confirmation))["error_code"], "PRECONDITION_FAILED")
        self.assertEqual((await audio)["error_code"], "PRECONDITION_FAILED")
        current[0] += timedelta(seconds=3)
        self.assertEqual((await session.handle_message("确认"))["error_code"], "PRECONDITION_FAILED")
        self.assertEqual(submitted(mock), [])

    async def test_cancelling_pending_confirmation_clears_it_without_runtime_dispatch(self):
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW)
        await session.handle_message(REQUEST)
        self.assertEqual((await session.handle_message("取消"))["status"], "cancelled")
        self.assertEqual((await session.handle_message("确认"))["error_code"], "PRECONDITION_FAILED")
        self.assertEqual(mock.events(), [])

    async def test_changed_location_must_be_resolved_again_at_confirmation(self):
        mock = MockBackend()
        vision = ReplayVision({"玩具": ((sample(),),)})
        session = CompanionSession(mock, vision=vision, clock=lambda: NOW)
        self.assertEqual((await session.handle_message(REQUEST))["kind"], "confirmation")
        await session.handle_event(session.new_event(EventKind.VISION, (sample(zone="study"),)))
        reply = await session.handle_message("确认")
        self.assertEqual(reply["error_code"], "STATE_CONFLICT")
        self.assertEqual(submitted(mock), [])

    async def test_completed_transfer_has_progress_and_cannot_be_reconfirmed(self):
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW)
        progress = []
        self.assertEqual((await session.handle_message(REQUEST))["kind"], "confirmation")
        self.assertEqual(submitted(mock), [])
        confirmation = session.new_event(EventKind.TEXT, "确认")
        result = await session.handle_event(confirmation, progress=progress.append)
        self.assertEqual((result["status"], len(result["runtime"]["verified_steps"])), ("completed", 6))
        self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "study_table")
        self.assertTrue(all(event.kind == EventKind.TASK_FEEDBACK and event.payload.task_id == result["task_id"]
                            for event in progress))
        self.assertEqual(progress[-1].payload.phase, "Terminal")
        self.assertEqual((await session.handle_event(confirmation))["error_code"], "INVALID_ARGUMENT")
        self.assertEqual((await session.handle_message("确认"))["error_code"], "PRECONDITION_FAILED")
        self.assertEqual(len(submitted(mock)), 6)

    async def test_text_interrupt_after_first_step_prevents_further_dispatch(self):
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW)
        await session.handle_message(REQUEST)
        cancel_tasks = []

        def on_progress(event):
            if event.payload.phase == "Verify" and event.payload.step_id == "to-living-room":
                cancel_tasks.append(asyncio.create_task(session.handle_message("停一下")))

        result = await session.handle_message("确认", progress=on_progress)
        self.assertEqual(len(cancel_tasks), 1)
        self.assertEqual((await cancel_tasks[0])["status"], "accepted")
        self.assertEqual((result["status"], result["error_code"]), ("cancelled", "CANCELLED"))
        self.assertEqual([event["skill"] for event in submitted(mock)], ["navigate_to"])
        self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "living_room_table")

    async def test_cancel_event_reaches_runtime_during_async_execution(self):
        ready, release = asyncio.Event(), asyncio.Event()
        cancelled = []

        class SlowMockBackend(MockRuntimeBackend):
            async def execute(self, request, execution_id, feedback):
                ready.set()
                await release.wait()
                return {**{key: request[key] for key in ("schema_version", "task_id", "step_id", "request_id", "skill")},
                        "timestamp": request["timestamp"], "status": "cancelled", "error_code": "CANCELLED",
                        "message": "", "state_consistency": "unverified", "recoverability": "none",
                        "evidence": [], "data": None}

            async def cancel(self, execution_id):
                cancelled.append(execution_id)
                release.set()
                return True

        mock = MockBackend()
        with patch("anyu_brain.interaction_bridge.MockRuntimeBackend", SlowMockBackend):
            session = CompanionSession(mock, clock=lambda: NOW)
        await session.handle_message(REQUEST)
        running = asyncio.create_task(session.handle_message("确认"))
        try:
            await asyncio.wait_for(ready.wait(), timeout=2)
            mismatch = session.new_event(EventKind.CANCEL, CancelRequest("another-task"))
            self.assertEqual((await session.handle_event(mismatch))["error_code"], "INVALID_ARGUMENT")
            cancel = session.new_event(EventKind.CANCEL, CancelRequest())
            self.assertEqual((await session.handle_event(cancel))["status"], "accepted")
            reply = await asyncio.wait_for(running, timeout=2)
        finally:
            release.set()
        self.assertEqual(reply["status"], "cancelled")
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(submitted(mock), [])

    async def test_confirmation_sends_only_canonical_command_and_minimal_context_to_model(self):
        class Provider:
            def __init__(self):
                self.data = []

            async def complete(self, prompt):
                data = json.loads(prompt.data)
                self.data.append(data)
                return json.dumps(default_draft(data["task_id"], Intent("study_table", MOCK_OBJECTS[0]), MOCK_POLICY))

        mock, provider = MockBackend(), Provider()
        phrase = "麻烦把客厅桌上的玩具拿到书房桌上"
        session = CompanionSession(mock, provider=provider, clock=lambda: NOW)
        self.assertEqual((await session.handle_event(session.new_event(EventKind.ASR, ASRResult(phrase, 0.95))))["kind"],
                         "confirmation")
        self.assertEqual(provider.data, [])
        self.assertEqual((await session.handle_message("确认"))["status"], "completed")
        prompt, = provider.data
        self.assertEqual(prompt["instruction"], "把toy-1从living_room搬到study_table")
        self.assertEqual([item["reference"] for item in prompt["known_objects"]], ["toy-1"])
        serialized = json.dumps(session.audit_records(), ensure_ascii=False)
        self.assertNotIn(phrase, serialized)
        self.assertNotIn("camera_link", serialized)
        self.assertNotIn("请确认将客厅", serialized)

    async def test_media_fields_forged_feedback_and_foreign_session_are_rejected(self):
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW)
        event = session.new_event(EventKind.ASR, ASRResult("你好", 0.95))
        raw = asdict(event)
        raw["payload"]["raw_audio"] = "private-audio-contents"
        self.assertEqual((await session.handle_message(json.dumps(raw)))["error_code"], "INVALID_ARGUMENT")
        raw.update(kind="task_feedback", payload={"phase": "Terminal"})
        self.assertEqual((await session.handle_message(json.dumps(raw)))["error_code"], "FORBIDDEN")
        foreign = InteractionEvent("another", "different-session", utc_stamp(NOW), EventKind.TEXT, REQUEST)
        self.assertEqual((await session.handle_event(foreign))["error_code"], "FORBIDDEN")
        self.assertNotIn("private-audio-contents", json.dumps(session.audit_records()))
        self.assertEqual(submitted(mock), [])


class FrameworkWorkerTests(unittest.TestCase):
    def test_recipe_worker_can_submit_asr_events_without_blocking_on_result(self):
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW)
        responses = Queue()
        event = session.new_event(EventKind.ASR, ASRResult("你好", 0.95))
        with InteractionLoop(session) as worker:
            self.assertIsNone(worker.submit_message(json.dumps(asdict(event)), responses.put))
            result = responses.get(timeout=3)
        self.assertEqual((result["kind"], result["status"]), ("chat", "completed"))
        self.assertEqual(submitted(mock), [])

    def test_checked_in_config_matches_the_mock_defaults(self):
        self.assertEqual(InteractionConfig.from_file(ROOT / "config/interaction.json"), InteractionConfig())
