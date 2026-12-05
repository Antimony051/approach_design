"""Refit dimensions and vertical displacement on registered first returns."""

from dataclasses import dataclass, field

import cv2
import numpy as np
from scipy import ndimage

from pavement.sweep_features import fit, prediction, weights_by_support
from .spatial import Footprint, bounds_of, coordinates, disk, grid_for, in_polygon, line


CELL_M = .010
GUARD_M = .030
BAND_M = .150
NEIGHBORS = np.ones((3, 3), bool)


def measured(value, unit, uncertainty, method, approximate=False):
    entry = {"value": round(float(value), 6), "unit": unit,
             "uncertainty": None if uncertainty is None else round(float(uncertainty), 6),
             "method": method}
    if uncertainty is None:
        entry["uncertainty_reason"] = "Uncertainty component unavailable."
    if approximate:
        entry["approximate"] = True
    return entry


def unknown(unit, reason):
    return {"value": None, "unit": unit, "reason": reason}


def result(state, code):
    return {"state": state, "code": code}


@dataclass
class Refit:
    geometry: dict
    centroid: list
    measurements: dict = field(default_factory=dict)
    support: dict = field(default_factory=dict)
    checks: dict = field(default_factory=dict)
    footprint: Footprint | None = None
    section: dict | None = None
    time_s: float | None = None
    probe_xy: np.ndarray | None = None
    probe_z: np.ndarray | None = None
    views: list = field(default_factory=list)


def scatter(values):
    return 1.4826 * float(np.median(abs(values - np.median(values)))) if len(values) else 0.


def design_plane(xy, center):
    return np.column_stack((np.ones(len(xy)), xy - center))


def robust_plane(design, z, weight, mask):
    if mask.sum() < 16 or np.linalg.matrix_rank(design[mask]) < 3:
        return None
    return fit(design[mask], z[mask], weight[mask], passes=3)


def footprint_setup(canvas, outline, center):
    x0, y0, x1, y1 = bounds_of(outline)
    margin = .43
    grid = grid_for((x0 - margin, y0 - margin, x1 + margin, y1 + margin), CELL_M)
    radius = float(np.max(np.linalg.norm(outline - center, axis=1))) + margin * 1.42
    ids = canvas.nearby(center, radius)
    xy = canvas.surface.xyz[ids, :2].astype(float)
    row, col, inside = grid.cells(xy)
    ids = ids[inside]
    yy, xx = np.indices(grid.shape)
    centers = grid.local(np.column_stack((xx.ravel() + .5, yy.ravel() + .5)))
    mask = in_polygon(centers, outline).reshape(grid.shape)
    if not mask.any():
        row_, col_, _ = grid.cells(np.asarray([center]))
        mask[row_[0], col_[0]] = True
    return Footprint(grid, mask), ids, row[inside], col[inside]


def grow_component(footprint, row, col, residual, eligible, cutoff, seed):
    labels = row * footprint.grid.width + col
    size = footprint.mask.size
    count = np.bincount(labels[eligible], minlength=size)
    mean = np.bincount(labels[eligible], weights=residual[eligible], minlength=size) / np.maximum(1, count)
    mask = ((mean >= cutoff) & (count > 0)).reshape(footprint.grid.shape)
    mask = ndimage.binary_closing(mask, structure=disk(1.5))
    groups, n = ndimage.label(mask, structure=NEIGHBORS)
    if not n:
        return None
    counts = np.bincount(groups[seed], minlength=n + 1)
    counts[0] = 0
    if not np.any(counts):
        return None
    keep = groups == np.argmax(counts)
    return Footprint(footprint.grid, ndimage.binary_fill_holes(keep))


def plane_section(xy, z, held, design, coef, center, axis):
    delta = xy - center
    u = delta @ axis
    side = abs(delta @ (axis[::-1] * [-1, 1]))
    cut = np.flatnonzero(side <= .027)
    if len(cut) > 550:
        cut = cut[np.linspace(0, len(cut) - 1, 550, dtype=int)]
    order = cut[np.argsort(u[cut], kind="stable")]
    if not len(order):
        return None
    reference = prediction(design[order], coef)
    z0 = coef[0]
    return {"distance_mm": (1000 * u[order]).tolist(), "height_mm": (z[order] - z0).tolist(),
            "reference_mm": (reference - z0).tolist(), "held": held[order].tolist()}


def separated_tracks(xy, sweep):
    tracks = []
    for scan in np.unique(sweep):
        points = xy[sweep == scan]
        tracks.append(np.median(points, axis=0))
    if len(tracks) < 2:
        return 0.
    # Separation normal to the LiDAR sweep, to avoid counting a stationary dwell.
    order = np.argsort(sweep, kind="stable")
    _, first, counts = np.unique(sweep[order], return_index=True, return_counts=True)
    vectors = xy[order[first + counts - 1]] - xy[order[first]]
    axis = np.linalg.eigh(vectors.T @ vectors)[1][:, -1]
    return float(np.ptp(np.asarray(tracks) @ (axis[::-1] * [-1, 1])))


def incidence_term(canvas, returns, mask):
    sample = returns.select(mask)
    noise, nadir = canvas.incidence_noise(sample)
    if not len(noise):
        return 0., False
    typical = float(np.median(noise))
    return typical / np.sqrt(np.unique(sample.sweep).size), nadir is not None and typical > 1.5 * nadir


def signed_plateau(residual, interior, core, annulus):
    if core.sum() >= 5:
        return float(np.median(residual[core]) - np.median(residual[annulus]))
    return float(np.quantile(residual[interior], .95) - np.quantile(residual[annulus], .95))


def withheld_plateau(residual, inside, annulus, discovery):
    if inside.sum() < 5 or annulus.sum() < 5:
        return None, None, None
    amplitude = float(np.median(residual[inside]) - np.median(residual[annulus]))
    sem = scatter(residual[annulus]) * np.sqrt(1 / inside.sum() + 1 / annulus.sum())
    passed = discovery > 0 and amplitude >= .5 * discovery and amplitude > 3 * sem
    return amplitude, float(sem), bool(passed)


def compact_refit(canvas, observation, sign, fixed=False):
    source = observation.geometry
    center = np.asarray(observation.xy, dtype=float)
    fallback = Refit(source, [*center, None], checks={
        "measurement": result("unknown", "REFERENCE_NOT_MEASURED")})
    outline = coordinates(source)
    footprint, ids, row, col = footprint_setup(canvas, outline, center)
    returns = canvas.surface.select(ids)
    xy = returns.xyz[:, :2].astype(float)
    z = returns.xyz[:, 2].astype(float) * 1000
    held = returns.held
    design = design_plane(xy, center)
    weight = weights_by_support(xy, returns.track)
    seed = footprint.mask
    near_seed = footprint.dilate(.023).mask
    fit_ = None
    for cycle in range(4):
        distance = ndimage.distance_transform_edt(~footprint.mask)[row, col] * CELL_M
        annulus = (distance >= GUARD_M) & (distance <= GUARD_M + BAND_M)
        band = annulus & ~held
        fit_ = robust_plane(design, z, weight, band)
        if fit_ is None:
            break
        residual = sign * (z - prediction(design, fit_))
        inside = footprint.mask[row, col]
        core = residual[inside & ~held]
        if fixed or len(core) < 8 or cycle == 3:
            break
        cutoff = max(.5 * np.quantile(core, .95), 4 * scatter(residual[band]), 3.)
        search = ~held & (inside | (distance < .14))
        grown = grow_component(footprint, row, col, residual, search, cutoff, near_seed)
        if grown is None:
            fit_ = None
            fallback.checks["measurement"] = result("failed", "NO_CONNECTED_RELIEF")
            break
        if np.array_equal(footprint.mask, grown.mask):
            break
        footprint = grown
    if fit_ is None:
        return fallback

    aperture_returns = 0
    if fixed:
        plate = inside.copy()
        interior_ids = np.flatnonzero(inside)
        for slot in observation.details["apertures_local_m"]:
            plate[interior_ids[in_polygon(xy[interior_ids], np.asarray(slot))]] = False
        interior = residual[plate & ~held]
        if len(interior) >= 24:
            # Reflectors beneath the slots may project onto the plate. Use
            # the upper part of the return distribution to fit the plate.
            lo, hi = np.quantile(interior, [.03, .63])
            top_plane = robust_plane(design, z, weight, plate & ~held & (residual >= lo) & (residual <= hi))
            if top_plane is not None:
                offset = abs(z - prediction(design, top_plane))
                typical = offset[plate & ~held]
                plate &= offset <= max(8., 3 * np.quantile(typical, .40))
                if (plate & ~held).sum() >= 16:
                    aperture_returns = int(inside.sum() - plate.sum())
                    inside = plate
    train = inside & ~held
    discovery_tracks = np.unique(returns.track[train])
    independent = ~np.isin(returns.track, discovery_tracks)
    check = inside & held & independent
    if train.sum() < 8:
        return fallback
    amplitude = float(np.quantile(residual[train], .95))
    interior = ndimage.distance_transform_edt(np.pad(footprint.mask, 1))[1:-1, 1:-1]
    core = train & (interior[row, col] * CELL_M >= .015)
    plateau = float(np.median(residual[core]) - np.median(residual[band])) if core.sum() >= 5 else None
    decision_amplitude = signed_plateau(residual, train, core, band)
    observed = np.zeros(footprint.grid.shape, bool)
    observed[row[inside], col[inside]] = True
    fraction = float(observed.sum() / footprint.mask.sum())
    rim = band & (distance <= GUARD_M + .10)
    xy_center = footprint.points().mean(axis=0)
    relative = xy[rim] - xy_center
    sectors = len(np.unique(np.floor((np.arctan2(relative[:, 1], relative[:, 0]) + np.pi) * 4 / np.pi) % 8))
    sweeps = np.unique(returns.sweep[inside])
    tracks = np.unique(returns.track[inside])
    train_sweeps = np.unique(returns.sweep[train])
    track_span = separated_tracks(xy[inside], returns.sweep[inside])
    track_and_rim_support = len(tracks) >= 3 and track_span >= .015 and sectors >= 6
    supported = track_and_rim_support and fraction >= .70

    per_sweep = [np.median(residual[train & (returns.sweep == scan)]) for scan in train_sweeps]
    random = scatter(np.asarray(per_sweep)) / np.sqrt(len(per_sweep))
    leave = []
    for scan in discovery_tracks:
        other = returns.track != scan
        if (train & other).sum() >= 8 and (band & other).sum() >= 16:
            leave.append(signed_plateau(residual, train & other, core & other, band & other))
    leave_change = max((abs(value - decision_amplitude) for value in leave), default=None)
    alternatives = []
    for factor in (.75, 1.25):
        band_ = (distance >= GUARD_M) & (distance <= GUARD_M + BAND_M * factor) & ~held
        alternative = robust_plane(design, z, weight, band_)
        if alternative is not None:
            residual_ = sign * (z - prediction(design, alternative))
            alternatives.append(signed_plateau(residual_, train, core, band_))
    band_change = max((abs(value - decision_amplitude) for value in alternatives), default=None)
    incidence, limited = incidence_term(canvas, returns, train)
    time = float(np.median(returns.time[inside]))
    terms = [random, leave_change, band_change, canvas.pose_at(time), incidence]
    uncertainty = float(np.linalg.norm(terms)) if all(term is not None for term in terms) else None

    check_amplitude, check_sem, held_result = withheld_plateau(residual, check, annulus & held & independent,
                                                               decision_amplitude)
    run_held = (inside & held).any()
    had_independent = check.any()
    if held_result is not None:
        baseline = np.median(abs(residual[check]))
        model = np.median(abs(residual[check] - decision_amplitude))
        beats_plane = baseline - model >= max(.5, .10 * baseline)
    else:
        held_result = (decision_amplitude > 0 and leave_change <= .30 * decision_amplitude
                       if len(leave) >= 3 and (not run_held or had_independent) else None)
        beats_plane = None
    checks = {
        "sweep_support": result("passed" if supported else "failed", "SWEEP_SUPPORT" if supported else "LOW_SUPPORT"),
        "held_out": result("unknown", "HELD_OUT_NOT_INDEPENDENT" if run_held and not had_independent
                           else "HELD_OUT_COVERAGE_LIMITED") if held_result is None else
        result("passed", "HELD_OUT_REPRODUCED" if check_amplitude is not None else "LOSO_PLATEAU_STABLE")
        if held_result else result("failed", "HELD_OUT_DISAGREES"),
        "model": result("unknown", "MODEL_CHECK_UNAVAILABLE") if beats_plane is None else
        result("passed", "BEATS_PLANE") if beats_plane else result("failed", "EXPLAINED_BY_PLANE"),
        "amplitude": result("unknown", "UNCERTAINTY_UNAVAILABLE") if uncertainty is None else
        result("passed", "MEASURED_AMPLITUDE") if decision_amplitude >= 4 * uncertainty else
        result("failed", "BELOW_UNCERTAINTY"),
    }
    if limited:
        checks["incidence"] = result("unknown", "INCIDENCE_LIMITED")
    if canvas.pose_low(time):
        checks["pose"] = result("unknown", "POSE_LOW_CONFIDENCE")
    geometry = source if fixed else footprint.outline()
    _, (length, width), angle = cv2.minAreaRect(coordinates(geometry).astype(np.float32))
    if width > length:
        length, width = width, length
        angle += 90
    area = footprint.mask.sum() * CELL_M ** 2
    measure = "depth" if sign < 0 else "height"
    measures = {
        f"{measure}_p95_mm": measured(amplitude, "mm", uncertainty,
                                      "95th percentile of supported plate residuals against annulus plane" if fixed
                                      else "95th percentile of signed interior residuals against annulus plane"),
        f"{measure}_plateau_mm": measured(plateau, "mm", uncertainty, "Median at least 15 mm inside the outline") if plateau is not None
        else unknown("mm", "Fewer than five discovery returns on the interior plateau."),
        "significance_amplitude_mm": measured(decision_amplitude, "mm", uncertainty,
                                               "Discovery plateau relative to annulus" if plateau is not None
                                               else "Interior p95 less annulus p95"),
        "area_m2": measured(area, "m²", CELL_M * 2 * (length + width) / 2, "10 mm residual footprint"),
        "length_m": measured(length, "m", CELL_M, "Minimum-area rectangle of the footprint"),
        "width_m": measured(width, "m", CELL_M, "Minimum-area rectangle of the footprint"),
        "orientation_deg": measured(angle % 180, "°", np.degrees(np.arctan2(CELL_M, max(length, CELL_M))),
                                    "Long axis counterclockwise from local +X"),
        "equivalent_diameter_m": measured(np.sqrt(4 * area / np.pi), "m", CELL_M, "Diameter of equal-area circle"),
    }
    if sign < 0:
        if fraction >= .80:
            flat = row[inside] * footprint.grid.width + col[inside]
            _, bins, counts = np.unique(flat, return_inverse=True, return_counts=True)
            depths = np.bincount(bins, weights=np.maximum(0, residual[inside])) / counts
            measures["volume_l"] = measured(area * depths.mean(), "L",
                                             None if uncertainty is None else area * uncertainty,
                                             "Mean measured cell depth times footprint area")
        else:
            measures["volume_l"] = unknown("L", f"Measured cells cover {fraction:.0%} of footprint; requires 80%.")
    else:
        top = robust_plane(design, z, weight, core)
        if amplitude >= 30.:
            side_scatter = scatter(z[core] - prediction(design[core], top)) if top is not None else None
            checks["planarity"] = (result("passed", "PLANAR_TOP") if side_scatter is not None
                                   and side_scatter <= canvas.planarity_limit_mm
                                   else result("failed", "NOT_A_SURFACE"))
        measures["top_slope_percent"] = (
            measured(np.linalg.norm(top[1:] - fit_[1:]) / 10, "%",
                     None if uncertainty is None else uncertainty / (10 * max(length, CELL_M)),
                     "Top plane gradient relative to surrounding reference") if top is not None
            else unknown("%", "Insufficient plateau returns for a top plane."))
    support = {"sweeps": len(sweeps), "independent_tracks": len(tracks),
               "held_out_tracks": len(np.unique(returns.track[check])),
               "held_out_sweeps": len(np.unique(returns.sweep[check])),
               "rim_sectors": sectors, "interior_coverage": fraction, "track_and_rim_support": track_and_rim_support,
               "track_separation_mm": round(track_span * 1000, 2), "held_out_amplitude_mm": check_amplitude,
               "held_out_standard_error_mm": check_sem,
               "held_out_method": "median interior minus median annulus" if check_amplitude is not None else "leave one sweep out",
               "uncertainty_mm": dict(zip(("between_sweep", "leave_sweep_out", "annulus", "pose", "incidence"), terms)),
               "foreground_risk_fraction": float(returns.risk[inside].mean()),
               "dwell_fraction": float(returns.dwell[inside].mean()),
               "ground_level_m": float(prediction(design_plane(np.array([xy_center]), center), fit_)[0] / 1000)}
    if sign > 0 and amplitude >= 30.:
        support["top_residual_scatter_mm"] = side_scatter
    if fixed:
        support["aperture_or_off_plate_returns_excluded"] = aperture_returns
    axis = np.array([np.cos(np.deg2rad(angle)), np.sin(np.deg2rad(angle))])
    probe = np.flatnonzero(inside)
    probe = probe[np.linspace(0, len(probe) - 1, min(120, len(probe)), dtype=int)]
    return Refit(geometry, [*xy_center.tolist(), float(np.median(z[inside]) / 1000)], measures,
                 support, checks, footprint, plane_section(xy, z, held, design, fit_, xy_center, axis),
                 time, xy[probe], z[probe] / 1000)


def step_station(center, normal, xy, z, sweep, held, weight, track=None):
    track = sweep if track is None else track
    delta = xy - center
    u = np.einsum("ij,j->i", delta, normal)
    v = np.einsum("ij,j->i", delta, normal[::-1] * [-1, 1])
    near = (abs(v) <= .055) & (abs(u) <= .13)
    design = np.column_stack((np.ones(len(xy)), u, v))
    left = near & (u < -.016)
    right = near & (u > .016)
    lo = robust_plane(design, z, weight, left & ~held)
    hi = robust_plane(design, z, weight, right & ~held)
    if lo is None or hi is None:
        return None
    jump = float(hi[0] - lo[0])
    amplitude = abs(jump)
    sigmas, planar_scatter = [], []
    independent = ~np.isin(track, np.unique(track[(left | right) & ~held]))
    test = held & independent & (left | right)
    model_check = None
    reproduction = None
    residual = z - np.where(u >= 0, prediction(design, hi), prediction(design, lo))
    for side in (left, right):
        train = side & ~held
        planar_scatter.append(scatter(residual[train]))
        sigmas.append(planar_scatter[-1] / np.sqrt(len(np.unique(track[train]))))
    if (left & test).sum() >= 5 and (right & test).sum() >= 5:
        model_error = np.median(abs(residual[test]))
        compare = design[~held & near]
        levels = z[~held & near]
        weights = weight[~held & near]
        plain = fit(compare, levels, weights, passes=3)
        hinge = fit(np.column_stack((compare, np.maximum(compare[:, 1], 0))), levels, weights, passes=3)
        if plain is not None and hinge is not None:
            expected = prediction(design[test], plain)
            continuous = prediction(np.column_stack((design[test], np.maximum(u[test], 0))), hinge)
            reference = min(np.median(abs(z[test] - expected)), np.median(abs(z[test] - continuous)))
            model_check = reference - model_error >= max(.45, .12 * reference)
        observed = jump + np.median(residual[right & test]) - np.median(residual[left & test])
        reproduction = observed * np.sign(jump) >= .5 * amplitude
    crossings = np.intersect1d(sweep[left], sweep[right])
    crossing = set()
    for scan in crossings:
        a = np.flatnonzero((sweep == scan) & left)
        b = np.flatnonzero((sweep == scan) & right)
        i, j = a[np.argmax(u[a])], b[np.argmin(u[b])]
        if u[j] - u[i] > .075:
            continue
        adjusted = z[j] - z[i] - .5 * ((design[j] - design[i]) @ (lo + hi))
        if adjusted * np.sign(jump) >= max(2., .35 * amplitude):
            crossing.add(track[i])
    transition = None
    if amplitude >= 3:
        sections = near & (abs(u) <= .045)
        offset = z - prediction(design, lo)
        separation = prediction(design, hi - lo)
        fraction = offset[sections] / np.where(abs(separation[sections]) > 1, separation[sections], np.inf)
        d = u[sections]
        observed_transition = (fraction > .18) & (fraction < .82)
        if observed_transition.sum() >= 5 and np.ptp(d[observed_transition]) >= .009:
            a = d[(fraction >= .10) & (fraction < .35)]
            b = d[(fraction <= .90) & (fraction > .65)]
            if len(a) >= 2 and len(b) >= 2:
                width = np.median(b) - np.median(a)
                transition = float(width) if .005 <= width <= .08 else None
    return {"center": center, "height": amplitude, "sigma": np.linalg.norm(sigmas), "signed": jump,
            "level": float((lo[0] + hi[0]) / 2), "passing_sweeps": len(crossing),
            "support": len(np.unique(track[left | right])), "model": model_check,
            "reproduced": reproduction, "transition_m": transition, "near": near,
            "independent_held": bool(test.any()),
            "side_scatter_mm": max(planar_scatter)}


def step_refit(canvas, group, floor, path=None):
    primary = group[0]
    path = coordinates(primary.geometry) if path is None else np.asarray(path)
    arc = np.r_[0., np.cumsum(np.linalg.norm(np.diff(path, axis=0), axis=1))]
    span = float(arc[-1])
    if span <= 0:
        return Refit(primary.geometry, [*primary.xy, None], checks={"measurement": result("failed", "NO_STEP_BOUNDARY")})
    steps = max(1, int(np.ceil(span / .050)))
    stride = span / steps
    edge_distances = np.linspace(0, span, steps + 1)
    middles = edge_distances[:-1] + stride / 2

    def position(distance):
        return np.column_stack([np.interp(distance, arc, coord) for coord in path.T])

    vertices = position(edge_distances)
    stations = position(middles)
    axes = vertices[1:] - vertices[:-1]
    tangent = axes / np.maximum(1e-9, np.linalg.norm(axes, axis=1, keepdims=True))
    normals = tangent[:, ::-1] * [1., -1.]
    fits = []
    for center, normal in zip(stations, normals):
        ids = canvas.nearby(center, .145)
        points = canvas.surface.select(ids)
        xy = points.xyz[:, :2].astype(float)
        z = points.xyz[:, 2].astype(float) * 1000
        weight = weights_by_support(xy, points.track)
        station = step_station(center, normal, xy, z, points.sweep, points.held, weight, points.track)
        fits.append(station)
        if station is not None:
            noise, limited = incidence_term(canvas, points, station["near"] & ~points.held)
            station["sigma"] = float(np.hypot(station["sigma"], noise))
            station["incidence_limited"] = limited
            station["time"] = float(np.median(points.time[station["near"]]))
            station["dwell_fraction"] = float(points.dwell[station["near"]].mean())
    indices = [i for i, entry in enumerate(fits) if entry is not None and entry["height"] >= floor]
    if not indices:
        return Refit(line(path), [*stations.mean(axis=0).tolist(), None],
                     checks={"measurement": result("failed", "NO_MEASURED_STEP_ABOVE_FLOOR")})
    parts = np.split(np.asarray(indices), np.flatnonzero(np.diff(indices) != 1) + 1)
    main = max(parts, key=lambda part: (len(part), np.median([fits[i]["height"] for i in part])))
    selected = [fits[i] for i in main]
    middle = main[len(main) // 2]
    origin = stations[middle]
    normal = normals[middle]
    tangent = axes[middle] / max(1e-9, np.linalg.norm(axes[middle]))
    shape = line(vertices[main[0]:main[-1]+2])
    heights = np.array([item["height"] for item in selected])
    central = float(np.median(heights))
    length = len(selected) * stride
    pose_terms = [canvas.pose_at(item["time"]) for item in selected]
    sigma = float(np.median([v for v in pose_terms if v is not None])) if any(v is not None for v in pose_terms) else None
    uncertainty = None if sigma is None else float(np.linalg.norm([
        np.median([item["sigma"] for item in selected]), scatter(heights), sigma]))
    checked = {key: [item[key] for item in selected if item[key] is not None] for key in ("model", "reproduced")}
    crossing = max(item["passing_sweeps"] for item in selected)
    tests = {"sweep_support": result("passed", "SWEEP_SUPPORT") if all(item["support"] >= 3 for item in selected)
             else result("failed", "LOW_SUPPORT")}
    planar = [item["side_scatter_mm"] <= canvas.planarity_limit_mm for item in selected]
    fraction = float(np.mean(planar))
    tests["planarity"] = (result("passed", "PLANAR_SIDES") if fraction >= .5
                          else result("failed", "NON_PLANAR_SIDE"))
    if np.mean([item["incidence_limited"] for item in selected]) > .5:
        tests["incidence"] = result("unknown", "INCIDENCE_LIMITED")
    if any(canvas.pose_low(item["time"]) for item in selected):
        tests["pose"] = result("unknown", "POSE_LOW_CONFIDENCE")
    for label, field, passed, failed in (
        ("model", "model", "BEATS_HINGE", "EXPLAINED_BY_PLANE_OR_HINGE"),
        ("held_out", "reproduced", "HELD_OUT_REPRODUCED", "HELD_OUT_DISAGREES"),
    ):
        values = checked[field]
        code = ("MODEL_CHECK_UNAVAILABLE" if field == "model" else "HELD_OUT_COVERAGE_LIMITED"
                if any(item["independent_held"] for item in selected) else "HELD_OUT_NOT_INDEPENDENT")
        tests[label] = (result("unknown", code)
                        if not values else result("passed", passed) if np.mean(values) >= .75 else result("failed", failed))
    tests["step_direction"] = (result("passed", "WITHIN_SWEEP_CROSSING") if crossing >= 2
                               else result("unknown", "POSE_AMBIGUOUS_STEP"))
    tests["amplitude"] = (result("unknown", "UNCERTAINTY_UNAVAILABLE") if uncertainty is None else
                          result("passed", "MEASURED_AMPLITUDE") if central >= 4 * uncertainty else
                          result("failed", "BELOW_UNCERTAINTY"))
    transitions = [item["transition_m"] for item in selected if item["transition_m"] is not None]
    transition = float(np.median(transitions)) if transitions else None
    measures = {
        "step_height_mm": measured(central, "mm", uncertainty, "Median opposing plane offset along boundary"),
        "max_step_height_mm": measured(heights.max(), "mm", uncertainty, "Maximum fitted station height"),
        "length_m": measured(length, "m", stride, "Contiguous station length above profile floor"),
        "transition_width_mm": measured(transition * 1000, "mm", 10, "Median resolved 20–80% transition") if transition
        else unknown("mm", "A bevel transition could not be resolved."),
        "bevel_slope_percent": measured(central / (10 * transition), "%",
                                        None if uncertainty is None else uncertainty / (10 * transition),
                                        "Median step height divided by resolved transition width") if transition
        else unknown("%", "A bevel transition could not be resolved."),
    }
    ids = canvas.nearby(origin, .17)
    points = canvas.surface.select(ids)
    xy = points.xyz[:, :2].astype(float)
    z = points.xyz[:, 2].astype(float) * 1000
    local = (xy - origin) @ normal
    height = float(np.median([item["level"] for item in selected]))
    mask = (abs((xy - origin) @ tangent) <= .026) & (abs(local) <= .15)
    cut = np.flatnonzero(mask)
    cut = cut[np.argsort(local[cut], kind="stable")]
    if len(cut) > 550:
        cut = cut[np.linspace(0, len(cut) - 1, 550, dtype=int)]
    section = None
    if len(cut):
        jump = np.median([item["signed"] for item in selected])
        section = {"distance_mm": (local[cut] * 1000).tolist(), "height_mm": (z[cut] - height).tolist(),
                   "reference_mm": (np.sign(local[cut]) * jump / 2).tolist(), "held": points.held[cut].tolist()}
    samples = np.flatnonzero((abs(local) <= .04) & (abs((xy - origin) @ tangent) <= .08))
    time = float(np.median(points.time[samples])) if len(samples) else None
    support = {"stations": len(selected), "crossing_sweeps": crossing,
               "minimum_independent_tracks": min(item["support"] for item in selected),
               "station_heights_mm": heights.round(3).tolist(), "planar_station_fraction": fraction,
               "foreground_risk_fraction": float(points.risk[samples].mean()) if len(samples) else 0.,
               "dwell_fraction": float(np.mean([item["dwell_fraction"] for item in selected])),
               "ground_level_m": (height - central / 2) / 1000, "local_pose_sigma_mm": sigma}
    return Refit(shape, [*origin.tolist(), height / 1000], measures, support, tests,
                 section=section, time_s=time, probe_xy=xy[samples], probe_z=z[samples] / 1000)
