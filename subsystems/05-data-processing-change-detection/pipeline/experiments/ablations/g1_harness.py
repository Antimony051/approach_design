"""G1: plant known controls in every regenerated run, rerun findings and tabulate losses."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys


REPO = Path(__file__).resolve().parents[2]
CALIBRATION = REPO / "calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json"
FOUND = ("confirmed", "unconfirmed")


def easy(row):
    """Targets the protocol requires the baseline to find."""
    if row["type"] in ("depression", "raised_area"):
        return min(row["size_m"]) >= .14 and row["amplitude_mm"] >= 16
    if row["type"] == "vertical_step":
        return row["length_m"] >= .4 and row["amplitude_mm"] >= 16
    if row["type"] == "crack":
        return row["width_mm"] >= 6.3 and row.get("contrast_rank") == "median_or_above"
    return False


def call(command, log):
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    with log.open("a") as stream:
        stream.write("$ " + " ".join(map(str, command)) + "\n")
        stream.flush()
        return subprocess.run(command, cwd=REPO, stdout=stream, stderr=subprocess.STDOUT, env=env).returncode


def trial(run_dir, captures, out, seed, count, jobs):
    run = run_dir.name
    target = out / run / f"seed{seed}"
    target.mkdir(parents=True, exist_ok=True)
    log = target / "trial.log"
    truth = target / "truth.jsonl"
    replay, findings, score = target / "replay", target / "findings", target / "score.json"
    python = sys.executable
    steps = []
    if not truth.is_file():
        steps.append([python, "-m", "findings.inject", run_dir / "replay", "--out", replay, "--truth", truth,
                      "--seed", seed, "--count", count, "--recording", captures / run,
                      "--calibration", CALIBRATION, "--existing", run_dir / "findings"])
    if not (findings / "manifest.json").is_file():
        steps.append([python, "-m", "findings", replay, "--out", findings, "--calibration", CALIBRATION,
                      "--recording", captures / run, "--jobs", jobs])
    if not score.is_file():
        steps.append([python, "-m", "findings.score", findings, "--truth", truth, "--out", score])
    for step in steps:
        code = call(step, log)
        if code:
            return run, seed, f"exit {code} in {step[2]}"
    return run, seed, None


def summarize(out, medians):
    rows = []
    for path in sorted(out.glob("*/seed*/score.json")):
        report = json.loads(path.read_text())
        run, seed = path.parts[-3], path.parts[-2]
        for row in report["controls"]:
            if row["type"] == "crack":
                row["contrast_rank"] = ("median_or_above" if row["contrast"] >= medians.get(run, 1.)
                                        else "below_median")
            rows.append({**row, "run": run, "seed": seed, "easy": False})
    for row in rows:
        row["easy"] = easy(row)
    table = defaultdict(Counter)
    losses = defaultdict(Counter)
    for row in rows:
        table[(row["run"], row["type"])][row["status"]] += 1
        if row["status"] not in FOUND:
            losses[row["type"]][row["primary_reason"] or "UNKNOWN"] += 1
    easy_rows = [row for row in rows if row["easy"]]
    by_type = defaultdict(lambda: [0, 0, 0])
    for row in easy_rows:
        by_type[row["type"]][0] += 1
        by_type[row["type"]][1] += row["status"] == "confirmed"
        by_type[row["type"]][2] += row["status"] in FOUND
    return {
        "targets": len(rows),
        "status_by_run_and_type": {f"{run} {kind}": dict(counts) for (run, kind), counts in sorted(table.items())},
        "loss_by_type": {kind: dict(counts.most_common()) for kind, counts in sorted(losses.items())},
        "easy_targets": {kind: {"targets": n, "confirmed": c, "confirmed_or_unconfirmed": f,
                                "confirmed_recall": round(c / n, 4) if n else None}
                         for kind, (n, c, f) in sorted(by_type.items())},
        "controls": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, required=True, help="Regenerated runs with replay/ and findings/.")
    parser.add_argument("--captures", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--appearance", type=Path, required=True, help="Real crack appearance JSON.")
    parser.add_argument("--seeds", type=int, nargs="+", default=[1103])
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    runs = sorted(path for path in args.runs.iterdir() if (path / "findings/manifest.json").is_file())
    work = [(run, seed) for run in runs for seed in args.seeds]
    with ThreadPoolExecutor(args.workers) as pool:
        for run, seed, error in pool.map(lambda item: trial(item[0], args.captures, args.out, item[1],
                                                             args.count, args.jobs), work):
            print(f"{run} seed {seed}: {error or 'scored'}", flush=True)
    appearance = json.loads(args.appearance.read_text())
    medians = {run: values["contrast_p10_p50_p90"][1] for run, values in appearance.items()
               if values.get("contrast_p10_p50_p90")}
    summary = summarize(args.out, medians)
    (args.out / "g1-summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({key: summary[key] for key in ("targets", "easy_targets", "loss_by_type")}, indent=2))


if __name__ == "__main__":
    main()
