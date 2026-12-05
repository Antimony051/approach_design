"""Read and cache the patch viewer's detector responses."""

from functools import lru_cache
import math

import cv2
import numpy as np

from pavement.camera_evidence import (
    LINE_WIDTHS_MM, line_proposals, line_responses, mser_proposals, mser_responses,
    texture_proposals, texture_responses,
)
from pavement.evidence_payload import Evidence, pack_evidence
from pavement.evidence_thresholds import default_thresholds
from pavement.lidar_evidence import lidar_proposals, lidar_responses
from pavement.sweep_features import detect_shapes
from pavement.terrain_features import tile_line_responses
from mosaic_tiles import MosaicTiles


HALO_M = {"lines": .33, "mser": .88, "texture": .43}


@lru_cache(maxsize=2)
def read_photo(path, _mtime_ns):
    image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if image is None or image.ndim != 3 or image.shape[2] not in (3, 4) or image.dtype != np.uint8:
        raise ValueError("Expected an 8-bit RGB or RGBA replay PNG")
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    valid = image[:, :, 3] != 0 if image.shape[2] == 4 else np.ones(gray.shape, bool)
    return gray, valid


@lru_cache(maxsize=4)
def camera_response(rgb, rgb_mtime, mosaic, mosaic_mtime, size, col, row, pixel_m, method):
    if mosaic is None:
        gray, valid = read_photo(rgb, rgb_mtime)
        x0 = y0 = 0
        core = np.s_[:size, :size]
        origin = col, row
    else:
        halo = math.ceil(HALO_M[method] / pixel_m)
        x0, y0 = max(0, col - halo), max(0, row - halo)
        region = np.s_[y0:row + size + halo, x0:col + size + halo]
        if mosaic.suffix == ".json":
            image = MosaicTiles(mosaic)[region]
            gray, valid = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY), image[:, :, 3] > 0
        else:
            gray, valid = read_photo(mosaic, mosaic_mtime)
            gray, valid = gray[region], valid[region]
        core = np.s_[row - y0:row - y0 + size, col - x0:col - x0 + size]
        origin = x0, y0
    _, patch_mask = read_photo(rgb, rgb_mtime)
    if patch_mask.shape != (size, size) or gray.size == 0:
        raise ValueError("RGB dimensions disagree with the tile index")
    notes = []
    if method == "lines":
        responses = line_responses(gray, valid, pixel_m, origin)
        unresolved = [str(mm) for mm in LINE_WIDTHS_MM if mm / 1000 < 2 * pixel_m]
        if unresolved:
            notes.append(f"{', '.join(unresolved)} mm widths span fewer than two pixels.")
    elif method == "mser":
        responses = mser_responses(gray, valid, pixel_m)
    else:
        responses = texture_responses(gray, valid, pixel_m, origin, core)
    if mosaic is None:
        notes.append("Only the exported tile supplies RGB context.")
    return responses, core, patch_mask, notes


@lru_cache(maxsize=8)
def review_camera(rgb, rgb_mtime, mosaic, mosaic_mtime, size, col, row, pixel_m, method, thresholds=None):
    responses, core, patch_mask, notes = camera_response(
        rgb, rgb_mtime, mosaic, mosaic_mtime, size, col, row, pixel_m, method
    )
    settings = default_thresholds(method) if thresholds is None else dict(thresholds)
    generate = {"lines": line_proposals, "mser": mser_proposals, "texture": texture_proposals}[method]
    evidence = generate(responses, pixel_m, settings)
    return pack_evidence({method: evidence.crop_rgb(core, size, patch_mask)}, notes)


@lru_cache(maxsize=4)
def read_lidar_response(source, _mtime_ns, count, size, pixel_m, left, top):
    with np.load(source, allow_pickle=False) as tile:
        xyz = tile["points_xyz_m"]
        sweep = tile["sweep_index"]
        time = tile["acquisition_time_s"]
        pavement = tile["surface_candidate"]
    if xyz.shape != (count, 3) or any(values.shape != (count,) for values in (sweep, time, pavement)):
        raise ValueError("LiDAR dimensions disagree with the tile index")
    keep = pavement.astype(bool) & np.isfinite(xyz).all(axis=1) & np.isfinite(time)
    spec = {"size_px": size, "first_returns": count, "pixel_size_m": pixel_m,
            "local_upper_left_corner_xy_m": (left, top)}
    if not keep.any():
        notes = ["No LiDAR returns in this patch." if not count else "No usable pavement-candidate returns here."]
        return None, None, notes
    responses, spacing = lidar_responses(xyz[keep].astype(np.float64), sweep[keep], time[keep], spec)
    intensity, _ = tile_line_responses(source, spec)
    notes = ["LiDAR references use pavement-candidate returns within this tile."]
    if spacing is not None and spacing > .05:
        notes.append(f"XY probes are {1000 * spacing:.0f} mm apart. Review the 50 mm scale along sweeps.")
    return responses, intensity, notes


@lru_cache(maxsize=8)
def review_lidar(source, mtime_ns, count, size, pixel_m, left, top, method="lidar", thresholds=None):
    responses, intensity, notes = read_lidar_response(source, mtime_ns, count, size, pixel_m, left, top)
    families = ("relief", "steps") if method == "lidar" else (method,)
    if responses is None:
        empty = np.full((size, size), np.nan, np.float32)
        zeros = np.zeros((size, size), np.int32)
        return pack_evidence({family: Evidence(empty, zeros, zeros) for family in families}, notes)
    results = {}
    for family in families:
        settings = default_thresholds(family) if thresholds is None else dict(thresholds)
        evidence = lidar_proposals(responses, family, settings)
        evidence.fields["intensity"] = intensity
        results[family] = evidence
    return pack_evidence(results, notes)


@lru_cache(maxsize=12)
def review_patch(path, count, _mtime_ns):
    """Read original return samples and cache results for the current export."""
    with np.load(path, allow_pickle=False) as tile:
        xyz = tile["points_xyz_m"]
        sweep = tile["sweep_index"]
        time = tile["acquisition_time_s"]
        pavement = tile["surface_candidate"]
    if xyz.shape != (count, 3) or any(values.shape != (count,) for values in (sweep, time, pavement)):
        raise ValueError("LiDAR dimensions disagree with the tile index")
    keep = pavement.astype(bool) & np.isfinite(xyz).all(axis=1) & np.isfinite(time)
    xyz = xyz[keep].astype(np.float64)
    return detect_shapes(xyz[:, :2], xyz[:, 2] * 1000, sweep[keep], time[keep])
