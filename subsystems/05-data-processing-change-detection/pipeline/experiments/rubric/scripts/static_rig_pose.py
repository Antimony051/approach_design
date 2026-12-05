"""Height and tilt of the stationary rig (run 2) from the picoScan floor returns and IMU gravity,
cross-checked against the pole/leg checkerboard seen in the camera and measured in the setup video.

Independent paths to the camera height above the floor:
  A. LiDAR + IMU: gravity from the static accelerometer gives the floor normal in the LiDAR frame;
     floor returns give the LiDAR height; the bench calibration moves it to the camera centre.
  B. Camera + video: the 10 cm checkerboard edge seen from above gives its distance from the camera;
     the setup video gives its height above the floor; gravity from (A) gives the vertical part.
"""

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

PIPELINE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PIPELINE))
from export_alignment_data import LIDAR_FROM_DEVICE, read_jsonl  # noqa: E402
from lidar_motion import decode_scans  # noqa: E402


def board_endpoints(run, frames):
    """Mean of the static frames; left/right ends of the green-white checkerboard strip near the pole tip."""
    import glob
    paths = sorted(glob.glob(str(run / "camera" / "frame_*.jpg")))
    sel = paths[frames[0]:frames[1]:5]
    mean = np.mean([cv2.imread(p).astype(np.float32) for p in sel], 0)
    roi = mean[660:740, 720:900]
    hsv = cv2.cvtColor(np.clip(roi / np.percentile(roi, 99.8) * 255, 0, 255).astype(np.uint8), cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (35, 60, 80), (95, 255, 255))
    white = cv2.inRange(hsv, (0, 0, 170), (180, 70, 255))
    m = cv2.morphologyEx(green | white, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(m)
    i = 1 + int(np.argmax(st[1:, 4]))
    ys, xs = np.nonzero(lab == i)
    left = (720 + xs.min(), 660 + ys[xs <= xs.min() + 2].mean())
    right = (720 + xs.max(), 660 + ys[xs >= xs.max() - 2].mean())
    return np.array([left, right], float), len(sel)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path)
    ap.add_argument("--calibration", type=Path, required=True)
    ap.add_argument("--video-heights", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    cal = json.loads(args.calibration.read_text())
    T_cl = np.array(cal["T_camera_from_lidar_4x4_m"])
    T_lc = np.linalg.inv(T_cl)

    # Gravity in the LiDAR frame from the static accelerometer.
    rows = [r for r in read_jsonl(args.run / "imu" / "samples.jsonl") if r.get("decode_status") == "ok"]
    acc = np.array([r["acceleration_m_s2_xyz"] for r in rows]) @ LIDAR_FROM_DEVICE.T
    gyro = np.array([r["angular_velocity_rad_s_xyz"] for r in rows])
    gmag = np.linalg.norm(gyro, axis=1)
    still = gmag < np.percentile(gmag, 80)
    up = acc[still].mean(0)
    up /= np.linalg.norm(up)
    # spread of gravity direction over 2 s blocks (sway of the hand-held pole)
    blocks = np.array_split(acc[still], max(2, still.sum() // 200))
    dirs = np.array([b.mean(0) / np.linalg.norm(b.mean(0)) for b in blocks])
    sway_deg = np.degrees(np.arccos(np.clip(dirs @ up, -1, 1)))

    # Floor returns: heights along the gravity normal; the floor is the dominant lowest surface.
    sc = decode_scans(args.run / "lidar")
    print(f"decoded {len(sc.time_s)} scans", flush=True)
    ang = np.broadcast_to(sc.angle_deg, sc.valid.shape)
    sel = sc.valid & (np.abs(ang) < 40) & np.isfinite(sc.cross_m) & np.isfinite(sc.down_m)
    p = np.stack([sc.cross_m[sel], np.zeros(sel.sum()), sc.down_m[sel]], 1)
    h = -(p @ up)
    keep = (h > 0.3) & (h < 4.0)
    p, h = p[keep], h[keep]
    hist, edges = np.histogram(h, bins=np.arange(0.3, 4.0, .005))
    peak = edges[np.argmax(hist * (edges[:-1] > np.percentile(h, 50)))] + .0025
    floor = np.abs(h - peak) < 0.03
    lidar_height = float(np.median(h[floor]))
    floor_scatter_mm = float(1.4826 * np.median(np.abs(h[floor] - lidar_height)) * 1000)
    # Per-scan floor line in the scan plane vs the gravity-predicted line (orientation consistency).
    line_dir = np.cross(up, [0, 1, 0])
    pred_deg = float(np.degrees(np.arctan2(line_dir[2], line_dir[0])))
    if pred_deg > 90: pred_deg -= 180
    if pred_deg < -90: pred_deg += 180
    fl = floor
    A = np.stack([p[fl, 0], np.ones(fl.sum())], 1)
    slope = np.linalg.lstsq(A, p[fl, 2], rcond=None)[0][0]
    lidar_line_deg = float(np.degrees(np.arctan(slope)))

    cam_in_lidar = T_lc[:3, 3]
    camera_height = lidar_height + float(up @ cam_in_lidar)
    optical_axis = T_lc[:3, :3] @ [0, 0, 1]
    tilt_deg = float(np.degrees(np.arccos(np.clip(optical_axis @ -up, -1, 1))))
    down_cam = T_cl[:3, :3] @ -up

    # Path B: checkerboard edge seen from above.
    ends, nframes = board_endpoints(args.run, (10, 200))
    K = np.array(cal["camera_intrinsics"]["camera_matrix_px"], float)
    Kb = K.copy()
    Kb[:2] /= 2
    Kb[0, 2] = (K[0, 2] + .5) / 2 - .5
    Kb[1, 2] = (K[1, 2] + .5) / 2 - .5
    dist = np.array(cal["camera_intrinsics"]["distortion_k1_k2_p1_p2_k3"], float)
    und = cv2.undistortPoints(ends.reshape(-1, 1, 2), Kb, dist).reshape(-1, 2)
    rays = np.column_stack([und, np.ones(2)])
    rays /= np.linalg.norm(rays, axis=1, keepdims=True)
    alpha = np.arccos(np.clip(rays[0] @ rays[1], -1, 1))
    board_distance = 0.10 / (2 * np.sin(alpha / 2))
    mid = rays.sum(0) / np.linalg.norm(rays.sum(0))
    drop = float(board_distance * (mid @ down_cam))
    video = json.loads(args.video_heights.read_text())["summary"]
    leg_top = video["leg_board_top_cm"] / 100
    pole_top = video["pole_board_center_cm"]["mean"] / 100 + .05
    pole_sd = video["pole_board_center_cm"]["std"] / 100

    result = {
        "run": args.run.name,
        "imu_samples_used": int(still.sum()),
        "gravity_in_lidar_frame": up.round(5).tolist(),
        "gravity_sway_deg_p50_p95": [round(float(np.median(sway_deg)), 2), round(float(np.percentile(sway_deg, 95)), 2)],
        "lidar_scans": int(len(sc.time_s)),
        "floor_returns": int(floor.sum()),
        "floor_scatter_mm": round(floor_scatter_mm, 1),
        "lidar_height_above_floor_m": round(lidar_height, 4),
        "camera_height_above_floor_m": round(camera_height, 4),
        "camera_tilt_from_nadir_deg": round(tilt_deg, 2),
        "floor_line_in_scan_plane_deg": {"lidar_fit": round(lidar_line_deg, 2), "from_gravity": round(pred_deg, 2),
                                         "difference": round(lidar_line_deg - pred_deg, 2)},
        "checkerboard_strip": {
            "pixel_ends_binned": ends.round(1).tolist(), "frames_averaged": nframes,
            "edge_length_px": round(float(np.linalg.norm(ends[1] - ends[0])), 1),
            "distance_from_camera_m": round(float(board_distance), 3),
            "vertical_drop_from_camera_m": round(drop, 3),
            "implied_board_height_m": round(camera_height - drop, 3),
            "video_leg_board_top_m": round(leg_top, 3),
            "video_pole_board_top_m": round(pole_top, 3), "video_pole_board_sd_m": round(pole_sd, 3),
            "camera_height_from_video_leg_board_m": round(leg_top + drop, 3),
            "camera_height_from_video_pole_board_m": round(pole_top + drop, 3),
        },
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "static_rig_pose.json").write_text(json.dumps(result, indent=1))
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
