"""Reference centroids and footprints of the boxes, the ruler stick and post-its 2-4 in the camera
orthomosaic.

The seed positions below were read by eye from the mosaic preview (about +-5 cm). Around each seed the
object is segmented automatically: cardboard is >35% brighter than the local floor, post-its are >60%
brighter and yellow (red > 1.3 x blue). The component nearest the seed (weighted by size) gives the
centroid and a PCA footprint. Post-it 1 is not visible (it stayed under the operator's feet).
"""

import argparse
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage as ndi

SEEDS = {"A": (0.328, 0.84), "B": (0.776, 0.744), "C": (2.39, 1.352), "D": (3.32, 1.096), "E": (1.816, 0.504),
         "F": (1.56, 0.152), "G": (2.328, 0.104), "H": (3.048, 0.184), "I": (0.584, -0.2), "J": (3.976, -0.408),
         "stick": (0.9, 0.012), "P2": (2.008, 1.144), "P3": (3.032, -0.488), "P4": (4.264, 0.232)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("replay", type=Path)
    ap.add_argument("--out", type=Path, required=True, help="output JSON")
    ap.add_argument("--review", type=Path, help="optional contact sheet of the segmentations")
    args = ap.parse_args()
    im = np.asarray(Image.open(args.replay / "orthomosaic-preview.png").convert("RGBA")).astype(float)
    rgb, al = im[..., :3], im[..., 3]
    pgw = [float(v) for v in (args.replay / "orthomosaic.pgw").read_text().split()]
    px, x0, y0 = pgw[0], pgw[4] - pgw[0] / 2, pgw[5] - pgw[3] / 2
    out, tiles = {}, []
    for k, (x, y) in SEEDS.items():
        u, v = int((x - x0) / px), int((y0 - y) / px)
        r = 130 if k == "stick" else 70
        win, a = rgb[v - r:v + r, u - r:u + r], al[v - r:v + r, u - r:u + r]
        lum = win.mean(2)
        bg = np.median(lum[a > 0])
        m = (lum > bg * 1.6) & (win[..., 0] > win[..., 2] * 1.3) if k.startswith("P") else (lum > bg * 1.35)
        m &= a > 0
        m = ndi.binary_closing(ndi.binary_opening(m, np.ones((3, 3))), np.ones((5, 5)))
        lab, n = ndi.label(m)
        best = None
        for i in range(1, n + 1):
            yy, xx = np.nonzero(lab == i)
            if len(yy) < 30:
                continue
            score = len(yy) / (1 + np.hypot(yy.mean() - r, xx.mean() - r) / 10)
            if best is None or score > best[0]:
                best = (score, i)
        if best is None:
            continue
        yy, xx = np.nonzero(lab == best[1])
        X, Y = x0 + (u - r + xx.mean() + .5) * px, y0 - (v - r + yy.mean() + .5) * px
        c = np.stack([xx, yy], 1) * px
        c = c - c.mean(0)
        _, evec = np.linalg.eigh(np.cov(c.T))
        pr = c @ evec
        ext = pr.max(0) - pr.min(0)
        out[k] = {"xy": [round(float(X), 4), round(float(Y), 4)],
                  "extent_m": [round(float(ext.max()), 3), round(float(ext.min()), 3)], "pixels": int(len(yy))}
        if args.review:
            t = Image.fromarray((np.clip(win / np.percentile(win, 99.5), 0, 1) * 255).astype(np.uint8))
            d = ImageDraw.Draw(t)
            edge = (lab == best[1]) & ~ndi.binary_erosion(lab == best[1])
            for a_, b_ in zip(*np.nonzero(edge)):
                d.point((b_, a_), fill=(0, 255, 0))
            d.text((3, 3), k, fill=(255, 255, 0))
            tiles.append(t.resize((260, 260)))
    args.out.write_text(json.dumps(out, indent=1))
    if args.review:
        W = Image.new("RGB", (260 * 7, 260 * 2))
        for i, t in enumerate(tiles):
            W.paste(t, ((i % 7) * 260, (i // 7) * 260))
        W.save(args.review, quality=88)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
