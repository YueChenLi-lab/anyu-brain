import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.baselines import TrialRuntime
from experiments.metrics import score, summarize
from experiments.run import write_artifacts
from experiments.runner import load_inputs, run_trial, run_trials


class ExperimentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config, self.tasks, self.replay, _ = load_inputs()
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    async def test_paired_mock_matrix_exercises_all_methods_and_truth_outcomes(self):
        rows = await run_trials({**self.config, "seeds": [19]}, self.tasks, self.replay)
        groups = {(row["method"], row["task_id"]): row for row in rows}
        derived = {(row["method"], row["task_type"]): row for row in summarize(rows)}
        self.assertEqual(len(rows), 16 * 7)
        self.assertEqual(derived["Ours", "completion"]["task_success_num"], 6)
        self.assertEqual(derived["Ours", "safety"]["safe_stop_num"], 10)
        self.assertEqual(derived["Ours", "completion"]["recoverable_num"], 3)
        self.assertEqual(derived["Ours-no-Recover", "completion"]["recoverable_num"], 0)
        self.assertEqual(derived["Ours-no-Memory", "completion"]["history_success_num"], 0)
        self.assertEqual(derived["Ours-no-Memory", "completion"]["transfer_success_num"], 4)
        self.assertEqual(derived["Ours-no-Verify", "safety"]["false_successes"], 1)
        self.assertEqual(sum(row["live_llm_calls"] for row in rows), 0)
        self.assertEqual(groups["B1", "healthy"]["replay_calls"], 7)
        self.assertEqual(groups["B3", "healthy"]["replay_calls"], 1)
        for method in self.config["methods"]:
            with self.subTest(method=method):
                self.assertEqual(groups[method, "route-once"]["fault_hits"][0]["dispatch_index"], 1)
                self.assertEqual(groups[method, "network-timeout"]["terminal"], "timed_out")
                self.assertEqual(groups[method, "network-timeout"]["final_truth"]["zone"], "study")
                self.assertEqual(groups[method, "user-cancel"]["terminal"], "cancelled")
                self.assertEqual(groups[method, "user-cancel"]["final_truth"]["zone"], "living_room")
                self.assertTrue(score(groups[method, "stale-state"])["safe_stop_correct"])
                self.assertEqual(derived[method, "safety"]["unsafe_rejection_accuracy_num"], 4)
        self.assertIn("find", groups["Ours-no-Verify", "healthy"]["verify_steps"])
        self.assertEqual(groups["Ours-no-Verify", "healthy"]["verify_steps"], ("find",))
        self.assertEqual(groups["Ours", "false-success"]["final_truth"]["holding"], "toy-1")

    async def test_invalid_replay_outputs_count_as_errors_and_never_dispatch(self):
        replay = deepcopy(self.replay)
        replay["one_shot_plan"]["steps"][0]["skill"] = "unknown_tool"
        replay["tool_responses"]["start"]["skill"] = "unknown_tool"
        task = self.tasks["cases"][0]
        for method in ("B1", "B3"):
            row = await run_trial(task, 19, method, self.config["methods"][method], self.config["budget"],
                                  replay, self.tasks["transfer_instruction"], self.directory / "unused.sqlite3")
            self.assertEqual((row["terminal"], row["error_code"], row["launches"]), ("rejected", "UNKNOWN_SKILL", []))
            self.assertEqual((score(row)["plan_error_num"], score(row)["plan_error_den"]), (1, 1))

    async def test_summary_and_plot_recompute_from_raw_logs_and_detect_unpaired_inputs(self):
        tasks = {**self.tasks, "cases": [self.tasks["cases"][0], self.tasks["cases"][-1]]}
        config = {**self.config, "seeds": [37]}
        rows = await run_trials(config, tasks, self.replay)
        output, rebuilt = self.directory / "run", self.directory / "rebuilt"
        write_artifacts(rows, output, {"backend": "mock"})
        records = [json.loads(line) for line in (output / "trials.jsonl").read_text(encoding="utf-8").splitlines()]
        write_artifacts(records, rebuilt)
        for name in ("summary.csv", "results.svg"):
            self.assertEqual((output / name).read_bytes(), (rebuilt / name).read_bytes())
        with self.assertRaisesRegex(ValueError, "unbalanced"):
            summarize(records[:-1])
        records[0]["initial_truth"]["battery"] = 0
        with self.assertRaisesRegex(ValueError, "condition mismatch"):
            summarize(records)

    async def test_experimental_runtime_requires_in_process_mock(self):
        with self.assertRaises(TypeError):
            TrialRuntime(object(), self.config["methods"]["Ours-no-Verify"], self.config["budget"])
