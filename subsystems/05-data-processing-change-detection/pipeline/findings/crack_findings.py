"""Assemble camera traces, raw-frame checks and pavement faulting."""

from concurrent.futures import ThreadPoolExecutor
import time

import cv2
import numpy as np

from pavement.sweep_features import weights_by_support
from pavement.terrain_features import line_response, median_cells
from .associate import Hypothesis
from .crack_detect import CHANNELS, WIDE_DARK_L, detect
from .crack_graph import crack_networks
from .crack_measure import CENTERED_RETRY_SPACING_S, MIN_PERSISTENCE, RAW_WIDE_CHANNELS, CrackFrames
from .geometry import Refit, measured, result, step_station
from .observations import Observation
from .rate import value
from .spatial import bounds_of, coordinates, grid_for, line, polygon, sample_line


def length(points):
    return float(np.linalg.norm(np.diff(points, axis=0), axis=1).sum())


def split_segments(points, maximum=3.):
    distances = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
    count = max(1, int(np.ceil(distances[-1] / maximum)))
    for a, b in zip(np.linspace(0, distances[-1], count + 1)[:-1],
                    np.linspace(0, distances[-1], count + 1)[1:]):
        cut = np.r_[a, distances[(distances > a) & (distances < b)], b]
        yield np.column_stack([np.interp(cut, distances, values) for values in points.T])


def orientation(canvas, points):
    midpoint = points[len(points)//2]
    direction = points[-1] - points[0]
    tangent = canvas.travel_direction(midpoint)
    if tangent is None or np.linalg.norm(direction) < 1e-9:
        return None, None
    angle = float(np.rad2deg(np.arccos(np.clip(abs(direction @ tangent) /
                                             (np.linalg.norm(direction) * np.linalg.norm(tangent)), 0, 1))))
    return ("longitudinal" if angle <= 30 else "transverse" if angle >= 60 else "diagonal"), angle


class ContextMasks:
    def __init__(self, canvas, context):
        self.canvas = canvas
        self.polygons = [
            ("CONTEXT_FIXTURE", .050, .50, [item[0] for item in context.fixtures]),
            ("PAINT_EDGE", .020, .50, context.paint),
            ("DEBRIS", 0., .50, context.debris),
        ]
        self.polygons = [(code, margin, limit, [(bounds_of(ring), ring.astype(np.float32)) for ring in rings])
                         for code, margin, limit, rings in self.polygons]

    def evaluate(self, points):
        canvas = self.canvas
        samples = sample_line(points, canvas.grid.step)
        x0, y0, x1, y1 = bounds_of(samples)
        fractions, failed = {}, []
        for code, margin, threshold, polygons in self.polygons:
            hits = np.zeros(len(samples), bool)
            for (a, b, p, q), ring in polygons:
                if a - margin > x1 or b - margin > y1 or p + margin < x0 or q + margin < y0:
                    continue
                x, y = samples.T
                nearby = (x >= a - margin) & (x <= p + margin) & (y >= b - margin) & (y <= q + margin)
                hits[nearby] |= np.asarray([cv2.pointPolygonTest(ring, tuple(loc), True) >= -margin
                                            for loc in samples[nearby]], dtype=bool)
            fractions[code] = float(hits.mean())
            if fractions[code] > threshold:
                failed.append(code)
        provenance = canvas.provenance
        sources = []
        seam_fraction = None
        if provenance is not None:
            row, col, inside = canvas.grid.cells(samples)
            radius = [(dx, dy) for dx in range(-2, 3) for dy in range(-2, 3) if dx * dx + dy * dy <= 4]
            near = np.zeros(len(samples), bool)
            for dx, dy in radius:
                x, y = col + dx, row + dy
                ok = inside & (x >= 0) & (y >= 0) & (x < canvas.grid.width) & (y < canvas.grid.height)
                near[ok] |= provenance["seams"][y[ok], x[ok]]
            seam_fraction = float(near.mean())
            if seam_fraction > .60:
                failed.append("MOSAIC_SEAM")
            sources = np.unique(provenance["best_frame"][row[inside], col[inside]])
            sources = sources[sources >= 0].tolist()
        fractions["MOSAIC_SEAM"] = seam_fraction
        return failed, fractions, sources


def faulting(canvas, path):
    samples = sample_line(path, .050)
    tangent = np.gradient(samples, axis=0)
    normal = tangent[:, ::-1] * [-1, 1] / np.maximum(1e-9, np.linalg.norm(tangent, axis=1, keepdims=True))
    heights = []
    for point, axis in zip(samples, normal):
        returns = canvas.surface.select(canvas.nearby(point, .148))
        xyz = returns.xyz.astype(float)
        weight = weights_by_support(xyz[:, :2], returns.track)
        station = step_station(point, axis, xyz[:, :2], xyz[:, 2] * 1000, returns.sweep, returns.held, weight,
                               returns.track)
        if station is not None and station["side_scatter_mm"] <= getattr(canvas, "planarity_limit_mm", 3.):
            heights.append(station["height"])
    fraction = len(heights) / len(samples)
    return {"faulting_station_fraction": fraction,
            **({"faulting_median_mm": float(np.median(heights)), "faulting_max_mm": float(max(heights))}
               if fraction >= .60 else {})}


def intensity_attribute(canvas, path):
    extent = bounds_of(path)
    grid = grid_for((extent[0] - .17, extent[1] - .17, extent[2] + .17, extent[3] + .17), .020)
    midpoint = path.mean(axis=0)
    points = canvas.surface.select(canvas.nearby(midpoint, np.max(np.linalg.norm(path-midpoint, axis=1)) + .25))
    r, c, ok = grid.cells(points.xyz[:, :2])
    signal = points.intensity_normalized
    good = ok & (signal > 0) & np.isfinite(signal)
    if not good.any():
        return None
    field = median_cells(r[good] * grid.width + c[good], np.log(signal[good]).astype(np.float32), grid.shape)
    contrast = line_response(field[None, :])[0]
    row, col, _ = grid.cells(sample_line(path, .020))
    valid = contrast[row, col]
    valid = valid[np.isfinite(valid)]
    return round(float(np.expm1(np.median(valid)) * 100), 3) if len(valid) else None


def build_cracks(canvas, context, profile, block_m, jobs):
    begin = time.monotonic()
    paths, signal, detection_seconds, systems = detect(canvas, context, block_m, jobs)
    masks = ContextMasks(canvas, context)
    measurer = CrackFrames(canvas, context)
    pending, clean = [], []
    for i, (path, properties) in enumerate(paths, 1):
        if len(path) < 2 or length(path) < canvas.grid.step:
            continue
        source_id = f"C-{i:05d}"
        simplified = cv2.approxPolyDP(path.astype(np.float32), canvas.grid.step, False).reshape(-1, 2)
        if len(simplified) < 2:
            continue
        for j, segment in enumerate(split_segments(simplified), 1):
            status, fractions, sources = masks.evaluate(segment)
            props = {**properties, "length_m": length(segment), "context_fractions": fractions}
            if not status:
                clean.append((len(pending), segment))
            pending.append((source_id, j, segment, props, status, sources))
    cells = crack_networks([path for _, path in clean], canvas.photographed)
    members = {clean[i][0] for indices, *_ in cells for i in indices}
    floor = profile["crack"]["length_m"]

    def measure_one(pair):
        index, (group, number, path, props, failures, sources) = pair
        midpoint = sample_line(path, .010)
        midpoint = midpoint[len(midpoint) // 2]
        subtype, angle = orientation(canvas, path)
        props = {**props, "angle_to_travel_deg": angle}
        checks = {f"context_{i}": result("failed", code) for i, code in enumerate(failures)}
        support, views = {}, []
        measures = {"length_m": measured(props["length_m"], "m", 2 * canvas.grid.step,
                                          "Native-resolution camera centerline")}
        if not failures and (props["length_m"] >= floor or index in members):
            time = canvas.time_at(midpoint)
            check, width, support, views = measurer.inspect(
                path, props["polarity"], sources, time, channel=props["channel"], retry_centered=index in members)
            checks["multiview"] = check
            if canvas.pose_low(time) or any(canvas.pose_low(view["time_s"]) for view in support["views"]):
                checks["pose"] = result("unknown", "POSE_LOW_CONFIDENCE")
            measures.update(width)
            props["width_profile"] = support.get("width_profile", [])
            props["width_cv"] = support.get("width_cv")
            if check["state"] != "failed" and props["length_m"] >= floor:
                fissure = faulting(canvas, path)
                support.update(fissure)
                for key in ("faulting_median_mm", "faulting_max_mm"):
                    if key in fissure:
                        measures[key] = measured(fissure[key], "mm", None, "Offsets across planar LiDAR stations")
                props["lidar_intensity_line_percent"] = intensity_attribute(canvas, path)
        shape = line(path)
        observation = Observation(f"camera:{group}:{number:02d}", "camera_line", "crack", shape,
                                  tuple(midpoint), props["median_snr"], props)
        return Hypothesis("crack", [observation], Refit(shape, [*midpoint.tolist(), None], measures,
                                                       support, checks, views=views),
                          interpretation={"label": "crack", "subtype": subtype,
                                          "basis": ["directional camera centerline", "multi-view check"]},
                          group_id=group)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        hypotheses = list(pool.map(measure_one, enumerate(pending)))
    for i, (indices, polygons, subtype, area, spacing) in enumerate(cells, 1):
        network_id = f"N-{i:05d}"
        chosen = [hypotheses[clean[j][0]] for j in indices]
        passing = [h for h in chosen if h.fit.checks["multiview"]["state"] == "passed"]
        available = [h for h in chosen if h.fit.checks["multiview"]["state"] != "unknown"]
        lengths = [value(h.fit, "length_m") for h in chosen]
        supported = sum(value(h.fit, "length_m") for h in passing)
        reliable = supported >= .60 * sum(lengths)
        code = ("MULTIVIEW_PERSISTENT" if reliable else "NOT_MULTIVIEW_CONSISTENT"
                if available else "MULTIVIEW_UNAVAILABLE")
        check = result("passed" if reliable else "failed" if available else "unknown", code)
        if check["state"] != "failed":
            for h in chosen:
                h.member_of = network_id
        shape = {"type": "MultiPolygon", "coordinates": [polygon(ring)["coordinates"] for ring in polygons]}
        centroid = np.concatenate(polygons).mean(axis=0).tolist()
        measures = {"area_m2": measured(area, "m²", None, "Region of dense multi-directional cracking, 50 mm cells"),
                    "length_m": measured(sum(lengths), "m", None, "Sum of member crack centerlines"),
                    "density_m_per_m2": measured(sum(lengths) / area, "m/m²", None, "Member length divided by area"),
                    "mean_crack_spacing_m": measured(spacing, "m", None, "Twice the area divided by traced length")}
        o = Observation(f"camera:{network_id}", "camera_line", "crack_network", shape, tuple(centroid), None,
                        {"members": [h.observations[0].id for h in chosen], "regions": len(polygons)})
        hypotheses.append(Hypothesis("crack_network", [o],
                                     Refit(shape, [*centroid, None], measures, {"member_cracks": len(chosen)},
                                           {"multiview": check}),
                                     interpretation={"label": "crack_network", "subtype": subtype,
                                                     "basis": ["dense multi-directional camera cracks"]},
                                     group_id=network_id))
    return hypotheses, signal, {"detection_s": round(detection_seconds, 2), "total_s": round(time.monotonic()-begin, 2),
                                "traces": len(paths), "networks": len(cells), "systems": systems,
                                "min_persistence": MIN_PERSISTENCE,
                                "raw_wide_channels": [CHANNELS[i] for i in RAW_WIDE_CHANNELS],
                                "raw_wide_channels_when_dominant": [CHANNELS[WIDE_DARK_L]],
                                "network_frame_retry_spacing_s": CENTERED_RETRY_SPACING_S}


def attach_step_cracks(hypotheses, profile):
    from scipy.spatial import cKDTree
    from .decide import status_for

    steps = [h for h in hypotheses if h.type == "vertical_step" and status_for(h, profile)[0] != "rejected"]
    cracks = [h for h in hypotheses if h.type == "crack" and status_for(h, profile)[0] != "rejected"]
    if not steps or not cracks:
        return hypotheses
    samples = [sample_line(coordinates(h.fit.geometry), .010) for h in cracks]
    points = np.concatenate(samples)
    labels = np.repeat(np.arange(len(cracks)), list(map(len, samples)))
    tree = cKDTree(points)
    merged = set()
    for step in steps:
        path = sample_line(coordinates(step.fit.geometry), .010)
        distance, nearest = tree.query(path)
        if (distance <= .030).mean() < .50:
            continue
        index = int(np.bincount(labels[nearest[distance <= .030]]).argmax())
        crack = cracks[index]
        center = path[len(path) // 2]
        j = int(np.argmin(np.linalg.norm(samples[index] - center, axis=1)))
        axis = samples[index][min(j+2, len(samples[index])-1)] - samples[index][max(0,j-2)]
        direction = path[-1] - path[0]
        cos = abs(axis @ direction) / max(1e-8, np.linalg.norm(axis) * np.linalg.norm(direction))
        if cos < np.cos(np.deg2rad(20)):
            continue
        amplitude = value(crack.fit, "faulting_median_mm")
        if amplitude is not None and amplitude >= 6.4:
            step.fit.support["crack"] = {"geometry_local_m": crack.fit.geometry,
                                         "measurements": crack.fit.measurements, "group_id": crack.group_id}
            crack.member_of = step.observations[0].id
            step.related.extend(crack.observations)
        elif amplitude is not None:
            crack.fit.support["matching_step"] = step.fit.measurements
            crack.observations.extend(step.observations)
            merged.add(id(step))
    return [h for h in hypotheses if id(h) not in merged]
