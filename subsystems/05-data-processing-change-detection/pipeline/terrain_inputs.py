"""Read native clocks and initialize a metric survey trajectory from raw streams."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
from scipy import sparse
from scipy.ndimage import gaussian_filter1d, median_filter
from scipy.sparse.linalg import spsolve
from scipy.spatial.transform import Rotation

from export_alignment_data import LIDAR_FROM_DEVICE, ROW_TIME_S, imu_times, read_jsonl
from lidar_motion import estimate_height_reference
from terrain_tracks import track_sequence


@dataclass(frozen=True)
class Recording:
    epoch_ns: int
    times: np.ndarray
    frame_ids: np.ndarray
    stamps: np.ndarray
    paths: list


def camera_recording(run, size):
    records = list(read_jsonl(run / "camera" / "frames.jsonl"))
    if not records:
        raise ValueError("No saved camera frames.")
    valid = [r for r in records if r.get("SensorTimestamp_ns") and r.get("ExposureTime_us")]
    origin = int(valid[0]["SensorTimestamp_ns"])
    offsets = [
        a["clocks"]["CLOCK_BOOTTIME"]["realtime_minus_midpoint_ns"]
        for a in read_jsonl(run / "clock" / "anchors.jsonl") if a["valid_host_bracket"]
    ]
    if len(offsets) < 2 or np.ptp(offsets) > 500_000:
        raise ValueError("This replay requires stable Pi boottime-to-realtime anchors.")
    epoch = origin + sorted(offsets)[len(offsets) // 2]
    stamps = np.array([r["SensorTimestamp_ns"] for r in valid], dtype=np.int64)
    exposure = np.array([r["ExposureTime_us"] for r in valid]) * 1e-6
    times = (stamps - origin) / 1e9 + ((size[1] - 1) * ROW_TIME_S - exposure) / 2
    if len(times) < 10 or np.any(np.diff(times) <= 0):
        raise ValueError("Saved survey images require an ordered timeline.")
    return Recording(epoch, times, np.array([r["frame_index"] for r in valid]), stamps,
                     [run / r["image"] for r in valid])


def survey_prefix(rec, scan, reference):
    """Trim terminal rig lowering when a sustained drop follows a stable pass."""
    t = scan.sensor_time_s - rec.epoch_ns / 1e9
    good = np.isfinite(t) & np.isfinite(reference.depth_m)
    if np.count_nonzero(good) < 30:
        raise ValueError("Too few supported LiDAR clearance samples.")
    height = np.interp(rec.times, t[good], reference.depth_m[good])
    smoothed = median_filter(height, size=7, mode="nearest")
    n = len(height)
    level = np.median(smoothed[n // 5: 3 * n // 4])
    nominal = abs(smoothed[n // 5:3 * n // 4] - level)
    tail = n
    if np.quantile(nominal, .90) < .12 * level:
        lower = smoothed < level - max(.24, .10 * level)
        for i in np.flatnonzero(lower & (np.arange(n) >= 2 * n // 3)):
            end = np.searchsorted(rec.times, rec.times[i] + .85)
            if end < n and lower[i:end].mean() > .92 and lower[i:].mean() > .85:
                tail = i
                break
    return Recording(rec.epoch_ns, rec.times[:tail], rec.frame_ids[:tail], rec.stamps[:tail],
                     rec.paths[:tail]), int(n - tail)


def clearance_and_slope(rec, scans):
    ref = estimate_height_reference(scans.time_s, scans.angle_deg, scans.cross_m, scans.down_m,
                                    scans.valid, clock_segment=scans.clock_segment)
    t = scans.sensor_time_s - rec.epoch_ns / 1e9
    good = np.isfinite(t) & np.isfinite(ref.depth_m) & np.isfinite(ref.slope)
    if good.sum() < 30 or np.any(np.diff(t[good]) <= 0):
        raise ValueError("Ordered native LiDAR heights and scan normals are required.")
    h = median_filter(ref.depth_m[good], size=5, mode="nearest")
    s = median_filter(ref.slope[good], size=5, mode="nearest")
    return ref, t[good], h, s


def camera_gravity(run, rec, extrinsic, imu_lag_s):
    rows = [r for r in read_jsonl(run / "imu" / "samples.jsonl") if r.get("decode_status") == "ok"]
    imu_t = imu_times(rows, rec.epoch_ns, imu_lag_s)
    accel = np.asarray([r["acceleration_m_s2_xyz"] for r in rows])
    accel = accel @ (extrinsic[:3, :3] @ LIDAR_FROM_DEVICE).T
    smooth = gaussian_filter1d(accel, .40 / np.median(np.diff(imu_t)), axis=0)
    up = np.column_stack([np.interp(rec.times, imu_t, a) for a in smooth.T])
    return up / np.linalg.norm(up, axis=1, keepdims=True)


def attitude_prior(rec, lidar_t, height, slope, extrinsic, up):
    depth = np.interp(rec.times, lidar_t, height)
    lean = np.interp(rec.times, lidar_t, slope)
    camera_point = np.column_stack((np.zeros(len(depth)), np.zeros(len(depth)), depth))
    camera_point = camera_point @ extrinsic[:3, :3].T + extrinsic[:3, 3]
    line = np.column_stack((np.ones(len(lean)), np.zeros(len(lean)), lean))
    line = line @ extrinsic[:3, :3].T
    line /= np.linalg.norm(line, axis=1, keepdims=True)
    normal = up - np.sum(up * line, axis=1, keepdims=True) * line
    normal /= np.linalg.norm(normal, axis=1, keepdims=True)
    clearance = -np.sum(normal * camera_point, axis=1)
    forward = [0, 1, 0] - normal[:, 1, None] * normal
    forward /= np.linalg.norm(forward, axis=1, keepdims=True)
    side = np.cross(normal, forward)
    return clearance, np.stack((forward, side, normal), axis=2)


def pair_observations(tracks, world):
    pairs = {}
    for inds in np.split(np.arange(len(tracks.camera)), np.flatnonzero(np.diff(tracks.landmark)) + 1):
        index = {tracks.camera[i]: i for i in inds}
        for i in inds:
            a = tracks.camera[i]
            for lag in (1, 2, 4, 7, 11):
                j = index.get(a + lag)
                if j is not None:
                    pairs.setdefault((a, a + lag), []).append((world[i], world[j]))
    return pairs


def fit_graph(relations, n, values, weights, absolute_weight=50.):
    a, b = relations.T
    rows = np.arange(len(a))
    signed = np.r_[-np.ones(len(a)), np.ones(len(a)), 1.]
    delta = sparse.coo_matrix((signed, (np.r_[rows, rows, len(a)], np.r_[a, b, 0])),
                              shape=(len(a) + 1, n)).tocsr()
    w = np.r_[weights, absolute_weight]
    y = np.r_[values, 0.]

    def solve(ww):
        weighted = delta.multiply(ww[:, None]).tocsr()
        normal = weighted.T @ weighted + sparse.eye(n) * 1e-9
        return spsolve(normal.tocsc(), weighted.T @ (y * ww))

    estimate = solve(w)
    for _ in range(2):
        error = abs(delta @ estimate - y)
        modifier = np.sqrt(np.minimum(1, 2.8 / np.maximum(error * w, 1e-8)))
        ww = w * modifier
        estimate = solve(ww)
    return estimate


def bootstrap(rec, k, distortion, gyro, size, fit_mask, height, tilt):
    n = len(rec.times)
    centers = np.column_stack((np.zeros(n), np.zeros(n), height))
    tracks, _ = track_sequence(rec.paths, rec.times, centers, tilt, k, distortion, gyro,
                               size, fit_mask, bootstrap=True)
    rays = np.column_stack((tracks.xy, np.ones(len(tracks.xy))))
    flat = np.einsum("ni,nij->nj", rays, tilt[tracks.camera])
    flat = -height[tracks.camera, None] * flat[:, :2] / flat[:, 2:3]
    pairs = pair_observations(tracks, flat)
    links, angles, weights, samples = [], [], [], []
    for (a, b), points in sorted(pairs.items()):
        if len(points) < 23:
            continue
        first, last = (np.ascontiguousarray(p, dtype=np.float32)
                       for p in np.asarray(points).transpose(1, 0, 2))
        mat, mask = cv2.estimateAffinePartial2D(last, first, method=cv2.RANSAC,
                                               ransacReprojThreshold=.011, maxIters=1000, refineIters=8)
        if mat is None or mask.sum() < 20 or mask.mean() < .30:
            continue
        good = mask.ravel() != 0
        scattered = np.ptp(first[good], axis=0)
        if scattered.min() < .43 or abs(np.hypot(mat[0, 0], mat[1, 0]) - 1) > .065:
            continue
        angle = np.arctan2(mat[1, 0], mat[0, 0])
        if abs(angle) > .32:
            continue
        links.append((a, b))
        angles.append(angle)
        weights.append(np.sqrt(min(int(good.sum()), 120) / 65) / (.003 + .0015 * (b - a) ** .5))
        samples.append((first[good], last[good]))
    if len(links) < n // 2:
        raise ValueError("Insufficient image overlap to initialize the survey trajectory.")
    links = np.asarray(links)
    adjacent = np.column_stack((np.arange(n - 1), np.arange(1, n)))
    rel = (gyro(rec.times[1:]).inv() * gyro(rec.times[:-1])).as_matrix()
    rel_tilt = tilt[1:].transpose(0, 2, 1) @ rel @ tilt[:-1]
    gyro_angle = -np.arctan2(rel_tilt[:, 1, 0], rel_tilt[:, 0, 0])
    yaw = fit_graph(np.vstack((links, adjacent)), n, np.r_[angles, gyro_angle],
                    np.r_[weights, 1 / np.full(n - 1, .008)])
    around = Rotation.from_euler("z", yaw[:, None]).as_matrix()
    displacement = np.array([
        np.median(first @ around[a, :2, :2].T - last @ around[b, :2, :2].T, axis=0)
        for (a, b), (first, last) in zip(links, samples)
    ])
    # Connect disconnected optical components with weak velocity priors.
    graph = sparse.coo_matrix((np.ones(len(links)), (links[:, 0], links[:, 1])), shape=(n, n))
    _, component = sparse.csgraph.connected_components(graph, directed=False)
    gap = component[:-1] != component[1:]
    if gap.any():
        nearest = np.abs(links.mean(axis=1)[:, None] - np.flatnonzero(gap)).argmin(axis=0)
        local_flow = displacement[nearest] / (rec.times[links[nearest, 1]] - rec.times[links[nearest, 0]])[:, None]
        guessed = local_flow * np.diff(rec.times)[gap, None]
        links = np.vstack((links, adjacent[gap]))
        displacement = np.vstack((displacement, guessed))
        weights.extend([8.] * gap.sum())
    translation_weight = np.asarray(weights) * .38
    for axis in range(2):
        centers[:, axis] = fit_graph(links, n, displacement[:, axis], translation_weight)
    matrix = tilt @ around.transpose(0, 2, 1)
    traverse = centers[-1, :2] - centers[0, :2]
    if np.linalg.norm(traverse) < .20 * np.max(np.ptp(centers[:, :2], axis=0)):
        _, _, vectors = np.linalg.svd(centers[:, :2] - centers[:, :2].mean(axis=0), full_matrices=False)
        traverse = vectors[0]
        if traverse @ (centers[n // 3, :2] - centers[0, :2]) < 0:
            traverse = -traverse
    length = np.linalg.norm(traverse)
    if length < .1:
        raise ValueError("The recording has too little resolved horizontal travel.")
    traverse /= length
    basis = np.eye(3)
    basis[:2, :2] = np.column_stack((traverse, [-traverse[1], traverse[0]]))
    return centers @ basis, matrix @ basis, len(links) - int(gap.sum()), np.flatnonzero(gap)
