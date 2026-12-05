"""Detect small raised targets (boxes) in a PaveWatch replay from per-sweep LiDAR relief.

Each picoScan sweep is a line across the floor. A robust quadratic floor fit per sweep removes
range/angle bias and the pose drift between passes, so a box shows up as a short step of
height h above its own sweep's floor. Candidate returns are accumulated on a 1 cm grid,
connected into blobs, and measured.

Outputs (in --out):
  detections.json   one record per blob with centroid, size, height, first-contact time
  relief_grid.npz   per-cell median sweep relief, hit counts, and the candidate mask
"""

import argparse
import csv
import json
from pathlib import Path

import numpy as np
from scipy import ndimage as ndi

CROSS_LIMIT_M = 1.4        # use the near part of each sweep (beam incidence < ~34 deg)
GRID_M = 0.01
LOCAL_MIN_M = 0.010        # 10 mm above the local floor; the smallest target is 17 mm
BACKGROUND_CELLS = 21      # local-floor window on the 2 cm grid (42 cm)
RELIEF_MAX_M = 0.17        # rubric upper bound 150 mm plus margin
SWEEP_WINDOW_BEAMS = 51    # along-sweep local floor window
MAX_YAW_RATE_DEG_S = 1000.0  # turn filter disabled; the along-sweep baseline handles turn bias


def _quad(c, coef):
    return coef[0] + coef[1] * c + coef[2] * c ** 2


def sweep_floor_relief(cross, z, sweep):
    """Return z minus a robust per-sweep quadratic floor fit z = a + b*c + c2*c^2.

    The fit starts from the lower envelope (25th percentile in 10 cm bins of the cross-track
    coordinate) so furniture, boxes and walls in the sweep cannot pull it up, then refines on
    the individual returns that lie within a few millimetres of that floor.
    """
    relief = np.full(z.shape, np.nan, np.float32)
    order = np.argsort(sweep, kind="stable")
    bounds = np.flatnonzero(np.diff(sweep[order])) + 1
    for idx in np.split(order, bounds):
        if idx.size < 40:
            continue
        c, h = cross[idx].astype(float), z[idx].astype(float)
        b = np.floor(c / 0.1).astype(int)
        bins = np.unique(b)
        bc, bz = [], []
        for k in bins:
            m = b == k
            if m.sum() >= 5:
                bc.append(c[m].mean())
                bz.append(np.percentile(h[m], 25))
        if len(bc) < 6:
            continue
        bc, bz = np.array(bc), np.array(bz)
        w = np.ones(len(bc))
        for _ in range(6):  # Tukey IRLS on the envelope
            A = np.stack([np.ones(len(bc)), bc, bc ** 2], 1) * w[:, None]
            coef, *_ = np.linalg.lstsq(A, bz * w, rcond=None)
            r = bz - _quad(bc, coef)
            s = max(1.4826 * np.median(np.abs(r)), 0.002)
            u = r / (4.685 * s)
            w = np.where(np.abs(u) < 1, (1 - u ** 2) ** 2, 0.0)
        for _ in range(3):  # refine on returns near the floor
            r = h - _quad(c, coef)
            keep = (r > -0.015) & (r < 0.006)
            if keep.sum() < 30:
                break
            A = np.stack([np.ones(keep.sum()), c[keep], c[keep] ** 2], 1)
            coef, *_ = np.linalg.lstsq(A, h[keep], rcond=None)
        r = h - _quad(c, coef)
        # Remove residual floor bias that varies slowly along the sweep (pose error, beams
        # skimming furniture): subtract a running lower envelope over ~50 beams (40-75 cm).
        # A box at most 21 cm long fills under half the window and survives.
        o = np.argsort(c)
        base = ndi.percentile_filter(r[o], 25, size=SWEEP_WINDOW_BEAMS, mode="nearest")
        r[o] -= base
        relief[idx] = r
    return relief


def yaw_rate_at(replay, times):
    """Camera yaw rate (deg/s) about local Z, smoothed over ~0.5 s, interpolated at `times`."""
    rows = list(csv.DictReader(open(replay / "trajectory.csv")))
    t = np.array([float(r["camera_elapsed_s"]) for r in rows])
    w, x, y, z = (np.array([float(r[f"q_camera_from_local_{k}"]) for r in rows]) for k in "wxyz")
    # first column of local_from_camera = camera x axis in local coordinates
    ax = 1 - 2 * (y ** 2 + z ** 2)
    ay = 2 * (x * y - w * z)
    yaw = np.unwrap(np.arctan2(ay, ax))
    k = max(1, int(round(0.5 / np.median(np.diff(t)))))
    yaw_s = np.convolve(np.pad(yaw, k, mode="edge"), np.ones(2 * k + 1) / (2 * k + 1), "valid")
    rate = np.degrees(np.gradient(yaw_s, t))
    return np.interp(times, t, rate)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("replay", type=Path, help="Replay folder with returns.npz")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    d = np.load(args.replay / "returns.npz")
    P = d["points_xyz_m"]
    sweep = d["sweep_index"]
    cross = d["sensor_cross_m"]
    t = d["acquisition_time_s"]
    down = d["sensor_down_m"]

    # The replay's foreground_risk flag is a fixed operator mask in the sensor frame and also
    # covers box tops at that cross-track position, so it is not used. Returns more than
    # ~0.4 m above the floor (operator hands, pole) are dropped by range below the sensor.
    turning = np.abs(yaw_rate_at(args.replay, t)) > MAX_YAW_RATE_DEG_S
    print(f"Excluded {turning.mean():.1%} of returns acquired during turns above {MAX_YAW_RATE_DEG_S:.0f} deg/s")
    near = (np.abs(cross) < CROSS_LIMIT_M) & (down > np.percentile(down, 50) - 0.4) & ~turning
    P, sweep, cross, t = P[near], sweep[near], cross[near], t[near]
    relief = sweep_floor_relief(cross, P[:, 2], sweep)
    ok = np.isfinite(relief)

    x0, y0 = np.floor(P[:, 0].min() * 10) / 10, np.floor(P[:, 1].min() * 10) / 10
    ix = ((P[:, 0] - x0) / GRID_M).astype(int)
    iy = ((P[:, 1] - y0) / GRID_M).astype(int)
    W, H = ix.max() + 1, iy.max() + 1
    cell = iy * W + ix

    # per-cell median sweep relief
    med = np.full(W * H, np.nan, np.float32)
    o = np.lexsort((relief[ok], cell[ok]))
    cs, rs = cell[ok][o], relief[ok][o]
    u, s, n = np.unique(cs, return_index=True, return_counts=True)
    med[u] = rs[s + n // 2]
    med = med.reshape(H, W)

    # Residual floor bias left after the sweep fit (floorboards, pass-to-pass pose error) varies
    # by 1-2 cm over tens of cm. Estimate it as the 30th percentile of the cell medians in a
    # ~42 cm window (computed on a 2 cm grid). A 21 cm box covers well under 30% of the window.
    filled = np.where(np.isfinite(med), med, np.nanmedian(med))
    Hc, Wc = (H + 1) // 2, (W + 1) // 2
    pad = np.pad(filled, ((0, Hc * 2 - H), (0, Wc * 2 - W)), mode="edge")
    coarse = np.median(pad.reshape(Hc, 2, Wc, 2), axis=(1, 3))
    bg = ndi.percentile_filter(coarse, 30, size=BACKGROUND_CELLS)
    bg = np.repeat(np.repeat(bg, 2, 0), 2, 1)[:H, :W]
    local = med - bg
    rel = relief - bg.ravel()[cell]

    cand = ok & (rel > LOCAL_MIN_M) & (rel < RELIEF_MAX_M)
    hits = np.bincount(cell[ok], minlength=W * H).reshape(H, W)
    chits = np.bincount(cell[cand], minlength=W * H).reshape(H, W)

    # A cell is raised when its median relief stands above the local floor and most sweeps agree.
    raised = (local > LOCAL_MIN_M) & (local < RELIEF_MAX_M) & (chits >= 2) & (chits >= 0.5 * hits)
    raised = ndi.binary_closing(raised, np.ones((3, 3)))
    raised = ndi.binary_opening(raised, np.ones((2, 2)))
    lab, nlab = ndi.label(raised, np.ones((3, 3)))

    point_lab = lab.ravel()[cell]
    dets = []
    for k in range(1, nlab + 1):
        cells = np.argwhere(lab == k)
        if len(cells) < 6:  # under 6 cm^2
            continue
        sel = (point_lab == k) & ok
        top = sel & cand
        if top.sum() < 10:
            continue
        rv = rel[top]
        # top surface: returns in the upper part of the blob's relief distribution
        hi = rv >= 0.6 * np.percentile(rv, 90)
        height = float(np.median(rv[hi]))
        xy = P[top][hi][:, :2]
        cen = xy.mean(0)
        # oriented extent from cell footprint
        pts = (cells[:, ::-1] + 0.5) * GRID_M + [x0, y0]
        cc = pts - pts.mean(0)
        evals, evecs = np.linalg.eigh(np.cov(cc.T))
        proj = cc @ evecs
        ext = proj.max(0) - proj.min(0) + GRID_M
        nsweeps = len(np.unique(sweep[top]))
        dets.append({
            "blob": k,
            "centroid_xy_m": [round(float(cen[0]), 4), round(float(cen[1]), 4)],
            "height_m": round(height, 4),
            "height_p90_m": round(float(np.percentile(rv, 90)), 4),
            "extent_long_m": round(float(ext.max()), 3),
            "extent_short_m": round(float(ext.min()), 3),
            "area_m2": round(len(cells) * GRID_M ** 2, 5),
            "returns_on_top": int(hi.sum()),
            "sweeps": int(nsweeps),
            "first_contact_s": round(float(t[top].min()), 3),
            "orientation_deg": round(float(np.degrees(np.arctan2(evecs[1, -1], evecs[0, -1]))), 1),
        })

    np.savez_compressed(args.out / "relief_grid.npz", median_relief_m=med, local_relief_m=local, hits=hits,
                        candidate_hits=chits, raised=raised, labels=lab, x0_m=x0, y0_m=y0, grid_m=GRID_M)
    (args.out / "detections.json").write_text(json.dumps({
        "replay": str(args.replay),
        "parameters": {"cross_limit_m": CROSS_LIMIT_M, "grid_m": GRID_M, "local_min_m": LOCAL_MIN_M,
                       "background_window_m": BACKGROUND_CELLS * 2 * GRID_M,
                       "relief_max_m": RELIEF_MAX_M,
                       "max_yaw_rate_deg_s": MAX_YAW_RATE_DEG_S,
                       "sweep_window_beams": SWEEP_WINDOW_BEAMS},
        "blobs": dets,
    }, indent=1))
    print(f"{len(dets)} raised blobs written to {args.out / 'detections.json'}")


if __name__ == "__main__":
    main()
