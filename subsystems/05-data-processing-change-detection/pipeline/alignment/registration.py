"""Shared local camera/LiDAR texture correlation and replay registration."""

from dataclasses import dataclass

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter1d

from alignment.common import project, scaled_intrinsics
from export_alignment_data import ROW_TIME_S
from lidar_motion import estimate_height_reference


DOWNSAMPLE = 2
WINDOW_S = .30
MAX_FRAMES = 110
SEGMENT_M = 5.
VERIFIED_SHARE = .80
# Fusion links camera and LiDAR evidence within 15 mm for lines and 25 mm for
# areas. A measured offset up to 5 mm keeps a threefold margin inside both.
VERIFIED_RESIDUAL_MM = 5.
MINIMUM_CONTRAST = .05
ROW_BANDS = 33
GROUND_GATE_M = .06
CLIP_QUANTILE = .995


def band_pass_abs(values, valid, fine, coarse):
    """NaN-aware band-pass along the last axis followed by magnitude."""
    filled = np.where(valid, values, 0.0)
    weight = valid.astype(float)

    def smooth(sigma):
        return gaussian_filter1d(filled, sigma, axis=-1) / np.maximum(gaussian_filter1d(weight, sigma, axis=-1), 1e-6)

    return np.abs(smooth(fine) - smooth(coarse))


def robust_standard(values, mask=None):
    """Clip the bright tail (retroreflectors, glare) and standardize so no few samples dominate."""
    sample = values if mask is None else values[mask]
    if not len(sample):
        return np.zeros_like(values, dtype=np.float32)
    clipped = np.minimum(values, np.quantile(sample, CLIP_QUANTILE))
    sample = clipped if mask is None else clipped[mask]
    return ((clipped - sample.mean()) / max(float(sample.std()), 1e-8)).astype(np.float32)


def image_feature(path, mask, size):
    gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise OSError(f"Could not read {path}")
    gray = np.log(cv2.resize(gray, size, interpolation=cv2.INTER_AREA).astype(np.float32) + 4)
    feature = robust_standard(np.abs(cv2.GaussianBlur(gray, (0, 0), 1.6) - cv2.GaussianBlur(gray, (0, 0), 9)), mask)
    feature[~mask] = np.nan
    return feature


@dataclass
class Returns:
    lidar_xyz: np.ndarray
    time: np.ndarray
    feature: np.ndarray


def ground_returns(scans, epoch_ns, reference=None):
    """Pavement first returns with band-passed log intensity, sorted by beam time."""
    if reference is None:
        reference = estimate_height_reference(scans.time_s, scans.angle_deg, scans.cross_m, scans.down_m,
                                              scans.valid, clock_segment=scans.clock_segment)
    relief = reference.depth_m[:, None] + reference.slope[:, None] * scans.cross_m - scans.down_m
    beam_time = scans.beam_sensor_time_s - epoch_ns / 1e9
    with np.errstate(divide="ignore", invalid="ignore"):
        intensity = np.log(scans.rssi)
    valid = scans.valid & np.isfinite(intensity)
    intensity = intensity - np.nanmedian(np.where(valid, intensity, np.nan), axis=0)
    feature = band_pass_abs(intensity, valid, 1.0, 8.0)
    keep = valid & np.isfinite(relief) & (abs(relief) < GROUND_GATE_M) & np.isfinite(beam_time)
    xyz = np.stack((scans.cross_m[keep], np.zeros(keep.sum()), scans.down_m[keep]), axis=1)
    value = robust_standard(feature[keep])
    order = np.argsort(beam_time[keep])
    return Returns(xyz[order], beam_time[keep][order], value[order].astype(np.float32))


def frame_geometry(track, returns, span, frame_time, offset, size):
    """Rig poses at each nearby return's beam time and at sampled readout rows of the frame."""
    height = size[1]
    a, b = span
    t = returns.time[a:b] + offset
    near = np.flatnonzero((abs(t - frame_time) < WINDOW_S) & (t > track.start) & (t < track.end))
    if len(near) < 200:
        # Too few returns to correlate, e.g. a frame inside a LiDAR receive stall.
        return a + near, None, None, None, None
    row_time = frame_time + (np.linspace(0, height - 1, ROW_BANDS) - (height - 1) / 2) * ROW_TIME_S * DOWNSAMPLE
    return (a + near, track.local_from_camera(t[near]).astype(np.float32), track.center(t[near]).astype(np.float32),
            track.local_from_camera(row_time).transpose(0, 2, 1), track.center(row_time))


def frame_terms(image, geometry, returns, calibration, k, shift=None):
    """Correlation sums between band-passed image and LiDAR intensity at the projected returns."""
    index, local_from_camera, center, row_rotation, row_center = geometry
    if len(index) < 200:
        return None
    size = image.shape[::-1]
    height = size[1]
    camera = returns.lidar_xyz[index] @ calibration.rotation.T.astype(np.float32) + calibration.translation
    local = np.einsum("nij,nj->ni", local_from_camera, camera.astype(np.float32)) + center
    middle = ROW_BANDS // 2
    initial = (local - row_center[middle]) @ row_rotation[middle].T
    if shift is not None:
        initial += shift
    px, inside = project(initial, k, calibration.distortion, size)
    band = np.where(inside, np.rint(px[:, 1] / (height - 1) * (ROW_BANDS - 1)), middle).astype(int).clip(0, ROW_BANDS - 1)
    projected = np.einsum("nij,nj->ni", row_rotation[band], local - row_center[band])
    if shift is not None:
        projected += shift
    px, inside = project(projected, k, calibration.distortion, size)
    px = px[inside].astype(np.float32)
    if len(px) < 200:
        return None
    samples = [cv2.remap(image, np.ascontiguousarray(part[None, :, 0]),
                         np.ascontiguousarray(part[None, :, 1]), cv2.INTER_LINEAR,
                         borderMode=cv2.BORDER_CONSTANT, borderValue=np.nan)[0]
               for part in np.array_split(px, max(1, int(np.ceil(len(px) / 16000))))]
    g = np.concatenate(samples)
    ok = np.isfinite(g)
    if ok.sum() < 200:
        return None
    g = g[ok]
    v = returns.feature[index][inside][ok]
    gm, vm = g - g.mean(), v - v.mean()
    return np.array(((gm * vm).sum(), (gm * gm).sum(), (vm * vm).sum(), len(g)))


def correlations(terms):
    scale = np.sqrt(terms[..., 1] * terms[..., 2])
    return np.divide(terms[..., 0], scale, out=np.zeros_like(scale), where=scale > 1e-12)


def summarize_shift(terms, offsets, contrast_terms=None):
    scores = correlations(terms)
    reference = correlations(contrast_terms) if contrast_terms is not None else scores
    summary = {"shift_trials_mm": offsets.tolist(), "sampled_frames": 0}
    translations = []
    strengths = []
    limits = []
    for axis, name in enumerate(("image_right", "image_down")):
        curve = scores[axis]
        peak = int(np.argmax(curve))
        if not np.any(terms[axis, :, 3]):
            shift, contrast = None, None
        else:
            shift = offsets[peak]
            if peak in (0, len(offsets) - 1):
                limits.append(name)
            if 0 < peak < len(offsets) - 1:
                a, b, c = curve[peak - 1:peak + 2]
                if a - 2 * b + c < 0:
                    shift += (offsets[1] - offsets[0]) * .5 * (a - c) / (a - 2 * b + c)
            # The trial is applied to the LiDAR points. Report their original
            # positions relative to the image, as in the calibration report.
            shift = -float(shift)
            contrast = float(curve[peak] - np.median(reference[axis]))
        summary[f"{name}_mm"] = None if shift is None else round(shift, 4)
        summary[f"{name}_contrast"] = None if contrast is None else round(contrast, 5)
        summary[f"{name}_curve"] = curve.round(5).tolist()
        if contrast_terms is not None:
            summary[f"{name}_reference_curve"] = reference[axis].round(5).tolist()
        translations.append(shift)
        strengths.append(contrast)
    available = all(value is not None for value in translations + strengths)
    distance = float(np.linalg.norm(translations)) if available else None
    contrast = min(strengths) if available else None
    summary["peak_at_search_limit"] = limits
    summary["residual_mm"] = round(distance, 4) if distance is not None else None
    summary["minimum_peak_contrast"] = round(contrast, 5) if contrast is not None else None
    summary["status"] = section_status(summary)
    return summary


def section_status(section):
    """A localized peak with enough contrast and an offset within the fusion margin."""
    residual, contrast = section.get("residual_mm"), section.get("minimum_peak_contrast")
    # A peak on the last trial shift has not been localized inside the search.
    if residual is None or contrast is None or section.get("peak_at_search_limit"):
        return "unverified"
    return "verified" if residual <= VERIFIED_RESIDUAL_MM and contrast >= MINIMUM_CONTRAST else "unverified"


def evaluate(report):
    """Apply the current decision rules to a stored replay measurement."""
    if report.get("source") != "replay_texture_correlation":
        return report
    segments = [{**item, "status": section_status(item)} for item in report.get("segments", [])]
    status, share = segment_status(segments)
    return {**report, "segments": segments, "pooled_status": section_status(report),
            "verified_frame_share": share, "status": status}


def measure_registration(recording, track, returns, calibration, mask):
    """Measure run and 5 m segment correlations using its final continuous pose."""
    trajectory = track.trajectory
    times = trajectory.times
    length = np.r_[0., np.cumsum(np.linalg.norm(np.diff(trajectory.centers[:, :2], axis=0), axis=1))]
    group = np.floor(length / SEGMENT_M).astype(int)
    boundaries = np.r_[0, np.flatnonzero(np.diff(group)) + 1, len(group)]
    # A short remainder at the end of the path joins the previous segment.
    if len(boundaries) > 2 and length[-1] - length[boundaries[-2]] < SEGMENT_M / 2:
        boundaries = np.delete(boundaries, -2)
    offsets = np.arange(-8., 9.)
    clearance = float(np.median(returns.lidar_xyz[:, 2])) if len(returns.time) else 2.7
    reference = 1000 * clearance * np.tan(np.deg2rad(np.arange(-8, 9) * .1))
    terms = np.zeros((len(boundaries) - 1, 2, len(offsets), 4))
    contrast_terms = np.zeros((len(boundaries) - 1, 2, len(reference), 4))
    views = np.zeros(len(terms), int)
    size = mask.shape[1] // DOWNSAMPLE, mask.shape[0] // DOWNSAMPLE
    mask = cv2.resize(cv2.erode(mask, np.ones((17, 17), np.uint8)), size,
                      interpolation=cv2.INTER_NEAREST) > 0
    k = scaled_intrinsics(calibration.k, DOWNSAMPLE)
    offset = calibration.lidar_time_offset_s
    margin = WINDOW_S + .08
    for s, (first, last) in enumerate(zip(boundaries[:-1], boundaries[1:])):
        frames = np.arange(first, last)
        frames = frames[(times[frames] >= times[0] + margin) & (times[frames] < times[-1] - margin)]
        count = min(len(frames), max(6, min(24, round(MAX_FRAMES * (last - first) / max(1, len(times))))))
        for index in frames[np.linspace(0, len(frames) - 1, count).round().astype(int)]:
            t = times[index]
            span = np.searchsorted(returns.time, [t - offset - WINDOW_S, t - offset + WINDOW_S])
            geometry = frame_geometry(track, returns, span, t, offset, size)
            if len(geometry[0]) < 200:
                continue
            image = image_feature(recording.paths[index], mask, size)
            usable = False
            for axis in range(2):
                unit = np.eye(3)[axis] / 1000
                for shifts, accumulator in ((offsets, terms), (reference, contrast_terms)):
                    trials = [frame_terms(image, geometry, returns, calibration, k, unit * shift) for shift in shifts]
                    if any(trial is None for trial in trials):
                        continue
                    # Each frame contributes its own normalized correlation, so a
                    # strongly textured object such as a grate cannot outweigh the
                    # pavement in the other frames of the segment.
                    accumulator[s, axis] += [(correlations(trial), 1., 1., 1.) for trial in trials]
                    usable = True
            views[s] += usable
    overall = summarize_shift(terms.sum(axis=0), offsets, contrast_terms.sum(axis=0))
    pooled_status = overall["status"]
    segments = []
    for i, (a, b) in enumerate(zip(boundaries[:-1], boundaries[1:])):
        section = summarize_shift(terms[i], offsets, contrast_terms[i])
        section.update(time_start_s=float(times[a]), time_end_s=float(times[min(b, len(times)-1)]),
                       distance_start_m=float(length[a]), distance_end_m=float(length[min(b, len(times)-1)]),
                       sampled_frames=int(views[i]))
        segments.append(section)
    overall.update(segments=segments, sampled_frames=int(views.sum()), source="replay_texture_correlation",
                   contrast_reference_trials_mm=reference.round(4).tolist())
    # Pooled sums weight frames by their texture variance, so a few strongly
    # textured frames can hide a well-registered majority. The run status
    # follows the share of sampled frames in verified segments.
    status, share = segment_status(segments)
    overall.update(pooled_status=pooled_status, verified_frame_share=share, status=status)
    return overall


def segment_status(segments):
    """Run status from the share of sampled frames in verified segments."""
    sampled = sum(item["sampled_frames"] for item in segments)
    verified = sum(item["sampled_frames"] for item in segments if item["status"] == "verified")
    share = round(verified / sampled, 4) if sampled else 0.
    return ("verified" if share >= VERIFIED_SHARE else "unverified"), share


def registration_at(report, time):
    segments = report.get("segments", [])
    if time is None or not segments:
        return report
    for segment in segments:
        if segment["time_start_s"] <= time < segment["time_end_s"]:
            return segment
    if abs(time - segments[-1]["time_end_s"]) <= .02:
        return segments[-1]
    return {"status": "unverified"}


def registered_times(report, times):
    segments = report.get("segments", [])
    if not segments:
        return np.full(len(times), report["status"] == "verified")
    quality = np.zeros(len(times), bool)
    for segment in segments:
        if segment["status"] == "verified":
            quality |= (times >= segment["time_start_s"]) & (times < segment["time_end_s"])
    return quality
