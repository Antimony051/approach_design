"""Persistent run-local crack labels and evaluation windows."""

from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
import json
import re

import cv2
import numpy as np

from .canvas import json_lines
from .spatial import coordinates, in_polygon, line, polygon


class Labels:
    def __init__(self, root, run, grid):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", run):
            raise ValueError("Invalid run identifier for local labels.")
        self.path = Path(root) / f"{run}.jsonl"
        left, top = grid["local_upper_left_corner_xy_m"]
        step = grid["pixel_size_m"]
        self.minimum = [left, top - step * grid["height_px"]]
        self.maximum = [left + step * grid["width_px"], top]
        self.lock = Lock()

    def read(self):
        return list(json_lines(self.path)) if self.path.is_file() else []

    def add(self, data):
        if not isinstance(data, dict) or data.get("kind") not in ("window", "crack", "crack_network"):
            raise ValueError("Choose an evaluation window, crack, or crack network.")
        kind = data["kind"]
        points = np.asarray(data.get("points"), dtype=float)
        minimum = 2 if kind == "crack" else 3
        if (points.ndim != 2 or points.shape[1] != 2 or not minimum <= len(points) <= 1000
                or not np.isfinite(points).all() or (points < self.minimum).any() or (points > self.maximum).any()):
            raise ValueError("Draw the complete geometry inside the run map.")
        is_area = kind != "crack"
        geometry = polygon(points) if is_area else line(points)
        with self.lock:
            rows = self.read()
            windows = {item["id"]: item for item in rows if item["kind"] == "window"}
            label = {"kind": kind, "id": f"L-{len(rows)+1:04d}", "geometry_local_m": geometry}
            if is_area and cv2.contourArea(points.astype(np.float32)) < .005:
                raise ValueError("The polygon must enclose an area.")
            if kind == "window":
                dim = sorted(cv2.minAreaRect(points.astype(np.float32))[1])
                if dim[0] < 2.499 or dim[1] < 3.999 or len(windows) >= 3:
                    raise ValueError("Draw a window at least 4 × 2.5 m. Each run can have up to three windows.")
                split = data.get("split", "development")
                if split not in ("development", "held_out"):
                    raise ValueError("Choose a development or held-out window.")
                if split == "held_out" and any(item["split"] == "held_out" for item in windows.values()):
                    raise ValueError("This run already has a held-out window.")
                hull = cv2.convexHull(points.astype(np.float32))
                if any(cv2.intersectConvexConvex(hull, cv2.convexHull(
                    coordinates(item["geometry_local_m"]).astype(np.float32)))[0] > .001
                       for item in windows.values()):
                    raise ValueError("Evaluation windows must be disjoint.")
                label["split"] = split
            else:
                window = windows.get(data.get("window_id"))
                if window is None or not in_polygon(points, coordinates(window["geometry_local_m"])).all():
                    raise ValueError("Choose a window and keep the label inside it.")
                if kind == "crack" and np.linalg.norm(np.diff(points, axis=0), axis=1).sum() < .015:
                    raise ValueError("Trace at least 15 mm of crack.")
                label["window_id"] = window["id"]
            rows.append(label)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                for row in rows:
                    stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
            try:
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
            return rows
