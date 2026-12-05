"""Measure the camera-to-IMU clock lag from image rotation and the picoScan gyro.

A downward camera over pavement sees rotation about its optical axis only when
the rig yaws. Translation shifts the image without rotating it, so the in-plane
image rotation rate is a direct, scale-free copy of the gyro's optical-axis
rate. Cross-correlating the two gives the offset between the camera timestamps
and the IMU timestamps.
"""

from __future__ import annotations

import cv2
import numpy as np

from export_alignment_data import LIDAR_FROM_DEVICE, imu_times, read_jsonl


WORK_SIZE = (410, 308)
LAG_SEARCH_S = .30
MIN_CORRELATION = .90


def image_roll(paths, mask):
    """In-plane rotation (rad) from each frame to the next, NaN where the fit is unsupported."""
    small_mask = cv2.resize(mask, WORK_SIZE, interpolation=cv2.INTER_NEAREST)
    angle = np.full(len(paths) - 1, np.nan)
    previous = None
    for i, path in enumerate(paths):
        image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise OSError(f"Could not read {path}")
        gray = cv2.resize(image, WORK_SIZE, interpolation=cv2.INTER_AREA)
        if previous is not None:
            corners = cv2.goodFeaturesToTrack(previous, 400, .01, 6, mask=small_mask)
            if corners is not None and len(corners) > 30:
                moved, status, _ = cv2.calcOpticalFlowPyrLK(previous, gray, corners, None,
                                                           winSize=(21, 21), maxLevel=3)
                ok = status.ravel() == 1
                if ok.sum() > 30:
                    fit, inliers = cv2.estimateAffinePartial2D(corners[ok], moved[ok], method=cv2.RANSAC,
                                                               ransacReprojThreshold=1.5)
                    if fit is not None and inliers.sum() > 25:
                        angle[i - 1] = np.arctan2(fit[1, 0], fit[0, 0])
        previous = gray
    return angle


def measure_imu_lag(run, times, paths, epoch_ns, camera_from_lidar, mask):
    """Return the lag (s) by which IMU stamps trail camera exposure midpoints, with its correlation."""
    rows = [r for r in read_jsonl(run / "imu" / "samples.jsonl") if r.get("decode_status") == "ok"]
    stamp = imu_times(rows, epoch_ns, 0.0)
    camera_from_imu = camera_from_lidar @ LIDAR_FROM_DEVICE
    rate = (np.asarray([r["angular_velocity_rad_s_xyz"] for r in rows]) @ camera_from_imu.T)[:, 2]
    integral = np.r_[0, np.cumsum(.5 * (rate[1:] + rate[:-1]) * np.diff(stamp))]

    roll = image_roll(paths, mask)
    ok = np.isfinite(roll)
    start, end = times[:-1][ok], times[1:][ok]
    image_rate = roll[ok] / (end - start)

    def correlation(lag):
        gyro = (np.interp(end + lag, stamp, integral) - np.interp(start + lag, stamp, integral)) / (end - start)
        # A positive yaw rate rotates the picture the other way.
        return -np.corrcoef(image_rate, gyro)[0, 1]

    lags = np.arange(-LAG_SEARCH_S, LAG_SEARCH_S + 1e-9, .002)
    values = np.array([correlation(lag) for lag in lags])
    best = int(np.argmax(values))
    lag = lags[best]
    if 0 < best < len(lags) - 1:
        a, b, c = values[best - 1:best + 2]
        lag += .5 * (a - c) / (a - 2 * b + c) * (lags[1] - lags[0])
    return {"imu_lag_s": float(lag), "correlation": float(values[best]),
            "correlation_at_zero": float(correlation(0.0)), "frame_pairs": int(ok.sum()),
            "image_roll_rate_std_rad_s": float(np.std(image_rate))}


def resolve_imu_lag(measurement, rig_default_s):
    """Use the run's own measurement when the image and gyro agree closely, else the rig value."""
    if measurement["correlation"] >= MIN_CORRELATION:
        return measurement["imu_lag_s"], "measured"
    return rig_default_s, "rig default"
