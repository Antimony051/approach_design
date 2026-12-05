"""Local LiDAR noise and foreground diagnostics."""

from dataclasses import dataclass

import numpy as np


def mad_sigma(values):
    if not len(values):
        return 0.
    return float(np.median(abs(values - np.median(values))) * 1.4826)


@dataclass(frozen=True)
class SweepGround:
    residual_mm: np.ndarray
    risk: np.ndarray
    scatter_mm: float


def sweep_ground(returns):
    """Fit a Huber range line on the central 3 m of each acquired sweep."""
    residual = np.full(len(returns.sweep), np.nan, np.float32)
    starts = np.r_[0, np.flatnonzero(np.diff(returns.sweep)) + 1, len(returns.sweep)]
    noise = []
    for lo, hi in zip(starts[:-1], starts[1:]):
        zone = slice(lo, hi)
        cross = returns.cross[zone].astype(float)
        down = returns.down[zone].astype(float)
        select = (abs(cross) <= 1.5) & returns.candidate[zone]
        if select.sum() < 12:
            continue
        x, y = cross[select], down[select]
        design = np.column_stack((np.ones(len(x)), x))
        weight = np.ones(len(x))
        for _ in range(5):
            w = np.sqrt(weight)
            beta = np.linalg.lstsq(design * w[:, None], y * w, rcond=None)[0]
            error = y - design @ beta
            scale = max(.001, mad_sigma(error))
            weight = np.minimum(1, 1.345 * scale / np.maximum(abs(error), 1e-12))
        residual[zone] = (beta[0] + cross * beta[1] - down) * 1000.
        pavement = abs(error) <= 3 * scale
        if pavement.sum() >= 12:
            noise.append(mad_sigma(error[pavement]) * 1000)
    risk = (abs(returns.cross) <= .45) & (residual > 20.)
    return SweepGround(residual, risk, float(np.median(noise)) if noise else 0.)


def incidence_curve(returns, ground):
    angles = np.rad2deg(np.arctan2(returns.cross, returns.down))
    edges = np.arange(-45., 50., 5.)
    pavement = returns.candidate & ~ground.risk & np.isfinite(ground.residual_mm)
    pavement &= (angles >= edges[0]) & (angles < edges[-1])
    sweep, angle, residual = returns.sweep[pavement], angles[pavement], ground.residual_mm[pavement]
    bins = np.searchsorted(edges, angle, side="right") - 1
    keys = sweep * len(edges) + bins
    order = np.argsort(keys, kind="stable")
    limits = np.r_[0, np.flatnonzero(np.diff(keys[order])) + 1, len(order)]
    noise = [[] for _ in edges[:-1]]
    for a, b in zip(limits[:-1], limits[1:]):
        if b-a >= 5:
            idx = order[a:b]
            noise[bins[idx[0]]].append(mad_sigma(residual[idx]))
    curve = [{"angle_deg": float((a+b)/2), "scatter_mm": float(np.median(group)),
              "sweeps": len(group)}
             for a, b, group in zip(edges[:-1], edges[1:], noise) if group]
    nadir = [row["scatter_mm"] for row in curve if abs(row["angle_deg"]) < 5]
    return {"nadir_scatter_mm": float(np.median(nadir)) if nadir else None, "angle_bins": curve}


def heldout_series(times, errors):
    reliable = np.isfinite(times) & np.isfinite(errors)
    times, errors = times[reliable], errors[reliable]
    order = np.argsort(times, kind="stable")
    seconds = np.floor(times[order]).astype(int)
    cuts = np.r_[0, np.flatnonzero(np.diff(seconds)) + 1, len(order)]
    return [{"time_s": float(seconds[a] + .5), "sigma_mm": mad_sigma(errors[order[a:b]]),
             "first_returns": int(b-a)}
            for a, b in zip(cuts[:-1], cuts[1:]) if b-a >= 12]


@dataclass(frozen=True)
class ScanMotion:
    track: np.ndarray
    speed_m_s: np.ndarray | None
    dwell: np.ndarray
    cluster_width_m: float | None
    dwell_duration_s: float | None


def scan_motion(xyz, time, sweep, camera_times=(), camera_xy=()):
    """Group scanlines by along-track position, collapsing each stationary dwell."""
    if not len(sweep):
        return ScanMotion(np.empty(0, np.int32), None, np.empty(0, bool), None, None)
    starts = np.r_[0, np.flatnonzero(np.diff(sweep)) + 1]
    stops = np.r_[starts[1:], len(sweep)]
    centers = .5 * (time[starts] + time[stops - 1])
    speed = None
    duration = None
    dwell = np.zeros(len(sweep), bool)
    if len(camera_times) >= 2:
        from mosaic_camera import velocities

        camera_xy = np.asarray(camera_xy)
        camera_times = np.asarray(camera_times)
        travel = np.r_[0., np.cumsum(np.linalg.norm(np.diff(camera_xy, axis=0), axis=1))]
        path_speed = np.linalg.norm(velocities(camera_xy, camera_times), axis=1)
        speed = np.interp(time, camera_times, path_speed).astype(np.float32)
        along = np.interp(centers, camera_times, travel)
        stopped = np.interp(centers, camera_times, path_speed) < .1
        between = np.diff(along)[~(stopped[1:] | stopped[:-1])]
        limits = np.r_[0, np.flatnonzero(np.diff(stopped)) + 1, len(stopped)]
        for lo, hi in zip(limits[:-1], limits[1:]):
            if stopped[lo]:
                along[lo:hi] = np.median(along[lo:hi])
        dwell = speed < .1
        duration = float(np.trapz((path_speed < .1).astype(float), camera_times))
    else:
        points = xyz[:, :2]
        chord = points[stops - 1] - points[starts]
        across = np.linalg.eigh(chord.T @ chord)[1][:, -1]
        path = across[::-1] * [-1., 1.]
        along = .5 * ((points[starts] + points[stops-1]) @ path)
        between = abs(np.diff(along))
    separated = between[between > .0005]
    width = max(.001, .5 * float(np.median(separated))) if len(separated) else .001
    # Sort distances so repeated positions get the same cluster even when
    # missing sweeps or direction changes interrupt their acquisition order.
    order = np.argsort(along, kind="stable")
    groups = np.zeros(len(starts), np.int32)
    anchor = along[order[0]]
    label = 0
    for index in order:
        if along[index] - anchor > width:
            label += 1
            anchor = along[index]
        groups[index] = label
    return ScanMotion(np.repeat(groups, stops-starts), speed, dwell, width, duration)


def normalize_intensity(cross, down, intensity, pavement):
    """Smooth robust 2° by 250 mm pavement medians and divide by predicted RSSI."""
    from scipy.ndimage import distance_transform_edt, gaussian_filter, map_coordinates

    angle_edges = np.arange(-44., 46., 2.)
    range_edges = np.arange(0., 8.26, .25)
    angle = np.rad2deg(np.arctan2(cross, down))
    distance = np.hypot(cross, down)
    shape = (len(angle_edges)-1, len(range_edges)-1)
    ab = (np.searchsorted(angle_edges, angle, side="right")-1).clip(0, shape[0]-1)
    rb = (np.searchsorted(range_edges, distance, side="right")-1).clip(0, shape[1]-1)
    eligible = pavement & np.isfinite(angle) & np.isfinite(distance) & (intensity > 0)
    ids = ab[eligible] * shape[1] + rb[eligible]
    log = np.log(intensity[eligible].astype(np.float32))
    minimum = 12
    if len(log) < minimum:
        median = float(np.exp(np.median(log))) if len(log) else 1.
        return np.asarray(intensity, np.float32) / median, {"source": "insufficient_pavement_returns", "bins": []}
    rank = np.lexsort((log, ids))
    unique, start, count = np.unique(ids[rank], return_index=True, return_counts=True)
    medians = np.zeros(np.prod(shape), np.float32)
    support = np.zeros_like(medians)
    accepted = count >= minimum
    middle = start + count // 2
    medians[unique[accepted]] = log[rank[middle[accepted]]]
    support[unique[accepted]] = np.minimum(count[accepted], 120)
    medians, support = medians.reshape(shape), support.reshape(shape)
    total = gaussian_filter(medians * support, (.90, .85), mode="nearest")
    weights = gaussian_filter(support, (.90, .85), mode="nearest")
    visible = weights > .03
    if visible.any():
        model = total / np.maximum(weights, 1e-6)
        nearest = distance_transform_edt(~visible, return_distances=False, return_indices=True)
        model[~visible] = model[tuple(nearest)][~visible]
    else:
        model = np.full(shape, np.median(log), np.float32)
    coordinates = ((angle - angle_edges[0]) / 2 - .5, (distance - range_edges[0]) / .25 - .5)
    expected = np.exp(map_coordinates(model, coordinates, order=1, mode="nearest", prefilter=False))
    corrected = np.divide(intensity, expected, out=np.zeros(len(intensity), np.float32), where=expected > 0)
    bins = []
    sorted_angle = np.argsort(ab[eligible], kind="stable")
    selected = np.flatnonzero(eligible)[sorted_angle]
    split = np.r_[0, np.flatnonzero(np.diff(ab[selected]))+1, len(selected)]
    for a, b in zip(split[:-1], split[1:]):
        if b - a >= minimum:
            index = selected[a:b]
            bins.append({"angle_deg": float(angle_edges[ab[index[0]]] + 1),
                         "raw_median": float(np.median(intensity[index])),
                         "normalized_median": float(np.median(corrected[index])),
                         "first_returns": int(b-a)})
    return corrected, {"source": "pavement_angle_range_model", "bins": bins,
                       "angle_bin_centers_deg": (angle_edges[:-1] + 1).tolist(),
                       "range_bin_centers_m": (range_edges[:-1] + .125).tolist(),
                       "expected_intensity": np.exp(model).round(3).tolist()}
