"""P3 depression/pothole cue: compact LiDAR depressions in a replay, and which frames see them.

Heights are binned on a 2 cm grid (median per cell). The local surface is a 2.1 m median of the
10 cm medians, so kerbs and grade changes stay in the background. Cells more than 12 mm below it form
candidate blobs. A blob is a pothole when it is deep, wide, compact and sits in a flat, well-covered
ring of pavement (kerb drops, gutters and planting beds fail the ring test).
"""
import argparse, csv, json, warnings
from pathlib import Path
import numpy as np, cv2
from scipy import ndimage

warnings.simplefilter("ignore", RuntimeWarning)
GRID_M = 0.02
COARSE = 5                  # 10 cm background cells
BACKGROUND_CELLS = 21       # 2.1 m median window
BELOW_MM = 12.0
RULE = dict(depth_mm=60.0, width_m=0.30, elong_max=2.5, ring_spread_mm=35.0, ring_cover=0.70, area_max_m2=4.0)
CROSS_LIMIT_M = 1.6
OPERATOR = [[.425, 0], [.567, 0], [.570, .122], [.636, .190], [.675, .285], [.683, .480],
            [.654, .563], [.611, .655], [.570, .750], [.563, .805], [.530, .839],
            [.425, .848], [.397, .785], [.373, .718], [.330, .649], [.270, .587],
            [.269, .394], [.297, .337], [.331, .258], [.361, .162], [.421, .084]]
IMG_W, IMG_H = 1640, 1232
VISIBLE_SHARE = 0.25        # share of the pothole disc that must be in the unobstructed image area


def relief_grid(returns):
    z = np.load(returns)
    keep = z["surface_candidate"] & (np.abs(z["sensor_cross_m"]) < CROSS_LIMIT_M)
    p = z["points_xyz_m"][keep].astype(np.float64)
    x0, y1 = p[:, 0].min(), p[:, 1].max()
    ix = ((p[:, 0] - x0) / GRID_M).astype(int); iy = ((y1 - p[:, 1]) / GRID_M).astype(int)
    h, w = iy.max() + 1, ix.max() + 1
    key = iy * w + ix
    order = np.lexsort((p[:, 2], key))
    u, s, c = np.unique(key[order], return_index=True, return_counts=True)
    Z = np.full(h * w, np.nan); Z[u] = p[order, 2][s + c // 2]; Z = Z.reshape(h, w)
    hc, wc = -(-h // COARSE), -(-w // COARSE)
    Zp = np.full((hc * COARSE, wc * COARSE), np.nan); Zp[:h, :w] = Z
    Zc = np.nanmedian(Zp.reshape(hc, COARSE, wc, COARSE).transpose(0, 2, 1, 3).reshape(hc, wc, -1), axis=2)
    idx = ndimage.distance_transform_edt(~np.isfinite(Zc), return_distances=False, return_indices=True)
    B = ndimage.median_filter(Zc[tuple(idx)], size=BACKGROUND_CELLS)
    R = (Z - np.kron(B, np.ones((COARSE, COARSE)))[:h, :w]) * 1000
    return R, x0, y1


def depressions(R, x0, y1):
    valid = np.isfinite(R)
    dep = ndimage.binary_closing(ndimage.binary_opening((R < -BELOW_MM) & valid), iterations=2)
    lab, _ = ndimage.label(dep)
    out = []
    for i, sl in enumerate(ndimage.find_objects(lab), 1):
        pad = 20
        sl = (slice(max(sl[0].start - pad, 0), sl[0].stop + pad), slice(max(sl[1].start - pad, 0), sl[1].stop + pad))
        m = lab[sl] == i
        area = m.sum() * GRID_M ** 2
        if area < 0.03:
            continue
        ring_all = ndimage.binary_dilation(m, iterations=15) & ~ndimage.binary_dilation(m, iterations=4)
        ring = ring_all & valid[sl]
        if ring.sum() < 20:
            continue
        rv = R[sl][ring]
        inside = R[sl][m & valid[sl]]
        yy, xx = np.nonzero(m)
        ev = np.sqrt(np.maximum(np.linalg.eigvalsh(np.cov(np.c_[xx, yy].T)), 1e-9))
        b = dict(x_m=float(x0 + (sl[1].start + xx.mean() + .5) * GRID_M),
                 y_m=float(y1 - (sl[0].start + yy.mean() + .5) * GRID_M),
                 area_m2=float(area),
                 depth_mm=float(np.median(rv) - np.percentile(inside, 5)),
                 width_m=float(2 * ndimage.distance_transform_edt(m).max() * GRID_M),
                 elong=float(ev[1] / ev[0]),
                 ring_spread_mm=float(np.percentile(rv, 90) - np.percentile(rv, 10)),
                 ring_cover=float(ring.sum() / ring_all.sum()))
        b["pothole"] = bool(b["depth_mm"] >= RULE["depth_mm"] and b["width_m"] >= RULE["width_m"]
                            and b["elong"] <= RULE["elong_max"] and b["ring_spread_mm"] <= RULE["ring_spread_mm"]
                            and b["ring_cover"] >= RULE["ring_cover"] and b["area_m2"] <= RULE["area_max_m2"])
        out.append({k: (round(v, 4) if isinstance(v, float) else v) for k, v in b.items()})
    return out


def quat_to_matrix(w, x, y, z):
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
                     [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
                     [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)]])


def frame_visibility(replay, calibration, blobs):
    """Frames whose unobstructed image area shows at least VISIBLE_SHARE of a pothole's disc."""
    cal = json.loads(Path(calibration).read_text())
    K = np.array(cal["camera_intrinsics"]["camera_matrix_px"], float)
    Kb = K.copy(); Kb[:2] /= 2
    Kb[0, 2] = (K[0, 2] + .5) / 2 - .5; Kb[1, 2] = (K[1, 2] + .5) / 2 - .5
    dist = np.array(cal["camera_intrinsics"]["distortion_k1_k2_p1_p2_k3"], float)
    mask = np.full((IMG_H, IMG_W), 255, np.uint8)
    cv2.fillPoly(mask, [np.rint(np.asarray(OPERATOR) * [IMG_W, IMG_H]).astype(np.int32)], 0)
    pts = [b for b in blobs if b["pothole"]]
    seen = {}
    for r in csv.DictReader(open(Path(replay) / "trajectory.csv")):
        R = quat_to_matrix(*(float(r[f"q_camera_from_local_{k}"]) for k in "wxyz"))
        C = np.array([float(r["x_m"]), float(r["y_m"]), float(r["z_m"])])
        hits = []
        for j, b in enumerate(pts):
            radius = np.sqrt(b["area_m2"] / np.pi)
            g = np.linspace(-1, 1, 7)
            dx, dy = [a.ravel() for a in np.meshgrid(g, g)]
            disc = np.hypot(dx, dy) <= 1
            P = np.c_[b["x_m"] + radius * dx[disc], b["y_m"] + radius * dy[disc], np.zeros(disc.sum())]
            q = (R @ (P - C).T).T
            front = q[:, 2] > 0
            if not front.any():
                continue
            uv = cv2.projectPoints(q[front], np.zeros(3), np.zeros(3), Kb, dist)[0].reshape(-1, 2)
            inside = (uv[:, 0] >= 0) & (uv[:, 0] < IMG_W) & (uv[:, 1] >= 0) & (uv[:, 1] < IMG_H)
            ok = np.zeros(len(uv), bool)
            ok[inside] = mask[uv[inside, 1].astype(int), uv[inside, 0].astype(int)] > 0
            share = ok.sum() / len(P)
            if share >= VISIBLE_SHARE:
                c = uv[ok].mean(0)
                hits.append(dict(blob=j, share=round(float(share), 2), u=round(float(c[0]), 1), v=round(float(c[1]), 1)))
        seen[int(r["frame_index"])] = hits
    return pts, seen


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("replay", type=Path)
    ap.add_argument("--calibration", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    R, x0, y1 = relief_grid(a.replay / "returns.npz")
    blobs = depressions(R, x0, y1)
    pts, seen = frame_visibility(a.replay, a.calibration, blobs)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(dict(rule=RULE, grid_m=GRID_M, potholes=pts,
                                     candidates=sorted(blobs, key=lambda b: -b["depth_mm"] * b["area_m2"]),
                                     posed_frames=sorted(seen), frames_with_pothole={str(k): v for k, v in seen.items() if v}),
                                indent=1))
    print(a.replay.parent.name, "candidates", len(blobs), "potholes", len(pts),
          [(round(b["x_m"], 2), round(b["y_m"], 2), round(b["depth_mm"])) for b in pts],
          "frames seeing one", sum(1 for v in seen.values() if v))


if __name__ == "__main__":
    main()
