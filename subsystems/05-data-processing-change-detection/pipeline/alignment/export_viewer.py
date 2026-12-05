"""Export runs for the offline camera/LiDAR alignment viewer.

Each run gets a data script with the rig pose table, the LiDAR first returns in
sensor coordinates, the calibration and a per-frame alignment score, plus map
rasters on the orthomosaic grid. The viewer projects returns into the original
JPEGs itself, so it can also show the effect of small calibration nudges.

Run from the pipeline directory after terrain_batch has produced the products:

    uv run --with numpy --with scipy --with opencv-python-headless python -m alignment.export_viewer \\
        --calibration calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json \\
        --products reviews/field-calibrated --out reviews/alignment
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
from pathlib import Path
import shutil

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter

from alignment.calibrate import (
    ANGLE_LIMIT_DEG, DOWNSAMPLE, WINDOW_S, frame_geometry, frame_terms, ground_returns, image_feature,
)
from alignment.common import (
    IMAGE_SIZE, Calibration, lidar_to_local, load_calibration, pose_track, read_trajectory, scaled_intrinsics,
)
from export_alignment_data import ROW_TIME_S
from lidar_motion import decode_scans, estimate_height_reference
from terrain_inputs import camera_recording
from terrain_mosaic import photo_masks


HERE = Path(__file__).resolve().parent
POSE_STEP_S = .005
TICK_S = 1e-4
MAP_MIN_PIXEL_M = .006
RELIEF_RANGE_M = .025
# The viewer's diverging relief colors, low to high.
DIVERGING_RGB = np.array([[33, 102, 172], [103, 169, 207], [209, 229, 240], [247, 247, 247],
                          [253, 219, 199], [239, 138, 98], [178, 24, 43]], float)


def pack(array: np.ndarray) -> str:
    return base64.b64encode(gzip.compress(np.ascontiguousarray(array).tobytes(), 6, mtime=0)).decode("ascii")


def returns_for_viewer(scans, epoch_ns, start, end):
    """All first returns in the camera's field, with normalized intensity and a pavement flag."""
    reference = estimate_height_reference(scans.time_s, scans.angle_deg, scans.cross_m, scans.down_m,
                                          scans.valid, clock_segment=scans.clock_segment)
    beam_time = scans.beam_sensor_time_s - epoch_ns / 1e9
    scan_relief = reference.depth_m[:, None] + reference.slope[:, None] * scans.cross_m - scans.down_m
    with np.errstate(divide="ignore", invalid="ignore"):
        intensity = np.log(scans.rssi)
    keep = (scans.valid & np.isfinite(beam_time) & np.isfinite(intensity) & (scans.range_m <= 8)
            & (beam_time > start) & (beam_time < end))
    intensity = intensity - np.nanmedian(np.where(keep, intensity, np.nan), axis=0)
    lo, hi = np.nanquantile(intensity[keep], [.01, .995])
    order = np.argsort(beam_time[keep], kind="stable")
    return {
        "time": beam_time[keep][order],
        "cross": scans.cross_m[keep][order],
        "down": scans.down_m[keep][order],
        "intensity": np.clip((intensity[keep][order] - lo) / (hi - lo), 0, 1),
        # Broad gate that excludes the operator, the pole and other tall objects from the surface trend.
        "pavement": (abs(scan_relief[keep][order]) < .30),
    }


def frame_scores(rec, track, calibration, trajectory, scans):
    """Image/LiDAR texture correlation of every solved frame at the given calibration."""
    returns = ground_returns(scans, rec.epoch_ns)
    _, mosaic_mask = photo_masks(IMAGE_SIZE, "handheld")
    work = (IMAGE_SIZE[0] // DOWNSAMPLE, IMAGE_SIZE[1] // DOWNSAMPLE)
    mask = cv2.resize(cv2.erode(mosaic_mask, np.ones((17, 17), np.uint8)), work, interpolation=cv2.INTER_NEAREST) > 0
    k = scaled_intrinsics(calibration.k, DOWNSAMPLE)
    index = {int(f): i for i, f in enumerate(rec.frame_ids)}
    lo = np.searchsorted(returns.time, trajectory.times - WINDOW_S - .06)
    hi = np.searchsorted(returns.time, trajectory.times + WINDOW_S + .06)
    scores = np.full(len(trajectory.times), np.nan)
    for j, (frame, t) in enumerate(zip(trajectory.frame_ids, trajectory.times)):
        geometry = frame_geometry(track, returns, (lo[j], hi[j]), t, calibration.lidar_time_offset_s)
        terms = frame_terms(image_feature(rec.paths[index[int(frame)]], mask), geometry, returns, calibration, k)
        if terms is not None:
            scores[j] = terms[0] / np.sqrt(terms[1] * terms[2])
    return scores


def map_grid(product):
    raster = json.loads((product / "metrics.json").read_text())["raster"]
    left, bottom, right, top = raster["local_bounds_edges_m"]
    pixel = max(MAP_MIN_PIXEL_M, raster["pixel_size_m"])
    return {"left": left, "top": top, "pixel": pixel,
            "width": int(np.ceil((right - left) / pixel)), "height": int(np.ceil((top - bottom) / pixel))}


def cells(grid, points_local):
    col = np.floor((points_local[:, 0] - grid["left"]) / grid["pixel"]).astype(int)
    row = np.floor((grid["top"] - points_local[:, 1]) / grid["pixel"]).astype(int)
    inside = (col >= 0) & (col < grid["width"]) & (row >= 0) & (row < grid["height"])
    return row, col, inside


def binned(grid, row, col, select, values=None):
    n = grid["width"] * grid["height"]
    flat = row[select] * grid["width"] + col[select]
    weights = None if values is None else values[select]
    return np.bincount(flat, weights, n).reshape(grid["height"], grid["width"]).astype(float)


def local_relief(grid, points_local, pavement):
    """Height of each return above the pavement surface smoothed over 0.25 m, NaN off the surface."""
    row, col, inside = cells(grid, points_local)
    ground = inside & pavement
    sigma = .25 / grid["pixel"]
    weight = gaussian_filter(binned(grid, row, col, ground), sigma)
    trend = gaussian_filter(binned(grid, row, col, ground, points_local[:, 2]), sigma) / np.maximum(weight, 1e-9)
    relief = np.full(len(points_local), np.nan)
    supported = inside & (weight[row.clip(0, grid["height"] - 1), col.clip(0, grid["width"] - 1)] > .5)
    relief[supported] = points_local[supported, 2] - trend[row[supported], col[supported]]
    return relief


def write_map(grid, points_local, intensity, relief, product, out):
    """LiDAR intensity and relief on the orthomosaic's grid, plus a matching RGB image."""
    row, col, inside = cells(grid, points_local)

    def smoothed(select, values):
        weight = gaussian_filter(binned(grid, row, col, select), .8)
        value = np.divide(gaussian_filter(binned(grid, row, col, select, values), .8), weight,
                          out=np.zeros_like(weight), where=weight > .15)
        return value, np.where(weight > .15, 255, 0).astype(np.uint8)

    value, alpha = smoothed(inside, intensity)
    gray = (value * 255).astype(np.uint8)
    cv2.imwrite(str(out / "map-intensity.png"), np.dstack([gray, gray, gray, alpha]))

    surface = inside & np.isfinite(relief) & (abs(relief) < .2)
    value, alpha = smoothed(surface, np.nan_to_num(relief))
    shade = (np.clip(value / RELIEF_RANGE_M, -1, 1) + 1) / 2
    stops = np.linspace(0, 1, len(DIVERGING_RGB))
    colored = np.stack([np.interp(shade, stops, DIVERGING_RGB[:, c]) for c in (2, 1, 0)], axis=-1).astype(np.uint8)
    cv2.imwrite(str(out / "map-relief.png"), np.dstack([colored, alpha]))

    ortho = cv2.imread(str(product / "orthomosaic.png"), cv2.IMREAD_UNCHANGED)
    ortho = cv2.resize(ortho, (grid["width"], grid["height"]), interpolation=cv2.INTER_AREA)
    rgb = np.where(ortho[:, :, 3:] > 0, ortho[:, :, :3], 17).astype(np.uint8)
    cv2.imwrite(str(out / "map-photo.jpg"), rgb, [cv2.IMWRITE_JPEG_QUALITY, 88])


def export_run(run: Path, product: Path, calibration_path: Path, out_root: Path):
    metrics = json.loads((product / "metrics.json").read_text())
    base = load_calibration(calibration_path)
    imu_lag = metrics["clock"]["imu_lag_s"]
    calibration = Calibration(base.camera_from_lidar, base.k, base.distortion, imu_lag,
                              base.lidar_time_offset_s, base.model)
    rec = camera_recording(run, IMAGE_SIZE)
    trajectory = read_trajectory(product / "trajectory.csv", rec.epoch_ns)
    track = pose_track(run, trajectory, rec.epoch_ns, calibration)
    scans = decode_scans(run / "lidar", angle_limit_deg=ANGLE_LIMIT_DEG)

    out = out_root / "runs" / run.name
    out.mkdir(parents=True, exist_ok=True)
    print(f"{run.name}: scoring {len(trajectory.times)} frames", flush=True)
    scores = frame_scores(rec, track, calibration, trajectory, scans)

    returns = returns_for_viewer(scans, rec.epoch_ns, track.start, track.end)
    del scans
    t = returns["time"] + calibration.lidar_time_offset_s
    lidar_xyz = np.column_stack((returns["cross"], np.zeros(len(t)), returns["down"]))
    local = np.concatenate([lidar_to_local(track, calibration, lidar_xyz[i:i + 400_000], t[i:i + 400_000])
                            for i in range(0, len(t), 400_000)])
    grid = map_grid(product)
    relief = local_relief(grid, local, returns["pavement"])
    write_map(grid, local, returns["intensity"], relief, product, out)

    table_t, camera_from_local, centers = track.table(POSE_STEP_S)
    poses = np.concatenate([camera_from_local.reshape(-1, 9), centers], axis=1).astype("<f4")
    points = np.empty(len(t), dtype=[("time", "<u4"), ("cross", "<i2"), ("down", "<i2"),
                                     ("intensity", "u1"), ("relief", "i1")])
    points["time"] = np.rint((returns["time"] - table_t[0]) / TICK_S)
    points["cross"] = np.rint(returns["cross"] * 1000)
    points["down"] = np.rint(returns["down"] * 1000)
    points["intensity"] = np.rint(returns["intensity"] * 255)
    points["relief"] = np.where(np.isfinite(relief), np.clip(np.rint(relief * 1000), -127, 127), -128)

    index = {int(f): i for i, f in enumerate(rec.frame_ids)}
    image_dir = Path(os.path.relpath(run / "camera", out_root)).as_posix()
    data = {
        "run": run.name,
        "imageDir": image_dir,
        "imageSize": list(IMAGE_SIZE),
        "k": calibration.k.tolist(),
        "distortion": calibration.distortion.tolist(),
        "cameraFromLidar": calibration.camera_from_lidar.tolist(),
        "rowTimeS": ROW_TIME_S,
        "imuLagS": imu_lag,
        "lidarTimeOffsetS": calibration.lidar_time_offset_s,
        "poseStartS": float(table_t[0]),
        "poseStepS": POSE_STEP_S,
        "poseCount": len(poses),
        "tickS": TICK_S,
        "pointCount": len(points),
        "frames": {
            "id": trajectory.frame_ids.tolist(),
            "file": [rec.paths[index[int(f)]].name for f in trajectory.frame_ids],
            "time": (trajectory.times - table_t[0]).round(6).tolist(),
            "xy": trajectory.centers[:, :2].round(4).tolist(),
            "z": trajectory.centers[:, 2].round(4).tolist(),
            "score": [None if not np.isfinite(v) else round(float(v), 4) for v in scores],
        },
        "map": {**grid, "photo": "map-photo.jpg", "intensity": "map-intensity.png", "relief": "map-relief.png",
                "reliefRangeM": RELIEF_RANGE_M},
        "poseGzip": pack(poses),
        "pointGzip": pack(points),
    }
    (out / "data.js").write_text(
        f"(window.PaveWatchRuns = window.PaveWatchRuns || {{}})[{json.dumps(run.name)}] = "
        + json.dumps(data, separators=(",", ":"), allow_nan=False) + ";\n")
    valid = np.isfinite(scores)
    return {
        "id": run.name, "frames": len(trajectory.times), "points": len(points),
        "medianScore": round(float(np.median(scores[valid])), 4) if valid.any() else None,
        "imuLagMs": round(imu_lag * 1e3, 1), "lengthM": round(metrics["trajectory"]["xy_start_to_end_m"], 1),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--calibration", type=Path, required=True)
    cli.add_argument("--products", type=Path, required=True,
                     help="Folder holding <run>-terrain-orthomosaic products made with this calibration.")
    cli.add_argument("--collections", type=Path, default=HERE.parent / "collections_v2")
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--runs", nargs="*")
    args = cli.parse_args()
    names = args.runs or sorted(p.parent.name for p in args.collections.glob("*/manifest.json"))
    model = json.loads(args.calibration.read_text())
    catalog = []
    for name in names:
        product = args.products / f"{name}-terrain-orthomosaic"
        if not (product / "metrics.json").is_file():
            print(f"Skipping {name}: no product in {product}")
            continue
        entry = export_run(args.collections / name, product, args.calibration, args.out)
        refinement = model.get("field_refinement", {}).get("runs", {}).get(name)
        if refinement:
            entry["calibration"] = {key: refinement[key] for key in ("score_starting", "score_joint")}
            entry["calibration"]["residualMm"] = [refinement["residual_at_joint_fit"]["image_down_mm"],
                                                  refinement["residual_at_joint_fit"]["image_right_mm"]]
            if "held_out" in refinement:
                held = refinement["held_out"]["residual"]
                entry["calibration"]["heldOutResidualMm"] = [held["image_down_mm"], held["image_right_mm"]]
        catalog.append(entry)
        print(f"Exported {name}: {entry['points']:,} returns, median frame score {entry['medianScore']}", flush=True)
    summary = {
        "calibration": str(args.calibration),
        "correction": model.get("field_refinement", {}).get("correction"),
        "runs": catalog,
    }
    (args.out / "catalog.js").write_text("window.PaveWatchCatalog = " + json.dumps(summary, indent=2) + ";\n")
    shutil.copyfile(HERE / "viewer.html", args.out / "index.html")
    print(f"Open {args.out / 'index.html'}")


if __name__ == "__main__":
    main()
