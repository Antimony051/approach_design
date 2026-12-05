"""P1: compare the replay's per-image camera poses with tape-measured ground anchors.

Ground truth (operator): four post-it notes on a straight-line path, 1->2 247 cm, a 90 deg right turn
at 2, 2->3 189 cm, a 90 deg left turn at 3, 3->4 130 cm. That fixes the anchors in a local truth
frame T1 = (0, 0), T2 = (2.47, 0), T3 = (2.47, -1.89), T4 = (3.77, -1.89) metres.

Measured anchors: post-its 2-4 are segmented in the replay orthomosaic. Post-it 1 was under the
operator's feet for the whole static start, so it is estimated by projecting the mid-point between
the feet in the first frame onto the floor (+-0.15 m allowance).

Checks
  1. Distances and turn angles between the measured anchors.
  2. Leave-one-out: a 2D rigid transform (rotation + translation, scale fixed by the metric replay)
     is fitted to three anchors and predicts the held-out one in the truth frame.
  3. Per-image checkpoints: each post-it is found again in every raw frame where its predicted
     position is visible, projected to the floor with that frame's own pose, and moved to the truth
     frame with the transform fitted WITHOUT that post-it. Camera Z of every pose is compared with
     the stationary height reference from run 2.
"""

import argparse
import csv
import json
from pathlib import Path

import cv2
import numpy as np

TRUTH = {"P1": (0.0, 0.0), "P2": (2.47, 0.0), "P3": (2.47, -1.89), "P4": (3.77, -1.89)}
P1_FEET_PIXEL = (757.0, 578.0)   # mid-point between the feet, first frame (binned 1640 x 1232)
P1_ALLOWANCE_M = 0.15


def binned_camera(cal):
    K = np.array(cal["camera_intrinsics"]["camera_matrix_px"], float)
    Kb = K.copy()
    Kb[:2] /= 2
    Kb[0, 2] = (K[0, 2] + .5) / 2 - .5
    Kb[1, 2] = (K[1, 2] + .5) / 2 - .5
    return Kb, np.array(cal["camera_intrinsics"]["distortion_k1_k2_p1_p2_k3"], float)


def quat_to_matrix(w, x, y, z):
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
                     [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
                     [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)]])


def load_poses(replay):
    poses = []
    for r in csv.DictReader(open(replay / "trajectory.csv")):
        R = quat_to_matrix(*(float(r[f"q_camera_from_local_{k}"]) for k in "wxyz"))  # camera <- local
        C = np.array([float(r["x_m"]), float(r["y_m"]), float(r["z_m"])])
        poses.append({"frame": int(r["frame_index"]), "t": float(r["camera_elapsed_s"]), "R": R, "C": C,
                      "z": float(r["z_m"]), "clearance": float(r["clearance_above_lidar_surface_m"] or "nan")})
    return poses


def pixel_to_floor(px, pose, K, dist, floor_z=0.0):
    u = cv2.undistortPoints(np.array(px, float).reshape(1, 1, 2), K, dist).reshape(2)
    ray_local = pose["R"].T @ np.array([u[0], u[1], 1.0])
    s = (floor_z - pose["C"][2]) / ray_local[2]
    return (pose["C"] + s * ray_local)[:2]


def floor_to_pixel(xy, pose, K, dist):
    p = pose["R"] @ (np.array([xy[0], xy[1], 0.0]) - pose["C"])
    if p[2] <= 0:
        return None
    img, _ = cv2.projectPoints(p.reshape(1, 3), np.zeros(3), np.zeros(3), K, dist)
    return img.reshape(2)


def fit_rigid(src, dst):
    """Least-squares 2D rotation + translation mapping src -> dst."""
    src, dst = np.asarray(src, float), np.asarray(dst, float)
    cs, cd = src.mean(0), dst.mean(0)
    H = (src - cs).T @ (dst - cd)
    U, _, Vt = np.linalg.svd(H)
    D = np.diag([1, np.sign(np.linalg.det(Vt.T @ U.T))])
    R = Vt.T @ D @ U.T
    return R, cd - R @ cs


def find_postit(img, pred, half=80):
    """Pale-yellow blob nearest the predicted pixel; returns its centroid or None."""
    h, w = img.shape[:2]
    x0, y0 = int(max(0, pred[0] - half)), int(max(0, pred[1] - half))
    x1, y1 = int(min(w, pred[0] + half)), int(min(h, pred[1] + half))
    if x1 - x0 < 40 or y1 - y0 < 40:
        return None
    win = img[y0:y1, x0:x1].astype(np.float32)
    b, g, r = win[..., 0], win[..., 1], win[..., 2]
    lum = win.mean(2)
    yellow = ((r + g) / 2 - b)
    m = (lum > 1.7 * np.median(lum)) & (yellow > 0.35 * (r + g) / 2) & (g > 0.75 * r)
    m = cv2.morphologyEx(m.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, lab, st, cen = cv2.connectedComponentsWithStats(m)
    best = None
    for i in range(1, n):
        area = st[i, 4]
        if not 300 <= area <= 6000:
            continue
        ww, hh = st[i, 2], st[i, 3]
        if max(ww, hh) > 2.2 * min(ww, hh):
            continue
        c = cen[i] + [x0, y0]
        d = np.hypot(*(c - pred))
        if best is None or d < best[0]:
            best = (d, c, area)
    return None if best is None else (best[1], best[2], best[0])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("replay", type=Path)
    ap.add_argument("--recording", type=Path, required=True)
    ap.add_argument("--calibration", type=Path, required=True)
    ap.add_argument("--reference", type=Path, required=True, help="mosaic_reference.json")
    ap.add_argument("--static", type=Path, required=True, help="static_rig_pose.json from run 2")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    cal = json.loads(args.calibration.read_text())
    K, dist = binned_camera(cal)
    poses = load_poses(args.replay)
    ref = json.loads(args.reference.read_text())
    static = json.loads(args.static.read_text())

    meas = {k: np.array(ref[k]["xy"]) for k in ("P2", "P3", "P4")}
    meas["P1"] = pixel_to_floor(P1_FEET_PIXEL, poses[0], K, dist)
    names = ["P1", "P2", "P3", "P4"]
    M = np.array([meas[k] for k in names])
    T = np.array([TRUTH[k] for k in names])

    # 1. distances and turns
    seg = lambda a, b: float(np.linalg.norm(M[b] - M[a]))
    tseg = lambda a, b: float(np.linalg.norm(T[b] - T[a]))
    heading = lambda a, b: np.degrees(np.arctan2(*(M[b] - M[a])[::-1]))
    turn = lambda a, b, c: float((heading(b, c) - heading(a, b) + 180) % 360 - 180)
    geometry = {
        "segments": [{"from": names[a], "to": names[b], "measured_m": round(seg(a, b), 3),
                      "truth_m": round(tseg(a, b), 3), "error_m": round(seg(a, b) - tseg(a, b), 3)}
                     for a, b in ((0, 1), (1, 2), (2, 3))],
        "turns": [{"at": "P2", "measured_deg": round(turn(0, 1, 2), 1), "truth_deg": -90.0},
                  {"at": "P3", "measured_deg": round(turn(1, 2, 3), 1), "truth_deg": 90.0}],
    }
    # Same checks for P2-P4 only (all three directly measured in the mosaic)
    # 2. full fit and leave-one-out
    R, t = fit_rigid(M, T)
    full = {k: (R @ M[i] + t - T[i]).round(3).tolist() for i, k in enumerate(names)}
    loo = {}
    transforms = {}
    for i, k in enumerate(names):
        keep = [j for j in range(4) if j != i]
        Ri, ti = fit_rigid(M[keep], T[keep])
        transforms[k] = (Ri, ti)
        e = Ri @ M[i] + ti - T[i]
        loo[k] = {"error_xy_m": e.round(3).tolist(), "abs_x_le_1m": bool(abs(e[0]) <= 1), "abs_y_le_1m": bool(abs(e[1]) <= 1)}

    # 3. per-image checkpoints
    rows = []
    skipped_corner = 0
    for pose in poses:
        img_path = args.recording / "camera" / f"frame_{pose['frame']:08d}.jpg"
        img = None
        for k in ("P2", "P3", "P4"):
            pred = floor_to_pixel(meas[k], pose, K, dist)
            if pred is None or not (60 <= pred[0] <= 1580 and 60 <= pred[1] <= 1172):
                continue
            # The 5-term distortion model does not invert reliably near the corners; keep pixels
            # whose projection round-trips to within 2 cm on the floor.
            if np.linalg.norm(pixel_to_floor(pred, pose, K, dist) - meas[k]) > 0.02:
                skipped_corner += 1
                continue
            if img is None:
                img = cv2.imread(str(img_path))
            hit = find_postit(img, pred)
            if hit is None:
                continue
            c, area, dpx = hit
            xy = pixel_to_floor(c, pose, K, dist)
            Ri, ti = transforms[k]
            e = Ri @ xy + ti - np.array(TRUTH[k])
            rows.append({"frame": pose["frame"], "time_s": round(pose["t"], 3), "postit": k,
                         "pixel_u": round(float(c[0]), 1), "pixel_v": round(float(c[1]), 1), "blob_px": int(area),
                         "local_x_m": round(float(xy[0]), 4), "local_y_m": round(float(xy[1]), 4),
                         "err_x_m": round(float(e[0]), 4), "err_y_m": round(float(e[1]), 4),
                         "camera_z_m": round(pose["z"], 4)})
    with open(args.out / "per_image_checkpoints.csv", "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        wr.writeheader()
        wr.writerows(rows)

    href_lidar = static["camera_height_above_floor_m"]
    href_video = static["checkerboard_strip"]["camera_height_from_video_pole_board_m"]
    z = np.array([p["z"] for p in poses])
    zerr_v = z - href_video
    zerr_l = z - href_lidar
    ex = np.array([r["err_x_m"] for r in rows])
    ey = np.array([r["err_y_m"] for r in rows])
    by_postit = {}
    for k in ("P2", "P3", "P4"):
        sel = [r for r in rows if r["postit"] == k]
        if sel:
            a = np.array([[r["err_x_m"], r["err_y_m"]] for r in sel])
            by_postit[k] = {"images": len(sel), "median_err_xy_m": np.median(a, 0).round(3).tolist(),
                            "max_abs_err_xy_m": np.abs(a).max(0).round(3).tolist()}
    pose_lookup = {p["frame"]: p for p in poses}
    with open(args.out / "per_image_poses.csv", "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["frame", "time_s", "x_m", "y_m", "z_m", "truth_frame_x_m", "truth_frame_y_m",
                     "z_error_vs_video_ref_m", "z_error_vs_lidar_ref_m"])
        for p in poses:
            q = R @ p["C"][:2] + t
            wr.writerow([p["frame"], round(p["t"], 3), *p["C"].round(4), *q.round(4),
                         round(p["z"] - href_video, 4), round(p["z"] - href_lidar, 4)])

    result = {
        "replay": str(args.replay), "images_with_pose": len(poses),
        "anchors_measured_local_m": {k: meas[k].round(4).tolist() for k in names},
        "anchors_truth_m": TRUTH,
        "p1_estimate": {"method": "feet mid-point in first frame projected to floor", "pixel": P1_FEET_PIXEL,
                        "allowance_m": P1_ALLOWANCE_M},
        "geometry": geometry,
        "rigid_fit_all_anchors": {"rotation_deg": round(float(np.degrees(np.arctan2(R[1, 0], R[0, 0]))), 2),
                                  "translation_m": t.round(3).tolist(), "residual_xy_m": full,
                                  "rms_m": round(float(np.sqrt(np.mean([np.sum(np.square(v)) for v in full.values()]))), 3)},
        "leave_one_out": loo,
        "per_image_checkpoints": {
            "observations": len(rows), "images": len({r["frame"] for r in rows}),
            "skipped_distortion_roundtrip": skipped_corner,
            "pass_xy_fraction": round(float(np.mean((np.abs(ex) <= 1) & (np.abs(ey) <= 1))), 4),
            "abs_err_x_m_p50_p95_max": [round(float(v), 3) for v in np.percentile(np.abs(ex), [50, 95, 100])],
            "abs_err_y_m_p50_p95_max": [round(float(v), 3) for v in np.percentile(np.abs(ey), [50, 95, 100])],
            "by_postit": by_postit},
        "z_check": {
            "reference_video_checkerboard_m": href_video, "reference_lidar_imu_m": href_lidar,
            "camera_z_m_p05_p50_p95": np.percentile(z, [5, 50, 95]).round(3).tolist(),
            "pass_fraction_vs_video_ref": round(float(np.mean(np.abs(zerr_v) <= 0.2)), 4),
            "pass_fraction_vs_lidar_ref": round(float(np.mean(np.abs(zerr_l) <= 0.2)), 4),
            "abs_err_m_p50_p95_max_vs_video_ref": [round(float(v), 3) for v in np.percentile(np.abs(zerr_v), [50, 95, 100])]},
    }
    (args.out / "p1_results.json").write_text(json.dumps(result, indent=1))
    print(json.dumps({k: result[k] for k in ("anchors_measured_local_m", "geometry", "rigid_fit_all_anchors",
                                             "leave_one_out", "per_image_checkpoints", "z_check")}, indent=1))


if __name__ == "__main__":
    main()
