"""Compare findings with seeded controls in run-local metres."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

from .canvas import json_lines
from .export import write_json
from .spatial import bounds_of, coordinates, in_polygon, sample_line


GEOMETRY = ("depression", "raised_area", "vertical_step")


def distance(a, b):
    return float(np.linalg.norm(np.asarray(a)[:2] - np.asarray(b)[:2]))


def profile_value(record, *names):
    for name in names:
        measurement = record.get("measurements", {}).get(name, {})
        if measurement.get("value") is not None:
            return measurement["value"]
    return None


def path_samples(item):
    paths = item.get("paths")
    if paths is None:
        paths = [coordinates(item["geometry_local_m"])]
    return np.concatenate([sample_line(np.asarray(path), .01) for path in paths])


def match_quality(truth, record):
    if truth["type"] != record["type"]:
        return 0.
    discrepancy = distance(truth["centroid_local_m"], record["centroid_local_m"])
    kind = truth["type"]
    if kind in ("crack", "vertical_step"):
        if record["geometry_local_m"]["type"] != "LineString":
            return 0.
        path = path_samples(truth)
        other = path_samples(record)
        tol = .015 if kind == "crack" else .035
        recall = np.mean(cKDTree(other).query(path)[0] <= tol)
        precision = np.mean(cKDTree(path).query(other)[0] <= tol)
        return float(2 * recall * precision / (recall + precision)) if recall and precision else 0.
    if kind == "crack_network":
        footprint = coordinates(record["geometry_local_m"])
        known = coordinates(truth["geometry_local_m"])
        a, b = np.vstack((known, footprint)).min(axis=0), np.vstack((known, footprint)).max(axis=0)
        x, y = np.meshgrid(np.arange(a[0] + .005, b[0], .01), np.arange(a[1] + .005, b[1], .01))
        points = np.column_stack((x.ravel(), y.ravel()))
        valid, estimated = in_polygon(points, known), in_polygon(points, footprint)
        return float((valid & estimated).sum() / max(1, (valid | estimated).sum()))
    limit = max(.035, min(.12, min(truth["size_m"]) / 2))
    return max(0., 1. - discrepancy / limit)


def errors(truth, record):
    pairs = {"amplitude_mm": ("height_plateau_mm", "depth_plateau_mm", "median_step_height_mm",
                             "height_p95_mm", "depth_p95_mm"),
             "width_mm": ("width_median_mm", "width_mm"), "length_m": ("length_m",)}
    result = {"centroid_m": distance(truth["centroid_local_m"], record["centroid_local_m"])}
    for key, names in pairs.items():
        estimate = profile_value(record, *names)
        if key in truth and estimate is not None:
            result[key] = float(estimate - truth[key])
    return result


def recall_curve(rows, field, limits):
    values = np.asarray([row[field] for row in rows])
    hits = np.asarray([row["status"] == "confirmed" for row in rows], dtype=bool)
    bins = []
    for a, b in zip(limits, limits[1:]):
        selected = (values >= a) & (values < b)
        bins.append({"range": [a, b], "targets": int(selected.sum()), "confirmed": int(hits[selected].sum()),
                     "recall": float(hits[selected].mean()) if selected.any() else None})
    detected = [item for item in bins if item["targets"] >= 3]
    return {"bins": bins,
            "50_percent_floor": next((item["range"][0] for item in detected if item["recall"] >= .50), None),
            "90_percent_floor": next((item["range"][0] for item in detected if item["recall"] >= .90), None)}


def score_injection(truth, records):
    records = [record for record in records if "member_of" not in record]
    candidates = [(score, i, j) for i, a in enumerate(truth) for j, b in enumerate(records)
                  if distance(a["centroid_local_m"], b["centroid_local_m"]) <= 2.
                  and (score := match_quality(a, b)) >= .18]
    priority = {"confirmed": 0, "unconfirmed": 1, "context": 2, "rejected": 3}
    ordered = sorted(candidates, key=lambda match: (priority[records[match[2]]["status"]], -match[0], *match[1:]))
    matches, assigned = {}, set()
    for _, i, j in ordered:
        if i not in matches and j not in assigned:
            matches[i] = j
            assigned.add(j)
    eligible = [(i, j) for _, i, j in candidates if records[j]["status"] in ("confirmed", "unconfirmed")]
    duplicates = Counter(i for i, _ in eligible)
    joins = Counter(j for _, j in eligible)
    rows = []
    for i, feature in enumerate(truth):
        record = records[matches[i]] if i in matches else None
        row = {key: value for key, value in feature.items() if key not in ("paths", "geometry_local_m")}
        row.update(status=record["status"] if record else "missed", matching_findings=duplicates[i],
                   finding_id=record.get("finding_id") if record else None,
                   errors=errors(feature, record) if record else None,
                   primary_reason=record.get("primary_reason", next(iter(record.get("reasons", [])), None))
                   if record else "NO_MATCHING_HYPOTHESIS")
        rows.append(row)
    compact = [row for row in rows if row["type"] in GEOMETRY[:2]]
    appearance = [row for row in rows if row["type"] == "crack"]
    return {"controls": rows, "matched_by_status": dict(Counter(row["status"] for row in rows)),
            "false_merge_rate": sum(count > 1 for count in joins.values()) / max(1, len(joins)),
            "recall_curves": {
                "compact_amplitude_mm": recall_curve(compact, "amplitude_mm", [4, 8, 12, 16, 20, 28, 41]),
                "compact_min_dimension_m": recall_curve(
                    [{**row, "size_floor": min(row["size_m"])} for row in compact], "size_floor",
                    [.04, .05, .08, .12, .20, .31]),
                "crack_width_mm": recall_curve(appearance, "width_mm", [1, 2, 4, 6, 8, 11]),
                "crack_linear_contrast": recall_curve(appearance, "contrast", [0, .15, .30, .45, .60, 1.]),
            }}


def polygon_membership(points, geometry):
    groups = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
    mask = np.zeros(len(points), bool)
    for rings in groups:
        inside = in_polygon(points, np.asarray(rings[0]))
        for hole in rings[1:]:
            inside &= ~in_polygon(points, np.asarray(hole))
        mask |= inside
    return mask


def network_iou(a, b, window=None):
    points = np.concatenate((coordinates(a), coordinates(b)))
    lo, hi = points.min(axis=0), points.max(axis=0)
    if window is not None:
        lo, hi = np.maximum(lo, window.min(axis=0)), np.minimum(hi, window.max(axis=0))
    x, y = np.meshgrid(np.arange(lo[0] + .005, hi[0], .010), np.arange(lo[1] + .005, hi[1], .010))
    grid = np.column_stack((x.ravel(), y.ravel()))
    if window is not None:
        grid = grid[in_polygon(grid, window)]
    one, two = polygon_membership(grid, a), polygon_membership(grid, b)
    return float((one & two).sum() / max(1, (one | two).sum()))


def station_samples(path, window, interval=.005):
    chunks, weights = [], []
    for start, end in zip(path[:-1], path[1:]):
        distance = np.linalg.norm(end-start)
        count = max(1, int(np.ceil(distance / interval)))
        tiles = start + ((np.arange(count) + .5) / count)[:, None] * (end-start)
        kept = in_polygon(tiles, window)
        chunks.extend(tiles[kept])
        weights.extend([distance / count] * int(kept.sum()))
    return np.asarray(chunks).reshape(-1, 2), np.asarray(weights)


def confirmed_crack(record):
    if record["type"] == "crack" and record["geometry_local_m"]["type"] == "LineString":
        return record["geometry_local_m"]
    return record.get("support", {}).get("crack", {}).get("geometry_local_m") if record["type"] == "vertical_step" else None


def score_labels(labels, records, split="held_out"):
    windows = [row for row in labels if row["kind"] == "window" and row["split"] == split]
    accepted = [row for row in records if row["status"] == "confirmed" and "member_of" not in row]
    crack_geometries = [geometry for row in accepted if (geometry := confirmed_crack(row)) is not None]
    rejected = [row for row in records if row["status"] == "rejected" and row["type"] == "crack"
                and row["geometry_local_m"]["type"] == "LineString"]
    reports = []
    for window in windows:
        ring = coordinates(window["geometry_local_m"])
        xmin, ymin, xmax, ymax = bounds_of(ring)
        labels_here = [row for row in labels if row.get("window_id") == window["id"]]

        def collect(geometries):
            pieces = []
            for geometry in geometries:
                path = coordinates(geometry)
                a, b, c, d = bounds_of(path)
                if a > xmax or c < xmin or b > ymax or d < ymin:
                    continue
                pieces.append(station_samples(path, ring))
            return tuple(np.concatenate(values) for values in zip(*pieces)) if pieces else (
                np.empty((0, 2)), np.empty(0))

        known, kw = collect(row["geometry_local_m"] for row in labels_here if row["kind"] == "crack")
        predicted, pw = collect(crack_geometries)
        hit_prediction = cKDTree(known).query(predicted)[0] <= .015
        hit_label = cKDTree(predicted).query(known)[0] <= .015
        networks = []
        for label in (row for row in labels_here if row["kind"] == "crack_network"):
            options = [(network_iou(label["geometry_local_m"], row["geometry_local_m"], ring), row["finding_id"])
                       for row in accepted if row["type"] == "crack_network"]
            score, fid = max(options, default=(0., None))
            networks.append({"label_id": label["id"], "finding_id": fid if score > 0 else None, "iou": score})
        misses, missed_weight = known[~hit_label], kw[~hit_label]
        losses = {}
        by_reason = {}
        for row in rejected:
            reason = row.get("primary_reason") or next(iter(row.get("reasons", [])), "UNKNOWN")
            by_reason.setdefault(reason, []).append(row["geometry_local_m"])
        visited = np.zeros(len(misses), bool)
        for reason, geometries in sorted(by_reason.items()):
            place, _ = collect(geometries)
            if len(place) and len(misses):
                matched = cKDTree(place).query(misses)[0] <= .015
                visited |= matched
                if matched.any():
                    losses[reason] = float(missed_weight[matched].sum())
        if (~visited).any():
            losses["NO_REJECTED_TRACE"] = float(missed_weight[~visited].sum())
        reports.append({"window_id": window["id"], "labeled_m": float(kw.sum()), "predicted_m": float(pw.sum()),
                        "matched_label_m": float(kw[hit_label].sum()), "matched_prediction_m": float(pw[hit_prediction].sum()),
                        "networks": networks, "loss_m_by_reason": losses})
    total = {field: float(sum(row[field] for row in reports)) for field in
             ("labeled_m", "predicted_m", "matched_label_m", "matched_prediction_m")}
    return {"split": split, "match_tolerance_m": .015, "windows": reports, **total,
            "precision": total["matched_prediction_m"] / total["predicted_m"] if total["predicted_m"] else None,
            "recall": total["matched_label_m"] / total["labeled_m"] if total["labeled_m"] else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--truth", type=Path)
    inputs.add_argument("--labels", type=Path)
    parser.add_argument("--split", choices=("development", "held_out"), default="held_out")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    records = list(json_lines(args.results / "hypotheses.jsonl"))
    report = (score_labels(list(json_lines(args.labels)), records, args.split) if args.labels
              else score_injection(list(json_lines(args.truth)), records))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.out, report)


if __name__ == "__main__":
    main()
