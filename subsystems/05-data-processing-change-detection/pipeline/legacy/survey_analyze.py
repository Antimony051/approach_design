#!/usr/bin/env python3
"""Analyze PaveWatch Compact data or a legacy quicklook PLY and build an offline review."""

import argparse
import csv
import json
import os.path
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from urllib.parse import quote

import cv2
import numpy as np

from .camera_motion import (
    CameraIntrinsics, FlowSettings, estimate_camera_motion, load_camera_frames, nominal_intrinsics,
)
from lidar_motion import correct_scans, correct_surface, decode_scans
from .surface_review import (
    cross_section_residual, find_candidates, grid_values, json_compatible,
    read_quicklook_cloud, regrid, write_review,
)
from .survey_timing import interpolate_connected, load_v2_frames, make_alignment, reconstruct_legacy_time


def resolve_source(source, camera):
    """Accept a run folder, a LiDAR recording folder, raw.bin, or derived quicklook PLY."""
    run = None
    if source.is_dir():
        direct = [location for location in (source / "raw.bin", source / "lidar" / "raw.bin")
                  if location.is_file()]
        recordings = direct or list((source / "lidar").glob("*/raw.bin"))
        if len(recordings) != 1:
            raise ValueError(f"expected exactly one raw.bin in {source}, found {len(recordings)}")
        run, source = source, recordings[0]
    if source.name == "raw.bin":
        if run is None:
            run = source.parent.parent if source.parent.name == "lidar" else source.parent
        if camera is None and (run / "camera").is_dir():
            camera = run / "camera"
    if not source.is_file():
        raise ValueError(f"missing LiDAR input {source}")
    if source.suffix.lower() != ".ply" and source.name != "raw.bin":
        raise ValueError("select raw.bin, its run folder, or a PaveWatch quicklook PLY")
    if camera is not None and not camera.is_dir():
        raise ValueError(f"missing camera directory {camera}")
    return source, camera, run


def percentile(values, q):
    finite = np.asarray(values)[np.isfinite(values)]
    return float(np.percentile(finite, q)) if len(finite) else None


def row_nadir(angle, down, valid):
    angle = np.broadcast_to(angle, down.shape)
    center = np.argmin(abs(angle), axis=1)
    rows = np.arange(len(down))
    good = valid[rows, center] & (abs(angle[rows, center]) < 0.15)
    return np.where(good, down[rows, center], np.nan)


def stats_beam_timing(beam_times, angle, max_angle):
    angle = np.broadcast_to(angle, beam_times.shape)
    central = abs(angle) <= max_angle + 0.01
    measured = central & np.isfinite(beam_times)
    supported = (np.any(measured & (angle > 0.95 * max_angle), axis=1) &
                 np.any(measured & (angle < -0.95 * max_angle), axis=1))
    if not supported.any():
        return {"angle_half_width_deg": max_angle, "measured_scans": 0}
    selected = np.where(measured[supported], beam_times[supported], np.nan)
    span = np.nanmax(selected, axis=1) - np.nanmin(selected, axis=1)
    return {
        "angle_half_width_deg": max_angle, "measured_scans": int(supported.sum()),
        "sweep_p50_ms": percentile(1000 * span, 50), "sweep_p95_ms": percentile(1000 * span, 95),
        "sweep_mm_if_0p25_mps": percentile(250 * span, 50),
        "sweep_mm_if_0p5_mps": percentile(500 * span, 50),
        "sweep_mm_if_1_mps": percentile(1000 * span, 50),
    }


def choose_intrinsics(args, calibration, frames):
    if calibration.get("intrinsics") is not None:
        return CameraIntrinsics(**calibration["intrinsics"])
    if args.nominal_camera:
        for frame in frames:
            img = cv2.imread(str(frame.path), cv2.IMREAD_GRAYSCALE | cv2.IMREAD_IGNORE_ORIENTATION)
            if img is not None:
                return nominal_intrinsics(args.nominal_camera, img.shape[1], img.shape[0])
    return None


def camera_flow(args, camera, calibration, timing, alignment, surface, clock_segment, max_gap, frames=None):
    """Compute untimed or scaled flow. Only aligned, calibrated flow supplies LiDAR station."""
    if camera is None:
        return None, None, {"status": "no camera frames supplied"}, None
    v2 = (camera / "frames.jsonl").is_file()
    if frames is None:
        frames = (load_v2_frames(camera, timing=timing, alignment=alignment) if v2
                  else load_camera_frames(camera))
    if not frames:
        return None, None, {"status": "no indexed camera files found"}, None
    intrinsics = choose_intrinsics(args, calibration, frames)
    forward = calibration.get("forward_axis_xy", args.forward_axis)
    heights = None
    height_source = "unavailable"
    if args.camera_height_m is not None:
        height_source = "fixed clearance sensitivity"
        heights = np.full(len(frames), args.camera_height_m)
    elif alignment is not None and (calibration.get("camera_height_offset_m") is not None or
                                    args.legacy_journal is not None):
        offset = calibration.get("camera_height_offset_m", args.legacy_vertical_offset_m)
        if not np.isfinite(offset):
            raise ValueError("camera_height_offset_m must be finite")
        heights, _ = interpolate_connected(
            [f.time_s for f in frames], alignment.center_s, surface.height_reference_m,
            clock_segment, max_gap
        )
        heights += offset
        height_source = f"timed LiDAR nadir reference with assumed/measured {offset:+.3f} m offset"
    motion = estimate_camera_motion(frames, heights, intrinsics=intrinsics, forward_axis=forward,
                                   settings=FlowSettings(exclude_regions=tuple(args.exclude_image_region)))
    phase = "independent camera time" if alignment is None else alignment.quality
    image_speed = np.linalg.norm(motion.image_velocity_px_s, axis=1)
    metric_speed = np.linalg.norm(motion.velocity_xy_mps, axis=1)
    report = {
        "status": phase, "frame_count": len(frames), "pair_count": len(motion.pair_time_s),
        "flow_valid_pairs": int(motion.flow_valid.sum()), "metric_valid_pairs": int(motion.valid.sum()),
        "image_speed_p50_px_s": percentile(image_speed, 50),
        "image_speed_p95_px_s": percentile(image_speed, 95),
        "planar_speed_p50_mps": percentile(metric_speed, 50),
        "planar_speed_p95_mps": percentile(metric_speed, 95),
        "image_status_counts": dict(Counter(motion.flow_status)),
        "metric_status_counts": dict(Counter(motion.metric_status)),
        "timing_source": frames[0].timing_source, "height_source": height_source,
        "calibration": motion.intrinsics_source, "forward_axis": motion.forward_axis_source,
        "forward_axis_xy": motion.forward_axis_xy, "excluded_image_regions": args.exclude_image_region,
    }
    attach_station = (alignment is not None and args.camera_height_m is None and
                      (calibration.get("intrinsics") is not None or args.legacy_journal is not None) and
                      forward is not None and
                      heights is not None and np.isfinite(motion.frame_station_m).any())
    station_labels = None
    if attach_station:
        for query, label in ((alignment.center_s, "station_center_m"), (alignment.beam_s, "station_m")):
            station, groups = interpolate_connected(
                query, motion.frame_time_s, motion.frame_station_m, motion.frame_segment_id, 0.75
            )
            setattr(surface, label, station)
            if label == "station_m":
                station_labels = groups

    flow_plot = {
        "time_s": motion.pair_time_s, "px_s": image_speed, "mps": metric_speed,
        "forward_mps": motion.forward_velocity_mps, "same_timeline": alignment is not None,
        "common_time": alignment is not None,
    }
    if alignment is not None:
        # Link to the original JPEG on the workstation. Frame adjacency is temporal only.
        evidence = [(fr.time_s, quote(os.path.relpath(fr.path.resolve(), args.out.resolve())))
                    for fr in frames if fr.timing_valid]
        flow_plot["frame_evidence"] = {"times": [t for t, _ in evidence],
                                       "files": [p for _, p in evidence]}
    return motion, flow_plot, report, station_labels


def save_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(json_compatible(row) for row in rows)


def save_flow(path, motion):
    names = list(asdict(motion.diagnostics[0])) if motion.diagnostics else []
    columns = ["camera_start_s", "camera_end_s", "flow_status", "metric_status",
               "scene_dx_px_s", "scene_dy_px_s", "camera_vx_mps", "camera_vy_mps", "forward_mps",
               "station_segment", "station_at_end_m", *names]
    save_csv(path, columns, (
        (motion.pair_start_s[i], motion.pair_stop_s[i], motion.flow_status[i], motion.metric_status[i],
         *motion.image_velocity_px_s[i], *motion.velocity_xy_mps[i], motion.forward_velocity_mps[i],
         motion.frame_segment_id[i + 1], motion.frame_station_m[i + 1], *asdict(quality).values())
        for i, quality in enumerate(motion.diagnostics)
    ))


def analyze(args):
    source, camera, run = resolve_source(args.input, args.camera)
    calibration = json.loads(args.calibration.read_text()) if args.calibration else {}
    timing = calibration.get("timing")
    if args.legacy_journal and timing is not None:
        raise ValueError("choose a legacy journal or a calibrated V2 timing profile")
    manifest_path = run / "manifest.json" if run else None
    manifest = json.loads(manifest_path.read_text()) if manifest_path and manifest_path.is_file() else {}
    legacy_manifest_path = run / "collection.json" if run else None
    legacy_manifest = (json.loads(legacy_manifest_path.read_text())
                       if legacy_manifest_path and legacy_manifest_path.is_file() else {})
    scan = None
    if source.suffix.lower() == ".ply":
        cloud = read_quicklook_cloud(source, args.angle_limit_deg)
        t, angle, cross, down, valid = cloud.time_s, cloud.angle_deg, cloud.cross_m, cloud.down_m, cloud.valid
        beam_time = np.full(down.shape, np.nan)
        segment = np.zeros(len(t), dtype=int)
        native_id = np.full(len(t), -1, dtype=np.int64)
        input_kind = "quicklook PLY"
        lidar_report = {"vertices": cloud.source_vertices,
                        "time_encoding_speed_mps": cloud.encoded_speed_mps}
    else:
        scan = decode_scans(source, angle_limit_deg=args.angle_limit_deg)
        t, angle, cross, down, valid = scan.time_s, scan.angle_deg, scan.cross_m, scan.down_m, scan.valid
        beam_time, segment, native_id = scan.beam_time_s, scan.clock_segment, scan.scan_id
        input_kind = "Compact UDP"
        lidar_report = scan.diagnostics

    stride = percentile(np.diff(t), 50)
    max_gap = max(0.12, 2.5 * (stride or 0.02))
    options = {"nadir_deg": args.nadir_deg, "shoulder_deg": args.shoulder_deg, "max_gap_s": max_gap}
    surface = (correct_scans(scan, **options) if scan is not None else
               correct_surface(t, beam_time, angle, cross, down, valid, clock_segment=segment, **options))

    alignment = frames = legacy_timing = None
    if timing is not None:
        if scan is None or camera is None or not (camera / "frames.jsonl").is_file():
            raise ValueError("common-time calibration needs raw LiDAR and V2 camera records")
        alignment = make_alignment(scan, timing, manifest.get("run_id", run.name))
        # Keep report elapsed time on the LiDAR clock. When a discontinuity
        # changes that axis, common-time flow is shown in a separate plot.
    elif args.legacy_journal:
        if scan is None or camera is None or run is None or not legacy_manifest:
            raise ValueError("journal reconstruction needs an original legacy field collection")
        try:
            frames, alignment, legacy_timing = reconstruct_legacy_time(
                scan, camera, run, args.legacy_journal, args.legacy_line_time_us,
                args.legacy_camera_adjust_ms
            )
        except (OSError, ValueError, KeyError) as exc:
            legacy_timing = {"error": str(exc)}
    cv2.setNumThreads(1)
    motion, flow_plot, camera_report, station_labels = camera_flow(
        args, camera, calibration, timing, alignment, surface, segment, max_gap, frames
    )
    if flow_plot is not None and alignment is not None:
        same = np.isfinite(alignment.center_s)
        flow_plot["same_timeline"] = np.max(abs(alignment.center_s[same] - t[same])) < 0.002

    cross_grid = np.linspace(-args.cross_half_width_m, args.cross_half_width_m,
                             2 * int(np.ceil(args.cross_half_width_m / args.grid_m)) + 1)
    raster_rows = regrid(cross, valid, cross_grid)
    raw_zero = percentile(surface.height_reference_m, 50)
    # A constant vertical shift gives the raw and corrected views one color scale.
    raw_view = grid_values(surface.height_raw_m + (raw_zero or 0.0), raster_rows)
    corrected = grid_values(np.where(surface.analysis_mask, surface.height_corrected_m, np.nan),
                            raster_rows)
    residual = cross_section_residual(corrected, cross_grid)
    station_grid = grid_values(surface.station_m, raster_rows)
    candidates = [] if args.geometry_only else find_candidates(
        t, cross_grid, residual, station_grid, segment,
        threshold_m=args.threshold_mm / 1000, max_gap_s=max_gap
    )
    if station_labels is not None:
        labels_grid = grid_values(station_labels, raster_rows)
        for candidate in candidates:
            row = np.searchsorted(t, candidate["peak_time_s"])
            col = np.argmin(abs(cross_grid - candidate["peak_cross_m"]))
            label = labels_grid[row, col]
            candidate["peak_station_segment"] = int(label) if label >= 0 else None
    else:
        for candidate in candidates:
            candidate["peak_station_segment"] = None
    for candidate in candidates:
        if (args.operator_corridor_m is not None and candidate["peak_mm"] >= 60 and
                abs(candidate["peak_cross_m"]) <= args.operator_corridor_m and
                candidate["cross_max_m"] - candidate["cross_min_m"] <= 0.27 and
                candidate["end_s"] - candidate["start_s"] <= 0.40):
            candidate["review_hint"] = "possible operator return"
        else:
            candidate["review_hint"] = "inspect surface and context"

    nadir = row_nadir(angle, down, valid)
    near_count = surface.near_mask.sum(axis=1)
    beam_height_delta = abs(surface.height_corrected_m - surface.height_row_m)
    station_delta = surface.station_m - surface.station_center_m[:, None]
    corridor_shift = grid_values(np.where(surface.analysis_mask, station_delta, np.nan), raster_rows)
    timings = stats_beam_timing(beam_time, angle, min(45.0, args.angle_limit_deg))
    if args.angle_limit_deg > 45:
        timings["decoded_crop"] = stats_beam_timing(beam_time, angle, args.angle_limit_deg)
    report = {
        "schema": "pavewatch-surface-review-v1", "title": args.label or (run.name if run else source.stem),
        "input": str(source), "input_kind": input_kind, "elapsed_s": float(t[-1]), "scans": len(t),
        "recording_status": manifest.get("status"),
        "collection_settings": legacy_manifest.get("camera_settings"),
        "collection_note": legacy_manifest.get("note"),
        "scan_interval_p50_ms": 1000 * stride if stride else None,
        "max_gap_s": max_gap, "gap_count": int(np.count_nonzero((np.diff(t) > max_gap) |
                                                               (np.diff(segment) != 0))),
        "height": {
            "status_counts": dict(Counter(surface.height_status)),
            "reference_percentiles_m": [percentile(surface.height_reference_m, p) for p in (5, 50, 95)],
            "reference_coverage": float(np.isfinite(surface.height_reference_m).mean()),
            "zero_beam_depth_percentiles_m": [percentile(nadir, p) for p in (5, 50, 95)],
            "reference_vs_zero_abs_p95_mm": percentile(abs(nadir - surface.height_reference_m) * 1000, 95),
            "screened_returns": int(near_count.sum()), "beam_corrected_returns": int(surface.height_beam_compensated.sum()),
            "beam_vs_row_height_abs_p95_mm": percentile(1000 * beam_height_delta[surface.height_beam_compensated], 95),
            "nadir_half_angle_deg": args.nadir_deg, "shoulder_max_angle_deg": args.shoulder_deg,
            "raw_map_zero_m": raw_zero,
        },
        "scan_timing": timings, "lidar": lidar_report, "camera": camera_report,
        "fusion": {
            "timing_evidence": alignment.evidence if alignment else None,
            "timing_quality": alignment.quality if alignment else None, "journal_reconstruction": legacy_timing,
            "station_source": (f"segmented planar camera flow with {alignment.quality}"
                               if station_labels is not None else "unavailable"),
            "station_rows": int(np.isfinite(surface.station_center_m).sum()),
            "deskew_abs_p95_mm": percentile(1000 * abs(station_delta[surface.analysis_mask]), 95),
            "deskew_corridor_abs_p95_mm": percentile(1000 * abs(corridor_shift), 95),
            "geometry": "sensor-local heights and cross-track; rig roll and pitch are unresolved",
        },
        "candidate_screen": {
            "enabled": not args.geometry_only, "threshold_mm": args.threshold_mm,
            "grid_m": float(cross_grid[1] - cross_grid[0]), "count": len(candidates),
            "background": "per-scan robust linear cross-section over observed grid cells",
            "background_rows": int(np.isfinite(residual).any(axis=1).sum()),
            "possible_operator_regions": sum(c["review_hint"] == "possible operator return" for c in candidates),
        },
        "candidates": candidates,
    }

    out = args.out
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError(f"output must be a new or empty directory: {out}")
    out.mkdir(parents=True, exist_ok=True)
    arrays = {
        "elapsed_s": t, "scan_id": native_id, "clock_segment": segment, "beam_elapsed_s": beam_time,
        "angle_deg": angle, "cross_m": cross, "down_m": down, "valid_return": valid,
        "height_raw_m": surface.height_raw_m, "height_row_m": surface.height_row_m,
        "height_corrected_m": surface.height_corrected_m, "height_beam_compensated": surface.height_beam_compensated,
        "height_reference_m": surface.height_reference_m, "height_reference_status": surface.height_status,
        "height_reference_uncertainty_m": surface.height_uncertainty_m, "near_mask": surface.near_mask,
        "analysis_mask": surface.analysis_mask, "station_m": surface.station_m,
        "station_center_m": surface.station_center_m, "review_grid_cross_m": cross_grid,
        "review_grid_beam_index": raster_rows, "review_grid_residual_m": residual,
    }
    if scan is not None:
        arrays.update(sensor_time_s=scan.sensor_time_s, host_receive_time_s=scan.host_receive_time_s,
                      echo_range_m=scan.range_echoes_m, echo_rssi=scan.rssi_echoes, compact_quality=scan.quality)
    if station_labels is not None:
        arrays["station_segment"] = station_labels
    np.savez_compressed(out / "surface.npz", **arrays)
    save_csv(out / "scan_trace.csv",
             ["elapsed_s", "scan_id", "clock_segment", "zero_beam_depth_m", "height_reference_m",
              "reference_status", "reference_uncertainty_m", "screened_near_returns", "center_station_m"],
             zip(t, native_id, segment, nadir, surface.height_reference_m, surface.height_status,
                 surface.height_uncertainty_m, near_count, surface.station_center_m))
    candidate_keys = ["id", "kind", "peak_mm", "start_s", "end_s", "peak_time_s", "cross_min_m", "cross_max_m",
                      "peak_cross_m", "peak_station_m", "peak_station_segment", "observation_cells", "scans",
                      "station_coverage", "review_hint"]
    save_csv(out / "candidates.csv", candidate_keys, ([c[k] for k in candidate_keys] for c in candidates))
    if motion is not None:
        save_flow(out / "flow_pairs.csv", motion)
    (out / "summary.json").write_text(
        json.dumps(json_compatible(report), indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    browser_report = {**report, "candidates": candidates[:100]}
    write_review(out / "review.html", browser_report, t, cross_grid, raw_view, corrected,
                 residual_m=residual, deskew_m=corridor_shift, trace={
        "reference": surface.height_reference_m, "center": nadir, "near": near_count,
        "status": surface.height_status, "segment": segment, "station": surface.station_center_m,
        "common_s": alignment.center_s if alignment else np.full(t.shape, np.nan),
    }, flow=flow_plot)
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", type=Path, help="run folder, raw.bin, or derived quicklook PLY")
    p.add_argument("--out", type=Path, required=True, help="new or empty review directory")
    p.add_argument("--label")
    p.add_argument("--camera", type=Path, help="separate legacy PTS/JPEG or V2 camera directory")
    p.add_argument("--calibration", type=Path, help="processing calibration JSON")
    p.add_argument("--nominal-camera", choices=["imx219", "imx708"],
                   help="factory FOV for uncropped standard mode, for diagnostic flow scaling")
    p.add_argument("--camera-height-m", type=float, help="fixed planar clearance for sensitivity only")
    p.add_argument("--legacy-journal", type=Path, help="Pi journal clock pairs for IMX219 field reconstruction")
    p.add_argument("--legacy-line-time-us", default=3448 / 182.4, type=float,
                   help="approximate IMX219 line period for the archived capture")
    p.add_argument("--legacy-camera-adjust-ms", default=0.0, type=float,
                   help="sensitivity test offset applied to reconstructed camera exposure times")
    p.add_argument("--legacy-vertical-offset-m", default=0.0, type=float,
                   help="assumed camera height minus LiDAR height for the archived field rig")
    p.add_argument("--forward-axis", choices=["+x", "-x", "+y", "-y", "dominant"],
                   help="camera-plane axis for a signed local station estimate")
    p.add_argument("--exclude-image-region", type=float, nargs=4, action="append", default=[],
                   metavar=("X0","Y0","X1","Y1"), help="normalized box excluded from feature tracking")
    p.add_argument("--operator-corridor-m", type=float,
                   help="half-width of a known handheld operator corridor to flag possible near returns")
    p.add_argument("--angle-limit-deg", type=float, default=45)
    p.add_argument("--nadir-deg", type=float, default=4)
    p.add_argument("--shoulder-deg", type=float, default=24)
    p.add_argument("--cross-half-width-m", type=float, default=0.6)
    p.add_argument("--grid-m", type=float, default=0.012)
    p.add_argument("--threshold-mm", type=float, default=30)
    p.add_argument("--geometry-only", action="store_true", help="skip pavement candidate screening")
    args = p.parse_args()
    if not 0 < args.nadir_deg < args.shoulder_deg < min(85, args.angle_limit_deg) <= 85:
        p.error("select positive nadir and shoulder angles within the angular crop")
    if not np.isfinite(args.angle_limit_deg) or args.angle_limit_deg > 138.05:
        p.error("angle limit cannot exceed the picoScan's ±138° field")
    if not (0.0 < args.grid_m < args.cross_half_width_m < 20 and
            args.cross_half_width_m / args.grid_m <= 300 and 0 < args.threshold_mm < 1000):
        p.error("select a positive grid, cross-track width and height threshold within supported bounds")
    if args.camera_height_m is not None and not (0 < args.camera_height_m < 120):
        p.error("camera clearance must be between 0 and 120 metres")
    if not (0 < args.legacy_line_time_us < 100 and abs(args.legacy_camera_adjust_ms) < 1000 and
            abs(args.legacy_vertical_offset_m) < 5):
        p.error("legacy line time, offset and lever arm must be finite and physically plausible")
    if args.operator_corridor_m is not None and not (0 < args.operator_corridor_m <= args.cross_half_width_m):
        p.error("operator corridor must be within the review corridor")
    try:
        report = analyze(args)
    except (OSError, ValueError, KeyError) as exc:
        p.exit(2, f"survey_analyze: {exc}\n")
    print(f"{report['scans']} scans · {report['height']['reference_coverage']:.1%} height reference · "
          f"{report['candidate_screen']['count']} review candidates")
    print(args.out / "review.html")


if __name__ == "__main__":
    main()
