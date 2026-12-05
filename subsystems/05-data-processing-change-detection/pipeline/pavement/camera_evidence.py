"""Metric camera evidence on alpha-masked orthomosaic neighborhoods."""

import math

import cv2
import numpy as np
from scipy import ndimage, sparse
from scipy.sparse.csgraph import connected_components

from .camera_noise_cuda import cuda_mad
from .evidence_payload import Evidence
from .evidence_thresholds import EVIDENCE_THRESHOLDS, default_thresholds


LINE_WIDTHS_MM = (10, 20, 40)
PATCH_DIAMETERS_MM = (100, 200, 400)
RGB_NOISE_FLOOR = 2.0  # Provisional gray levels, pending labeled control strips.
NEIGHBORS = np.ones((3, 3), np.uint8)
MSER_MIN_DIAMETER_MM = next(spec["min"] for spec in EVIDENCE_THRESHOLDS["mser"] if spec["key"] == "diameter")


def masked_blur(gray, valid, sigma):
    radius = max(1, round(2.5 * sigma))
    size = 2 * radius + 1
    inputs = np.stack((gray * valid, valid), axis=-1).astype(np.float32)
    total, weight = cv2.GaussianBlur(inputs, (size, size), sigma,
                                    borderType=cv2.BORDER_CONSTANT).transpose(2, 0, 1)
    return total / np.maximum(weight, 1e-6), weight


def corrected(gray, valid, sigma):
    """Subtract a masked Gaussian background with finite, known support."""
    background, weight = masked_blur(gray, valid, sigma)
    return gray - background, weight


def local_noise(residual, valid, pixel_m, origin, floor=RGB_NOISE_FLOOR):
    """Sample the neighborhood MAD on a lattice and interpolate its noise scale."""
    height, width = valid.shape
    step = max(1, round(.035 / pixel_m))
    radius = max(2, round(.085 / pixel_m))
    x0, y0 = -np.array(origin) % step - step
    ys = np.arange(y0, height + step, step)
    xs = np.arange(x0, width + step, step)
    mad = cuda_mad(residual, valid, xs, ys, step, radius, floor)
    if mad is None:
        mad = cpu_mad(residual, valid, xs, ys, radius, floor)
    cols, rows = np.meshgrid((np.arange(width, dtype=np.float32) - x0) / step,
                            (np.arange(height, dtype=np.float32) - y0) / step)
    return cv2.remap(mad, cols, rows, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def cpu_mad(residual, valid, xs, ys, radius, floor):
    mad = np.full((len(ys), len(xs)), floor, np.float32)
    for i, y in enumerate(ys):
        for j, x in enumerate(xs):
            region = np.s_[max(0, y - radius):y + radius + 1, max(0, x - radius):x + radius + 1]
            values = residual[region][valid[region]]
            if len(values) >= 9:
                mad[i, j] = max(floor, 1.4826 * np.median(abs(values - np.median(values))))
    return mad


def strip_kernel(width, theta):
    radius = math.ceil(width * math.sqrt(10) / 2)
    y, x = np.mgrid[-radius:radius + 1, -radius:radius + 1]
    along, across = np.cos(theta), np.sin(theta)
    kernel = np.zeros(x.shape, np.float32)
    # Area-sample the rotated rectangle so even and diagonal widths keep their mass.
    for u in (-1/3, 0, 1/3):
        for v in (-1/3, 0, 1/3):
            tangent = (x + u) * along + (y + v) * across
            normal = -(x + u) * across + (y + v) * along
            kernel += (abs(tangent) < 1.5 * width) & (abs(normal) < .5 * width)
    return kernel / kernel.sum()


def trace_lines(active, directions):
    """Join compatible neighboring tangents. Multiple directions allow junctions."""
    ids = np.full(active.shape, -1, np.int32)
    ids[active] = np.arange(active.sum(), dtype=np.int32)
    links = []
    for dy, dx, angle in ((0, 1, 0), (1, 1, 2), (1, 0, 4), (1, -1, 6)):
        a = np.s_[:id_end(dy), max(0, -dx):id_end(dx)]
        b = np.s_[dy:, max(0, dx):id_end(-dx)]
        allowed = sum(1 << ((angle + offset) % 8) for offset in range(-2, 3))
        joined = active[a] & active[b] & ((directions[a] & directions[b] & allowed) != 0)
        links.append(np.stack((ids[a][joined], ids[b][joined])))
    x, y = np.concatenate(links, axis=1)
    graph = sparse.csr_matrix((np.ones(len(x), np.uint8), (x, y)), shape=(active.sum(), active.sum()))
    _, components = connected_components(graph, directed=False)
    labels = np.zeros(active.shape, np.int32)
    labels[active] = components + 1
    return labels


def id_end(offset):
    return -offset if offset > 0 else None


def thin(mask):
    """Thin the footprint with Zhang-Suen's two directional deletion passes."""
    padded = np.pad(mask, 1)
    core = padded[1:-1, 1:-1]
    ring = (padded[:-2, 1:-1], padded[:-2, 2:], padded[1:-1, 2:], padded[2:, 2:],
            padded[2:, 1:-1], padded[2:, :-2], padded[1:-1, :-2], padded[:-2, :-2])
    while True:
        changed = False
        for i, j in ((2, 4), (0, 6)):
            count = sum(ring, start=np.zeros(mask.shape, np.uint8))
            transitions = sum((~a & b for a, b in zip(ring, ring[1:] + ring[:1])),
                              start=np.zeros(mask.shape, np.uint8))
            first = ring[0] & ring[2] & ring[j]
            second = ring[i] & ring[4] & ring[6]
            remove = core & (count >= 2) & (count <= 6) & (transitions == 1) & ~first & ~second
            core[remove] = False
            changed |= remove.any()
        if not changed:
            break
    return core


def skeleton_length(mask):
    core = thin(mask)
    horizontal = core[:, :-1] & core[:, 1:]
    vertical = core[:-1] & core[1:]
    diagonal = (~core[:-1, 1:] & ~core[1:, :-1]) & core[:-1, :-1] & core[1:, 1:]
    diagonal_back = (~core[:-1, :-1] & ~core[1:, 1:]) & core[:-1, 1:] & core[1:, :-1]
    return float(horizontal.sum() + vertical.sum() + math.sqrt(2) * (diagonal.sum() + diagonal_back.sum()))


def rank_regions(shape, regions):
    labels = np.zeros(shape, np.int32)
    proposals = []
    for _, region, mask, record in sorted(regions, key=lambda item: -item[0]):
        available = labels[region][mask] == 0
        if available.sum() < .45 * mask.sum():
            continue
        destination = labels[region]
        destination[mask & (destination == 0)] = len(proposals) + 1
        proposals.append(record)
    return labels, proposals


def line_responses(gray, valid, pixel_m, origin):
    light, bg = corrected(gray, valid, .055 / pixel_m)
    residual, hp_support = corrected(gray, valid, max(.65, .005 / pixel_m))
    noise = local_noise(residual, valid & (hp_support >= .55), pixel_m, origin)
    usable = valid & (bg >= .55)
    data = np.stack((np.where(usable, light, 0), usable), axis=-1).astype(np.float32)
    contrast = np.zeros(gray.shape, np.float32)
    widths = np.full(gray.shape, np.nan, np.float32)
    angles = widths.copy()
    coverage = valid.astype(np.uint8)
    angle_scores = []
    for i, theta in enumerate(np.arange(8) * np.pi / 8):
        directional = np.zeros_like(contrast)
        for mm in LINE_WIDTHS_MM:
            if mm / 1000 < 2 * pixel_m:
                continue
            width = round(mm / 1000 / pixel_m)
            dx, dy = np.rint(1.2 * width * np.array([-np.sin(theta), np.cos(theta)])).astype(int)
            c, wc = cv2.filter2D(data, -1, strip_kernel(width, theta),
                                 borderType=cv2.BORDER_CONSTANT).transpose(2, 0, 1)
            flank = lambda a, sign: np.roll(a, (sign * dy, sign * dx), axis=(0, 1))
            weight = np.minimum(wc, np.minimum(flank(wc, 1), flank(wc, -1)))
            eligible = usable & (weight >= .74)
            edge_y, edge_x = abs(dy), abs(dx)
            if edge_y:
                eligible[:edge_y] = eligible[-edge_y:] = False
            if edge_x:
                eligible[:, :edge_x] = eligible[:, -edge_x:] = False
            center = c / np.maximum(wc, 1e-6)
            response = np.maximum(0, np.minimum(flank(center, 1), flank(center, -1)) - center)
            stronger = eligible & ((response > contrast) | ~np.isfinite(widths))
            contrast[stronger], widths[stronger], angles[stronger] = response[stronger], mm, i * 22.5
            coverage[stronger] = 1 + ((weight[stronger] >= .94) & (bg[stronger] >= .88))
            np.maximum(directional, np.where(eligible, response, 0), out=directional)
        angle_scores.append(directional)
    compatible = .80 * contrast
    strengths = [np.where(directional >= compatible, directional / noise, 0.) for directional in angle_scores]
    evaluated = np.isfinite(widths)
    fields = {"score": np.where(evaluated, contrast / noise, np.nan), "width": widths, "angle": angles}
    return np.where(evaluated, contrast, np.nan), coverage, fields, strengths


def line_proposals(responses, pixel_m, settings):
    contrast, coverage, fields, strengths = responses
    score = fields["score"]
    grow = settings["grow"]
    min_path = settings["length"] / 1000
    directions = np.zeros(contrast.shape, np.uint8)
    for i, directional in enumerate(strengths):
        directions[directional >= grow] |= np.uint8(1 << i)
    labels = trace_lines(score >= grow, directions)
    regions = []
    for index, window in enumerate(ndimage.find_objects(labels), 1):
        if np.hypot(*(s.stop - s.start for s in window)) * pixel_m < min_path:
            continue
        mask = labels[window] == index
        local = score[window][mask]
        if local.max() < settings["seed"]:
            continue
        length = skeleton_length(mask) * pixel_m
        if length < min_path:
            continue
        strength = float(np.median(local))
        rank = strength * np.sqrt(length / .1)
        regions.append((rank, window, mask, {"name": "Dark line", "details": [
            ["Supported path", f"{length * 1000:.0f} mm"],
            ["Median contrast", f"{np.median(contrast[window][mask]):.1f} gray"],
            ["Median contrast / noise", f"{strength:.2f}"],
            ["Peak contrast / noise", f"{local.max():.2f}"],
            ["Path rank score", f"{rank:.2f}"],
        ]}))
    labels, proposals = rank_regions(contrast.shape, regions)
    return Evidence(contrast, coverage, labels, proposals, fields)


def line_evidence(gray, valid, pixel_m, origin=(0, 0)):
    return line_proposals(line_responses(gray, valid, pixel_m, origin), pixel_m, default_thresholds("lines"))


def scharr(gray, valid):
    eligible = cv2.erode(valid.astype(np.uint8), NEIGHBORS, borderType=cv2.BORDER_CONSTANT,
                         borderValue=0).astype(bool)
    dc, dr = (cv2.Scharr(gray, cv2.CV_32F, dx, dy, scale=1 / 32) for dx, dy in ((1, 0), (0, 1)))
    return np.where(eligible, np.hypot(dc, dr), np.nan)


def rim_metrics(mask, gradient, edge_floor=3.):
    rim = mask & ~cv2.erode(mask.astype(np.uint8), NEIGHBORS, borderType=cv2.BORDER_CONSTANT,
                            borderValue=0).astype(bool)
    gradient = gradient[rim]
    supported = np.isfinite(gradient)
    return float(supported.mean()), float(np.count_nonzero(gradient[supported] >= edge_floor) /
                                          max(1, supported.sum()))


def disk_area_pixels(diameter_mm, pixel_m):
    return max(8, round(np.pi * (diameter_mm / 2000 / pixel_m) ** 2))


def mser_responses(gray, valid, pixel_m):
    light, bg = corrected(gray, valid, .19 / pixel_m)
    eligible = valid & (bg >= .5)
    gradient = scharr(light, eligible)
    smooth, _ = masked_blur(light, eligible, .8)
    min_area = disk_area_pixels(MSER_MIN_DIAMETER_MM, pixel_m)
    max_area = max(min_area + 1, round(np.pi * (.25 / pixel_m) ** 2))
    detector = cv2.MSER_create(5, min_area, max_area, .28)
    # OpenCV's second grayscale pass grows bright regions. Give invalid pixels
    # the opposite polarity so they are excluded from stable level sets.
    detector.setPass2Only(True)
    pad = max(1, round(.022 / pixel_m))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * pad + 1, 2 * pad + 1))
    regions = []
    for sign, name in ((-1, "Stable dark patch"), (1, "Stable bright patch")):
        pixels = np.where(eligible, np.clip(np.rint(127 + sign * smooth), 1, 254), 0).astype(np.uint8)
        points, boxes = detector.detectRegions(np.pad(pixels, 1))
        for region, (x, y, w, h) in zip(points, boxes):
            x, y = x - 1, y - 1
            if min(w, h) * pixel_m < .035 or len(region) / (w * h) < .30 or min(w, h) / max(w, h) < .23:
                continue
            x0, y0 = max(0, x - pad), max(0, y - pad)
            window = np.s_[y0:y + h + pad, x0:x + w + pad]
            mask = np.zeros(eligible[window].shape, bool)
            cx, cy = (region - [x0 + 1, y0 + 1]).T
            mask[cy, cx] = True
            if np.any(mask & ~eligible[window]):
                continue
            ring = cv2.dilate(mask.astype(np.uint8), kernel).astype(bool) & ~mask
            ref = ring & eligible[window]
            if not ref.any():
                continue
            inside = light[window][mask]
            amount = float(np.median(inside) - np.median(light[window][ref]))
            if sign * amount <= 0:
                continue
            measured, boundary = rim_metrics(mask, gradient[window])
            rank = abs(amount) * (.45 + .55 * boundary) * measured
            px_area = int(mask.sum())
            equivalent_diameter = 2000 * pixel_m * np.sqrt(px_area / np.pi)
            record = {"name": name, "amount": amount, "pixels": px_area, "edge_percent": 100 * boundary,
                      "details": [
                ["Luminance contrast", f"{amount:+.1f} gray"],
                ["Equivalent diameter", f"{equivalent_diameter:.1f} mm"],
                ["Region area", f"{px_area * pixel_m ** 2 * 10000:.1f} cm²"],
                ["Perimeter evaluated", f"{measured:.0%}"],
                ["Scharr edge coverage", f"{boundary:.0%}"],
                ["Background sampled", f"{ref.sum() / max(1, ring.sum()):.0%}"],
            ]}
            regions.append((rank, window, mask, record))
    labels, proposals = rank_regions(gray.shape, regions)
    amounts = np.array([0, *(record["amount"] for record in proposals)], np.float32)
    coverage = valid.astype(np.uint8) + (np.isfinite(gradient) & (bg >= .88))
    return np.where(eligible, amounts[labels], np.nan), coverage, {"gradient": gradient}, regions


def mser_proposals(responses, pixel_m, settings):
    response, coverage, fields, regions = responses
    min_area = disk_area_pixels(settings["diameter"], pixel_m)
    admitted = [region for region in regions if region[3]["pixels"] >= min_area
                and abs(region[3]["amount"]) >= settings["contrast"]
                and region[3]["edge_percent"] >= settings["edge"]]
    labels, proposals = rank_regions(response.shape, admitted)
    return Evidence(response, coverage, labels, proposals, fields)


def mser_evidence(gray, valid, pixel_m):
    return mser_proposals(mser_responses(gray, valid, pixel_m), pixel_m, default_thresholds("mser"))


def masked_median(grid, rows, cols, offsets, radius):
    """Measure real disk/ring samples in small batches, excluding alpha holes."""
    padded = np.pad(grid, radius, constant_values=np.nan)
    dy, dx = offsets + radius
    median = np.full(len(rows), np.nan, np.float32)
    coverage = np.empty(len(rows), np.float32)
    for start in range(0, len(rows), 192):
        batch = slice(start, start + 192)
        values = padded[rows[batch, None] + dy, cols[batch, None] + dx]
        share = np.isfinite(values).mean(axis=1)
        enough = share >= .66
        median[batch][enough] = np.nanmedian(values[enough], axis=1)
        coverage[batch] = share
    return median, coverage


def texture_responses(gray, valid, pixel_m, origin, core):
    hp, bg = corrected(gray, valid, max(.65, .005 / pixel_m))
    stride = max(1, round(.016 / pixel_m))
    x0, y0 = (-np.array(origin)) % stride
    grid = np.where(valid & (bg >= .63), abs(hp), np.nan)[y0::stride, x0::stride]
    if not grid.size:
        empty = np.full(gray.shape, np.nan, np.float32)
        return empty, valid.astype(np.uint8), {"width": empty, "gradient": empty}
    margin = max(1, round(.095 / pixel_m))
    r, c = np.indices(grid.shape)
    y_min, y_max, _ = core[0].indices(gray.shape[0])
    x_min, x_max, _ = core[1].indices(gray.shape[1])
    keep = (np.isfinite(grid) & (r * stride + y0 >= y_min - margin) &
            (r * stride + y0 < y_max + margin) & (c * stride + x0 >= x_min - margin) &
            (c * stride + x0 < x_max + margin))
    rows, cols = r[keep], c[keep]
    response = np.full(grid.shape, np.nan, np.float32)
    widths = response.copy()
    coverage = keep.astype(np.uint8)
    for mm in PATCH_DIAMETERS_MM:
        outer = mm / 2000 / (pixel_m * stride)
        radius = math.ceil(1.5 * outer)
        dy, dx = np.mgrid[-radius:radius + 1, -radius:radius + 1]
        distance = np.hypot(dx, dy)
        disk = np.array(np.nonzero(distance <= outer)) - radius
        ring = np.array(np.nonzero((distance >= 1.13 * outer) & (distance <= 1.5 * outer))) - radius
        inside, sup_a = masked_median(grid, rows, cols, disk, radius)
        outside, sup_b = masked_median(grid, rows, cols, ring, radius)
        difference = inside - outside
        old = response[rows, cols]
        best = np.isfinite(difference) & (~np.isfinite(old) | (abs(difference) > abs(old)))
        response[rows[best], cols[best]] = difference[best]
        widths[rows[best], cols[best]] = mm
        coverage[rows[best], cols[best]] = 1 + (np.minimum(sup_a, sup_b)[best] >= .92)

    # Nearest sampled disk centers preserve unsampled areas and keep the alpha
    # mask at native resolution. Region evidence is connected on the metric grid.
    y = np.clip(np.rint((np.arange(gray.shape[0]) - y0) / stride).astype(int), 0, grid.shape[0] - 1)
    x = np.clip(np.rint((np.arange(gray.shape[1]) - x0) / stride).astype(int), 0, grid.shape[1] - 1)
    index = np.ix_(y, x)
    response = np.where(valid, response[index], np.nan)
    widths = widths[index]
    gradient = scharr(gray, valid)
    return response, np.where(valid, np.maximum(1, coverage[index]), 0), {"width": widths, "gradient": gradient}


def texture_proposals(responses, pixel_m, settings):
    response, coverage, fields = responses
    widths, gradient = fields["width"], fields["gradient"]
    min_area = settings["area"] / 10000
    regions = []
    for sign, name in ((1, "Rougher patch"), (-1, "Smoother patch")):
        labels, _ = ndimage.label(sign * response >= settings["grow"], structure=NEIGHBORS)
        for i, window in enumerate(ndimage.find_objects(labels), 1):
            mask = labels[window] == i
            area = mask.sum() * pixel_m ** 2
            strengths = sign * response[window][mask]
            if area < min_area or strengths.max() < settings["seed"]:
                continue
            amount = float(np.median(strengths))
            measured, boundary = rim_metrics(mask, gradient[window])
            if 100 * boundary < settings["edge"]:
                continue
            rank = amount * (.72 + .28 * boundary) * np.sqrt(area / .01)
            regions.append((rank, window, mask, {"name": name, "details": [
                ["Median texture contrast", f"{sign * amount:+.1f} gray"],
                ["Peak texture contrast", f"{strengths.max():.1f} gray"],
                ["Response area", f"{area * 10000:.1f} cm²"],
                ["Dominant disk", f"{np.median(widths[window][mask]):.0f} mm"],
                ["Perimeter evaluated", f"{measured:.0%}"],
                ["Scharr edge coverage", f"{boundary:.0%}"],
            ]}))
    labels, proposals = rank_regions(response.shape, regions)
    return Evidence(response, coverage, labels, proposals, fields)


def texture_evidence(gray, valid, pixel_m, origin, core):
    return texture_proposals(texture_responses(gray, valid, pixel_m, origin, core),
                             pixel_m, default_thresholds("texture"))
