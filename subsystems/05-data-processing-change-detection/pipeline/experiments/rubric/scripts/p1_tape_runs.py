"""P1 on the 30 November repeat runs: four post-its per run, tape-measured only between neighbours.

Ground truth (operator): the three distances 1->2, 2->3 and 3->4 along each run's post-its. The turn
angles were not measured, so the truth shape is known only up to the two turn angles.

Post-its are found in the raw frames without using the poses: each one is seeded by eye in one or more
frames (labels/p1_postit_seeds.csv) and tracked frame to frame as a pale-yellow blob. Every tracked
detection is projected to the floor with that frame's own replay pose.

Checks
  1. Segment lengths between the measured anchors (median of each post-it's floor projections)
     against the tape. This needs no assumption about the turns.
  2. X/Y residuals against the most favourable truth shape: the two turn angles and a 2D rigid
     transform are fitted to the four anchors. Heading errors cannot show up, so these residuals are a
     lower bound on the true error.
  3. Per-image checkpoints: every detection moved into that fitted truth frame.
  4. Z: in frames that see two neighbouring post-its, the floor projection scales with camera height,
     so height x tape / projected separation is a camera-only height that uses neither the LiDAR nor
     the replay's translation.
"""

import argparse
import csv
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from scipy.optimize import minimize

sys.path.insert(0, str(Path(__file__).parent))
from evaluate_p1 import binned_camera, fit_rigid, load_poses, pixel_to_floor

INCH = 0.0254
SNAP_PX = 100          # a seed must lie this close to a detected blob
STEP_PX = 70           # allowed blob motion per frame index while tracking
MAX_MISSES = 4         # stop tracking after this many consecutive frame indices without the blob


def yellow_blobs(img):
    """Post-it candidates: yellower than the local floor, not orange (green >= 0.92 red), not darker."""
    img = img.astype(np.float32)
    b, g, r = img[..., 0], img[..., 1], img[..., 2]
    lum = img.mean(2)
    yel = (r + g) / 2 - b
    small = cv2.resize(np.dstack([lum, yel + 128, lum]), (164, 123), interpolation=cv2.INTER_AREA)
    bg = cv2.medianBlur(np.clip(small, 0, 255).astype(np.uint8), 9).astype(np.float32)
    bg = cv2.resize(bg, (img.shape[1], img.shape[0]), interpolation=cv2.INTER_LINEAR)
    m = (yel - (bg[..., 1] - 128) > 20) & (g > 0.92 * r) & (lum > 0.9 * bg[..., 0])
    m = cv2.morphologyEx(m.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    n, _, st, cen = cv2.connectedComponentsWithStats(m)
    out = []
    for i in range(1, n):
        a, w, h = st[i, 4], st[i, 2], st[i, 3]
        if 120 <= a <= 5000 and max(w, h) <= 2.2 * min(w, h) and a >= 0.5 * w * h:
            out.append((float(cen[i][0]), float(cen[i][1]), int(a)))
    return out


class Blobs:
    def __init__(self, recording):
        self.paths = {int(p.stem[6:]): p for p in sorted((recording / "camera").glob("frame_*.jpg"))}
        self.frames = sorted(self.paths)
        self.cache = {}

    def __call__(self, frame):
        if frame not in self.cache:
            self.cache[frame] = yellow_blobs(cv2.imread(str(self.paths[frame])))
        return self.cache[frame]


def track(blobs, frame, uv):
    """Follow one post-it forwards and backwards from a seed; returns {frame: (u, v, area)}."""
    near = lambda f, p, lim: min(((np.hypot(b[0] - p[0], b[1] - p[1]), b) for b in blobs(f)
                                  if np.hypot(b[0] - p[0], b[1] - p[1]) <= lim), default=(None, None))[1]
    seed = near(frame, uv, SNAP_PX)
    if seed is None:
        raise ValueError(f"no blob within {SNAP_PX} px of seed {uv} in frame {frame}")
    hits = {frame: seed}
    i0 = blobs.frames.index(frame)
    for direction in (1, -1):
        last_f, last = frame, seed
        i = i0 + direction
        while 0 <= i < len(blobs.frames):
            f = blobs.frames[i]
            gap = abs(f - last_f)
            if gap > MAX_MISSES:
                break
            b = near(f, last, STEP_PX * gap)
            if b is not None and 0.33 <= b[2] / last[2] <= 3:
                hits[f] = b
                last_f, last = f, b
            i += direction
    return hits


def tape_metres(text):
    """'6 ft 11.5 in' -> metres."""
    parts = text.replace("ft", " ft ").replace("in", " in ").split()
    feet = float(parts[parts.index("ft") - 1]) if "ft" in parts else 0.0
    inches = float(parts[parts.index("in") - 1]) if "in" in parts else 0.0
    return (12 * feet + inches) * INCH


def shape(lengths, turns_deg):
    """Truth anchors with post-it 1 at the origin and the first leg along +X; turns positive left."""
    pts, heading = [np.zeros(2)], 0.0
    for k, L in enumerate(lengths):
        if k:
            heading += np.radians(turns_deg[k - 1])
        pts.append(pts[-1] + L * np.array([np.cos(heading), np.sin(heading)]))
    return np.array(pts)


def heading_deg(a, b):
    return float(np.degrees(np.arctan2(b[1] - a[1], b[0] - a[0])))


def wrap(a):
    return (a + 180) % 360 - 180


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("replay", type=Path)
    ap.add_argument("--recording", type=Path, required=True)
    ap.add_argument("--calibration", type=Path, required=True)
    ap.add_argument("--seeds", type=Path, required=True, help="labels/p1_postit_seeds.csv")
    ap.add_argument("--tape", type=Path, required=True, help="raw/p1_tape_distances.csv")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    run_id = args.recording.name.split("_walk_")[-1]

    K, dist = binned_camera(json.loads(args.calibration.read_text()))
    poses = {p["frame"]: p for p in load_poses(args.replay)}
    tape_rows = [r for r in csv.DictReader(open(args.tape)) if r["run"] == run_id]
    tape = [tape_metres(r["distance"]) for r in sorted(tape_rows, key=lambda r: int(r["segment"]))]
    seeds = [r for r in csv.DictReader(open(args.seeds)) if r["run"] == run_id]
    names = sorted({r["postit"] for r in seeds})
    assert len(tape) == 3 and names == ["P1", "P2", "P3", "P4"], (tape, names)

    blobs = Blobs(args.recording)
    tracks = {k: {} for k in names}
    for r in seeds:
        tracks[r["postit"]].update(track(blobs, int(r["frame"]), (float(r["u"]), float(r["v"]))))

    # floor projections with each frame's own pose
    obs = []
    for k in names:
        for f, (u, v, a) in sorted(tracks[k].items()):
            pose = poses.get(f)
            if pose is None:
                continue
            xy = pixel_to_floor((u, v), pose, K, dist)
            # The 5-term distortion model does not invert reliably near the corners.
            back, _ = cv2.projectPoints((pose["R"] @ (np.r_[xy, 0.0] - pose["C"])).reshape(1, 3),
                                        np.zeros(3), np.zeros(3), K, dist)
            if np.hypot(*(back.reshape(2) - (u, v))) > 2.0:
                continue
            obs.append({"frame": f, "time_s": round(pose["t"], 3), "postit": k, "pixel_u": round(u, 1),
                        "pixel_v": round(v, 1), "blob_px": a, "local_x_m": float(xy[0]), "local_y_m": float(xy[1]),
                        "camera_z_m": pose["z"]})
    M = np.array([np.median([[o["local_x_m"], o["local_y_m"]] for o in obs if o["postit"] == k], 0) for k in names])

    # 1. segments and measured turns
    seg = [float(np.linalg.norm(M[i + 1] - M[i])) for i in range(3)]
    turns = [wrap(heading_deg(M[i + 1], M[i + 2]) - heading_deg(M[i], M[i + 1])) for i in range(2)]

    # 2. most favourable truth shape: fit the two turn angles and a rigid transform
    def cost(th):
        T = shape(tape, th)
        R, t = fit_rigid(M, T)
        return float(np.sum((M @ R.T + t - T) ** 2))
    fit = minimize(cost, np.array(turns), method="Nelder-Mead", options={"xatol": 1e-3, "fatol": 1e-10})
    T = shape(tape, fit.x)
    R, t = fit_rigid(M, T)
    resid = M @ R.T + t - T

    # 3. per-image checkpoints in that frame
    for o in obs:
        i = names.index(o["postit"])
        e = R @ np.array([o["local_x_m"], o["local_y_m"]]) + t - T[i]
        o["err_x_m"], o["err_y_m"] = float(e[0]), float(e[1])
    ex = np.array([o["err_x_m"] for o in obs])
    ey = np.array([o["err_y_m"] for o in obs])

    # Sensitivity: turns taken as the nearest multiple of 45 deg (right angles in the labs, the hallway
    # bend). With a full truth shape the run-1 leave-one-out test applies: each post-it is predicted by
    # the rigid transform fitted to the other three, and its detections are scored with that transform.
    turns45 = [45.0 * round(a / 45) for a in turns]
    T45 = shape(tape, turns45)
    loo45 = {}
    for i, k in enumerate(names):
        keep = [j for j in range(4) if j != i]
        Ri, ti = fit_rigid(M[keep], T45[keep])
        loo45[k] = (Ri, ti, Ri @ M[i] + ti - T45[i])
    for o in obs:
        i = names.index(o["postit"])
        Ri, ti, _ = loo45[o["postit"]]
        e = Ri @ np.array([o["local_x_m"], o["local_y_m"]]) + ti - T45[i]
        o["err45_x_m"], o["err45_y_m"] = float(e[0]), float(e[1])
    ex45 = np.array([o["err45_x_m"] for o in obs])
    ey45 = np.array([o["err45_y_m"] for o in obs])

    # 4. camera-only height from two neighbouring post-its in one frame
    by_frame = {}
    for o in obs:
        by_frame.setdefault(o["frame"], {})[o["postit"]] = o
    heights = []
    for f, d in sorted(by_frame.items()):
        for i in range(3):
            a, b = d.get(names[i]), d.get(names[i + 1])
            if a and b:
                sep = np.hypot(a["local_x_m"] - b["local_x_m"], a["local_y_m"] - b["local_y_m"])
                h = poses[f]["z"] * tape[i] / sep
                heights.append({"frame": f, "pair": f"{names[i]}-{names[i + 1]}", "camera_z_m": round(poses[f]["z"], 4),
                                "tape_height_m": round(float(h), 4), "z_error_m": round(poses[f]["z"] - float(h), 4)})
    zerr = np.array([h["z_error_m"] for h in heights])

    with open(args.out / "per_image_checkpoints.csv", "w", newline="") as fh:
        wr = csv.DictWriter(fh, fieldnames=list(obs[0].keys()))
        wr.writeheader()
        for o in obs:
            wr.writerow({k: round(v, 4) if isinstance(v, float) else v for k, v in o.items()})
    with open(args.out / "two_postit_heights.csv", "w", newline="") as fh:
        wr = csv.DictWriter(fh, fieldnames=["frame", "pair", "camera_z_m", "tape_height_m", "z_error_m"])
        wr.writeheader()
        wr.writerows(heights)

    pct = lambda a: [round(float(v), 3) for v in np.percentile(np.abs(a), [50, 95, 100])] if len(a) else None
    by_postit = {}
    for i, k in enumerate(names):
        P = np.array([[o["local_x_m"], o["local_y_m"]] for o in obs if o["postit"] == k])
        frames = [o["frame"] for o in obs if o["postit"] == k]
        by_postit[k] = {"images": len(P), "frames": [min(frames), max(frames)],
                        "spread_m_p50_p95": [round(float(v), 3) for v in np.percentile(np.linalg.norm(P - M[i], axis=1), [50, 95])]}
    z = np.array([p["z"] for p in poses.values()])
    result = {
        "run": run_id, "replay": str(args.replay), "images": len(blobs.frames), "images_with_pose": len(poses),
        "tape_m": [round(v, 4) for v in tape],
        "anchors_measured_local_m": {k: M[i].round(4).tolist() for i, k in enumerate(names)},
        "postit_tracks": by_postit,
        "segments": [{"from": names[i], "to": names[i + 1], "measured_m": round(seg[i], 3), "tape_m": round(tape[i], 3),
                      "error_m": round(seg[i] - tape[i], 3), "error_pct": round(100 * (seg[i] / tape[i] - 1), 1)}
                     for i in range(3)],
        "turns_measured_deg": {"P2": round(turns[0], 1), "P3": round(turns[1], 1)},
        "favourable_fit": {"turns_deg": {"P2": round(float(fit.x[0]), 1), "P3": round(float(fit.x[1]), 1)},
                           "truth_anchors_m": {k: T[i].round(3).tolist() for i, k in enumerate(names)},
                           "residual_xy_m": {k: resid[i].round(3).tolist() for i, k in enumerate(names)},
                           "rms_m": round(float(np.sqrt(np.mean(np.sum(resid ** 2, 1)))), 3)},
        "per_image_checkpoints": {
            "observations": len(obs), "images": len(by_frame),
            "pass_xy_fraction": round(float(np.mean((np.abs(ex) <= 1) & (np.abs(ey) <= 1))), 4),
            "abs_err_x_m_p50_p95_max": pct(ex), "abs_err_y_m_p50_p95_max": pct(ey)},
        "nearest_45_turns": {
            "turns_deg": {"P2": turns45[0], "P3": turns45[1]},
            "leave_one_out_error_xy_m": {k: v[2].round(3).tolist() for k, v in loo45.items()},
            "per_image_pass_xy_fraction": round(float(np.mean((np.abs(ex45) <= 1) & (np.abs(ey45) <= 1))), 4),
            "per_image_abs_err_x_m_p50_p95_max": pct(ex45), "per_image_abs_err_y_m_p50_p95_max": pct(ey45)},
        "z_check": {"camera_z_m_p05_p50_p95": np.percentile(z, [5, 50, 95]).round(3).tolist(),
                    "two_postit_frames": len(heights),
                    "tape_height_m_p50": round(float(np.median([h["tape_height_m"] for h in heights])), 3) if heights else None,
                    "abs_err_m_p50_p95_max": pct(zerr),
                    "pass_fraction": round(float(np.mean(np.abs(zerr) <= 0.2)), 4) if heights else None},
    }
    (args.out / "p1_run_results.json").write_text(json.dumps(result, indent=1))
    print(json.dumps({k: result[k] for k in ("run", "postit_tracks", "segments", "turns_measured_deg", "favourable_fit", "nearest_45_turns",
                                             "per_image_checkpoints", "z_check")}, indent=1))


if __name__ == "__main__":
    main()
