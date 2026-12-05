#!/usr/bin/env python3
"""Quick camera + picoScan capture from the laptop, for fast feedback.

Records a short burst on the Pi with `collect`, copies the run here, and writes
quick_look.png: the photo with the scan line projected onto it, the scan plane
from above, and a small height map (scans x cross-track). With --ref, the run
is also logged as one A3 range observation in a3_observations.csv.

    python3 quick_capture.py                       # look only
    python3 quick_capture.py --ref 3.004           # one A3 observation at 3 m
    python3 quick_capture.py --from-run captures/<run_id> --ref 3.004   # re-process, no capture
"""

import argparse
import csv
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from lidar_motion import decode_scans  # noqa: E402

CAPTURES = HERE / "captures"
LOG = HERE / "a3_observations.csv"
CALIBRATION = HERE.parent / "calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json"
TOLERANCE_MM = 60.0
LOG_FIELDS = ["logged_utc", "run_id", "reference_m", "reference_uncertainty_mm", "target_angle_deg",
              "window_deg", "beams_used", "scans_with_return", "scans_total", "measured_m",
              "scan_std_mm", "error_mm", "within_60mm"]


def ssh(host, command, **kwargs):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", host, command], text=True, **kwargs)


def capture(args):
    label = args.label or (f"a3-{args.ref:.2f}m".replace(".", "p") if args.ref else "quick")
    exposure = "--auto-exposure" if args.exposure_us == 0 else f"--exposure-us {args.exposure_us}"
    command = (f"collect --seconds {args.seconds:g} --label {shlex.quote(label)} {exposure} --wait; "
               "echo __STATUS__; collect status")
    print(f"[pi] {command.split(';')[0]}")
    lines = []
    proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", args.host, command],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for line in proc.stdout:
            lines.append(line.rstrip())
            if line.startswith("__STATUS__"):
                continue
            print("[pi] " + line.rstrip())
        proc.wait(timeout=args.seconds + 120)
    except KeyboardInterrupt:
        print("\nInterrupted: stopping the recorder.")
        ssh(args.host, "collect stop; collect status")
        raise SystemExit(1)

    status = "\n".join(lines[lines.index("__STATUS__") + 1:]) if "__STATUS__" in lines else ""
    if "Sensor measurement: stopped" not in status or "UDP output: off" not in status:
        print("!! Idle not confirmed after capture; running collect stop.")
        ssh(args.host, "collect stop; collect status")

    run = next((m.group(1) for m in map(re.compile(r"^Run: (\S+)").match, lines) if m), None)
    if run is None or not any(line == "Recorder: completed" for line in lines):
        raise SystemExit("Capture did not complete; see the [pi] output above.")

    CAPTURES.mkdir(parents=True, exist_ok=True)
    subprocess.run(["scp", "-q", "-r", "-o", "BatchMode=yes", f"{args.host}:{run}", str(CAPTURES)], check=True)
    return CAPTURES / Path(run).name


def show(path):
    if sys.platform == "win32":
        os.startfile(path)
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def middle_frame(run):
    rows = [json.loads(line) for line in (run / "camera/frames.jsonl").read_text().splitlines() if line.strip()]
    if not rows:
        return None, None
    row = rows[len(rows) // 2]
    image = run / row["image"]
    return image, (sha256(image) == row.get("image_sha256"))


def load_calibration(path, width):
    model = json.loads(Path(path).read_text())
    k = np.asarray(model["camera_intrinsics"]["camera_matrix_px"], dtype=float)
    scale = width / 3280.0  # intrinsics were fitted on the full 3280 x 2464 sensor
    k[:2, :2] *= scale
    k[:2, 2] = (k[:2, 2] + 0.5) * scale - 0.5
    return (np.asarray(model["T_camera_from_lidar_4x4_m"], dtype=float), k,
            np.asarray(model["camera_intrinsics"]["distortion_k1_k2_p1_p2_k3"], dtype=float))


def project(lidar_xyz, transform, k, dist, size):
    cam = lidar_xyz @ transform[:3, :3].T + transform[:3, 3]
    with np.errstate(divide="ignore", invalid="ignore"):
        u, v = cam[:, 0] / cam[:, 2], cam[:, 1] / cam[:, 2]
    keep = (cam[:, 2] > 0.3) & (abs(u) < 0.68) & (abs(v) < 0.52)  # inside the modelled lens field
    r = u * u + v * v
    k1, k2, p1, p2, k3 = dist
    radial = 1 + r * (k1 + r * (k2 + r * k3))
    px = k[0, 0] * (u * radial + 2 * p1 * u * v + p2 * (r + 2 * u * u)) + k[0, 2]
    py = k[1, 1] * (v * radial + p1 * (r + 2 * v * v) + 2 * p2 * u * v) + k[1, 2]
    keep &= (px >= 0) & (px < size[0]) & (py >= 0) & (py < size[1])
    return px, py, keep


def measure(scans, args):
    angle = scans.angle_deg[0]
    rng = np.where(scans.valid, scans.range_m, np.nan)
    window = abs(angle - args.angle) <= args.window
    if not window.any():
        window = abs(angle - args.angle) == abs(angle - args.angle).min()
    per_scan = np.nanmedian(np.where(window, rng, np.nan), axis=1) if window.any() else np.array([])
    hits = per_scan[np.isfinite(per_scan)]
    result = {
        "target_angle_deg": args.angle, "window_deg": args.window,
        "beam_angles_deg": [round(float(a), 4) for a in angle[window]],
        "scans_total": int(len(per_scan)), "scans_with_return": int(len(hits)),
        "per_scan_range_m": [None if not np.isfinite(x) else round(float(x), 5) for x in per_scan],
        "measured_m": float(np.median(hits)) if len(hits) else None,
        "scan_std_mm": float(np.std(hits) * 1e3) if len(hits) > 1 else None,
    }
    if args.ref is not None and result["measured_m"] is not None:
        result["reference_m"] = args.ref
        result["reference_uncertainty_mm"] = args.ref_unc_mm
        result["error_mm"] = (result["measured_m"] - args.ref) * 1e3
        result["within_60mm"] = abs(result["error_mm"]) <= TOLERANCE_MM
    return window, result


def log_observation(run_id, result):
    rows = list(csv.DictReader(LOG.open())) if LOG.exists() else []
    rows = [r for r in rows if r["run_id"] != run_id]
    rows.append({
        "logged_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": run_id,
        "reference_m": f"{result['reference_m']:.4f}",
        "reference_uncertainty_mm": "" if result["reference_uncertainty_mm"] is None
        else f"{result['reference_uncertainty_mm']:g}",
        "target_angle_deg": f"{result['target_angle_deg']:g}", "window_deg": f"{result['window_deg']:g}",
        "beams_used": len(result["beam_angles_deg"]), "scans_with_return": result["scans_with_return"],
        "scans_total": result["scans_total"], "measured_m": f"{result['measured_m']:.4f}",
        "scan_std_mm": "" if result["scan_std_mm"] is None else f"{result['scan_std_mm']:.1f}",
        "error_mm": f"{result['error_mm']:+.1f}", "within_60mm": "yes" if result["within_60mm"] else "no",
    })
    with LOG.open("w", newline="") as f:
        writer = csv.DictWriter(f, LOG_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"\nA3 tally ({LOG.name}):")
    stations = {}
    for r in rows:
        stations.setdefault(round(float(r["reference_m"])), []).append(r)
    for station, group in sorted(stations.items()):
        good = sum(r["within_60mm"] == "yes" for r in group)
        errors = ", ".join(r["error_mm"] for r in group)
        verdict = "meets 9/10" if len(group) >= 10 and good >= 0.9 * len(group) else ""
        print(f"  {station} m: {good}/{len(group)} within 60 mm  [{errors}]  {verdict}")


def plot(run, scans, window, result, args):
    angle = scans.angle_deg[0]
    rng = np.where(scans.valid, scans.range_m, np.nan)
    rad = np.deg2rad(angle)
    cross, depth = rng * np.sin(rad), rng * np.cos(rad)
    typical = np.nanmedian(rng, axis=0)

    fig = plt.figure(figsize=(16, 9.5), constrained_layout=True)
    grid = fig.add_gridspec(2, 2, height_ratios=[1.15, 1])
    ax_img, ax_top, ax_map = fig.add_subplot(grid[0, 0]), fig.add_subplot(grid[0, 1]), fig.add_subplot(grid[1, :])

    # Photo with the scan line projected onto it.
    image, image_ok = middle_frame(run)
    if image is not None:
        picture = plt.imread(image)
        ax_img.imshow(picture[::-1, ::-1])  # the camera is mounted upside down
        size = picture.shape[1], picture.shape[0]
        note = "" if image_ok else "  (JPEG hash mismatch)"
        if args.calibration != "none":
            transform, k, dist = load_calibration(args.calibration, size[0])
            pts = np.column_stack((typical * np.sin(rad), np.zeros_like(rad), typical * np.cos(rad)))
            px, py, keep = project(pts, transform, k, dist, size)
            px, py = size[0] - 1 - px, size[1] - 1 - py  # match the rotated photo
            keep &= np.isfinite(typical)
            ax_img.scatter(px[keep & ~window], py[keep & ~window], c=typical[keep & ~window], s=4,
                           cmap="turbo", vmin=0, vmax=max(np.nanpercentile(typical, 95), 1))
            ax_img.scatter(px[keep & window], py[keep & window], s=14, c="magenta", label="target window")
            if (keep & window).any():
                ax_img.legend(loc="upper right", fontsize=8)
        ax_img.set_title(f"{image.name}{note}  (scan line from {Path(args.calibration).parent.name}"
                         if args.calibration != "none" else image.name, fontsize=9)
    else:
        ax_img.text(0.5, 0.5, "no camera frame", ha="center")
    ax_img.axis("off")

    # Scan plane from above: forward = along the 0 deg beam.
    ax_top.scatter(cross.ravel(), depth.ravel(), s=0.5, c="0.55", alpha=0.4)
    ax_top.scatter(typical * np.sin(rad), typical * np.cos(rad), s=2, c="k")
    ax_top.scatter(cross[:, window].ravel(), depth[:, window].ravel(), s=6, c="magenta")
    reach = 1.3 * (args.ref or result["measured_m"] or np.nanpercentile(typical, 75) or 3)
    for ring in (3, 5, 8):
        ax_top.add_patch(plt.Circle((0, 0), ring, fill=False, ls="--", lw=0.6, color="tab:blue"))
        ax_top.text(0, ring, f"{ring} m", color="tab:blue", fontsize=8, va="bottom", clip_on=True)
    beam = np.deg2rad(args.angle)
    ax_top.plot([0, reach * np.sin(beam)], [0, reach * np.cos(beam)], color="magenta", lw=0.7)
    if args.ref:
        ax_top.plot(args.ref * np.sin(beam), args.ref * np.cos(beam), "x", color="red", ms=10, mew=2,
                    label="reference")
        ax_top.legend(loc="lower right", fontsize=8)
    ax_top.plot(0, 0, "^", color="k", ms=8)
    ax_top.set_xlim(-reach, reach)
    ax_top.set_ylim(-0.3 * reach, reach)
    ax_top.set_aspect("equal")
    ax_top.grid(alpha=0.3)
    ax_top.set_xlabel("cross (m), + toward positive scan angle")
    ax_top.set_ylabel("forward along the 0° beam (m)")
    ax_top.set_title(f"Scan plane, {len(rng)} scans overlaid (black = per-beam median)", fontsize=9)

    # Height map: rows = scans, columns = beams within +-map_deg of the target angle.
    cols = np.flatnonzero(abs(angle - args.angle) <= args.map_deg)
    sub_depth = depth[:, cols]
    background = np.nanpercentile(sub_depth, 95) if np.isfinite(sub_depth).any() else 0.0
    height_mm = (background - sub_depth) * 1e3
    finite = np.isfinite(height_mm)
    lo, hi = (np.percentile(height_mm[finite], [2, 98]) if finite.any() else (0, 1))
    mesh = ax_map.imshow(height_mm, aspect="auto", cmap="viridis", vmin=lo, vmax=hi, interpolation="nearest",
                         origin="lower", extent=[angle[cols[0]], angle[cols[-1]], 0, len(rng)])
    fig.colorbar(mesh, ax=ax_map, label="height above background (mm)")
    ax_map.axvline(args.angle, color="magenta", lw=0.6)
    ax_map.set_xlabel("scan angle (deg)")
    ax_map.set_ylabel("scan")
    ax_map.set_title(f"Height map: background = 95th-percentile forward distance ({background:.3f} m)."
                     " No return = blank.", fontsize=9)

    measured = result["measured_m"]
    head = f"{run.name}   |   {scans.diagnostics.get('native_scan_hz') or 0:.1f} Hz, {len(rng)} scans"
    if measured is None:
        head += f"   |   no return at {args.angle:g}° ±{args.window:g}°"
    else:
        head += (f"   |   range at {args.angle:g}° ±{args.window:g}°: {measured:.4f} m"
                 f" (scan std {result['scan_std_mm'] or 0:.1f} mm, {result['scans_with_return']}/"
                 f"{result['scans_total']} scans)")
        if "error_mm" in result:
            head += (f"   |   ref {args.ref:.4f} m, error {result['error_mm']:+.1f} mm "
                     f"{'PASS' if result['within_60mm'] else 'FAIL'}")
    fig.suptitle(head, fontsize=11)
    out = run / "quick_look.png"
    fig.savefig(out, dpi=110)
    plt.close(fig)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ref", type=float, help="tape-measured distance to the target (m); logs an A3 observation")
    p.add_argument("--ref-unc-mm", type=float, help="uncertainty of the reference measurement (mm)")
    p.add_argument("--angle", type=float, default=0.0, help="scan angle of the target beam (deg), default 0")
    p.add_argument("--window", type=float, default=0.25, help="half-width around --angle to read (deg)")
    p.add_argument("--map-deg", type=float, default=20.0, help="half-width of the height map (deg)")
    p.add_argument("--seconds", type=float, default=2.0, help="recording length on the Pi")
    p.add_argument("--exposure-us", type=int, default=0, help="camera exposure (us); 0 = auto")
    p.add_argument("--label", help="run label (letters, digits, - and _)")
    p.add_argument("--host", default="picoscan-pi")
    p.add_argument("--calibration", default=str(CALIBRATION), help="camera/LiDAR transform.json, or 'none'")
    p.add_argument("--from-run", type=Path, help="re-process a local run folder instead of capturing")
    p.add_argument("--no-show", action="store_true", help="do not open the PNG")
    args = p.parse_args()

    start = time.monotonic()
    run = args.from_run.resolve() if args.from_run else capture(args)
    manifest = json.loads((run / "manifest.json").read_text())
    raw = run / "lidar/raw.bin"
    expected = manifest.get("workers", {}).get("lidar", {}).get("raw_sha256")
    if expected and sha256(raw) != expected:
        print("!! lidar/raw.bin does not match the manifest hash")

    scans = decode_scans(raw, angle_limit_deg=180)
    window, result = measure(scans, args)
    result["run_id"] = run.name
    result["manifest_status"] = manifest.get("status")
    (run / "observation.json").write_text(json.dumps(result, indent=1) + "\n")
    png = plot(run, scans, window, result, args)

    if result["measured_m"] is None:
        print(f"\nNo return within {args.angle:g}° ±{args.window:g}°.")
    else:
        print(f"\nRange at {args.angle:g}° ±{args.window:g}°: {result['measured_m']:.4f} m "
              f"(std {result['scan_std_mm'] or 0:.1f} mm over {result['scans_with_return']} scans)")
        if (result["scan_std_mm"] or 0) > 20 or result["scans_with_return"] < result["scans_total"]:
            print("!! Target range is not steady across scans: check that nothing moved and the "
                  "window stays on the target.")
    if "error_mm" in result:
        print(f"Reference {args.ref:.4f} m -> error {result['error_mm']:+.1f} mm "
              f"({'PASS' if result['within_60mm'] else 'FAIL'}, limit 60 mm)")
        log_observation(run.name, result)
    print(f"Quick look: {png}   ({time.monotonic() - start:.1f} s)")
    if not args.no_show:
        show(png)


if __name__ == "__main__":
    main()
