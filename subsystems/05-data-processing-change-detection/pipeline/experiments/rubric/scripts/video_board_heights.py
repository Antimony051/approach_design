"""Measure checkerboard heights above the floor in the rig setup video.

Scale references (from the operator):
  * the bottom edge of the leg cardboard is 11 cm above the floor;
  * the black ruler ticks on the leg cardboard are 1 inch apart;
  * both checkerboards (pole board and leg board) are 10 cm x 10 cm, 4 x 4 squares.

The leg board, ticks and cardboard edge lie in one plane (the shin), so heights in that plane
follow v = A - s_L * Y. The pole board is closer to the phone and has its own scale s_P from
its 10 cm size. With a level phone both planes meet at the camera height on the horizon row
v_h, so Y_pole = h_cam - (v_pole - v_h) / s_P with h_cam = (A - v_h) / s_L.
The horizon row is taken from the side table tops, which appear edge-on (v_h = 675 px).
"""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np

# Measured once on frame 1 (pixels in the upright 756 x 1344 frame).
CARDBOARD_EDGE_V = 1183.0      # bottom edge of the leg cardboard, 11 cm above the floor
TICK_SPACING_PX = 24.3         # median spacing of the 1-inch ticks on the leg cardboard
HORIZON_V = 675.0              # side-table tops seen edge-on
HORIZON_UNCERTAINTY_PX = 40.0


def squares(frame):
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (40, 50, 50), (90, 255, 255))
    n, _, st, cen = cv2.connectedComponentsWithStats(green)
    out = []
    for i in range(1, n):
        x, y, w, h, a = st[i]
        if 16 <= w <= 42 and 16 <= h <= 42 and 0.7 < w / h < 1.4 and a > 0.65 * w * h and y > 700:
            out.append((x, y, w, h, (w + h) / 2))
    return out


def board(sq):
    """Extent and scale of one 4 x 4 board from its green squares (they span all rows)."""
    if len(sq) < 3:
        return None
    top = min(s[1] for s in sq)
    bottom = max(s[1] + s[3] for s in sq)
    size = float(np.median([s[4] for s in sq]))
    return {"top_v": top, "bottom_v": bottom, "center_v": (top + bottom) / 2,
            "px_per_cm": size / 2.5, "squares": len(sq)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--step", type=int, default=3)
    args = ap.parse_args()

    s_ruler = TICK_SPACING_PX / 2.54
    cap = cv2.VideoCapture(str(args.video))
    fps = cap.get(cv2.CAP_PROP_FPS)
    rows, k = [], -1
    ref_leg = None
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        k += 1
        if k % args.step:
            continue
        if frame.shape[0] < frame.shape[1]:
            frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
        sq = squares(frame)
        if not sq:
            continue
        sizes = np.array([s[4] for s in sq])
        split = 27.5  # pole-board squares ~31 px, leg-board squares ~24 px
        pole = board([s for s in sq if s[4] >= split])
        leg = board([s for s in sq if s[4] < split])
        if pole is None or leg is None:
            continue
        if ref_leg is None:
            # Height of the leg-board center from the cardboard edge and ruler ticks on frame 1.
            ref_leg = 11.0 + (CARDBOARD_EDGE_V - leg["center_v"]) / s_ruler
        s_l = leg["px_per_cm"]
        A = leg["center_v"] + ref_leg * s_l                    # row of the floor in the leg plane
        h_cam = (A - HORIZON_V) / s_l
        y_pole = h_cam - (pole["center_v"] - HORIZON_V) / pole["px_per_cm"]
        dy_dvh = -1 / s_l + 1 / pole["px_per_cm"]
        rows.append({
            "frame": k, "time_s": round(k / fps, 3),
            "leg_center_cm": round(ref_leg, 2), "leg_px_per_cm": round(s_l, 3),
            "pole_center_cm": round(float(y_pole), 2), "pole_top_cm": round(float(y_pole) + 5, 2),
            "pole_px_per_cm": round(pole["px_per_cm"], 3), "phone_height_cm": round(float(h_cam), 1),
            "horizon_sensitivity_cm": round(abs(dy_dvh) * HORIZON_UNCERTAINTY_PX, 2),
            "naive_pole_center_cm": round(float((A - pole["center_v"]) / s_l), 2),
        })
    args.out.mkdir(parents=True, exist_ok=True)
    p = np.array([r["pole_center_cm"] for r in rows])
    summary = {
        "video": args.video.name, "frames_measured": len(rows), "ruler_px_per_cm": round(s_ruler, 3),
        "leg_board_center_cm": rows[0]["leg_center_cm"] if rows else None,
        "leg_board_top_cm": round(rows[0]["leg_center_cm"] + 5, 2) if rows else None,
        "pole_board_center_cm": {"mean": round(float(p.mean()), 2), "std": round(float(p.std()), 2),
                                 "min": round(float(p.min()), 2), "max": round(float(p.max()), 2)},
        "phone_height_cm_median": float(np.median([r["phone_height_cm"] for r in rows])),
        "horizon_row_px": HORIZON_V, "horizon_sensitivity_cm": max(r["horizon_sensitivity_cm"] for r in rows),
        "inputs": {"cardboard_edge_cm": 11.0, "cardboard_edge_row_px": CARDBOARD_EDGE_V,
                   "tick_spacing_in": 1.0, "tick_spacing_px": TICK_SPACING_PX, "board_size_cm": 10.0},
    }
    (args.out / "video_board_heights.json").write_text(json.dumps({"summary": summary, "frames": rows}, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
