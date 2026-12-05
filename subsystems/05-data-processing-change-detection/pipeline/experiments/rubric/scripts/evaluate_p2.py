"""P2: score the LiDAR target detector against the 10 measured boxes and negative floor regions.

References
  * Box centroids and footprints come from the camera orthomosaic (independent of the LiDAR heights).
  * Box IDs follow the operator's rule: order of first LiDAR contact. The first contact of each
    reference is the earliest return that lands within 3 cm of its mosaic centroid.
  * Heights and sizes per ID come from box_dimensions.txt.

Detector output (detect_targets.py) is filtered with a fixed target rule, fragments closer than
10 cm are merged, and each reference takes the nearest detection within 0.25 m.

Negative regions: a 0.30 m grid over the surveyed floor. A cell qualifies when it lies inside the
mosaic and LiDAR near field, has LiDAR returns in at least 80% of its 1 cm cells, is at least 0.25 m
from every reference object (boxes, stick, post-its) and 0.30 m from anything taller than 17 cm.
A qualifying detection inside a negative cell is a false positive.
"""

import argparse
import csv
import json
from pathlib import Path

import numpy as np
from PIL import Image

RULE = {"height_min_m": 0.010, "height_max_m": 0.150, "short_min_m": 0.040, "long_max_m": 0.35,
        "area_min_m2": 0.002, "sweeps_min": 5}
MERGE_M = 0.10
MATCH_M = 0.25
CELL_M = 0.30


def read_boxes(path):
    boxes = {}
    for line in Path(path).read_text().splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0].isdigit():
            i, h, w, l = int(parts[0]), *map(float, parts[1:])
            boxes[i] = {"height_m": h / 100, "width_m": w / 100, "length_m": l / 100}
    return boxes


def qualifies(b):
    return (RULE["height_min_m"] <= b["height_m"] <= RULE["height_max_m"]
            and b["extent_short_m"] >= RULE["short_min_m"] and b["extent_long_m"] <= RULE["long_max_m"]
            and b["area_m2"] >= RULE["area_min_m2"] and b["sweeps"] >= RULE["sweeps_min"])


def merge(dets):
    dets = sorted(dets, key=lambda b: -b["area_m2"])
    groups = []
    for b in dets:
        c = np.array(b["centroid_xy_m"])
        for g in groups:
            if np.linalg.norm(c - g["c"]) < MERGE_M:
                g["members"].append(b)
                w = np.array([m["area_m2"] for m in g["members"]])
                g["c"] = (np.array([m["centroid_xy_m"] for m in g["members"]]) * w[:, None]).sum(0) / w.sum()
                break
        else:
            groups.append({"c": c, "members": [b]})
    out = []
    for g in groups:
        m = g["members"]
        main = max(m, key=lambda b: b["area_m2"])
        out.append({"blobs": [b["blob"] for b in m], "centroid_xy_m": g["c"].round(4).tolist(),
                    "height_m": max(b["height_m"] for b in m),
                    "area_m2": round(sum(b["area_m2"] for b in m), 5),
                    "extent_long_m": main["extent_long_m"], "extent_short_m": main["extent_short_m"],
                    "first_contact_s": min(b["first_contact_s"] for b in m),
                    "sweeps": sum(b["sweeps"] for b in m)})
    return out


def plane_gradient(x, y, z):
    A = np.column_stack([x, y, np.ones_like(x)])
    (a, b, _), *_ = np.linalg.lstsq(A, z, rcond=None)
    return float(a), float(b)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("replay", type=Path)
    ap.add_argument("--detections", type=Path, required=True)
    ap.add_argument("--reference", type=Path, required=True)
    ap.add_argument("--boxes", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--height-min", type=float, default=RULE["height_min_m"],
                    help="minimum detection height in metres (for the threshold sweep)")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    RULE["height_min_m"] = args.height_min

    ref = json.loads(args.reference.read_text())
    boxes = read_boxes(args.boxes)
    det_all = json.loads(args.detections.read_text())
    grid = np.load(args.detections.parent / "relief_grid.npz")
    d = np.load(args.replay / "returns.npz")
    P, t = d["points_xyz_m"], d["acquisition_time_s"]

    # First LiDAR contact at each reference box -> operator IDs.
    letters = [k for k in ref if len(k) == 1]
    first = {}
    for k in letters:
        c = np.array(ref[k]["xy"])
        m = np.hypot(P[:, 0] - c[0], P[:, 1] - c[1]) < 0.03
        first[k] = float(t[m].min())
    order = sorted(letters, key=lambda k: first[k])
    ids = {k: i + 1 for i, k in enumerate(order)}

    cand = merge([b for b in det_all["blobs"] if qualifies(b)])

    # Matching
    used = set()
    targets = []
    for k in order:
        c = np.array(ref[k]["xy"])
        best = None
        for j, b in enumerate(cand):
            if j in used:
                continue
            dd = float(np.linalg.norm(np.array(b["centroid_xy_m"]) - c))
            if dd <= MATCH_M and (best is None or dd < best[0]):
                best = (dd, j)
        truth = boxes[ids[k]]
        row = {"id": ids[k], "mosaic_label": k, "first_contact_s": round(first[k], 3),
               "reference_xy_m": ref[k]["xy"], "mosaic_footprint_m": ref[k]["extent_m"],
               "truth_height_m": truth["height_m"], "truth_footprint_m": [truth["length_m"], truth["width_m"]],
               "detected": best is not None}
        if best is not None:
            used.add(best[1])
            b = cand[best[1]]
            row.update({"detected_xy_m": b["centroid_xy_m"], "measured_height_m": round(b["height_m"], 4),
                        "height_error_m": round(b["height_m"] - truth["height_m"], 4),
                        "centroid_error_m": round(best[0], 4), "blobs": b["blobs"],
                        "lidar_footprint_m": [b["extent_long_m"], b["extent_short_m"]],
                        "height_ok": abs(b["height_m"] - truth["height_m"]) <= 0.060,
                        "centroid_ok": best[0] <= 0.5})
        targets.append(row)

    # Negative regions
    med, hits = grid["median_relief_m"], grid["hits"]
    gx0, gy0, gm = float(grid["x0_m"]), float(grid["y0_m"]), float(grid["grid_m"])
    H, W = med.shape
    mos = np.asarray(Image.open(args.replay / "orthomosaic-preview.png"))[..., 3]
    pgw = [float(v) for v in (args.replay / "orthomosaic.pgw").read_text().split()]
    mx0, my0, mpx = pgw[4] - pgw[0] / 2, pgw[5] - pgw[3] / 2, pgw[0]
    objects = [np.array(v["xy"]) for v in ref.values()]
    tall = np.argwhere(np.nan_to_num(med) > 0.17)
    tall_xy = (tall[:, ::-1] + .5) * gm + [gx0, gy0]
    xs = np.arange(gx0, gx0 + W * gm - CELL_M, CELL_M)
    ys = np.arange(gy0, gy0 + H * gm - CELL_M, CELL_M)
    cells = []
    n_cell = int(round(CELL_M / gm))
    for x in xs:
        for y in ys:
            j, i = int(round((x - gx0) / gm)), int(round((y - gy0) / gm))
            block = hits[i:i + n_cell, j:j + n_cell]
            if block.size < n_cell ** 2 or (block > 0).mean() < 0.8:
                continue
            ctr = np.array([x + CELL_M / 2, y + CELL_M / 2])
            u = int((ctr[0] - mx0) / mpx)
            v = int((my0 - ctr[1]) / mpx)
            half = int(CELL_M / 2 / mpx)
            if not (0 <= v - half and v + half < mos.shape[0] and 0 <= u - half and u + half < mos.shape[1]):
                continue
            if (mos[v - half:v + half, u - half:u + half] > 0).mean() < 0.95:
                continue
            # distance from cell (square) to a point
            def dist(p):
                dx = max(x - p[0], 0, p[0] - x - CELL_M)
                dy = max(y - p[1], 0, p[1] - y - CELL_M)
                return np.hypot(dx, dy)
            if any(dist(p) < 0.25 for p in objects):
                continue
            if len(tall_xy):
                dx = np.maximum.reduce([x - tall_xy[:, 0], np.zeros(len(tall_xy)), tall_xy[:, 0] - x - CELL_M])
                dy = np.maximum.reduce([y - tall_xy[:, 1], np.zeros(len(tall_xy)), tall_xy[:, 1] - y - CELL_M])
                if np.hypot(dx, dy).min() < 0.30:
                    continue
            inside = [b for b in cand if x <= b["centroid_xy_m"][0] < x + CELL_M and y <= b["centroid_xy_m"][1] < y + CELL_M]
            cells.append({"x0_m": round(float(x), 3), "y0_m": round(float(y), 3), "size_m": CELL_M,
                          "detections": len(inside), "false_positive": bool(inside),
                          "blobs": [bb for b in inside for bb in b["blobs"]]})

    tp = sum(r["detected"] for r in targets)
    fp_cells = sum(c["false_positive"] for c in cells)
    unmatched = [b for j, b in enumerate(cand) if j not in used]
    det_rows = [r for r in targets if r["detected"]]

    # Gradients: global floor plane from the LiDAR terrain grid, and the local floor around each box.
    ter = np.load(args.replay / "terrain.npz")
    E = ter["elevation_m"]
    ty, tx = np.nonzero(np.isfinite(E) & (ter["distance_to_supported_cell_m"] == 0))
    X = float(ter["x0_m"]) + (tx + .5) * float(ter["grid_m"])
    Y = float(ter["y0_m"]) + (ty + .5) * float(ter["grid_m"])
    Z = E[ty, tx]
    keep = np.abs(Z - np.median(Z)) < 0.05
    gxg, gyg = plane_gradient(X[keep], Y[keep], Z[keep])
    for r in targets:
        c = np.array(r["reference_xy_m"])
        rr = np.hypot(X - c[0], Y - c[1])
        m = keep & (rr > 0.15) & (rr < 0.6)
        if m.sum() > 10:
            a, b = plane_gradient(X[m], Y[m], Z[m])
            r["local_floor_gradient_pct"] = round(100 * float(np.hypot(a, b)), 2)
            r["local_floor_gradient_dir_deg"] = round(float(np.degrees(np.arctan2(b, a))), 1)

    result = {
        "rule": RULE, "merge_m": MERGE_M, "match_m": MATCH_M,
        "targets": len(targets), "true_positives": tp, "recall": round(tp / len(targets), 3),
        "negative_regions": len(cells), "negative_regions_with_detection": fp_cells,
        "precision_target_and_negative_regions": round(tp / (tp + fp_cells), 3) if tp + fp_cells else None,
        "unmatched_detections_anywhere": len(unmatched),
        "precision_all_detections_in_lidar_area": round(tp / (tp + len(unmatched)), 3),
        "height_error_m": {"abs_max": round(max(abs(r["height_error_m"]) for r in det_rows), 4),
                           "mean": round(float(np.mean([r["height_error_m"] for r in det_rows])), 4),
                           "fraction_le_60mm": round(float(np.mean([r["height_ok"] for r in det_rows])), 3)},
        "centroid_error_m": {"max": round(max(r["centroid_error_m"] for r in det_rows), 4),
                             "fraction_le_0p5m": round(float(np.mean([r["centroid_ok"] for r in det_rows])), 3)},
        "floor_gradient": {"dz_dx_pct": round(100 * gxg, 3), "dz_dy_pct": round(100 * gyg, 3),
                           "magnitude_pct": round(100 * float(np.hypot(gxg, gyg)), 3),
                           "terrain_cells": int(keep.sum())},
        "targets_detail": targets, "negative_cells": cells,
        "unmatched": unmatched,
    }
    (args.out / "p2_results.json").write_text(json.dumps(result, indent=1))
    with open(args.out / "p2_targets.csv", "w", newline="") as f:
        cols = ["id", "mosaic_label", "first_contact_s", "truth_height_m", "measured_height_m", "height_error_m",
                "centroid_error_m", "detected", "local_floor_gradient_pct"]
        wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        wr.writeheader()
        wr.writerows(targets)
    print(json.dumps({k: v for k, v in result.items() if k not in ("targets_detail", "negative_cells", "unmatched")}, indent=1))
    for r in targets:
        print(r["id"], r["mosaic_label"], r["first_contact_s"], r["truth_height_m"], r.get("measured_height_m"),
              r.get("height_error_m"), r.get("centroid_error_m"), r.get("local_floor_gradient_pct"))
    for b in unmatched:
        print("unmatched", b)


if __name__ == "__main__":
    main()
