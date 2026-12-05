"""Fit absolute pavement slopes on supported metric windows."""

import cv2
import numpy as np
from scipy.ndimage import label

from .associate import Hypothesis
from .decide import status_for
from .geometry import Refit, measured, result, scatter
from .observations import Observation
from .spatial import Footprint, disk, grid_for


SIZES = (.3, .6, 1.2)
TILT_PERCENT = 1.75
FIELDS = ("slope_percent", "running_slope_percent", "cross_slope_percent",
          "direction_deg", "uncertainty_percent", "residual_mm", "covered_fraction")


def eligible_returns(canvas, hypotheses, profile):
    sample = canvas.surface
    image = canvas.grid
    zone = (*image.local([0, image.height]), *image.local([image.width, 0]))
    survey = grid_for(zone, .02)
    valid = (canvas.resample(survey)[:, :, 3] >= 252).astype(np.uint8)
    valid = cv2.erode(valid, disk(.03 / survey.step).astype(np.uint8),
                      borderType=cv2.BORDER_CONSTANT, borderValue=0)
    row, col, inside = survey.cells(sample.xyz[:, :2])
    usable = np.zeros(len(sample.xyz), bool)
    usable[inside] = valid[row[inside], col[inside]] != 0
    usable &= ~sample.risk
    for item in hypotheses:
        outline = item.fit.footprint
        if (item.type not in ("depression", "raised_area", "pothole") or outline is None
                or status_for(item, profile)[0] == "rejected"):
            continue
        center = np.asarray(item.fit.centroid[:2])
        grid = outline.grid
        radius = .5 * np.hypot(grid.width, grid.height) * grid.step
        indices = canvas.nearby(center, radius)
        usable[indices] &= ~outline.membership(sample.xyz[indices, :2])
    return usable


def window_fit(canvas, center, width, usable):
    sample = canvas.surface
    source = canvas.nearby(center, width / np.sqrt(2))
    offset = sample.xyz[source, :2] - center
    inside = (abs(offset) < width / 2).all(axis=1) & usable[source]
    source, offset = source[inside], offset[inside]
    if len(source) < 12 or len(np.unique(sample.track[source])) < 3:
        return None
    resolution = .02
    cells = np.floor((offset + width / 2) / resolution).astype(int)
    n_side = int(round(width / resolution))
    ids, pairs = np.unique(cells[:, 0] * n_side + cells[:, 1], return_inverse=True)
    covered = len(ids) / n_side**2
    if covered < .70:
        return None
    counts = np.bincount(pairs)
    means = np.column_stack([np.bincount(pairs, weights=col) / counts
                             for col in (offset[:, 0], offset[:, 1], sample.xyz[source, 2])])
    design = np.column_stack((np.ones(len(means)), means[:, :2]))
    plane = np.linalg.lstsq(design, means[:, 2], rcond=None)[0]
    residual = scatter(means[:, 2] - design @ plane)
    horizontal = plane[1:]
    magnitude = float(np.linalg.norm(horizontal) * 100)
    tilt = np.hypot(TILT_PERCENT, 100 * residual / (width * np.sqrt(len(means) / 12)))
    direction = np.rad2deg(np.arctan2(-horizontal[1], -horizontal[0])) % 360
    travel = canvas.travel_direction(center)
    running, cross = (np.nan, np.nan) if travel is None else (
        100 * horizontal @ travel, 100 * horizontal @ (travel[::-1] * [-1., 1.]))
    return (magnitude, running, cross, direction, tilt, residual * 1000, covered), plane, source


def slope_windows(canvas, hypotheses, profile):
    image = canvas.grid
    bounds = (*image.local([0, image.height]), *image.local([image.width, 0]))
    usable = eligible_returns(canvas, hypotheses, profile)
    coverage, summaries, findings = {}, {}, []
    for width in SIZES:
        grid = grid_for(bounds, width / 2)
        row, col = np.indices(grid.shape)
        xy = grid.local(np.column_stack((col.ravel() + .5, row.ravel() + .5)))
        sampled = canvas.resample(grid)[:, :, 3].ravel() >= 252
        layers = np.full((len(FIELDS), *grid.shape), np.nan, np.float32)
        for index in np.flatnonzero(sampled):
            center = xy[index]
            measurement = window_fit(canvas, center, width, usable)
            if measurement is not None:
                y, x = np.unravel_index(index, grid.shape)
                layers[:, y, x] = measurement[0]
        names = dict(zip(FIELDS, layers))
        key = str(round(width * 100))
        coverage[key] = (grid, names)
        valid = np.isfinite(layers[0])
        summaries[key] = {"window_m": width, "windows": int(valid.sum()),
                          "median_percent": float(np.median(layers[0][valid])) if valid.any() else None,
                          "p95_percent": float(np.quantile(layers[0][valid], .95)) if valid.any() else None}
        if width != .6:
            continue
        significant = layers[0] - 2 * layers[4] > profile["steep_slope"]["slope_percent"]
        patches, total = label(significant)
        for i in range(1, total + 1):
            mask = patches == i
            footprint = Footprint(grid, mask)
            shape = footprint.outline()
            points = footprint.points()
            central = points.mean(axis=0)
            index = int(np.argmin(np.linalg.norm(points-central, axis=1)))
            representative = points[index]
            checked, plane, source = window_fit(canvas, representative, width, usable)
            fitted = {}
            for field, layer in names.items():
                values = layer[mask]
                values = values[np.isfinite(values)]
                if not len(values):
                    continue
                median = float(np.median(values))
                unit = "°" if field == "direction_deg" else "mm" if field == "residual_mm" else (
                    "fraction" if field == "covered_fraction" else "%")
                uncertainty = float(np.median(layers[4][mask])) if field.endswith("_slope_percent") or field == "slope_percent" else None
                fitted[field] = measured(median, unit, uncertainty, "Median of supported 0.6 m plane fits", approximate=True)
            fitted["area_m2"] = measured(mask.sum() * grid.step**2, "m²", None, "Connected slope window centers")
            tangent = -plane[1:] / np.linalg.norm(plane[1:])
            offsets = canvas.surface.xyz[source, :2] - representative
            along = offsets @ tangent
            across = abs(offsets @ (tangent[::-1] * [-1., 1.])) < .035
            selected = np.flatnonzero(across)
            selected = selected[np.argsort(along[selected], kind="stable")]
            height = canvas.surface.xyz[source[selected], 2] - plane[0]
            section = {"distance_mm": (along[selected] * 1000).tolist(), "height_mm": (height * 1000).tolist(),
                       "reference_mm": (-along[selected] * np.linalg.norm(plane[1:]) * 1000).tolist(),
                       "held": canvas.surface.held[source[selected]].tolist()}
            observation = Observation(f"slope:{i:05d}", "plane_windows", "steep_slope", shape,
                                      tuple(central), fitted["slope_percent"]["value"],
                                      {"window_m": .6, "windows": int(mask.sum())})
            checks = {}
            if canvas.pose_low(canvas.time_at(representative)):
                checks["pose"] = result("unknown", "POSE_LOW_CONFIDENCE")
            refit = Refit(shape, [*central.tolist(), float(plane[0])], fitted,
                          support={"slope_windows": int(mask.sum())}, checks=checks, section=section)
            findings.append(Hypothesis("steep_slope", [observation], refit,
                                       interpretation={"label": "steep_slope", "basis": ["0.6 m pavement plane fits"]}))
    return findings, coverage, summaries


def slope_coverage(coverage, output):
    arrays = {}
    for width, (grid, layers) in coverage.items():
        arrays.update({f"slope_{width}cm_{name}": values for name, values in layers.items()})
        arrays[f"slope_{width}cm_grid"] = np.array([grid.left, grid.top, grid.step])
    if not coverage:
        return arrays, None
    grid, layers = coverage["60"]
    magnitude = layers["slope_percent"]
    valid = np.isfinite(magnitude)
    rgba = np.zeros((*grid.shape, 4), np.uint8)
    symbol = cv2.applyColorMap(np.rint(np.clip(np.nan_to_num(magnitude) / 15, 0, 1) * 255).astype(np.uint8),
                               cv2.COLORMAP_TURBO)
    rgba[:, :, :3] = symbol
    rgba[:, :, 3] = valid * 155
    path = "coverage/steep_slope.png"
    if not cv2.imwrite(str(output / path), rgba):
        raise OSError(f"Could not write {path}")
    return arrays, {"reporting_floor": "0.6 m windows with slope above the profile floor after uncertainty",
                    "sampling_screen_area_m2": float(np.count_nonzero(valid) * grid.step**2),
                    "validated_assessable_area_m2": None, "file": path, "grid": grid.metadata()}
