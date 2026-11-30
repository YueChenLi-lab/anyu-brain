import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from anyu_brain.embodiedagents_recipe import isolated_ros_environment
from anyu_brain.ros_environment import mock_ros_environment, scoped_mock_ros_environment

ROOT = Path(__file__).resolve().parents[1]


def _records(value):
    return [json.loads(line) for line in value.splitlines() if line]


class AcceptanceTests(unittest.TestCase):
    def test_default_entry_runs_mock_and_writes_actual_demo_and_trace(self):
        with TemporaryDirectory() as folder:
            target = Path(folder)
            completed = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-m", "anyu_brain", "--out", str(target)],
                cwd=ROOT, env={**os.environ, "ANYU_LLM_ALLOW_NETWORK": "1"}, timeout=30,
                encoding="utf-8", capture_output=True,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
            cases = _records(completed.stdout)
            self.assertEqual(cases, _records((target / "demo.jsonl").read_text(encoding="utf-8")))
            results = {row["case"]: row for row in cases}
            self.assertEqual(results["chat"]["feedback"]["kind"], "chat")
            self.assertIsNone(results["chat"]["feedback"]["runtime"])
            self.assertTrue(all(row["feedback"]["mode"] == "mock" and row["feedback"]["model_calls"] == 0
                                for row in cases))
            self.assertEqual(results["transfer"]["world_truth"]["toy_surface"], "study_table")
            self.assertEqual(len(results["transfer"]["feedback"]["runtime"]["verified_steps"]), 6)
            self.assertEqual(results["path_blocked"]["feedback"]["runtime"]["recoveries_used"], 1)
            self.assertEqual(results["cancelled_transfer"]["world_truth"]["dispatched_skills"], ["navigate_to"])
            self.assertTrue(results["timeout"]["feedback"]["runtime"]["manual_review"])
            self.assertEqual(results["timeout_blocked"]["feedback"]["error_code"], "STATE_UNAVAILABLE")
            self.assertEqual(results["timeout"]["world_truth"], results["timeout_blocked"]["world_truth"])
            self.assertEqual(results["estop_blocked"]["feedback"]["error_code"], "ESTOP_ACTIVE")
            self.assertEqual(results["estop"]["world_truth"], results["estop_blocked"]["world_truth"])
            self.assertTrue(results["estop"]["world_truth"]["estop"])

            runtime = _records((target / "runtime.jsonl").read_text(encoding="utf-8"))
            self.assertIn("replan", [row["recovery"] for row in runtime if row["scenario"] == "path_blocked"])
            blocked = results["estop_blocked"]["feedback"]["task_id"]
            self.assertFalse(any(row["phase"] == "Execute" for row in runtime
                                 if row["scenario"] == "estop" and row["task_id"] == blocked))
            audit = _records((target / "interaction.jsonl").read_text(encoding="utf-8"))
            self.assertTrue(all(not {"text", "reply", "message", "image", "audio"} & row.keys() for row in audit))

    def test_default_entry_reports_invalid_interaction_config(self):
        with TemporaryDirectory() as folder:
            config = Path(folder) / "bad.json"
            config.write_text('{"observation_max_age_s": 0}', encoding="utf-8")
            completed = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-m", "anyu_brain", "--config", str(config)],
                cwd=ROOT, timeout=30, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(completed.returncode, 2, completed.stderr)
            self.assertEqual(_records(completed.stdout)[0]["error_code"], "INVALID_ARGUMENT")

    def test_ros_mock_entries_share_local_discovery_and_clear_external_overrides(self):
        overrides = {
            "ROS_DOMAIN_ID": "4", "ROS_AUTOMATIC_DISCOVERY_RANGE": "SUBNET", "RMW_IMPLEMENTATION": "override",
            "ROS_STATIC_PEERS": "203.0.113.1", "ROS_DISCOVERY_SERVER": "203.0.113.2",
            "FASTDDS_ENVIRONMENT_FILE": "outside.json", "ROS_SUPER_CLIENT": "1", "SKIP_DEFAULT_XML": "0",
        }
        with patch.dict(os.environ, overrides):
            framework, backend = isolated_ros_environment(), mock_ros_environment(78)
            self.assertEqual(framework, {**backend, "ROS_DOMAIN_ID": "77"})
            self.assertEqual({key: backend[key] for key in (
                "ROS_DOMAIN_ID", "ROS_AUTOMATIC_DISCOVERY_RANGE", "RMW_IMPLEMENTATION", "SKIP_DEFAULT_XML",
            )}, {"ROS_DOMAIN_ID": "78", "ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST",
                 "RMW_IMPLEMENTATION": "rmw_fastrtps_cpp", "SKIP_DEFAULT_XML": "1"})
            for key in ("ROS_STATIC_PEERS", "ROS_DISCOVERY_SERVER", "FASTDDS_ENVIRONMENT_FILE", "ROS_SUPER_CLIENT"):
                self.assertNotIn(key, backend)
            with scoped_mock_ros_environment(78):
                self.assertEqual(dict(os.environ), backend)
            self.assertEqual({key: os.environ[key] for key in overrides}, overrides)
