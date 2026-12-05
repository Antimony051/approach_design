"""Self-calibrate the LiDAR-to-camera rotation and LiDAR clock offset from survey runs.

The picoScan's return intensity resolves paint, sealed cracks, debris and the
operator's feet. Those features also appear in the photographs. For a trial
calibration, every ground return near a sampled frame is placed with the rig
pose at its beam time and projected into that frame at its readout row. The
score is the normalized correlation between band-passed LiDAR intensity and
band-passed image brightness at the projected pixels. Only poses within
±0.3 s of each frame enter a comparison, so the result depends on the local
accuracy of the camera trajectory rather than on its long-range drift.

The fit frees the three rotation angles and the LiDAR time offset. On level
pavement at a fixed height, a small translation of the LiDAR is
indistinguishable from a small rotation, so the bench translation is kept.

Run from the pipeline directory:

    uv run --with numpy --with scipy --with opencv-python-headless python -m alignment.calibrate \\
        --calibration calibration/session_20261128T081014Z_PwsVha/extrinsic_calibration/transform.json \\
        --out calibration/session_20261128T081014Z_PwsVha/field_refinement --cross-validate
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
from pathlib import Path
import time

import cv2
import numpy as np
from scipy.optimize import minimize
from scipy.spatial.transform import Rotation

from alignment.clocks import measure_imu_lag
from alignment.common import (
    IMAGE_SIZE, Calibration, load_calibration, pose_track, read_trajectory, scaled_intrinsics,
)
from alignment.registration import DOWNSAMPLE, MAX_FRAMES, WINDOW_S, frame_geometry, frame_terms, ground_returns, image_feature
from lidar_motion import decode_scans
from terrain_inputs import camera_recording
from terrain_mosaic import photo_masks


HERE = Path(__file__).resolve().parent.parent
WORK_SIZE = (IMAGE_SIZE[0] // DOWNSAMPLE, IMAGE_SIZE[1] // DOWNSAMPLE)
ANGLE_LIMIT_DEG = 38
PARAMETERS = ("rotation_about_image_right_deg", "rotation_about_image_down_deg",
              "rotation_about_optical_axis_deg", "lidar_time_offset_ms")
UNIT = np.array([np.deg2rad(1), np.deg2rad(1), np.deg2rad(1), 1e-3])


def correction(theta):
    """Map degrees/milliseconds parameters to (rotvec, seconds)."""
    p = np.asarray(theta, dtype=float) * UNIT
    return p[:3], p[3]


class RunSample:
    """Everything one run contributes to the calibration score."""

    def __init__(self, run: Path, product: Path, calibration: Calibration, max_frames=MAX_FRAMES):
        self.run = run
        rec = camera_recording(run, IMAGE_SIZE)
        trajectory = read_trajectory(product / "trajectory.csv", rec.epoch_ns)
        solver_mask, mosaic_mask = photo_masks(IMAGE_SIZE, "handheld")
        index = {int(f): i for i, f in enumerate(rec.frame_ids)}
        solved = [index[int(f)] for f in trajectory.frame_ids]
        self.clock = measure_imu_lag(run, rec.times[solved], [rec.paths[i] for i in solved],
                                     rec.epoch_ns, calibration.rotation, solver_mask)
        self.calibration = Calibration(calibration.camera_from_lidar, calibration.k, calibration.distortion,
                                       self.clock["imu_lag_s"], 0.0, calibration.model)
        self.track = pose_track(run, trajectory, rec.epoch_ns, self.calibration)
        scans = decode_scans(run / "lidar", angle_limit_deg=ANGLE_LIMIT_DEG)
        nadir = np.nanmedian(np.where(scans.valid & (abs(scans.angle_deg) < 2), scans.down_m, np.nan))
        self.clearance_m = float(nadir)
        self.returns = ground_returns(scans, rec.epoch_ns)
        del scans

        margin = WINDOW_S + .1
        usable = np.flatnonzero((trajectory.times > trajectory.times[0] + margin)
                                & (trajectory.times < trajectory.times[-1] - margin))
        pick = usable[np.unique(np.linspace(0, len(usable) - 1, min(max_frames, len(usable))).round().astype(int))]
        mask = cv2.resize(cv2.erode(mosaic_mask, np.ones((17, 17), np.uint8)), WORK_SIZE,
                          interpolation=cv2.INTER_NEAREST) > 0
        self.frame_ids = trajectory.frame_ids[pick]
        self.frame_times = trajectory.times[pick]
        self.images = [image_feature(rec.paths[index[int(f)]], mask, WORK_SIZE) for f in self.frame_ids]
        lo = np.searchsorted(self.returns.time, self.frame_times - WINDOW_S - .06)
        hi = np.searchsorted(self.returns.time, self.frame_times + WINDOW_S + .06)
        self.spans = list(zip(lo, hi))
        self.k = scaled_intrinsics(self.calibration.k, DOWNSAMPLE)
        self._geometry_key = None

    def _geometry(self, offset):
        """Pose samples for each frame, reused across rotation trials at one time offset."""
        key = round(offset * 1e5)
        if key != self._geometry_key:
            self._frames = [frame_geometry(self.track, self.returns, span, t, offset, WORK_SIZE)
                            for span, t in zip(self.spans, self.frame_times)]
            self._geometry_key = key
        return self._frames

    def score(self, theta, stride=1, per_frame=False):
        rotvec, offset = correction(theta)
        calibration = self.calibration.with_correction(rotvec, offset)
        k = self.k
        sums = np.zeros(4)
        frames = []
        for j, geometry in enumerate(self._geometry(offset)):
            if j % stride:
                continue
            terms = frame_terms(self.images[j], geometry, self.returns, calibration, k)
            if terms is None:
                continue
            sums += terms
            if per_frame:
                frames.append((int(self.frame_ids[j]), float(terms[0] / np.sqrt(terms[1] * terms[2]))))
        ncc = sums[0] / np.sqrt(sums[1] * sums[2]) if sums[3] else 0.0
        return (float(ncc), frames) if per_frame else float(ncc)


def maximize_rotation(f, theta, evaluations):
    """Nelder–Mead over the three rotation angles with the time offset held."""
    theta = np.asarray(theta, float)

    def negative(r):
        return -f(np.r_[r, theta[3]])

    simplex = np.vstack([theta[:3], theta[:3] + .3 * np.eye(3)])
    result = minimize(negative, theta[:3], method="Nelder-Mead",
                      options={"initial_simplex": simplex, "xatol": .01, "fatol": 2e-5, "maxfev": evaluations})
    return np.r_[result.x, theta[3]], -result.fun


def peak(offsets, values):
    i = int(np.clip(np.argmax(values), 1, len(values) - 2))
    a, b, c = values[i - 1:i + 2]
    step = offsets[1] - offsets[0]
    return offsets[i] + .5 * (a - c) / (a - 2 * b + c) * step if a - 2 * b + c < 0 else offsets[i]


def scan_offset(f, theta, span_ms=30, step_ms=3):
    offsets = theta[3] + np.arange(-span_ms, span_ms + 1e-9, step_ms)
    values = np.array([f(np.r_[theta[:3], o]) for o in offsets])
    return np.r_[theta[:3], peak(offsets, values)], {"offset_ms": offsets.round(2).tolist(),
                                                      "score": values.round(4).tolist()}


def fit(f, start, evaluations=120, offset=True):
    """Alternate rotation and LiDAR-time fits. Speed variations separate the two."""
    theta, value = maximize_rotation(f, start, evaluations)
    curve = None
    if offset:
        theta, curve = scan_offset(f, theta)
        theta, value = maximize_rotation(f, theta, evaluations // 2)
    return theta, value, curve


def residual_shift(f, theta, clearance_m, span=.8, step=.1):
    """Peak of a run's score under small extra rotations, as LiDAR-minus-image ground shift in mm."""
    out = {}
    offsets = np.arange(-span, span + 1e-9, step)
    for axis, name in ((0, "image_down_mm"), (1, "image_right_mm")):
        values = np.array([f(np.asarray(theta, float) + np.eye(4)[axis] * d) for d in offsets])
        # A rotation about image-right moves ground points along image-up, and one about
        # image-down moves them along image-right.
        sign = 1 if axis == 0 else -1
        out[name] = round(float(sign * clearance_m * np.tan(np.deg2rad(peak(offsets, values))) * 1000), 1)
        out[name.replace("_mm", "_curve")] = values.round(4).tolist()
        # Peak height above the curve's median. Low values mark texture too weak to locate the peak.
        out[name.replace("_mm", "_contrast")] = round(float(values.max() - np.median(values)), 4)
    return out


def worker(connection, run, product, calibration_path):
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    cv2.setNumThreads(1)
    try:
        sample = RunSample(run, product, load_calibration(calibration_path))
        connection.send(("ready", {"clock": sample.clock, "clearance_m": sample.clearance_m,
                                   "frames": len(sample.frame_ids), "returns": len(sample.returns.time)}))
    except Exception as exc:  # Report the failure to the coordinator instead of hanging it.
        connection.send(("error", repr(exc)))
        return
    while True:
        message = connection.recv()
        if message is None:
            return
        kind, args = message
        if kind == "score":
            result = sample.score(*args)
        elif kind == "fit":
            result = fit(sample.score, *args)
        else:
            result = residual_shift(sample.score, args, sample.clearance_m)
        connection.send(result)


class Pool:
    """One process per run. Each keeps its frames, returns and pose cache in memory."""

    def __init__(self, runs, products, calibration_path):
        context = mp.get_context("fork")
        self.names = [run.name for run in runs]
        self.pipes, self.processes, self.info = [], [], {}
        for run, product in zip(runs, products):
            parent, child = context.Pipe()
            process = context.Process(target=worker, args=(child, run, product, calibration_path), daemon=True)
            process.start()
            self.pipes.append(parent)
            self.processes.append(process)
        for name, pipe in zip(self.names, self.pipes):
            kind, payload = pipe.recv()
            if kind == "error":
                raise RuntimeError(f"{name}: {payload}")
            self.info[name] = payload
            print(f"  {name}: {payload['frames']} frames, {payload['returns']:,} ground returns, "
                  f"IMU lag {payload['clock']['imu_lag_s'] * 1e3:.1f} ms "
                  f"(r = {payload['clock']['correlation']:.3f})", flush=True)

    def each(self, kind, args, runs=None):
        chosen = range(len(self.names)) if runs is None else runs
        for i in chosen:
            self.pipes[i].send((kind, args))
        return {self.names[i]: self.pipes[i].recv() for i in chosen}

    def scores(self, theta, stride=1, runs=None):
        return self.each("score", (np.asarray(theta, float), stride), runs)

    def mean(self, runs=None, stride=1):
        return lambda theta: float(np.mean(list(self.scores(theta, stride, runs).values())))

    def close(self):
        for pipe in self.pipes:
            pipe.send(None)
        for process in self.processes:
            process.join(timeout=10)


def grid_search(f, center, span, step):
    axis = np.arange(-span, span + 1e-9, step)
    table = np.array([[f(np.asarray(center, float) + [dx, dy, 0, 0]) for dy in axis] for dx in axis])
    a, b = np.unravel_index(np.argmax(table), table.shape)
    return np.asarray(center, float) + [axis[a], axis[b], 0, 0], axis, table


def refined_model(base: Calibration, source: Path, theta, imu_lag_s, report):
    rotvec, offset = correction(theta)
    refined = base.with_correction(rotvec, offset).camera_from_lidar
    rotation = Rotation.from_matrix(refined[:3, :3])
    keep = ("convention", "lidar_frame", "camera_frame", "camera_intrinsics")
    return {
        "status": "field-refined calibration",
        **{key: base.model[key] for key in keep},
        "starting_calibration": str(source),
        "T_camera_from_lidar_4x4_m": refined.tolist(),
        "T_lidar_from_camera_4x4_m": np.linalg.inv(refined).tolist(),
        "translation_camera_xyz_mm": (refined[:3, 3] * 1000).tolist(),
        "rotation_fixed_xyz_deg": rotation.as_euler("xyz", degrees=True).tolist(),
        "rotation_quaternion_xyzw": rotation.as_quat().tolist(),
        "timing": {
            "imu_lag_s": imu_lag_s,
            "lidar_time_offset_s": 0.0,
            "note": "imu_lag_s is the rig default. terrain_mosaic measures each run and uses that value "
                    "when the image/gyro correlation is strong. LiDAR scans use their native clock; the "
                    "fitted offset is reported under field_refinement.",
        },
        "field_refinement": report,
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--calibration", type=Path, required=True, help="Starting calibration JSON.")
    cli.add_argument("--out", type=Path, required=True, help="Folder for transform.json.")
    cli.add_argument("--collections", type=Path, default=HERE / "collections_v2")
    cli.add_argument("--products", type=Path, default=HERE / "reviews" / "field-calibrated",
                     help="Folder holding <run>-terrain-orthomosaic/trajectory.csv for each run.")
    cli.add_argument("--runs", nargs="*", help="Run folder names. Defaults to every run with a trajectory.")
    cli.add_argument("--cross-validate", action="store_true", help="Refit with each run held out.")
    cli.add_argument("--start", type=float, nargs=4, metavar=("RX", "RY", "RZ", "DT_MS"),
                     help="Skip the coarse search and start from these corrections.")
    args = cli.parse_args()

    names = args.runs or sorted(p.parent.name for p in args.collections.glob("*/manifest.json"))
    runs, products = [], []
    for name in names:
        product = args.products / f"{name}-terrain-orthomosaic"
        if (product / "trajectory.csv").is_file():
            runs.append(args.collections / name)
            products.append(product)
        else:
            print(f"Skipping {name}: no trajectory in {product}")
    if len(runs) < 2:
        cli.error("At least two runs with trajectories are needed.")
    started = time.time()
    base = load_calibration(args.calibration)
    print(f"Loading {len(runs)} runs", flush=True)
    pool = Pool(runs, products, args.calibration)
    try:
        zero = np.zeros(4)
        before = pool.scores(zero)
        print("Starting score per run: " + ", ".join(f"{v:.3f}" for v in before.values()), flush=True)
        landscape = None
        if args.start is None:
            coarse, axis, table = grid_search(pool.mean(stride=3), zero, 5, 1)
            landscape = {"axis_deg": axis.tolist(), "mean_score": table.round(4).tolist(),
                         "rows": PARAMETERS[0], "columns": PARAMETERS[1]}
            start, _, _ = grid_search(pool.mean(stride=2), coarse, 1, .25)
            print(f"Grid search: coarse {coarse[:2]}, fine {start[:2]}", flush=True)
        else:
            start = np.array(args.start)
        theta, joint, offset_curve = fit(pool.mean(), start, 140)
        after = pool.scores(theta)
        print(f"Joint fit {dict(zip(PARAMETERS, theta.round(3)))}, mean score {joint:.3f}", flush=True)

        own = pool.each("fit", (theta, 80))
        residuals = pool.each("residual", theta)
        per_run = {}
        for name in pool.names:
            fitted, value, curve = own[name]
            per_run[name] = {
                "clearance_m": round(pool.info[name]["clearance_m"], 3),
                "clock": pool.info[name]["clock"],
                "score_starting": round(before[name], 4), "score_joint": round(after[name], 4),
                "individual_fit": dict(zip(PARAMETERS, fitted.round(3).tolist())),
                "score_individual": round(value, 4),
                "individual_offset_curve": curve,
                "residual_at_joint_fit": residuals[name],
            }
            r = residuals[name]
            print(f"  {name}: {before[name]:.3f} -> {after[name]:.3f}; own fit {fitted.round(2).tolist()}; "
                  f"residual {r['image_down_mm']:+.1f} / {r['image_right_mm']:+.1f} mm", flush=True)

        if args.cross_validate:
            held = {}
            for i, name in enumerate(pool.names):
                others = [j for j in range(len(pool.names)) if j != i]
                held[name], _, _ = fit(pool.mean(others), theta, 80, offset=False)
            for i, name in enumerate(pool.names):
                pool.pipes[i].send(("residual", held[name]))
            for i, name in enumerate(pool.names):
                r = pool.pipes[i].recv()
                per_run[name]["held_out"] = {"fit_without_run": dict(zip(PARAMETERS, held[name].round(3).tolist())),
                                             "residual": r}
                print(f"  held out {name}: residual {r['image_down_mm']:+.1f} / {r['image_right_mm']:+.1f} mm",
                      flush=True)
    finally:
        pool.close()

    lags = [r["clock"]["imu_lag_s"] for r in per_run.values() if r["clock"]["correlation"] >= .9]
    report = {
        "method": "LiDAR intensity vs. image texture registration over survey runs (alignment/calibrate.py)",
        "correction_convention": "Rotation vector in the camera frame, left-multiplied onto R_camera_from_lidar.",
        "correction": dict(zip(PARAMETERS, theta.round(4).tolist())),
        "joint_offset_curve": offset_curve,
        "mean_score_starting": round(float(np.mean(list(before.values()))), 4),
        "mean_score_refined": round(joint, 4),
        "translation": "Kept from the starting calibration. It trades off against rotation on level pavement.",
        "residual_convention": "LiDAR position minus image position on the ground, in mm along the image axes, "
                              "from the peak of each run's score under small extra rotations.",
        "runs": per_run,
        "search_landscape": landscape,
        "elapsed_s": round(time.time() - started, 1),
    }
    args.out.mkdir(parents=True, exist_ok=True)
    model = refined_model(base, args.calibration, theta, float(np.median(lags)) if lags else 0.0, report)
    (args.out / "transform.json").write_text(json.dumps(model, indent=2) + "\n")
    print(f"Wrote {args.out / 'transform.json'} in {report['elapsed_s']:.0f} s")


if __name__ == "__main__":
    main()
