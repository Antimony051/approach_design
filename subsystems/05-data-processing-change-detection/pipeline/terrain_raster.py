"""Orthorectify source images and export metric detector inputs."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json

import cv2
import numpy as np

from mosaic_tiles import INDEX, MosaicTiles, resample
from mosaic_camera import make_view, project, velocities
from terrain_bundle import intersect_surface


@dataclass(frozen=True)
class Raster:
    left: float
    top: float
    step: float
    width: int
    height: int

    @property
    def bounds(self):
        return [self.left, self.top - self.height * self.step,
                self.left + self.width * self.step, self.top]

    def xy(self, x0, y0, x1, y1):
        x = self.left + (np.arange(x0, x1, dtype=np.float32) + .5) * self.step
        y = self.top - (np.arange(y0, y1, dtype=np.float32) + .5) * self.step
        return x[None, :], y[:, None]

    def pixel_bounds(self, low, high):
        a = np.floor((low[0] - self.left) / self.step).astype(int)
        b = np.ceil((high[0] - self.left) / self.step).astype(int)
        c = np.floor((self.top - high[1]) / self.step).astype(int)
        d = np.ceil((self.top - low[1]) / self.step).astype(int)
        return max(a, 0), max(c, 0), min(self.width, b), min(self.height, d)


def camera_footprints(indices, centers, matrices, k, distortion, size, terrain):
    xx, yy = np.meshgrid(np.linspace(0, size[0] - 1, 19), np.linspace(0, size[1] - 1, 15))
    uv = cv2.undistortPoints(np.column_stack((xx.ravel(), yy.ravel())), k, distortion)[:, 0]
    ray = np.column_stack((uv, np.ones(len(uv))))
    footprints = {}
    for i in indices:
        directions = ray @ matrices[i]
        if (directions[:, 2] >= -.25).any():
            continue
        origins = np.broadcast_to(centers[i], directions.shape)
        level = intersect_surface(origins, directions, None)
        relief = intersect_surface(origins, directions, terrain)
        footprints[i] = np.minimum(level.min(axis=0), relief.min(axis=0)) - .09, np.maximum(
            level.max(axis=0), relief.max(axis=0)) + .09
    if not footprints:
        raise ValueError("No downward-looking frames can cover the pavement.")
    return footprints


def image_weights(mask, k):
    h, w = mask.shape
    mask = mask.copy()
    border = 13
    mask[:border] = mask[-border:] = 0
    mask[:, :border] = mask[:, -border:] = 0
    distance = cv2.distanceTransform(mask, cv2.DIST_L2, 3)
    y, x = np.ogrid[:h, :w]
    radial = ((x - k[0, 2]) / (.52 * w)) ** 2 + ((y - k[1, 2]) / (.56 * h)) ** 2
    return (np.clip((distance - 4) / 105, 0, 1) ** 1.6 * np.exp(-1.65 * radial)).astype(np.float32)


class Blend:
    """Select a well-framed view where overlapping image values disagree."""

    def __init__(self, height, width, track_frames=False):
        self.color = np.zeros((height, width, 3), np.float32)
        self.square = np.zeros((height, width), np.float32)
        self.weight = np.zeros((height, width), np.float32)
        self.top = np.zeros((height, width), np.float32)
        self.best = np.zeros((height, width, 3), np.uint8)
        self.best_frame = np.full((height, width), -1, np.int32) if track_frames else None
        self.frame_count = np.zeros((height, width), np.uint16) if track_frames else None
        self.prefer_best = None

    def add(self, area, rgb, weight, frame_id=None):
        weight = np.where(weight > .00045, weight, 0)
        gray = cv2.cvtColor(rgb, cv2.COLOR_BGR2GRAY).astype(np.float32)
        self.color[area] += rgb * weight[:, :, None]
        self.square[area] += gray * gray * weight
        self.weight[area] += weight
        better = weight > self.top[area]
        self.top[area][better] = weight[better]
        self.best[area][better] = rgb[better]
        if self.best_frame is not None:
            self.best_frame[area][better] = frame_id

    def count_frame(self, area, weight):
        # The threshold depends on the final maximum, so count after blending.
        self.frame_count[area] += (weight > .00045) & (weight > .1 * self.top[area])

    def provenance(self):
        return {"best_frame": self.best_frame, "top_weight": self.top,
                "frame_count": self.frame_count, "prefer_best": self.prefer_best,
                "seams": frame_seams(self.best_frame, self.prefer_best)}

    def raster(self):
        valid = self.weight > .00045
        np.divide(self.color, self.weight[:, :, None], out=self.color, where=valid[:, :, None])
        np.divide(self.square, self.weight, out=self.square, where=valid)
        gray = cv2.cvtColor(self.color, cv2.COLOR_BGR2GRAY)
        sigma = np.sqrt(np.maximum(0, self.square - gray * gray))
        # A transition to the best observed image avoids averaging heavily
        # misregistered detail and short-lived foreground into the texture.
        prefer = cv2.GaussianBlur(np.clip((sigma - 4.5) / 12, 0, 1), (0, 0), 2.1)
        if self.best_frame is not None:
            self.prefer_best = (prefer >= .5) & valid
        curve = np.rint(255 * (np.arange(256) / 255.) ** .70).astype(np.uint8)
        averaged = self.color * (1 - prefer[:, :, None]) + self.best * prefer[:, :, None]
        out = np.empty((*valid.shape, 4), np.uint8)
        out[:, :, :3] = curve[np.clip(averaged + .5, 0, 255).astype(np.uint8)]
        out[:, :, 3] = valid * 255
        out[~valid, :3] = 0
        return out


def frame_seams(best_frame, prefer_best):
    """Mark both sides of visible frame and blend-mode boundaries."""
    seam = np.zeros(best_frame.shape, bool)
    for a, b in ((np.s_[:-1, :], np.s_[1:, :]), (np.s_[:, :-1], np.s_[:, 1:])):
        edge = ((best_frame[a] >= 0) & (best_frame[b] >= 0)
                & ((best_frame[a] != best_frame[b]) | (prefer_best[a] != prefer_best[b])))
        seam[a] |= edge
        seam[b] |= edge
    return seam


def surface_raster(terrain, raster):
    # Account for cell-center indexing and the terrain grid's increasing Y.
    x, y = raster.xy(0, 0, raster.width, raster.height)
    u, v = np.broadcast_arrays((x - terrain.x0) / terrain.step, (y - terrain.y0) / terrain.step)
    z = cv2.remap(terrain.elevation, u.copy(), v.copy(), cv2.INTER_LINEAR,
                  borderMode=cv2.BORDER_REPLICATE)
    dist = cv2.remap(terrain.distance, u.copy(), v.copy(), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT, borderValue=9)
    nearest = cv2.remap(terrain.observed.astype(np.uint8), u.copy(), v.copy(), cv2.INTER_NEAREST,
                        borderMode=cv2.BORDER_CONSTANT)
    support = np.where(nearest, 2, dist < .20).astype(np.uint8)
    fade = np.clip((.22 - dist) / .08, 0, 1)
    return z * fade, support


def render(rec, centers, matrices, gyro, k, distortion, size, mask, terrain, gsd, output, tile_px=1280):
    stride = max(2, (len(centers) + 524) // 525)
    indices = np.unique(np.r_[np.arange(0, len(centers), stride), len(centers) - 1])
    footprints = camera_footprints(indices, centers, matrices, k, distortion, size, terrain)
    b = np.array(list(footprints.values()))
    low = np.floor(b[:, 0, :].min(axis=0) / gsd).astype(int)
    high = np.ceil(b[:, 1, :].max(axis=0) / gsd).astype(int)
    width, height = map(int, high - low)
    raster = Raster(float(low[0] * gsd), float(high[1] * gsd), gsd, width, height)
    weight = image_weights(mask, k)
    speed = velocities(centers, rec.times)
    views = {i: make_view(int(rec.frame_ids[i]), rec.paths[i], rec.times[i], centers[i],
                          speed[i], matrices[i], gyro, size[1]) for i in footprints}

    # Find sparse tiles reached by a projected frame, plus the neighbor
    # radius used by the blend-mode and seam operators.
    halo = 10
    touched = {}
    for i, (lower, upper) in footprints.items():
        minx, miny, maxx, maxy = raster.pixel_bounds(lower, upper)
        for y in range(miny // tile_px * tile_px, maxy, tile_px):
            for x in range(minx // tile_px * tile_px, maxx, tile_px):
                touched.setdefault((x, y), []).append(i)

    @lru_cache(maxsize=28)
    def read(i):
        view = views[i]
        rgb = cv2.imread(str(view.path), cv2.IMREAD_COLOR)
        if rgb is None:
            raise ValueError(f"Cannot decode frame {view.path}")
        return rgb

    index = output / INDEX
    index.parent.mkdir()
    records = []
    coverage = np.zeros(3, dtype=np.int64)
    for j, (col, row) in enumerate(sorted(touched, key=lambda p: (p[0], p[1]))):
        w, h = min(tile_px, width - col), min(tile_px, height - row)
        x0, y0 = max(0, col - halo), max(0, row - halo)
        x1, y1 = min(width, col + w + halo), min(height, row + h + halo)
        region = Raster(raster.left + x0 * gsd, raster.top - y0 * gsd, gsd, x1-x0, y1-y0)
        z, support = surface_raster(terrain, region)
        terrain_blend = Blend(region.height, region.width, track_frames=True)
        level_blend = Blend(region.height, region.width)
        render_views = []
        neighbors = {i for p, q in ((a, b) for a in (col-tile_px, col, col+tile_px)
                                     for b in (row-tile_px, row, row+tile_px))
                     for i in touched.get((p, q), [])}
        for i in sorted(neighbors):
            a, b, c, d = region.pixel_bounds(*footprints[i])
            if c <= a or d <= b:
                continue
            area = np.s_[b:d, a:c]
            # All tiles evaluate the exact same global pixel centers.
            x, y = raster.xy(a+x0, b+y0, c+x0, d+y0)
            view = views[i]
            for blend, surface in ((terrain_blend, z[area]), (level_blend, 0)):
                u, v = project(view, x, y, surface, k, distortion)
                sample = cv2.remap(weight, u, v, cv2.INTER_LINEAR)
                colors = cv2.remap(read(i), u, v, cv2.INTER_LINEAR)
                blend.add(area, colors, sample, view.frame_id)
            render_views.append((i, area, x, y))
        core_y, core_x = row - y0, col - x0
        core = np.s_[core_y:core_y + h, core_x:core_x + w]
        if not terrain_blend.weight[core].any():
            continue
        for i, area, x, y in render_views:
            u, v = project(views[i], x, y, z[area], k, distortion)
            terrain_blend.count_frame(area, cv2.remap(weight, u, v, cv2.INTER_LINEAR))
        image = terrain_blend.raster()[core]
        flat = level_blend.raster()[core]
        supported = support[core]
        visible = image[:, :, 3] > 0
        if not visible.any():
            continue
        coverage += np.bincount(supported[visible], minlength=3)
        name = f"r{row:06d}_c{col:06d}"
        assets = {"image": f"{name}.png", "flat": f"{name}-flat.png",
                  "support": f"{name}-support.png", "provenance": f"{name}-provenance.npz"}
        for kind, pixels in (("image", image), ("flat", flat), ("support", supported)):
            write_raster(index.parent / assets[kind], pixels, 3)
        np.savez_compressed(index.parent / assets["provenance"],
                            **{k: v[core] for k, v in terrain_blend.provenance().items()})
        bounds = [raster.left + col * gsd, raster.top - (row+h) * gsd,
                  raster.left + (col+w) * gsd, raster.top - row * gsd]
        records.append({**assets, "origin_col_row": [col, row], "size_px": [w, h], "bounds_local_m": bounds})
        if j % 12 == 0:
            print(f"Rendering mosaic tile {j + 1}/{len(touched)}", flush=True)
    metadata = {"size_px": [width, height], "tile_size_px": tile_px, "pixel_size_m": gsd,
                "bounds_local_m": raster.bounds, "tiles": records}
    index.write_text(json.dumps(metadata) + "\n", encoding="utf-8")
    (index.parent / "index.js").write_text("window.PAVEWATCH_MOSAIC = " + json.dumps(metadata) + ";\n",
                                          encoding="utf-8")
    return raster, MosaicTiles(index), list(footprints), coverage


def write_raster(path, image, compression=5):
    if not cv2.imwrite(str(path), image, [cv2.IMWRITE_PNG_COMPRESSION, compression]):
        raise OSError(f"Couldn't write {path}")


def preview(image, kind="image", width=2800):
    height, cols = image.shape[:2]
    scale = min(1, width / max(cols, height))
    small = resample(image, (0, 0, cols, height),
                     (max(1, round(height * scale)), max(1, round(cols * scale))), kind)
    return small


def tile_starts(length, size, stride):
    if length <= size:
        return [0]
    return sorted(set(range(0, length - size + 1, stride)) | {length - size})


def detector_tiles(out, raster, image, xyz, returns, size=512, stride=384):
    """Pair fixed-size ortho image tiles with original registered LiDAR samples."""
    if not (32 <= stride <= size <= 2048):
        raise ValueError("Tile stride must be between 32 and the tile size.")
    target = out / "tiles"
    target.mkdir()
    finite = np.isfinite(xyz).all(axis=1)
    src = np.flatnonzero(finite)
    x_order = np.argsort(xyz[src, 0])
    src = src[x_order]
    points = xyz[src]
    col = (points[:, 0].astype(np.float64) - raster.left) / raster.step
    row = (raster.top - points[:, 1].astype(np.float64)) / raster.step
    total = 0
    with (target / "index.jsonl").open("w") as index:
        for x in tile_starts(raster.width, size, stride):
            a, b = np.searchsorted(col, [x, x + size])
            for y in tile_starts(raster.height, size, stride):
                zone = np.s_[y:y + size, x:x + size]
                if not any(image.bounds_touched(x, y, x + size, y + size)):
                    continue
                rgb = image[zone]
                photo = rgb[:, :, 3] != 0
                if photo.sum() < size * size * .13:
                    continue
                name = f"r{y:06d}_c{x:06d}"
                evidence = image.window(*zone, "support")
                support = np.zeros((size, size), np.uint8)
                support[:rgb.shape[0], :rgb.shape[1]] = evidence
                patch = np.zeros((size, size, 4), np.uint8)
                patch[:rgb.shape[0], :rgb.shape[1]] = rgb
                local = np.flatnonzero((row[a:b] >= y) & (row[a:b] < y + size)) + a
                ids = src[local]
                uv = np.column_stack((col[local] - x - .5, row[local] - y - .5))
                np.savez_compressed(target / f"{name}.npz", points_xyz_m=xyz[ids],
                                    point_pixels_xy=uv.astype(np.float32),
                                    intensity=returns.intensity[ids], sweep_index=returns.sweep[ids],
                                    acquisition_time_s=returns.time[ids],
                                    surface_candidate=returns.candidate[ids], support=support)
                write_raster(target / f"{name}.png", patch, 3)
                record = {
                    "id": name,
                    "rgb": f"{name}.png",
                    "lidar": f"{name}.npz",
                    "origin_col_row": [x, y],
                    "size_px": size,
                    "local_upper_left_corner_xy_m": [raster.left + x * raster.step, raster.top - y * raster.step],
                    "pixel_size_m": raster.step,
                    "visible_rgb_fraction": float(photo.sum() / (size * size)),
                    "measured_surface_fraction_of_rgb": float(((evidence == 2) & photo).sum() / photo.sum()),
                    "first_returns": len(ids),
                }
                index.write(json.dumps(record) + "\n")
                total += 1
    return total
