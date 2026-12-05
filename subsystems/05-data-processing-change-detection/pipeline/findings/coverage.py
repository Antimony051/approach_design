"""Export provisional per-type sampling maps on a 20 mm metric grid."""

import cv2
import numpy as np
from scipy import ndimage

from alignment.registration import registered_times
from .context import photo_grid
from .photo import edge_psf
from .slope import slope_coverage
from .spatial import disk, grid_for, polygon


STEP_M = .020
FLAGS = {
    "NO_LIDAR_COVERAGE": 1,
    "NO_IMAGE_COVERAGE": 2,
    "IMAGE_RESOLUTION_LIMITED": 4,
    "IMAGE_BLUR": 8,
    "REGISTRATION_UNVERIFIED": 16,
    "OPERATOR_CHECK_UNAVAILABLE": 32,
    "INCIDENCE_LIMITED": 64,
    "LIDAR_ONLY_AREA": 128,
    "POSE_LOW_CONFIDENCE": 256,
    "LIDAR_TELEGRAM_GAP": 512,
    "MULTIVIEW_UNAVAILABLE": 1024,
}
FLOORS = {
    "depression": "50 × 50 mm, 8 mm deep",
    "raised_area": "50 × 50 mm, 8 mm high",
    "vertical_step": "6.4 mm over 0.10 m",
    "crack": "0.20 m long, two image pixels wide",
    "pothole": "0.15 m plan dimension and a locally supported LiDAR depression",
}


def bounds(canvas):
    image = canvas.grid
    xy = canvas.returns.xyz[:, :2]
    x0, y0 = image.local([0, image.height])
    x1, y1 = image.local([image.width, 0])
    if len(xy):
        x0, y0 = np.minimum([x0, y0], xy.min(axis=0) - STEP_M / 2)
        x1, y1 = np.maximum([x1, y1], xy.max(axis=0) + STEP_M / 2)
    return x0, y0, x1, y1


def sweep_counts(grid, rows, cols, sweep, held):
    """Count each sweep once in each 50 mm disk, including pose-reserved counts."""
    nx = grid.width
    offsets = np.argwhere(disk(.05 / grid.step)) - int(np.ceil(.05 / grid.step))
    rr, cc = offsets.T
    counts = np.zeros(grid.height * nx, np.uint32)
    reserved = counts.copy()
    starts = np.r_[0, np.flatnonzero(np.diff(sweep)) + 1, len(sweep)]
    for lo, hi in zip(starts[:-1], starts[1:]):
        if lo == hi:
            continue
        cells = np.unique(rows[lo:hi] * nx + cols[lo:hi])
        a, b = np.divmod(cells, nx)
        r, c = a[:, None] + rr, b[:, None] + cc
        good = (r >= 0) & (c >= 0) & (r < grid.height) & (c < nx)
        ids = np.unique((r * nx + c)[good])
        counts[ids] += 1
        if held[lo:hi].all():
            reserved[ids] += 1
    return counts.reshape(grid.shape), reserved.reshape(grid.shape)


def photo_sampling(canvas, target):
    photo = np.zeros(target.shape, bool)
    sharpness = np.zeros(target.shape, np.float32)
    contrast = np.zeros(target.shape, np.float32)
    fwhm = np.full(target.shape, np.nan, np.float32)
    stride = 150
    for r0 in range(0, target.height, stride):
        for c0 in range(0, target.width, stride):
            r1, c1 = min(target.height, r0 + stride), min(target.width, c0 + stride)
            left, top = target.local([c0, r0])
            right, bottom = target.local([c1, r1])
            gray, valid, grid, _ = photo_grid(canvas, (left-.06, bottom-.06, right+.06, top+.06))
            if not np.any(valid):
                continue
            pan = gray.astype(np.float32)
            reference = cv2.GaussianBlur(pan, (0, 0), 1.15)
            energy = ndimage.uniform_filter(np.where(valid, (pan-reference) ** 2, 0.), size=9)
            weight = ndimage.uniform_filter(valid.astype(np.float32), size=9)
            sharp = np.sqrt(np.maximum(energy, 0) / np.maximum(weight, .01))
            local_range = ndimage.maximum_filter(pan, 9) - ndimage.minimum_filter(pan, 9)
            r, c = np.indices((r1-r0, c1-c0))
            xy = target.local(np.column_stack((c.ravel() + c0 + .5, r.ravel() + r0 + .5)))
            row, col, _ = grid.cells(xy)
            zone = np.s_[r0:r1, c0:c1]
            this = valid[row, col].reshape(r.shape)
            photo[zone] = this
            sharpness[zone] = np.where(this, sharp[row, col].reshape(r.shape), 0)
            contrast[zone] = np.where(this, local_range[row, col].reshape(r.shape), 0)
            # Estimate the edge-spread PSF on small native-GSD neighborhoods.
            radius = 30
            for j in range(r0, r1, radius):
                for i in range(c0, c1, radius):
                    q, p = min(r1, j+radius), min(c1, i+radius)
                    valid_cells = photo[j:q, i:p]
                    if valid_cells.mean() < .65:
                        continue
                    x0, y1 = target.local([i, j])
                    x1, y0 = target.local([p, q])
                    native = canvas.image[canvas.grid.window((x0, y0, x1, y1))]
                    if not native.size or min(native.shape[:2]) < 12:
                        continue
                    gray_native = cv2.cvtColor(native, cv2.COLOR_BGRA2GRAY)
                    aperture = edge_psf(gray_native) * 2.355 * canvas.grid.step * 1000
                    fwhm[j:q, i:p] = np.where(valid_cells, aperture, np.nan)
    median = np.median(sharpness[photo]) if photo.any() else 0.
    blur = photo & (sharpness < .32 * median) & (contrast < 16.)
    return photo, sharpness, contrast, blur, fwhm


def warning_polygons(mask, grid):
    """Trace contiguous warning areas of at least 0.01 m² for map overlays."""
    contours, hierarchy = cv2.findContours(mask.astype(np.uint8), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    polygons = []
    if hierarchy is None:
        return None
    links = hierarchy[0]
    for index, contour in enumerate(contours):
        if links[index, 3] >= 0 or cv2.contourArea(contour) * grid.step ** 2 < .01:
            continue
        outer = polygon(grid.local(cv2.approxPolyDP(contour, .75, True).reshape(-1, 2) + .5))
        rings = outer["coordinates"]
        child = links[index, 2]
        while child >= 0:
            curve = cv2.approxPolyDP(contours[child], .75, True).reshape(-1, 2)
            if len(curve) >= 3 and cv2.contourArea(contours[child]) * grid.step ** 2 >= .01:
                rings.extend(polygon(grid.local(curve + .5))["coordinates"])
            child = links[child, 0]
        if len(rings[0]) >= 4:
            polygons.append(rings)
    return {"type": "MultiPolygon", "coordinates": polygons} if polygons else None


def lidar_gap_mask(canvas, grid):
    gaps = canvas.metrics.get("capture_qa", {}).get("lidar_receive_gaps", [])
    mask = np.zeros(grid.shape, np.uint8)
    r = canvas.returns
    if not gaps or not len(r.xyz) or len(canvas.path_times) < 2:
        return mask.astype(bool)
    starts = np.r_[0, np.flatnonzero(np.diff(r.sweep)) + 1]
    stops = np.r_[starts[1:], len(r.sweep)]
    scan_times = .5 * (r.time[starts] + r.time[stops-1])
    order = np.argsort(scan_times)
    path = canvas.path_tree.data
    pt = canvas.path_times

    def position(t):
        return np.column_stack([np.interp(t, pt, coord) for coord in path.T])

    def swath(index):
        span = slice(starts[index], stops[index])
        xyz = r.xyz[span, :2]
        if r.sensor_cross is not None and len(xyz):
            ranks = np.argsort(r.sensor_cross[span])
            xy = xyz[ranks[np.rint(np.array([.02, .98]) * (len(xyz) - 1)).astype(int)]]
        else:
            xy = xyz[[0, -1]]
        return xy - position([scan_times[index]])[0]

    for event in gaps:
        a, b = max(pt[0], event["start_s"]), min(pt[-1], event["end_s"])
        if b <= a or event["duration_s"] <= .10:
            continue
        ix = np.searchsorted(scan_times[order], [a, b])
        left = swath(order[max(0, ix[0]-1)])
        right = swath(order[min(len(order)-1, ix[1])])
        times = np.linspace(a, b, max(2, int(np.ceil((b-a)/.04))+1))
        frac = (times-a) / (b-a)
        extent = position(times)[:, None, :] + (1-frac[:, None, None]) * left + frac[:, None, None] * right
        coords = np.concatenate((extent[:, 0], extent[::-1, 1]))
        cv2.fillPoly(mask, [np.rint(grid.pixels(coords) - .5).astype(np.int32)], 1)
    return mask.astype(bool)


def build_coverage(canvas, context, has_detections, output, slopes=None, profile=None):
    grid = grid_for(bounds(canvas), STEP_M)
    r = canvas.surface
    row, col, ok = grid.cells(r.xyz[:, :2])
    rows, cols = row[ok], col[ok]
    count = np.bincount(rows * grid.width + cols, minlength=grid.height * grid.width).reshape(grid.shape)
    kernel = disk(.05 / grid.step).astype(np.int32)
    first_returns = ndimage.convolve(count, kernel, mode="constant")
    occupied = ndimage.convolve((count > 0).astype(np.int32), kernel, mode="constant") / kernel.sum()
    tracks = r.track[ok]
    order = np.argsort(tracks, kind="stable")
    sweeps, withheld = sweep_counts(grid, rows[order], cols[order], tracks[order], r.held[ok][order])
    photo, sharpness, contrast, blur, psf_fwhm = photo_sampling(canvas, grid)
    surveyed = cv2.erode(photo.astype(np.uint8), disk(.030 / grid.step).astype(np.uint8),
                         borderType=cv2.BORDER_CONSTANT, borderValue=0).astype(bool)
    lidar_only = (count > 0) & ~photo
    full_extent = (count > 0) | photo
    noise, nadir = canvas.incidence_noise(r)
    distant = np.zeros(grid.shape, bool)
    if nadir is not None:
        bins = np.bincount(rows * grid.width + cols, weights=(noise[ok] > 1.5 * nadir),
                           minlength=grid.height * grid.width).reshape(grid.shape)
        distant = (count > 0) & (2 * bins > count)
    gaps = lidar_gap_mask(canvas, grid) & photo
    lidar_limited = (sweeps < 3) | (occupied < .70)
    sy, sx = np.nonzero(surveyed)
    survey_points = grid.local(np.column_stack((sx+.5, sy+.5)))
    frame_counts = np.zeros(grid.shape, np.uint16)
    if canvas.provenance is not None:
        mr, mc, visible = canvas.grid.cells(survey_points)
        frame_counts[sy[visible], sx[visible]] = canvas.provenance["frame_count"][mr[visible], mc[visible]]
    registration = np.full(grid.shape, context.registration["status"] == "verified")
    pose_low = np.zeros(grid.shape, bool)
    if canvas.path_tree is not None and (context.registration.get("segments") or canvas.low_quality_frames.any()):
        nearest = canvas.path_tree.query(survey_points)[1]
        registration[sy, sx] = registered_times(context.registration, canvas.path_times)[nearest]
        pose_low[sy, sx] = canvas.low_quality_frames[nearest]
    min_width = np.where(surveyed, np.fmax(2 * canvas.grid.step * 1000, psf_fwhm), np.nan).astype(np.float32)
    width_screen = (profile or {}).get("crack", {}).get("coverage_width_mm", 20)
    warnings = {
        "NO_LIDAR_COVERAGE": lidar_limited,
        "NO_IMAGE_COVERAGE": ~photo,
        "IMAGE_RESOLUTION_LIMITED": min_width > width_screen,
        "IMAGE_BLUR": blur,
        "REGISTRATION_UNVERIFIED": ~registration,
        "OPERATOR_CHECK_UNAVAILABLE": np.full(grid.shape, context.operator is not None and context.frames is None),
        "INCIDENCE_LIMITED": distant,
        "LIDAR_ONLY_AREA": lidar_only,
        "POSE_LOW_CONFIDENCE": pose_low,
        "LIDAR_TELEGRAM_GAP": gaps,
        "MULTIVIEW_UNAVAILABLE": (frame_counts < 2) | ~registration,
    }
    depression_checks = ("NO_LIDAR_COVERAGE", "INCIDENCE_LIMITED", "POSE_LOW_CONFIDENCE", "LIDAR_TELEGRAM_GAP")
    checks = {
        "depression": depression_checks,
        "raised_area": ("NO_LIDAR_COVERAGE", "NO_IMAGE_COVERAGE", "REGISTRATION_UNVERIFIED",
                        "OPERATOR_CHECK_UNAVAILABLE", "INCIDENCE_LIMITED", "POSE_LOW_CONFIDENCE", "LIDAR_TELEGRAM_GAP"),
        "vertical_step": ("NO_LIDAR_COVERAGE", "NO_IMAGE_COVERAGE", "REGISTRATION_UNVERIFIED",
                           "OPERATOR_CHECK_UNAVAILABLE", "INCIDENCE_LIMITED", "POSE_LOW_CONFIDENCE", "LIDAR_TELEGRAM_GAP"),
        "crack": ("NO_IMAGE_COVERAGE", "IMAGE_RESOLUTION_LIMITED", "IMAGE_BLUR",
                  "POSE_LOW_CONFIDENCE", "MULTIVIEW_UNAVAILABLE"),
        "pothole": depression_checks,
    }
    px_area = grid.step ** 2
    summary = {"grid": grid.metadata(), "surveyed_area_m2": round(surveyed.sum() * px_area, 5),
               "lidar_image_union_area_m2": round(full_extent.sum() * px_area, 5),
               "lidar_only_area_m2": round(lidar_only.sum() * px_area, 5),
               "state": "provisional", "flags": FLAGS,
               "image_pixel_size_m": canvas.grid.step,
               "crack_width_screen_mm": width_screen, "network_boxes_imported": has_detections,
               "types": {}, "warnings": []}
    arrays = {"x0_m": grid.left, "y0_m": grid.top, "grid_m": grid.step, "surveyed": surveyed,
              "sweeps_in_50mm": sweeps, "pose_withheld_sweeps_in_50mm": withheld,
              "independent_tracks_in_50mm": sweeps,
              "returns_in_50mm": first_returns, "occupied_fraction_in_50mm": occupied.astype(np.float32),
              "image_valid": photo, "image_sharpness": sharpness, "image_luminance_range": contrast,
              "lidar_only_area": lidar_only, "incidence_limited": distant}
    arrays["lidar_telegram_gap"] = gaps
    arrays["min_resolvable_width_mm"] = min_width
    arrays["image_psf_fwhm_mm"] = psf_fwhm
    arrays["multiview_frames"] = frame_counts
    target = output / "coverage"
    target.mkdir()
    for kind, fields in checks.items():
        reasons = np.zeros(grid.shape, np.uint16)
        for code in fields:
            reasons[surveyed & warnings[code]] |= FLAGS[code]
        sufficient = surveyed & (reasons == 0)
        arrays[kind] = reasons
        tint = np.zeros((*grid.shape, 4), np.uint8)
        tint[sufficient] = [177, 174, 52, 86]
        tint[surveyed & ~sufficient] = [75, 129, 249, 133]
        relative = f"coverage/{kind}.png"
        if not cv2.imwrite(str(output / relative), tint):
            raise OSError(f"Could not write {relative}")
        summary["types"][kind] = {
            "reporting_floor": FLOORS[kind],
            "sampling_screen_area_m2": round(sufficient.sum() * px_area, 5),
            "validated_assessable_area_m2": None,
            "file": relative,
        }
    for code, check in warnings.items():
        region = check if code == "LIDAR_ONLY_AREA" else surveyed & check
        if region.any():
            summary["warnings"].append({"code": code, "area_m2": round(region.sum() * px_area, 5),
                                        "geometry_local_m": warning_polygons(region, grid)})
    if slopes:
        slope_arrays, slope_layer = slope_coverage(slopes, output)
        arrays.update(slope_arrays)
        summary["types"]["steep_slope"] = slope_layer
    np.savez_compressed(output / "coverage.npz", **arrays)
    return summary
