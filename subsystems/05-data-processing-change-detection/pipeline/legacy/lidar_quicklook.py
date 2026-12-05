#!/usr/bin/env python3
"""Quick look at a recorded picoScan session: did it work, and what does it show?

Usage (on the Pi, needs numpy only):
    python3 lidar_quicklook.py <session_dir> [--speed 0.25]

Writes to <data>/derived/<session name>/ (the raw session is never modified):
  quicklook_report.txt  health summary: packet loss, CRC, frame rate, valid returns, ranges per 10 s, scan-to-scan change
  waterfall.png         time (down) x beam angle (across): one row per scan (50/s), colour = distance of the first echo
                        (blue = near, red = far, black = no return); white ticks on the left every 1 s (long every 10 s)
  cloud_assumed_<v>mps.ply   pseudo point cloud: the along-track position is ASSUMED = speed x time (no real pose is
                        recorded), so shape along the motion is only as good as that assumption. Open in CloudCompare/MeshLab.
Layout: Compact telegram version 4, 1 layer, 240 beams per packet, 3 echoes, 5 packets per scan (see the subsystem README).
"""
import argparse
import os
import struct
import sys
import zlib

import numpy as np

BEAM = np.dtype([("d0", "<u2"), ("r0", "<u2"), ("d1", "<u2"), ("r1", "<u2"),
                 ("d2", "<u2"), ("r2", "<u2"), ("prop", "u1"), ("az", "<u2")])
PKT = np.dtype([("magic", "<u4"), ("cmd", "<u4"), ("ctr", "<u8"), ("ts", "<u8"), ("ver", "<u4"), ("size", "<u4"),
                ("seg", "<u8"), ("frame", "<u8"), ("sender", "<u4"), ("nlines", "<u4"), ("nbeams", "<u4"),
                ("nechos", "<u4"), ("ts0", "<u8"), ("ts1", "<u8"), ("phi", "<f4"), ("th0", "<f4"), ("th1", "<f4"),
                ("scale", "<f4"), ("next", "<u4"), ("avail", "u1"), ("dce", "u1"), ("dcb", "u1"), ("res", "u1"),
                ("beams", BEAM, (240,)), ("crc", "<u4")])
REC = np.dtype([("t", "<u8"), ("n", "<u4"), ("p", PKT)])
assert PKT.itemsize == 3708 and REC.itemsize == 3720


def write_png(path, img):
    h, w, _ = img.shape
    raw = b"".join(b"\x00" + img[y].tobytes() for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


def jet(t):
    t = np.clip(t, 0, 1)
    r = np.clip(1.5 - np.abs(4 * t - 3), 0, 1)
    g = np.clip(1.5 - np.abs(4 * t - 2), 0, 1)
    b = np.clip(1.5 - np.abs(4 * t - 1), 0, 1)
    return (np.stack([r, g, b], axis=-1) * 255).astype(np.uint8)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--speed", type=float, default=0.25, help="assumed along-track speed in m/s for the pseudo cloud")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    sess = os.path.abspath(a.session.rstrip("/\\"))
    name = os.path.basename(sess)
    out = a.out or os.path.join(os.path.dirname(os.path.dirname(sess)), "derived", name)
    os.makedirs(out, exist_ok=True)
    rawp = os.path.join(sess, "raw.bin")
    size = os.path.getsize(rawp)
    n = size // REC.itemsize
    L = []
    w = L.append
    w(f"session: {name}")
    if n == 0:
        sys.exit("raw.bin has no complete records")
    recs = np.memmap(rawp, dtype=REC, mode="r", shape=(n,))
    if size % REC.itemsize or not np.all(recs["n"] == 3708):
        w("WARNING: raw.bin does not consist only of 3,708-byte packets; use lidar_decode.py for this session.")
    P = recs["p"]
    t_pi = recs["t"].astype(np.float64) / 1e9
    w(f"packets: {n}   recorded span (Pi clock): {t_pi[-1] - t_pi[0]:.3f} s   file: {size / 1e6:.1f} MB")

    # --- integrity
    ok_hdr = (P["magic"] == 0x02020202) & (P["ver"] == 4) & (P["nbeams"] == 240) & (P["nechos"] == 3) & (P["nlines"] == 1)
    crc_bad = 0
    for i in range(n):
        if (zlib.crc32(P[i].tobytes()[:-4]) & 0xFFFFFFFF) != int(P["crc"][i]):
            crc_bad += 1
    ctr = P["ctr"].astype(np.int64)
    steps = np.diff(ctr)
    lost = int(np.sum(steps[steps > 1] - 1))
    w(f"header/format as expected: {int(ok_hdr.sum())}/{n} packets   CRC32 failures: {crc_bad}")
    w(f"telegram counter: {lost} packets missing, {int(np.sum(steps < 1))} out-of-order/duplicate"
      + ("" if lost == 0 and not np.any(steps < 1) else f"   (first gap at packet index {int(np.argmax(steps != 1))})"))
    gap_ms = np.diff(t_pi) * 1000
    w(f"Pi arrival gap per packet: mean {gap_ms.mean():.2f} ms, 95th pct {np.percentile(gap_ms, 95):.2f} ms, max {gap_ms.max():.2f} ms")
    ts = P["ts"].astype(np.float64)
    first_ts = int(P["ts"][0])
    if first_ts > 1e15:
        import datetime
        w(f"sensor timestamp: UTC-based; first = {datetime.datetime.utcfromtimestamp(first_ts / 1e6).isoformat()} UTC")
        off = ts / 1000.0 - t_pi * 1000.0
        w(f"sensor minus Pi receive time: median {np.median(off):.2f} ms, 5th-95th pct {np.percentile(off, 5):.2f} .. {np.percentile(off, 95):.2f} ms "
          "(NTP offset + transit/OS delay; not an accuracy figure)")
    else:
        w(f"sensor timestamp: relative to sensor boot (first = {first_ts} us), not UTC (session recorded before NTP was set up)")
    w(f"sensor clock span {(ts[-1] - ts[0]) / 1e6:.4f} s vs Pi span {t_pi[-1] - t_pi[0]:.4f} s")

    # --- assemble complete scans (5 packets each)
    frame, seg = P["frame"], P["seg"]
    order = np.lexsort((seg, frame))
    fs = frame[order]
    uniq, start, cnt = np.unique(fs, return_index=True, return_counts=True)
    full = cnt == 5
    idx = order[start[full][:, None] + np.arange(5)[None, :]]
    nf = idx.shape[0]
    w(f"scans: {len(uniq)} seen, {nf} complete (5 of 5 packets); incomplete ones are normally just the first/last of a recording")
    if nf < 10:
        w("too few complete scans for a picture")
        open(os.path.join(out, "quicklook_report.txt"), "w").write("\n".join(L) + "\n")
        print("\n".join(L))
        return
    tt = (P["ts"][idx[:, 0]].astype(np.float64) - float(P["ts"][idx[0, 0]])) / 1e6
    w(f"scan rate: {1.0 / np.median(np.diff(tt)):.2f} Hz median over {tt[-1]:.1f} s")
    scale = float(P["scale"][0])
    B = P["beams"]
    d0 = (B["d0"][idx].reshape(nf, 1200).astype(np.float32)) * scale / 1000.0
    az = (B["az"][idx].reshape(nf, 1200).astype(np.float32) - 16384.0) / 5215.0
    azm = np.median(az, axis=0)
    fov = np.degrees(azm) <= 138.05
    nb = int(fov.sum())
    R = d0[:, fov]
    AZ = az[:, fov]
    valid = R > 0
    w(f"beams per scan inside the 276 deg field: {nb}; valid first-echo returns: {100.0 * valid.mean():.1f}% of them")
    if valid.any():
        v = R[valid]
        w(f"range (first echo), m: min {v.min():.3f}, 5th pct {np.percentile(v, 5):.3f}, median {np.median(v):.3f}, 95th pct {np.percentile(v, 95):.3f}, max {v.max():.3f}")

    # --- per 10 s blocks
    w("")
    w("per 10 s block:  start s | scans | valid % | median range m | 5-95th pct m | change between scans 0.1 s apart (cm, valid pairs)")
    for b0 in np.arange(0, tt[-1] + 1e-9, 10.0):
        m = (tt >= b0) & (tt < b0 + 10.0)
        if m.sum() < 5:
            continue
        Rb, Vb = R[m], valid[m]
        vals = Rb[Vb]
        chg = ""
        if Rb.shape[0] > 6:
            both = Vb[:-5] & Vb[5:]
            chg = f"{100.0 * np.abs(Rb[5:] - Rb[:-5])[both].mean():.2f}" if both.any() else "-"
        w(f"                {b0:7.0f} | {int(m.sum()):5d} | {100.0 * Vb.mean():6.1f} | "
          f"{(np.median(vals) if vals.size else float('nan')):13.3f} | "
          f"{(np.percentile(vals, 5) if vals.size else float('nan')):.3f}-{(np.percentile(vals, 95) if vals.size else float('nan')):.3f} | {chg}")
    w("(A flat, featureless surface shows little change between scans even while the sensor moves; a value near the noise level while you move over a varied scene would be suspicious.)")

    # --- waterfall image
    top = 1500
    stride = max(1, int(np.ceil(nf / top)))
    rows = np.arange(0, nf, stride)
    far = float(np.percentile(R[valid], 95)) if valid.any() else 1.0
    far = max(0.5, np.ceil(far * 2) / 2)
    img = np.zeros((len(rows), nb, 3), dtype=np.uint8)
    sub = R[rows]
    sv = valid[rows]
    col = jet(sub / far)
    img[sv] = col[sv]
    margin = 14
    full_img = np.zeros((len(rows), nb + margin, 3), dtype=np.uint8)
    full_img[:, margin:] = img
    for k, r in enumerate(rows):
        s = tt[r]
        for sec in range(int(tt[-1]) + 1):
            if abs(s - sec) < 0.5 * stride / 50.0 + 1e-9 and (sec == int(round(s))):
                full_img[k, 0:(14 if sec % 10 == 0 else 6)] = 255
    bar = np.zeros((24, nb + margin, 3), dtype=np.uint8)
    bar[:, margin:] = jet(np.linspace(0, 1, nb))[None, :, :]
    write_png(os.path.join(out, "waterfall.png"), np.vstack([full_img, bar]))
    w("")
    w(f"waterfall.png: {len(rows)} rows (every {stride} scan(s)), {nb} columns left to right = beam angle {np.degrees(azm[fov][0]):.0f} to {np.degrees(azm[fov][-1]):.0f} deg; "
      f"colour bar at the bottom runs 0 m (blue) to {far:g} m (red); black = no return")

    # --- pseudo cloud
    keep_stride = max(1, int(np.ceil(nf * nb / 1.5e6)))
    fr = np.arange(0, nf, keep_stride)
    Rk, Vk, Ak = R[fr], valid[fr], AZ[fr]
    along = (a.speed * tt[fr])[:, None] * np.ones((1, nb), dtype=np.float32)
    X = along[Vk]
    U = (Rk * np.cos(Ak))[Vk]
    V = (Rk * np.sin(Ak))[Vk]
    pts = np.column_stack([X, U, V]).astype("<f4")
    ply = os.path.join(out, f"cloud_assumed_{a.speed:g}mps.ply")
    with open(ply, "wb") as f:
        f.write(("ply\nformat binary_little_endian 1.0\ncomment along-track x = ASSUMED speed %g m/s * time; y,z = scan plane (r cos az, r sin az)\n"
                 "element vertex %d\nproperty float x\nproperty float y\nproperty float z\nend_header\n" % (a.speed, len(pts))).encode())
        f.write(pts.tobytes())
    w(f"{os.path.basename(ply)}: {len(pts)} points (every {keep_stride} scan(s)); x = assumed {a.speed:g} m/s x time, y/z = scan plane")
    w("")
    w("Not tested here: distance accuracy, true position/orientation, camera, timing accuracy against a reference. This only shows the data is complete and plausible.")

    txt = "\n".join(L) + "\n"
    open(os.path.join(out, "quicklook_report.txt"), "w").write(txt)
    print(txt)
    print("outputs in", out)


if __name__ == "__main__":
    main()
