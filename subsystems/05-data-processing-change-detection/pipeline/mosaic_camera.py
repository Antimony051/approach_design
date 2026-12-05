"""Calibrated camera observations and rolling-shutter mosaic projection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter1d

from export_alignment_data import ROW_TIME_S


@dataclass(frozen=True)
class View:
    frame_id: int
    path: Path
    time: float
    center: np.ndarray
    velocity: np.ndarray
    camera_from_local: np.ndarray
    row_rotation: np.ndarray


def resized_intrinsics(k, native_size, other_size):
    sx, sy = np.asarray(other_size) / np.asarray(native_size)
    scaled = k.copy()
    scaled[0, 0] *= sx
    scaled[1, 1] *= sy
    scaled[0, 2] = (k[0, 2] + .5) * sx - .5
    scaled[1, 2] = (k[1, 2] + .5) * sy - .5
    return scaled


def velocities(centers, times):
    return gaussian_filter1d(np.gradient(centers, times, axis=0), .65, axis=0)


def distorted_pixels(a, b, c, k, distortion):
    u, v = a / c, b / c
    r = u * u + v * v
    k1, k2, p1, p2, k3 = distortion
    radial = 1 + r * (k1 + r * (k2 + r * k3))
    du = u * radial + 2 * p1 * u * v + p2 * (r + 2 * u * u)
    dv = v * radial + p1 * (r + 2 * v * v) + 2 * p2 * u * v
    return ((k[0, 0] * du + k[0, 2]).astype(np.float32),
            (k[1, 1] * dv + k[1, 2]).astype(np.float32))


def project(view, x, y, z, k, distortion, offset=(0, 0, 0)):
    """Map local XYZ to original JPEG coordinates at the estimated row time."""
    xw = x - view.center[0] - offset[0]
    yw = y - view.center[1] - offset[1]
    zw = z - view.center[2] - offset[2]
    m = view.camera_from_local
    cx, cy, cz = (row[0] * xw + row[1] * yw + row[2] * zw for row in m)
    vx, vy, vz = m @ view.velocity
    px, py = distorted_pixels(cx, cy, cz, k, distortion)
    last = len(view.row_rotation) - 1
    for _ in range(2):
        index = np.clip(np.rint(py), 0, last).astype(np.int16)
        dt = (index.astype(np.float32) - last / 2) * ROW_TIME_S
        a, b, c = cx - vx * dt, cy - vy * dt, cz - vz * dt
        rx, ry, rz = np.moveaxis(view.row_rotation[index], -1, 0)
        da, db, dc = ry * c - rz * b, rz * a - rx * c, rx * b - ry * a
        px, py = distorted_pixels(a + da + .5 * (ry * dc - rz * db),
                                  b + db + .5 * (rz * da - rx * dc),
                                  c + dc + .5 * (rx * db - ry * da), k, distortion)
    return px, py


def make_view(frame_id, image, time, center, velocity, camera_from_local, gyro, height):
    offsets = (np.arange(height) - (height - 1) / 2) * ROW_TIME_S
    rotation = (gyro(time + offsets).inv() * gyro(time)).as_rotvec().astype(np.float32)
    return View(frame_id, image, time, center, velocity, camera_from_local, rotation)


def camera_mask(size, operator_polygon):
    width, height = size
    mask = np.full((height, width), 255, np.uint8)
    if len(operator_polygon):
        poly = np.rint(np.asarray(operator_polygon) * [width, height]).astype(np.int32)
        cv2.fillPoly(mask, [poly], 0)
    return mask
