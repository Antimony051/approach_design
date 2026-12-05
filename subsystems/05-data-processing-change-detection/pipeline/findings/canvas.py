"""Read the replay into one run-local coordinate system."""

from dataclasses import dataclass
from functools import cached_property
import csv
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from scipy.spatial import cKDTree

from mosaic_tiles import INDEX, MosaicTiles, resample
from terrain_quality import normalize_intensity, scan_motion

def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_lines(path):
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as error:
                    raise ValueError(f"{path}:{number}: {error.msg}") from error


def input_path(directory, name):
    path = (directory / name).resolve()
    if not path.is_relative_to(directory.resolve()) or not path.is_file():
        raise ValueError(f"Invalid replay asset: {name}")
    return path


@dataclass(frozen=True)
class Grid:
    left: float
    top: float
    step: float
    width: int
    height: int

    @property
    def shape(self):
        return self.height, self.width

    def pixels(self, xy):
        """Fractional pixel-edge coordinates. The first center is at (.5, .5)."""
        return (np.asarray(xy) - [self.left, self.top]) / [self.step, -self.step]

    def local(self, pixels):
        return np.asarray(pixels) * [self.step, -self.step] + [self.left, self.top]

    def cells(self, xy):
        col, row = np.floor(self.pixels(xy)).astype(np.int64).T
        inside = (row >= 0) & (col >= 0) & (row < self.height) & (col < self.width)
        return row, col, inside

    def window(self, bounds, margin=0.):
        x0, y0, x1, y1 = bounds
        a, b = self.pixels([[x0 - margin, y1 + margin], [x1 + margin, y0 - margin]])
        col, row = np.maximum(0, np.floor(a)).astype(int)
        right, bottom = np.minimum([self.width, self.height], np.ceil(b)).astype(int)
        return slice(row, max(row, bottom)), slice(col, max(col, right))

    def metadata(self):
        return {"local_upper_left_corner_xy_m": [float(self.left), float(self.top)],
                "pixel_size_m": float(self.step), "width_px": int(self.width), "height_px": int(self.height)}


RETURN_KEYS = ("points_xyz_m", "sweep_index", "acquisition_time_s", "intensity", "surface_candidate")


@dataclass
class Returns:
    xyz: np.ndarray
    sweep: np.ndarray
    time: np.ndarray
    intensity: np.ndarray
    pavement: np.ndarray
    held: np.ndarray
    risk: np.ndarray
    sensor_cross: np.ndarray | None
    sensor_down: np.ndarray | None = None
    track: np.ndarray | None = None
    dwell: np.ndarray | None = None
    intensity_normalized: np.ndarray | None = None

    def select(self, mask):
        return Returns(
            self.xyz[mask], self.sweep[mask], self.time[mask], self.intensity[mask],
            self.pavement[mask], self.held[mask], self.risk[mask],
            None if self.sensor_cross is None else self.sensor_cross[mask],
            None if self.sensor_down is None else self.sensor_down[mask],
            None if self.track is None else self.track[mask],
            None if self.dwell is None else self.dwell[mask],
            None if self.intensity_normalized is None else self.intensity_normalized[mask],
        )


def checked_returns(path, count=None):
    with np.load(path, allow_pickle=False) as data:
        arrays = [data[key] for key in RETURN_KEYS]
        size = len(arrays[0]) if count is None else count
        if arrays[0].shape != (size, 3) or any(a.shape != (size,) for a in arrays[1:]):
            raise ValueError(f"Invalid return dimensions in {path}")
        return arrays


def read_returns(product, tiles, hashes):
    path = product / "returns.npz"
    if path.is_file():
        hashes[path.name] = sha256(path)
        xyz, sweep, time, intensity, pavement = checked_returns(path)
        with np.load(path, allow_pickle=False) as data:
            held = data["pose_withheld"].astype(bool)
            risk = data["foreground_risk"].astype(bool) if "foreground_risk" in data else np.zeros(len(held), bool)
            cross = data["sensor_cross_m"]
            down = data["sensor_down_m"] if "sensor_down_m" in data else None
            track = data["sweep_track_cluster"] if "sweep_track_cluster" in data else None
            dwell = data["dwell"].astype(bool) if "dwell" in data else None
            normalized = data["intensity_normalized"] if "intensity_normalized" in data else None
        if any(a.shape != sweep.shape for a in (held, risk, cross, down, track, dwell, normalized) if a is not None):
            raise ValueError(f"Invalid return flags in {path}")
        source = "returns.npz"
    else:
        paths = [input_path(product / "tiles", tile["lidar"]) for tile in tiles]
        for path in paths:
            hashes[str(path.relative_to(product))] = sha256(path)
        parts = [checked_returns(path, tile["first_returns"]) for path, tile in zip(paths, tiles)]
        if not parts:
            raise ValueError("Replay has neither a returns.npz nor indexed detector tiles.")
        xyz, sweep, time, intensity, pavement = map(np.concatenate, zip(*parts))
        held = sweep % 5 == 2
        risk = np.zeros(len(sweep), bool)
        cross = None
        down = None
        track = dwell = None
        normalized = None
        source = "tiles"
    valid = np.flatnonzero(np.isfinite(xyz).all(axis=1) & np.isfinite(time))
    order = valid[np.lexsort((time[valid], sweep[valid]))]
    if len(order):
        # A beam can appear in several overlapping tiles. Keep it only once.
        unique = np.r_[True, (np.diff(sweep[order]) != 0) | (np.diff(time[order]) != 0)]
        order = order[unique]
    arrays = Returns(xyz, sweep, time, intensity, pavement.astype(bool), held, risk, cross, down, track, dwell, normalized)
    return arrays.select(order), source


@dataclass
class Canvas:
    product: Path
    metrics: dict
    grid: Grid
    image: np.ndarray | MosaicTiles
    tiles: list
    trajectory: list
    returns: Returns
    surface: Returns
    return_source: str
    hashes: dict
    tree: cKDTree
    provenance: dict | None = None

    @property
    def run(self):
        return self.metrics["raster"]["run"]

    @property
    def pose_mm(self):
        result = self.metrics.get("validation", {}).get("lidar_sweeps_withheld", {})
        values = result.get("height_disagreement_mm_p50_p90_p95", [])
        return float(values[0] / .67448975) if values and np.isfinite(values[0]) else None

    @property
    def planarity_limit_mm(self):
        return max(3., 2.5 * self.metrics.get("pavement_scatter_mm", 0.))

    @cached_property
    def path_times(self):
        origin = self.metrics.get("returns", {}).get("beam_time_origin_realtime_ns")
        times = [((int(row["estimated_exposure_midpoint_realtime_ns"]) - origin) / 1e9
                  if origin is not None else float(row["camera_elapsed_s"]))
                 for row in self.trajectory]
        return np.array(times)

    @cached_property
    def path_tree(self):
        points = [[float(row["x_m"]), float(row["y_m"])] for row in self.trajectory]
        return cKDTree(points) if points else None

    def travel_direction(self, xy):
        if self.path_tree is None:
            return None
        i = self.path_tree.query(xy)[1]
        path = self.path_tree.data
        axis = path[min(i + 2, len(path) - 1)] - path[max(i - 2, 0)]
        norm = float(np.linalg.norm(axis))
        return axis / norm if norm > 1e-8 else None

    def time_at(self, point):
        return float(self.path_times[self.path_tree.query(point)[1]]) if self.path_tree is not None else None

    @cached_property
    def local_pose_quality(self):
        samples = self.metrics.get("pose_quality", {}).get("samples", [])
        return np.asarray([[entry["time_s"], entry["sigma_mm"]] for entry in samples]).reshape(-1, 2)

    @cached_property
    def low_quality_frames(self):
        return np.asarray([row.get("motion_prior_bridge", "0") == "1"
                           or float(row.get("median_reprojection_error_px") or 0.) > 2.
                           for row in self.trajectory], dtype=bool)

    def pose_at(self, time):
        if time is None or not len(self.local_pose_quality):
            return self.pose_mm
        stamp, sigma = self.local_pose_quality.T
        nearest = int(np.argmin(abs(stamp - time)))
        if abs(stamp[nearest] - time) > 1.:
            return self.pose_mm
        local = abs(stamp - time) <= 1.
        return float(np.interp(time, stamp[local], sigma[local]))

    def pose_low(self, time):
        if time is None or not len(self.path_times):
            return False
        index = int(np.argmin(abs(self.path_times - time)))
        return bool(self.low_quality_frames[index])

    def resample(self, grid):
        low = self.grid.pixels([grid.left, grid.top])
        high = self.grid.pixels(grid.local([grid.width, grid.height]))
        return resample(self.image, (*low, *high), grid.shape)

    def incidence_noise(self, returns):
        specification = self.metrics.get("incidence_noise", {})
        values = specification.get("angle_bins", [])
        if returns.sensor_cross is None or returns.sensor_down is None or not values:
            return np.zeros(len(returns.xyz)), None
        angles = np.rad2deg(np.arctan2(returns.sensor_cross, returns.sensor_down))
        noise = np.interp(angles, [row["angle_deg"] for row in values], [row["scatter_mm"] for row in values])
        nadir = specification.get("nadir_scatter_mm")
        return noise, nadir

    def survey_contains(self, xy):
        p = self.grid.step
        extent = int(np.ceil(.03 / p))
        yy, xx = np.mgrid[-extent:extent+1, -extent:extent+1]
        keep = xx ** 2 + yy ** 2 <= (.03 / p) ** 2
        offsets = np.column_stack((xx[keep], yy[keep])) * p
        return self.photo_fraction(np.asarray(xy) + offsets) == 1.

    def photographed(self, xy):
        row, col, inside = self.grid.cells(xy)
        visible = np.zeros(len(xy), bool)
        visible[inside] = self.image[row[inside], col[inside], 3] > 0
        return visible

    def photo_fraction(self, xy):
        row, col, inside = self.grid.cells(xy)
        visible = np.zeros(len(xy), bool)
        visible[inside] = self.image[row[inside], col[inside], 3] > 0
        return float(visible.mean()) if len(visible) else 0.

    def nearby(self, xy, radius):
        return np.asarray(self.tree.query_ball_point(xy, radius, return_sorted=True), dtype=np.intp)

    def tile_ids(self, bounds):
        xmin, ymin, xmax, ymax = bounds
        return sorted(tile["id"] for tile in self.tiles
                      if tile["bounds"][0] <= xmax and tile["bounds"][2] >= xmin
                      and tile["bounds"][1] <= ymax and tile["bounds"][3] >= ymin)


def read_mosaic(product, metrics):
    raster = metrics["raster"]
    left, _, _, top = raster["local_bounds_edges_m"]
    width, height = raster["raster_size_px"]
    grid = Grid(left, top, raster["pixel_size_m"], width, height)
    photo = product / "orthomosaic.png"
    tiled = product / INDEX
    if tiled.is_file():
        image = MosaicTiles(tiled)
        if not np.isclose(image.metadata["pixel_size_m"], grid.step) or not np.allclose(
                image.metadata["bounds_local_m"], raster["local_bounds_edges_m"]):
            raise ValueError("The mosaic tile grid disagrees with metrics.json.")
    else:
        image = cv2.imread(str(photo), cv2.IMREAD_UNCHANGED)
    if image is None or image.shape != (height, width, 4) or (isinstance(image, np.ndarray) and image.dtype != np.uint8):
        raise ValueError("Replay orthomosaic must match the dimensions in metrics.json and have RGBA coverage.")
    return grid, image


def load_canvas(product):
    product = product.resolve()
    metrics_path = product / "metrics.json"
    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    grid, image = read_mosaic(product, metrics)
    index = product / "tiles" / "index.jsonl"
    tiles = list(json_lines(index)) if index.is_file() else []
    for tile in tiles:
        x, y = tile["local_upper_left_corner_xy_m"]
        edge = tile["pixel_size_m"] * tile["size_px"]
        tile["bounds"] = [x, y - edge, x + edge, y]
    trajectory_path = product / "trajectory.csv"
    trajectory = []
    files = [metrics_path, *(image.files() if isinstance(image, MosaicTiles) else [product / "orthomosaic.png"])]
    provenance_path = product / "mosaic_provenance.npz"
    provenance = image.provenance if isinstance(image, MosaicTiles) else None
    if provenance_path.is_file():
        with np.load(provenance_path, allow_pickle=False) as archive:
            provenance = {key: archive[key] for key in
                          ("best_frame", "top_weight", "frame_count", "prefer_best", "seams")}
        if any(value.shape != grid.shape for value in provenance.values()):
            raise ValueError("Mosaic provenance must share the orthomosaic grid.")
        files.append(provenance_path)
    if trajectory_path.is_file():
        with trajectory_path.open(encoding="utf-8", newline="") as stream:
            trajectory = list(csv.DictReader(stream))
        files.append(trajectory_path)
    if index.is_file():
        files.append(index)
    hashes = {str(path.relative_to(product)): sha256(path) for path in files}
    returns, source = read_returns(product, tiles, hashes)
    if returns.intensity_normalized is None:
        clean = returns.pavement & ~returns.risk & (returns.intensity > 0)
        if returns.sensor_cross is not None and returns.sensor_down is not None:
            corrected, model = normalize_intensity(returns.sensor_cross, returns.sensor_down, returns.intensity, clean)
            returns.intensity_normalized = corrected
            metrics.setdefault("intensity_model", model)
        else:
            median = np.median(returns.intensity[clean]) if clean.any() else 1.
            returns.intensity_normalized = returns.intensity.astype(np.float32) / median
            metrics.setdefault("intensity_model", {"source": "legacy_run_median_without_beam_geometry"})
    surface = returns.select(returns.pavement)
    canvas = Canvas(product, metrics, grid, image, tiles, trajectory, returns, surface, source,
                    hashes, cKDTree(surface.xyz[:, :2]), provenance)
    if returns.track is None or returns.dwell is None:
        xy = canvas.path_tree.data if canvas.path_tree else []
        motion = scan_motion(returns.xyz, returns.time, returns.sweep, canvas.path_times, xy)
        returns.track, returns.dwell = motion.track, motion.dwell
        canvas.surface = returns.select(returns.pavement)
        current = canvas.metrics.setdefault("returns", {})
        current.setdefault("dwell_duration_s", motion.dwell_duration_s)
        current.setdefault("track_cluster_width_m", motion.cluster_width_m)
    return canvas
