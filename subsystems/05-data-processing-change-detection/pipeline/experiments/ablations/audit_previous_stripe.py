"""Investigate the archived paint stripe offset with the regenerated replay."""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np

from findings.canvas import load_canvas
from findings.context import paint_regions, photo_grid
from pavement.sweep_features import fit, weights_by_support
from terrain_surface import Terrain


CAPTURE = "20261128T225114134411Z_button"


def measured_offsets(canvas, ring, terrain):
    source = canvas.returns
    center, (width, height), angle = cv2.minAreaRect(ring.astype(np.float32))
    heading = np.deg2rad(angle + (90 if height >= width else 0))
    tangent = np.array([np.cos(heading), np.sin(heading)])
    normal = tangent[::-1] * [-1, 1]
    positions = source.xyz[:, :2] - center
    along = positions @ tangent
    across = positions @ normal
    near = np.flatnonzero((abs(across) <= .65) & (abs(along) <= max(width, height) / 2 + .08))
    ring = ring.astype(np.float32)
    distances = np.array([cv2.pointPolygonTest(ring, tuple(source.xyz[i, :2]), True) for i in near])
    keep = source.pavement[near] & ~source.risk[near]
    indices = near[keep]
    separation = distances[keep]
    xyz, along, across = source.xyz[indices], along[indices], across[indices]
    sweep = source.sweep[indices]
    paint, pavement = separation >= .020, separation <= -.030
    s = source.sensor_cross[indices]
    data = canvas.metrics
    epoch = data["returns"]["beam_time_origin_realtime_ns"]
    times = np.array([(int(d["estimated_exposure_midpoint_realtime_ns"]) - epoch) / 1e9 for d in canvas.trajectory])
    heights = np.array([float(d["z_m"]) for d in canvas.trajectory])
    platform = np.interp(source.time[indices], times, heights)
    distance_to_terrain = terrain.sample(xyz[:, :2])[1]
    z = xyz[:, 2] * 1000

    section_records = []
    for u in np.arange(-1.2, 1.21, .18):
        block = abs(along - u) <= .09
        painted = block & paint
        if painted.sum() < 20:
            continue
        band = np.quantile(across[painted], [.05, .95])
        flanks = block & pavement & (((across >= band[0] - .17) & (across <= band[0] - .035)) |
                                     ((across >= band[1] + .035) & (across <= band[1] + .17)))
        if min(np.count_nonzero(flanks & (across < band[0])),
               np.count_nonzero(flanks & (across > band[1]))) < 15:
            continue
        basis = np.column_stack((np.ones(len(xyz)), along - u, across))
        weights = weights_by_support(xyz[flanks, :2], sweep[flanks])
        level = fit(basis[flanks], z[flanks], weights, passes=5)
        pose = fit(basis[flanks], platform[flanks] * 1000, weights, passes=5)
        if level is None or pose is None:
            continue
        section_records.append({
            "along_stripe_m": float(u), "painted_returns": int(painted.sum()),
            "sweeps_paint": int(np.unique(sweep[painted]).size),
            "sweeps_asphalt": int(np.unique(sweep[flanks]).size),
            "sweeps_shared": int(np.intersect1d(sweep[painted], sweep[flanks]).size),
            "registered_paint_minus_asphalt_mm": float(np.median(z[painted] - basis[painted] @ level)),
            "camera_center_z_departure_mm": float(np.median(platform[painted] * 1000 - basis[painted] @ pose)),
            "terrain_support_distance_p95_mm": float(np.quantile(distance_to_terrain[painted], .95) * 1000),
            "beam_times_s": [float(source.time[indices][painted].min()), float(source.time[indices][painted].max())],
        })

    sweep_records = []
    for scan in np.intersect1d(sweep[paint], sweep[pavement]):
        i = np.flatnonzero((sweep == scan) & paint)
        p = np.flatnonzero((sweep == scan) & pavement)
        for sign in (-1, 1):
            if len(i) < 5:
                continue
            # Only trust a real, nearby paint–asphalt transition in this scan.
            edge = i[np.argmin(sign * s[i])]
            gap = sign * (s[edge] - s[p])
            asphalt = p[(gap >= .025) & (gap <= .30)]
            core = i[abs(s[i] - s[edge]) <= .10]
            if len(asphalt) < 5 or len(core) < 5:
                continue
            xs = s - s[edge]
            lhs = np.column_stack((np.ones(len(asphalt)), xs[asphalt]))
            r = fit(lhs, z[asphalt], np.ones(len(asphalt)), passes=4)
            if r is None or np.median(abs(z[asphalt] - lhs @ r)) > 4.:
                continue
            predicted = r[0] + xs[core] * r[1]
            sweep_records.append({
                "sweep": int(scan), "sign": sign, "painted_returns": len(core), "asphalt_returns": len(asphalt),
                "paint_minus_asphalt_mm": float(np.median(z[core] - predicted)),
                "asphalt_nearest_gap_m": float(np.min(abs(xs[asphalt]))),
            })
    return {"paint_polygon_center_m": list(map(float, center)), "cross_sweep_sections": section_records,
            "same_sweep_comparisons": sweep_records}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("replay", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    canvas = load_canvas(args.replay)
    if canvas.run != CAPTURE:
        raise ValueError(f"This field check uses {CAPTURE}.")
    gray, valid, grid, _ = photo_grid(canvas, (18.7, -1.85, 20.6, 1.85))
    regions = paint_regions(gray, valid, grid)
    stripe = min(regions, key=lambda ring: abs(np.mean(ring[:, 0]) - 19.6), default=None)
    if stripe is None or abs(np.mean(stripe[:, 0]) - 19.6) > .55:
        raise ValueError("The replay does not identify the original paint stripe.")
    summary = measured_offsets(canvas, stripe, Terrain.read(args.replay / "terrain.npz"))
    metrics = canvas.metrics
    summary["pose_quality_around_stripe"] = metrics.get("pose_quality", {})
    args.output.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    for field in ("cross_sweep_sections", "same_sweep_comparisons"):
        rows = summary[field]
        print(field, len(rows))
        print([round(row.get("registered_paint_minus_asphalt_mm", row.get("paint_minus_asphalt_mm")), 3) for row in rows])


if __name__ == "__main__":
    main()
