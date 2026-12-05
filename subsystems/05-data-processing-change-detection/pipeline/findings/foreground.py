"""Rule out transient high returns and measure the local pavement reference."""

from functools import lru_cache

import cv2
import numpy as np

from alignment.registration import registration_at
from .geometry import design_plane, robust_plane
from .photo import delta_e_00
from .rate import value
from .spatial import bounds_of, coordinates, grid_for, sample_line


def amplitude_mm(fit, kind):
    field = {"raised_area": "height_p95_mm", "vertical_step": "max_step_height_mm",
             "depression": "depth_p95_mm"}.get(kind)
    return value(fit, field) if field else None


def ground_offset(canvas, fit, kind):
    center = np.asarray(fit.centroid[:2])
    area = canvas.surface.select(canvas.nearby(center, .50))
    clean = ~area.held
    if area.risk is not None:
        clean &= ~area.risk
    xyz = area.xyz[clean]
    if len(xyz) < 30:
        return None
    cells = np.floor((xyz[:, :2] - center) / .05).astype(int)
    _, groups = np.unique(cells, axis=0, return_inverse=True)
    z = xyz[:, 2] * 1000
    order = np.lexsort((z, groups))
    _, start, count = np.unique(groups[order], return_index=True, return_counts=True)
    chosen = order[start + np.rint(.30 * (count - 1)).astype(int)]
    design = design_plane(xyz[chosen, :2], center)
    ground = robust_plane(design, z[chosen], np.ones(len(chosen)), np.ones(len(chosen), bool))
    if ground is None or fit.centroid[2] is None:
        return None
    upper = 1000 * fit.centroid[2]
    if kind == "vertical_step":
        upper += (value(fit, "step_height_mm") or 0.) / 2
    return float(upper - ground[0])


@lru_cache(maxsize=20)
def decoded(path):
    return cv2.imread(str(path), cv2.IMREAD_COLOR)


def comparable(first, second):
    a, b = first[0], second[0]
    valid = first[1] & second[1]
    if valid.mean() < .6:
        return None
    lab1, lab2 = [cv2.cvtColor(im.astype(np.float32) / 255, cv2.COLOR_BGR2Lab) for im in (a, b)]
    difference = float(np.median(delta_e_00(lab1[valid], lab2[valid])))
    gradients = []
    for lab in (lab1, lab2):
        gray = lab[:, :, 0]
        gradients.append(np.hypot(cv2.Sobel(gray, cv2.CV_32F, 1, 0),
                                  cv2.Sobel(gray, cv2.CV_32F, 0, 1)))
    values = []
    h, w = valid.shape
    # Compensate up to 15 mm in the .005 m metric crops.
    for dx, dy in ((0, 0), (3, 0), (-3, 0), (0, 3), (0, -3), (2, 2), (-2, -2), (2, -2), (-2, 2)):
        sr = np.s_[max(0, dy):min(h, h + dy), max(0, dx):min(w, w + dx)]
        tr = np.s_[max(0, -dy):min(h, h - dy), max(0, -dx):min(w, w - dx)]
        good = first[1][sr] & second[1][tr]
        if good.sum() < 80:
            continue
        x, y = gradients[0][sr][good], gradients[1][tr][good]
        x, y = x - x.mean(), y - y.mean()
        denominator = float(np.linalg.norm(x) * np.linalg.norm(y))
        values.append(float(x @ y / denominator) if denominator > 1e-6 else 1. if difference <= 4 else 0.)
    return (max(values, default=0.), difference)


def transient_outcome(near, far, mosaic):
    near_mosaic = comparable(near, mosaic)
    comparisons = [comparable(near, view) for view in far]
    agreement = [comparable(a, b) for i, a in enumerate(far) for b in far[i + 1:]]
    if len(far) == 1:
        agreement = [comparable(far[0], mosaic)]
    comparisons = [pair for pair in comparisons if pair is not None]
    agreement = [pair for pair in agreement if pair is not None]
    if not comparisons or not agreement or near_mosaic is None:
        return "unknown", "TRANSIENT_CHECK_UNAVAILABLE", {}
    disagrees = lambda pair: pair[0] < .5 or pair[1] > 12.
    detail = {"beam_vs_mosaic_ncc": near_mosaic[0], "beam_vs_mosaic_delta_e00": near_mosaic[1],
              "beam_vs_distant": comparisons, "distant_vs_distant": agreement}
    if all(map(disagrees, comparisons)) and disagrees(near_mosaic) and not any(map(disagrees, agreement)):
        return "failed", "FOREGROUND", detail
    if any(map(disagrees, agreement)):
        return "unknown", "TRANSIENT_CHECK_UNAVAILABLE", detail
    return "passed", "TEMPORALLY_STABLE", detail


def transient_check(canvas, context, fit):
    raw = context.frames
    if raw is None or fit.time_s is None or registration_at(context.registration, fit.time_s)["status"] != "verified":
        return "unknown", "TRANSIENT_CHECK_UNAVAILABLE", {}
    track = raw.track.trajectory
    t = track.times
    near = int(np.argmin(abs(t - fit.time_s)))
    if abs(t[near] - fit.time_s) > .10 or fit.centroid[2] is None:
        return "unknown", "TRANSIENT_CHECK_UNAVAILABLE", {}
    shape = coordinates(fit.geometry)
    center = np.asarray(fit.centroid[:2])
    low, high = np.asarray(bounds_of(shape)).reshape(2, 2)
    low, high = np.maximum(low - .055, center - .20), np.minimum(high + .055, center + .20)
    grid = grid_for((*low, *high), .005)
    row, col = np.indices(grid.shape, dtype=float)
    xy = grid.local(np.column_stack((col.ravel() + .5, row.ravel() + .5)))
    level = fit.support.get("ground_level_m", fit.centroid[2])

    def crop(index):
        uv, valid = raw.project(xy, level, index)
        if valid.mean() < .6:
            return None
        col, row = np.zeros(len(uv), int), np.zeros(len(uv), int)
        col[valid], row[valid] = np.rint(uv[valid]).astype(int).T
        if context.operator is not None:
            valid &= ~context.operator[row, col]
        if valid.mean() < .6:
            return None
        path = raw.paths.get(int(track.frame_ids[index]))
        image = decoded(path) if path else None
        if image is None:
            return None
        x, y = uv.reshape((*grid.shape, 2)).astype(np.float32).transpose(2, 0, 1)
        return cv2.remap(image, x, y, cv2.INTER_LINEAR), valid.reshape(grid.shape)

    before = crop(near)
    if before is None:
        return "unknown", "TRANSIENT_CHECK_UNAVAILABLE", {}
    candidates = np.flatnonzero(abs(t - t[near]) >= .5)
    distance = np.linalg.norm(track.centers[candidates, :2] - center, axis=1)
    candidates = candidates[np.argsort(distance, kind="stable")[:22]]
    far, distant_frames = [], []
    for index in candidates:
        if any(abs(t[index] - t[j]) < .12 for j in distant_frames):
            continue
        after = crop(index)
        if after is None:
            continue
        far.append(after)
        distant_frames.append(index)
        if len(far) >= 3:
            break
    mosaic_row, mosaic_col, inside = canvas.grid.cells(xy)
    mosaic = np.zeros((len(xy), 4), np.uint8)
    mosaic[inside] = canvas.image[mosaic_row[inside], mosaic_col[inside]]
    original_tone = np.rint(255 * (mosaic[:, :3] / 255) ** (1 / .70)).astype(np.uint8)
    photo = original_tone.reshape((*grid.shape, 3)), (mosaic[:, 3] > 0).reshape(grid.shape)
    state, code, details = transient_outcome(before, far, photo)
    details.update(beam_frame=int(track.frame_ids[near]), distant_frames=track.frame_ids[distant_frames].tolist())
    return state, code, details


def stance_pattern(canvas, hypotheses):
    path = np.array([[float(row["x_m"]), float(row["y_m"])] for row in canvas.trajectory])
    if len(path) < 3:
        return []
    direction = np.gradient(path, axis=0)
    norm = np.linalg.norm(direction, axis=1)
    distances = np.r_[0., np.cumsum(np.linalg.norm(np.diff(path, axis=0), axis=1))]
    shoes = []
    for item in hypotheses:
        if item.type != "raised_area" or (amplitude_mm(item.fit, item.type) or 0) < 40:
            continue
        width, length = (value(item.fit, key) for key in ("width_m", "length_m"))
        if width is None or length is None or not (.07 <= width <= .16 and .18 <= length <= .35):
            continue
        delta = np.asarray(item.fit.centroid[:2]) - path
        i = int(np.argmin(np.linalg.norm(delta, axis=1)))
        if np.linalg.norm(delta[i]) > .6 or norm[i] < 1e-5:
            continue
        side = np.sign(delta[i] @ (direction[i, ::-1] * [-1, 1]))
        shoes.append((distances[i], side, item))
    repeating = set()
    shoes.sort(key=lambda mark: mark[0])
    for i, (position, side, _) in enumerate(shoes):
        previous = [j for j in range(i) if .4 <= position - shoes[j][0] <= .8 and side * shoes[j][1] < 0]
        following = [j for j in range(i+1, len(shoes))
                     if .4 <= shoes[j][0] - position <= .8 and side * shoes[j][1] < 0]
        if previous and following:
            repeating.update([i, *previous, *following])
    return [shoes[j][2] for j in sorted(repeating)]
