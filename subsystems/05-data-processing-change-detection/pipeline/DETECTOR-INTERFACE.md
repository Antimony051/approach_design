# Detector tile interface

Read `tiles/index.jsonl` one row at a time. Paths in `rgb` and `lidar` are relative to the index directory. The index rows carry no run name, so pair each row's `id` with the run name in the product's `metrics.json` (`raster.run`) to identify a tile across replays.

## Tile layout

The default window is **512 × 512 pixels** with a **384-pixel stride**. Edge windows align to the raster edge, and a raster smaller than the window is padded with transparent pixels. The exporter skips windows with less than 13% usable imagery. A tile can have usable image area and zero LiDAR returns. Preserve PNG alpha alongside the three model input channels so masked and padded pixels can be excluded. OpenCV decodes the PNG in BGRA order.

- `origin_col_row` is the tile's upper-left column and row in the full mosaic. Use it to put boxes back on the mosaic and merge duplicate detections from overlapping windows.
- `local_upper_left_corner_xy_m` gives the outer corner of the first pixel in local metres. Let `s = pixel_size_m` from this row.
- For a fractional pixel-center position `(u,v)`, with the first pixel center at `(0,0)`, local metres are `X = x0 + (u + 0.5)*s` and `Y = y0 - (v + 0.5)*s`.
- Undo any model resize or letterboxing before joining. When a detection uses pixel-edge coordinates, add 0.5 to each component of `point_pixels_xy` before the box test.

## LiDAR NPZ fields

Point arrays share their first dimension `N`. An empty tile still has the array fields.

| Field | Shape | Meaning |
| --- | --- | --- |
| `points_xyz_m` | `N × 3` | Registered first-return positions in local metres. |
| `point_pixels_xy` | `N × 2` | Fractional column and row in the matching tile. |
| `intensity` | `N` | Scanner return intensity. |
| `sweep_index` | `N` | Scan index for counting distinct sweeps. |
| `acquisition_time_s` | `N` | Beam time in seconds from the mapped raw camera time origin. |
| `surface_candidate` | `N` | Broad pavement candidate flag used upstream. |
| `support` | `size_px × size_px` | 2 for a supported elevation-grid cell, 1 for short interpolation, and 0 for no supported surface. |

The support mask samples the coarser elevation grid at RGB pixels. Adjacent RGB pixels can share one LiDAR cell. For geometry, use the actual in-region returns and count distinct sweeps. The index also reports visible image fraction, measured surface fraction within visible imagery, and first-return count.

## Join a detection to LiDAR returns

This example assumes an edge-coordinate `xyxy` box already mapped to the original tile. For a segmentation mask, sample it at the containing pixel in place of the box test.

```python
from pathlib import Path

import cv2
import numpy as np


def lidar_in_box(index_dir, entry, xyxy):
    directory = Path(index_dir)
    rgba = cv2.imread(str(directory / entry["rgb"]), cv2.IMREAD_UNCHANGED)
    photo = rgba[:, :, 3] != 0
    x0, y0, x1, y1 = xyxy
    with np.load(directory / entry["lidar"], allow_pickle=False) as tile:
        edges = tile["point_pixels_xy"] + 0.5
        u, v = edges.T
        rows = np.flatnonzero(
            (u >= max(0, x0)) & (u < min(photo.shape[1], x1))
            & (v >= max(0, y0)) & (v < min(photo.shape[0], y1))
        )
        px, py = np.floor(edges[rows]).astype(int).T
        rows = rows[photo[py, px]]
        return {
            "points_xyz_m": tile["points_xyz_m"][rows],
            "sweep_index": tile["sweep_index"][rows],
            "surface_candidate": tile["surface_candidate"][rows],
        }
```

For a pothole, one geometry check is to fit a local pavement plane around the candidate and look for a supported depression inside it. With the field-refined calibration, registration between the photos and the LiDAR is a few millimetres on textured pavement, finer than the 6 mm return spacing across the scan and the 12–15 mm scan spacing along the path. Treat missing coverage, sparse sweeps, low-texture runs where registration was not checked, and features below the LiDAR footprint as **unknown**. A narrow crack can be visible in RGB even when LiDAR cannot resolve it. A negative geometry result can filter a detection when the registration, point spacing, and depth precision support that test. [Alignment and validation](ALIGNMENT.md)
