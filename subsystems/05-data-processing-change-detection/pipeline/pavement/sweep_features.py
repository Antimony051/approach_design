"""Propose and check pavement shapes on registered first-return sweeps."""

from dataclasses import dataclass

import numpy as np
from scipy.spatial import cKDTree


WIDTHS_M = (.05, .10, .20)
MIN_SIGNAL_MM = 5.
# Allocate fit work by width so large, obvious seams do not crowd out 50 mm proposals.
FIT_BUDGETS = {"compact": (64, 35, 24), "boundary": (28, 26, 20)}


@dataclass(frozen=True)
class Seed:
    xy: np.ndarray
    width: float
    signal: float
    family: str
    direction: np.ndarray
    source: str
    owner: int


@dataclass(frozen=True)
class Shape:
    family: str
    parameter: float
    axis: np.ndarray

    def design(self, xy):
        plane = np.column_stack((np.ones(len(xy)), xy))
        if self.family == "compact":
            # Taper over the edge so a partially illuminated footprint is usable.
            interior = np.clip((.68 - np.linalg.norm(xy, axis=1) / self.parameter) / .28, 0, 1)
            return np.column_stack((plane, interior))
        normal = xy @ self.axis - self.parameter
        ramp = np.column_stack((plane, np.maximum(0, normal)))
        return np.column_stack((ramp, normal > 0)) if self.family == "step" else ramp


def intervals(distance, height, centers, width, bounds):
    edges = np.searchsorted(distance, centers[:, None] + width * np.asarray(bounds)).reshape(-1, 2)
    lo, hi = edges.T
    count = hi - lo
    values = np.column_stack((distance, height))
    total = np.vstack((np.zeros(2), values.cumsum(axis=0)))
    return ((total[hi] - total[lo]) / np.maximum(1, count[:, None])).T, count


def peaks(distance, response, valid, width, minimum=MIN_SIGNAL_MM):
    ids = np.flatnonzero(valid & (abs(response) >= minimum))
    # Consolidate adjacent peaks of the same sign along a profile.
    key = np.floor(distance[ids] / (.55 * width)).astype(int) * 2 + (response[ids] > 0)
    order = np.lexsort((-abs(response[ids]), key))
    return ids[order[np.unique(key[order], return_index=True)[1]]]


def profile_responses(z, distance, centers, width, along):
    """Use measured flanks to predict the center or extrapolate to a boundary."""
    (xl, zl), nl = intervals(distance, z, centers, width, (-1.30, -.64))
    (xr, zr), nr = intervals(distance, z, centers, width, (.64, 1.30))
    (xc, zc), nc = intervals(distance, z, centers, width, (-.28, .28))
    flanks = (nl >= (3 if along else 2)) & (nr >= (3 if along else 2))
    grade = (zr - zl) / np.maximum(xr - xl, .001)
    compact = zc - (zl + grade * (xc - xl))

    (a, za), na = intervals(distance, z, centers, width, (-.59, -.08))
    (b, zb), nb = intervals(distance, z, centers, width, (.08, .59))
    slope_l = (za - zl) / np.maximum(a - xl, .001)
    slope_r = (zr - zb) / np.maximum(xr - b, .001)
    jump = (zb + slope_r * (centers - b)) - (za + slope_l * (centers - a))
    hinge = (slope_r - slope_l) * width * .5
    near = (na >= (2 if along else 1)) & (nb >= (2 if along else 1))
    return compact, jump, hinge, flanks & (nc >= (3 if along else 1)), flanks & near, .5 * (slope_l + slope_r)


def profile_seeds(xy, z, distance, axis, owner, source, floors=(MIN_SIGNAL_MM, MIN_SIGNAL_MM)):
    along = source == "along"
    sample = np.arange(0, len(z), 2 if along else 1)
    centers = distance[sample]
    for width in WIDTHS_M:
        compact, jump, hinge, supported, boundary_supported, _ = profile_responses(
            z, distance, centers, width, along)
        for i in peaks(centers, compact, supported, width, floors[0]):
            yield Seed(xy[sample[i]], width, compact[i], "compact", axis, source, owner)
        boundary = np.where(abs(jump) >= abs(hinge), jump, hinge)
        for i in peaks(centers, boundary, boundary_supported, width, floors[1]):
            yield Seed(xy[sample[i]], width, boundary[i], "boundary", axis, source, owner)


def sweep_profiles(xy, sweep, time):
    order = np.lexsort((time, sweep))
    step = np.linalg.norm(np.diff(xy[order], axis=0), axis=1)
    same = np.diff(sweep[order]) == 0
    elapsed = np.diff(time[order])
    regular = elapsed[same & (elapsed > 0)]
    max_time = max(.000045, 5 * np.median(regular)) if len(regular) else .000045
    cuts = np.flatnonzero(~same | (step > .04) | (elapsed > max_time)) + 1
    for indices in np.split(np.arange(len(xy)), cuts):
        if len(indices) < 9:
            continue
        ids = order[indices]
        axis = xy[ids[-1]] - xy[ids[0]]
        length = np.linalg.norm(axis)
        if length < .085:
            continue
        distance = np.r_[0., step[indices[:-1]].cumsum()]
        yield ids, distance, axis / length


def dominant_axis(axes):
    axes = np.asarray(axes)
    return np.linalg.eigh(axes.T @ axes)[1][:, -1]


def transverse_profiles(xy, z, sweep, axis):
    """Keep one measured return per sweep in each transverse strip."""
    normal = np.array([axis[1], -axis[0]])
    strip = np.floor(xy @ normal / .026).astype(int)
    sort = np.lexsort((z, sweep, strip))
    ordered = np.column_stack((strip[sort], sweep[sort]))
    starts = np.r_[0, np.flatnonzero(np.any(np.diff(ordered, axis=0) != 0, axis=1)) + 1, len(sort)]
    medians = sort[(starts[:-1] + starts[1:] - 1) // 2]
    direction = xy[medians] @ axis
    sorted_indices = np.lexsort((direction, strip[medians]))
    medians, direction = medians[sorted_indices], direction[sorted_indices]
    cuts = np.flatnonzero((np.diff(strip[medians]) != 0) | (np.diff(direction) > .055)) + 1
    for indices in np.split(np.arange(len(medians)), cuts):
        if len(indices) < 6:
            continue
        yield medians[indices], direction[indices], strip[medians[indices[0]]]


def find_seeds(xy, z, sweep, time, floors=(MIN_SIGNAL_MM, MIN_SIGNAL_MM)):
    seeds, axes = [], []
    for ids, distance, axis in sweep_profiles(xy, sweep, time):
        axes.append(axis)
        seeds.extend(profile_seeds(xy[ids], z[ids], distance, axis, sweep[ids[0]], "along", floors))
    if not axes:
        return seeds, None
    along = dominant_axis(axes)
    across = np.array([-along[1], along[0]])
    for ids, distance, strip in transverse_profiles(xy, z, sweep, across):
        seeds.extend(profile_seeds(xy[ids], z[ids], distance, across, strip, "across", floors))
    return seeds, along


def group_seeds(seeds):
    if not seeds:
        return []
    xy = np.array([s.xy for s in seeds])
    strength = np.array([abs(s.signal) for s in seeds])
    tree = cKDTree(xy)
    used = np.zeros(len(seeds), bool)
    groups = []
    for i in np.argsort(-strength, kind="stable"):
        if used[i]:
            continue
        seed = seeds[i]
        near = tree.query_ball_point(seed.xy, min(.065, .62 * seed.width + .004), return_sorted=True)
        indices = [j for j in near if not used[j] and seeds[j].family == seed.family
                   and seeds[j].width == seed.width
                   and (seed.family == "boundary" or seed.signal * seeds[j].signal > 0)]
        owners = {(seeds[j].source, seeds[j].owner) for j in indices}
        used[indices] = True
        if len(owners) < 2:
            continue
        center = np.average(xy[indices], weights=strength[indices], axis=0)
        groups.append((seed, center, sorted({source for source, _ in owners})))
    return groups


def weights_by_support(xy, sweep):
    _, scan, scan_count = np.unique(sweep, return_inverse=True, return_counts=True)
    cells = np.floor(xy / .012).astype(int)
    _, cell, cell_count = np.unique(cells, axis=0, return_inverse=True, return_counts=True)
    return 1 / np.sqrt(scan_count[scan] * cell_count[cell])


def focus(weight, position):
    return weight * np.exp(-.5 * np.sum(position ** 2, axis=1) / .55 ** 2)


def fit(design, z, weight, passes=1):
    w = weight
    for _ in range(passes):
        gram = np.einsum("ij,ik,i->jk", design, design, w)
        rhs = np.einsum("ij,i,i->j", design, z, w)
        try:
            coef = np.linalg.solve(gram, rhs)
        except np.linalg.LinAlgError:
            return None
        if not np.all(np.isfinite(coef)):
            return None
        residual = z - prediction(design, coef)
        scale = max(1., 1.4826 * np.median(abs(residual - np.median(residual))))
        w = weight * np.minimum(1., 2.2 * scale / np.maximum(abs(residual), 1e-6))
    return coef


def prediction(design, coef):
    return np.einsum("ij,j->i", design, coef)


def error(z, estimate, weights):
    return float(np.average(abs(z - estimate), weights=weights))


def shape_hypotheses(seed, restrict_family=False):
    if not restrict_family or seed.family == "compact":
        for size in ((.55, .8, 1., 1.25) if seed.width > WIDTHS_M[0] else (.8, 1., 1.25)):
            yield Shape("compact", size, seed.direction)
    if restrict_family and seed.family == "compact":
        return
    # Use the direction of the profile and nearby orientations to find the
    # normal of a step or a continuous change in slope.
    initial = np.arctan2(seed.direction[1], seed.direction[0])
    for angle in initial + np.arange(8) * np.pi / 8:
        axis = np.array([np.cos(angle), np.sin(angle)])
        for offset in (-.45, -.18, 0., .18, .45):
            yield Shape("ramp", offset, axis)
            yield Shape("step", offset, axis)


def signed_effect(shape, coef):
    # Compare a ramp's change in slope over half a search width, in mm.
    return float(coef[-1] * (.5 if shape.family == "ramp" else 1.))


def minimum_effect(shape):
    return MIN_SIGNAL_MM if shape.family == "step" else MIN_SIGNAL_MM * .8


def choose_shapes(seed, position, z, weight, focal, restrict_family=False):
    best = {}
    for shape in shape_hypotheses(seed, restrict_family):
        design = shape.design(position)
        if shape.family == "compact":
            valid = np.count_nonzero(design[:, -1] > .5) >= 4
        else:
            projected = position @ shape.axis - shape.parameter
            valid = np.count_nonzero(projected < -.15) >= 5 and np.count_nonzero(projected > .15) >= 5
        if not valid:
            continue
        coef = fit(design, z, weight)
        if coef is None or abs(signed_effect(shape, coef)) < minimum_effect(shape):
            continue
        loss = error(z, prediction(design, coef), focal)
        if shape.family not in best or loss < best[shape.family][0]:
            best[shape.family] = (loss, shape)
    return [shape for _, shape in best.values()]


def support_for(shape, position, sweep, held, along):
    if shape.family == "compact":
        inside = shape.design(position)[:, -1] > .5
        tracks = [np.median(position[inside & (sweep == scan)] @ np.array([-along[1], along[0]]))
                  for scan in np.unique(sweep[inside])]
        spatial = len(tracks) >= 2 and np.ptp(tracks) >= .16 * shape.parameter
        rim = np.linalg.norm(position, axis=1) > .8 * shape.parameter
        quadrants = np.unique((position[rim & ~held, 0] > 0).astype(int) * 2 + (position[rim & ~held, 1] > 0))
        train_lines = len(np.unique(sweep[inside & ~held]))
        test_lines = len(np.unique(sweep[inside & held]))
        coverage = train_lines >= 2 and test_lines >= 1 and spatial and len(quadrants) >= 3
        reason = "Limited measured interior or surrounding pavement." if not coverage else ""
        return coverage, reason, train_lines, test_lines

    across = position @ shape.axis - shape.parameter
    near = abs(across) < 1.25
    train = np.unique(sweep[near & ~held])
    test = np.unique(sweep[near & held])
    supported_sides = all(np.any(near & held & (across * sign > .06)) for sign in (-1, 1))
    reason = "" if supported_sides else "Held-out sweeps do not cover both sides."
    return supported_sides, reason, len(train), len(test)


def compact_evidence(shape, coef, position, z, sweep, held, along):
    """Check the signed feature against pavement on both sides of its scan."""
    u = position @ along / shape.parameter
    interior = shape.design(position)[:, -1] > .5
    left = (-1.3 < u) & (u < -.65)
    right = (.65 < u) & (u < 1.3)
    a, b, c = [np.unique(sweep[mask]) for mask in (interior, left, right)]
    checks = np.intersect1d(np.intersect1d(a, b), c)
    matching, reserved = 0, 0
    for scan in checks:
        same = sweep == scan
        groups = [mask & same for mask in (interior, left, right)]
        if min(mask.sum() for mask in groups) < 2:
            continue
        a, b, c = [np.median(u[mask]) for mask in groups]
        center, lo, hi = [np.median(z[mask]) for mask in groups]
        response = center - (lo + (hi - lo) * (a - b) / (c - b))
        if response * np.sign(coef[-1]) >= max(2., .35 * abs(coef[-1])):
            matching += 1
            reserved += int(np.any(held[groups[0]]))
    return matching, reserved


def crossing_evidence(shape, coef, position, z, sweep, held):
    """Check whether crossing profiles contain the fitted change within a sweep."""
    u = position @ shape.axis - shape.parameter
    offsets = z - prediction(np.column_stack((np.ones(len(position)), position)), coef[:3])
    limit = .65 if shape.family == "step" else .90
    neg = (-limit < u) & (u < -.035)
    pos = (.035 < u) & (u < limit)
    crossings = np.intersect1d(sweep[neg], sweep[pos])
    matching, reserved = 0, 0
    for scan in crossings:
        lo, hi = neg & (sweep == scan), pos & (sweep == scan)
        if min(lo.sum(), hi.sum()) < 3 or min(np.ptp(u[lo]), np.ptp(u[hi])) < .14:
            continue

        def local_line(mask):
            x = u[mask]
            centered = x - x.mean()
            slope = (centered @ offsets[mask]) / (centered @ centered)
            return slope, offsets[mask].mean() - slope * x.mean()

        left_slope, left_at_edge = local_line(lo)
        right_slope, right_at_edge = local_line(hi)
        if shape.family == "step":
            # Estimate the jump at the same boundary on each side. The nearest
            # straddling returns must also show an abrupt change over the gap.
            before = np.flatnonzero(lo)[np.argmax(u[lo])]
            after = np.flatnonzero(hi)[np.argmin(u[hi])]
            gap = u[after] - u[before]
            if gap > .40:
                continue
            adjacent = offsets[after] - offsets[before] - .5 * (left_slope + right_slope) * gap
            if adjacent * np.sign(coef[-1]) < max(2., .32 * abs(coef[-1])):
                continue
            measured = right_at_edge - left_at_edge
        else:
            measured = right_slope - left_slope
        predicted = coef[-1]
        if measured * np.sign(predicted) >= max(2., .45 * abs(predicted)):
            matching += 1
            reserved += int(np.any(held[lo]))
    return len(crossings), matching, reserved


def section(shape, coef, baseline, position, z, sweep, held, seed_width, along):
    axis = along if shape.family == "compact" else shape.axis
    normal = np.array([-axis[1], axis[0]])
    offset = 0 if shape.family == "compact" else shape.parameter
    strip = abs(position @ normal) < max(.16, .016 / seed_width)
    distance = position @ axis - offset
    ids = np.flatnonzero(strip)
    if len(ids) > 320:
        # Preserve both sets of sweeps when drawing a dense profile.
        ids = np.concatenate([part[np.linspace(0, len(part) - 1, min(160, len(part)), dtype=int)]
                              for part in (ids[~held[ids]], ids[held[ids]])])
    plane = np.column_stack((np.ones(len(position)), position))
    residual = z - prediction(plane, baseline)
    trace = np.linspace(-1.5, 1.5, 61)
    line_xy = (trace + offset)[:, None] * axis
    model = prediction(shape.design(line_xy), coef) - prediction(
        np.column_stack((np.ones(len(line_xy)), line_xy)), baseline)
    scale = 1000 * seed_width
    observed = np.column_stack((distance[ids] * scale, residual[ids], sweep[ids], held[ids]))
    return {"samples": observed.round(3).tolist(), "fit": np.column_stack((trace * scale, model)).round(3).tolist()}


def check_proposal(seed, center, sources, xy, z, sweep, held, tree, along,
                   *, profile=True, restrict_family=False):
    width = seed.width
    ids = tree.query_ball_point(center, 1.85 * width)
    if len(ids) < 24:
        return None
    position = (xy[ids] - center) / width
    z, sweep, held = z[ids], sweep[ids], held[ids]
    train = ~held
    if train.sum() < 16:
        return None
    weight = weights_by_support(xy[ids], sweep)
    focal = focus(weight, position)
    plane = np.column_stack((np.ones(len(position)), position))
    baseline = fit(plane[train], z[train], weight[train], passes=3)
    if baseline is None:
        return None
    flat = prediction(plane, baseline)
    flat_train = error(z[train], flat[train], focal[train])
    flat_test = error(z[held], flat[held], focal[held]) if held.any() else None
    possibilities = []
    shapes = choose_shapes(seed, position[train], z[train], weight[train], focal[train], restrict_family)
    for shape in shapes:
        design = shape.design(position)
        coef = fit(design[train], z[train], weight[train], passes=3)
        if coef is None or abs(signed_effect(shape, coef)) < minimum_effect(shape):
            continue
        projected = prediction(design, coef)
        train_loss = error(z[train], projected[train], focal[train])
        if flat_train - train_loss < max(.20, .10 * flat_train):
            continue
        test_loss = error(z[held], projected[held], focal[held]) if held.any() else None
        cover, reason, train_sweeps, test_sweeps = support_for(shape, position, sweep, held, along)
        gain = flat_test - test_loss if flat_test is not None else None
        if cover and gain < max(.25, .16 * flat_test):
            reason = "The shape did not improve held-out prediction enough."
        if shape.family == "step" and cover and not reason:
            ramp = Shape("ramp", shape.parameter, shape.axis).design(position)
            smooth_coef = fit(ramp[train], z[train], weight[train], passes=3)
            if smooth_coef is not None:
                smooth_error = error(z[held], prediction(ramp[held], smooth_coef), focal[held])
                if smooth_error - test_loss < max(.20, .12 * smooth_error):
                    reason = "A continuous surface predicts the held-out points nearly as well."
        crossings = None
        profiles = None
        state = "unresolved" if reason else "held-out"
        if shape.family == "compact" and not reason:
            profiles = compact_evidence(shape, coef, position, z, sweep, held, along)
            if profiles[0] == profiles[1] or not profiles[1]:
                state = "unresolved"
                reason = "Too few sweeps show the signed response against both measured flanks."
        elif shape.family != "compact":
            crossings = crossing_evidence(shape, coef, position, z, sweep, held)
            if crossings[1] < 2 or not crossings[2]:
                state = "pose-ambiguous" if not reason else "unresolved"
                reason = reason or "The height change lacks corroboration from crossing sweeps."
        accepted = state == "held-out"
        # Prefer a continuous hinge over an extra jump when the errors tie.
        penalty = .12 if shape.family == "step" else 0.
        rank = (not accepted, (test_loss if accepted else train_loss) + penalty)
        possibilities.append((rank, shape, coef, test_loss, state, reason, train_sweeps, test_sweeps,
                              crossings, profiles))
    if not possibilities:
        return None
    _, shape, coef, test_loss, state, reason, train_sweeps, test_sweeps, crossings, profiles = min(
        possibilities, key=lambda p: p[0])
    height = float(coef[-1]) if shape.family != "ramp" else None
    kind = ("Dip" if height < 0 else "Rise") if shape.family == "compact" else shape.family.capitalize()
    band = train & (np.linalg.norm(position, axis=1) < 1.45)
    refit = fit(shape.design(position[band]), z[band], weight[band], passes=3) if band.sum() >= 16 else None
    stability = abs(signed_effect(shape, coef) - signed_effect(shape, refit)) if refit is not None else None
    if state == "held-out" and (stability is None or stability > max(3., .6 * abs(signed_effect(shape, coef)))):
        state = "unresolved"
        reason = "The fitted response changes when the reference band is narrowed."

    edge = shape.family != "compact"
    feature_center = center + (width * shape.parameter * shape.axis if edge else 0.)
    size = width * (shape.parameter if not edge else 1.)
    grade = None
    if edge:
        negative_grade = float(coef[1:3] @ shape.axis)
        grade = [round(negative_grade / (10 * width), 1), round((negative_grade + coef[3]) / (10 * width), 1)]
    record = {
        "kind": kind, "state": state, "reason": reason, "sources": sources,
        "xy_m": feature_center.tolist(), "width_m": size, "axis": shape.axis.tolist() if edge else None,
        "fit_center_xy_m": center.tolist(), "search_width_m": width,
        "height_mm": height, "grade_percent": grade, "band_change_mm": stability,
        "plane_error_mm": flat_test, "shape_error_mm": test_loss, "train_sweeps": train_sweeps,
        "test_sweeps": test_sweeps, "crossings": crossings, "profiles": profiles,
    }
    if profile:
        record["profile"] = section(shape, coef, baseline, position, z, sweep, held, width, along)
    return record


def detect_shapes(xy, z, sweep, time):
    unique = np.unique(sweep)
    held = sweep % 3 == 2
    result = {"sweeps": len(unique), "held_out_sweeps": len(np.unique(sweep[held])),
              "proposals": 0, "tested": 0, "candidates": [], "note": ""}
    if len(unique) < 3 or np.count_nonzero(~held) < 16:
        result["note"] = "Too few measured sweep profiles to search this patch."
        return result
    seeds, along = find_seeds(xy[~held], z[~held], sweep[~held], time[~held])
    if along is None:
        result["note"] = "No continuous measured sweep profiles cross this patch."
        return result
    groups = group_seeds(seeds)
    result["proposals"] = len(groups)
    tree = cKDTree(xy)
    selected = []
    for family, budgets in FIT_BUDGETS.items():
        for width, budget in zip(WIDTHS_M, budgets):
            selected.extend([group for group in groups
                             if group[0].family == family and group[0].width == width][:budget])
    result["tested"] = len(selected)
    fits = [candidate for seed, center, sources in selected
            if (candidate := check_proposal(seed, center, sources, xy, z, sweep, held, tree, along)) is not None]
    fits.sort(key=lambda c: (c["state"] != "held-out",
                             -(c["plane_error_mm"] - c["shape_error_mm"]) if c["shape_error_mm"] is not None else 0.))
    for candidate in fits:
        if any(candidate["kind"] == old["kind"] and
               np.linalg.norm(np.subtract(candidate["xy_m"], old["xy_m"])) < .55 * max(candidate["width_m"], old["width_m"])
               for old in result["candidates"]):
            continue
        if explained_by_boundary(candidate, result["candidates"], xy, z, sweep, held, tree):
            continue
        result["candidates"].append(candidate)
    return result


def explained_by_boundary(candidate, accepted, xy, z, sweep, held, tree):
    """Test nearby supported boundaries on the same returns as the candidate."""
    if candidate["shape_error_mm"] is None:
        return False
    width = candidate["search_width_m"]
    origin = np.array(candidate["fit_center_xy_m"])
    rivals = []
    for boundary in accepted:
        if boundary["axis"] is None or boundary["state"] != "held-out" or boundary["kind"] == candidate["kind"]:
            continue
        axis = np.array(boundary["axis"])
        if candidate["axis"] is not None and abs(np.dot(candidate["axis"], axis)) < .92:
            continue
        delta = np.subtract(boundary["xy_m"], candidate["xy_m"])
        span = max(width, boundary["search_width_m"])
        if np.linalg.norm(delta) > 1.65 * span or abs(delta @ axis) > .60 * span:
            continue
        offset = (np.asarray(boundary["xy_m"]) - origin) @ axis / width
        rivals.append(Shape(boundary["kind"].lower(), offset, axis))
    if not rivals:
        return False

    ids = tree.query_ball_point(origin, 1.85 * width)
    position = (xy[ids] - origin) / width
    valid = held[ids]
    train = ~valid
    weight = weights_by_support(xy[ids], sweep[ids])
    tests = focus(weight, position)[valid]
    for shape in rivals:
        design = shape.design(position)
        coef = fit(design[train], z[ids][train], weight[train], passes=3)
        if coef is None:
            continue
        loss = error(z[ids][valid], prediction(design[valid], coef), tests)
        if loss < candidate["shape_error_mm"] - .20:
            return True
    return False
