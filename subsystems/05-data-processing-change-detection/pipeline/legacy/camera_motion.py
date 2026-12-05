"""Pavement optical flow and ground-plane scale for PaveWatch survey frames.

Image flow describes apparent pavement motion. Metric motion describes the
camera, using per-frame camera clearance and a locally flat, static surface
nearly normal to both views. Pitch/roll can alias into translation without an
independent attitude estimate. Camera/clock calibration and the LiDAR-to-camera
height correction belong to the caller. This estimator works offline.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Callable, Optional, Sequence, Union

import cv2
import numpy as np


@dataclass(frozen=True)
class FrameRecord:
    """Image path and exposure time on the timebase used to look up height."""

    path: Path
    time_s: float = float("nan")
    timing_source: str = "provided"
    frame_id: Optional[int] = None
    clock_segment: Optional[Union[int, str]] = None
    timing_valid: bool = True


def load_camera_frames(
    camera_dir: Union[str, Path], *, legacy_time_origin_s: Optional[float] = None
) -> list[FrameRecord]:
    """Load legacy `f00000.jpg`/`pts.txt` with zero-based PTS indexing.

    Legacy PTS rows are relative milliseconds. The optional origin is the
    estimated common time of PTS zero. A logger launch timestamp only supplies
    an approximate origin. Numbered files without timing stay in the returned
    sequence. Malformed PTS rows retain their slot.
    """
    folder = Path(camera_dir)
    if legacy_time_origin_s is not None and not np.isfinite(legacy_time_origin_s):
        raise ValueError("legacy_time_origin_s must be finite")
    if not folder.is_dir():
        return []
    origin_s = 0.0 if legacy_time_origin_s is None else legacy_time_origin_s
    source = "legacy_pts_relative" if legacy_time_origin_s is None else "legacy_pts_approximate_origin"
    timestamps = []
    pts_file = folder / "pts.txt"
    if pts_file.is_file():
        with pts_file.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if line.lstrip().startswith("#"):
                    continue
                try:
                    relative_ms = float(line)
                except ValueError:
                    relative_ms = float("nan")
                timestamps.append(origin_s + relative_ms / 1000)

    numbered = {}
    for path in folder.iterdir():
        match = re.fullmatch(r"f(\d+)\.jpe?g", path.name, re.IGNORECASE)
        if match is None or not path.is_file():
            continue
        frame_id = int(match[1])
        if frame_id in numbered:
            raise ValueError(f"Duplicate camera frame number {frame_id} in {folder}")
        numbered[frame_id] = path

    frames = []
    for frame_id, path in sorted(numbered.items()):
        time_s = timestamps[frame_id] if frame_id < len(timestamps) else float("nan")
        timing_valid = bool(np.isfinite(time_s))
        timing_source = source if timing_valid else "missing_legacy_pts"
        frames.append(FrameRecord(path, time_s, timing_source, frame_id, timing_valid=timing_valid))
    return frames


@dataclass(frozen=True)
class CameraIntrinsics:
    """OpenCV pinhole parameters for the saved orientation and uncropped view."""

    width: int
    height: int
    fx: float
    fy: float
    cx: float
    cy: float
    distortion: tuple[float, ...] = ()
    source: str = "provided intrinsics"

    def __post_init__(self) -> None:
        if min(self.width, self.height, self.fx, self.fy) <= 0:
            raise ValueError("Camera dimensions and focal lengths must be positive")
        if not np.isfinite((self.fx, self.fy, self.cx, self.cy, *self.distortion)).all():
            raise ValueError("Camera intrinsics must be finite")
        if len(self.distortion) not in (0, 4, 5, 8, 12, 14):
            raise ValueError("Expected an OpenCV pinhole distortion vector")

    def matrix_for(self, width: int, height: int) -> np.ndarray:
        sx, sy = width / self.width, height / self.height
        return np.array(((self.fx * sx, 0, (self.cx + 0.5) * sx - 0.5),
                         (0, self.fy * sy, (self.cy + 0.5) * sy - 0.5),
                         (0, 0, 1)), dtype=float)


def nominal_intrinsics(model: str, width: int, height: int) -> CameraIntrinsics:
    """Manufacturer field of view for the specified uncropped, unflipped mode.

    https://www.raspberrypi.com/documentation/accessories/camera.html#hardware-specification
    """
    modes = {
        "imx219": (3280, 2464, 62.2, 48.8),
        "imx708": (4608, 2592, 66.0, 41.0),
    }
    if model.lower() not in modes:
        raise ValueError("Nominal camera model must be imx219 or standard imx708")
    full_w, full_h, hfov, vfov = modes[model.lower()]
    if (width, height) not in ((full_w, full_h), (full_w // 2, full_h // 2)):
        raise ValueError("Nominal calibration requires an uncropped full or 2x2 binned image")
    fx = width / (2 * np.tan(np.deg2rad(hfov / 2)))
    fy = height / (2 * np.tan(np.deg2rad(vfov / 2)))
    return CameraIntrinsics(width, height, fx, fy, (width - 1) / 2, (height - 1) / 2,
                            source=f"nominal-{model.lower()}-full-fov-uncalibrated")


@dataclass(frozen=True)
class FlowSettings:
    max_image_width: int = 960
    max_corners: int = 450
    min_features: int = 24
    min_inlier_ratio: float = 0.62
    min_occupied_tiles: int = 4
    max_fb_error_px: float = 1.0
    max_lk_error: float = 24.0
    ransac_threshold_px: float = 2.0
    max_median_residual_px: float = 1.2
    max_scale_error: float = 0.06
    max_pair_yaw_deg: float = 3.0
    max_gap_s: float = 0.75
    max_gap_factor: float = 1.8
    exclude_regions: tuple[tuple[float, float, float, float], ...] = ()

    def __post_init__(self) -> None:
        if self.max_image_width < 32 or not 3 <= self.min_features <= self.max_corners:
            raise ValueError("Expected an image width of at least 32 and at least three candidate features")
        if not (0 < self.min_inlier_ratio <= 1 and 1 <= self.min_occupied_tiles <= 12):
            raise ValueError("Inlier ratio or occupied-tile threshold is outside its range")
        limits = (self.max_fb_error_px, self.max_lk_error, self.ransac_threshold_px, self.max_median_residual_px,
                  self.max_scale_error, self.max_pair_yaw_deg, self.max_gap_s, self.max_gap_factor)
        if not np.isfinite(limits).all() or min(limits) <= 0 or self.max_gap_factor < 1:
            raise ValueError("Flow thresholds must be finite and positive with max_gap_factor at least one")
        for x0, y0, x1, y1 in self.exclude_regions:
            if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
                raise ValueError("Excluded image rectangles must be normalized x0 y0 x1 y1")


@dataclass
class PairDiagnostics:
    detected: int = 0
    tracked: int = 0
    image_inliers: int = 0
    image_tiles: int = 0
    image_residual_px: float = float("nan")
    image_scale: float = float("nan")
    metric_inliers: int = 0
    metric_tiles: int = 0
    metric_residual_px: float = float("nan")
    pair_yaw_deg: float = float("nan")
    pair_scale_error: float = float("nan")


@dataclass
class MotionResult:
    frame_time_s: np.ndarray
    pair_start_s: np.ndarray
    pair_stop_s: np.ndarray
    pair_time_s: np.ndarray
    flow_status: np.ndarray
    metric_status: np.ndarray
    image_flow_px: np.ndarray
    image_velocity_px_s: np.ndarray
    displacement_xy_m: np.ndarray
    velocity_xy_mps: np.ndarray
    forward_velocity_mps: np.ndarray
    frame_segment_id: np.ndarray
    frame_station_m: np.ndarray
    frame_xy_m: np.ndarray
    diagnostics: list[PairDiagnostics]
    intrinsics_source: Optional[str]
    forward_axis_xy: Optional[np.ndarray]
    forward_axis_source: str

    @property
    def flow_valid(self) -> np.ndarray:
        return self.flow_status == "ok"

    @property
    def valid(self) -> np.ndarray:
        return self.metric_status == "ok"

    @property
    def reason(self) -> np.ndarray:
        return self.metric_status


def _time_pair_status(first: FrameRecord, second: FrameRecord) -> str:
    if not (first.timing_valid and second.timing_valid and np.isfinite((first.time_s, second.time_s)).all()):
        return "missing_frame_time"
    if first.clock_segment != second.clock_segment:
        return "clock_segment_boundary"
    if second.time_s <= first.time_s:
        return "nonmonotonic_frame_time"
    if first.frame_id is not None and second.frame_id is not None and second.frame_id != first.frame_id + 1:
        return "frame_sequence_gap"
    return "ok"


def _read_image(path: Path, max_width: int) -> tuple[Optional[np.ndarray], tuple[int, int]]:
    if not Path(path).is_file():
        return None, (0, 0)
    original = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE | cv2.IMREAD_IGNORE_ORIENTATION)
    if original is None:
        return None, (0, 0)
    height, width = original.shape
    if width > max_width:
        original = cv2.resize(original, (max_width, round(height * max_width / width)),
                              interpolation=cv2.INTER_AREA)
    return original, (width, height)


def _track_features(first: np.ndarray, second: np.ndarray, settings: FlowSettings,
                    diagnostic: PairDiagnostics) -> tuple[np.ndarray, np.ndarray]:
    h, w = first.shape
    bx, by = max(2, round(w * 0.06)), max(2, round(h * 0.06))
    mask = np.zeros_like(first)
    mask[by:-by, bx:-bx] = 255
    for x0, y0, x1, y1 in settings.exclude_regions:
        mask[int(y0*h):round(y1*h), int(x0*w):round(x1*w)] = 0
    old = cv2.goodFeaturesToTrack(first, settings.max_corners, 0.008, 7, mask=mask)
    empty = np.empty((0, 2))
    if old is None:
        return empty, empty
    diagnostic.detected = len(old)
    if len(old) < settings.min_features:
        return empty, empty

    lk_settings = {"winSize": (31, 31), "maxLevel": 4,
                   "criteria": (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 24, 0.01)}
    new, status, error = cv2.calcOpticalFlowPyrLK(first, second, old, None, **lk_settings)
    if new is None or status is None or error is None:
        return empty, empty
    inside = (new[:, 0, 0] >= 2) & (new[:, 0, 0] < w - 2)
    inside &= (new[:, 0, 1] >= 2) & (new[:, 0, 1] < h - 2)
    good = (status.ravel() == 1) & (error.ravel() <= settings.max_lk_error) & inside
    old, new = old[good], new[good]
    x, y = np.rint(new[:, 0]).astype(int).T
    good = mask[y, x] != 0
    old, new = old[good], new[good]
    if not len(old):
        return empty, empty
    returned, reverse_status, _ = cv2.calcOpticalFlowPyrLK(second, first, new, None, **lk_settings)
    if returned is None or reverse_status is None:
        return empty, empty
    fb_error = np.linalg.norm((returned - old)[:, 0, :], axis=1)
    good = (reverse_status.ravel() == 1) & (fb_error <= settings.max_fb_error_px)
    diagnostic.tracked = int(good.sum())
    return old[good, 0], new[good, 0]


def _fit_similarity(first: np.ndarray, second: np.ndarray, first_image_xy: np.ndarray,
                    shape: tuple[int, int], settings: FlowSettings
                    ) -> tuple[str, Optional[np.ndarray], np.ndarray, int, float]:
    model, mask = cv2.estimateAffinePartial2D(
        first, second, method=cv2.RANSAC, ransacReprojThreshold=settings.ransac_threshold_px,
        maxIters=1500, confidence=0.99, refineIters=10,
    )
    if model is None or mask is None or not np.isfinite(model).all():
        return "motion_fit_failed", None, np.zeros(len(first), dtype=bool), 0, float("nan")
    inliers = mask.ravel().astype(bool)
    if not inliers.any():
        return "weak_motion_fit", model, inliers, 0, float("nan")
    image_h, image_w = shape
    tiles = (first_image_xy[inliers] / (image_w, image_h) * (4, 3)).astype(int)
    tile_counts = np.bincount(tiles[:, 1] * 4 + tiles[:, 0], minlength=12).reshape(3, 4)
    occupied = tile_counts >= 2
    num_tiles = int(occupied.sum())
    residuals = second - (first @ model[:, :2].T + model[:, 2])
    median_residual = float(np.median(np.linalg.norm(residuals[inliers], axis=1)))
    reason = "ok"
    if inliers.sum() < settings.min_features or inliers.mean() < settings.min_inlier_ratio:
        reason = "weak_motion_fit"
    elif num_tiles < settings.min_occupied_tiles or min(occupied.any(0).sum(), occupied.any(1).sum()) < 2:
        reason = "poor_feature_coverage"
    elif median_residual > settings.max_median_residual_px:
        reason = "high_fit_residual"
    return reason, model, inliers, num_tiles, median_residual


def _metric_motion(old: np.ndarray, new: np.ndarray, image_shape: tuple[int, int],
                   matrix: np.ndarray, distortion: tuple[float, ...], heights: np.ndarray,
                   settings: FlowSettings, diagnostic: PairDiagnostics
                   ) -> tuple[str, Optional[np.ndarray]]:
    coeffs = np.array(distortion) if distortion else None
    old_norm = cv2.undistortPoints(old.astype(float), matrix, coeffs)[:, 0]
    new_norm = cv2.undistortPoints(new.astype(float), matrix, coeffs)[:, 0]
    old_ground, new_ground = old_norm * heights[0], new_norm * heights[1]
    # Express the fit threshold in working-image pixels at the mean clearance.
    px_per_m = float(np.sqrt(matrix[0, 0] * matrix[1, 1]) / heights.mean())
    reason, model, inliers, tiles, residual = _fit_similarity(
        old_ground * px_per_m, new_ground * px_per_m, old, image_shape, settings)
    diagnostic.metric_inliers = int(inliers.sum())
    diagnostic.metric_tiles = tiles
    diagnostic.metric_residual_px = residual
    if model is None or reason != "ok":
        return reason, None

    rotation_scale = model[:, :2]
    scale = float(np.linalg.norm(rotation_scale[:, 0]))
    yaw = float(np.rad2deg(np.arctan2(rotation_scale[1, 0], rotation_scale[0, 0])))
    diagnostic.pair_scale_error = scale - 1
    diagnostic.pair_yaw_deg = yaw
    if abs(scale - 1) > settings.max_scale_error or scale == 0:
        return "inconsistent_height_or_plane", None
    if abs(yaw) > settings.max_pair_yaw_deg:
        return "excess_in_plane_rotation", None

    # World points rotate into the new camera axes. Subtract their displacement
    # and rotate back to express camera motion in the first frame's ground axes.
    rotation = rotation_scale / scale
    translation = np.median(new_ground[inliers] - old_ground[inliers] @ rotation.T, axis=0)
    return "ok", -rotation.T @ translation


def _resolve_forward_axis(forward_axis: Optional[Union[str, Sequence[float]]], displacement: np.ndarray
                          ) -> tuple[Optional[np.ndarray], str]:
    if forward_axis is None:
        return None, "unavailable"
    if isinstance(forward_axis, str):
        axes = {"+x": (1, 0), "-x": (-1, 0), "+y": (0, 1), "-y": (0, -1)}
        if forward_axis == "dominant":
            steps = displacement[np.isfinite(displacement).all(axis=1)]
            if len(steps) < 4:
                return None, "insufficient_motion_for_inferred_axis"
            _, strengths, directions = np.linalg.svd(steps, full_matrices=False)
            if strengths[0] < 0.01 or strengths[0] < 2 * strengths[1]:
                return None, "insufficient_motion_for_inferred_axis"
            axis = directions[0]
            net = steps.sum(axis=0) @ axis
            return (axis if net >= 0 else -axis), "inferred_motion_axis"
        if forward_axis not in axes:
            raise ValueError("forward_axis must be +x, -x, +y, -y, dominant or an XY vector")
        forward_axis = axes[forward_axis]
    axis = np.asarray(forward_axis, dtype=float)
    if axis.shape != (2,) or not np.isfinite(axis).all() or np.linalg.norm(axis) == 0:
        raise ValueError("forward_axis must be a finite, nonzero XY vector")
    return axis / np.linalg.norm(axis), "supplied_camera_forward_axis"


def _integrate_segments(displacement: np.ndarray, diagnostics: list[PairDiagnostics],
                        axis: Optional[np.ndarray], frame_count: int
                        ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    segments = np.full(frame_count, -1, dtype=int)
    xy = np.full((frame_count, 2), np.nan)
    station = np.full(frame_count, np.nan)
    segment = -1
    rotation = np.eye(2)
    for i, step in enumerate(displacement):
        if not np.isfinite(step).all():
            continue
        if segments[i] < 0:
            segment += 1
            segments[i] = segment
            xy[i] = 0
            rotation = np.eye(2)
            if axis is not None:
                station[i] = 0
        segments[i + 1] = segment
        xy[i + 1] = xy[i] + rotation @ step
        if axis is not None:
            station[i + 1] = station[i] + step @ axis
        yaw = np.deg2rad(diagnostics[i].pair_yaw_deg)
        c, s = np.cos(yaw), np.sin(yaw)
        rotation = rotation @ np.array(((c, s), (-s, c)))
    return segments, xy, station


def estimate_camera_motion(
    frames: Sequence[FrameRecord],
    heights_m: Optional[Union[Sequence[float], Callable[[np.ndarray], Sequence[float]]]] = None,
    *,
    intrinsics: Optional[CameraIntrinsics] = None,
    forward_axis: Optional[Union[str, Sequence[float]]] = None,
    settings: FlowSettings = FlowSettings(),
) -> MotionResult:
    """Estimate motion for adjacent given frames using their recorded times.

    `heights_m` supplies perpendicular camera clearance at each frame time; use
    NaN for gaps outside valid LiDAR support. Optical flow is available in saved
    JPEG pixels even when heights or intrinsics are unavailable. Positive image
    flow is scene motion right/down. Positive metric displacement is camera
    motion right/down in the first frame's ground axes. The optional forward
    direction is a fixed camera-mount vector in those axes. `dominant` infers
    an axis from strong directional motion and signs it toward net travel.
    Each uninterrupted metric segment has its own zero station and XY origin.
    """
    frame_time = np.array([frame.time_s for frame in frames], dtype=float)
    dt = np.diff(frame_time)
    timing = [_time_pair_status(first, second) for first, second in zip(frames, frames[1:])]
    consecutive_dt = dt[np.array(timing, dtype=str) == "ok"]
    time_limit = settings.max_gap_s
    if len(consecutive_dt):
        time_limit = min(time_limit, float(np.median(consecutive_dt)) * settings.max_gap_factor)

    if callable(heights_m):
        heights_m = heights_m(frame_time.copy())
    heights = np.full(len(frames), np.nan) if heights_m is None else np.asarray(heights_m, dtype=float)
    if heights.shape != frame_time.shape:
        raise ValueError("Expected one camera clearance per frame")

    flow_status = np.asarray(timing, dtype="U40")
    metric_status = flow_status.copy()
    image_flow = np.full((len(timing), 2), np.nan)
    displacement = np.full_like(image_flow, np.nan)
    diagnostics = [PairDiagnostics() for _ in timing]
    cached_index, cached_image = -1, (None, (0, 0))
    for i, (reason, diagnostic) in enumerate(zip(timing, diagnostics)):
        if reason != "ok":
            continue
        if dt[i] > time_limit:
            flow_status[i] = metric_status[i] = "frame_time_gap"
            continue
        if cached_index == i:
            first, first_size = cached_image
        else:
            first, first_size = _read_image(frames[i].path, settings.max_image_width)
        cached_index = i + 1
        cached_image = _read_image(frames[i + 1].path, settings.max_image_width)
        second, second_size = cached_image
        if first is None or second is None:
            flow_status[i] = metric_status[i] = "unreadable_frame"
            continue
        if first_size != second_size or first.shape != second.shape:
            flow_status[i] = metric_status[i] = "image_size_changed"
            continue

        old, new = _track_features(first, second, settings, diagnostic)
        if len(old) < settings.min_features:
            reason = "too_few_features" if diagnostic.detected < settings.min_features else "too_few_tracks"
            flow_status[i] = metric_status[i] = reason
            continue
        reason, model, inliers, tiles, residual = _fit_similarity(old, new, old, first.shape, settings)
        diagnostic.image_inliers = int(inliers.sum())
        diagnostic.image_tiles = tiles
        diagnostic.image_residual_px = residual
        flow_status[i] = metric_status[i] = reason
        if model is None or reason != "ok":
            continue

        diagnostic.image_scale = float(np.linalg.norm(model[:, 0]))
        h, w = first.shape
        center = np.array(((w - 1) / 2, (h - 1) / 2))
        center_flow = model[:, :2] @ center + model[:, 2] - center
        image_flow[i] = center_flow * (np.asarray(first_size) / (w, h))
        if intrinsics is None:
            metric_status[i] = "missing_intrinsics"
            continue
        source_aspect = first_size[0] / first_size[1]
        if abs(source_aspect / (intrinsics.width / intrinsics.height) - 1) > 0.01:
            metric_status[i] = "intrinsics_image_size_mismatch"
            continue
        pair_heights = heights[i:i + 2]
        if not np.isfinite(pair_heights).all() or np.any(pair_heights <= 0):
            metric_status[i] = "missing_height"
            continue
        reason, step = _metric_motion(old, new, first.shape, intrinsics.matrix_for(w, h),
                                      intrinsics.distortion, pair_heights, settings, diagnostic)
        metric_status[i] = reason
        if step is not None:
            displacement[i] = step

    elapsed = np.where(dt > 0, dt, np.nan)
    velocity = displacement / elapsed[:, None]
    axis, axis_source = _resolve_forward_axis(forward_axis, displacement)
    forward_velocity = np.full(len(dt), np.nan) if axis is None else velocity @ axis
    segments, xy, station = _integrate_segments(displacement, diagnostics, axis, len(frames))
    return MotionResult(frame_time, frame_time[:-1], frame_time[1:], frame_time[:-1] + dt / 2,
                        flow_status, metric_status, image_flow, image_flow / elapsed[:, None],
                        displacement, velocity, forward_velocity, segments, station, xy, diagnostics,
                        None if intrinsics is None else intrinsics.source, axis, axis_source)
