"""Estimate camera XYZ, orientation, and 3D landmarks with LiDAR and IMU factors."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import sparse
from scipy.sparse.linalg import spsolve
from scipy.spatial.transform import Rotation

from mosaic_camera import velocities


def skew(v):
    x, y, z = np.moveaxis(v, -1, 0)
    zeros = np.zeros_like(x)
    return np.stack((zeros, -z, y, z, zeros, -x, -y, x, zeros), axis=-1).reshape(*x.shape, 3, 3)


def skew_part(matrix):
    return .5 * np.column_stack((matrix[:, 2, 1] - matrix[:, 1, 2],
                                 matrix[:, 0, 2] - matrix[:, 2, 0],
                                 matrix[:, 1, 0] - matrix[:, 0, 1]))


def accumulate(index, points, n):
    value = np.zeros((n, *points.shape[1:]))
    np.add.at(value, index, points)
    return value


def ray_origins(obs, centers, rotations, velocity):
    origin = centers[obs.camera] + velocity[obs.camera] * obs.delay[:, None]
    ray = np.column_stack((obs.xy, np.ones(len(obs.xy))))
    direction = np.einsum("ni,nij->nj", ray, rotations[obs.camera])
    return origin, direction


def intersect_surface(origin, direction, terrain):
    slope = direction[:, :2] / direction[:, 2:3]
    flat = origin[:, :2] - slope * origin[:, 2:3]
    if terrain is None:
        return flat
    xy = flat
    for _ in range(5):
        z, distance = terrain.sample(xy)
        use = np.clip((.23 - distance) / .08, 0, 1)
        xy = flat + slope * (use * z)[:, None]
    return xy


def initial_landmarks(obs, centers, rotations, velocity, terrain):
    origin, direction = ray_origins(obs, centers, rotations, velocity)
    slope = direction[:, :2] / direction[:, 2:3]
    flat = origin[:, :2] - slope * origin[:, 2:3]
    index = obs.landmark
    count = np.bincount(index, minlength=obs.count)
    mean_base = accumulate(index, flat, obs.count) / count[:, None]
    mean_slope = accumulate(index, slope, obs.count) / count[:, None]
    surface_z, distance = terrain.sample(mean_base)
    adjacent = distance < .22
    surface_z = np.where(adjacent, surface_z, 0.)
    dy = flat - mean_base[index]
    dm = slope - mean_slope[index]
    leverage = np.bincount(index, weights=np.sum(dm ** 2, axis=1), minlength=obs.count)
    correlation = np.bincount(index, weights=np.sum(dy * dm, axis=1), minlength=obs.count)
    strength = np.where(adjacent, (.004 / .025) ** 2, (.004 / .14) ** 2)
    z = (strength * surface_z - correlation) / (strength + leverage)
    z = np.clip(z, surface_z - .14, surface_z + .14)
    xy = mean_base + mean_slope * z[:, None]
    error = np.linalg.norm(flat + slope * z[index, None] - xy[index], axis=1)
    acceptable = np.bincount(index, weights=error < .040, minlength=obs.count) / count >= .72
    return np.column_stack((xy, z)), acceptable


@dataclass
class Rig:
    centers: np.ndarray
    rotations: np.ndarray
    points: np.ndarray

    def updated(self, delta):
        split = self.centers.size * 2
        delta_p = delta[:split].reshape(-1, 6)
        delta_l = delta[split:].reshape(-1, 3)
        d_rotation = Rotation.from_rotvec(delta_p[:, 3:]).as_matrix()
        return Rig(self.centers + delta_p[:, :3], d_rotation @ self.rotations, self.points + delta_l)


class Terms:
    """Assemble small per-observation blocks into one sparse system."""

    def __init__(self, columns, linearize):
        self.columns = columns
        self.linearize = linearize
        self.weights = []
        self.residuals = []
        self.rows, self.cols, self.values = [], [], []
        self.n_rows = 0

    def add(self, residual, scale, blocks, cutoff=None):
        residual = np.asarray(residual)
        w = np.asarray(scale) * np.ones(len(residual))
        if cutoff is not None:
            magnitude = np.linalg.norm(residual, axis=1) * w
            w *= np.sqrt(np.minimum(1, cutoff / np.maximum(magnitude, 1e-8)))
        self.weights.append(w)
        self.residuals.append(residual)
        if self.linearize:
            rows = np.arange(self.n_rows, self.n_rows + residual.size).reshape(residual.shape)
            for indices, jac in blocks:
                self.rows.append(np.broadcast_to(rows[:, :, None], jac.shape).ravel())
                self.cols.append(np.broadcast_to(indices[:, None, :], jac.shape).ravel())
                self.values.append((w[:, None, None] * jac).ravel())
        self.n_rows += residual.size

    def finish(self, weights=None):
        used = self.weights if weights is None else weights
        value = np.concatenate([(r * w[:, None]).ravel() for r, w in zip(self.residuals, used)])
        if not self.linearize:
            return value
        matrix = sparse.coo_matrix((np.concatenate(self.values),
                                    (np.concatenate(self.rows), np.concatenate(self.cols))),
                                   shape=(self.n_rows, self.columns)).tocsr()
        matrix.eliminate_zeros()
        return value, matrix, self.weights


class Bundle:
    def __init__(self, obs, beam, times, centers, rotations, gyro, up, focal):
        self.obs, self.beam, self.times = obs, beam, times
        self.init_c, self.init_r, self.up = centers, rotations, up
        self.focal = focal
        self.gyro_rel = (gyro(times[1:]).inv() * gyro(times[:-1])).as_matrix()
        self.eye = np.eye(3)
        n = len(times)
        self.ci = np.arange(6 * n).reshape(-1, 6)
        self.li = self.ci.size + np.arange(3 * obs.count).reshape(-1, 3)
        self.num_cols = self.ci.size + self.li.size
        self.clock_weight = 1 / (.006 * np.sqrt(np.diff(times) / .10))
        self.midpoint = (times[1:-1] - times[:-2]) / (times[2:] - times[:-2])
        self.velocity = velocities(centers, times)
        self.terrain_sigma = .014
        self.beam_sigma = .026

    def evaluate(self, state, terrain, linearize=True, weights=None):
        obs, beam = self.obs, self.beam
        t = Terms(self.num_cols, linearize)
        c, r, p = state.centers, state.rotations, state.points
        # The sampled row rays were rotated back to the exposure midpoint.
        # Interpolate the translation over the readout interval separately.
        camera = c[obs.camera] + self.velocity[obs.camera] * obs.delay[:, None]
        angles = r[obs.camera]
        q = np.einsum("nij,nj->ni", angles, p[obs.landmark] - camera)
        predicted = q[:, :2] / q[:, 2:3]
        repro = self.focal * (predicted - obs.xy)
        blocks = []
        if linearize:
            du = np.zeros((len(q), 2, 3))
            du[:, 0, 0] = du[:, 1, 1] = self.focal / q[:, 2]
            du[:, :, 2] = -predicted * du[:, 0, 0, None]
            point = du @ angles
            pose = np.concatenate((-point, -(du @ skew(q))), axis=2)
            blocks = [(self.ci[obs.camera], pose), (self.li[obs.landmark], point)]
        t.add(repro, 1., blocks, cutoff=1.28)

        z, distance, slope = surface_factors(terrain, p[:, :2])
        confidence = np.exp(-.5 * (distance / .103) ** 2)
        confident = distance < .22
        z = np.where(confident, z, 0.)
        slope = np.where(confident[:, None], slope, 0.)
        residual = (p[:, 2] - z)[:, None]
        slope_xyz = np.column_stack((-slope, np.ones(len(slope))))
        blocks = [(self.li, slope_xyz[:, None, :])] if linearize else []
        near_sigma = self.terrain_sigma if terrain is not None else .006
        t.add(residual, 1 / (.115 - (.115 - near_sigma) * confidence), blocks, cutoff=2.4)

        bc, br = c[beam.camera], r[beam.camera]
        bw = bc + self.velocity[beam.camera] * beam.delay[:, None]
        bw = bw + np.einsum("ni,nij->nj", beam.points, br)
        z, distance, slope = surface_factors(terrain, bw[:, :2])
        # Cap the effective leverage of the closely spaced beams.
        confidence = np.clip((.16 - distance) / .10, 0, 1)
        residual = (bw[:, 2] - z)[:, None]
        blocks = []
        if linearize:
            normal = np.column_stack((-slope, np.ones(len(slope))))[:, None, :]
            dz = normal @ br.transpose(0, 2, 1) @ skew(beam.points)
            blocks = [(self.ci[beam.camera], np.concatenate((normal, dz), axis=2))]
        t.add(residual, confidence / self.beam_sigma, blocks, cutoff=2.2)

        relative = r[1:] @ r[:-1].transpose(0, 2, 1)
        gyro_res = skew_part(relative @ self.gyro_rel.transpose(0, 2, 1))
        blocks = [(self.ci[:-1, 3:], -relative),
                  (self.ci[1:, 3:], np.broadcast_to(self.eye, relative.shape))] if linearize else []
        t.add(gyro_res, self.clock_weight, blocks, cutoff=2.25)

        ups = r[:, :, 2]
        blocks = [(self.ci[:, 3:], -skew(ups))] if linearize else []
        t.add(ups - self.up, 1 / .095, blocks, cutoff=1.8)

        # Soft gauge priors and a weak acceleration prior stabilize sections
        # where the scene offers few image or surface constraints.
        motion = r @ self.init_r.transpose(0, 2, 1)
        local_rot = Rotation.from_matrix(motion).as_rotvec()
        blocks = [(self.ci[:, 3:], np.broadcast_to(self.eye, r.shape))] if linearize else []
        t.add(local_rot, 1 / .08, blocks)
        blocks = [(self.ci[:, :3], np.broadcast_to(self.eye, r.shape))] if linearize else []
        t.add(c - self.init_c, 1 / .30, blocks)
        blocks = [(self.ci[:1, :2], np.eye(2)[None, ...])] if linearize else []
        t.add(c[:1, :2] - self.init_c[:1, :2], 180., blocks)

        fraction = self.midpoint[:, None]
        accel = c[1:-1] - c[:-2] * (1 - fraction) - c[2:] * fraction
        blocks = []
        if linearize:
            identity = np.broadcast_to(self.eye, (len(fraction), 3, 3))
            blocks = [(self.ci[:-2, :3], -(1 - fraction[:, :, None]) * identity),
                      (self.ci[1:-1, :3], identity),
                      (self.ci[2:, :3], -fraction[:, :, None] * identity)]
        t.add(accel, 1 / .022, blocks)
        return t.finish(weights)

    def fit(self, state, terrain, iterations, stage):
        damping = .0004
        for it in range(iterations):
            residual, jac, weights = self.evaluate(state, terrain)
            normal = (jac.T @ jac).tocsr()
            gradient = jac.T @ residual
            cost = np.linalg.norm(residual)
            for _ in range(7):
                trial_step = normal + sparse.diags(damping * (normal.diagonal() + .35))
                step = solve_blocks(trial_step, -gradient, self.ci.size)
                if not np.isfinite(step).all():
                    raise ValueError("The 3D adjustment produced a non-finite update.")
                step_size = np.max(np.linalg.norm(step[:self.ci.size].reshape(-1, 6), axis=1))
                if step_size > .13:
                    step *= .13 / step_size
                trial = state.updated(step)
                score = np.linalg.norm(self.evaluate(trial, terrain, False, weights))
                if score < cost:
                    state = trial
                    damping = max(damping / 2.7, 2e-7)
                    break
                damping *= 6
            photo = self.focal * reprojections(self.obs, state, self.velocity)
            med = np.median(np.linalg.norm(photo, axis=1))
            print(f"Adjustment {stage}.{it + 1}  residual {cost:.1f} → {score:.1f}  image median {med:.2f} px",
                  flush=True)
            if np.max(abs(step)) < 2e-5 or damping > 1e8:
                break
        self.velocity = velocities(state.centers, self.times)
        return state


def solve_blocks(normal, rhs, camera_columns):
    """Eliminate independent 3×3 landmark blocks with the Schur complement."""
    n = camera_columns
    p = normal[:n, :n]
    cross = normal[:n, n:]
    grid = normal[n:, n:].tobsr(blocksize=(3, 3))
    if len(grid.indices) != grid.shape[0] // 3 or not np.array_equal(grid.indices, np.arange(len(grid.indices))):
        raise ValueError("Expected independent 3×3 landmarks in the bundle system.")
    inverse = sparse.bsr_matrix((np.linalg.inv(grid.data), grid.indices, grid.indptr),
                                shape=grid.shape).tocsr()
    extra = cross @ inverse
    cam_rhs = rhs[:n] - extra @ rhs[n:]
    rotation_xy = spsolve((p - extra @ cross.T).tocsc(), cam_rhs)
    landmark = inverse @ (rhs[n:] - cross.T @ rotation_xy)
    return np.r_[rotation_xy, landmark]


def surface_factors(terrain, xy):
    if terrain is None:
        return np.zeros(len(xy)), np.zeros(len(xy)), np.zeros_like(xy)
    return terrain.sample(xy, gradients=True)


def reprojections(obs, state, velocity):
    centers = state.centers[obs.camera] + velocity[obs.camera] * obs.delay[:, None]
    q = np.einsum("nij,nj->ni", state.rotations[obs.camera], state.points[obs.landmark] - centers)
    return q[:, :2] / q[:, 2:3] - obs.xy
