import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from anyu_brain.contracts import SCHEMA_VERSION, ContractError, ErrorCode
from anyu_brain.mock import MockBackend
from anyu_brain.mock_demo import run_demo
from anyu_brain.mock_scenarios import SCENARIOS
from anyu_brain.schema import parse_timestamp, validate_shape


ROOT = Path(__file__).resolve().parents[1]
FAILURES = {
    "path_blocked": ("failed", "PATH_BLOCKED", "to-living-room", "charging_area", None),
    "not_found": ("failed", "NOT_FOUND", "find", "living_room", None),
    "low_confidence": ("failed", "LOW_CONFIDENCE", "find", "living_room", None),
    "grasp_failure": ("failed", "SLIP", "pick", "living_room", None),
    "surface_occupied": ("failed", "SURFACE_OCCUPIED", "place", "study", "toy-1"),
    "timeout": ("timed_out", "TIMEOUT", "to-study", "living_room", "toy-1"),
    "cancelled": ("cancelled", "CANCELLED", "to-study", "living_room", "toy-1"),
    "cancel_unconfirmed": ("unknown", "CANCEL_UNCONFIRMED", "to-study", "living_room", "toy-1"),
    "camera_offline": ("rejected", "CAPABILITY_UNAVAILABLE", "find", "living_room", None),
    "stale_state": ("rejected", "STALE_STATE", "to-living-room", "charging_area", None),
    "low_battery": ("rejected", "LOW_BATTERY", "to-living-room", "charging_area", None),
    "estop": ("rejected", "ESTOP_ACTIVE", "to-living-room", "charging_area", None),
}


def request(backend, step, skill, *, timeout_ms=1000, **parameters):
    return {
        "schema_version": SCHEMA_VERSION, "request_id": f"test-{step}", "task_id": "test-task",
        "step_id": step, "skill": skill, "timestamp": backend.timestamp,
        "timeout_ms": timeout_ms, "parameters": parameters,
    }


def move(backend, step, zone):
    return backend.execute(request(backend, step, "navigate_to", target_zone=zone))


def read_state(backend, step="diagnostic"):
    return backend.observe_state(request(backend, step, "get_robot_state", category="all"))


class MockBackendTests(unittest.TestCase):
    def test_success_moves_toy_with_all_six_skills_and_consistent_transitions(self):
        backend = MockBackend()
        results = run_demo(backend)
        self.assertEqual([result["skill"] for result in results], [
            "get_robot_state", "navigate_to", "find_object", "pick_object",
            "navigate_to", "place_object", "speak",
        ])
        self.assertTrue(all(result["status"] == "completed" for result in results))
        self.assertEqual(results[0]["data"]["zone"], "charging_area")
        snapshot = backend.snapshot()
        self.assertEqual(snapshot["robot"]["zone"], "study")
        self.assertIsNone(snapshot["robot"]["holding"])
        self.assertEqual(snapshot["robot"]["gripper"], "empty")
        self.assertEqual(snapshot["object_surfaces"], {"toy-1": "study_table", "toy-2": "living_room_table"})
        events = backend.events()
        self.assertEqual(
            [event["skill"] for event in events if event["zone_before"] != event["zone_after"]],
            ["navigate_to", "navigate_to"],
        )
        self.assertEqual(
            [event["skill"] for event in events if event["holding_before"] != event["holding_after"]],
            ["pick_object", "place_object"],
        )
        for result, event in zip(results, events):
            validate_shape("SkillResult", result)
            self.assertEqual(event["mode"], "mock")
            self.assertEqual(result["evidence"][0]["source"], "mock")
            self.assertEqual(result["evidence"][0]["reference"], event["event_id"])
            self.assertTrue(event["dispatched"])

    def test_every_fault_stops_demo_with_expected_result_and_no_phantom_transition(self):
        self.assertEqual(set(SCENARIOS), {"success", *FAILURES})
        for scenario, expected in FAILURES.items():
            with self.subTest(scenario=scenario):
                backend = MockBackend(scenario)
                results = run_demo(backend)
                last, events, snapshot = results[-1], backend.events(), backend.snapshot()
                status, code, step, zone, holding = expected
                self.assertTrue(all(result["status"] == "completed" for result in results[:-1]))
                self.assertEqual((last["status"], last["error_code"], last["step_id"]), (status, code, step))
                self.assertEqual((snapshot["robot"]["zone"], snapshot["robot"]["holding"]), (zone, holding))
                self.assertEqual(len(events), len(results))
                self.assertEqual(events[-1]["matched_fault"], scenario)
                self.assertEqual(events[-1]["dispatched"], status != "rejected")
                self.assertEqual(events[-1]["zone_before"], events[-1]["zone_after"])
                self.assertEqual(events[-1]["holding_before"], events[-1]["holding_after"])
                self.assertEqual(snapshot["object_surfaces"]["toy-1"], None if holding else "living_room_table")
                if scenario == "surface_occupied":
                    self.assertEqual(snapshot["object_surfaces"]["toy-2"], "study_table")
                if scenario == "low_confidence":
                    self.assertEqual(last["data"], {
                        "found": False, "object_id": None, "pose_3d": None, "confidence": 0.4,
                    })

    def test_all_scenarios_are_reproducible_after_reset_and_on_new_instances(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                backend = MockBackend(scenario)
                initial = backend.snapshot()
                first = (run_demo(backend), backend.events(), backend.snapshot())
                backend.reset()
                self.assertEqual(backend.snapshot(), initial)
                self.assertEqual(backend.events(), [])
                self.assertEqual((run_demo(backend), backend.events(), backend.snapshot()), first)
                other = MockBackend(scenario)
                self.assertEqual((run_demo(other), other.events(), other.snapshot()), first)

    def test_stop_latches_block_later_dispatch_even_after_a_diagnostic_read(self):
        cases = {
            "estop": "ESTOP_ACTIVE", "cancelled": "CANCELLED",
            "cancel_unconfirmed": "CANCELLED", "timeout": "STATE_UNAVAILABLE",
        }
        for scenario, blocked_code in cases.items():
            with self.subTest(scenario=scenario):
                backend = MockBackend(scenario)
                stopped = run_demo(backend)[-1]
                before = backend.snapshot()
                if scenario in {"timeout", "cancel_unconfirmed"}:
                    self.assertEqual(stopped["state_consistency"], "unknown")
                    self.assertEqual(stopped["recoverability"], "manual_review")
                    self.assertIsNone(stopped["data"])
                    self.assertTrue(before["pending_manual_review"])
                self.assertEqual(before["cancelled"], scenario in {"cancelled", "cancel_unconfirmed"})
                self.assertEqual(before["robot"]["estop"], scenario == "estop")
                self.assertEqual(read_state(backend)["data"]["state_consistency"], before["robot"]["state_consistency"])
                after_read = backend.snapshot()
                rejected = move(backend, "attempt-after-stop", "charging_area")
                self.assertEqual((rejected["status"], rejected["error_code"]), ("rejected", blocked_code))
                self.assertFalse(backend.events()[-1]["dispatched"])
                self.assertEqual(backend.snapshot(), after_read)
                for key in ("zone", "holding"):
                    self.assertEqual(after_read["robot"][key], before["robot"][key])

    def test_stale_state_is_not_refreshed_by_an_observation_read(self):
        backend = MockBackend("stale_state")
        run_demo(backend)
        before = backend.snapshot()["robot"]["observed_at"]
        state = read_state(backend)["data"]
        self.assertEqual(state["observed_at"], before)
        self.assertGreater(parse_timestamp(backend.timestamp) - parse_timestamp(before), timedelta(seconds=2))
        self.assertEqual(move(backend, "still-stale", "study")["error_code"], "STALE_STATE")

    def test_sensor_offline_and_low_battery_are_reported_by_diagnostic_snapshot(self):
        offline = MockBackend("camera_offline")
        run_demo(offline)
        self.assertFalse(read_state(offline)["data"]["camera_online"])
        find = request(offline, "still-offline", "find_object", object_name="玩具")
        self.assertEqual(offline.execute(find)["error_code"], "CAPABILITY_UNAVAILABLE")

        low = MockBackend("low_battery")
        run_demo(low)
        self.assertEqual(read_state(low)["data"]["battery"], 10)
        self.assertEqual(move(low, "still-low", "study")["error_code"], "LOW_BATTERY")

    def test_budget_can_time_out_a_normal_call_without_mutating_position(self):
        backend = MockBackend()
        start = backend.timestamp
        value = request(backend, "short-budget", "navigate_to", timeout_ms=10, target_zone="study")
        result = backend.execute(value)
        self.assertEqual((result["status"], result["error_code"]), ("timed_out", "TIMEOUT"))
        self.assertIsNone(result["data"])
        self.assertEqual(parse_timestamp(result["timestamp"]) - parse_timestamp(start), timedelta(milliseconds=10))
        self.assertEqual(backend.snapshot()["robot"]["zone"], "charging_area")
        self.assertEqual(move(backend, "no-retry", "study")["error_code"], "STATE_UNAVAILABLE")

        backend.reset()
        value = request(backend, "exact-budget", "navigate_to", timeout_ms=100, target_zone="study")
        self.assertEqual(backend.execute(value)["status"], "completed")

    def test_get_robot_state_supports_task_and_diagnostic_paths(self):
        backend = MockBackend()
        state = backend.execute(request(backend, "state", "get_robot_state", category="battery"))
        self.assertEqual(state["data"]["battery"], 72)
        self.assertFalse(backend.events()[-1]["diagnostic"])
        result = backend.observe_state(request(backend, "bad-diagnostic", "navigate_to", target_zone="study"))
        self.assertEqual((result["status"], result["error_code"]), ("rejected", "FORBIDDEN"))
        self.assertFalse(backend.events()[-1]["dispatched"])

    def test_pick_uses_the_backend_observation_and_navigation_invalidates_it(self):
        backend = MockBackend()
        move(backend, "to-source", "living_room")
        found = backend.execute(request(backend, "look", "find_object", object_name="玩具"))["data"]
        parameters = {"object_id": found["object_id"], "pose_3d": found["pose_3d"]}
        forged = {**parameters, "pose_3d": {**parameters["pose_3d"], "x": 0.7}}
        self.assertEqual(backend.execute(request(backend, "forged", "pick_object", **forged))["error_code"],
                         "POSE_UNTRUSTED")
        move(backend, "leave", "study")
        move(backend, "return", "living_room")
        self.assertEqual(backend.execute(request(backend, "old", "pick_object", **parameters))["error_code"],
                         "POSE_UNTRUSTED")
        self.assertIsNone(backend.snapshot()["robot"]["holding"])
        self.assertEqual(backend.snapshot()["object_surfaces"]["toy-1"], "living_room_table")

    def test_permission_and_malformed_requests_do_not_trigger_fixture_changes(self):
        backend = MockBackend("estop")
        before = backend.snapshot()
        value = request(backend, "to-living-room", "navigate_to", target_zone="living_room")
        with self.assertRaises(ContractError) as invalid:
            backend.execute({**value, "fault": "estop"})
        self.assertEqual(invalid.exception.error_code, ErrorCode.INVALID_ARGUMENT)
        self.assertEqual(backend.events(), [])
        rejected = backend.execute(value, permitted_skills=frozenset())
        self.assertEqual(rejected["error_code"], "FORBIDDEN")
        self.assertEqual(backend.snapshot(), before)
        self.assertIsNone(backend.events()[-1]["matched_fault"])

    def test_returned_snapshots_events_and_results_are_detached(self):
        backend = MockBackend()
        move(backend, "to-toys", "living_room")
        found = backend.execute(request(backend, "look", "find_object", object_name="玩具"))
        original = found["data"]["pose_3d"].copy()
        found["data"]["pose_3d"]["x"] = -1
        snapshot = backend.snapshot()
        snapshot["object_surfaces"]["toy-1"] = "study_table"
        backend.events()[-1]["mode"] = "modified"
        self.assertEqual(backend.events()[-1]["mode"], "mock")
        result = backend.execute(request(backend, "pick", "pick_object", object_id="toy-1", pose_3d=original))
        self.assertEqual(result["data"], {"grasped": True})
        wrong_zone = backend.execute(request(backend, "wrong-zone", "place_object", target_surface="study_table"))
        self.assertEqual(wrong_zone["error_code"], "PRECONDITION_FAILED")
        self.assertEqual(backend.snapshot()["robot"]["holding"], "toy-1")

    def test_failed_result_validation_leaves_state_uncommitted_and_request_reusable(self):
        backend = MockBackend()
        value = request(backend, "navigate", "navigate_to", target_zone="study")
        before = backend.snapshot()
        with patch("anyu_brain.registry.SkillRegistry.validate_result",
                   side_effect=ContractError(ErrorCode.INVALID_ARGUMENT, "invalid test result")):
            with self.assertRaises(ContractError):
                backend.execute(value)
        self.assertEqual(backend.snapshot(), before)
        self.assertEqual(backend.events(), [])
        self.assertEqual(backend.execute(value)["status"], "completed")

    def test_same_request_id_cannot_dispatch_twice(self):
        backend = MockBackend()
        value = request(backend, "navigate", "navigate_to", target_zone="study")
        with ThreadPoolExecutor(max_workers=2) as executor:
            jobs = [executor.submit(backend.execute, value) for _ in range(2)]
            successes = [job.result() for job in jobs if job.exception() is None]
            errors = [job.exception() for job in jobs if job.exception() is not None]
        self.assertEqual([result["status"] for result in successes], ["completed"])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ContractError)
        self.assertEqual(errors[0].error_code, ErrorCode.INVALID_ARGUMENT)
        self.assertEqual(len(backend.events()), 1)


class MockDemoTests(unittest.TestCase):
    def test_cli_exit_status_and_event_files_match_the_checked_in_examples(self):
        for scenario, status, code in (("success", "completed", 0), ("timeout", "timed_out", 1)):
            with self.subTest(scenario=scenario), TemporaryDirectory() as folder:
                output = Path(folder) / "events.jsonl"
                command = [sys.executable, "-B", "-m", "anyu_brain.mock_demo", "--scenario", scenario,
                           "--event-log", str(output)]
                process = subprocess.run(command, cwd=ROOT, capture_output=True, check=False, timeout=15)
                self.assertEqual(process.returncode, code, process.stderr)
                summary = json.loads(process.stdout)
                self.assertEqual((summary["mode"], summary["status"]), ("mock", status))
                self.assertEqual(output.read_bytes(), (ROOT / "docs" / "examples" / f"mock_{scenario}.jsonl").read_bytes())


if __name__ == "__main__":
    unittest.main()
