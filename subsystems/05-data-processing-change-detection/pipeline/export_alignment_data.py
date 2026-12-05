"""Export local camera/LiDAR alignment data for the offline orthomosaic viewer."""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import json
from pathlib import Path

import numpy as np
from scipy.interpolate import PchipInterpolator
from scipy.spatial.transform import Rotation, Slerp

from lidar_motion import decode_scans, estimate_height_reference


ROW_TIME_S = 18.9e-6
POSE_STEP_S = .002
OFFSET_LIMIT_S = .25
TICKS_PER_SECOND = 10_000
# SICK +X is the zero-degree ray. +Y is increasing azimuth, and +Z is
# the scan-plane normal. The calibration stores these as +Z, +X, and +Y.
LIDAR_FROM_DEVICE = np.array([[0, 1, 0], [0, 0, 1], [1, 0, 0]])


def read_jsonl(path: Path):
    with path.open() as stream:
        for line in stream:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                if line.endswith("\n"):
                    raise


def encode(array: np.ndarray) -> str:
    return base64.b64encode(gzip.compress(array.tobytes(), compresslevel=6, mtime=0)).decode("ascii")


def camera_poses(run: Path, trajectory: Path):
    with trajectory.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    records = {row["frame_index"]: row for row in read_jsonl(run / "camera" / "frames.jsonl")}
    config = json.loads((run / "camera" / "configuration.json").read_text())
    width, height = config["applied_configuration"]["main"]["size"]
    if (width, height) != (1640, 1232) or config["camera_info"]["Model"] != "imx219":
        raise ValueError("This export uses the readout model for the binned IMX219 recording.")

    origin = int(rows[0]["sensor_timestamp_ns"])
    anchors = sorted(
        row["clocks"]["CLOCK_BOOTTIME"]["realtime_minus_midpoint_ns"]
        for row in read_jsonl(run / "clock" / "anchors.jsonl")
        if row["valid_host_bracket"]
    )
    if len(anchors) < 2 or anchors[-1] - anchors[0] > 1_000_000:
        raise ValueError("Camera host clock anchors must give a stable offset for this run.")
    epoch = origin + anchors[len(anchors) // 2]

    # Use the same first-row readout model used to solve the camera trajectory.
    center_times = np.asarray([
        (int(row["sensor_timestamp_ns"]) - origin) / 1e9
        + ((height - 1) * ROW_TIME_S
           - records[int(row["frame_index"])]["ExposureTime_us"] * 1e-6) / 2
        for row in rows
    ])
    centers = np.asarray([[float(row[k]) for k in ("x_m", "y_m", "height_above_plane_m")]
                          for row in rows])
    camera_from_local = Rotation.from_quat(
        [[float(row[f"q_camera_from_local_{axis}"]) for axis in "xyzw"] for row in rows]
    )
    return epoch, center_times, centers, camera_from_local.inv()


def imu_times(rows, epoch_ns: int, imu_lag_s: float) -> np.ndarray:
    """Native IMU stamps on the camera time axis. The stamps trail the motion by ``imu_lag_s``."""
    return np.asarray([(row["sensor_timestamp_us"] * 1000 - epoch_ns) / 1e9 for row in rows]) - imu_lag_s


def gyro_rotations(run: Path, epoch_ns: int, camera_from_lidar: np.ndarray, *, imu_lag_s: float) -> Slerp:
    rows = [row for row in read_jsonl(run / "imu" / "samples.jsonl") if row.get("decode_status") == "ok"]
    times = imu_times(rows, epoch_ns, imu_lag_s)
    if len(times) < 2 or np.any(np.diff(times) <= 0) or np.max(np.diff(times)) > .05:
        raise ValueError("This export requires continuous, increasing native IMU sample times.")
    camera_from_imu = camera_from_lidar @ LIDAR_FROM_DEVICE
    gyro = np.asarray([row["angular_velocity_rad_s_xyz"] for row in rows]) @ camera_from_imu.T
    increments = Rotation.from_rotvec((gyro[:-1] + gyro[1:]) * .5 * np.diff(times)[:, None])
    integrated = [Rotation.identity()]
    for increment in increments:
        integrated.append(integrated[-1] * increment)
    return Slerp(times, Rotation.concatenate(integrated))


def lidar_pose_table(times, centers, local_from_camera, gyro, extrinsic):
    # Interpolate the low-frequency corrections to the integrated gyro so
    # the result follows the high-rate measurements and meets every camera pose.
    corrections = Slerp(times, local_from_camera * gyro(times).inv())
    start = np.ceil(times[0] / POSE_STEP_S) * POSE_STEP_S
    samples = start + np.arange(int((times[-1] - start) / POSE_STEP_S) + 1) * POSE_STEP_S
    matrix = (corrections(samples) * gyro(samples)).as_matrix()
    position = PchipInterpolator(times, centers, axis=0)(samples)
    lidar_origin = position + matrix @ extrinsic[:3, 3]
    axes = matrix @ extrinsic[:3, :3]
    # Store the two columns used by this planar scanner and the origin.
    return start, np.stack((axes[:, :, 0], axes[:, :, 2], lidar_origin), axis=2).astype("<f4")


def lidar_returns(run: Path, epoch_ns: int, times: np.ndarray):
    scans = decode_scans(run / "lidar", angle_limit_deg=41)
    reference = estimate_height_reference(
        scans.time_s, scans.angle_deg, scans.cross_m, scans.down_m, scans.valid,
        clock_segment=scans.clock_segment,
    )
    native = scans.beam_sensor_time_s - epoch_ns / 1e9
    visible = (scans.valid & np.isfinite(native)
               & (native >= times[0] - OFFSET_LIMIT_S) & (native <= times[-1] + OFFSET_LIMIT_S)
               & (scans.range_m <= 8.0))
    sweep, beam = np.nonzero(visible)
    absolute = native[sweep, beam]
    anchor = np.floor(absolute.min() * TICKS_PER_SECOND) / TICKS_PER_SECOND
    order = np.argsort(absolute, kind="stable")
    x = scans.cross_m[sweep, beam]
    z = scans.down_m[sweep, beam]
    intensity = scans.rssi[sweep, beam]
    residual = reference.depth_m[sweep] + reference.slope[sweep] * x - z
    available = np.isfinite(residual)

    packed = np.empty(len(sweep), dtype=np.dtype([
        ("time", "<u4"), ("x", "<i2"), ("z", "<i2"), ("intensity", "<u2"), ("relief", "<i2"),
    ]))
    packed["time"] = np.rint((absolute[order] - anchor) * TICKS_PER_SECOND)
    packed["x"] = np.rint(x[order] * 1000)
    packed["z"] = np.rint(z[order] * 1000)
    packed["intensity"] = np.where(np.isfinite(intensity[order]), intensity[order], 65535)
    packed["relief"] = np.where(available[order], np.rint(residual[order] * 1000), -32768)
    finite_intensity = intensity[np.isfinite(intensity) & (abs(residual) <= .12)]
    meta = {
        "points": len(packed),
        "sweeps": len(np.unique(sweep)),
        "pointEpochS": anchor,
        "nativeHz": scans.diagnostics["native_scan_hz"],
        "intensityRange": np.quantile(finite_intensity, [.02, .98]).tolist(),
        "reliefFilterMm": 120,
        "angleLimitDeg": 41,
        "rangeLimitM": 8.0,
        "tickRate": TICKS_PER_SECOND,
    }
    return packed, meta


def export(run: Path, calibration: Path, product: Path, imu_lag_s: float):
    epoch, times, centers, local_from_camera = camera_poses(run, product / "trajectory.csv")
    extrinsic = np.asarray(json.loads(calibration.read_text())["T_camera_from_lidar_4x4_m"])
    gyro = gyro_rotations(run, epoch, extrinsic[:3, :3], imu_lag_s=imu_lag_s)
    pose_start, poses = lidar_pose_table(times, centers, local_from_camera, gyro, extrinsic)
    points, meta = lidar_returns(run, epoch, times)
    metrics = json.loads((product / "metrics.json").read_text())
    raster = metrics["raster"]
    meta.update(
        run=run.name, bounds=raster["local_bounds_edges_m"], pixelSizeM=raster["pixel_size_m"],
        poseStartS=pose_start, poseStepS=POSE_STEP_S, poses=len(poses),
        poseEndS=pose_start + (len(poses) - 1) * POSE_STEP_S,
        offsetLimitMs=int(OFFSET_LIMIT_S * 1000),
        track=centers[:, :2].round(5).tolist(), trackZ=centers[:, 2].round(5).tolist(),
        cameraElapsedS=times.round(6).tolist(),
    )
    focus = metrics.get("terrain", {}).get("relief_focus_xy_m")
    if focus is not None:
        meta["reliefFocus"] = focus
    with (product / "alignment-data.js").open("w") as dest:
        dest.write("window.PaveWatchAlignment = ")
        json.dump({**meta, "poseGzip": encode(poses), "pointGzip": encode(points)}, dest,
                  separators=(",", ":"), allow_nan=False)
        dest.write(";\n")
    print(f"Exported {len(points):,} first returns from {meta['sweeps']:,} sweeps.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("calibration", type=Path)
    parser.add_argument("product", type=Path)
    args = parser.parse_args()
    lag = json.loads((args.product / "metrics.json").read_text())["clock"]["imu_lag_s"]
    export(args.run, args.calibration, args.product, lag)
