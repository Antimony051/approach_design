"""Read sparse native-GSD mosaic tiles in the original metric pixel grid."""

from functools import lru_cache
from pathlib import Path
import json

import cv2
import numpy as np


INDEX = "mosaic/index.json"
PROVENANCE_CHANNELS = {
    "best_frame": (np.int32, -1), "top_weight": (np.float32, 0),
    "frame_count": (np.uint16, 0), "prefer_best": (bool, False), "seams": (bool, False),
}


class MosaicTiles:
    def __init__(self, index):
        self.index = Path(index).resolve()
        self.root = self.index.parent
        self.metadata = json.loads(self.index.read_text(encoding="utf-8"))
        width, height = self.metadata["size_px"]
        self.shape = (height, width, 4)
        self.size = self.metadata["tile_size_px"]
        self.tiles = {tuple(entry["origin_col_row"]): entry for entry in self.metadata["tiles"]}
        self._load = lru_cache(maxsize=14)(self._read)

    def asset(self, name):
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise ValueError(f"Invalid mosaic tile path: {name}")
        return path

    def files(self):
        return [self.index, *(self.asset(item[field]) for item in self.tiles.values()
                              for field in ("image", "provenance"))]

    def _read(self, col, row, kind):
        spec = self.tiles.get((col, row))
        if spec is None:
            return None
        if kind == "provenance":
            with np.load(self.asset(spec["provenance"]), allow_pickle=False) as data:
                return {key: data[key] for key in PROVENANCE_CHANNELS}
        image = cv2.imread(str(self.asset(spec[kind])), cv2.IMREAD_UNCHANGED)
        w, h = spec["size_px"]
        if image is None or image.shape[:2] != (h, w):
            raise ValueError(f"Unexpected image shape in {spec[kind]}")
        return image

    def bounds_touched(self, x0, y0, x1, y1):
        for y in range(y0 // self.size * self.size, y1, self.size):
            for x in range(x0 // self.size * self.size, x1, self.size):
                if (x, y) in self.tiles:
                    yield x, y

    def window(self, row, col, kind="image"):
        y0, y1, _ = row.indices(self.shape[0])
        x0, x1, _ = col.indices(self.shape[1])
        shape = (max(0, y1-y0), max(0, x1-x0))
        if kind in ("image", "flat"):
            out = np.zeros((*shape, 4), np.uint8)
        elif kind == "support":
            out = np.zeros(shape, np.uint8)
        else:
            dtype, value = PROVENANCE_CHANNELS[kind]
            out = np.full(shape, value, dtype)
        for x, y in self.bounds_touched(x0, y0, x1, y1):
            if kind in PROVENANCE_CHANNELS:
                image = self._load(x, y, "provenance")[kind]
            else:
                image = self._load(x, y, kind)
            a, b = max(x, x0), min(x + image.shape[1], x1)
            p, q = max(y, y0), min(y + image.shape[0], y1)
            out[p-y0:q-y0, a-x0:b-x0] = image[p-y:q-y, a-x:b-x]
        return out

    def at(self, rows, cols, kind="image"):
        rows, cols = np.broadcast_arrays(rows, cols)
        shape = rows.shape
        output = np.zeros((*shape, 4), np.uint8) if kind == "image" else np.full(
            shape, PROVENANCE_CHANNELS[kind][1], PROVENANCE_CHANNELS[kind][0])
        y, x = rows.ravel(), cols.ravel()
        w, h = self.shape[1], self.shape[0]
        valid = (x >= 0) & (x < w) & (y >= 0) & (y < h)
        compact = np.flatnonzero(valid)
        cols = x[compact] // self.size
        rows = y[compact] // self.size
        stride = (w + self.size - 1) // self.size
        cell = rows * stride + cols
        order = np.argsort(cell, kind="stable")
        points = compact[order]
        destination = output.reshape((-1, 4)) if kind == "image" else output.ravel()
        for indices in np.split(points, np.flatnonzero(np.diff(cell[order])) + 1):
            if len(indices) == 0:
                continue
            xi = x[indices[0]] // self.size * self.size
            yi = y[indices[0]] // self.size * self.size
            raster = self._load(xi, yi, kind if kind == "image" else "provenance")
            if raster is not None:
                data = raster if kind == "image" else raster[kind]
                destination[indices] = data[y[indices] - yi, x[indices] - xi]
        return output

    def __getitem__(self, index):
        row, col, *channels = index
        out = self.window(row, col) if isinstance(row, slice) else self.at(row, col)
        return out[..., channels[0]] if channels else out

    @property
    def provenance(self):
        return {key: MosaicChannel(self, key) for key in PROVENANCE_CHANNELS}


class MosaicChannel:
    def __init__(self, mosaic, name):
        self.mosaic, self.name = mosaic, name
        self.shape = mosaic.shape[:2]

    def __getitem__(self, index):
        row, col = index
        if isinstance(row, slice):
            return self.mosaic.window(row, col, self.name)
        return self.mosaic.at(row, col, self.name)


def resample_window(image, x, y, kind="image"):
    """Sample a small grid with source pixel centers in the full mosaic grid."""
    if not x.size or not y.size:
        return np.zeros((len(y), len(x), 4), np.uint8)
    x0, y0 = np.maximum(0, np.floor([x.min(), y.min()]).astype(int) - 1)
    x1, y1 = np.minimum(image.shape[1::-1], np.ceil([x.max(), y.max()]).astype(int) + 2)
    if x0 >= x1 or y0 >= y1:
        return np.zeros((len(y), len(x), 4), np.uint8)
    row, col = slice(y0, y1), slice(x0, x1)
    if isinstance(image, MosaicTiles):
        if not any(image.bounds_touched(x0, y0, x1, y1)):
            return np.zeros((len(y), len(x), 4), np.uint8)
        source = image.window(row, col, kind)
    else:
        source = image[row, col]
    u, v = np.meshgrid((x - x0).astype(np.float32), (y - y0).astype(np.float32))
    return cv2.remap(source, u, v, cv2.INTER_LINEAR)


def resample(image, crop, shape, kind="image"):
    """Resample a pixel-edge crop using bounded temporary storage."""
    x0, y0, x1, y1 = crop
    height, width = shape
    destination = np.zeros((height, width, 4), np.uint8)
    x = x0 + (np.arange(width) + .5) * (x1 - x0) / width - .5
    y = y0 + (np.arange(height) + .5) * (y1 - y0) / height - .5
    # OpenCV requires either source dimension to be less than 32767.
    # Also bound source-window memory when downsampling a long capture.
    stride = min(512, max(1, round(2048 / max((x1-x0) / width, (y1-y0) / height, 1))))
    for a in range(0, height, stride):
        for b in range(0, width, stride):
            zone = np.s_[a:a+stride, b:b+stride]
            destination[zone] = resample_window(image, x[b:b+stride], y[a:a+stride], kind)
    return destination
