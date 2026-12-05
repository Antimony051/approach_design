"""Metric raster footprints and GeoJSON geometry used in local results."""

from dataclasses import dataclass

import cv2
import numpy as np
from scipy import ndimage

from .canvas import Grid


def polygon(xy):
    ring = np.asarray(xy).round(5).tolist()
    if ring[-1] != ring[0]:
        ring.append(ring[0])
    return {"type": "Polygon", "coordinates": [ring]}


def line(xy):
    return {"type": "LineString", "coordinates": np.asarray(xy).round(5).tolist()}


def rectangle(bounds):
    x0, y0, x1, y1 = bounds
    return polygon([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])


def coordinates(geometry):
    points = geometry["coordinates"]
    if geometry["type"] == "MultiPolygon":
        return np.concatenate([np.asarray(polygon[0], dtype=float) for polygon in points])
    return np.asarray(points[0] if geometry["type"] == "Polygon" else points, dtype=float)


def bounds_of(xy):
    return (*np.min(xy, axis=0), *np.max(xy, axis=0))


def grid_for(bounds, step):
    x0, y0, x1, y1 = np.asarray(bounds) / step
    left, bottom = np.floor([x0, y0]).astype(int)
    right, top = np.ceil([x1, y1]).astype(int)
    return Grid(left * step, top * step, step, max(1, right - left), max(1, top - bottom))


def in_polygon(xy, ring):
    """Vectorized even-odd test including points on the boundary."""
    x, y = np.asarray(xy).T
    inside = np.zeros(len(x), bool)
    edge = inside.copy()
    for (x0, y0), (x1, y1) in zip(ring, np.roll(ring, -1, axis=0)):
        dx, dy = x1 - x0, y1 - y0
        if dx == dy == 0:
            continue
        if dy:
            inside ^= ((y0 > y) != (y1 > y)) & (x < x0 + (y - y0) * dx / dy)
        edge |= ((abs((x - x0) * dy - (y - y0) * dx) < 1e-9)
                 & (x >= min(x0, x1)) & (x <= max(x0, x1))
                 & (y >= min(y0, y1)) & (y <= max(y0, y1)))
    return inside | edge


def sample_line(xy, interval=.02):
    lengths = np.linalg.norm(np.diff(xy, axis=0), axis=1)
    distance = np.r_[0., np.cumsum(lengths)]
    steps = np.linspace(0, distance[-1], max(2, int(np.ceil(distance[-1] / interval)) + 1))
    return np.column_stack([np.interp(steps, distance, a) for a in xy.T])


def disk(radius):
    delta = np.arange(-int(np.ceil(radius)), int(np.ceil(radius)) + 1)
    return delta[:, None] ** 2 + delta ** 2 <= radius ** 2


@dataclass(frozen=True)
class Footprint:
    grid: Grid
    mask: np.ndarray

    def membership(self, xy):
        row, col, inside = self.grid.cells(xy)
        ids = np.flatnonzero(inside)
        inside[ids] = self.mask[row[ids], col[ids]]
        return inside

    def points(self):
        row, col = np.nonzero(self.mask)
        return self.grid.local(np.column_stack((col + .5, row + .5)))

    def outline(self):
        # Trace cell edges on a twice-sampled lattice. Thin or single cells
        # still have a nonzero metric footprint.
        up = np.repeat(np.repeat(self.mask.astype(np.uint8), 2, axis=0), 2, axis=1)
        contours, _ = cv2.findContours(up, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contour = max(contours, key=cv2.contourArea)
        curve = cv2.approxPolyDP(contour, .9, True).reshape(-1, 2)
        if len(curve) < 3:
            centers = self.points()
            lo = centers.min(axis=0) - self.grid.step / 2
            hi = centers.max(axis=0) + self.grid.step / 2
            return rectangle((*lo, *hi))
        return polygon(self.grid.local((curve + .5) / 2)[::-1])

    def dilate(self, radius):
        return Footprint(self.grid, ndimage.binary_dilation(self.mask, structure=disk(radius / self.grid.step)))
