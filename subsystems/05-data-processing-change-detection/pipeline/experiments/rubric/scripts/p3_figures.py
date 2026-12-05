"""Render the P3 report figures: example calls on test images and the LiDAR pothole evidence."""
import argparse, csv, json, sys
from pathlib import Path

import cv2
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import p3_depressions as D

plt.rcParams.update({"font.size": 9, "axes.titlesize": 9, "figure.dpi": 150})
PATCH = 224
EXAMPLES = [  # run id, frame, caption
    ("224507382630", 881, "day crack network"), ("225114134411", 263, "day crack + storm drain"),
    ("231036551193", 344, "night crack network"), ("230326611730", 213, "dusk pothole"),
    ("231036551193", 644, "night pothole"), ("225544878192", 104, "sidewalk joints, car, mulch"),
    ("230719239009", 320, "paint stripe, sidewalk"), ("225114134411", 147, "faint cracks, patch edge"),
    ("230326611730", 235, "pothole edge at top"),
]


def camera(cal):
    K = np.array(cal["camera_intrinsics"]["camera_matrix_px"], float)
    Kb = K.copy(); Kb[:2] /= 2
    Kb[0, 2] = (K[0, 2] + .5) / 2 - .5; Kb[1, 2] = (K[1, 2] + .5) / 2 - .5
    return Kb, np.array(cal["camera_intrinsics"]["distortion_k1_k2_p1_p2_k3"], float)


def pothole_outline(replay, frame, pot, K, dist):
    for r in csv.DictReader(open(replay / "trajectory.csv")):
        if int(r["frame_index"]) != frame:
            continue
        R = D.quat_to_matrix(*(float(r[f"q_camera_from_local_{k}"]) for k in "wxyz"))
        C = np.array([float(r["x_m"]), float(r["y_m"]), float(r["z_m"])])
        rad = np.sqrt(pot["area_m2"] / np.pi)
        a = np.linspace(0, 2 * np.pi, 60)
        P = np.c_[pot["x_m"] + rad * np.cos(a), pot["y_m"] + rad * np.sin(a), np.zeros_like(a)]
        q = (R @ (P - C).T).T
        if (q[:, 2] <= 0).any():
            return None
        return cv2.projectPoints(q, np.zeros(3), np.zeros(3), K, dist)[0].reshape(-1, 2)
    return None


def fig_examples(frames, replays, per_image, preds, dep_dir, cal, out):
    K, dist = camera(cal)
    rows = {(r["run"][9:21], int(r["frame"])): r for r in csv.DictReader(open(per_image))}
    pp = {(r["run"][9:21], int(r["frame"])): r for r in csv.DictReader(open(preds))}
    import p3_cracks as Cc
    grid = {pid: (x, y) for pid, x, y in Cc.GRID}
    fig, axs = plt.subplots(3, 3, figsize=(8.6, 6.9))
    for ax, (rid, f, cap) in zip(axs.ravel(), EXAMPLES):
        run = f"20261128T{rid}Z_button"
        img = cv2.cvtColor(cv2.imread(str(frames / run / f"frame_{f:08d}.jpg")), cv2.COLOR_BGR2RGB).astype(np.float32)
        img = np.clip(img / np.percentile(img, 99.5), 0, 1) ** 0.7
        ax.imshow(img)
        for item in pp[(rid, f)]["patch_p"].split():
            pid, p = item.split(":")
            if float(p) >= Cc.PATCH_P:
                x, y = grid[int(pid)]
                ax.add_patch(plt.Rectangle((x, y), PATCH, PATCH, fill=False, ec="#ff3b30", lw=1.6))
        dep = json.loads((dep_dir / f"{run}.json").read_text())
        for pot in dep["potholes"]:
            uv = pothole_outline(replays / run / "replay", f, pot, K, dist)
            if uv is not None:
                ax.plot(uv[:, 0], uv[:, 1], color="#00e5ff", lw=1.4, ls="--")
        r = rows[(rid, f)]
        def call(k):
            y, yh = int(r[k]), int(r[k + "_pred"])
            return {(1, 1): "TP", (0, 0): "TN", (0, 1): "FP", (1, 0): "FN"}[(y, yh)]
        ax.set_title(f"{rid[:6]}:{f}  {cap}\ncrack {call('crack')} · pothole {call('pothole')}", fontsize=8)
        ax.set_xlim(0, 1640); ax.set_ylim(1232, 0); ax.axis("off")
    fig.tight_layout(); fig.savefig(out / "fig6_p3_examples.png"); plt.close(fig)


def fig_potholes(replays, dep_dir, out):
    runs = sorted(p.stem for p in dep_dir.glob("*.json"))
    found = [(run, json.loads((dep_dir / f"{run}.json").read_text())) for run in runs]
    pots = [(run, d["potholes"][0]) for run, d in found if d["potholes"]]
    n = len(pots)
    fig, axs = plt.subplots(1, n + 3, figsize=(8.6, 2.7),
                            gridspec_kw=dict(width_ratios=[1] * n + [0.06, 0.45, 1.3], wspace=0.25))
    axs[n + 1].axis("off")
    for ax, (run, pot) in zip(axs, pots):
        Rg, x0, y1 = D.relief_grid(replays / run / "replay" / "returns.npz")
        half = int(1.5 / D.GRID_M)
        c, r = int((pot["x_m"] - x0) / D.GRID_M), int((y1 - pot["y_m"]) / D.GRID_M)
        crop = Rg[max(r - half, 0):r + half, max(c - half, 0):c + half]
        im = ax.imshow(crop, cmap="RdBu", vmin=-120, vmax=40, extent=[-1.5, 1.5, -1.5, 1.5])
        ax.set_title(f"{run[9:15]}: {pot['depth_mm']:.0f} mm deep\n{pot['width_m']:.2f} m wide, {pot['area_m2']:.2f} m²", fontsize=8)
        ax.set_xlabel("m"); ax.tick_params(labelsize=7)
        if ax is not axs[0]:
            ax.set_yticklabels([])
    fig.colorbar(im, cax=axs[n]).ax.set_title("relief\n(mm)", fontsize=7)
    axs[n].tick_params(labelsize=7)
    ax = axs[-1]
    for run, d in found:
        for b in d["candidates"]:
            ax.scatter(b["width_m"], b["depth_mm"], s=10 if not b["pothole"] else 30,
                       c="#d62728" if b["pothole"] else "#9e9e9e", alpha=0.8 if b["pothole"] else 0.5, lw=0)
    rule = found[0][1]["rule"]
    ax.axhline(rule["depth_mm"], color="k", lw=0.6, ls=":"); ax.axvline(rule["width_m"], color="k", lw=0.6, ls=":")
    ax.set_xlabel("inscribed width (m)"); ax.set_ylabel("depth below ring (mm)")
    ax.set_title("all depression candidates, 7 runs\nred: pass the full rule", fontsize=8)
    ax.tick_params(labelsize=7)
    fig.savefig(out / "fig7_p3_potholes.png", bbox_inches="tight"); plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--frames", type=Path, required=True)
    ap.add_argument("--replays", type=Path, required=True)
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--calibration", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    cal = json.loads(a.calibration.read_text())
    fig_examples(a.frames, a.replays, a.results / "p3_per_image.csv", a.results / "crack_predictions.csv",
                 a.results / "depressions", cal, a.out)
    fig_potholes(a.replays, a.results / "depressions", a.out)


if __name__ == "__main__":
    main()
