#!/usr/bin/env python3
"""Decode picoScan Compact format (telegram version 4) from a lidar_record.py session.

Layout ported from SICK's open-source sick_scan_xd compact_parser.cpp (header 32 B, module
metadata, then per beam: for each echo <u16 dist><u16 rssi>, then <u8 property><u16 azimuth>).
Usage: python3 lidar_decode.py [session_dir]   (default: newest in /home/pavewatch/data/sessions)
Writes <session>/decoded_report.txt and <session>/frame_<n>.csv (one full scan, x/y in metres).
"""
import glob
import math
import os
import statistics
import struct
import sys
import zlib
from collections import Counter

sess = sys.argv[1] if len(sys.argv) > 1 else sorted(glob.glob("/home/pavewatch/data/sessions/*"))[-1]
raw = open(os.path.join(sess, "raw.bin"), "rb").read()

pk, i = [], 0
while i < len(raw):
    t, n = struct.unpack_from("<QI", raw, i)
    i += 12
    pk.append((t, raw[i:i + n]))
    i += n


def parse(p):
    magic, cmd, tele_ctr, ts_tx, ver, size0 = struct.unpack_from("<IIQQII", p, 0)
    o = 32
    seg_ctr, frame, sender, nlines, nbeams, nechos = struct.unpack_from("<QQIIII", p, o)
    o += 32
    ts_start = struct.unpack_from("<%dQ" % nlines, p, o); o += 8 * nlines
    ts_stop = struct.unpack_from("<%dQ" % nlines, p, o); o += 8 * nlines
    phi = struct.unpack_from("<%df" % nlines, p, o); o += 4 * nlines
    th0 = struct.unpack_from("<%df" % nlines, p, o); o += 4 * nlines
    th1 = struct.unpack_from("<%df" % nlines, p, o); o += 4 * nlines
    scale, nextsz = struct.unpack_from("<fI", p, o); o += 8
    avail, dce, dcb, _ = struct.unpack_from("<4B", p, o); o += 4
    beams = []
    for _b in range(nbeams):
        echoes = []
        for _e in range(nechos):
            d, r = struct.unpack_from("<HH", p, o); o += 4
            echoes.append((d * scale / 1000.0, r))
        prop, az = struct.unpack_from("<BH", p, o); o += 3
        beams.append((echoes, prop, (az - 16384.0) / 5215.0))
    return dict(magic=magic, cmd=cmd, tele_ctr=tele_ctr, ts_tx=ts_tx, ver=ver, size0=size0,
                seg=seg_ctr, frame=frame, sender=sender, nlines=nlines, nbeams=nbeams,
                nechos=nechos, ts0=ts_start[0], ts1=ts_stop[0], th0=th0[0], th1=th1[0],
                scale=scale, nextsz=nextsz, dce=dce, dcb=dcb, end=o, beams=beams)


segs = [parse(p) for _, p in pk]
out = []
w = out.append
w(f"session: {sess}")
w(f"packets parsed: {len(segs)}  (all magic ok: {all(s['magic'] == 0x02020202 for s in segs)}, "
  f"all version 4: {all(s['ver'] == 4 for s in segs)}, all cmd 1: {all(s['cmd'] == 1 for s in segs)})")
s0 = segs[0]
w(f"sender id (serial): {s0['sender']}  lines={s0['nlines']} beams/segment={s0['nbeams']} echoes/beam={s0['nechos']} "
  f"dist scale={s0['scale']} content echos={s0['dce']} beams={s0['dcb']}")
w(f"module bytes consumed {s0['end'] - 32} vs header module size {s0['size0']} "
  f"(+4 trailing bytes -> packet {len(pk[0][1])}): {'consistent' if s0['end'] - 32 == s0['size0'] and s0['end'] + 4 == len(pk[0][1]) else 'MISMATCH'}")

# trailing 4 bytes: try CRC32 candidates
p0 = pk[0][1]
tail = struct.unpack_from("<I", p0, len(p0) - 4)[0]
cands = {"[0:-4]": p0[:-4], "[4:-4]": p0[4:-4], "[32:-4]": p0[32:-4]}
hit = [k for k, v in cands.items() if zlib.crc32(v) & 0xFFFFFFFF == tail]
w(f"trailing 4 bytes = CRC32 over {hit if hit else 'none of [0:-4],[4:-4],[32:-4] (not verified)'}")

# continuity
ctr = [s["tele_ctr"] for s in segs]
segc = [s["seg"] for s in segs]
w(f"telegram counter: steps {dict(Counter(b - a for a, b in zip(ctr, ctr[1:])))}")
w(f"segment counter steps: {dict(Counter(b - a for a, b in zip(segc, segc[1:])))}")

# frames
frames = {}
for s in segs:
    frames.setdefault(s["frame"], []).append(s)
full = {f: v for f, v in frames.items() if sorted(x["seg"] % 5 for x in v) == [0, 1, 2, 3, 4] or len(v) == 5}
w(f"frames seen: {len(frames)}, complete (5 segments): {len(full)}")
fids = sorted(frames)
w(f"frame number steps: {dict(Counter(b - a for a, b in zip(fids, fids[1:])))}")

# timestamps
tx = [s["ts_tx"] for s in segs]
w(f"sensor transmit timestamp: first {tx[0]} us, last {tx[-1]} us, span {(tx[-1] - tx[0]) / 1e6:.4f} s "
  f"(Pi wall span {(pk[-1][0] - pk[0][0]) / 1e9:.4f} s); looks like UTC epoch? {'yes' if tx[0] > 1.5e15 else 'NO - small number, relative to sensor boot'}")
w(f"segment scan time (start->stop): {statistics.mean((s['ts1'] - s['ts0']) for s in segs):.1f} us mean; "
  f"first-segment start to next-segment start: {statistics.mean(b['ts0'] - a['ts0'] for a, b in zip(segs, segs[1:]) if b['ts0'] > a['ts0']):.1f} us mean")
fs = sorted(frames)
starts = [min(x["ts0"] for x in frames[f]) for f in fs]
dts = [b - a for a, b in zip(starts, starts[1:])]
w(f"frame period: mean {statistics.mean(dts) / 1000:.3f} ms -> {1e6 / statistics.mean(dts):.2f} Hz (min {min(dts)/1000:.2f} ms, max {max(dts)/1000:.2f} ms)")
pi_ms = [(b[0] - a[0]) / 1e6 for a, b in zip(pk, pk[1:])]
w(f"Pi arrival gap per packet: mean {statistics.mean(pi_ms):.2f} ms, max {max(pi_ms):.2f} ms")

# geometry
az0 = [math.degrees(s["th0"]) for s in segs[:5]]
az1 = [math.degrees(s["th1"]) for s in segs[:5]]
w("first frame segment azimuth ranges (deg, from metadata): " + ", ".join(f"{a:.1f}..{b:.1f}" for a, b in zip(az0, az1)))
allaz = [math.degrees(b[2]) for s in segs for b in s["beams"]]
w(f"beam azimuth (per-beam field) overall: {min(allaz):.1f} .. {max(allaz):.1f} deg")

# ranges
rng1, nz1, rssi1, nechoes_valid = [], 0, [], Counter()
tot = 0
for s in segs:
    for echoes, prop, az in s["beams"]:
        tot += 1
        valid = [e for e in echoes if e[0] > 0]
        nechoes_valid[len(valid)] += 1
        d, r = echoes[0]
        if d > 0:
            nz1 += 1
            rng1.append(d)
            rssi1.append(r)
w(f"beams total {tot}; echo-0 valid (range>0): {nz1} ({100 * nz1 / tot:.1f}%); valid echoes per beam: {dict(sorted(nechoes_valid.items()))}")
if rng1:
    q = sorted(rng1)
    pct = lambda f: q[int(f * (len(q) - 1))]
    w(f"echo-0 range m: min {q[0]:.3f}, p5 {pct(.05):.3f}, median {pct(.5):.3f}, p95 {pct(.95):.3f}, max {q[-1]:.3f}")
    w(f"echo-0 rssi: min {min(rssi1)}, median {statistics.median(rssi1)}, max {max(rssi1)}")
    hist = Counter(min(int(r // 1.0), 30) for r in rng1)
    w("range histogram (1 m bins, echo 0): " + ", ".join(f"{k}-{k + 1}m:{v}" for k, v in sorted(hist.items())))

# one full frame to csv + text view
if full:
    fid = sorted(full)[len(full) // 2]
    csv = os.path.join(sess, f"frame_{fid}.csv")
    pts = []
    with open(csv, "w") as f:
        f.write("segment,beam,azimuth_deg,range_m,rssi,x_m,y_m\n")
        for s in sorted(frames[fid], key=lambda x: x["seg"]):
            for bi, (echoes, prop, az) in enumerate(s["beams"]):
                d, r = echoes[0]
                x, y = d * math.cos(az), d * math.sin(az)
                f.write(f"{s['seg'] % 5},{bi},{math.degrees(az):.3f},{d:.4f},{r},{x:.4f},{y:.4f}\n")
                if d > 0:
                    pts.append((x, y))
    w(f"frame {fid}: wrote {csv} ({len(pts)} valid points of 1200)")
    if pts:
        R = max(1.0, min(15.0, statistics.median([math.hypot(x, y) for x, y in pts]) * 2.5))
        W, H = 61, 31
        grid = [[" "] * W for _ in range(H)]
        for x, y in pts:
            c = int(W / 2 + y / R * (W / 2))   # y to the right
            r_ = int(H - 1 - x / R * (H - 1))   # x (forward) up
            if 0 <= r_ < H and 0 <= c < W:
                grid[r_][c] = "#"
        grid[H - 1][W // 2] = "S"
        w(f"top-down view of frame {fid} (S = sensor, up = sensor x axis, width = +-{R:.1f} m):")
        out.extend("".join(row).rstrip() for row in grid)

txt = "\n".join(out)
open(os.path.join(sess, "decoded_report.txt"), "w").write(txt + "\n")
print(txt)
