"""Test and measure mosaic line traces in independent raw camera frames."""

from functools import lru_cache

import cv2
import numpy as np
from scipy.special import erf

from alignment.common import IMAGE_SIZE
from mosaic_camera import velocities
from terrain_surface import Terrain

from .crack_detect import CHANNELS, GROW, WIDE_BRIGHT_B, WIDE_DARK_L, remap, ridge_responses
from .geometry import measured, result, unknown
from .photo import edge_psf, linear_srgb
from .privacy import EvidencePrivacy
from .spatial import sample_line


MIN_PERSISTENCE = .30
RAW_WIDE_CHANNELS = (WIDE_BRIGHT_B,)
CENTERED_RETRY_SPACING_S = .15


def fit_bar_profile(values, offsets, sigma, polarity):
    """Least-squares dark-bar PSF fit, with an affine local pavement reference."""
    offsets = np.asarray(offsets)
    candidates = np.arange(.5, max(1., offsets.max() * 1.7), .25)
    if len(candidates) < 3:
        return None
    blurred = .5 * (erf((offsets[None, :] + candidates[:, None] / 2) / (np.sqrt(2) * sigma))
                    - erf((offsets[None, :] - candidates[:, None] / 2) / (np.sqrt(2) * sigma)))
    x = np.column_stack((np.ones(len(offsets)), offsets))
    projection = x @ np.linalg.pinv(x)
    profile = np.asarray(values) @ (np.eye(len(offsets)) - projection)
    atoms = blurred @ (np.eye(len(offsets)) - projection)
    norm = np.sum(atoms ** 2, axis=1)
    amp = (atoms @ profile) / np.maximum(norm, 1e-12)
    improvement = amp ** 2 * norm
    fit = int(np.argmax(np.where((amp * polarity) > 0, improvement, 0)))
    if abs(amp[fit]) < .008 or improvement[fit] < .38 * (profile @ profile) or fit == len(candidates) - 1:
        return None
    return float(candidates[fit])


@lru_cache(maxsize=22)
def decoded(path):
    return cv2.imread(str(path), cv2.IMREAD_COLOR)


def project_views(raw, points, normals, z, candidates, operator):
    width, height = IMAGE_SIZE
    views = []
    for index in candidates:
        source, valid = raw.project(points, z, index)
        offset, other = raw.project(points + .010 * normals, z, index)
        view = valid & other & np.isfinite(source).all(axis=1)
        view &= ((source[:, 0] >= 20) & (source[:, 1] >= 20)
                 & (source[:, 0] < width - 20) & (source[:, 1] < height - 20))
        if operator is not None and np.any(view):
            x, y = np.rint(source[view]).astype(int).T
            view[view] &= ~operator[y, x]
        if view.mean() >= .25:
            views.append((int(index), source, (offset - source) / 10, view))
    return views


def centered_views(views, times):
    size = np.asarray(IMAGE_SIZE)

    def rank(view):
        _, pixels, _, usable = view
        distance = np.linalg.norm(pixels[usable] / size - .5, axis=1)
        return -int(usable.sum()), float(distance.mean())

    chosen = []
    for view in sorted(views, key=rank):
        if all(abs(times[view[0]] - times[other[0]]) >= CENTERED_RETRY_SPACING_S for other in chosen):
            chosen.append(view)
            if len(chosen) == 4:
                break
    return sorted(chosen, key=lambda view: view[0])


def empty_measurement():
    report = {"persistence": None, "views": [], "width_profile": []}
    widths = {field: unknown("mm", "Multiple verified raw views are required.")
              for field in ("width_mm", "width_p90_mm")}
    return widths, report


class CrackFrames:
    def __init__(self, canvas, context):
        self.raw = context.frames
        self.registration = context.registration
        self.operator = context.operator
        self.privacy = EvidencePrivacy(self.operator)
        self.terrain = None
        self.motion = None
        if self.raw is not None:
            self.terrain = Terrain.read(canvas.product / "terrain.npz")
            track = self.raw.track.trajectory
            self.motion = velocities(track.centers, track.times)

    def inspect(self, path, polarity, source_frames, time=None, *, channel=None, retry_centered=False):
        # The check compares raw frames with each other through the camera poses
        # and terrain. It does not use the camera-to-LiDAR registration.
        if self.terrain is None:
            widths, report = empty_measurement()
            return result("unknown", "MULTIVIEW_UNAVAILABLE"), widths, report, []
        raw = self.raw
        points = sample_line(path, .010)
        tangent = np.gradient(points, axis=0)
        tangent /= np.maximum(1e-10, np.linalg.norm(tangent, axis=1, keepdims=True))
        normal = tangent[:, ::-1] * [-1, 1]
        z, _ = self.terrain.sample(points)
        track = raw.track.trajectory
        distance = np.linalg.norm(track.centers[:, :2] - points[len(points) // 2], axis=1)
        radius = np.maximum(2., 1.15 * (track.centers[:, 2] - np.median(z))) + np.linalg.norm(np.ptp(points, axis=0))
        candidates = np.flatnonzero(distance <= radius)
        favored = np.flatnonzero(np.isin(track.frame_ids, source_frames))
        selected = np.unique(np.r_[favored, candidates])
        views = project_views(raw, points, normal, z, selected, self.operator)
        chosen = views
        if len(views) > 4:
            # The first pass spans the available viewpoints in time.
            slots = np.linspace(0, len(views) - 1, 5)
            chosen = [views[i] for i in (0, int(round(slots[1])), int(round(slots[3])), len(views) - 1)]
        wide_channels = RAW_WIDE_CHANNELS
        if channel == CHANNELS[WIDE_DARK_L]:
            wide_channels = (WIDE_DARK_L, *wide_channels)
        checked = {}
        initial = self.measure_views(chosen, normal, polarity, wide_channels, checked)
        if retry_centered and initial[0]["state"] == "failed":
            alternate = centered_views(views, track.times)
            if len(alternate) >= 2 and [v[0] for v in alternate] != [v[0] for v in chosen]:
                retry = self.measure_views(alternate, normal, polarity, wide_channels, checked)
                if retry[0]["state"] == "passed":
                    retry[2]["initial_persistence"] = initial[2]["persistence"]
                    retry[2]["centered_retry"] = True
                    return retry
        return initial

    def measure_view(self, view, normal, polarity, wide_channels):
        frame, uv, per_mm, usable = view
        frame_id = int(self.raw.track.trajectory.frame_ids[frame])
        path_to_image = self.raw.paths.get(frame_id)
        image = decoded(path_to_image) if path_to_image else None
        if image is None:
            return None
        loc = uv[usable]
        x0, y0 = np.maximum(np.floor(loc.min(axis=0)).astype(int) - 80, 0)
        x1, y1 = np.minimum(np.ceil(loc.max(axis=0)).astype(int) + 81, IMAGE_SIZE)
        crop = image[y0:y1, x0:x1]
        if min(crop.shape[:2]) < 10:
            return None
        mask = np.ones(crop.shape[:2], bool) if self.operator is None else ~self.operator[y0:y1, x0:x1]
        scale = np.maximum(.05, np.linalg.norm(per_mm[usable], axis=1))
        mm_per_pixel = float(1 / np.median(scale))
        strength = ridge_responses(crop, mask, mm_per_pixel / 1000, (x0, y0), wide_channels=wide_channels)
        searched = np.arange(-15, 15.01, 1.5)
        probes = loc[:, None, :] + searched[None, :, None] * per_mm[usable, None, :] - [x0, y0]
        scores = remap(strength.score, probes[:, :, 0], probes[:, :, 1])
        directions = remap(strength.orientation, probes[:, :, 0], probes[:, :, 1])
        projected_normal = per_mm[usable] / scale[:, None]
        alignment = abs(-np.sin(directions) * projected_normal[:, :1]
                        + np.cos(directions) * projected_normal[:, 1:])
        scores[alignment < np.cos(np.deg2rad(35))] = 0
        # Choose one offset for the trace so individual stations cannot drift to nearby texture.
        coherence = np.mean(np.clip(scores, 0, 9), axis=0)
        shift_index = int(np.argmax(coherence - .015 * abs(searched)))
        shift = float(searched[shift_index])
        matches = scores[:, shift_index] >= GROW
        details = {"frame_index": frame_id, "time_s": float(self.raw.track.trajectory.times[frame]),
                   "shift_mm": shift, "samples": int(usable.sum()), "matched": int(matches.sum())}
        fits = []
        proof = None
        if matches.any():
            weights = cv2.cvtColor(linear_srgb(crop), cv2.COLOR_BGR2GRAY)
            psf = edge_psf(weights)
            station_ids = np.flatnonzero(usable)
            for j in np.flatnonzero(matches):
                i = station_ids[j]
                blur_mm = abs(self.motion[frame, :2] @ normal[i]) * 10
                blur_px = blur_mm * scale[j]
                effective_psf = np.hypot(psf, blur_px / np.sqrt(12))
                offsets = np.arange(-max(7., 11 * scale[j]), max(7., 11 * scale[j]) + .3, .5)
                origin = loc[j] + shift * per_mm[i] - [x0, y0]
                points_px = origin + offsets[:, None] * projected_normal[j]
                values = remap(weights, points_px[None, :, 0], points_px[None, :, 1])[0]
                width = fit_bar_profile(values, offsets, effective_psf, -1 if polarity == "dark" else 1)
                if width is not None:
                    fits.append((i, (effective_psf, width, width / scale[j], frame_id)))
            left, top = np.maximum(np.floor(loc.min(axis=0)).astype(int) - 26, 0)
            right, bottom = np.minimum(np.ceil(loc.max(axis=0)).astype(int) + 27, IMAGE_SIZE)
            clean = self.privacy.crop(image, (left, top, right, bottom))
            if clean is not None:
                ratio = min(1., 620 / max(clean.shape[:2]))
                compact = cv2.resize(clean, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
                ok, encoded = cv2.imencode(".jpg", compact, [cv2.IMWRITE_JPEG_QUALITY, 88])
                if ok:
                    proof = (encoded, (loc - [left, top]) * ratio, frame_id, shift)
        return matches, details, fits, proof

    def measure_views(self, views, normal, polarity, wide_channels, checked):
        widths, report = empty_measurement()
        times = self.raw.track.trajectory.times
        if len(views) < 2 or times[views[-1][0]] - times[views[0][0]] < .10:
            return result("unknown", "MULTIVIEW_UNAVAILABLE"), widths, report, []
        seen = np.zeros(len(normal), np.uint8)
        fits = [[] for _ in normal]
        proof = []
        for view in views:
            frame, _, _, usable = view
            if frame not in checked:
                checked[frame] = self.measure_view(view, normal, polarity, wide_channels)
            if checked[frame] is None:
                continue
            matches, details, frame_fits, image = checked[frame]
            seen[usable] += matches
            report["views"].append(details)
            for i, fit in frame_fits:
                fits[i].append(fit)
            if image is not None:
                proof.append(image)
        if len(report["views"]) < 2 or report["views"][-1]["time_s"] - report["views"][0]["time_s"] < .10:
            return result("unknown", "MULTIVIEW_UNAVAILABLE"), widths, report, proof
        persistence = float(np.mean(seen >= 2))
        report["persistence"] = round(persistence, 5)
        measurements = []
        for i, options in enumerate(fits):
            _, pixels, width, frame = min(options) if options else (None, 0, None, None)
            resolved = pixels >= 2
            report["width_profile"].append({"station_m": round(i * .010, 3), "frame_index": frame,
                                            "width_mm": round(width, 3) if resolved else None,
                                            "state": "resolved" if resolved else "unresolved"})
            if resolved:
                measurements.append(width)
        if measurements:
            values = np.asarray(measurements)
            method = "Gaussian PSF fit to linear-light raw frame cross-profiles"
            widths = {"width_mm": measured(np.median(values), "mm", None, method, approximate=True),
                      "width_p90_mm": measured(np.quantile(values, .90), "mm", None, method, approximate=True)}
            report["width_cv"] = float(np.std(values) / np.mean(values))
        outcome = (result("passed", "MULTIVIEW_PERSISTENT") if persistence >= MIN_PERSISTENCE
                   else result("failed", "NOT_MULTIVIEW_CONSISTENT"))
        return outcome, widths, report, proof
