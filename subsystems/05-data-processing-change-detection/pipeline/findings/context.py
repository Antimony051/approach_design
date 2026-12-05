"""Pavement markings, repeated grate slots and foreground evidence."""

from dataclasses import dataclass, field, replace
from pathlib import Path

import cv2
import numpy as np
from scipy.spatial import cKDTree

from alignment.common import (
    IMAGE_SIZE, Calibration, PoseTrack, load_calibration, local_to_frame, pose_track,
    read_trajectory,
)
from alignment.registration import evaluate, registration_at
from export_alignment_data import ROW_TIME_S
from mosaic_camera import camera_mask
from mosaic_tiles import MosaicTiles
from pavement.camera_evidence import masked_blur
from terrain_inputs import camera_recording
from terrain_mosaic import OPERATOR
from .canvas import sha256
from .photo import delta_e_00
from .spatial import bounds_of, coordinates, grid_for, in_polygon, sample_line


@dataclass
class RawFrames:
    run: Path
    epoch_ns: int
    paths: dict
    track: PoseTrack
    calibration: Calibration

    def project(self, xy, z, frame):
        points = np.column_stack((xy, np.broadcast_to(z, len(xy))))
        time = self.track.trajectory.times[frame]
        cal = self.calibration
        return local_to_frame(self.track, points, time, cal.k, cal.distortion, IMAGE_SIZE, ROW_TIME_S)

    def nearest(self, time):
        times = self.track.trajectory.times
        index = int(np.argmin(abs(times - time)))
        return index if abs(times[index] - time) <= .16 else None


def registration_and_frames(canvas, calibration_path, recording_path):
    replay = canvas.metrics.get("calibration", {})
    registration = evaluate(canvas.metrics.get("registration", replay.get("registration", {"status": "unverified"})))
    hashes = {}
    if calibration_path is None:
        return registration, None, hashes
    hashes["calibration"] = sha256(calibration_path)
    if replay.get("sha256", hashes["calibration"]) != hashes["calibration"]:
        raise ValueError("The supplied calibration differs from the one recorded by the replay.")
    calibration = load_calibration(calibration_path)
    if recording_path is None:
        return registration, None, hashes
    recording = camera_recording(recording_path, IMAGE_SIZE)
    expected = canvas.metrics.get("returns", {}).get("beam_time_origin_realtime_ns")
    if expected is not None and expected != recording.epoch_ns:
        raise ValueError("The recording clock origin differs from the replay return clock origin.")
    if expected is None and recording_path.name != canvas.run:
        raise ValueError(f"Pass the original Collection V2 directory for {canvas.run}.")
    for name in ("camera/frames.jsonl", "clock/anchors.jsonl", "imu/samples.jsonl"):
        hashes[name] = sha256(recording_path / name)
    calibration = replace(calibration, imu_lag_s=canvas.metrics.get("clock", {}).get(
        "imu_lag_s", calibration.imu_lag_s))
    trajectory = read_trajectory(canvas.product / "trajectory.csv", recording.epoch_ns)
    paths = {int(frame): path for frame, path in zip(recording.frame_ids, recording.paths)}
    overrides = canvas.product / "synthetic_frames"
    if overrides.is_dir():
        for frame in paths:
            replacement = overrides / f"{frame:08d}.png"
            if replacement.is_file():
                paths[frame] = replacement
                hashes[f"synthetic_frames/{replacement.name}"] = sha256(replacement)
    track = pose_track(recording_path, trajectory, recording.epoch_ns, calibration)
    return registration, RawFrames(recording_path, recording.epoch_ns, paths, track, calibration), hashes


def photo_grid(canvas, bounds):
    grid = grid_for(bounds, max(.005, canvas.grid.step))
    image = canvas.resample(grid)
    return cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY), image[:, :, 3] >= 252, grid, image


def segments(mask, grid, min_area, max_area):
    contours, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        area = cv2.contourArea(contour) * grid.step ** 2
        if not min_area <= area <= max_area:
            continue
        world = grid.local(contour.reshape(-1, 2) + .5).astype(np.float32)
        rect = cv2.minAreaRect(world)
        if min(rect[1]) > 0:
            yield area, rect, world


def slot_groups(gray, valid, grid):
    """Find arrays of parallel dark apertures with repeated pitch."""
    if grid.step > .010:
        return []
    smooth, support = masked_blur(gray, valid, .034 / grid.step)
    dark = (smooth - gray >= 10) & valid & (support > .94)
    slots = []
    for area, rect, contour in segments(dark, grid, .00075, .012):
        width, length = sorted(rect[1])
        if .013 <= width <= .064 and .067 <= length <= .25 and length >= 2.5 * width:
            if area < .45 * width * length:
                continue
            angle = np.deg2rad(rect[2] + (90 if rect[1][1] > rect[1][0] else 0))
            axis = np.array([np.cos(angle), np.sin(angle)])
            slots.append((rect[0], length, width, axis, contour))
    if len(slots) < 6:
        return []
    centers = np.array([slot[0] for slot in slots])
    axes = np.array([slot[3] for slot in slots])
    tree = cKDTree(centers)
    adjacency = [[] for _ in slots]
    for a, b in tree.query_pairs(.27, output_type="ndarray"):
        if abs(axes[a] @ axes[b]) < .97:
            continue
        delta = centers[a] - centers[b]
        along = abs(delta @ axes[a])
        across = abs(delta @ [-axes[a, 1], axes[a, 0]])
        if ((along < .050 and .025 < across < .13)
                or (.075 < along < .26 and across < .046)):
            adjacency[a].append(b)
            adjacency[b].append(a)
    visited = set()
    groups = []
    for seed in range(len(slots)):
        if seed in visited:
            continue
        seen = {seed}
        queue = [seed]
        for index in queue:
            for neighbor in adjacency[index]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    queue.append(neighbor)
        visited.update(seen)
        if len(queue) < 6:
            continue
        center, (a, b), angle = cv2.minAreaRect(np.concatenate([slots[i][4] for i in queue]))
        if min(a, b) < .16 or max(a, b) > 1.2:
            continue
        ring = cv2.boxPoints((center, (a + .065, b + .065), angle))
        groups.append((ring, [slots[i][4].tolist() for i in queue]))
    return sorted(groups, key=lambda item: tuple(item[0].mean(axis=0)))


def paint_regions(gray, valid, grid):
    smooth, support = masked_blur(gray, valid, .24 / grid.step)
    bright = valid & (support > .7) & (gray >= 110) & (gray - smooth > 23)
    bright = cv2.morphologyEx(bright.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    result = []
    for area, rect, contour in segments(bright, grid, .04, 4.):
        width, length = sorted(rect[1])
        if .04 <= width <= .62 and length >= .53 and length >= 2.5 * width and area >= .4 * width * length:
            result.append(cv2.approxPolyDP(contour, .028, True).reshape(-1, 2).astype(float))
    return result


def debris_regions(image, grid, saturation_limit=None):
    lab = cv2.cvtColor(image[:, :, :3].astype(np.float32) / 255, cv2.COLOR_BGR2Lab)
    valid = image[:, :, 3] > 0
    if not valid.any():
        return []
    saturation = cv2.cvtColor(image[:, :, :3], cv2.COLOR_BGR2HSV)[:, :, 1]
    typical = np.quantile(saturation[valid], .99) if saturation_limit is None else saturation_limit
    background = np.stack([masked_blur(lab[:, :, k], valid, .040 / grid.step)[0] for k in range(3)], axis=2)
    difference = delta_e_00(lab, background)
    mask = valid & ((difference >= 15) | (saturation > typical))
    mask = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    result = []
    for _, rect, contour in segments(mask, grid, .0002, .004):
        width, length = sorted(rect[1])
        if length < 3 * width:
            result.append(cv2.approxPolyDP(contour, grid.step, True).reshape(-1, 2).astype(float))
    return result


def local_object_regions(canvas, bounds):
    region = canvas.grid.window(bounds, .045)
    image = canvas.image[region]
    if not image.size or min(image.shape[:2]) < 8:
        return
    valid = image[:, :, 3] > 250
    if not valid.any():
        return
    gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
    area = canvas.grid.step ** 2
    detector = cv2.MSER_create(5, max(5, int(.0002 / area)), max(6, int(.004 / area)))
    regions, _ = detector.detectRegions(gray)
    origin = np.array([region[1].start, region[0].start])
    lab = cv2.cvtColor(image[:, :, :3].astype(np.float32) / 255, cv2.COLOR_BGR2Lab)
    for group in regions:
        hull = cv2.convexHull(group.astype(np.int32)).reshape(-1, 2)
        if len(hull) < 3:
            continue
        mask = np.zeros(gray.shape, np.uint8)
        cv2.fillPoly(mask, [hull], 1)
        inside = (mask != 0) & valid
        annulus = (cv2.dilate(mask, np.ones((9, 9), np.uint8)) != 0) & ~inside & valid
        if inside.sum() < 5 or annulus.sum() < 10:
            continue
        delta = delta_e_00(np.median(lab[inside], axis=0), np.median(lab[annulus], axis=0))
        if delta >= 15:
            yield canvas.grid.local(hull + origin + .5)


def matching_debris(canvas, context, fit):
    """Check that a small color object covers the rise and coincides with its edge."""
    if fit.footprint is None:
        return None
    points = fit.footprint.points()
    outline = coordinates(fit.geometry)
    bounds = bounds_of(outline)
    x0, y0, x1, y1 = bounds
    samples = sample_line(outline, .005)

    def compare(ring):
        overlap = float(np.mean(in_polygon(points, ring)))
        if overlap < .50:
            return None
        shape = np.asarray(ring, np.float32).reshape(-1, 1, 2)
        coincide = np.mean([abs(cv2.pointPolygonTest(shape, tuple(uv), True)) <= .015 for uv in samples])
        return {"footprint_fraction": overlap, "outline_fraction_within_15mm": float(coincide)} if coincide >= .50 else None

    for ring in context.debris:
        a, b, c, d = bounds_of(ring)
        if a > x1 or c < x0 or b > y1 or d < y0:
            continue
        checked = compare(ring)
        if checked is not None:
            return {"source": "color debris mask", **checked}
    for ring in local_object_regions(canvas, bounds):
        checked = compare(ring)
        if checked is not None:
            return {"source": "color-verified MSER", **checked}
    return None


@dataclass
class Context:
    fixtures: list
    paint: list
    frames: RawFrames | None
    registration: dict
    operator: np.ndarray | None
    debris: list = field(default_factory=list)


def read_context(canvas, registration, frames):
    handheld = canvas.metrics.get("rig_profile") == "handheld"
    operator = camera_mask(IMAGE_SIZE, OPERATOR) == 0 if handheld else None
    image = canvas.image
    coarse = canvas.resample(grid_for((*canvas.grid.local([0, canvas.grid.height]),
                                      *canvas.grid.local([canvas.grid.width, 0])), .035))
    sample = coarse[coarse[:, :, 3] >= 252, :3]
    saturation = cv2.cvtColor(sample[None, :, :], cv2.COLOR_BGR2HSV)[:, :, 1] if len(sample) else []
    limit = np.quantile(saturation, .99) if len(sample) else 255
    if not isinstance(image, MosaicTiles):
        bounds = (*canvas.grid.local([0, canvas.grid.height]), *canvas.grid.local([canvas.grid.width, 0]))
        gray, valid, grid, photo = photo_grid(canvas, bounds)
        return Context(slot_groups(gray, valid, grid), paint_regions(gray, valid, grid), frames,
                       registration, operator, debris_regions(photo, grid, limit))
    fixtures, paint, debris = [], [], []
    for tile in image.tiles.values():
        x0, y0, x1, y1 = tile["bounds_local_m"]
        gray, valid, grid, photo = photo_grid(canvas, (x0-.8, y0-.8, x1+.8, y1+.8))
        if not valid.any():
            continue

        def owns(ring):
            x, y = np.mean(ring, axis=0)
            return x0 <= x < x1 and y0 <= y < y1

        fixtures.extend(item for item in slot_groups(gray, valid, grid) if owns(item[0]))
        paint.extend(ring for ring in paint_regions(gray, valid, grid) if owns(ring))
        debris.extend(ring for ring in debris_regions(photo, grid, limit) if owns(ring))
    return Context(fixtures, paint, frames, registration, operator, debris)


def operator_check(context, xy, z, time):
    if context.operator is None:
        return "passed", None
    if registration_at(context.registration, time)["status"] != "verified":
        return "unknown", "REGISTRATION_UNVERIFIED"
    if context.frames is None or time is None:
        return "unknown", "OPERATOR_CHECK_UNAVAILABLE"
    frame = context.frames.nearest(time)
    if frame is None:
        return "unknown", "NO_IMAGE_COVERAGE"
    pixels, inside = context.frames.project(xy, z, frame)
    if inside.mean() < .55:
        return "unknown", "NO_IMAGE_COVERAGE"
    col, row = np.rint(pixels[inside]).astype(int).T
    hit = context.operator[row, col].mean()
    if hit >= .6:
        return "failed", "FOREGROUND"
    if hit >= .2:
        return "unknown", "OPERATOR_MASK_PARTIAL"
    return "passed", None
