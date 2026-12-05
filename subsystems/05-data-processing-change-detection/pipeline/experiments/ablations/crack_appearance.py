"""G1 step 1: measure real crack contrast, width and tortuosity on each regenerated run."""

import argparse
import json
from pathlib import Path

import numpy as np

from findings.canvas import json_lines, load_canvas
from findings.inject import traced_appearance


def quantiles(values):
    values = [value for value in values if value is not None and np.isfinite(value)]
    return [round(float(v), 4) for v in np.quantile(values, [.1, .5, .9])] if values else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = {}
    for run in sorted(path for path in args.runs.iterdir() if (path / "findings/manifest.json").is_file()):
        records = [r for r in json_lines(run / "findings/hypotheses.jsonl")
                   if r["type"] == "crack" and r["status"] in ("confirmed", "unconfirmed")]
        verified = [r for r in records if r["checks"].get("multiview", {}).get("state") == "passed"]
        canvas = load_canvas(run / "replay")
        examples = traced_appearance(canvas, verified)
        widths = [r["measurements"].get("width_mm", {}).get("value") for r in verified]
        report[run.name] = {
            "traced_cracks": len(records), "multiview_verified": len(verified),
            "contrast_samples": len(examples),
            "contrast_p10_p50_p90": quantiles([contrast for contrast, _ in examples]),
            "tortuosity_p10_p50_p90": quantiles([tortuosity for _, tortuosity in examples]),
            "raw_width_mm_p10_p50_p90": quantiles(widths),
            "contrast_definition": "median (flank - center) / flank in linear light, flanks 15 mm either side",
        }
        print(run.name, json.dumps(report[run.name]), flush=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
