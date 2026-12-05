"""Render the report figures from the P1/P2 result files."""

import argparse
import csv
import json
from pathlib import Path

import cv2
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.patches import Rectangle
from PIL import Image

EXT = (-0.6, 5.0, -1.4, 1.8)  # x0, x1, y0, y1 of the map views (local metres)
plt.rcParams.update({"font.size": 9, "axes.titlesize": 10, "figure.dpi": 150})


def mosaic_crop(replay):
    im = np.asarray(Image.open(replay / "orthomosaic-preview.png").convert("RGBA")).astype(float)
    pgw = [float(v) for v in (replay / "orthomosaic.pgw").read_text().split()]
    px, x0, y0 = pgw[0], pgw[4] - pgw[0] / 2, pgw[5] - pgw[3] / 2
    c0, c1 = int((EXT[0] - x0) / px), int((EXT[1] - x0) / px)
    r0, r1 = int((y0 - EXT[3]) / px), int((y0 - EXT[2]) / px)
    crop = im[r0:r1, c0:c1]
    rgb, a = crop[..., :3], crop[..., 3:] / 255
    rgb = np.clip(rgb / np.percentile(rgb[a[..., 0] > 0], 99.5), 0, 1) ** 0.7
    return rgb * a + 0.15 * (1 - a)


def inverse_rigid(p1):
    th = np.radians(p1["rigid_fit_all_anchors"]["rotation_deg"])
    R = np.array([[np.cos(th), -np.sin(th)], [np.sin(th), np.cos(th)]])
    t = np.array(p1["rigid_fit_all_anchors"]["translation_m"])
    return lambda q: R.T @ (np.asarray(q) - t)


def fig_overview(replay, p1, p2, out):
    fig, ax = plt.subplots(figsize=(8.6, 4.3))
    ax.imshow(mosaic_crop(replay), extent=EXT, origin="upper")
    tr = list(csv.DictReader(open(replay / "trajectory.csv")))
    ax.plot([float(r["x_m"]) for r in tr], [float(r["y_m"]) for r in tr], "-", color="cyan", lw=1.2, label="camera path")
    to_local = inverse_rigid(p1)
    for k, xy in p1["anchors_measured_local_m"].items():
        ax.plot(*xy, "o", ms=9, mfc="none", mec="yellow", mew=1.5)
        tl = to_local(p1["anchors_truth_m"][k])
        ax.plot(*tl, "+", ms=10, color="red", mew=1.5)
        ax.annotate(k, xy, xytext=(6, 6), textcoords="offset points", color="yellow", fontsize=8, weight="bold")
    for c in p2["negative_cells"]:
        ax.add_patch(Rectangle((c["x0_m"], c["y0_m"]), c["size_m"], c["size_m"], fill=False,
                               ec="red" if c["false_positive"] else "lime", lw=0.8, ls="--"))
    for b in p2["unmatched"]:
        ax.plot(*b["centroid_xy_m"], "x", color="#bbbbbb", ms=4, mew=0.8)
    for t in p2["targets_detail"]:
        x, y = t["reference_xy_m"]
        ax.annotate(str(t["id"]), (x, y), xytext=(-12, -12), textcoords="offset points", color="white",
                    fontsize=8, weight="bold")
        if t["detected"]:
            ax.plot(*t["detected_xy_m"], "s", ms=7, mfc="none", mec="magenta", mew=1.2)
        else:
            ax.plot(x, y, "s", ms=7, mfc="none", mec="orange", mew=1.2, ls="")
    ax.plot([], [], "o", mfc="none", mec="yellow", label="post-it (measured)")
    ax.plot([], [], "+", color="red", label="post-it (tape layout, fitted)")
    ax.plot([], [], "s", mfc="none", mec="magenta", label="LiDAR target detection")
    ax.plot([], [], "s", mfc="none", mec="orange", label="missed target")
    ax.plot([], [], "x", color="#bbbbbb", label="other LiDAR detection")
    ax.add_patch(Rectangle((0, 0), 0, 0, fill=False, ec="lime", ls="--", label="negative region"))
    ax.set_xlim(EXT[0], EXT[1]); ax.set_ylim(EXT[2], EXT[3])
    ax.set_xlabel("local X (m)"); ax.set_ylabel("local Y (m)")
    ax.legend(loc="upper left", bbox_to_anchor=(1.01, 1.0), fontsize=7, framealpha=0.9)
    ax.set_title("Run 1 orthomosaic, camera path, anchors and box detections")
    fig.tight_layout(); fig.savefig(out / "fig1_overview.png"); plt.close(fig)


def fig_relief(det_dir, p2, out):
    g = np.load(det_dir / "relief_grid.npz")
    loc = g["local_relief_m"]; x0, y0, gm = float(g["x0_m"]), float(g["y0_m"]), float(g["grid_m"])
    H, W = loc.shape
    fig, ax = plt.subplots(figsize=(7.2, 4.3))
    im = ax.imshow(np.ma.masked_invalid(loc * 1000), origin="lower", cmap="turbo", vmin=-5, vmax=80,
                   extent=(x0, x0 + W * gm, y0, y0 + H * gm), interpolation="nearest")
    for t in p2["targets_detail"]:
        x, y = t["reference_xy_m"]
        lbl = f'{t["id"]}: {t["measured_height_m"]*1000:.0f}/{t["truth_height_m"]*1000:.0f}' if t["detected"] else f'{t["id"]}: missed/{t["truth_height_m"]*1000:.0f}'
        ax.annotate(lbl, (x, y), xytext=(8, 8), textcoords="offset points", color="white", fontsize=7, weight="bold",
                    bbox=dict(boxstyle="round,pad=0.15", fc="black", alpha=0.55, lw=0))
    ax.set_xlim(EXT[0], EXT[1]); ax.set_ylim(EXT[2], EXT[3])
    cb = fig.colorbar(im, ax=ax, fraction=0.03, pad=0.01); cb.set_label("relief above local floor (mm)")
    ax.set_xlabel("local X (m)"); ax.set_ylabel("local Y (m)")
    ax.set_title("Per-sweep LiDAR relief with box labels (measured / true height, mm)")
    fig.tight_layout(); fig.savefig(out / "fig2_relief.png"); plt.close(fig)


def fig_p1(p1dir, p1, out):
    rows = list(csv.DictReader(open(p1dir / "per_image_checkpoints.csv")))
    poses = list(csv.DictReader(open(p1dir / "per_image_poses.csv")))
    fig, axs = plt.subplots(1, 2, figsize=(7.2, 2.7))
    cols = {"P2": "tab:blue", "P3": "tab:green", "P4": "tab:red"}
    for k, c in cols.items():
        r = [x for x in rows if x["postit"] == k]
        axs[0].plot([float(x["time_s"]) for x in r], [float(x["err_x_m"]) for x in r], "o", ms=3, color=c, label=f"{k} X")
        axs[0].plot([float(x["time_s"]) for x in r], [float(x["err_y_m"]) for x in r], "^", ms=3, color=c, mfc="none", label=f"{k} Y")
    axs[0].axhspan(-1, 1, color="green", alpha=0.07)
    axs[0].axhline(0, color="k", lw=0.5)
    axs[0].set_ylim(-0.4, 0.4)
    axs[0].set_xlabel("time (s)"); axs[0].set_ylabel("checkpoint error (m)")
    axs[0].set_title("Per-image X/Y error (held-out anchor)"); axs[0].legend(fontsize=6, ncol=3)
    t = [float(p["time_s"]) for p in poses]; z = [float(p["z_m"]) for p in poses]
    zv = p1["z_check"]["reference_video_checkerboard_m"]; zl = p1["z_check"]["reference_lidar_imu_m"]
    axs[1].plot(t, z, "-", color="k", lw=1, label="replay camera Z")
    axs[1].axhline(zv, color="tab:orange", label=f"video+checkerboard {zv:.2f} m")
    axs[1].axhline(zl, color="tab:purple", ls="--", label=f"run 2 LiDAR+IMU {zl:.2f} m")
    axs[1].axhspan(zv - 0.2, zv + 0.2, color="tab:orange", alpha=0.1)
    axs[1].set_xlabel("time (s)"); axs[1].set_ylabel("camera height (m)")
    axs[1].set_title("Per-image Z vs stationary reference"); axs[1].legend(fontsize=6)
    fig.tight_layout(); fig.savefig(out / "fig3_p1_errors.png"); plt.close(fig)


def fig_p2(p2, sweep_dir, out):
    T = p2["targets_detail"]
    fig, axs = plt.subplots(1, 2, figsize=(7.2, 2.7), gridspec_kw={"width_ratios": [1.6, 1]})
    ids = [t["id"] for t in T]
    axs[0].bar(np.array(ids) - 0.2, [t["truth_height_m"] * 1000 for t in T], 0.4, label="tape (box_dimensions)", color="#999")
    axs[0].bar(np.array(ids) + 0.2, [t.get("measured_height_m", 0) * 1000 for t in T], 0.4, label="LiDAR", color="tab:blue")
    for t in T:
        if not t["detected"]:
            axs[0].text(t["id"] + 0.2, 3, "miss", rotation=90, ha="center", fontsize=7, color="tab:red")
    axs[0].set_xticks(ids); axs[0].set_xlabel("box ID (first LiDAR contact)"); axs[0].set_ylabel("height (mm)")
    axs[0].set_title("Box height: tape vs LiDAR"); axs[0].legend(fontsize=7)
    hs, rec, pre, pall, table = [], [], [], [], []
    for d in sorted(p for p in sweep_dir.iterdir() if p.is_dir()):
        r = json.loads((d / "p2_results.json").read_text())
        hs.append(r["rule"]["height_min_m"] * 1000); rec.append(r["recall"])
        pre.append(r["precision_target_and_negative_regions"]); pall.append(r["precision_all_detections_in_lidar_area"])
        table.append([r["rule"]["height_min_m"], r["true_positives"], r["recall"], r["negative_regions"],
                      r["negative_regions_with_detection"], r["precision_target_and_negative_regions"],
                      r["unmatched_detections_anywhere"], r["precision_all_detections_in_lidar_area"],
                      " ".join(str(t["id"]) for t in r["targets_detail"] if not t["detected"])])
    with open(sweep_dir / "summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["height_min_m", "true_positives", "recall", "negative_regions", "negative_regions_with_detection",
                    "precision_targets_negative_regions", "unmatched_detections", "precision_all_detections", "missed_ids"])
        w.writerows(table)
    axs[1].plot(hs, rec, "o-", label="recall")
    axs[1].plot(hs, pre, "s-", label="precision (targets + negative regions)")
    axs[1].plot(hs, pall, "^--", label="precision (all detections)")
    axs[1].axhline(0.9, color="tab:blue", lw=0.5, ls=":"); axs[1].axhline(0.8, color="tab:orange", lw=0.5, ls=":")
    axs[1].set_xlabel("minimum height (mm)"); axs[1].set_ylim(0, 1.05)
    axs[1].set_title("Threshold trade-off"); axs[1].legend(fontsize=6)
    fig.tight_layout(); fig.savefig(out / "fig4_p2_heights.png"); plt.close(fig)


def fig_setup(video, vid_json, run2, static, out):
    cap = cv2.VideoCapture(str(video))
    ok, fr = cap.read()
    if fr.shape[0] < fr.shape[1]:
        fr = cv2.rotate(fr, cv2.ROTATE_90_CLOCKWISE)
    v = json.loads(Path(vid_json).read_text())["summary"]
    fig, axs = plt.subplots(1, 2, figsize=(7.2, 3.6), gridspec_kw={"width_ratios": [1, 1.25]})
    axs[0].imshow(cv2.cvtColor(fr[480:1260, 200:680], cv2.COLOR_BGR2RGB))
    axs[0].axhline(1183 - 480, color="red", lw=1); axs[0].text(5, 1183 - 490, "11 cm edge", color="red", fontsize=7)
    axs[0].set_title(f"Setup video: leg board top {v['leg_board_top_cm']:.1f} cm,\npole board centre {v['pole_board_center_cm']['mean']:.1f}±{v['pole_board_center_cm']['std']:.1f} cm", fontsize=8)
    axs[0].axis("off")
    import glob
    paths = sorted(glob.glob(str(run2 / "camera" / "frame_*.jpg")))
    img = cv2.imread(paths[100]).astype(float)
    img = np.clip(img / np.percentile(img, 99.5), 0, 1) ** 0.6
    s = json.loads(Path(static).read_text())
    e = np.array(s["checkerboard_strip"]["pixel_ends_binned"])
    axs[1].imshow(cv2.cvtColor((img * 255).astype(np.uint8), cv2.COLOR_BGR2RGB)[350:1000, 450:1200])
    axs[1].plot(e[:, 0] - 450, e[:, 1] - 350, "-", color="yellow", lw=2)
    cs = s["checkerboard_strip"]
    axs[1].set_title(f"Run 2 (static) camera: 10 cm edge = {cs['edge_length_px']:.0f} px -> {cs['distance_from_camera_m']:.2f} m\n"
                     f"camera height: LiDAR+IMU {s['camera_height_above_floor_m']:.2f} m, board+video {cs['camera_height_from_video_pole_board_m']:.2f} m", fontsize=8)
    axs[1].axis("off")
    fig.tight_layout(); fig.savefig(out / "fig5_setup_height.png"); plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--replay", type=Path, required=True)
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--run2", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    p1 = json.loads((a.work / "p1" / "p1_results.json").read_text())
    p2 = json.loads((a.work / "p2" / "p2_results.json").read_text())
    fig_overview(a.replay, p1, p2, a.out)
    fig_relief(a.work / "detection", p2, a.out)
    fig_p1(a.work / "p1", p1, a.out)
    fig_p2(p2, a.work / "p2_threshold_sweep", a.out)
    fig_setup(a.video, a.work / "setup_video" / "video_board_heights.json", a.run2,
              a.work / "run2_static" / "static_rig_pose.json", a.out)
    print("figures written to", a.out)


if __name__ == "__main__":
    main()
