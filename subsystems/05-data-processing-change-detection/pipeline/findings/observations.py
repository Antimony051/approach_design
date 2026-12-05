"""Sweep-shape and RGB observation adapters in the replay's metric frame."""

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
import json
import multiprocessing
import os
import re

import numpy as np

from pavement.sweep_features import check_proposal, find_seeds, group_seeds
from .canvas import json_lines
from .spatial import bounds_of, coordinates, line, polygon, rectangle


@dataclass
class Observation:
    id: str
    source: str
    kind: str
    geometry: dict
    xy: tuple
    score: float | None
    details: dict = field(default_factory=dict)

    def record(self, canvas):
        points = coordinates(self.geometry)
        return {"observation_id": self.id, "source": self.source, "kind": self.kind,
                "geometry_local_m": self.geometry, "score": self.score, "details": self.details,
                "tiles": canvas.tile_ids(bounds_of(points.reshape(-1, 2)))}


def init_sweep_worker(*args):
    global SWEEP_INPUTS
    SWEEP_INPUTS = args


def fit_block(block, inputs=None):
    fits = []
    for index, (seed, center, sources) in block:
        candidate = check_proposal(
            seed, center, sources, *(inputs if inputs is not None else SWEEP_INPUTS),
            profile=False, restrict_family=True)
        if candidate is not None:
            fits.append((index, candidate))
    return fits


def sweep_observations(canvas, profile, block_m, jobs):
    returns = canvas.surface
    xy = returns.xyz[:, :2].astype(np.float64)
    z = returns.xyz[:, 2].astype(np.float64) * 1000
    train = ~returns.held
    floors = .85 * np.array([min(profile["depression"]["amplitude_mm"], profile["raised_area"]["amplitude_mm"]),
                             profile["vertical_step"]["amplitude_mm"]])
    seeds, axis = find_seeds(xy[train], z[train], returns.sweep[train], returns.time[train], floors)
    if axis is None:
        return [], {"seed_groups": 0, "fit_observations": 0, "seed_floors_mm": floors.tolist()}
    groups = group_seeds(seeds)
    # Discover and consolidate seeds in the sweep frame. Blocks only schedule
    # the fits; each fit uses its full fixed-radius LiDAR neighborhood.
    by_block = {}
    for index, group in enumerate(groups):
        owner = tuple(np.floor(group[1] / block_m).astype(int))
        by_block.setdefault(owner, []).append((index, group))
    # Split busy blocks for load balancing while keeping ownership and seeds.
    batches = [rows[i:i + 128] for _, rows in sorted(by_block.items()) for i in range(0, len(rows), 128)]
    inputs = (xy, z, returns.sweep, returns.held, canvas.tree, axis)
    print(f"Fitting {len(groups):,} sweep seed groups in {len(by_block)} metric blocks", flush=True)
    if jobs > 1 and batches:
        context = multiprocessing.get_context("fork" if os.name == "posix" else "spawn")
        with ProcessPoolExecutor(jobs, mp_context=context, initializer=init_sweep_worker,
                                 initargs=inputs) as pool:
            fits = [fit for batch in pool.map(fit_block, batches) for fit in batch]
    else:
        fits = [fit for batch in batches for fit in fit_block(batch, inputs)]

    observations = []
    for index, item in sorted(fits, key=lambda value: value[0]):
        center = np.asarray(item["xy_m"])
        width = item["width_m"]
        if item["axis"] is None:
            angles = np.arange(12) * np.pi / 6
            geometry = polygon(center + width / 2 * np.column_stack((np.cos(angles), np.sin(angles))))
        else:
            normal = np.asarray(item["axis"])
            tangent = normal[::-1] * [-1, 1]
            geometry = line(center + np.array([-1, 1])[:, None] * width * tangent / 2)
        observations.append(Observation(f"sweep:{index+1:05d}", "sweep", item["kind"].lower(),
                                        geometry, tuple(center), item["height_mm"], item))
    return observations, {"seed_groups": len(groups), "fit_observations": len(fits),
                          "seed_floors_mm": floors.tolist(), "block_m": block_m, "jobs": jobs,
                          "pose_withheld_sweeps": int(np.unique(returns.sweep[returns.held]).size)}


def box_overlap(a, b):
    a, b = np.asarray(a), np.asarray(b)
    dims = np.minimum(a[2:], b[2:]) - np.maximum(a[:2], b[:2])
    return float(np.prod(np.maximum(0., dims)))


def detection_file(canvas, path):
    if path is None:
        return None
    if path.is_dir():
        path = path / f"{canvas.run}.jsonl"
    report = path.with_suffix(".json")
    if report.is_file() and report != path:
        raster = json.loads(report.read_text(encoding="utf-8")).get("raster")
        actual = canvas.metrics["raster"]
        if raster is not None and any(raster.get(key) != actual[key] for key in (
                "run", "raster_size_px", "pixel_size_m", "local_bounds_edges_m")):
            raise ValueError(f"RGB detection coordinates do not match this replay grid: {path}")
    return path


def network_observations(canvas, path):
    if path is None:
        return []
    tiles = {item["id"]: item for item in canvas.tiles}
    result = []
    for index, row in enumerate(json_lines(path), 1):
        if not isinstance(row, dict):
            raise ValueError(f"Detection {index} must be a JSON object.")
        kind = row.get("type")
        if kind not in ("crack", "pothole"):
            raise ValueError(f"Detection {index} must use type crack or pothole.")
        box = np.asarray(row["bbox_xyxy"], dtype=float)
        score = float(row["score"])
        fingerprint = row.get("model_sha256")
        if fingerprint is not None and (not isinstance(fingerprint, str) or not re.fullmatch("[0-9a-fA-F]{64}", fingerprint)):
            raise ValueError(f"Detection {index} has an invalid checkpoint SHA-256.")
        if (box.shape != (4,) or not np.isfinite(box).all() or np.any(box[2:] <= box[:2])
                or not np.isfinite(score) or not 0 <= score <= 1):
            raise ValueError(f"Detection {index} has an invalid box or score.")
        tile = row.get("tile_id")
        if tile is not None:
            if tile not in tiles:
                raise ValueError(f"Detection {index} references unknown tile {tile}.")
            spec = tiles[tile]
            box = np.clip(box, 0, spec["size_px"]) + np.tile(spec["origin_col_row"], 2)
        box = np.clip(box, 0, np.tile([canvas.grid.width, canvas.grid.height], 2))
        if np.any(box[2:] <= box[:2]):
            raise ValueError(f"Detection {index} falls outside the replay mosaic.")
        (x0, y1), (x1, y0) = canvas.grid.local(box.reshape(2, 2))
        bounds = (x0, y0, x1, y1)
        details = {"box_local_m": bounds, "bbox_xyxy_mosaic": box.tolist(), "tile_id": tile,
                   "model": row.get("model"), "model_sha256": fingerprint,
                   "inference_pixel_m": row.get("inference_pixel_m"), "original_subtype": row.get("subtype")}
        if "screen" in row:
            screen = row["screen"]
            if (not isinstance(screen, dict) or not isinstance(screen.get("reasons"), list)
                    or not all(isinstance(reason, str) for reason in screen["reasons"])):
                raise ValueError(f"Detection {index} has an invalid RGB screen.")
            details.update({"screen": screen, "box_id": row.get("box_id")})
        result.append(Observation(f"rgb:{index:05d}", "rgb_network", kind, rectangle(bounds),
                                  ((x0 + x1) / 2, (y0 + y1) / 2), score, details))
    return result
