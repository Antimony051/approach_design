"""Review-ready raster and candidates from LiDAR scan geometry."""

import base64
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass
class LegacyCloud:
    time_s: np.ndarray
    angle_deg: np.ndarray
    cross_m: np.ndarray
    down_m: np.ndarray
    valid: np.ndarray
    source_vertices: int
    encoded_speed_mps: float


def read_quicklook_cloud(path, angle_limit_deg):
    """Recover time and scan geometry from the project's downsampled quicklook PLY."""
    with Path(path).open("rb") as cloud:
        header = []
        for _ in range(24):
            line = cloud.readline(4096).strip().decode("ascii")
            if not line:
                raise ValueError("truncated quicklook PLY header")
            if line == "end_header":
                break
            header.append(line)
        else:
            raise ValueError("unsupported quicklook PLY header")
        properties = [line for line in header if line.startswith("property ")]
        elements = [line for line in header if line.startswith("element ")]
        speed = re.search(r"ASSUMED speed ([0-9.eE+-]+) m/s \* time", "\n".join(header))
        if (header[:2] != ["ply", "format binary_little_endian 1.0"] or
                properties != ["property float x", "property float y", "property float z"] or
                len(elements) != 1 or not elements[0].startswith("element vertex ") or not speed):
            raise ValueError("expected PaveWatch quicklook PLY with encoded time and (x, down, cross)")
        speed = float(speed[1])
        if not math.isfinite(speed) or speed <= 0:
            raise ValueError("quicklook PLY needs a positive encoded speed to recover elapsed time")
        count = int(elements[0].split()[-1])
        offset = cloud.tell()
        if count < 1 or Path(path).stat().st_size - offset != count * 12:
            raise ValueError("quicklook PLY vertex count does not match the file size")
        vertices = np.fromfile(cloud, dtype="<f4", count=count * 3).reshape(count, 3)

    encoded_time, down, cross = vertices.T
    if not np.isfinite(vertices).all() or np.any(np.diff(encoded_time) < 0):
        raise ValueError("quicklook PLY needs finite points in nondecreasing scan order")
    starts = np.r_[True, np.diff(encoded_time) > 0]
    elapsed = encoded_time[starts].astype(np.float64) / speed
    elapsed -= elapsed[0]
    scan_index = np.cumsum(starts) - 1
    angle = np.degrees(np.arctan2(cross, down))
    angular_step = 0.25  # The recorded 50 Hz profile, with quantized Compact azimuth.
    half_columns = int(angle_limit_deg / angular_step)
    beam_number = np.rint(angle / angular_step).astype(int)
    keep = ((down > 0) & (np.abs(beam_number) <= half_columns) &
            (np.abs(angle - beam_number * angular_step) < 0.03))
    shape = (len(elapsed), 2 * half_columns + 1)
    grid_index = (scan_index[keep], beam_number[keep] + half_columns)
    down_m = np.full(shape, np.nan, dtype=np.float32)
    cross_m = np.full_like(down_m, np.nan)
    down_m[grid_index] = down[keep]
    cross_m[grid_index] = cross[keep]
    valid = np.isfinite(down_m)
    if not valid.any():
        raise ValueError("no LiDAR returns on the field run's 0.25° angular grid inside the ROI")
    return LegacyCloud(elapsed, np.arange(-half_columns, half_columns + 1) * angular_step,
                       cross_m, down_m, valid, count, speed)


def regrid(cross_m, valid, cross_grid_m):
    """Map each raster cell to a measured beam within half a cell, leaving holes."""
    nearest = np.full((len(cross_m), len(cross_grid_m)), -1, dtype=np.int32)
    half_cell = (cross_grid_m[1] - cross_grid_m[0]) / 2
    for i, (cross, mask) in enumerate(zip(cross_m, valid)):
        beam = np.flatnonzero(mask & np.isfinite(cross))
        if beam.size == 0:
            continue
        beam = beam[np.argsort(cross[beam])]
        x = cross[beam]
        right = np.searchsorted(x, cross_grid_m).clip(0, len(x) - 1)
        left = (right - 1).clip(0, None)
        index = np.where(np.abs(x[left] - cross_grid_m) < np.abs(x[right] - cross_grid_m),
                         left, right)
        observed = np.abs(x[index] - cross_grid_m) <= half_cell + 1e-8
        nearest[i, observed] = beam[index[observed]]
    return nearest


def grid_values(values, beam_index):
    gathered = np.take_along_axis(values, np.maximum(beam_index, 0), axis=1)
    return np.where(beam_index >= 0, gathered, np.nan)


def cross_section_residual(height_m, cross_m):
    """Remove a robust linear background for localized candidate screening."""
    # Compare sections of the swath so a densely sampled corner cannot define the plane.
    bands = np.array_split(np.arange(len(cross_m)), 9)
    left, right = np.triu_indices(len(bands), 1)
    residual = np.full_like(height_m, np.nan)
    for i, row in enumerate(height_m):
        medians = np.full(len(bands), np.nan)
        centers = np.full(len(bands), np.nan)
        for j, band in enumerate(bands):
            points = band[np.isfinite(row[band])]
            if len(points) >= 2:
                medians[j] = np.median(row[points])
                centers[j] = np.median(cross_m[points])
        supported = np.isfinite(centers)
        if (supported.sum() < 5 or
                np.ptp(centers[supported]) < 0.5 * np.ptp(cross_m)):
            continue
        slopes = (medians[right] - medians[left]) / (centers[right] - centers[left])
        slope = np.nanmedian(slopes)
        intercept = np.nanmedian(medians - slope * centers)
        residual[i] = row - (intercept + slope * cross_m)
    return residual


def find_candidates(time_s, cross_m, height_m, station_m, clock_segment, *,
                    threshold_m, max_gap_s):
    """Group supported above/below-reference returns; coordinates stay local."""
    import cv2

    x_step = cross_m[1] - cross_m[0]
    breaks = np.r_[0, np.flatnonzero((np.diff(time_s) > max_gap_s) |
                                    (np.diff(clock_segment) != 0)) + 1, len(time_s)]
    candidates = []
    for start, stop in zip(breaks[:-1], breaks[1:]):
        values = height_m[start:stop]
        for sign, kind in [(1, "above local baseline"), (-1, "below local baseline")]:
            supported = np.isfinite(values) & (values * sign >= threshold_m)
            count, labels, boxes, _ = cv2.connectedComponentsWithStats(
                supported.astype(np.uint8), connectivity=8
            )
            for label in range(1, count):
                col, row, width, duration, samples = map(int, boxes[label])
                if duration < 3 or width < 3 or samples < 8:
                    continue
                rows = slice(row, row + duration)
                columns = slice(col, col + width)
                match = labels[rows, columns] == label
                peak_rect = np.where(match, values[rows, columns] * sign, -np.inf)
                peak_row, peak_col = np.unravel_index(np.argmax(peak_rect), peak_rect.shape)
                peak = float(peak_rect[peak_row, peak_col] * sign)
                station = station_m[start + row:start + row + duration, columns][match]
                station_peak = station_m[start + row + peak_row, col + peak_col]
                candidates.append({
                    "kind": kind, "peak_mm": round(1000 * peak, 1),
                    "start_s": float(time_s[start + row]),
                    "end_s": float(time_s[start + row + duration - 1]),
                    "peak_time_s": float(time_s[start + row + peak_row]),
                    "cross_min_m": float(cross_m[col] - x_step / 2),
                    "cross_max_m": float(cross_m[col + width - 1] + x_step / 2),
                    "peak_cross_m": float(cross_m[col + peak_col]),
                    "peak_station_m": float(station_peak) if np.isfinite(station_peak) else None,
                    "observation_cells": samples,
                    "scans": int(np.count_nonzero(np.any(match, axis=1))),
                    "station_coverage": float(np.isfinite(station).mean()),
                })
    candidates.sort(key=lambda row: (-abs(row["peak_mm"]), row["start_s"]))
    for i, candidate in enumerate(candidates, 1):
        candidate["id"] = i
    return candidates


def json_compatible(value):
    """Convert NumPy values and non-finite diagnostics for strict JSON."""
    if isinstance(value, dict):
        return {str(k): json_compatible(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_compatible(v) for v in value]
    if isinstance(value, np.ndarray):
        return json_compatible(value.tolist())
    if isinstance(value, np.generic):
        return json_compatible(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def write_review(path, report, time_s, cross_m, raw_m, corrected_m, *, residual_m, deskew_m, trace, flow):
    """Build a self-contained review, with bounded scan rows for browser use."""
    rows = np.arange(len(time_s))
    if len(rows) > 3600:
        selected = np.linspace(0, len(rows) - 1, 3600).astype(int)
        peaks = [np.searchsorted(time_s, c["peak_time_s"]) for c in report["candidates"][:100]]
        edges = np.flatnonzero(np.diff(time_s) > report["max_gap_s"])
        rows = np.unique(np.r_[selected, peaks, edges, edges + 1]).astype(int).clip(0, len(rows) - 1)

    def pack(grid, scale=1000):
        quantized = np.rint(grid[rows] * scale)
        quantized = np.where(np.isfinite(quantized), quantized.clip(-32767, 32767), -32768)
        return base64.b64encode(quantized.astype("<i2").tobytes()).decode("ascii")

    payload = json_compatible({
        **report, "times": time_s[rows], "cross": cross_m, "raw": pack(raw_m),
        "corrected": pack(corrected_m), "residual": pack(residual_m),
        "deskew": pack(deskew_m, scale=100_000) if np.isfinite(deskew_m).any() else None,
        "trace": {k: v[rows] for k, v in trace.items()}, "flow": flow,
    })
    template = Path(__file__).with_name("surface_review.html").read_text()
    serialized = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    serialized = serialized.replace("<", "\\u003c").replace("&", "\\u0026")
    Path(path).write_text(template.replace("/* REPORT_DATA */", serialized), encoding="utf-8")
