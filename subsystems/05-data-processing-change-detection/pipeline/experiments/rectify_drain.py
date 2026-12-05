"""Reproject the November 28 short-run drain onto a local LiDAR surface."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import csv
import json
from pathlib import Path
import shutil

import cv2
import numpy as np
from scipy.interpolate import RegularGridInterpolator
from scipy.ndimage import gaussian_filter, gaussian_filter1d
from scipy.optimize import least_squares
from scipy.spatial import cKDTree

from export_alignment_data import (
    POSE_STEP_S, ROW_TIME_S, camera_poses, gyro_rotations, lidar_pose_table, read_jsonl,
)
from lidar_motion import decode_scans


RUN_NAME = "20261128T225114134411Z_button"
# Local metres in the product's existing XY system. The fit uses only
# the interior of the grate. The patch includes the pavement around it.
PATCH_BOUNDS = (11.18, 1.54, 12.84, 3.10)  # left, bottom, right, top
GRATE_CENTER = np.array([12.11, 2.44])
ANGLE = np.deg2rad(13.5)
GRATE_AXES = np.array([[np.cos(ANGLE), np.sin(ANGLE)], [-np.sin(ANGLE), np.cos(ANGLE)]])
IMAGE_POLYGON = np.array([[11.71, 2.14], [12.33, 2.04], [12.50, 2.73], [11.87, 2.84]])
ROW_OFFSETS = (np.arange(1232) - 615.5) * ROW_TIME_S
TRACK_PIXEL_M = .003
DISPLAY_CURVE = np.rint(255 * (np.arange(256) / 255.0) ** .70).astype(np.uint8)


@dataclass(frozen=True)
class View:
    frame_id: int
    path: Path
    time: float
    center: np.ndarray
    velocity: np.ndarray
    camera_from_local: np.ndarray
    row_rotation: np.ndarray


def smoothstep(value):
    f = np.clip(value, 0, 1)
    return f * f * (3 - 2 * f)


def registered_patch(run, epoch, times, centers, local_from_camera, gyro, extrinsic):
    pose_start, transforms = lidar_pose_table(times, centers, local_from_camera, gyro, extrinsic)
    scans = decode_scans(run / "lidar", angle_limit_deg=41)
    native = scans.beam_sensor_time_s - epoch / 1e9
    left, bottom, right, top = PATCH_BOUNDS
    # A time window around passage of the grate is enough for the local surface.
    good = scans.valid & (native >= 22.5) & (native <= 28.5) & (scans.range_m <= 8)
    sweep, ray = np.nonzero(good)
    idx = (native[sweep, ray] - pose_start) / POSE_STEP_S
    before = idx.astype(int)
    fraction = (idx - before)[:, None]
    local_ray = np.column_stack((scans.cross_m[sweep, ray], scans.down_m[sweep, ray],
                                 np.ones(len(sweep))))
    first = np.einsum("nij,nj->ni", transforms[before], local_ray)
    second = np.einsum("nij,nj->ni", transforms[before + 1], local_ray)
    points = first + (second - first) * fraction
    x, y, _ = points.T
    keep = (x >= left - .17) & (x <= right + .17) & (y >= bottom - .17) & (y <= top + .17)
    return points[keep], sweep[keep]


def fit_plane(points):
    design = np.column_stack((points[:, :2] - GRATE_CENTER, np.ones(len(points))))
    z = points[:, 2]
    beta = least_squares(lambda beta: design @ beta - z, [0, .12, -.05],
                         loss="soft_l1", f_scale=.008).x
    # Through-slot returns lie below the dense band from the metal top.
    for _ in range(4):
        residual = z - design @ beta
        top = (residual >= -.014) & (residual <= .019)
        beta = np.linalg.lstsq(design[top], z[top], rcond=None)[0]
    return beta


def patch_surface(points, sweeps, x, y):
    cross = (points[:, :2] - GRATE_CENTER) @ GRATE_AXES
    interior = (np.abs(cross[:, 0]) < .238) & (np.abs(cross[:, 1]) < .290)
    top_candidates = interior & (np.abs(points[:, 2]) < .140)
    samples = points[top_candidates]
    holdout = sweeps[top_candidates] % 4 == 0
    provisional = fit_plane(samples[~holdout])
    checked = samples[holdout]
    train_z = (checked[:, :2] - GRATE_CENTER) @ provisional[:2] + provisional[2]
    tested = (checked[:, 2] - train_z >= -.014) & (checked[:, 2] - train_z <= .019)
    fit = fit_plane(samples)

    xlo, ylo, xhi, yhi = PATCH_BOUNDS
    gx = np.arange(xlo - .025, xhi + .026, .014)
    gy = np.arange(ylo - .025, yhi + .026, .014)
    xy = np.stack(np.meshgrid(gx, gy), axis=-1)
    # Outside the plate, estimate the upper road surface from neighboring
    # returns and smooth in metric space before sampling the mosaic grid.
    road = points[(points[:, 2] >= -.150) & (points[:, 2] <= .130)]
    distance, neighbor = cKDTree(road[:, :2]).query(xy, k=56, workers=4)
    z = road[neighbor, 2]
    center_z = np.quantile(z, .65, axis=2, keepdims=True)
    weight = np.exp(-.5 * (distance / .038) ** 2 - .5 * ((z - center_z) / .022) ** 2)
    pavement = gaussian_filter(np.sum(weight * z, axis=2) / weight.sum(axis=2), 1.45)
    road_z = RegularGridInterpolator((gy, gx), pavement)(np.stack((y, x), axis=-1))

    dx, dy = x - GRATE_CENTER[0], y - GRATE_CENTER[1]
    u = dx * GRATE_AXES[0, 0] + dy * GRATE_AXES[1, 0]
    v = dx * GRATE_AXES[0, 1] + dy * GRATE_AXES[1, 1]
    plate = smoothstep((.465 - np.abs(u)) / .095) * smoothstep((.465 - np.abs(v)) / .083)
    grate_z = dx * fit[0] + dy * fit[1] + fit[2]
    terrain = plate * grate_z + (1 - plate) * road_z
    info = {
        "registered_roi_returns": len(points),
        "top_surface_candidates": len(samples),
        "withheld_top_surface_inliers": int(tested.sum()),
        "withheld_top_surface_median_residual_mm": float(
            np.median(np.abs(checked[tested, 2] - train_z[tested])) * 1000
        ),
        "plane_z_m_at_center": float(fit[2]),
        "plane_slope_dz_dx_dz_dy": fit[:2].tolist(),
        "absolute_tilt_deg": float(np.rad2deg(np.arctan(np.linalg.norm(fit[:2])))),
        "plane_xy_center_m": GRATE_CENTER.tolist(),
        "plane_delta_z_per_0p7_m_cross_track_mm": float(fit[1] * .7 * 1000),
    }
    return fit, terrain.astype(np.float32), plate.astype(np.float32), info


def calibrated_views(run, product, model, times, centers, local_from_camera, gyro):
    records = {int(row["frame_index"]): run / row["image"] for row in read_jsonl(run / "camera" / "frames.jsonl")}
    with (product / "trajectory.csv").open(newline="") as stream:
        ids = [int(row["frame_index"]) for row in csv.DictReader(stream)]
    k = np.array(model["camera_intrinsics"]["camera_matrix_px"], dtype=float)
    k[:2] *= .5
    k[:2, 2] -= .25  # retain the original pixel-center convention after binning
    distortion = np.asarray(model["camera_intrinsics"]["distortion_k1_k2_p1_p2_k3"])
    matrices = local_from_camera.inv().as_matrix()
    velocity = np.column_stack((gaussian_filter1d(np.gradient(centers[:, :2], times, axis=0),
                                                .65, axis=0), np.zeros(len(centers))))
    views = {}
    for i in np.flatnonzero((times >= 22.75) & (times <= 29.15)):
        row_rotation = (gyro(times[i] + ROW_OFFSETS).inv() * gyro(times[i])).as_rotvec()
        views[i] = View(ids[i], records[ids[i]], times[i], centers[i], velocity[i], matrices[i],
                        row_rotation.astype(np.float32))
    return views, k, distortion


def project(view, x, y, z, k, distortion, offset=(0, 0, 0)):
    xw = x - view.center[0] - offset[0]
    yw = y - view.center[1] - offset[1]
    zw = z - view.center[2] - offset[2]
    m = view.camera_from_local
    cx, cy, cz = (row[0] * xw + row[1] * yw + row[2] * zw for row in m)
    vx, vy, vz = m @ view.velocity
    k1, k2, p1, p2, k3 = distortion

    def distorted(a, b, c):
        u, v = a / c, b / c
        r = u * u + v * v
        radial = 1 + r * (k1 + r * (k2 + r * k3))
        du = u * radial + 2 * p1 * u * v + p2 * (r + 2 * u * u)
        dv = v * radial + p1 * (r + 2 * v * v) + 2 * p2 * u * v
        return ((k[0, 0] * du + k[0, 2]).astype(np.float32),
                (k[1, 1] * dv + k[1, 2]).astype(np.float32))

    px, py = distorted(cx, cy, cz)
    for _ in range(2):
        index = np.clip(np.rint(py), 0, 1231).astype(np.int16)
        dt = ROW_OFFSETS[index].astype(np.float32)
        a, b, c = cx - vx * dt, cy - vy * dt, cz - vz * dt
        rx, ry, rz = np.moveaxis(view.row_rotation[index], -1, 0)
        da, db, dc = ry * c - rz * b, rz * a - rx * c, rx * b - ry * a
        px, py = distorted(a + da + .5 * (ry * dc - rz * db),
                           b + db + .5 * (rz * da - rx * dc),
                           c + dc + .5 * (rx * db - ry * da))
    return px, py


def source_weight(k):
    # Same border and mast/operator mask as the initial mosaic, for the
    # middle segment of this pass where the drain is visible.
    shape = (1232, 1640)
    mask = np.full(shape, 255, np.uint8)
    carrier = np.array([
        [.447, 0], [.554, 0], [.559, .118], [.616, .195], [.653, .266], [.662, .472],
        [.648, .55], [.599, .65], [.565, .727], [.549, .788], [.517, .818], [.444, .819],
        [.413, .782], [.39, .718], [.356, .636], [.308, .567], [.296, .427], [.311, .358],
        [.346, .264], [.371, .177], [.434, .093],
    ])
    cv2.fillPoly(mask, [np.rint(carrier * [shape[1], shape[0]]).astype(np.int32)], 0)
    mask[:13] = mask[-13:] = 0
    mask[:, :13] = mask[:, -13:] = 0
    distance = cv2.distanceTransform(mask, cv2.DIST_L2, 3)
    y, x = np.ogrid[:shape[0], :shape[1]]
    radius = ((x - k[0, 2]) / (.53 * shape[1])) ** 2 + ((y - k[1, 2]) / (.57 * shape[0])) ** 2
    return (np.clip((distance - 3) / 110, 0, 1) ** 1.6 * np.exp(-1.36 * radius)).astype(np.float32)


def optical_links(views, k, distortion):
    x0, y0 = 11.38, 2.93
    pixel_size = TRACK_PIXEL_M
    x, y = np.meshgrid(x0 + np.arange(420, dtype=np.float32) * pixel_size,
                       y0 - np.arange(354, dtype=np.float32) * pixel_size)
    region = np.zeros(x.shape, np.uint8)
    polygon = np.rint((IMAGE_POLYGON - [x0, y0]) / [pixel_size, -pixel_size]).astype(np.int32)
    cv2.fillConvexPoly(region, polygon, 255)
    region = cv2.erode(region, np.ones((15, 15), np.uint8))
    images = {}
    quality = {}
    for i, view in views.items():
        px, py = project(view, x, y, 0, k, distortion)
        image = cv2.imread(str(view.path), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise ValueError(f"Cannot read frame {view.path}")
        flat = DISPLAY_CURVE[cv2.remap(image, px, py, cv2.INTER_LINEAR)]
        valid = (px > 13) & (px < 1627) & (py > 13) & (py < 1219)
        valid = cv2.erode(valid.astype(np.uint8), np.ones((25, 25), np.uint8)) != 0
        mask = valid & (region != 0)
        corners = cv2.goodFeaturesToTrack(flat, 250, .014, 7, mask=mask.astype(np.uint8), blockSize=5)
        if corners is None or len(corners) < 11:
            continue
        detail = cv2.magnitude(cv2.Sobel(flat, cv2.CV_32F, 1, 0), cv2.Sobel(flat, cv2.CV_32F, 0, 1))
        quality[i] = (mask.sum() / np.count_nonzero(region)) ** 1.4 * np.percentile(detail[mask], 93)
        images[i] = flat, valid, py, corners

    settings = dict(winSize=(27, 27), maxLevel=2,
                    criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 35, .004))
    links = []
    for i, (a, _, row_a, corners) in images.items():
        for lag in (1, 2, 4, 6, 9, 13, 17):
            j = i + lag
            if j not in images:
                continue
            b, valid_b, row_b, _ = images[j]
            ix, iy = np.rint(corners[:, 0]).astype(int).T
            start = corners[valid_b[iy, ix]]
            if len(start) < 12:
                continue
            end, forward, error = cv2.calcOpticalFlowPyrLK(a, b, start, None, **settings)
            if end is None:
                continue
            returned, backward, _ = cv2.calcOpticalFlowPyrLK(b, a, end, None, **settings)
            if returned is None:
                continue
            ix, iy = np.rint(end[:, 0]).astype(int).T
            inside = (ix >= 0) & (ix < x.shape[1]) & (iy >= 0) & (iy < x.shape[0])
            good = ((forward[:, 0] != 0) & (backward[:, 0] != 0) & (error[:, 0] < 8)
                    & (np.linalg.norm((start - returned)[:, 0], axis=1) < .4)
                    & (np.linalg.norm((start - end)[:, 0], axis=1) < 17) & inside)
            good[inside] &= valid_b[iy[inside], ix[inside]]
            if good.sum() < 8:
                continue
            links.append((i, j, rays(views[i], start[good, 0], row_a, x0, y0, pixel_size),
                          rays(views[j], end[good, 0], row_b, x0, y0, pixel_size)))
    return links, quality


def rays(view, pixels, row_map, x0, y0, gsd):
    row = cv2.remap(row_map, pixels[:, :1].copy(), pixels[:, 1:].copy(), cv2.INTER_LINEAR)[:, 0]
    center = view.center + (row - 615.5)[:, None] * ROW_TIME_S * view.velocity
    target = np.column_stack((x0 + gsd * pixels[:, 0], y0 - gsd * pixels[:, 1], np.zeros(len(row))))
    return center, target - center


def intersect(observation, plane):
    center, rays_to_flat = observation
    depth = ((center[:, :2] - GRATE_CENTER) @ plane[:2] + plane[2] - center[:, 2])
    direction_z = rays_to_flat[:, 2] - rays_to_flat[:, :2] @ plane[:2]
    return center[:, :2] + (depth / direction_z)[:, None] * rays_to_flat[:, :2]


def refine_registration(links, quality, plane):
    nodes = sorted({i for a, b, _, _ in links for i in (a, b)})
    index = {i: j for j, i in enumerate(nodes)}
    reference = max(nodes, key=quality.__getitem__)
    n = len(nodes)
    design = np.zeros((len(links), n))
    residuals = []
    rhs = []
    train = []
    for k, (i, j, a, b) in enumerate(links):
        design[k, index[i]], design[k, index[j]] = -1, 1
        flat = intersect(b, np.zeros(3)) - intersect(a, np.zeros(3))
        tilted = intersect(b, plane) - intersect(a, plane)
        residuals.append((flat, tilted))
        if j - i >= 13:
            continue  # reserve the longer baselines as a separate check
        median = np.median(tilted, axis=0)
        error = np.linalg.norm(tilted - median, axis=1)
        near = error < .010
        target = np.median(tilted[near], axis=0) if near.sum() > 5 else median
        sigma = max(.0025, 1.5 * np.median(error)) / np.sqrt(min(len(error), 45) / 12)
        rhs.append(-target / sigma)
        train.append(design[k] / sigma)
    train, rhs = np.array(train), np.array(rhs)
    anchor = np.eye(n) / .022
    anchor[index[reference]] *= 15
    smooth = np.diff(np.eye(n), n=2, axis=0) / .012

    def objective(delta):
        delta = delta.reshape(n, 2)
        return np.concatenate(((train @ delta - rhs).ravel(), (anchor @ delta).ravel(),
                               (smooth @ delta).ravel()))

    shifts = least_squares(objective, np.zeros(2 * n), loss="soft_l1", f_scale=1.75,
                           bounds=(-.065, .065)).x.reshape(n, 2)
    checked = []
    for (i, j, _, _), (flat, tilted), delta in zip(links, residuals, design @ shifts):
        if j - i >= 13:
            checked.append(np.column_stack([np.linalg.norm(d, axis=1)
                                            for d in (flat, tilted, tilted + delta)]))
    error = np.concatenate(checked, axis=0)
    stats = {
        "withheld_correspondences": len(error),
        "withheld_image_pairs": len(checked),
        "flat_registration_error_mm_p50_p90_p95": (np.quantile(error[:, 0], [.5, .9, .95]) * 1000).tolist(),
        "lidar_only_error_mm_p50_p90_p95": (np.quantile(error[:, 1], [.5, .9, .95]) * 1000).tolist(),
        "corrected_registration_error_mm_p50_p90_p95": (np.quantile(error[:, 2], [.5, .9, .95]) * 1000).tolist(),
        "maximum_local_image_shift_mm": float(np.linalg.norm(shifts, axis=1).max() * 1000),
    }
    return {i: delta for i, delta in zip(nodes, shifts)}, reference, stats


def render_patch(views, shifts, reference, x, y, terrain, plate, plane, k, distortion):
    source = source_weight(k)
    color = np.zeros((*x.shape, 3), np.float32)
    weight = np.zeros(x.shape, np.float32)
    coverage = np.zeros(x.shape, np.uint8)
    clock = views[reference].time
    for i, delta in shifts.items():
        # Translate along the fitted plane so the texture adjustment changes
        # the local XY alignment while preserving the LiDAR slope.
        offset = (delta[0] * plate, delta[1] * plate, (delta @ plane[:2]) * plate)
        px, py = project(views[i], x, y, terrain, k, distortion, offset)
        w = cv2.remap(source, px, py, cv2.INTER_LINEAR)
        use = w > 1e-4
        if not use.any():
            continue
        image = cv2.imread(str(views[i].path), cv2.IMREAD_COLOR)
        sampled = cv2.remap(image, px, py, cv2.INTER_LINEAR)
        relative = (views[i].time - clock) / .42
        w *= use * (1 + 9 * np.exp(-.5 * relative ** 2) * plate)
        color += sampled * w[:, :, None]
        weight += w
        coverage += use
    valid = weight > 1e-4
    bgr = np.zeros_like(color, dtype=np.uint8)
    bgr[valid] = DISPLAY_CURVE[np.clip(color[valid] / weight[valid, None] + .5, 0, 255).astype(np.uint8)]
    return bgr, weight, coverage


def composite(base, bgr, weight, coverage, x, y, plate):
    left, bottom, right, top = PATCH_BOUNDS
    edges = np.minimum(x - left, right - x)
    ends = np.minimum(y - bottom, top - y)
    feather = smoothstep(edges / .235) * smoothstep(ends / .19)
    usable = weight > 1e-4
    mix = feather * usable
    out = base.copy()
    old = base[:, :, 3] > 0
    both = old & usable
    blend = mix[both, None]
    out[both, :3] = np.rint(base[both, :3] * (1 - blend) + bgr[both] * blend).astype(np.uint8)
    # Extend the photographed footprint at the grate only where at least two
    # source images cover a new pixel well inside the corrected window.
    added = ~old & (feather > .97) & (plate > .74) & (coverage >= 2)
    out[added, :3] = bgr[added]
    out[added, 3] = 255
    return out


def write_image(path, image, options):
    temporary = path.with_name(f".{path.stem}.pending{path.suffix}")
    if not cv2.imwrite(str(temporary), image, options):
        raise OSError(f"Could not write {temporary}")
    temporary.replace(path)


def preview(png):
    small = cv2.resize(png, (2800, round(png.shape[0] * 2800 / png.shape[1])), interpolation=cv2.INTER_AREA)
    alpha = small[:, :, 3:4].astype(np.float32) / 255
    return np.rint(small[:, :, :3] * alpha + 23 * (1 - alpha)).astype(np.uint8)


def comparison(before, after, x, y):
    # A close crop with equal bounds shows the differences at the same scale.
    region = (x[0] >= 11.40) & (x[0] <= 12.64)
    rows = (y[:, 0] >= 1.90) & (y[:, 0] <= 2.96)
    tiles = []
    for title, patch in (("Flat reference", before), ("LiDAR surface + image alignment", after)):
        view = patch[rows][:, region]
        bg = np.where(view[:, :, 3:4] > 0, view[:, :, :3], np.uint8(23))
        tile = cv2.copyMakeBorder(bg, 34, 0, 0, 0, cv2.BORDER_CONSTANT, value=(23, 23, 23))
        cv2.putText(tile, title, (10, 22), cv2.FONT_HERSHEY_SIMPLEX, .55, (236, 236, 236), 1, cv2.LINE_AA)
        tiles.append(tile)
    return np.hstack(tiles)


def rectify(run, calibration, product):
    if run.name != RUN_NAME:
        raise ValueError("The drain coordinates in this replay belong to the named short run.")
    cv2.setNumThreads(3)
    original = product / "orthomosaic-flat.png"
    corrected = product / "orthomosaic.png"
    baseline = original if original.is_file() else corrected
    base = cv2.imread(str(baseline), cv2.IMREAD_UNCHANGED)
    metrics_file = product / "metrics.json"
    metrics = json.loads(metrics_file.read_text())
    raster = metrics["raster"]
    width, height = raster["raster_size_px"]
    if base is None or base.shape != (height, width, 4):
        raise ValueError(f"Expected an RGBA raster matching the product dimensions at {baseline}")
    left, _, _, top = raster["local_bounds_edges_m"]
    pixel = raster["pixel_size_m"]
    xlo, ylo, xhi, yhi = PATCH_BOUNDS
    first_col, end_col = np.rint((np.array([xlo, xhi]) - left) / pixel).astype(int)
    first_row, end_row = np.rint((top - np.array([yhi, ylo])) / pixel).astype(int)
    x, y = np.meshgrid((left + (np.arange(first_col, end_col) + .5) * pixel).astype(np.float32),
                       (top - (np.arange(first_row, end_row) + .5) * pixel).astype(np.float32))
    old = base[first_row:end_row, first_col:end_col].copy()

    epoch, times, centers, local_from_camera = camera_poses(run, product / "trajectory.csv")
    model = json.loads(calibration.read_text())
    extrinsic = np.asarray(model["T_camera_from_lidar_4x4_m"])
    gyro = gyro_rotations(run, epoch, extrinsic[:3, :3], imu_lag_s=metrics["clock"]["imu_lag_s"])
    cloud, sweeps = registered_patch(run, epoch, times, centers, local_from_camera, gyro, extrinsic)
    plane, terrain, plate, surface_fit = patch_surface(cloud, sweeps, x, y)
    views, k, distortion = calibrated_views(run, product, model, times, centers, local_from_camera, gyro)
    links, quality = optical_links(views, k, distortion)
    if not any(j - i >= 13 for i, j, _, _ in links):
        raise ValueError("The drain views lack the longer-baseline optical links needed for comparison.")
    shifts, reference, validation = refine_registration(links, quality, plane)
    print(f"LiDAR plane slope: {surface_fit['absolute_tilt_deg']:.2f} degrees", flush=True)
    print(json.dumps(validation, indent=2), flush=True)
    bgr, weight, coverage = render_patch(views, shifts, reference, x, y, terrain, plate, plane, k, distortion)
    patch = composite(old, bgr, weight, coverage, x, y, plate)

    old_area = int(np.count_nonzero(base[:, :, 3]))
    base[first_row:end_row, first_col:end_col] = patch
    area = int(np.count_nonzero(base[:, :, 3]))
    metrics["drain_rectification"] = {
        "method": "Registered LiDAR top plane, surrounding LiDAR surface, and locally aligned camera texture",
        "patch_bounds_xy_m": [float(left + first_col * pixel), float(top - end_row * pixel),
                              float(left + end_col * pixel), float(top - first_row * pixel)],
        "plane": surface_fit,
        "image_validation": validation,
        "texture_frames": len(shifts),
        "texture_frame_reference_id": views[reference].frame_id,
        "added_observed_pixels": area - old_area,
    }
    raster["observed_area_m2"] = area * pixel * pixel
    metrics["qa"]["covered_pixels"] = area

    if not original.exists():
        backup = original.with_name(".orthomosaic-flat.pending.png")
        shutil.copyfile(corrected, backup)
        backup.replace(original)
    write_image(product / "drain-comparison.jpg", comparison(old, patch, x, y), [cv2.IMWRITE_JPEG_QUALITY, 97])
    write_image(product / "orthomosaic-preview.jpg", preview(base), [cv2.IMWRITE_JPEG_QUALITY, 95])
    write_image(corrected, base, [cv2.IMWRITE_PNG_COMPRESSION, 5])
    report = metrics_file.with_name(".metrics.pending.json")
    report.write_text(json.dumps(metrics, indent=2) + "\n")
    report.replace(metrics_file)
    print(f"Updated {corrected} from {len(shifts)} views. Added {area - old_area:,} observed pixels.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("calibration", type=Path)
    parser.add_argument("product", type=Path)
    args = parser.parse_args()
    rectify(args.run, args.calibration, args.product)
