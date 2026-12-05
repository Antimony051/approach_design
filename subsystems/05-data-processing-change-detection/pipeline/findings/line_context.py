"""Designed pavement edges and joints inferred from linked boundaries."""

import numpy as np

from .associate import Hypothesis
from .geometry import Refit
from .observations import Observation
from .rate import value
from .spatial import coordinates, sample_line


CONTEXT_TYPES = ("utility_fixture", "curb_or_edge", "joint")


def extent_heading(canvas, path):
    midpoint = path[len(path) // 2]
    travel = canvas.travel_direction(midpoint)
    direction = path[-1] - path[0]
    if travel is None or np.linalg.norm(direction) <= 1e-8:
        return None
    cosine = abs(float(travel @ direction)) / np.linalg.norm(direction)
    return float(np.rad2deg(np.arccos(np.clip(cosine, 0., 1.))))


def curb_context(canvas, fit):
    height = value(fit, "step_height_mm")
    length = value(fit, "length_m")
    if height is None or length is None or height < 50 or length < .5:
        return False
    if fit.checks.get("planarity", {}).get("state") != "passed":
        return False
    foreground = {"FOREGROUND", "POSSIBLE_FOREGROUND", "NON_PLANAR_SIDE"}
    if any(check["state"] == "failed" and check["code"] in foreground for check in fit.checks.values()):
        return False
    path = coordinates(fit.geometry)
    heading = extent_heading(canvas, path)
    if heading is not None and heading <= 30:
        return True
    # A circle that intersects both coverage and its complement brackets the
    # boundary to within the specified tolerance.
    angles = np.linspace(0, 2 * np.pi, 25)[:-1]
    offsets = .30 * np.column_stack((np.cos(angles), np.sin(angles)))
    return any(0 < canvas.photo_fraction(center + offsets) < 1 for center in sample_line(path, .15))


def joint_candidates(canvas, hypotheses, profile):
    from .decide import status_for

    traces = []
    for item in hypotheses:
        if item.type not in ("vertical_step", "crack") or item.member_of is not None:
            continue
        if status_for(item, profile)[0] == "rejected" or item.fit.geometry["type"] != "LineString":
            continue
        path = coordinates(item.fit.geometry)
        center = path.mean(axis=0)
        normal = np.linalg.svd(path-center, full_matrices=False)[2][-1]
        if np.max(abs((path - center) @ normal)) >= .010:
            continue
        travel = canvas.travel_direction(center)
        if travel is not None:
            tangent = normal[::-1] * [-1., 1.]
            traces.append((item, path, center, tangent, travel))
    selected = []
    for i, (item, path, center, axis, travel) in enumerate(traces):
        across = travel[::-1] * [-1., 1.]
        if abs(axis @ travel) <= .5:
            offset = np.arange(-3., 3.01, .025)
            probes = center + offset[:, None] * across
            rows, cols, inside = canvas.grid.cells(probes)
            valid = np.zeros(len(probes), bool)
            valid[inside] = canvas.image[rows[inside], cols[inside], 3] != 0
            central = len(probes) // 2
            if valid[central]:
                a = np.flatnonzero(~valid[:central])
                b = np.flatnonzero(~valid[central:])
                lo = a[-1] + 1 if len(a) else 0
                hi = b[0] + central if len(b) else len(probes)
                if np.ptp(path @ across) >= .80 * (hi-lo) * .025:
                    selected.append((item, "straight line across the local slab"))
                    continue
        offsets = []
        for j, (_, other_path, other, tangent, _) in enumerate(traces):
            if abs(axis @ tangent) < np.cos(np.deg2rad(10)) or np.linalg.norm(other-center) > 15:
                continue
            separation = (other - center) @ (axis[::-1] * [-1., 1.])
            if i == j or (abs(separation) >= .20 and abs((other-center) @ axis)
                           <= (np.ptp(path @ axis) + np.ptp(other_path @ axis)) / 4):
                offsets.append(float(separation))
        positions = np.unique(np.round(offsets, 3))
        for a in range(len(positions) - 2):
            triple = positions[a:a+3]
            gaps = np.diff(triple)
            if (0. in triple and gaps.min() >= .20 and np.std(gaps) < .15 * np.mean(gaps)):
                selected.append((item, "three straight parallel boundaries at regular spacing"))
                break
    return selected


def apply_joints(canvas, hypotheses, profile):
    for item, reason in joint_candidates(canvas, hypotheses, profile):
        if item.type == "crack" and (value(item.fit, "faulting_median_mm") or 0.) < 6.4:
            item.type = "joint"
            item.interpretation = {"label": "joint", "basis": [reason]}
        else:
            old = item.observations[0]
            obs = Observation(f"joint:{old.id}", "line_context", "joint", item.fit.geometry,
                              tuple(item.fit.centroid[:2]), None, {"basis": reason})
            context = Refit(item.fit.geometry, item.fit.centroid, support={"associated_step": old.id})
            hypotheses.append(Hypothesis("joint", [obs], context, related=list(item.observations),
                                         interpretation={"label": "joint", "basis": [reason]}))
            item.fit.support["joint_context"] = obs.id
    return hypotheses
