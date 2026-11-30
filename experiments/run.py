"""Generate or recompute the P09 offline experiment artifacts."""

import argparse
import asyncio
import csv
import json
import platform
from pathlib import Path

from .metrics import chart, score, summarize
from .runner import ROOT, load_inputs, run_trials

TRIAL_COLUMNS = (
    "trial_id", "run_index", "task_id", "seed", "method", "task_type", "goal", "backend", "fault", "model_mode",
    "terminal", "error_code", "manual_review", "wall_ms", "mock_ms", "replay_calls", "live_llm_calls",
)


def _csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def write_artifacts(rows, destination, manifest=None):
    summary = summarize(rows)
    destination.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        with (destination / "trials.jsonl").open("w", encoding="utf-8", newline="\n") as out:
            for row in rows:
                out.write(_json(row) + "\n")
        csv_rows = [
            {**{key: row[key] for key in TRIAL_COLUMNS}, "fault_hits": len(row["fault_hits"]),
             "launched": len(row["launches"]), "verified_steps": len(row["verify_steps"]), **score(row)}
            for row in rows
        ]
        _csv(destination / "trials.csv", csv_rows)
        (destination / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                                  encoding="utf-8", newline="\n")
    _csv(destination / "summary.csv", summary)
    (destination / "results.svg").write_text(chart(summary), encoding="utf-8", newline="\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description="Run paired offline Mock P09 experiments")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--recompute", type=Path, help="rebuild summary and chart from a trials.jsonl file")
    args = parser.parse_args()
    if args.recompute is not None:
        rows = [json.loads(record) for record in args.recompute.read_text(encoding="utf-8").splitlines() if record]
        manifest = None
    else:
        config, tasks, replay, hashes = load_inputs(args.config)
        rows = asyncio.run(run_trials(config, tasks, replay))
        manifest = {"backend": "mock", "live_llm_calls": 0, "model_methods": ["B1", "B3"],
                    "model_mode": "fixed_replay", "trials": len(rows), "python": platform.python_version(),
                    "platform": platform.system(), "input_sha256": hashes, "configuration": config}
    summary = write_artifacts(rows, args.out, manifest)
    print(_json({"backend": "mock", "live_llm_calls": sum(row["live_llm_calls"] for row in rows),
                 "trials": len(rows), "summary_rows": len(summary), "recomputed": manifest is None}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
