"""Register first returns and build a supported elevation surface in local metres."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.ndimage import distance_transform_edt, gaussian_filter, map_coordinates
from scipy.spatial.transform import Rotation

from export_alignment_data import POSE_STEP_S, lidar_pose_table


@dataclass(frozen=True)
class Returns:
    time: np.ndarray
    cross: np.ndarray
    down: np.ndarray
    intensity: np.ndarray
    sweep: np.ndarray
    candidate: np.ndarray

    @property
    def validation(self):
        return self.sweep % 5 == 2

    def register(self, times, centers, camera_from_local, gyro, extrinsic):
        start, tables = lidar_pose_table(times, centers, Rotation.from_matrix(camera_from_local).inv(),
                                        gyro, extrinsic)
        xyz = np.full((len(self.time), 3), np.nan, np.float32)
        for offset in range(0, len(xyz), 350_000):
            interval = slice(offset, offset + 350_000)
            sample = (self.time[interval] - start) / POSE_STEP_S
            i = np.floor(sample).astype(int)
            visible = (i >= 0) & (i < len(tables) - 1)
            i = i[visible]
            ray = np.column_stack((self.cross[interval][visible], self.down[interval][visible],
                                   np.ones(len(i), np.float32)))
            near = np.einsum("nij,nj->ni", tables[i], ray)
            far = np.einsum("nij,nj->ni", tables[i + 1], ray)
            xyz[interval][visible] = near + (far - near) * (sample[visible] - i)[:, None]
        return xyz


def read_returns(scans, reference, epoch, times):
    native = scans.beam_sensor_time_s - epoch / 1e9
    select = (scans.valid & np.isfinite(native)
              & (native >= times[0]) & (native <= times[-1])
              & (scans.range_m <= 8))
    sweep, beam = np.nonzero(select)
    xx = scans.cross_m[sweep, beam]
    zz = scans.down_m[sweep, beam]
    relief = reference.depth_m[sweep] + reference.slope[sweep] * xx - zz
    # Guard the surface against close foreground and deep, isolated returns.
    # The full stream is retained separately even when rejected for gridding.
    candidate = np.isfinite(relief) & (relief > -.32) & (relief < .24)
    return Returns(native[sweep, beam], xx, zz, scans.rssi[sweep, beam], sweep, candidate)


@dataclass(frozen=True)
class BeamFactors:
    camera: np.ndarray
    points: np.ndarray
    delay: np.ndarray


def select_beams(scans, ref, times, epoch, gyro, extrinsic):
    """Use a bounded number of distributed beams per exposure for pose refinement."""
    center_time = scans.sensor_time_s - epoch / 1e9
    ids = np.arange(len(center_time))
    usable = (ids % 5 != 2) & np.isfinite(ref.depth_m) & np.isfinite(ref.slope) & np.isfinite(center_time)
    support = ids[usable]
    angles = np.broadcast_to(scans.angle_deg, scans.cross_m.shape)
    tt = scans.beam_sensor_time_s - epoch / 1e9
    locations = np.linspace(-34, 34, 19)
    frames, delays, parts = [], [], []
    for i, t in enumerate(times):
        sweep = support[np.argmin(abs(center_time[support] - t))]
        if abs(center_time[sweep] - t) > .043:
            continue
        xx = scans.cross_m[sweep]
        zz = scans.down_m[sweep]
        error = ref.depth_m[sweep] + ref.slope[sweep] * xx - zz
        good = scans.valid[sweep] & np.isfinite(tt[sweep]) & (abs(error) < .18)
        for angle in locations:
            region = np.flatnonzero(good & (abs(angles[sweep] - angle) < .75))
            if not len(region):
                continue
            midpoint = np.median(error[region])
            j = region[np.argmin(abs(error[region] - midpoint))]
            frames.append(i)
            delays.append(tt[sweep, j] - t)
            parts.append((xx[j], 0, zz[j]))
    camera = np.asarray(frames, dtype=int)
    delay = np.asarray(delays)
    points = np.asarray(parts) @ extrinsic[:3, :3].T + extrinsic[:3, 3]
    correction = gyro(times[camera]).inv() * gyro(times[camera] + delay)
    return BeamFactors(camera, correction.apply(points), delay)


@dataclass(frozen=True)
class Terrain:
    x0: float
    y0: float
    step: float
    elevation: np.ndarray
    count: np.ndarray
    distance: np.ndarray
    slope_x: np.ndarray
    slope_y: np.ndarray
    observed: np.ndarray

    @classmethod
    def read(cls, path):
        with np.load(path, allow_pickle=False) as data:
            z = np.nan_to_num(data["elevation_m"])
            step = float(data["grid_m"])
            sy, sx = np.gradient(z, step)
            return cls(float(data["x0_m"]), float(data["y0_m"]), step, z,
                       data["contributing_first_returns"], data["distance_to_supported_cell_m"],
                       sx, sy, data["observed_cells"])

    def sample(self, xy, gradients=False):
        point = np.asarray(xy)
        coord = np.stack(((point[..., 1] - self.y0) / self.step,
                          (point[..., 0] - self.x0) / self.step))
        z = map_coordinates(self.elevation, coord, order=1, mode="nearest", prefilter=False)
        distance = map_coordinates(self.distance, coord, order=1, mode="constant", cval=9.0,
                                   prefilter=False)
        if not gradients:
            return z, distance
        gx = map_coordinates(self.slope_x, coord, order=1, mode="nearest", prefilter=False)
        gy = map_coordinates(self.slope_y, coord, order=1, mode="nearest", prefilter=False)
        return z, distance, np.stack((gx, gy), axis=-1)

    def write(self, path):
        np.savez_compressed(path, x0_m=self.x0, y0_m=self.y0, grid_m=self.step,
                            elevation_m=np.where(self.distance <= .20, self.elevation, np.nan),
                            distance_to_supported_cell_m=self.distance,
                            contributing_first_returns=self.count,
                            observed_cells=self.observed)


def build_surface(xyz, eligible, step=.040, bounds=None):
    keep = eligible & np.isfinite(xyz).all(axis=1)
    raw = xyz[keep]
    if len(raw) < 1000:
        raise ValueError("Insufficient registered LiDAR returns to build a surface.")
    if bounds is None:
        lo = np.floor(np.quantile(raw[:, :2], .0002, axis=0) / step) * step - step * 10
        hi = np.ceil(np.quantile(raw[:, :2], .9998, axis=0) / step) * step + step * 10
    else:
        lo, hi = bounds
    nx, ny = np.rint((hi - lo) / step).astype(int)
    ix, iy = np.floor((raw[:, :2] - lo) / step).astype(int).T
    inside = (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < ny)
    cell = iy[inside] * nx + ix[inside]
    z = raw[inside, 2]
    order = np.lexsort((z, cell))
    cell, z = cell[order], z[order]
    grid, starts, counts = np.unique(cell, return_index=True, return_counts=True)
    at = lambda q: z[starts + np.rint(q * (counts - 1)).astype(int)]
    texture_z = at(.61)
    spread = at(.82) - at(.18)
    n = ny * nx
    count = np.zeros(n, dtype=np.uint16)
    count[grid] = np.minimum(counts, np.iinfo(count.dtype).max)
    observed = np.zeros(n, dtype=bool)
    reliable = (counts >= 3) & (spread < .095)
    observed[grid[reliable]] = True
    measured = np.zeros(n, np.float32)
    measured[grid] = texture_z
    quality = np.zeros(n, np.float32)
    quality[grid] = np.minimum(1, counts / 8) / (1 + (spread / .036) ** 2)
    quality *= observed
    count = count.reshape(ny, nx)
    observed = observed.reshape(ny, nx)
    measured = measured.reshape(ny, nx)
    quality = quality.reshape(ny, nx)
    if observed.sum() < 100:
        raise ValueError("LiDAR returns do not support a contiguous terrain fit.")
    distance, nearest = distance_transform_edt(~observed, return_indices=True)
    nearest_z = measured[tuple(nearest)]
    smoothed = gaussian_filter(measured * quality, .9)
    weight = gaussian_filter(quality, .9)
    # A local upper-surface statistic and gentle smoothing retain broad relief.
    # Small unobserved spaces get an interpolated height with a support distance.
    broader = gaussian_filter(measured * quality, 2.35)
    broad_weight = gaussian_filter(quality, 2.35)
    fallback = np.divide(broader, broad_weight, out=nearest_z.copy(), where=broad_weight > 1e-4)
    z = np.divide(smoothed, weight, out=fallback, where=weight > .027)
    z = gaussian_filter(z, .62)
    sy, sx = np.gradient(z, step)
    return Terrain(float(lo[0] + step / 2), float(lo[1] + step / 2), step, z,
                   count, (distance * step).astype(np.float32), sx, sy, observed)


def terrain_bounds(surface):
    ny, nx = surface.elevation.shape
    lo = np.array([surface.x0, surface.y0]) - surface.step / 2
    return lo, lo + surface.step * np.array([nx, ny])
