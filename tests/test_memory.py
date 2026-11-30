import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from anyu_brain.contracts import ContractError, ErrorCode, Outcome, StateConsistency
from anyu_brain.interaction import CompanionSession
from anyu_brain.interaction_adapters import ReplayVision, utc_stamp
from anyu_brain.memory import FactInput, Kind, MemoryStore, Retention, Source, Visibility
from anyu_brain.mock import MockBackend
from anyu_brain.mock_runtime_backend import MockRuntimeBackend
from anyu_brain.mock_scenarios import Fault, MockScenario
from anyu_brain.planner import DeterministicPlanner, LLMPlanner
from anyu_brain.planning_domain import Disposition
from anyu_brain.planning_memory import PlanningMemory
from anyu_brain.runtime import FixedPlanner, Runtime, TaskReport, VerifiedPlacement
from anyu_brain.runtime_demo import toy_plan


NOW = datetime(2026, 11, 30, 3, tzinfo=timezone.utc)
REQUEST = "请把客厅桌上的玩具拿到书房桌"


def location(at=NOW, *, zone="living_room", source=Source.SENSOR, confidence=0.95,
             visibility=Visibility.PLANNER):
    surface = {"living_room": "living_room_table", "study": "study_table"}.get(zone)
    return FactInput(Kind.LOCATION, "toy-1", source, utc_stamp(at), confidence, zone, surface,
                     visibility=visibility)


class StorageTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "household.sqlite3"
        self.now = NOW
        self.store = MemoryStore(self.path, clock=lambda: self.now, retention=Retention(location_days=2))

    def test_migration_and_restart_keep_all_three_types_and_provenance(self):
        place = self.store.put(FactInput(Kind.PLACE, "living_room_table", Source.MAP, utc_stamp(NOW),
                                         zone="living_room", value="mock-map:table"))
        sighting = self.store.put(location())
        pref = self.store.put(FactInput(Kind.PREFERENCE, "reply_length", Source.USER, utc_stamp(NOW), value="brief"),
                              consent=True)
        reopened = MemoryStore(self.path, clock=lambda: self.now)
        self.assertEqual({f.id for f in reopened.query()}, {place.id, sighting.id, pref.id})
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        data = reopened.export()
        self.assertEqual([record["source"] for record in data["facts"]],
                         ["map_config", "sensor_observation", "user_statement"])
        self.assertEqual(len(data["revisions"]), 3)
        self.assertTrue(all(fact["version"] == 1 and fact["valid_until"] > fact["observed_at"] for fact in data["facts"]))

    def test_deduplication_and_optimistic_mapping_update(self):
        initial = self.store.put(location())
        self.assertEqual(self.store.put(replace(location(), observed_at="2026-11-30T03:00:00Z")), initial)
        data = FactInput(Kind.PLACE, "study", Source.MAP, utc_stamp(NOW), zone="study", value="mock:study-v1")
        first = self.store.put(data)
        update = replace(data, value="mock:study-v2")
        with self.assertRaises(ContractError) as pending:
            self.store.put(update)
        self.assertEqual(pending.exception.error_code, ErrorCode.STATE_CONFLICT)
        second = self.store.put(update, expected_version=first.version)
        self.assertEqual((second.id, second.version, second.value), (first.id, 2, "mock:study-v2"))
        self.assertEqual(len(self.store.export()["revisions"]), 3)

    def test_consent_and_allowlists_prevent_sensitive_or_untrusted_data(self):
        possible = FactInput(Kind.PREFERENCE, "speech_tone", Source.USER, utc_stamp(NOW), value="gentle")
        with self.assertRaises(ContractError) as missing:
            self.store.put(possible, consent="yes")
        self.assertEqual(missing.exception.error_code, ErrorCode.FORBIDDEN)
        for data in (replace(possible, subject="face_embedding"), replace(possible, value="私人原文"),
                     replace(possible, visibility=Visibility.PLANNER), replace(location(), source=Source.TASK),
                     replace(location(), confidence=False), replace(location(), zone="garage"),
                     replace(location(), surface="study_table"), location(NOW + timedelta(seconds=3))):
            with self.subTest(kind=data.kind, key=data.subject), self.assertRaises(ContractError):
                self.store.put(data, consent=True)
        self.assertEqual(self.store.export()["facts"], [])

    def test_correction_invalidation_expiry_and_purge(self):
        wrong = self.store.put(location(zone="study"))
        corrected = self.store.correct_location(wrong.id, wrong.version, zone="living_room",
                                                surface="living_room_table")
        self.assertEqual((corrected.id, corrected.source, corrected.surface, corrected.version),
                         (wrong.id, Source.USER, "living_room_table", 2))
        with self.assertRaises(ContractError):
            self.store.correct_location(wrong.id, 1, zone="study")
        inactive = self.store.invalidate(corrected.id, corrected.version)
        self.assertEqual(inactive.version, 3)
        self.assertEqual(self.store.query(), ())
        self.assertEqual([event["operation"] for event in self.store.export()["revisions"]],
                         ["created", "corrected", "invalidated"])
        other = self.store.put(location(visibility=Visibility.LOCAL))
        self.assertIsNone(PlanningMemory(self.store).search_hint("玩具"))
        self.now += timedelta(days=2)
        self.assertEqual(self.store.query(), ())
        self.assertIn(other, self.store.query(include_inactive=True))
        self.assertEqual(self.store.purge_expired(), 2)
        self.assertEqual(self.store.export()["revisions"], [])

    def test_deletion_survives_reopen_erases_revisions_and_prevents_id_reuse(self):
        item = self.store.put(FactInput(Kind.PLACE, "study", Source.MAP, utc_stamp(NOW),
                                       zone="study", value="mock:erasable-marker"))
        self.assertTrue(self.store.delete(item.id))
        reopened = MemoryStore(self.path, clock=lambda: self.now)
        self.assertFalse(reopened.delete(item.id))
        self.assertEqual(reopened.export(), {"schema_version": 1, "facts": [], "revisions": []})
        self.assertNotIn(b"mock:erasable-marker", self.path.read_bytes())
        following = reopened.put(location())
        self.assertNotEqual(following.id, item.id)

    def test_unknown_schema_version_is_not_overwritten(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version = 7")
        with self.assertRaises(ContractError):
            MemoryStore(self.path, clock=lambda: self.now)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)

    def test_conflicting_and_expired_history_requires_clarification(self):
        self.store.put(location(NOW - timedelta(minutes=2)))
        conflict = self.store.put(location(NOW - timedelta(minutes=1), zone="study"))
        context = PlanningMemory(self.store)
        self.assertEqual(context.resolve_query("刚才桌上的玩具").error_code, ErrorCode.STATE_CONFLICT)
        self.assertIsNone(context.search_hint("玩具"))
        self.store.invalidate(conflict.id, conflict.version)
        self.assertIn("客厅桌", context.resolve_query("刚才桌上的玩具在哪").reply)
        self.assertEqual(context.resolve_query("我平时把玩具放哪").disposition, Disposition.CLARIFY)
        self.now += timedelta(minutes=11)
        self.assertEqual(context.resolve_query("刚才桌上的玩具").error_code, ErrorCode.STALE_STATE)
        self.now += timedelta(days=2)
        self.assertEqual(context.resolve_query("刚才桌上的玩具").error_code, ErrorCode.NOT_FOUND)

    def test_verified_batch_is_atomic_and_same_receipt_is_idempotent(self):
        first = VerifiedPlacement("place", "toy-1", "study", "study_table", utc_stamp(NOW))
        broken = VerifiedPlacement("place-2", "unknown", "living_room", "living_room_table", utc_stamp(NOW))
        report = TaskReport("task", Outcome.COMPLETED, ErrorCode.OK, StateConsistency.CONSISTENT,
                            ("place", "place-2"), 0, False, (first, broken))
        with self.assertRaises(ContractError):
            self.store.record_verified_task(report)
        self.assertEqual(self.store.export()["facts"], [])
        report = replace(report, placements=(first,))
        written = self.store.record_verified_task(report)
        self.assertEqual(self.store.record_verified_task(report), written)
        self.assertEqual((written[0].source_ref, written[0].evidence_at), ("task/place", utc_stamp(NOW)))
        self.assertEqual(len(self.store.export()["revisions"]), 1)


class MemoryIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.store = MemoryStore(Path(folder) / "home.sqlite3", clock=lambda: NOW)

    async def test_history_context_answers_both_queries_without_model_calls_or_skills(self):
        self.store.put(location(NOW - timedelta(days=1)))
        self.store.put(location(NOW - timedelta(minutes=5)))

        class UnneededProvider:
            async def complete(self, prompt):
                raise AssertionError("history must stay local")

        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW, memory=self.store)
        memory = PlanningMemory(self.store)
        for phrase in ("刚才桌上的玩具", "我平时把玩具放哪"):
            with self.subTest(phrase=phrase):
                reply = await session.handle_message(phrase)
                self.assertEqual((reply["kind"], reply["status"], reply["model_calls"]), ("answer", "completed", 0))
                self.assertIn("客厅桌", reply["reply"])
                self.assertIn("现场确认", reply["reply"])
                planner = LLMPlanner("read-memory", phrase, UnneededProvider(), memory=memory)
                decision = await planner.decide()
                self.assertEqual(decision.disposition, Disposition.ANSWER)
                self.assertIsNone(decision.plan)
                self.assertEqual(planner.model_calls, 0)
        self.assertEqual(mock.events(), [])

    async def test_history_without_current_source_only_supplies_search_hint(self):
        self.store.put(location(NOW - timedelta(minutes=5)))
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW, memory=self.store, vision=ReplayVision({}))
        query = await session.handle_message("玩具在哪")
        self.assertIn("历史搜索线索指向客厅桌", query["reply"])
        self.assertEqual(query["status"], "rejected")
        self.assertEqual((await session.handle_message(REQUEST))["status"], "rejected")
        self.assertEqual((await session.handle_message("确认"))["status"], "rejected")
        self.assertEqual(mock.events(), [])
        planner = DeterministicPlanner("plan", REQUEST, memory=PlanningMemory(self.store))
        decision = await planner.decide()
        self.assertIn("历史搜索线索", decision.reply)
        self.assertIsNone(decision.plan)

    async def test_whole_task_success_commits_independently_verified_position(self):
        original = self.store.put(location(NOW - timedelta(minutes=1)))
        mock = MockBackend()
        session = CompanionSession(mock, clock=lambda: NOW, memory=self.store)
        self.assertEqual((await session.handle_message(REQUEST))["status"], "awaiting_confirmation")
        self.assertNotIn(Source.TASK, {fact.source for fact in self.store.query()})
        reply = await session.handle_message("确认")
        self.assertEqual((reply["status"], reply["memory_status"]), ("completed", "saved"))
        self.assertIn("find", reply["runtime"]["verified_steps"])
        reopened = MemoryStore(self.store.path, clock=lambda: NOW)
        facts = reopened.query(Kind.LOCATION, "toy-1")
        placed = next(fact for fact in facts if fact.source == Source.TASK)
        recent = await session.handle_message("刚才桌上的玩具")
        self.assertIn("书房桌", recent["reply"])
        self.assertEqual((placed.zone, placed.surface), ("study", "study_table"))
        self.assertTrue(placed.source_ref.startswith(reply["task_id"] + "/"))
        self.assertIsNotNone(placed.evidence_at)
        self.assertIn(original, facts)
        self.assertEqual(len([fact for fact in facts if fact.source == Source.SENSOR]), 2)
        self.assertNotIn("pose_3d", json.dumps(reopened.export()))

    async def test_failed_timeout_unknown_and_unverified_placement_never_commit(self):
        self.store.put(location(NOW - timedelta(minutes=1)))
        for scenario in ("grasp_failure", "timeout", "cancel_unconfirmed", "low_confidence"):
            with self.subTest(scenario=scenario):
                mock = MockBackend(scenario)
                session = CompanionSession(mock, clock=lambda: NOW, memory=self.store)
                await session.handle_message(REQUEST)
                reply = await session.handle_message("确认")
                self.assertNotEqual(reply["status"], "completed")
                self.assertNotIn("memory_status", reply)
                self.assertNotIn(Source.TASK, {fact.source for fact in self.store.query()})
                if scenario == "low_confidence":
                    self.assertNotIn("pick_object", {record["skill"] for record in mock.events()})

        class MissingPlacementEvidence(MockRuntimeBackend):
            async def observe(self, task_id, execution_id=None):
                observation = await super().observe(task_id, execution_id)
                return replace(observation, object_surfaces=None)

        mock = MockBackend()
        plan = toy_plan(mock.timestamp)
        report = await Runtime(MissingPlacementEvidence(mock)).run(plan["task_id"], FixedPlanner(plan))
        self.assertNotEqual(report.status, Outcome.COMPLETED)
        self.assertEqual(report.placements, ())
        self.assertEqual(self.store.record_verified_task(report), ())

    async def test_verified_place_followed_by_timeout_does_not_enter_memory(self):
        late = MockScenario("late-timeout", "speak", "speak", Fault.TIMEOUT)
        with patch("anyu_brain.mock.SCENARIOS", {late.name: late}):
            mock = MockBackend(late.name)
        session = CompanionSession(mock, clock=lambda: NOW, memory=self.store)
        await session.handle_message(REQUEST)
        reply = await session.handle_message("确认")
        self.assertEqual(reply["error_code"], ErrorCode.TIMEOUT)
        self.assertIn("place", reply["runtime"]["verified_steps"])
        self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "study_table")
        self.assertNotIn(Source.TASK, {fact.source for fact in self.store.query()})
