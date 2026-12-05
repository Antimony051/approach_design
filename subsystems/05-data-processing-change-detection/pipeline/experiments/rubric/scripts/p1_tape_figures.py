"""Figure for the P1 repeat runs: mosaics with post-it anchors and fitted truth shapes, and segment errors."""

import argparse
import csv
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from evaluate_p1 import fit_rigid
from p1_tape_runs import shape

plt.rcParams.update({"font.size": 8, "axes.titlesize": 9, "figure.dpi": 150})
NAMES = ["P1", "P2", "P3", "P4"]
COLOURS = {"P1": "#ffd400", "P2": "#ff7f0e", "P3": "#e377c2", "P4": "#17becf"}
BENCH_LEGS = {("run3", 2), ("run3", 3), ("run4", 1)}   # legs walked beside lab benches, read from the images
LABELS = {"run3": "Run 3 (lab A)", "run4": "Run 4 (lab B)", "run5": "Run 5 (hallway)"}


def mosaic(replay, ext):
    im = np.asarray(Image.open(replay / "orthomosaic-preview.png").convert("RGBA")).astype(float)
    pgw = [float(v) for v in (replay / "orthomosaic.pgw").read_text().split()]
    px, x0, y0 = pgw[0], pgw[4] - pgw[0] / 2, pgw[5] - pgw[3] / 2
    c0, c1 = max(0, int((ext[0] - x0) / px)), int((ext[1] - x0) / px)
    r0, r1 = max(0, int((y0 - ext[3]) / px)), int((y0 - ext[2]) / px)
    crop = im[r0:r1, c0:c1]
    rgb, a = crop[..., :3], crop[..., 3:] / 255
    rgb = np.clip(rgb / np.percentile(rgb[a[..., 0] > 0], 99.5), 0, 1) ** 0.8
    shown = (x0 + c0 * px, x0 + (c0 + crop.shape[1]) * px, y0 - (r0 + crop.shape[0]) * px, y0 - r0 * px)
    return rgb * a + 0.15 * (1 - a), shown


def to_local(M, T):
    """Truth points mapped into the replay frame with the rigid fit to all four anchors."""
    R, t = fit_rigid(M, T)
    return (T - t) @ R


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", type=Path, required=True, help="results/p1_runs")
    ap.add_argument("--replays", type=Path, nargs=3, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    runs = ["run3", "run4", "run5"]
    res = {r: json.loads((args.results / r / "p1_run_results.json").read_text()) for r in runs}
    fig = plt.figure(figsize=(8.6, 4.6))
    gs = fig.add_gridspec(2, 3, height_ratios=[1, 1.2], hspace=0.45, wspace=0.15)
    for j, (r, replay) in enumerate(zip(runs, args.replays)):
        d = res[r]
        ax = fig.add_subplot(gs[0, j])
        M = np.array([d["anchors_measured_local_m"][k] for k in NAMES])
        tr = list(csv.DictReader(open(replay / "trajectory.csv")))
        path = np.array([[float(q["x_m"]), float(q["y_m"])] for q in tr])
        pts = np.vstack([M, path])
        lo, hi = pts.min(0) - 0.5, pts.max(0) + 0.5
        img, shown = mosaic(replay, (lo[0], hi[0], lo[1], hi[1]))
        ax.imshow(img, extent=shown, origin="upper")
        ax.plot(*path.T, "-", color="cyan", lw=0.9)
        for o in csv.DictReader(open(args.results / r / "per_image_checkpoints.csv")):
            ax.plot(float(o["local_x_m"]), float(o["local_y_m"]), ".", ms=2, color=COLOURS[o["postit"]])
        fav = to_local(M, np.array([d["favourable_fit"]["truth_anchors_m"][k] for k in NAMES]))
        t45 = d["nearest_45_turns"]["turns_deg"]
        right = to_local(M, shape(d["tape_m"], [t45["P2"], t45["P3"]]))
        ax.plot(*right.T, "--", color="white", lw=0.8)
        ax.plot(*right.T, "x", color="white", ms=6, mew=1.2)
        ax.plot(*fav.T, "+", color="red", ms=8, mew=1.3)
        for k, xy in zip(NAMES, M):
            ax.plot(*xy, "o", ms=8, mfc="none", mec=COLOURS[k], mew=1.4)
            ax.annotate(k, xy, xytext=(5, 5), textcoords="offset points", color=COLOURS[k], fontsize=8, weight="bold")
        ax.set_xlim(lo[0], hi[0]); ax.set_ylim(lo[1], hi[1]); ax.set_aspect("equal")
        ax.set_title(LABELS[r]); ax.tick_params(labelsize=7)
        if j == 0:
            ax.set_ylabel("local y (m)")
        ax.set_xlabel("local x (m)")

    ax = fig.add_subplot(gs[1, :2])
    xs, labels = [], []
    for j, r in enumerate(runs):
        for s in res[r]["segments"]:
            i = int(s["to"][1]) - 1
            x = 4 * j + i
            bench = (r, i) in BENCH_LEGS
            ax.bar(x, s["error_pct"], color="#d62728" if bench else "#1f77b4", width=0.8)
            ax.text(x, s["error_pct"] + 1.5, f'{s["measured_m"]:.2f}\n/{s["tape_m"]:.2f}', ha="center", va="bottom", fontsize=6)
            xs.append(x); labels.append(f'{r[-1]}:{s["from"][1]}{s["to"][1]}')
    ax.axhline(0, color="k", lw=0.6)
    ax.set_xticks(xs); ax.set_xticklabels(labels, fontsize=7)
    ax.set_ylabel("length error (%)"); ax.set_ylim(-5, 85)
    ax.set_title("Measured leg length vs tape (run:leg); red = walked beside lab benches")

    ax = fig.add_subplot(gs[1, 2])
    for j, r in enumerate(runs):
        rows = list(csv.DictReader(open(args.results / r / "per_image_checkpoints.csv")))
        e = np.array([np.hypot(float(o["err45_x_m"]), float(o["err45_y_m"])) for o in rows])
        f = np.array([float(o["err_x_m"]) ** 2 + float(o["err_y_m"]) ** 2 for o in rows]) ** 0.5
        ax.plot(np.full(len(f), j - 0.15) + np.random.default_rng(0).uniform(-0.08, 0.08, len(f)), f, ".", ms=2, color="#1f77b4")
        ax.plot(np.full(len(e), j + 0.15) + np.random.default_rng(1).uniform(-0.08, 0.08, len(e)), e, ".", ms=2, color="#7f7f7f")
    ax.axhline(1.0, color="red", lw=0.7, ls=":")
    ax.set_xticks(range(3)); ax.set_xticklabels(["run 3", "run 4", "run 5"])
    ax.set_ylabel("per-image error (m)"); ax.set_ylim(0, 2)
    ax.set_title("Per-image checkpoints")
    ax.plot([], [], ".", color="#1f77b4", label="favourable shape"); ax.plot([], [], ".", color="#7f7f7f", label="45° turns, held out")
    ax.legend(fontsize=6, loc="upper right", markerscale=3)
    fig.savefig(args.out / "fig8_p1_repeat_runs.png", bbox_inches="tight"); plt.close(fig)


if __name__ == "__main__":
    main()
