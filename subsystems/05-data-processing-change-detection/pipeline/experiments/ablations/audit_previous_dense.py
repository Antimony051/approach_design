"""Trace the archived pass-1 dense detector without changing the current pipeline."""

import argparse
from importlib import import_module
import json
from pathlib import Path
import sys

import numpy as np


def robust_sigma(values):
    return float(1.4826 * np.median(abs(values - np.median(values)))) if len(values) else None


def split_scatters(source, residual):
    train = ~source.held & np.isfinite(residual)
    sweeps = source.sweep[train]
    z = residual[train]
    order = np.argsort(sweeps)
    groups = np.split(z[order], np.flatnonzero(np.diff(sweeps[order]) != 0) + 1)
    median_by_sweep = np.array([np.median(group) for group in groups if len(group) >= 8])
    scatter_by_sweep = np.array([robust_sigma(group) for group in groups if len(group) >= 8])
    return {
        "between_sweep_median_residual_sigma_mm": robust_sigma(median_by_sweep),
        "within_sweep_residual_sigma_median_mm": float(np.median(scatter_by_sweep)) if len(scatter_by_sweep) else None,
    }


def compact_calls(old, source, residual, noise, mask, lower, profile):
    result = {}

    def trace(frame, event, arg):
        if event == "return" and frame.f_code is old.compact_proposals.__code__:
            result.update({key: frame.f_locals[key] for key in ("cell_mean", "uncertainty")
                           if key in frame.f_locals})

    saved = sys.getprofile()
    sys.setprofile(trace)
    try:
        proposals = old.compact_proposals(source.xyz[:, :2], residual, noise, source, mask, lower, mask.shape, profile)
    finally:
        sys.setprofile(saved)
    return proposals, result


def peaks(old, expected, measurements, source, residual, noise, mask, lower, profile):
    center = np.asarray(expected["center"])
    if expected["type"] == "vertical_step":
        left, right = old.neighboring_beams(source)
        train = ~source.held[left] & ~source.held[right]
        mid = (source.xyz[left, :2] + source.xyz[right, :2]) * .5 - center
        axis = np.asarray(expected["heading"])
        normal = axis[::-1] * [-1, 1]
        along, across = mid @ axis, mid @ normal
        selected = train & (abs(along) <= expected["size_m"] / 2) & (abs(across) <= .020)
        jump = abs(residual[right] - residual[left])
        limit = np.maximum(.85 * profile["vertical_step"]["amplitude_mm"],
                           2.8 * np.hypot(noise[left], noise[right]))
        eligible = selected & np.isfinite(jump) & np.isfinite(limit)
        passed = eligible & (jump >= limit)
        return {
            "measured_pairs": int(eligible.sum()), "pairs_clearing_seed": int(passed.sum()),
            "sweeps_with_seed": int(np.unique(source.sweep[left[passed]]).size),
            "p90_measured_jump_mm": float(np.quantile(jump[eligible], .9)) if eligible.any() else None,
            "median_jump_gate_mm": float(np.median(limit[eligible])) if eligible.any() else None,
            "has_seed": bool(passed.any()),
        }
    if not measurements:
        return {"has_seed": False}
    row, col = np.indices(mask.shape)
    xyz = lower + (np.stack((col.ravel(), row.ravel()), axis=1) + .5) * old.CELL
    selected = np.linalg.norm(xyz - center, axis=1) <= expected["size_m"] / 2
    mean, unc = measurements["cell_mean"], measurements["uncertainty"]
    use = selected & mask.ravel() & np.isfinite(unc)
    sign = -1 if expected["type"] == "depression" else 1
    signed = sign * mean[use]
    height_gate = .85 * profile[expected["type"]]["amplitude_mm"]
    seed = (signed >= height_gate) & (signed / unc[use] >= 2.8)
    return {
        "cells_with_measured_returns": int(use.sum()),
        "cells_clearing_absolute_gate": int((signed >= height_gate).sum()),
        "cells_clearing_seed": int(seed.sum()),
        "maximum_signed_mm": float(signed.max()) if signed.size else None,
        "maximum_signed_snr": float(np.max(signed / unc[use])) if signed.size else None,
        "median_seed_gate_mm": float(np.median(2.8 * unc[use])) if signed.size else None,
        "has_seed": bool(seed.any()),
    }


def historical_trial(old, run, seed, data, number, before, canvas, incidence, profile):
    center = np.asarray(data["center_m"])
    lower, upper = center - old.SIZE / 2, center + old.SIZE / 2
    width, height = np.rint(old.SIZE / old.CELL).astype(int)
    mask = old.metric_mask(canvas, [lower[0], upper[1]], width, height, old.CELL)[::-1]
    mask = old.ndimage.binary_erosion(np.pad(mask, 3), iterations=3)[3:-3, 3:-3]
    canvas = old.cut_canvas(canvas, lower - .45, upper + .45)
    truth, trial = old.truth_and_injection(canvas, center, seed, old.SEEDS.index(seed) + 1, number)
    source = trial.surface
    residual, local_scatter = old.dense_residual(source)
    angle = np.clip((old.beam_angle(source, trial) / 5).astype(int), 0, 8)
    scatter = np.hypot(local_scatter, incidence[angle])
    compact, stages = compact_calls(old, source, residual, scatter, mask, lower, profile)
    reconstruct = old.observed_records(
        compact + old.step_proposals(source.xyz[:, :2], source, residual, scatter, mask, lower, mask.shape, profile))
    recovered = old.match(truth, reconstruct)
    assert {str(i): row["key"] for i, row in recovered.items()} == {
        str(i): row["key"] for i, row in before["matched_proposals"].items()
    }, (run, number, seed)
    counterfactual = np.hypot(np.minimum(local_scatter, 3.), incidence[angle])
    sensitivity = old.match(truth, old.observed_records(
        old.compact_proposals(source.xyz[:, :2], residual, counterfactual, source, mask, lower, mask.shape, profile)
        + old.step_proposals(source.xyz[:, :2], source, residual, counterfactual, mask, lower, mask.shape, profile)))
    diagnostics = []
    for i, item in enumerate(truth):
        diagnostics.append({**item, "window": number + 1, "seed": seed,
                            "recovered": i in recovered, "recovered_with_lower_plane_noise": i in sensitivity,
                            **peaks(old, item, stages, source, residual, scatter, mask, lower, profile)})
    return {
        "targets": diagnostics, "reference_plane_sigma_mm_p50": float(np.nanmedian(local_scatter)),
        "reference_plane_sigma_mm_p90": float(np.nanquantile(local_scatter, .9)),
        **split_scatters(source, residual),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive", type=Path, required=True, help="Pass-1 workspace with experiments/ and results/.")
    args = parser.parse_args()
    archive = args.archive.resolve()
    sys.path[:0] = [str(archive / "experiments"), str(archive / "pavewatch-pipeline")]
    old = import_module("geometry")
    result = {}
    profile = old.read_profile("pavement-ltpp")
    for name in ("20261128T230326", "20261128T225114"):
        path = old.run_products(name)[0]
        canvas = old.load_canvas(path)
        _, raw, _ = old.registration_and_frames(canvas, old.CALIBRATION, old.CAPTURES / canvas.run)
        canvas.metrics["pilot_camera_time_offset_s"] = (
            int(canvas.trajectory[0]["estimated_exposure_midpoint_realtime_ns"]) - raw.epoch_ns) / 1e9
        before = json.loads((archive / "results/geometry" / f"{canvas.run}.json").read_text())
        incidence = old.incidence_curve(canvas)
        rows = []
        for number, data in enumerate(before["windows"]):
            for seed in old.SEEDS:
                saved = data["variants"]["dense"][str(seed)]
                rows.append(historical_trial(old, canvas.run, seed, data, number, saved, canvas, incidence, profile))
        result[canvas.run] = rows
        fits = [d for row in rows for d in row["targets"]]
        print(canvas.run, "targets", len(fits),
              "matched", sum(row["recovered"] for row in fits),
              "matched with capped plane scatter", sum(row["recovered_with_lower_plane_noise"] for row in fits),
              "candidate seeds in target", sum(row["has_seed"] for row in fits),
              "plane sigma across trials", [round(row["reference_plane_sigma_mm_p50"], 2) for row in rows], flush=True)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
