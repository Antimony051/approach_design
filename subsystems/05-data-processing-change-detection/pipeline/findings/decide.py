"""Significance and reliability decisions for local pavement findings."""

import numpy as np
from scipy.ndimage import binary_dilation, binary_erosion
from scipy.spatial import cKDTree

from alignment.registration import registration_at
from .associate import Hypothesis, close_boundaries, network_groups
from .context import matching_debris, operator_check
from .crack_graph import NETWORK_AREA_M2, NETWORK_DENSITY
from .cracks import crack_refit, orientation
from .foreground import amplitude_mm, ground_offset, stance_pattern, transient_check
from .geometry import Refit, compact_refit, measured, result, step_refit
from .line_context import CONTEXT_TYPES, curb_context
from .rate import value
from .spatial import coordinates, in_polygon, sample_line


RGB_SCREEN_PASSED = "RGB_SCREEN_PASSED"


def reflection(canvas, context, fit):
    center = np.asarray(fit.centroid[:2])
    probe = fit.probe_xy if fit.probe_xy is not None and len(fit.probe_xy) else center[None, :]
    ids = canvas.nearby(center, .29)
    xy = canvas.surface.xyz[ids, :2]
    intensity = canvas.surface.intensity_normalized[ids]
    good = np.isfinite(intensity) & (intensity > 0)
    xy, intensity = xy[good], intensity[good]
    if len(intensity) < 12:
        return result("unknown", "REFLECTANCE_CHECK_UNAVAILABLE")
    for ring in context.paint:
        if not in_polygon(probe, ring).any() and not in_polygon(center[None, :], ring)[0]:
            continue
        if fit.support["registration"] != "verified":
            return result("unknown", "REGISTRATION_UNVERIFIED")
        inside = in_polygon(xy, ring)
        if min(inside.sum(), (~inside).sum()) >= 6:
            stripe = np.median(intensity[inside])
            road = np.median(intensity[~inside])
            if stripe / road >= 1.06:
                return result("failed", "REFLECTANCE_BOUNDARY")
        # A painted region needs a same-material reference or an independent
        # reflectance calibration to confirm a geometry finding there.
        return result("unknown", "REFLECTANCE_BIAS_UNVERIFIED")
    if fit.footprint is not None:
        inside = fit.footprint.membership(xy)
        if min(inside.sum(), (~inside).sum()) >= 6:
            a, b = [np.median(intensity[mask]) for mask in (inside, ~inside)]
            if max(a, b) / min(a, b) > 1.13:
                return result("unknown", "REFLECTANCE_BIAS_UNVERIFIED")
    return result("passed", "NO_MATCHING_REFLECTANCE_BOUNDARY")


def visible_outline(canvas, fit):
    if fit.footprint is None and fit.geometry["type"] != "LineString":
        return None
    points = fit.footprint.points() if fit.footprint is not None else coordinates(fit.geometry)
    x0, y0 = points.min(axis=0)
    x1, y1 = points.max(axis=0)
    region = canvas.grid.window((x0, y0, x1, y1), .05)
    image = canvas.image[region]
    if not image.size:
        return None
    valid = image[:, :, 3] > 0
    yy, xx = np.indices(valid.shape)
    xy = canvas.grid.local(np.column_stack((xx.ravel() + region[1].start + .5,
                                           yy.ravel() + region[0].start + .5)))
    if fit.footprint is not None:
        inner = fit.footprint.membership(xy).reshape(valid.shape)
    else:
        curve = sample_line(points, canvas.grid.step)
        inner = (cKDTree(curve).query(xy)[0] <= .022).reshape(valid.shape)
    if not inner.any() or valid[inner].mean() < .65 or (~inner & valid).sum() < 10:
        return None
    gray = image[:, :, :3].mean(axis=2)
    core = gray[inner & valid]
    surrounding = gray[~inner & valid]
    rim = (binary_dilation(inner, iterations=2) & ~binary_erosion(inner, iterations=2)) & valid
    # A color step or a coherent image edge provides an appearance counterpart.
    gradient = np.hypot(*np.gradient(gray))
    return (abs(np.median(core) - np.median(surrounding)) >= 14
            or (rim.sum() >= 12 and np.quantile(gradient[rim], .85) >= max(11, np.quantile(gradient[~inner & valid], .85) * 1.35)))


def geometry_checks(canvas, context, kind, fit, candidate_mm=0.):
    fit.support["registration"] = registration_at(context.registration, fit.time_s)["status"]
    if fit.measurements or candidate_mm >= 25:
        fit.checks["reflectance"] = reflection(canvas, context, fit)
    if kind not in ("raised_area", "vertical_step"):
        return
    amount = amplitude_mm(fit, kind)
    amount = candidate_mm if amount is None else amount
    dimension = value(fit, "length_m")
    if kind == "raised_area" and dimension is not None and dimension < .15 and amount < 40:
        debris = matching_debris(canvas, context, fit)
        if debris is not None:
            fit.checks["context_debris"] = result("failed", "DEBRIS")
            fit.support["debris_match"] = debris
    if (fit.probe_xy is None or not len(fit.probe_xy)) and amount >= 25:
        center = np.asarray(fit.centroid[:2])
        local = canvas.surface.select(canvas.nearby(center, .09))
        if len(local.xyz):
            top = local.xyz[:, 2] >= np.quantile(local.xyz[:, 2], .65)
            fit.probe_xy = local.xyz[top, :2]
            fit.probe_z = local.xyz[top, 2]
            fit.time_s = float(np.median(local.time[top]))
            fit.support.setdefault("foreground_risk_fraction", float(local.risk[top].mean()))
            if fit.centroid[2] is None:
                fit.centroid[2] = float(np.median(local.xyz[top, 2]))
    probe = fit.probe_xy
    if probe is not None and len(probe):
        frac = canvas.photo_fraction(probe)
        fit.support["photo_fraction"] = frac
        fit.checks["image_coverage"] = (result("unknown", "NO_IMAGE_COVERAGE") if frac < .65 else
                                        result("passed", "IMAGE_COVERAGE"))
        if len(probe) > 180:
            indices = np.linspace(0, len(probe) - 1, 180, dtype=int)
            probe, z = probe[indices], fit.probe_z[indices]
        else:
            z = fit.probe_z
        state, code = operator_check(context, probe, z, fit.time_s)
        fit.checks["foreground"] = result(state, code or "OPERATOR_MASK_CLEAR")
    if amount >= 25:
        if dimension is None:
            points = coordinates(fit.geometry)
            dimension = float(np.linalg.norm(np.ptp(points, axis=0)))
        offset = ground_offset(canvas, fit, kind)
        fit.support["height_above_local_ground_mm"] = offset
        state, code, details = transient_check(canvas, context, fit)
        fit.checks["transient"] = result(state, code)
        fit.support["transient_photo_check"] = details
        if (fit.support.get("foreground_risk_fraction", 0.) >= .30 or fit.support.get("dwell_fraction", 0.) > .50) and state != "passed":
            fit.checks["foreground_risk"] = result("failed", "FOREGROUND")
        if offset is not None and offset > 60 and dimension < .50:
            fit.checks["local_ground"] = result("failed", "POSSIBLE_FOREGROUND")
    if amount >= 50:
        if registration_at(context.registration, fit.time_s)["status"] != "verified":
            fit.checks["image_counterpart"] = result("unknown", "REGISTRATION_UNVERIFIED")
        else:
            evidence = visible_outline(canvas, fit)
            fit.checks["image_counterpart"] = (result("unknown", "NO_IMAGE_COVERAGE") if evidence is None
                                               else result("passed", "IMAGE_COUNTERPART") if evidence
                                               else result("failed", "POSSIBLE_FOREGROUND"))


def provisional_significance(hypothesis, profile):
    fit, kind = hypothesis.fit, hypothesis.type
    if kind == "utility_fixture":
        return True
    if kind in ("depression", "raised_area"):
        width = value(fit, "width_m")
        amplitude = value(fit, "significance_amplitude_mm")
        return (width is not None and amplitude is not None and width >= profile[kind]["width_m"]
                and amplitude >= profile[kind]["amplitude_mm"])
    if kind == "vertical_step":
        length = value(fit, "length_m")
        return length is not None and length >= profile[kind]["length_m"]
    if kind == "steep_slope":
        return value(fit, "slope_percent") is not None
    if kind == "crack":
        length = value(fit, "length_m")
        if length is None:
            length = value(fit, "box_diagonal_m")
        return length is not None and length >= profile[kind]["length_m"]
    if kind == "crack_network":
        return value(fit, "area_m2") >= NETWORK_AREA_M2 and value(fit, "density_m_per_m2") >= NETWORK_DENSITY
    if kind == "pothole" and fit.footprint is None and fit.checks.get("rgb_screen") == result("passed", RGB_SCREEN_PASSED):
        return True
    return value(fit, "length_m") >= profile[kind]["length_m"]


def failure_priority(key):
    ordered = {
        "stance": 0, "foreground": 0, "foreground_risk": 0, "local_ground": 0, "transient": 0,
        "image_counterpart": 0, "reflectance": 2, "planarity": 3, "sweep_support": 4,
        "held_out": 5, "model": 6, "amplitude": 7, "measurement": 8,
    }
    return 1 if key.startswith("context") else ordered.get(key, 6)


def check_dispositions(hypothesis, profile):
    checks = sorted(hypothesis.fit.checks.items(), key=lambda pair: failure_priority(pair[0]))
    failed = [check["code"] for _, check in checks if check["state"] == "failed"]
    unrun = [check["code"] for _, check in checks if check["state"] == "unknown"]
    if hypothesis.type not in CONTEXT_TYPES and not provisional_significance(hypothesis, profile):
        failed.append("BELOW_FLOOR" if hypothesis.fit.measurements else "SIGNIFICANCE_UNMEASURED")
    return list(dict.fromkeys(failed)), list(dict.fromkeys(unrun))


def decision(hypothesis, profile):
    failed, unknown = check_dispositions(hypothesis, profile)
    reasons = list(dict.fromkeys(failed + unknown))
    if hypothesis.type in CONTEXT_TYPES:
        return "context", reasons, None
    if failed:
        return "rejected", reasons, failed[0]
    if unknown:
        return "unconfirmed", reasons, None
    return "confirmed", reasons, None


def status_for(hypothesis, profile):
    status, reasons, _ = decision(hypothesis, profile)
    return status, reasons


def merge_measured_groups(hypotheses, profile):
    compact = [h for h in hypotheses if h.fit.footprint is not None and h.type in ("depression", "raised_area")]
    others = [h for h in hypotheses if h.fit.footprint is None or h.type not in ("depression", "raised_area")]
    if not compact:
        return hypotheses
    rank = {"confirmed": 0, "unconfirmed": 1, "rejected": 2}
    compact.sort(key=lambda h: (rank[status_for(h, profile)[0]],
                               -h.fit.footprint.mask.sum(), h.observations[0].id))
    tree = cKDTree([h.fit.centroid[:2] for h in compact])
    points = [h.fit.footprint.points() for h in compact]
    extent = [np.max(np.linalg.norm(p - h.fit.centroid[:2], axis=1)) for p, h in zip(points, compact)]
    max_radius = max(extent)
    consumed = set()
    for i, current in enumerate(compact):
        if i in consumed:
            continue
        for j in tree.query_ball_point(current.fit.centroid[:2], extent[i] + max_radius, return_sorted=True):
            if j <= i or j in consumed or current.type != compact[j].type:
                continue
            other = compact[j]
            source, target = (i, j) if len(points[i]) < len(points[j]) else (j, i)
            if compact[target].fit.footprint.membership(points[source]).mean() >= .30:
                current.observations.extend(other.observations)
                consumed.add(j)
        others.append(current)
    return others


def refit_sweeps(canvas, context, hypotheses, profile):
    for item in hypotheses:
        kind = item.type
        if kind == "vertical_step":
            fit = step_refit(canvas, item.observations, profile[kind]["amplitude_mm"], item.boundary)
        else:
            fit = compact_refit(canvas, item.observations[0], 1 if kind == "raised_area" else -1,
                                fixed=kind == "utility_fixture")
        item.fit = fit
        if kind != "utility_fixture":
            geometry_checks(canvas, context, kind, fit, abs(item.observations[0].score or 0.))
            if kind == "vertical_step" and curb_context(canvas, fit):
                item.type = "curb_or_edge"
                item.interpretation = {"label": item.type, "basis": ["planar high boundary along the survey edge"]}
            elif not canvas.survey_contains(fit.centroid[:2]):
                fit.checks["context_survey"] = result("failed", "OUTSIDE_SURVEY_AREA")
    for shoe in stance_pattern(canvas, hypotheses):
        shoe.fit.checks["stance"] = result("failed", "FOREGROUND")
    hypotheses = merge_measured_groups(hypotheses, profile)
    owners = [h for h in hypotheses if status_for(h, profile)[0] != "rejected"]
    rejected = [h for h in hypotheses if status_for(h, profile)[0] == "rejected"]
    return close_boundaries(owners) + rejected


def pothole_lidar_checks(item, profile):
    """Carry a measured depression forward with any limits on its LiDAR evidence."""
    fit = item.fit
    if item.type != "depression" or fit.footprint is None or not provisional_significance(item, profile):
        return None
    length = value(fit, "length_m")
    if length is None or length < profile["pothole"]["length_m"]:
        return None
    checks = fit.checks.copy()
    if checks.get("sweep_support") == result("failed", "LOW_SUPPORT"):
        if (fit.support.get("track_and_rim_support")
                and checks.get("held_out") == result("passed", "HELD_OUT_REPRODUCED")
                and checks.get("model") == result("passed", "BEATS_PLANE")):
            checks["sweep_support"] = result("unknown", "POTHOLE_LIDAR_COVERAGE_LIMITED")
    if any(check["state"] == "failed" for check in checks.values()):
        return None
    return checks


def classify_potholes(hypotheses, profile):
    """Publish LiDAR-only candidates for manual review."""
    for item in hypotheses:
        checks = pothole_lidar_checks(item, profile)
        if checks is None:
            continue
        item.type = "pothole"
        item.fit.checks = {**checks, "pothole_type": result("unknown", "POTHOLE_TYPE_UNVERIFIED")}
        item.interpretation = {"label": "pothole", "basis": ["refitted LiDAR depression"],
                               "alternatives": ["depression"]}


def apply_survey_checks(canvas, hypotheses):
    for item in hypotheses:
        if item.type in CONTEXT_TYPES or "context_survey" in item.fit.checks:
            continue
        if canvas.survey_contains(item.fit.centroid[:2]):
            continue
        screened_pothole = (item.type == "pothole"
                            and item.fit.checks.get("rgb_screen") == result("passed", RGB_SCREEN_PASSED))
        check = (result("unknown", "RGB_NEAR_SURVEY_EDGE") if screened_pothole and item.fit.footprint is None
                 else result("failed", "OUTSIDE_SURVEY_AREA"))
        item.fit.checks["context_survey"] = check


def valid_pothole_network(observation, profile):
    screen = observation.details.get("screen")
    return (not screen or not screen["reasons"]) and observation.score >= profile["pothole"]["score"]


def fuse_pothole_boxes(canvas, registration, hypotheses, groups, profile):
    """Import pothole boxes and corroborate them against independent LiDAR fits."""
    if not groups:
        return hypotheses
    depressions = []
    for item in hypotheses:
        checks = pothole_lidar_checks(item, profile)
        if checks is not None and registration_at(registration, item.fit.time_s)["status"] == "verified":
            depressions.append((item, checks, item.fit.footprint.points()))

    associations = {}
    for group in groups:
        observation = next((hit for hit in group if valid_pothole_network(hit, profile)), group[0])
        accepted = valid_pothole_network(observation, profile)
        verified = registration_at(registration, canvas.time_at(observation.xy))["status"] == "verified"
        bounds = np.asarray(observation.details["box_local_m"])
        matches = []
        if accepted and verified:
            for index, (item, _, points) in enumerate(depressions):
                overlap = ((points >= bounds[:2]) & (points <= bounds[2:])).all(axis=1).mean()
                if overlap >= .5:
                    distance = np.linalg.norm(np.asarray(item.fit.centroid[:2]) - observation.xy)
                    matches.append((-overlap, distance, index))
        if matches:
            for position, (_, _, index) in enumerate(sorted(matches)):
                item = depressions[index][0]
                (item.related if position else item.observations).extend(group)
                associations[index] = associations.get(index, False) or len(matches) == 1
            continue

        width, length = sorted(bounds[2:] - bounds[:2])
        fit = Refit(observation.geometry, [*observation.xy, None],
                    {"length_m": measured(length, "m", canvas.grid.step, "RGB box extent", approximate=True),
                     "width_m": measured(width, "m", canvas.grid.step, "RGB box extent", approximate=True)})
        fit.checks["network"] = (result("unknown", "NETWORK_THRESHOLD_PROVISIONAL")
                                 if observation.score >= profile["pothole"]["score"] else
                                 result("failed", "NETWORK_BELOW_THRESHOLD"))
        if screen := observation.details.get("screen"):
            fit.checks["rgb_screen"] = (result("failed", "RGB_SCREEN_FAILED") if screen["reasons"] else
                                        result("passed", RGB_SCREEN_PASSED))
        if verified:
            local = canvas.nearby(observation.xy, .075)
            issue = "NO_LIDAR_COVERAGE" if len(np.unique(canvas.surface.sweep[local])) < 3 else "LIDAR_AGREEMENT_UNVERIFIED"
        else:
            issue = "REGISTRATION_UNVERIFIED"
        fit.checks["lidar"] = result("unknown", issue)
        hypotheses.append(Hypothesis("pothole", group, fit, interpretation={
            "label": "pothole", "basis": ["imported network box"], "alternatives": ["depression"]}))

    for index, unique in associations.items():
        item, checks, _ = depressions[index]
        item.type = "pothole"
        item.fit.checks = checks
        corroborated = unique and all(checks.get(key) == result("passed", code) for key, code in (
            ("sweep_support", "SWEEP_SUPPORT"), ("held_out", "HELD_OUT_REPRODUCED"),
            ("model", "BEATS_PLANE"), ("amplitude", "MEASURED_AMPLITUDE")))
        checks["network"] = (result("passed", "RGB_LIDAR_CORROBORATED") if corroborated else
                             result("unknown", "NETWORK_THRESHOLD_PROVISIONAL"))
        checks["lidar"] = result("passed", "LIDAR_DEPRESSION_MATCH")
        if not unique:
            checks["association"] = result("unknown", "BOX_SPANS_MULTIPLE_FEATURES")
        item.interpretation = {"label": "pothole", "basis": ["imported network box", "refitted LiDAR depression"],
                               "alternatives": ["depression"]}
    return hypotheses


def fuse_network(canvas, context, hypotheses, observations, profile):
    groups = network_groups(observations)
    for group in (group for group in groups if group[0].kind == "crack"):
        observation = group[0]
        accepted = observation.score >= profile["crack"]["score"]
        network = (result("unknown", "NETWORK_THRESHOLD_PROVISIONAL") if accepted else
                   result("failed", "NETWORK_BELOW_THRESHOLD"))
        x0, y0, x1, y1 = observation.details["box_local_m"]
        matched = []
        for item in hypotheses:
            if item.type != "crack" or item.observations[0].source != "camera_line":
                continue
            x, y = sample_line(coordinates(item.fit.geometry), .010).T
            fraction = ((x >= x0) & (x <= x1) & (y >= y0) & (y <= y1)).mean()
            if fraction >= .50:
                matched.append((fraction, item))
        if matched:
            matched.sort(key=lambda pair: (-pair[0], pair[1].observations[0].id))
            matched[0][1].observations.extend(group)
            for coverage, item in matched:
                item.fit.support["network_review_priority"] = max(
                    item.fit.support.get("network_review_priority", 0), observation.score)
                item.fit.support["network_overlap_fraction"] = coverage
                if item is not matched[0][1]:
                    item.related.extend(group)
            continue
        fit = crack_refit(canvas, observation)
        subtype = orientation(fit.geometry)
        fit.checks["network"] = network
        hypotheses.append(Hypothesis("crack", group, fit, interpretation={
            "label": "crack", "basis": ["imported network box", "local camera line cue"],
            "subtype": subtype}))
    return fuse_pothole_boxes(canvas, context.registration, hypotheses,
                              [group for group in groups if group[0].kind == "pothole"], profile)
