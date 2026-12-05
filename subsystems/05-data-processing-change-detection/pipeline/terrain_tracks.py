"""Track static image features for terrain-constrained bundle adjustment."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from export_alignment_data import ROW_TIME_S
from mosaic_camera import distorted_pixels, resized_intrinsics


@dataclass(frozen=True)
class Observations:
    camera: np.ndarray
    landmark: np.ndarray
    xy: np.ndarray
    delay: np.ndarray
    count: int

    def subset_tracks(self, selected):
        keep = selected[self.landmark]
        index = np.cumsum(selected, dtype=int) - 1
        return Observations(self.camera[keep], index[self.landmark[keep]], self.xy[keep],
                            self.delay[keep], int(selected.sum()))


def initial_warp(pixels, earlier, later, centers, matrices, k, distortion):
    uv = cv2.undistortPoints(pixels, k, distortion)[:, 0]
    direction = np.column_stack((uv, np.ones(len(uv)))) @ matrices[earlier]
    world = centers[earlier] - direction * (centers[earlier, 2] / direction[:, 2:3])
    other = (world - centers[later]) @ matrices[later].T
    u, v = distorted_pixels(*other.T, k, distortion)
    return np.column_stack((u, v)).reshape(-1, 1, 2)


def track_sequence(paths, times, centers, matrices, k, distortion, gyro, size, mask,
                   max_width=960, bootstrap=False):
    """Keep forward/backward verified Lucas–Kanade tracks spanning several views."""
    width = min(max_width, size[0])
    height = round(width * size[1] / size[0])
    work_size = width, height
    work_k = resized_intrinsics(k, size, work_size)
    mask = cv2.resize(mask, work_size, interpolation=cv2.INTER_NEAREST)
    margin = 16
    mask[:margin] = mask[-margin:] = 0
    mask[:, :margin] = mask[:, -margin:] = 0
    core = cv2.erode(mask, np.ones((13, 13), np.uint8)) != 0
    clahe = cv2.createCLAHE(2., (8, 8))
    lk = dict(winSize=(25, 25), maxLevel=3,
              criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, .012),
              flags=cv2.OPTFLOW_USE_INITIAL_FLOW)
    tiles_x, tiles_y = np.linspace(0, width, 9, dtype=int), np.linspace(0, height, 7, dtype=int)
    last = None
    active = []
    pixels = np.empty((0, 1, 2), np.float32)
    tracks = []
    step_limit = 21
    flow_velocity = np.zeros(2, np.float32)

    def save(segment):
        if len(segment) < 4 or times[segment[-1][0]] - times[segment[0][0]] < .32:
            return
        if len(segment) > 9 and not bootstrap:
            choice = np.unique(np.rint(np.linspace(0, len(segment) - 1, 9)).astype(int))
            segment = [segment[i] for i in choice]
        tracks.append(segment)

    for i, path in enumerate(paths):
        gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if gray is None or gray.shape != (size[1], size[0]):
            raise ValueError(f"Unexpected or missing image {path}")
        gray = clahe.apply(cv2.resize(gray, work_size, interpolation=cv2.INTER_AREA))
        if last is not None and len(pixels):
            predicted = initial_warp(pixels, i - 1, i, centers, matrices, work_k, distortion)
            elapsed = times[i] - times[i - 1]
            if bootstrap:
                predicted += flow_velocity * elapsed
            target, status, error = cv2.calcOpticalFlowPyrLK(last, gray, pixels, predicted.copy(), **lk)
            reverse, ok, _ = cv2.calcOpticalFlowPyrLK(gray, last, target, pixels.copy(), **lk)
            coord = target[:, 0]
            u, v = np.rint(coord).astype(int).T
            in_image = (u >= 0) & (u < width) & (v >= 0) & (v < height)
            accepted = (status[:, 0].astype(bool) & ok[:, 0].astype(bool) & in_image
                        & (error[:, 0] < 24)
                        & (np.linalg.norm((reverse - pixels)[:, 0], axis=1) < .54)
                        & (np.linalg.norm((target - predicted)[:, 0], axis=1) < (105 if bootstrap else 15)))
            accepted[in_image] &= core[v[in_image], u[in_image]]
            if bootstrap and accepted.sum() >= 18:
                correction = np.median((target - predicted)[accepted, 0], axis=0) / elapsed
                flow_velocity += .55 * correction
            elif bootstrap:
                flow_velocity *= .7
            retained = []
            next_pixels = []
            for history, uv, keep in zip(active, coord, accepted):
                if keep:
                    history.append((i, uv.copy()))
                if keep and len(history) < step_limit:
                    retained.append(history)
                    next_pixels.append(uv)
                else:
                    save(history)
            active = retained
            pixels = np.asarray(next_pixels, np.float32).reshape(-1, 1, 2)

        available = core.astype(np.uint8)
        for u, v in np.rint(pixels[:, 0]).astype(int):
            cv2.circle(available, (u, v), 9, 0, -1)
        seeds = []
        coords = pixels[:, 0]
        for y0, y1 in zip(tiles_y[:-1], tiles_y[1:]):
            for x0, x1 in zip(tiles_x[:-1], tiles_x[1:]):
                count = ((coords[:, 0] >= x0) & (coords[:, 0] < x1)
                         & (coords[:, 1] >= y0) & (coords[:, 1] < y1)).sum()
                need = 11 - count
                if need <= 0:
                    continue
                tile = gray[y0:y1, x0:x1]
                corners = cv2.goodFeaturesToTrack(tile, int(need), .012, 9,
                                                   mask=available[y0:y1, x0:x1], blockSize=5)
                if corners is not None:
                    seeds.extend(corners[:, 0] + np.array([x0, y0], dtype=np.float32))
        if seeds:
            pixels = np.concatenate((pixels, np.asarray(seeds).reshape(-1, 1, 2)))
            active.extend([[(i, uv)] for uv in seeds])
        last = gray
    for segment in active:
        save(segment)
    if not tracks:
        raise ValueError("No usable multi-view optical tracks were found.")

    views = np.asarray([i for segment in tracks for i, _ in segment], dtype=int)
    xy = np.asarray([p for segment in tracks for _, p in segment], np.float32)
    landmark = np.repeat(np.arange(len(tracks)), [len(t) for t in tracks])
    delay = ((xy[:, 1] + .5) * size[1] / height - size[1] / 2) * ROW_TIME_S
    undistorted = cv2.undistortPoints(xy, work_k, distortion)[:, 0]
    row_rays = np.column_stack((undistorted, np.ones(len(undistorted))))
    rotate = gyro(times[views]).inv() * gyro(times[views] + delay)
    rays = rotate.apply(row_rays)
    return Observations(views, landmark, rays[:, :2] / rays[:, 2:3], delay, len(tracks)), float(work_k[0, 0])
