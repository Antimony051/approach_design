"""Native-resolution directional camera cues for run-level crack candidates."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import time

import cv2
import numpy as np
from scipy import ndimage

from pavement.camera_evidence import corrected, local_noise, masked_blur, strip_kernel, thin
from mosaic_tiles import MosaicTiles
from .crack_graph import CLOSE_M, extract_systems, join_gaps


SEED = 3.5
GROW = 2.
SCALES = (.7, 1., 1.5, 2.5, 4.)
CHANNELS = ("dark_l", "bright_l", "bright_b", "wide_dark_l", "wide_bright_b")
WIDE_DARK_L, WIDE_BRIGHT_B = 3, 4


@dataclass
class Ridges:
    score: np.ndarray
    orientation: np.ndarray
    scale: np.ndarray
    channel: np.ndarray


def hessian(smooth):
    narrow = np.float32([0., 1., 0.])
    second = np.float32([1., -2., 1.])
    first = np.float32([-.5, 0., .5])
    xx = cv2.sepFilter2D(smooth, -1, second, narrow)
    yy = cv2.sepFilter2D(smooth, -1, narrow, second)
    xy = cv2.sepFilter2D(smooth, -1, first, first)
    separation = np.sqrt((xx - yy) ** 2 + 4 * xy ** 2)
    angle = .5 * np.arctan2(2 * xy, xx - yy)
    return .5 * (xx + yy + separation), .5 * (xx + yy - separation), angle


def remap(array, x, y):
    return cv2.remap(array, np.asarray(x, np.float32), np.asarray(y, np.float32), cv2.INTER_LINEAR)


def wide_flanks(ridges, light, original, valid, noise, pixel_m, channel):
    """Retain the directional 10, 20 and 40 mm two-flank cue."""
    images = np.stack((light * valid, original * valid, valid), axis=2).astype(np.float32)
    for mm in (10, 20, 40):
        width = round(mm / 1000 / pixel_m)
        if width < 2:
            continue
        for i, theta in enumerate(np.arange(8) * np.pi / 8):
            response, raw, support = cv2.filter2D(images, -1, strip_kernel(width, theta)).transpose(2, 0, 1)
            center = np.stack((response, raw), axis=2) / np.maximum(support[:, :, None], .01)
            dx, dy = np.rint(1.2 * width * np.array([-np.sin(theta), np.cos(theta)])).astype(int)
            flank_a = np.roll(center, (dy, dx), axis=(0, 1))
            flank_b = np.roll(center, (-dy, -dx), axis=(0, 1))
            contrast = (np.minimum(flank_a, flank_b) - center if channel == WIDE_DARK_L
                        else center - np.maximum(flank_a, flank_b))
            score = np.min(contrast, axis=2)
            valid_flanks = (support >= .74) & (np.roll(support, (dy, dx), axis=(0, 1)) >= .74)
            valid_flanks &= np.roll(support, (-dy, -dx), axis=(0, 1)) >= .74
            valid_flanks[:abs(dy)] = False
            if dy:
                valid_flanks[-abs(dy):] = False
            valid_flanks[:, :abs(dx)] = False
            if dx:
                valid_flanks[:, -abs(dx):] = False
            # These are averages over 3:1 strips. The independent signal is
            # the center-to-flank contrast after smoothing, not one raw pixel.
            effective = max(1., width / 2)
            score /= np.maximum(.18, noise / np.sqrt(effective))
            stronger = valid & valid_flanks & (score > ridges.score)
            ridges.score[stronger] = score[stronger]
            ridges.orientation[stronger] = theta
            ridges.scale[stronger] = width / 2.355
            ridges.channel[stronger] = channel


def ridge_responses(image, valid, pixel_m, origin=(0, 0), *, wide_channels=(WIDE_DARK_L, WIDE_BRIGHT_B)):
    """Scale-normalized Hessian strength, limited by bilateral profile depth."""
    lab = cv2.cvtColor(image[:, :, :3].astype(np.float32) / 255, cv2.COLOR_BGR2Lab)
    valid = valid.astype(bool)
    valid_u8 = valid.astype(np.uint8)
    eroded = cv2.erode(valid_u8, np.ones((7, 7), np.uint8),
                      borderType=cv2.BORDER_CONSTANT, borderValue=0).astype(bool)
    score = np.zeros(valid.shape, np.float32)
    ridges = Ridges(score, np.zeros_like(score), np.zeros_like(score), np.zeros(valid.shape, np.uint8))
    yy, xx = np.indices(valid.shape, dtype=np.float32)
    for k, signs, wide_channel in ((0, (1, -1), WIDE_DARK_L), (2, (-1,), WIDE_BRIGHT_B)):
        light, support = corrected(lab[:, :, k], valid, .040 / pixel_m)
        usable = eroded & (support > .60)
        for sigma in SCALES:
            smooth, weight = masked_blur(light, valid, sigma)
            original, _ = masked_blur(lab[:, :, k], valid, sigma)
            high, low, principal = hessian(smooth)
            smoothed_noise = local_noise(smooth, eroded, pixel_m, origin, floor=.32 if k == 0 else .21)
            for sign in signs:
                main, other, normal = (high, low, principal) if sign == 1 else (-low, high, principal + np.pi / 2)
                curvature = np.maximum(main, 0) * sigma ** 2
                coherence = np.clip(1 - abs(other) / np.maximum(main, 1e-5), 0, 1)
                candidate = usable & (weight > .98) & (coherence > .45) & (curvature > .24 * smoothed_noise)
                r, c = np.nonzero(candidate)
                if not len(r):
                    continue
                angle = normal[r, c]
                # A true line has two flanks of the same sign. With a one-flank edge
                # one sample remains at the center level or crosses the response.
                d = max(1.55, 2.4 * sigma)
                vx, vy = d * np.cos(angle), d * np.sin(angle)
                normal_x = np.column_stack((xx[r, c] + vx, xx[r, c] - vx))
                normal_y = np.column_stack((yy[r, c] + vy, yy[r, c] - vy))
                # OpenCV remap has a limit on either output dimension.
                depths = []
                for a in range(0, len(r), 16_000):
                    b = slice(a, a + 16_000)
                    samples = remap(smooth, normal_x[b], normal_y[b])
                    mask = remap(valid_u8, normal_x[b], normal_y[b]).all(axis=1)
                    direct = remap(original, normal_x[b], normal_y[b])
                    depth = np.min(np.minimum(sign * (samples - smooth[r[b], c[b], None]),
                                              sign * (direct - original[r[b], c[b], None])), axis=1)
                    depths.append(np.where(mask, depth, 0))
                depth = np.concatenate(depths)
                snr = np.minimum(depth, 4.2 * curvature[r, c]) / smoothed_noise[r, c]
                winner = snr > ridges.score[r, c]
                r, c = r[winner], c[winner]
                ridges.score[r, c] = snr[winner]
                ridges.orientation[r, c] = (angle[winner] + np.pi / 2) % np.pi
                ridges.scale[r, c] = sigma
                ridges.channel[r, c] = 2 if k == 2 else 0 if sign == 1 else 1
        if wide_channel in wide_channels:
            noise = local_noise(light, eroded, pixel_m, origin, floor=.80 if k == 0 else .55)
            wide_flanks(ridges, light, lab[:, :, k], usable, noise, pixel_m, wide_channel)
    return ridges


def system_pixels(score, valid, pixel_m):
    """Skeleton of the seeded hysteresis mask after closing gaps narrower than CLOSE_M."""
    grow = (score >= GROW) & valid
    labels, count = ndimage.label(grow, structure=np.ones((3, 3), bool))
    seeded = np.zeros(count + 1, bool)
    seeded[np.unique(labels[(score >= SEED) & grow])] = True
    seeded[0] = False
    size = max(3, 2 * round(CLOSE_M / pixel_m / 2) + 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
    mask = cv2.morphologyEx(seeded[labels].astype(np.uint8), cv2.MORPH_CLOSE, kernel)
    return thin(mask.astype(bool) & valid)


def process_block(canvas, extent):
    r0, r1, c0, c1 = extent
    margin = int(np.ceil(.29 / canvas.grid.step))
    row, col = max(0, r0 - margin), max(0, c0 - margin)
    if isinstance(canvas.image, MosaicTiles) and not any(canvas.image.bounds_touched(c0, r0, c1, r1)):
        return None
    image = canvas.image[row:r1 + margin, col:c1 + margin]
    valid = image[:, :, 3] > 0
    core = np.s_[r0 - row:r1 - row, c0 - col:c1 - col]
    if not valid[core].any():
        return None
    ridges = ridge_responses(image, valid, canvas.grid.step, (col, row))
    selected = system_pixels(ridges.score, valid, canvas.grid.step)[core]
    rr, cc = np.nonzero(selected)
    ids = (rr.astype(np.int64) + r0) * canvas.grid.width + cc + c0
    columns = [value[core][selected] for value in
               (ridges.score, ridges.orientation, ridges.scale, ridges.channel)]
    return extent, ids, columns, np.rint(np.clip(ridges.score[core] * 10, 0, 255)).astype(np.uint8)


class Signal:
    def __init__(self, grid, row_edges, col_edges, blocks):
        self.grid = grid
        self.row_edges = np.asarray(row_edges)
        self.col_edges = np.asarray(col_edges)
        self.blocks = blocks

    def window(self, lo, hi):
        x0, y0 = lo
        x1, y1 = hi
        out = np.zeros((y1-y0, x1-x0), np.uint8)
        for r in range(max(0, np.searchsorted(self.row_edges, y0, side="right") - 1),
                       min(len(self.row_edges) - 1, np.searchsorted(self.row_edges, y1))):
            for c in range(max(0, np.searchsorted(self.col_edges, x0, side="right") - 1),
                           min(len(self.col_edges) - 1, np.searchsorted(self.col_edges, x1))):
                r0, r1 = self.row_edges[r:r+2]
                c0, c1 = self.col_edges[c:c+2]
                values = self.blocks.get((r0, c0))
                if values is None:
                    continue
                a, b, p, q = max(r0, y0), min(r1, y1), max(c0, x0), min(c1, x1)
                out[a-y0:b-y0, p-x0:q-x0] = values[a-r0:b-r0, p-c0:q-c0]
        return out.astype(np.float32) / 10


def scan_blocks(canvas, block_m, jobs):
    grid = canvas.grid
    # Phase the detection blocks on a fixed metric grid. As the halo covers the
    # image operators' support, their cores join before tracing and measuring.
    size = max(32, round(block_m / grid.step))
    rows = [*range(0, grid.height, size), grid.height]
    cols = [*range(0, grid.width, size), grid.width]
    boxes = [(a, b, c, d) for a, b in zip(rows, rows[1:]) for c, d in zip(cols, cols[1:])]
    blocks, indices, values = {}, [], []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for result in pool.map(lambda box: process_block(canvas, box), boxes):
            if result is None:
                continue
            (r0, _, c0, _), ids, features, score = result
            blocks[r0, c0] = score
            if len(ids):
                indices.append(ids)
                values.append(features)
    signal = Signal(grid, rows, cols, blocks)
    if not indices:
        return [], {}, signal
    ids = np.concatenate(indices)
    order = np.argsort(ids)
    ids = ids[order]
    score, angle, scale, channels = (np.concatenate(columns)[order] for columns in zip(*values))
    paths, systems = extract_systems(ids, grid.width, grid.step)
    fields = {"ids": ids, "score": score, "angle": angle, "scale": scale, "channel": channels,
              "systems": systems}
    return paths, fields, signal


def describe(curve, fields, grid, signal):
    row, col = curve[:, 1], curve[:, 0]
    ids = row.astype(np.int64) * grid.width + col
    exact = np.searchsorted(fields["ids"], ids).clip(0, len(fields["ids"]) - 1)
    known = fields["ids"][exact] == ids
    indices = exact[known]
    strengths = fields["score"][indices]
    channels = fields["channel"][indices].astype(int)
    dominant = int(np.argmax(np.bincount(channels, weights=strengths, minlength=len(CHANNELS))))
    xy = grid.local(curve + .5)
    length = float(np.linalg.norm(np.diff(xy, axis=0), axis=1).sum())
    chord = float(np.linalg.norm(xy[-1] - xy[0]))
    widths = 2.355 * grid.step * 1000 * fields["scale"][indices]
    details = {"length_m": length, "median_snr": float(np.median(strengths)) if len(strengths) else 0.,
               "polarity": "dark" if dominant in (0, WIDE_DARK_L) else "bright", "channel": CHANNELS[dominant],
               "dominant_scale_px": float(np.median(fields["scale"][indices])) if len(indices) else None,
               "mosaic_width_proxy_cv": float(np.std(widths) / max(.01, np.mean(widths))) if len(widths) else None,
               "tortuosity": length / max(chord, grid.step)}
    return xy, details


def detect(canvas, context, block_m, jobs):
    begin = time.monotonic()
    paths, fields, signal = scan_blocks(canvas, block_m, jobs)
    paths = join_gaps(paths, signal, context.debris)
    described = [describe(path, fields, canvas.grid, signal) for path in paths]
    return described, signal, time.monotonic() - begin, fields.get("systems", {"systems": 0})
