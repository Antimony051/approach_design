"""Replay a binned IMX219 / picoScan recording into a terrain mosaic and detection tiles."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
import resource
import shutil
from tempfile import TemporaryDirectory
import time

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter
from scipy.spatial.transform import Rotation

from alignment.clocks import measure_imu_lag, resolve_imu_lag
from alignment.common import Calibration, PoseTrack, Trajectory
from alignment.registration import ground_returns, measure_registration
from capture_health import capture_health
from export_alignment_data import export, gyro_rotations
from lidar_motion import decode_scans
from mosaic_camera import camera_mask, resized_intrinsics, velocities
from provenance import software
from terrain_bundle import Bundle, Rig, initial_landmarks, intersect_surface, ray_origins, reprojections
from terrain_inputs import (
    attitude_prior, bootstrap, camera_gravity, camera_recording, clearance_and_slope, survey_prefix,
)
from terrain_raster import detector_tiles, preview, render, write_raster
from terrain_quality import heldout_series, incidence_curve, normalize_intensity, scan_motion, sweep_ground
from terrain_surface import Terrain, build_surface, read_returns, select_beams, terrain_bounds
from terrain_tracks import track_sequence


# Normalized obstruction for the downward handheld mounting profile.
OPERATOR = [
    [.425, 0], [.567, 0], [.570, .122], [.636, .190], [.675, .285], [.683, .480],
    [.654, .563], [.611, .655], [.570, .750], [.563, .805], [.530, .839],
    [.425, .848], [.397, .785], [.373, .718], [.330, .649], [.270, .587],
    [.269, .394], [.297, .337], [.331, .258], [.361, .162], [.421, .084],
]


def photo_masks(size, profile):
    if profile == "handheld":
        solver = camera_mask(size, [[.24, 0], [.71, 0], [.71, .83], [.24, .83]])
        mosaic = camera_mask(size, OPERATOR)
        edge = round(.107 * size[0])
        solver[:, :edge] = 0
        mosaic[:, :edge] = 0
        return solver, mosaic
    mask = camera_mask(size, [])
    return mask, mask


def load_calibration(run, calibration):
    config = json.loads((run / "camera" / "configuration.json").read_text())
    model = json.loads(calibration.read_text())
    size = tuple(config["applied_configuration"]["main"]["size"])
    orientation = config["applied_configuration"].get("transform", "")
    if size != (1640, 1232) or config["camera_info"]["Model"] != "imx219" or "'identity'" not in orientation:
        raise ValueError("This replay profile expects the full-field 1640×1232 IMX219 with identity orientation.")
    k = np.asarray(model["camera_intrinsics"]["camera_matrix_px"])
    distortion = np.asarray(model["camera_intrinsics"]["distortion_k1_k2_p1_p2_k3"])
    rig_imu_lag = float(model.get("timing", {}).get("imu_lag_s", 0.0))
    return (size, resized_intrinsics(k, (3280, 2464), size), distortion,
            np.asarray(model["T_camera_from_lidar_4x4_m"]), rig_imu_lag)


def deltas(test, state, times, terrain):
    origins, rays = ray_origins(test, state.centers, state.rotations, velocities(state.centers, times))
    return intersect_surface(origins, rays, terrain)


def validate(test, rec, flat, final, terrain, xyz, returns, foreground_risk):
    a = deltas(test, flat, rec.times, None)
    b = deltas(test, final, rec.times, None)
    c = deltas(test, final, rec.times, terrain)
    cuts = np.r_[0, np.flatnonzero(np.diff(test.landmark)) + 1, len(test.landmark)]
    first, last = cuts[:-1], cuts[1:] - 1
    end_to_end = [(projected[last] - projected[first]) for projected in (a, b, c)]
    distances = np.stack([np.linalg.norm(e, axis=1) for e in end_to_end], axis=1)
    z, distance, slope = terrain.sample(.5 * (c[first] + c[last]), gradients=True)
    gradient = np.linalg.norm(slope, axis=1)
    length = rec.times[test.camera[last]] - rec.times[test.camera[first]]
    used = (length >= .65) & (distance < .11)
    names = ["flat_solution", "refined_poses_on_flat", "refined_poses_on_terrain"]
    cases = {
        "all_with_surface_support": used,
        "low_relief": used & (abs(z) < .018) & (gradient < .055),
        "relief_or_grade": used & ((abs(z) >= .035) | (gradient > .115)),
    }
    groups = {}
    for name, mask in cases.items():
        entry = {"tracks": int(mask.sum())}
        if mask.any():
            stats = 1000 * np.quantile(distances[mask], [.50, .90, .95], axis=0).T
            entry.update({f"{key}_mm_p50_p90_p95": p.tolist() for key, p in zip(names, stats)})
        groups[name] = entry
    groups["lidar_sweeps_withheld"] = validate_lidar(terrain, xyz, returns, foreground_risk)
    return groups


def withheld_heights(terrain, xyz, returns, foreground_risk):
    check = returns.validation & returns.candidate & ~foreground_risk & np.isfinite(xyz).all(axis=1)
    valid = xyz[check]
    z, distance = terrain.sample(valid[:, :2])
    supported = distance < .10
    return returns.time[check][supported], (valid[supported, 2] - z[supported]) * 1000, np.unique(returns.sweep[check]).size


def validate_lidar(terrain, xyz, returns, foreground_risk):
    _, errors, sweeps = withheld_heights(terrain, xyz, returns, foreground_risk)
    return {
        "count": int(sweeps), "checked_points": len(errors),
        "height_disagreement_mm_p50_p90_p95": np.quantile(abs(errors), [.5, .9, .95]).tolist() if len(errors) else [],
    }


def visual_quality(observations, state, speed, focal):
    residuals = focal * np.linalg.norm(reprojections(observations, state, speed), axis=1)
    ordering = np.argsort(observations.camera, kind="stable")
    cameras = observations.camera[ordering]
    boundaries = np.r_[0, np.flatnonzero(np.diff(cameras)) + 1, len(cameras)]
    quality = [[0, None] for _ in state.centers]
    for start, stop in zip(boundaries[:-1], boundaries[1:]):
        if start < stop:
            station = residuals[ordering[start:stop]]
            station = station[np.isfinite(station)]
            quality[int(cameras[start])] = [int(stop-start), float(np.median(station)) if len(station) else None]
    return quality


def checkpoint_quality(rec, state, terrain, k, distortion, gyro, size, profile):
    """Re-measure visual support on checkpoint poses saved before quality was exported."""
    mask, _ = photo_masks(size, profile)
    tracks, focal = track_sequence(rec.paths, rec.times, state.centers, state.rotations, k, distortion,
                                   gyro, size, mask)
    speed = velocities(state.centers, rec.times)
    landmarks, usable = initial_landmarks(tracks, state.centers, state.rotations, speed, terrain)
    chosen = usable & (np.random.default_rng(1411).random(tracks.count) >= .19)
    return visual_quality(tracks.subset_tracks(chosen), Rig(state.centers, state.rotations, landmarks[chosen]),
                          speed, focal * size[0] / min(size[0], 960))


def save_trajectory(path, rec, state, terrain, frames, quality, bridges):
    q = Rotation.from_matrix(state.rotations).as_quat()
    surface_z, distance = terrain.sample(state.centers[:, :2])
    clearance = np.where(distance < .20, state.centers[:, 2] - surface_z, np.nan)
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["frame_index", "sensor_timestamp_ns", "camera_elapsed_s", "x_m", "y_m",
                         "z_m", "height_above_plane_m", "clearance_above_lidar_surface_m",
                         *[f"q_camera_from_local_{axis}" for axis in "wxyz"],
                         "estimated_exposure_midpoint_realtime_ns", "used_in_mosaic", "trained_tracks",
                         "median_reprojection_error_px", "motion_prior_bridge"])
        rendered = set(frames)
        covered = {int(frame) for link in bridges for frame in rec.frame_ids
                   if link["from_frame"] <= frame <= link["to_frame"]}
        for i, (time, stamp, p, r) in enumerate(zip(rec.times, rec.stamps, state.centers, q)):
            c = f"{clearance[i]:.6f}" if np.isfinite(clearance[i]) else ""
            writer.writerow([int(rec.frame_ids[i]), int(stamp), f"{time - rec.times[0]:.7f}",
                             *[f"{v:.7f}" for v in p], f"{p[2]:.7f}", c,
                             *[f"{v:.11f}" for v in r[[3, 0, 1, 2]]],
                             rec.epoch_ns + round(time * 1e9), int(i in rendered), quality[i][0],
                             "" if quality[i][1] is None else f"{quality[i][1]:.5f}",
                             int(rec.frame_ids[i] in covered)])


def relief_focus(terrain, raster, mosaic):
    height = terrain.elevation
    spread = np.abs(height - gaussian_filter(height, .45 / terrain.step))
    score = gaussian_filter(spread * (terrain.distance < .065), .18 / terrain.step)
    x = terrain.x0 + np.arange(height.shape[1]) * terrain.step
    y = terrain.y0 + np.arange(height.shape[0]) * terrain.step
    ix = np.floor((x - raster.left) / raster.step).astype(int)
    iy = np.floor((raster.top - y) / raster.step).astype(int)
    photographed = mosaic.at(iy[:, None], ix[None, :])[..., 3] > 0
    score *= photographed
    y, x = np.unravel_index(np.argmax(score), score.shape)
    return [round(float(terrain.x0 + x * terrain.step), 3), round(float(terrain.y0 + y * terrain.step), 3)]


def processing_notes(path, report):
    m = report["raster"]
    xyz = report["trajectory"]
    v = report["validation"]["relief_or_grade"]
    metric = ""
    if v["tracks"]:
        metric = (f"Across {v['tracks']} held-out relief or grade tracks, median endpoint disagreement was "
                  f"{v['flat_solution_mm_p50_p90_p95'][0]:.1f} mm with the flat solution and "
                  f"{v['refined_poses_on_terrain_mm_p50_p90_p95'][0]:.1f} mm with the terrain solution.")
    text = f"""# PaveWatch terrain orthomosaic

Run `{m['run']}` · {m['mosaic_frames']} texture frames · {m['pixel_size_m'] * 1000:g} mm RGB grid

Drag to orbit, Shift-drag or right-drag to pan, and scroll to zoom. **Relief hotspot** jumps to a location selected from the elevation field. Use **Mosaic surface** to compare the terrain warp with a flat warp of the same refined camera poses. **Camera path** in an oblique view shows the estimated camera height above the local datum. The point overlay uses the refined rigid pose at each beam timestamp. [Alignment viewer](alignment-viewer.html) · [All captures](../../viewer/survey-viewer.html)

## Camera and surface

The automatic replay produced XYZ and camera orientation at {xyz['frames']} exposure midpoints. It used rotational and acceleration observations from the IMU, forward–backward Lucas–Kanade tracks, and registered LiDAR return heights. A flat fit initialized 3D bundle adjustment. The adjustment freed the camera centers and 3D landmark positions while the LiDAR surface was regenerated between passes. The local XYZ frame is in metres. Camera Z is height relative to the reconstruction datum. Clearance above the fitted surface is a separate CSV field.

The handheld profile includes a fixed operator mask for this rig and a sustained terminal lowering check. It applies those rules across captures. This recording retained {xyz['frames']} of {xyz['saved_camera_frames']} images. LiDAR scans use their native acquisition clock. IMU stamps are shifted by the lag measured from image rotation against the gyro, recorded under `clock` in the metrics. Relative geometry and camera altitude still need independent surveyed checks.

{metric} Both checks use observations from this recording. One in five LiDAR sweeps and a deterministic subset of full visual tracks were reserved from 3D adjustment. The flat bootstrap used overlapping imagery from the same pass. [Pose CSV](trajectory.csv) · [Fit and coverage metrics](metrics.json)

[Terrain mosaic index](mosaic/index.json) · [Terrain preview](orthomosaic-preview.png) · [Elevation grid](terrain.npz)

## Detector input contract

[The tile index](tiles/index.jsonl) contains {report['tiles']} image and LiDAR pairs. Each row identifies a fixed-size RGBA PNG and an NPZ on the same local grid. PNG alpha gives usable image coverage. Pixel-center coordinates in the NPZ match the JPEG-derived mosaic convention. To map a detector pixel back to local metres, add half a pixel to the column and row, multiply by pixel size, then add X and subtract Y from the tile's upper-left corner.

| NPZ array | Contents |
| --- | --- |
| `points_xyz_m` | Individual registered first returns in local XYZ. |
| `point_pixels_xy` | Fractional column and row of each return in the matching PNG. |
| `intensity`, `sweep_index`, `acquisition_time_s` | Original return intensity, scan index, and time relative to the mapped camera time origin. |
| `surface_candidate` | First return passes the broad sweep-local pavement gate. Raw values are retained in both cases. |
| `support` | 2 means a supported LiDAR elevation-grid cell, 1 means a short interpolation, and 0 means there is no supported LiDAR surface. The flag is sampled on the image grid for convenience. |

For a detector, spatially join its predicted mask or box to the tile's original LiDAR points and test measured geometry using the support and sweep IDs. Treat missing or coarse LiDAR support as unknown. A narrow image crack can be smaller than the LiDAR sampling footprint. The tile exports keep raw return elevations available for a local surface-baseline test around a suspected pothole. The support flags describe sampling. Use a separate cross-sensor alignment check to establish which detection sizes the registration can support.

Replay entry point is [terrain_mosaic.py](../../terrain_mosaic.py). See its CLI help for the named rig profile, image grid, and tile options.
"""
    path.write_text(text)


def solve_trajectory(run, rec, recording, lidar_t, clearance, lean, size,
                     k, distortion, extrinsic, gyro, imu_lag, profile, trimmed, returns, beams, foreground_risk):
    up = camera_gravity(run, rec, extrinsic, imu_lag)
    h, tilt = attitude_prior(rec, lidar_t, clearance, lean, extrinsic, up)
    fit_mask, _ = photo_masks(size, profile)
    print(f"Survey interval contains {len(rec.times)} of {len(recording.times)} camera frames", flush=True)
    c, r, links, bridges = bootstrap(rec, k, distortion, gyro, size, fit_mask, h, tilt)
    print(f"Initialized camera motion with {links:,} flow relations and {len(bridges)} motion-prior links", flush=True)
    obs, focal = track_sequence(rec.paths, rec.times, c, r, k, distortion, gyro, size, fit_mask)

    def registered(state):
        return returns.register(rec.times, state.centers, state.rotations, gyro, extrinsic)

    eligible = returns.candidate & ~returns.validation & ~foreground_risk
    p0 = returns.register(rec.times, c, r, gyro, extrinsic)
    terrain = build_surface(p0, eligible)
    points, sound = initial_landmarks(obs, c, r, velocities(c, rec.times), terrain)
    del p0
    withheld = np.random.default_rng(1411).random(obs.count) < .19
    train = sound & ~withheld
    checked = obs.subset_tracks(sound & withheld)
    if train.sum() < 150 or checked.count < 25:
        raise ValueError("The recording does not support both fitting and validating 3D motion.")
    bundle = Bundle(obs.subset_tracks(train), beams, rec.times, c, r, gyro, up, focal)
    print(f"3D refinement uses {train.sum():,} tracks and {len(beams.camera):,} beam factors", flush=True)

    flat = bundle.fit(Rig(c, r, points[train]), None, 7, "flat")
    state = flat
    xyz = registered(state)
    terrain = build_surface(xyz, eligible)
    bounds = terrain_bounds(terrain)
    bundle.terrain_sigma = .0068
    for stage, iterations in enumerate((6, 5), 1):
        state = bundle.fit(state, terrain, iterations, str(stage))
        xyz = registered(state)
        terrain = build_surface(xyz, eligible, terrain.step, bounds)
    # Finish against the same surface used for image projection. Tighten the
    # scan factors here to bound movement of the cloud relative to that grid.
    bundle.beam_sigma = .011
    state = bundle.fit(state, terrain, 5 if len(rec.times) > 1600 else 7, "surface")
    xyz = registered(state)
    checks = validate(checked, rec, flat, state, terrain, xyz, returns, foreground_risk)
    print(json.dumps(checks, indent=2), flush=True)

    trajectory = {
            "frames": len(rec.times), "saved_camera_frames": len(recording.times), "terminal_frames_trimmed": trimmed,
            "bootstrap_flow_relations": links, "trained_landmarks": int(train.sum()),
            "maximum_image_gap_s": float(np.diff(rec.times).max()),
            "motion_prior_only_links": [
                {"from_frame": int(rec.frame_ids[i]), "to_frame": int(rec.frame_ids[i+1]),
                 "elapsed_s": float(rec.times[i+1] - rec.times[i])} for i in bridges
            ],
            "training_beam_factors": len(beams.camera), "withheld_visual_landmarks": checked.count,
            "z_m_quantiles_05_50_95": np.quantile(state.centers[:, 2], [.05, .5, .95]).tolist(),
            "xy_start_to_end_m": float(np.linalg.norm(state.centers[-1, :2] - state.centers[0, :2])),
            "frame_quality": visual_quality(bundle.obs, state, velocities(state.centers, rec.times),
                                            focal * size[0] / min(size[0], 960)),
            "frame_quality_source": "trained_bundle_tracks",
        }
    return state, terrain, xyz, trajectory, checks


def checkpoint_key(run, calibration, profile, imu_lag):
    sources = (
        "camera/frames.jsonl", "camera/configuration.json", "clock/anchors.jsonl",
        "lidar/raw.bin", "imu/samples.jsonl",
    )
    files = []
    for name in sources:
        stat = (run / name).stat()
        files.append((name, stat.st_size, stat.st_mtime_ns))
    return json.dumps({
        "schema": 2, "run": str(run.resolve()), "profile": profile, "files": files,
        "imu_lag_us": round(imu_lag * 1e6),
        "calibration_sha256": hashlib.sha256(calibration.read_bytes()).hexdigest(),
    }, sort_keys=True)


def save_checkpoint(path, key, rec, state, terrain, trajectory, checks):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(f".{path.name}.pending")
    with pending.open("wb") as stream:
        np.savez(stream, key=key, frames=rec.frame_ids, centers=state.centers, rotations=state.rotations,
                 grid=[terrain.x0, terrain.y0, terrain.step], elevation=terrain.elevation,
                 count=terrain.count, distance=terrain.distance, observed=terrain.observed,
                 trajectory=json.dumps(trajectory), checks=json.dumps(checks))
    pending.replace(path)
    print(f"Saved trajectory and surface to {path}", flush=True)


def load_checkpoint(path, key, rec):
    with np.load(path, allow_pickle=False) as data:
        if str(data["key"]) != key or not np.array_equal(data["frames"], rec.frame_ids):
            raise ValueError("The pose checkpoint doesn't match this recording and calibration.")
        grid = data["grid"]
        elevation = data["elevation"]
        sy, sx = np.gradient(elevation, grid[2])
        terrain = Terrain(*map(float, grid), elevation, data["count"], data["distance"],
                          sx, sy, data["observed"])
        state = Rig(data["centers"], data["rotations"], np.empty((0, 3)))
        return state, terrain, json.loads(str(data["trajectory"])), json.loads(str(data["checks"]))


def replay(run, calibration, output, profile, image_grid, tile_size, tile_stride,
           checkpoint=None, solve_only=False):
    size, k, distortion, extrinsic, rig_imu_lag = load_calibration(run, calibration)
    recording = camera_recording(run, size)
    scans = decode_scans(run / "lidar", angle_limit_deg=41)
    reference, lidar_t, clearance, lean = clearance_and_slope(recording, scans)
    rec, trimmed = survey_prefix(recording, scans, reference) if profile == "handheld" else (recording, 0)
    clock = measure_imu_lag(run, rec.times, rec.paths, rec.epoch_ns, extrinsic[:3, :3], photo_masks(size, profile)[0])
    imu_lag, clock["applied"] = resolve_imu_lag(clock, rig_imu_lag)
    clock["imu_lag_s"] = imu_lag
    print(f"IMU stamps trail the camera by {imu_lag * 1e3:.1f} ms ({clock['applied']}, "
          f"image/gyro correlation {clock['correlation']:.3f})", flush=True)
    gyro = gyro_rotations(run, rec.epoch_ns, extrinsic[:3, :3], imu_lag_s=imu_lag)
    returns = read_returns(scans, reference, rec.epoch_ns, rec.times)
    ground = sweep_ground(returns)
    registration_returns = ground_returns(scans, rec.epoch_ns, reference) if not solve_only else None
    key = checkpoint_key(run, calibration, profile, imu_lag) if checkpoint is not None else None
    reused_pose = checkpoint is not None and checkpoint.is_file()
    if reused_pose:
        del scans, reference
        state, terrain, trajectory, checks = load_checkpoint(checkpoint, key, rec)
        xyz = returns.register(rec.times, state.centers, state.rotations, gyro, extrinsic)
        if "frame_quality" not in trajectory:
            terrain = build_surface(xyz, returns.candidate & ~returns.validation & ~ground.risk,
                                    terrain.step, terrain_bounds(terrain))
            checks["lidar_sweeps_withheld"] = validate_lidar(terrain, xyz, returns, ground.risk)
        print(f"Loaded pose and terrain checkpoint {checkpoint}", flush=True)
    else:
        beams = select_beams(scans, reference, rec.times, rec.epoch_ns, gyro, extrinsic)
        del scans, reference
        state, terrain, xyz, trajectory, checks = solve_trajectory(
            run, rec, recording, lidar_t, clearance, lean, size, k, distortion,
            extrinsic, gyro, imu_lag, profile, trimmed, returns, beams, ground.risk)
        if checkpoint is not None:
            save_checkpoint(checkpoint, key, rec, state, terrain, trajectory, checks)
    if solve_only:
        return
    quality = trajectory.pop("frame_quality", None)
    trajectory["reused_pose_checkpoint"] = reused_pose
    if quality is None:
        quality = checkpoint_quality(rec, state, terrain, k, distortion, gyro, size, profile)
        trajectory["frame_quality_source"] = "retracked_legacy_checkpoint"
    times, errors, _ = withheld_heights(terrain, xyz, returns, ground.risk)
    pose_quality = {"window_s": 1., "samples": heldout_series(times, errors)}
    qa = capture_health(run, rec.epoch_ns)
    _, photo_mask = photo_masks(size, profile)
    model = json.loads(calibration.read_text())
    track = PoseTrack(Trajectory(rec.frame_ids, rec.times, state.centers, Rotation.from_matrix(state.rotations)), gyro)
    spatial_calibration = Calibration(extrinsic, k, distortion, imu_lag,
                                      float(model.get("timing", {}).get("lidar_time_offset_s", 0.)), model)
    print("Measuring camera–LiDAR registration by 5 m segment", flush=True)
    registration = measure_registration(rec, track, registration_returns, spatial_calibration, photo_mask)
    started = time.monotonic()
    grid, mosaic, keyframes, support_count = render(
        rec, state.centers, state.rotations, gyro, k, distortion, size, photo_mask, terrain, image_grid, output)
    render_elapsed = time.monotonic() - started
    terrain.write(output / "terrain.npz")
    write_raster(output / "orthomosaic-preview.png", preview(mosaic))
    write_raster(output / "orthomosaic-flat-preview.png", preview(mosaic, kind="flat"))
    (output / "orthomosaic.pgw").write_text(
        f"{grid.step:.9f}\n0\n0\n{-grid.step:.9f}\n{grid.left + grid.step/2:.9f}\n{grid.top - grid.step/2:.9f}\n")
    save_trajectory(output / "trajectory.csv", rec, state, terrain, keyframes, quality,
                    trajectory["motion_prior_only_links"])
    count = detector_tiles(output, grid, mosaic, xyz, returns, tile_size, tile_stride)
    finite = np.isfinite(xyz).all(axis=1)
    motion = scan_motion(xyz[finite], returns.time[finite], returns.sweep[finite], rec.times, state.centers[:, :2])
    normalized, intensity_model = normalize_intensity(
        returns.cross[finite], returns.down[finite], returns.intensity[finite],
        returns.candidate[finite] & ~ground.risk[finite] & (abs(ground.residual_mm[finite]) <= 30.))
    np.savez_compressed(
        output / "returns.npz", points_xyz_m=xyz[finite], sweep_index=returns.sweep[finite],
        acquisition_time_s=returns.time[finite], intensity=returns.intensity[finite],
        surface_candidate=returns.candidate[finite], pose_withheld=returns.validation[finite],
        foreground_risk=ground.risk[finite], sensor_cross_m=returns.cross[finite],
        sensor_down_m=returns.down[finite], sweep_ground_residual_mm=ground.residual_mm[finite],
        ground_speed_m_s=motion.speed_m_s, dwell=motion.dwell, sweep_track_cluster=motion.track,
        intensity_normalized=normalized,
    )
    visible = int(support_count.sum())
    coverage = support_count / max(1, visible)
    report = {
        "raster": {
            "run": run.name, "raster_size_px": [grid.width, grid.height],
            "pixel_size_m": grid.step, "requested_pixel_size_m": image_grid, "local_bounds_edges_m": grid.bounds,
            "mosaic_frames": len(keyframes), "observed_area_m2": float(visible * grid.step ** 2),
            "mosaic_tile_count": len(mosaic.tiles), "mosaic_index": "mosaic/index.json",
            "mosaic_render_elapsed_s": round(render_elapsed, 3),
            "lidar_support_fraction_of_rgb_0_1_2": coverage.tolist(),
        },
        "trajectory": trajectory,
        "terrain": {"grid_m": terrain.step, "observed_cells": int(terrain.observed.sum()),
                    "relief_focus_xy_m": relief_focus(terrain, grid, mosaic)},
        "validation": checks,
        "pose_quality": pose_quality,
        "clock": clock,
        "warnings": (["CLOCK_LAG_DEFAULTED"] if clock["applied"] == "rig default" else []) + qa["warnings"],
        "capture_qa": qa,
        "calibration": {"sha256": hashlib.sha256(calibration.read_bytes()).hexdigest()},
        "registration": registration,
        "returns": {"count": int(finite.sum()), "beam_time_origin_realtime_ns": rec.epoch_ns,
                    "track_cluster_width_m": motion.cluster_width_m, "dwell_duration_s": motion.dwell_duration_s},
        "pavement_scatter_mm": ground.scatter_mm,
        "incidence_noise": incidence_curve(returns, ground),
        "intensity_model": intensity_model,
        "replay_peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2),
        "tiles": count, "rig_profile": profile, "software": software(),
    }
    (output / "metrics.json").write_text(json.dumps(report, indent=2) + "\n")
    shutil.copyfile(Path(__file__).parent / "viewer" / "terrain-alignment.html", output / "alignment-viewer.html")
    export(run, calibration, output, imu_lag)
    processing_notes(output / "README.md", report)
    print(f"Rendered {grid.width} × {grid.height} and exported {count} paired detector tiles", flush=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("run", type=Path)
    cli.add_argument("--calibration", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--rig", choices=("handheld", "open-view"), default="handheld",
                     help="Choose the installed camera profile. Open-view keeps the full image and timeline.")
    cli.add_argument("--pixel-m", type=float, default=.003, help="Output RGB pixel spacing in local metres.")
    cli.add_argument("--tile-size", type=int, default=512)
    cli.add_argument("--tile-stride", type=int, default=384)
    cli.add_argument("--checkpoint", type=Path, help="Save and reuse the solved poses and terrain.")
    cli.add_argument("--solve-only", action="store_true", help="Estimate poses and terrain without rendering.")
    arg = cli.parse_args()
    if not .001 <= arg.pixel_m <= .1 or not 32 <= arg.tile_stride <= arg.tile_size <= 2048:
        cli.error("Choose a pixel size from .001 to .1 m and 32 ≤ tile stride ≤ tile size ≤ 2048.")
    if arg.solve_only and arg.checkpoint is None:
        cli.error("--solve-only requires a --checkpoint path.")
    if arg.out.exists():
        cli.error(f"The output directory already exists: {arg.out}")
    arg.out.parent.mkdir(parents=True, exist_ok=True)
    cv2.setNumThreads(4)
    if arg.solve_only:
        replay(arg.run, arg.calibration, arg.out, arg.rig, arg.pixel_m, arg.tile_size, arg.tile_stride,
               arg.checkpoint, True)
        return
    with TemporaryDirectory(prefix=f".{arg.out.name}-", dir=arg.out.parent) as folder:
        staged = Path(folder)
        replay(arg.run, arg.calibration, staged, arg.rig, arg.pixel_m, arg.tile_size, arg.tile_stride,
               arg.checkpoint)
        staged.rename(arg.out)
    print(f"Completed {arg.out}")


if __name__ == "__main__":
    main()
