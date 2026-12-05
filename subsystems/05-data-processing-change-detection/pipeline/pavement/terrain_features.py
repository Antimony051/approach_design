"""Coverage-aware LiDAR convolutions for patch review."""

from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view


FEATURE_WIDTHS_CM = (15, 30, 60)
MIN_GAUSSIAN_COVERAGE = .85
LINE_CELL_M = .02
MIN_STRIP_COVERAGE = .70


@dataclass(frozen=True)
class ElevationGrid:
    x0_m: float
    y0_m: float
    step_m: float
    elevation_m: np.ndarray
    measured: np.ndarray


@lru_cache(maxsize=4)
def read_elevation(path):
    with np.load(path, allow_pickle=False) as terrain:
        elevation = terrain["elevation_m"]
        measured = terrain["observed_cells"] & np.isfinite(elevation)
        grid = ElevationGrid(float(terrain["x0_m"]), float(terrain["y0_m"]),
                             float(terrain["grid_m"]), elevation, measured)
    if elevation.ndim != 2 or measured.shape != elevation.shape or not grid.step_m > 0:
        raise ValueError("Invalid replay elevation grid")
    return grid


def kernel_radius(sigma):
    return int(4 * sigma + .5)


def correlate(array, kernels, axis):
    radius = kernels.shape[-1] // 2
    padding = [(0, 0), (0, 0)]
    padding[axis] = (radius, radius)
    windows = sliding_window_view(np.pad(array, padding), kernels.shape[-1], axis=axis)
    return np.einsum("yxk,sk->syx", windows, kernels)


def gaussian_plane_height(height, weight, sigma):
    """Use separable Gaussian moments to estimate height at each window center."""
    radius = kernel_radius(sigma)
    offset = np.arange(-radius, radius + 1) / sigma
    gaussian = np.exp(-.5 * offset ** 2)
    gaussian /= gaussian.sum()
    kernels = np.stack((gaussian, gaussian * offset, gaussian * offset ** 2))

    horizontal_weight = correlate(weight, kernels, axis=1)
    w, wy, wyy = correlate(horizontal_weight[0], kernels, axis=0)
    wx, wxy = correlate(horizontal_weight[1], kernels[:2], axis=0)
    wxx, = correlate(horizontal_weight[2], kernels[:1], axis=0)
    horizontal_height = correlate(height, kernels[:2], axis=1)
    wz, wyz = correlate(horizontal_height[0], kernels[:2], axis=0)
    wxz, = correlate(horizontal_height[1], kernels[:1], axis=0)

    # With complete coverage the intercept is ordinary Gaussian smoothing. The
    # local plane cancels constant grades even with an asymmetric measured mask.
    enough = w >= MIN_GAUSSIAN_COVERAGE
    safe_weight = np.where(enough, w, 1)
    mean_x, mean_y, mean_z = wx / safe_weight, wy / safe_weight, wz / safe_weight
    xx, xy, yy = wxx - wx * mean_x, wxy - wx * mean_y, wyy - wy * mean_y
    xz, yz = wxz - wz * mean_x, wyz - wz * mean_y
    determinant = xx * yy - xy ** 2
    valid = enough & (determinant > 1e-6)
    inverse = np.divide(1, determinant, out=np.zeros_like(determinant), where=valid)
    slope_x = (yy * xz - xy * yz) * inverse
    slope_y = (xx * yz - xy * xz) * inverse
    return np.where(valid, mean_z - slope_x * mean_x - slope_y * mean_y, np.nan)


def elevation_response_mm(elevation_m, measured, broad_sigma):
    """Return narrow minus broad Gaussian elevation, in millimetres."""
    valid = measured & np.isfinite(elevation_m)
    height = np.where(valid, elevation_m, 0)
    weight = valid.astype(np.float64)
    fine = gaussian_plane_height(height, weight, broad_sigma / 2)
    broad = gaussian_plane_height(height, weight, broad_sigma)
    return np.where(valid, (fine - broad) * 1000, np.nan)


def tile_response_mm(grid, tile, width_cm):
    """Sample convolution results at RGB pixel centers on the patch footprint."""
    size = tile["size_px"]
    response = np.full((size, size), np.nan, dtype="<f4")
    if not tile["first_returns"]:
        return response

    # With a 2:1 sigma ratio, a Gaussian-shaped feature has its strongest
    # response at a FWHM of 2 sqrt(ln(2)) times the broad sigma.
    broad_sigma = (width_cm / 100) / (2 * np.sqrt(np.log(2)) * grid.step_m)
    if broad_sigma < 2:
        return response

    left, top = tile["local_upper_left_corner_xy_m"]
    offset = (np.arange(size) + .5) * tile["pixel_size_m"]
    # Resolve exact grid boundaries consistently in overlapping RGB patches.
    cols = np.floor((left + offset - grid.x0_m) / grid.step_m + .5 + 1e-9).astype(np.intp)
    rows = np.floor((top - offset - grid.y0_m) / grid.step_m + .5 + 1e-9).astype(np.intp)
    height, width = grid.elevation_m.shape
    inside_x = (cols >= 0) & (cols < width)
    inside_y = (rows >= 0) & (rows < height)
    if not inside_x.any() or not inside_y.any():
        return response
    cols = cols[inside_x]
    rows = rows[inside_y]

    # Include the full filter neighborhood around the patch. Adjacent patches
    # then produce the same result at their shared world coordinates.
    halo = kernel_radius(broad_sigma)
    x0, x1 = max(0, cols.min() - halo), min(width, cols.max() + halo + 1)
    y0, y1 = max(0, rows.min() - halo), min(height, rows.max() + halo + 1)
    region = np.s_[y0:y1, x0:x1]
    local = elevation_response_mm(grid.elevation_m[region], grid.measured[region], broad_sigma)
    response[np.ix_(inside_y, inside_x)] = local[np.ix_(rows - y0, cols - x0)]
    return response


def median_cells(cells, values, shape):
    finite = np.isfinite(values)
    cells, values = cells[finite], values[finite]
    order = np.lexsort((values, cells))
    unique, start, count = np.unique(cells[order], return_index=True, return_counts=True)
    ordered = values[order]
    output = np.full(np.prod(shape), np.nan, dtype=np.float32)
    output[unique] = .5 * (ordered[start + (count - 1) // 2] + ordered[start + count // 2])
    return output.reshape(shape)


def offsets(along, direction):
    return np.rint(np.asarray(along)[..., None] * direction).astype(int)


def window(array, dx, dy, margin, height, width):
    y, x = margin + dy, margin + dx
    return array[:, y:y + height, x:x + width]


def line_response(values):
    """Find signed line contrast over eight angles and two strip widths."""
    channels, height, width = values.shape
    measured = np.isfinite(values)
    source = np.concatenate((np.where(measured, values, 0), measured.astype(np.float32)))
    margin = 4  # Longest strip shift across the line.
    radius = 4  # Nine centerline taps at 2 cm spacing.
    pad = margin + radius
    padded = np.pad(source, ((0, 0), (pad, pad), (pad, pad)))
    response = np.zeros_like(values)
    evaluated = np.zeros_like(measured)

    for angle in np.arange(8) * np.pi / 8:
        tangent = np.array([np.cos(angle), np.sin(angle)])
        across = np.array([-tangent[1], tangent[0]])
        taps = np.unique(offsets(np.arange(-radius, radius + 1), tangent), axis=0)
        # Convolve data and masks along the line once. Shift that convolution
        # across the line to compare parallel center and flank strips.
        strips = np.zeros((2 * channels, height + 2 * margin, width + 2 * margin), np.float32)
        for dx, dy in taps:
            strips += window(padded, dx, dy, radius, strips.shape[1], strips.shape[2])

        def strip(distance):
            dx, dy = offsets(distance, across)
            return window(strips, dx, dy, margin, height, width)

        for flank, center in ((2, strip(0)), (4, strip(0) + .5 * (strip(-1) + strip(1)))):
            left, right = strip(-flank), strip(flank)
            zc, wc = center[:channels], center[channels:]
            zl, wl = left[:channels], left[channels:]
            zr, wr = right[:channels], right[channels:]
            coverage = MIN_STRIP_COVERAGE * len(taps)
            center_coverage = coverage * (1 if flank == 2 else 2)
            valid = measured & (wc >= center_coverage) & (wl >= coverage) & (wr >= coverage)
            center_mean = zc / np.maximum(wc, 1)
            a = center_mean - zl / np.maximum(wl, 1)
            b = center_mean - zr / np.maximum(wr, 1)
            # Require a consistent contrast against both sides. A single edge
            # can be steep without resembling a narrow ridge or valley.
            contrast = np.where(a * b > 0, np.sign(a) * np.minimum(np.abs(a), np.abs(b)), 0)
            stronger = valid & (np.abs(contrast) > np.abs(response))
            response[stronger] = contrast[stronger]
            evaluated |= valid

    response[~evaluated] = np.nan
    return response


def tile_line_responses(path, tile):
    """Return signed intensity contrast (%) and ToF height contrast (mm) on RGB pixels."""
    size = tile["size_px"]
    count = tile["first_returns"]
    left, top = tile["local_upper_left_corner_xy_m"]
    pixel_m = tile["pixel_size_m"]
    step = max(LINE_CELL_M, pixel_m)
    origin = np.array([left, -top])
    start = np.floor(origin / step).astype(int)
    width, height = np.floor((origin + size * pixel_m) / step).astype(int) - start + 1

    with np.load(path, allow_pickle=False) as lidar:
        xyz = lidar["points_xyz_m"]
        intensity = lidar["intensity"]
        candidate = lidar["surface_candidate"].astype(bool, copy=False)
    if xyz.shape != (count, 3) or intensity.shape != (count,) or candidate.shape != (count,):
        raise ValueError("LiDAR dimensions disagree with the tile index")
    measured = candidate & np.isfinite(xyz).all(axis=1)
    points = xyz[measured]
    col, row = (np.floor(points[:, :2] * [1, -1] / step).astype(int) - start).T
    inside = (col >= 0) & (col < width) & (row >= 0) & (row < height)
    if not inside.any():
        return np.full((2, size, size), np.nan, dtype="<f4")

    cells = row[inside] * width + col[inside]
    height_mm = points[inside, 2] * 1000
    signal = intensity[measured][inside]
    # Log contrast measures local ratios of the recorded scanner intensity.
    log_signal = np.where(signal > 0, np.log(np.maximum(signal, 1)), np.nan)
    values = np.stack([median_cells(cells, field, (height, width)) for field in (log_signal, height_mm)])
    response = line_response(values)
    log_contrast = response[0]
    response[0] = np.sign(log_contrast) * np.expm1(np.abs(log_contrast)) * 100

    offset = (np.arange(size) + .5) * pixel_m
    cols, rows = np.floor((origin[:, None] + offset) / step).astype(int) - start[:, None]
    return np.ascontiguousarray(response[:, rows[:, None], cols], dtype="<f4")
