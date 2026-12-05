"""Carry native capture diagnostics onto the replay time axis."""

import json

import numpy as np

from export_alignment_data import read_jsonl


def median_field(rows, field):
    values = [row.get("metadata", {}).get(field) for row in rows]
    values = [float(value) for value in values if isinstance(value, (int, float)) and np.isfinite(value)]
    return float(np.median(values)) if values else None


def gap_duration(gaps):
    total, end = 0., float("-inf")
    for event in sorted(gaps, key=lambda row: row["start_s"]):
        a, b = event["start_s"], event["end_s"]
        total += max(0., b - max(a, end))
        end = max(end, b)
    return total


def capture_health(run, epoch_ns):
    manifest_path = run / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
    workers = manifest.get("workers", {})
    camera, lidar = workers.get("camera", {}), workers.get("lidar", {})
    frames = list(read_jsonl(run / "camera/frames.jsonl"))
    clocks = run / "clock/anchors.jsonl"
    def epoch_offset():
        samples = [row.get("clocks", {}).get("CLOCK_MONOTONIC", {}).get("realtime_minus_midpoint_ns")
                   for row in read_jsonl(clocks) if row.get("valid_host_bracket")]
        valid = sorted(offset for offset in samples if isinstance(offset, int))
        return valid[len(valid)//2] if valid else None

    health = run / "lidar/health.jsonl"
    events = []
    offset = epoch_offset() if clocks.is_file() else None
    if health.is_file() and offset is not None:
        for row in read_jsonl(health):
            kind = row.get("event")
            if kind not in ("lidar_receive_gap", "lidar_kernel_receive_gap"):
                continue
            end = row["monotonic_ns"]
            start = row.get("last_receive_monotonic_ns")
            if start is None:
                start = end - row.get("gap_ns", 0)
            elapsed = (end-start) / 1e9
            if elapsed > .1:
                events.append({"kind": kind, "start_s": (start + offset - epoch_ns) / 1e9,
                               "end_s": (end + offset - epoch_ns) / 1e9, "duration_s": elapsed})
    lux = median_field(frames, "Lux")
    return {
        "quality_flags": list(manifest.get("quality_flags", [])),
        "lidar_receive_gaps": events,
        "lidar_gap_time_s": gap_duration(events),
        "lidar_max_userspace_receive_gap_s": lidar.get("max_receive_gap_ns", 0) / 1e9,
        "camera_drop_counts": {"encoder_queue": camera.get("encoder_queue_drops", 0),
                               "disk_queue": camera.get("camera_disk_queue_drops", camera.get("disk_queue_drops", 0))},
        "camera_medians": {"lux": lux, "exposure_us": median_field(frames, "ExposureTime"),
                           "analogue_gain": median_field(frames, "AnalogueGain"),
                           "focus_figure_of_merit": median_field(frames, "FocusFoM")},
        "warnings": ["LOW_LIGHT"] if lux is not None and lux < 20 else [],
    }
