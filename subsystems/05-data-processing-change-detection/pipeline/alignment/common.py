"""Shared calibration, trajectory and projection helpers for camera/LiDAR alignment."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.interpolate import PchipInterpolator
from scipy.spatial.transform import Rotation, Slerp

from export_alignment_data import gyro_rotations
from mosaic_camera import resized_intrinsics


IMAGE_SIZE = (1640, 1232)
CALIBRATED_SIZE = (3280, 2464)
# Normalized image-plane bounds that contain the full binned frame. The Brown
# polynomial stays monotonic inside them, so points outside are never folded
# back into the picture.
FIELD_LIMIT = (.68, .52)


@dataclass(frozen=True)
class Calibration:
    camera_from_lidar: np.ndarray
    k: np.ndarray
    distortion: np.ndarray
    imu_lag_s: float
    lidar_time_offset_s: float
    model: dict

    @property
    def rotation(self):
        return self.camera_from_lidar[:3, :3]

    @property
    def translation(self):
        return self.camera_from_lidar[:3, 3]

    def with_correction(self, rotvec, lidar_time_offset_s):
        """Left-multiply a camera-frame rotation and replace the LiDAR time offset."""
        t = self.camera_from_lidar.copy()
        t[:3, :3] = Rotation.from_rotvec(rotvec).as_matrix() @ t[:3, :3]
        return Calibration(t, self.k, self.distortion, self.imu_lag_s, lidar_time_offset_s, self.model)


def load_calibration(path: Path) -> Calibration:
    model = json.loads(Path(path).read_text())
    intrinsics = model["camera_intrinsics"]
    k = resized_intrinsics(np.asarray(intrinsics["camera_matrix_px"]), CALIBRATED_SIZE, IMAGE_SIZE)
    timing = model.get("timing", {})
    return Calibration(
        np.asarray(model["T_camera_from_lidar_4x4_m"], dtype=float), k,
        np.asarray(intrinsics["distortion_k1_k2_p1_p2_k3"], dtype=float),
        float(timing.get("imu_lag_s", 0.0)), float(timing.get("lidar_time_offset_s", 0.0)), model,
    )


def registration_evidence(model, run):
    """Return the leave-one-run-out residual and texture support for this replay."""
    report = model.get("field_refinement", {}).get("runs", {}).get(run, {})
    residual = report.get("held_out", {}).get("residual")
    if not residual:
        return {"status": "unverified"}
    shift = float(np.hypot(residual["image_right_mm"], residual["image_down_mm"]))
    contrast = min(residual["image_right_contrast"], residual["image_down_contrast"])
    # The field-refinement report has sub-2.5 mm shifts and strong peaks for
    # six traverses. The low-texture dusk run has no reliable match.
    return {"status": "verified" if shift <= 2.5 and contrast >= .05 else "unverified",
            "held_out_residual_mm": shift, "minimum_peak_contrast": contrast}


def scaled_intrinsics(k, factor):
    """Intrinsics for an image downsampled by an integer factor from the binned frame."""
    out = k.copy()
    out[:2, :2] /= factor
    out[:2, 2] = (k[:2, 2] + .5) / factor - .5
    return out


def project(camera_xyz, k, distortion, size):
    """Project camera-frame points with the OpenCV Brown model.

    Returns pixel coordinates for every point and a mask of points that are in
    front of the lens, inside the modelled field and inside the image.
    """
    x, y, z = camera_xyz.T
    with np.errstate(divide="ignore", invalid="ignore"):
        u, v = x / z, y / z
    inside = (z > .3) & (abs(u) < FIELD_LIMIT[0]) & (abs(v) < FIELD_LIMIT[1])
    r = u * u + v * v
    k1, k2, p1, p2, k3 = distortion
    radial = 1 + r * (k1 + r * (k2 + r * k3))
    du = u * radial + 2 * p1 * u * v + p2 * (r + 2 * u * u)
    dv = v * radial + p1 * (r + 2 * v * v) + 2 * p2 * u * v
    px = np.column_stack((k[0, 0] * du + k[0, 2], k[1, 1] * dv + k[1, 2]))
    inside &= (px[:, 0] >= 0) & (px[:, 0] <= size[0] - 1) & (px[:, 1] >= 0) & (px[:, 1] <= size[1] - 1)
    return px, inside


@dataclass(frozen=True)
class Trajectory:
    frame_ids: np.ndarray
    times: np.ndarray
    centers: np.ndarray
    camera_from_local: Rotation


def read_trajectory(path: Path, epoch_ns: int) -> Trajectory:
    """Read a terrain_mosaic trajectory.csv on the replay's camera time axis."""
    with Path(path).open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    times = np.array([(int(r["estimated_exposure_midpoint_realtime_ns"]) - epoch_ns) / 1e9 for r in rows])
    centers = np.array([[float(r[k]) for k in ("x_m", "y_m", "z_m")] for r in rows])
    rotation = Rotation.from_quat([[float(r[f"q_camera_from_local_{a}"]) for a in "xyzw"] for r in rows])
    return Trajectory(np.array([int(r["frame_index"]) for r in rows]), times, centers, rotation)


class PoseTrack:
    """Continuous camera pose: solved frame poses, with the gyro shaping rotation between them."""

    def __init__(self, trajectory: Trajectory, gyro: Slerp):
        self.trajectory = trajectory
        self.gyro = gyro
        times = trajectory.times
        self.start, self.end = times[0], times[-1]
        self.correction = Slerp(times, trajectory.camera_from_local.inv() * gyro(times).inv())
        self.position = PchipInterpolator(times, trajectory.centers, axis=0)

    def local_from_camera(self, t):
        t = np.clip(t, self.start, self.end)
        return (self.correction(t) * self.gyro(t)).as_matrix()

    def center(self, t):
        return self.position(np.clip(t, self.start, self.end))

    def table(self, step_s):
        """Sampled camera_from_local matrices and centres for the viewer."""
        t = self.start + np.arange(int((self.end - self.start) / step_s) + 1) * step_s
        return t, self.local_from_camera(t).transpose(0, 2, 1), self.center(t)


def pose_track(run: Path, trajectory: Trajectory, epoch_ns: int, calibration: Calibration) -> PoseTrack:
    gyro = gyro_rotations(run, epoch_ns, calibration.rotation, imu_lag_s=calibration.imu_lag_s)
    return PoseTrack(trajectory, gyro)


def lidar_to_local(track: PoseTrack, calibration: Calibration, lidar_xyz, times):
    """Place LiDAR-frame points in local metres using the rig pose at each beam time."""
    camera = lidar_xyz @ calibration.rotation.T + calibration.translation
    return np.einsum("nij,nj->ni", track.local_from_camera(times), camera) + track.center(times)


def local_to_frame(track: PoseTrack, local_xyz, frame_time, k, distortion, size, row_time_s):
    """Project local points into one frame, evaluating the pose at each point's readout row."""
    t = np.full(len(local_xyz), frame_time)
    for _ in range(2):
        rotation = track.local_from_camera(t).transpose(0, 2, 1)
        camera = np.einsum("nij,nj->ni", rotation, local_xyz - track.center(t))
        px, inside = project(camera, k, distortion, size)
        t = frame_time + np.where(inside, px[:, 1] - (size[1] - 1) / 2, 0) * row_time_s
    return px, inside
