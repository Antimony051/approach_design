"""Signed, measured evidence from the registered LiDAR sweeps in a tile."""

from dataclasses import dataclass
import math

import numpy as np
from scipy import ndimage
from scipy.spatial import cKDTree

from .evidence_payload import Evidence
from .evidence_thresholds import default_thresholds
from .sweep_features import WIDTHS_M, dominant_axis, profile_responses, sweep_profiles, transverse_profiles


CELL_M = .014
SCATTER_FLOOR_MM = 2.0
NEIGHBORS = np.ones((3, 3), np.uint8)
RESPONSE, SCORE, WIDTH, SCATTER, RIM, ANGLE = range(6)
SECTOR_COUNTS = np.array([bits.bit_count() for bits in range(256)], np.uint8)


@dataclass(frozen=True)
class SweepResponses:
    maps: np.ndarray
    observed: np.ndarray
    shape: tuple
    step: float
    cells: np.ndarray
    xy: np.ndarray
    sweep: np.ndarray
    axis: np.ndarray | None
    tree: cKDTree
    index: np.ndarray


def representatives(xy, size):
    cell = np.floor(xy / size).astype(int)
    distance = np.sum((xy / size - cell - .5) ** 2, axis=1)
    order = np.lexsort((distance, cell[:, 0], cell[:, 1]))
    cut = np.r_[True, np.any(np.diff(cell[order], axis=0), axis=1)]
    return cell, order[cut] if len(order) else order


def store(grid, cells, values, width, scatter, rim, angle=np.nan):
    if not len(cells):
        return
    score = abs(values) / np.maximum(SCATTER_FLOOR_MM, scatter)
    order = np.lexsort((-score, cells))
    best = order[np.unique(cells[order], return_index=True)[1]]
    indices = cells[best]
    best = best[~np.isfinite(grid[SCORE, indices]) | (score[best] > grid[SCORE, indices])]
    grid[:, cells[best]] = (values[best], score[best], np.full(len(best), 1000 * width),
                            np.broadcast_to(scatter, values.shape)[best],
                            np.broadcast_to(rim, values.shape)[best],
                            np.full(len(best), angle))


def scan_scatter(z, distance):
    # A nearest-neighbor linear prediction cancels local grade and a shared Z offset.
    span = np.maximum(distance[2:] - distance[:-2], .001)
    interpolation = z[:-2] + (z[2:] - z[:-2]) * np.diff(distance)[:-1] / span
    residual = np.pad(abs(z[1:-1] - interpolation), 1, mode="edge")
    return np.maximum(SCATTER_FLOOR_MM, 1.4826 * ndimage.median_filter(residual, size=11, mode="nearest"))


def scan_evidence(segments, z, grid_ids, relief, steps, along):
    for ids, distance, axis in segments:
        heights = z[ids]
        cells = grid_ids[ids]
        noise = scan_scatter(heights, distance)
        angle = np.degrees(np.arctan2(axis[1], axis[0])) % 360
        gaps = np.diff(distance)
        boundaries = distance[:-1] + .5 * gaps
        for width in WIDTHS_M:
            if relief is not None:
                compact, _, _, supported, _, _ = profile_responses(heights, distance, distance, width, along)
                store(relief, cells[supported], compact[supported], width, noise[supported], .25)
            _, jump, _, _, crossing, grade = profile_responses(heights, distance, boundaries, width, along)
            observed = np.diff(heights) - grade * gaps
            # A displacement extrapolated from distant flanks needs an abrupt
            # change in the adjacent measured returns as well.
            response = np.where(jump * observed > 0,
                                np.sign(jump) * np.minimum(abs(jump), 1.4 * abs(observed)), 0)
            crossing &= (gaps >= .001) & (gaps < min(.04, .6 * width))
            scattered = np.maximum(noise[:-1], noise[1:])
            store(steps, cells[:-1][crossing], response[crossing], width, scattered[crossing], .25, angle)
            store(steps, cells[1:][crossing], response[crossing], width, scattered[crossing], .25, angle)


def sector_bits(position):
    azimuth = np.arctan2(position[..., 1], position[..., 0])
    sectors = np.floor((azimuth + np.pi) * (4 / np.pi)).astype(int) % 8
    return (1 << sectors).astype(np.uint8)


def plane_residual(design, height, weight):
    gram = np.einsum("bni,bnj,bn->bij", design, design, weight)
    rhs = np.einsum("bni,bn,bn->bi", design, height, weight)
    stable = np.linalg.det(gram) > 1e-5
    coefficients = np.zeros(rhs.shape)
    coefficients[stable] = np.linalg.solve(gram[stable], rhs[stable, :, None])[..., 0]
    return height - np.einsum("bni,bi->bn", design, coefficients), stable


def band_scatter(residual, band):
    reference = np.where(band, residual, np.nan)
    center = np.nanmedian(reference, axis=1)
    mad = np.nanmedian(abs(reference - center[:, None]), axis=1)
    return np.maximum(SCATTER_FLOOR_MM, 1.4826 * mad)


def apply_xy_references(xy, z, sweep, cells, grid, anchors, neighborhoods, width):
    """Fit and reweight a batch of reference annuli on measured representatives."""
    count = np.fromiter(map(len, neighborhoods), dtype=np.intp)
    ids = np.zeros((len(anchors), count.max()), dtype=np.intp)
    observed = np.arange(ids.shape[1]) < count[:, None]
    ids[observed] = np.concatenate(neighborhoods)
    position = (xy[ids] - xy[anchors, None]) / width
    radius = np.hypot(position[..., 0], position[..., 1])
    band = observed & (radius >= .66)
    core = observed & (radius <= .38)
    bands = np.bitwise_or.reduce(np.where(band, sector_bits(position), 0), axis=1)
    rim = SECTOR_COUNTS[bands] / 8
    scans = sweep[ids]
    separated = np.max(np.where(band, scans, -1), axis=1) > np.min(
        np.where(band, scans, np.iinfo(np.int64).max), axis=1)
    use = (band.sum(axis=1) >= 8) & (rim >= .5) & core.any(axis=1) & separated
    if not use.any():
        return
    ids, position, band, core, rim, scans = (array[use] for array in (ids, position, band, core, rim, scans))
    height = z[ids] - z[anchors[use, None]]
    design = np.concatenate((np.ones(position.shape[:2] + (1,)), position), axis=2)
    scan_key = (np.arange(len(ids), dtype=np.int64)[:, None] * (int(scans.max()) + 1) + scans)
    _, member, counts = np.unique(scan_key[band], return_inverse=True, return_counts=True)
    weight = np.zeros(band.shape)
    weight[band] = 1 / np.sqrt(counts[member])
    residual, stable = plane_residual(design, height, weight)
    scale = band_scatter(residual, band)
    robust = weight * np.minimum(1., 2.2 * scale[:, None] / np.maximum(abs(residual), 1e-6))
    residual, valid = plane_residual(design, height, robust)
    scatter = band_scatter(residual, band)
    interior = np.nanmedian(np.where(core, residual, np.nan), axis=1)
    effect = np.where(residual * interior[:, None] >= 0, .5 * (residual + interior[:, None]), 0.)
    keep = core & (stable & valid)[:, None]
    row, col = np.nonzero(keep)
    store(grid, cells[ids[row, col]], effect[row, col], width, scatter[row], rim[row])


def xy_evidence(xy, z, sweep, cells, grid, tree, step):
    """Fit a robust local plane to the annulus of spatially balanced raw returns."""
    # Limit interactive work by spreading probes across the whole patch.
    stride = max(1, math.ceil(math.sqrt(len(xy) / 3400)))
    _, anchors = representatives(xy, stride * step)
    probe_spacing = stride * step
    for width in WIDTHS_M:
        if probe_spacing > width:
            continue
        neighborhoods = tree.query_ball_point(xy[anchors], 1.33 * width)
        for start in range(0, len(anchors), 128):
            batch = slice(start, start + 128)
            apply_xy_references(xy, z, sweep, cells, grid, anchors[batch], neighborhoods[batch], width)
    return probe_spacing


def grow_proposals(responses, best, along_grid, across_grid, family, settings):
    shape, step, raw_cells = responses.shape, responses.step, responses.cells
    xy, sweep, axis, tree = responses.xy, responses.sweep, responses.axis, responses.tree
    response, score, widths, scatter, _, _ = best
    strength = abs(response)
    is_step = family == "steps"
    active = (strength >= settings["grow"]) & (score >= settings["ratio"])
    regions = []
    signs = ((1, "Rise evidence"), (-1, "Dip evidence")) if family == "relief" else ((0, "Jump evidence"),)
    for sign, name in signs:
        hit = active & ((response * sign > 0) if sign else True)
        groups, count = ndimage.label(hit.reshape(shape), structure=NEIGHBORS)
        if not count:
            continue
        membership = groups.ravel()[raw_cells]
        order = np.argsort(membership, kind="stable")
        endpoints = np.searchsorted(membership[order], np.arange(1, count + 2))
        for i, window in enumerate(ndimage.find_objects(groups), 1):
            mask = groups[window] == i
            if mask.sum() < settings["cells"]:
                continue
            rows, cols = np.nonzero(mask)
            cells = (rows + window[0].start) * shape[1] + (cols + window[1].start)
            if np.max(strength[cells]) < settings["seed"]:
                continue
            members = order[endpoints[i - 1]:endpoints[i]]
            sweeps = sweep[members]
            distinct, inverse = np.unique(sweeps, return_inverse=True)
            if len(distinct) < settings["sweeps"]:
                continue
            span = None
            if axis is not None and len(distinct) > 1:
                perpendicular = np.array([-axis[1], axis[0]])
                tracks = xy[members] @ perpendicular
                by_sweep = np.bincount(inverse, weights=tracks) / np.bincount(inverse)
                span = np.ptp(by_sweep) * 1000
            strongest = members[np.argmax(strength[raw_cells[members]])]
            center = xy[strongest]
            width = float(np.median(widths[cells]))
            surrounding = np.asarray(tree.query_ball_point(center, 1.33 * width / 1000), dtype=np.intp)
            delta = xy[surrounding] - center
            band = delta[np.hypot(delta[:, 0], delta[:, 1]) >= .66 * width / 1000]
            rim_sectors = SECTOR_COUNTS[np.bitwise_or.reduce(sector_bits(band), initial=0)]
            if rim_sectors < settings["rim"]:
                continue
            along = np.any(abs(along_grid[RESPONSE, cells]) >= 3.)
            across = np.any(abs(across_grid[RESPONSE, cells]) >= 3.)
            observed = "Along + across" if along and across else "Along sweep" if along else "Across sweeps"
            amount = float(np.median(response[cells])) if sign else float(np.median(strength[cells]))
            weak = len(distinct) < 2 or rim_sectors < 5 or (span is not None and span < step * 500)
            status = "Possible pose change" if is_step and not along else (
                "Limited support" if weak else "Measured response")
            details = [
                ["Median response" if sign else "Median jump magnitude", f"{amount:+.1f} mm" if sign else f"{amount:.1f} mm"],
                ["Peak height contrast", f"{strength[cells].max():.1f} mm"],
                ["Search width", f"{width:.0f} mm"],
                ["Occupied footprint", f"{len(cells) * step ** 2:.4f} m²"],
                ["Footprint cells", str(len(cells))],
                ["Sweeps in footprint", str(len(distinct))],
                ["Cross-sweep span", f"{span:.0f} mm" if span is not None else "Unknown"],
                ["Local scatter", f"{np.median(scatter[cells]):.1f} mm"],
                ["Sampled rim sectors", f"{rim_sectors} / 8"],
                ["Responses", observed],
                ["Support", status],
            ]
            rank = float(np.median(score[cells]) * np.sqrt(len(cells)))
            regions.append((rank, window, mask, {"name": name, "details": details}))
    labels = np.zeros(shape, np.int32)
    proposals = []
    for _, window, mask, record in sorted(regions, key=lambda item: -item[0]):
        labels[window][mask] = len(proposals) + 1
        proposals.append(record)
    return labels, proposals


def lidar_responses(xyz, sweep, time, tile):
    size = tile["size_px"]
    pixel_m = tile["pixel_size_m"]
    step = max(CELL_M, pixel_m)
    left, top = tile["local_upper_left_corner_xy_m"]
    origin = np.array([left, -top])
    xy, z = xyz[:, :2] * [1, -1], xyz[:, 2] * 1000
    world_cells, balanced = representatives(xy, step)
    start = np.floor(origin / step).astype(int)
    width, height = np.floor((origin + size * pixel_m) / step).astype(int) - start + 1
    shape = (height, width)
    cols, rows = (world_cells - start).T
    if np.any((xy < origin - 1e-6) | (xy > origin + size * pixel_m + 1e-6)):
        raise ValueError("Registered points lie outside the indexed patch")
    cols = np.clip(cols, 0, width - 1)
    rows = np.clip(rows, 0, height - 1)
    cells = rows * width + cols
    observed = np.zeros(height * width, np.uint8)
    observed[cells] = 1
    maps = np.full((2, 2, 6, height * width), np.nan, np.float32)
    (relief_along, relief_across), (steps_along, steps_across) = maps
    segments = list(sweep_profiles(xy, sweep, time))
    scan_evidence(segments, z, cells, relief_along, steps_along, True)
    axis = dominant_axis([axis for _, _, axis in segments]) if segments else None
    probe_spacing = None
    if len(balanced) >= 8:
        probe_spacing = xy_evidence(xy[balanced], z[balanced], sweep[balanced], cells[balanced],
                                    relief_across, cKDTree(xy[balanced]), step)
    if axis is not None:
        main = np.arctan2(axis[1], axis[0])
        for delta in (np.pi / 4, np.pi / 2, 3 * np.pi / 4):
            angle = main + delta
            direction = np.array([np.cos(angle), np.sin(angle)])
            strips = ((ids, distance, direction) for ids, distance, _ in
                      transverse_profiles(xy, z, sweep, direction))
            scan_evidence(strips, z, cells, None, steps_across, False)

    tree = cKDTree(xy)
    offset = (np.arange(size) + .5) * pixel_m
    px, py = np.floor((origin[:, None] + offset) / step).astype(int) - start[:, None]
    index = py[:, None] * width + px
    return SweepResponses(maps, observed, shape, step, cells, xy, sweep, axis, tree, index), probe_spacing


def lidar_proposals(responses, family, settings):
    along, across = responses.maps[0 if family == "relief" else 1]
    present_a = np.isfinite(along[RESPONSE])
    present_b = np.isfinite(across[RESPONSE])
    better = present_b & (~present_a | (across[SCORE] > along[SCORE]))
    best = np.where(better, across, along)
    coverage = responses.observed + (present_a & present_b).astype(np.uint8)
    if family == "relief":
        coverage[present_b & (across[RIM] >= .75)] = 2
    index = responses.index
    labels, proposals = grow_proposals(responses, best, along, across, family, settings)
    labels = labels.ravel()[index]
    # Export only footprints visible at this patch's native RGB spacing.
    used = np.unique(labels)
    used = used[used > 0]
    mapping = np.zeros(len(proposals) + 1, np.int32)
    mapping[used] = np.arange(1, len(used) + 1)
    fields = {"width": best[WIDTH, index], "along": along[RESPONSE, index], "across": across[RESPONSE, index],
              "ratio": best[SCORE, index]}
    if family == "steps":
        # Report direction in the local XY plane, with +Y pointing up.
        fields["angle"] = (-best[ANGLE, index]) % 360
    return Evidence(best[RESPONSE, index], coverage[index], mapping[labels],
                    [proposals[i - 1] for i in used], fields)


def lidar_evidence(xyz, sweep, time, tile):
    responses, probe_spacing = lidar_responses(xyz, sweep, time, tile)
    return {family: lidar_proposals(responses, family, default_thresholds(family))
            for family in ("relief", "steps")}, probe_spacing
