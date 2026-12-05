"""Screen pothole boxes against the matching RGB mosaic before importing them."""

import argparse
import csv
from collections import Counter
import json
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from findings.canvas import json_lines, read_mosaic, sha256
from findings.export import new_output, write_json, write_lines
from findings.network import class_nms
from findings.observations import network_observations


LIMITS = {
    "short_side_m": .09,
    "box_area_m2": .010,
    "short_to_long_ratio": .32,
    "visible_fraction": .97,
    "warm_fraction": .30,
    "excess_warm_fraction": .12,
    "dominant_warm_fraction": .60,
    "dominant_excess_warm_fraction": .08,
    "background_margin_m": .06,
    "opencv_warm_hue": [8, 39],
    "minimum_warm_saturation": 48,
    "minimum_warm_value": 51,
    "pale_warm_hue": [2, 45],
    "minimum_pale_saturation": 25,
    "pale_value_above_background": 12,
    "bright_pale_center_fraction": .25,
    "bright_pale_center_excess": .24,
    "maximum_pale_background_fraction": .20,
    "duplicate_box_iou": .35,
}


def fraction(mask, support):
    return float(mask[support].mean()) if support.any() else None


def inspect(box, grid, mosaic):
    box = np.asarray(box, dtype=float)
    short, long = sorted((box[2:] - box[:2]) * grid.step)
    area = short * long
    ratio = short / long
    x0, y0, x1, y1 = box
    margin = LIMITS["background_margin_m"] / grid.step
    left, top = np.maximum(0, np.floor(box[:2] - margin)).astype(int)
    right, bottom = np.minimum([grid.width, grid.height], np.ceil(box[2:] + margin)).astype(int)
    patch = mosaic[top:bottom, left:right]
    x, y = np.arange(left, right)[None, :] + .5, np.arange(top, bottom)[:, None] + .5
    inside = (x0 <= x) & (x < x1) & (y0 <= y) & (y < y1)
    visible = patch[:, :, 3] > 0
    hue, saturation, value = cv2.cvtColor(patch[:, :, :3], cv2.COLOR_BGR2HSV).transpose(2, 0, 1)
    first_hue, last_hue = LIMITS["opencv_warm_hue"]
    warm = ((hue >= first_hue) & (hue <= last_hue)
            & (saturation >= LIMITS["minimum_warm_saturation"])
            & (value >= LIMITS["minimum_warm_value"]))
    surround = ~inside & visible
    coverage = fraction(visible, inside)
    color = fraction(warm, inside & visible)
    background = fraction(warm, surround)
    center_color = pale_background = center_excess = None
    if surround.any():
        pale_start, pale_end = LIMITS["pale_warm_hue"]
        pale = ((pale_start <= hue) & (hue <= pale_end)
                & (saturation >= LIMITS["minimum_pale_saturation"]) & (value >= LIMITS["minimum_warm_value"]))
        bright = value >= np.percentile(value[surround], 75) + LIMITS["pale_value_above_background"]
        center = ((abs(x - (x0 + x1) / 2) <= (x1 - x0) / 4)
                  & (abs(y - (y0 + y1) / 2) <= (y1 - y0) / 4))
        center_color = fraction(pale & bright, center & visible)
        pale_background = fraction(pale, surround)
        if center_color is not None:
            center_excess = center_color - fraction(pale & bright, surround)
    reasons = []
    if short < LIMITS["short_side_m"] or area < LIMITS["box_area_m2"]:
        reasons.append("too_small")
    if ratio < LIMITS["short_to_long_ratio"]:
        reasons.append("elongated")
    if coverage is None or coverage < LIMITS["visible_fraction"]:
        reasons.append("image_edge_or_gap")
    saturated_debris = False
    if color is not None and color >= LIMITS["warm_fraction"]:
        dominant = color >= LIMITS["dominant_warm_fraction"]
        excess = LIMITS["dominant_excess_warm_fraction"] if dominant else LIMITS["excess_warm_fraction"]
        saturated_debris = dominant if background is None else color - background >= excess
    pale_debris = (center_color is not None and pale_background <= LIMITS["maximum_pale_background_fraction"]
                   and center_color >= LIMITS["bright_pale_center_fraction"]
                   and center_excess >= LIMITS["bright_pale_center_excess"])
    if saturated_debris or pale_debris:
        reasons.append("yellow_or_orange")
    return {
        "short_side_m": short, "long_side_m": long, "box_area_m2": area,
        "short_to_long_ratio": ratio, "visible_fraction": coverage,
        "warm_fraction": color, "background_warm_fraction": background,
        "bright_pale_center_fraction": center_color, "pale_background_fraction": pale_background,
        "bright_pale_center_excess": center_excess,
        "reasons": reasons,
    }


def load_boxes(source, run, metrics_path):
    report = json.loads((source / f"{run}.json").read_text())
    if report["metrics_sha256"] != sha256(metrics_path):
        raise ValueError(f"Replay does not match the recorded detector input for {run}: {source}")
    path = source / f"{run}.jsonl"
    rows = list(json_lines(path))
    if len(rows) != report["boxes"]:
        raise ValueError(f"Box count does not match detector report: {path}")
    for index, row in enumerate(rows, 1):
        if row["type"] != "pothole" or row.get("tile_id") is not None:
            raise ValueError(f"Expected full-mosaic pothole boxes in {path}")
        yield {**row, "box_id": f"{source.name}:{index:05d}"}


def prune(product, sources, output, control=None):
    metrics_path = product / "metrics.json"
    metrics = json.loads(metrics_path.read_text())
    run = metrics["raster"]["run"]
    grid, mosaic = read_mosaic(product, metrics)
    rows = [row for source in sources for row in load_boxes(source, run, metrics_path)]
    examined = []
    for row in sorted(rows, key=lambda value: value["bbox_xyxy"][1::-1]):
        audit = inspect(row["bbox_xyxy"], grid, mosaic)
        examined.append({**row, "screen": audit})
    provisional = [row for row in examined if not row["screen"]["reasons"]]
    survivors = class_nms(provisional, iou=LIMITS["duplicate_box_iou"])
    kept = {row["box_id"] for row in survivors}
    for row in provisional:
        if row["box_id"] not in kept:
            row["screen"]["reasons"].append("duplicate")
    reason_counts = Counter(reason for row in examined for reason in row["screen"]["reasons"])
    write_lines(output / f"{run}.jsonl", survivors)
    write_lines(output / f"{run}-discarded.jsonl", (row for row in examined if row["box_id"] not in kept))
    network_observations(SimpleNamespace(grid=grid, tiles=[]), output / f"{run}.jsonl")
    report = {
        "capture": run, "raster": metrics["raster"],
        "input_boxes": len(rows), "surviving_boxes": len(survivors),
        "rejected_boxes": len(rows) - len(survivors), "reason_counts": dict(reason_counts),
        "input_counts": dict(Counter(row["box_id"].split(":")[0] for row in rows)),
        "surviving_counts": dict(Counter(row["box_id"].split(":")[0] for row in survivors)),
    }
    if control is not None:
        report["control"] = inspect(control["bbox_xyxy"], grid, mosaic)
    write_json(output / f"{run}.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("products", nargs="+", type=Path)
    parser.add_argument("--sources", nargs="+", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--control", type=Path, help="Single full-mosaic box for the control run")
    parser.add_argument("--control-run", help="Capture corresponding to the control's coordinate grid")
    args = parser.parse_args()
    if bool(args.control) != bool(args.control_run):
        parser.error("Pass both --control and --control-run when checking a control box.")
    if len({source.name for source in args.sources}) != len(args.sources):
        parser.error("Use distinct folder names for the sources.")
    control = None
    if args.control:
        control, = json_lines(args.control)

    cv2.setNumThreads(1)
    with new_output(args.out) as output:
        reports = [prune(product, args.sources, output, control if product.parent.name == args.control_run else None)
                   for product in args.products]
        write_json(output / "settings.json", LIMITS)
        totals = Counter()
        with (output / "summary.csv").open("w", newline="", encoding="utf-8") as stream:
            columns = ["capture", "input_boxes", "surviving_boxes", "rejected_boxes",
                       "too_small", "elongated", "image_edge_or_gap", "yellow_or_orange", "duplicate"]
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            for report in reports:
                row = {key: report.get(key, report["reason_counts"].get(key, 0)) for key in columns}
                writer.writerow(row)
                totals.update({key: row[key] for key in columns[1:]})
                print(f"{row['capture']}: {row['surviving_boxes']} of {row['input_boxes']} boxes kept", flush=True)
            writer.writerow({"capture": "all", **totals})


if __name__ == "__main__":
    main()
