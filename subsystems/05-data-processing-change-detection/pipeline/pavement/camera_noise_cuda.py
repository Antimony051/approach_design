"""Optional CUDA backend for the camera's masked noise estimates."""

from functools import cache
from threading import Lock
import warnings

import numpy as np


_CUDA_LOCK = Lock()
_cuda_failed = False
_MIN_WINDOW_SAMPLES = 262_144
_MAX_BATCH_SAMPLES = 4_000_000


@cache
def _cuda_torch():
    try:
        import torch

        return torch if torch.cuda.is_available() else None
    except (ImportError, OSError, RuntimeError):
        return None


def _masked_median(torch, values, mask, count):
    ordered = values.masked_fill(~mask, float("inf")).sort(dim=-1).values
    lower = ((count - 1) // 2).clamp_min(0)[:, None]
    upper = (count // 2)[:, None]
    return ((ordered.gather(1, lower) + ordered.gather(1, upper)) / 2)[:, 0]


def _sample_mad(torch, residual, valid, xs, ys, step, radius, floor):
    height, width = valid.shape
    diameter = 2 * radius + 1
    borders = (radius - int(xs[0]), int(xs[-1]) + radius + 1 - width,
               radius - int(ys[0]), int(ys[-1]) + radius + 1 - height)

    def windows(values):
        padded = torch.nn.functional.pad(torch.from_numpy(np.ascontiguousarray(values)).to("cuda"), borders)
        return padded.unfold(0, diameter, step).unfold(1, diameter, step)

    values, masks = windows(residual), windows(valid)
    result = torch.empty(len(xs) * len(ys), dtype=torch.float32, device="cuda")
    batch_size = max(1, _MAX_BATCH_SAMPLES // diameter ** 2)
    for start in range(0, result.numel(), batch_size):
        stop = min(start + batch_size, result.numel())
        indices = torch.arange(start, stop, device="cuda")
        row, col = indices // len(xs), indices % len(xs)
        pixels = values[row, col].flatten(1)
        mask = masks[row, col].flatten(1)
        count = mask.sum(dim=1)
        center = _masked_median(torch, pixels, mask, count)
        mad = _masked_median(torch, (pixels - center[:, None]).abs(), mask, count)
        # Match the CPU's double-precision scale before storing its float32 grid.
        scaled = (1.4826 * mad.to(torch.float64)).clamp_min(floor)
        result[start:stop] = torch.where(count >= 9, scaled, floor)
    return result.cpu().numpy().reshape(len(ys), len(xs))


def cuda_mad(residual, valid, xs, ys, step, radius, floor):
    """Return the sampled noise grid, or None when it should be computed on CPU."""
    global _cuda_failed
    sample_count = len(xs) * len(ys) * (2 * radius + 1) ** 2
    if (_cuda_failed or sample_count < _MIN_WINDOW_SAMPLES
            or residual.dtype != np.float32 or valid.dtype != np.bool_):
        return None
    torch = _cuda_torch()
    if torch is None or not np.isfinite(residual).all():
        return None
    # Multiple crack workers share one device and one batch's temporary storage.
    with _CUDA_LOCK:
        if _cuda_failed:
            return None
        try:
            return _sample_mad(torch, residual, valid, xs, ys, step, radius, floor)
        except (OSError, RuntimeError) as error:
            _cuda_failed = True
            warnings.warn(f"Camera noise estimation fell back to CPU: {error}", RuntimeWarning, stacklevel=2)
            return None
