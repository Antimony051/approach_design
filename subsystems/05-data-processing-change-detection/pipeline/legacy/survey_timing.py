"""Time normalization for the PaveWatch V2 recorder contract."""

import json
import math
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

from .camera_motion import FrameRecord, load_camera_frames

NS = 1_000_000_000


def read_jsonl(path):
    """Recover a torn final row from an interrupted recording."""
    with Path(path).open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            try:
                yield json.loads(line)
            except json.JSONDecodeError as error:
                if not line.endswith("\n"):
                    return
                raise ValueError(f"{path}:{index}: malformed JSON record") from error


def interpolate_connected(query, times, values, segments, max_gap):
    """Interpolate only adjacent valid samples in one segment, without extrapolation."""
    query = np.asarray(query, dtype=float)
    times, values, segments = map(np.asarray, (times, values, segments))
    known = np.isfinite(times)
    times, values, segments = times[known], values[known], segments[known]
    output = np.full(query.shape, np.nan)
    labels = np.full(query.shape, -1, dtype=int)
    if not len(times):
        return output, labels
    if np.any(np.diff(times) <= 0):
        raise ValueError("clock samples must increase strictly within the interpolation timeline")

    j = np.searchsorted(times, query, side="left")
    right = np.minimum(j, len(times) - 1)
    left = np.maximum(j - 1, 0)
    finite = np.isfinite(query)
    exact = (finite & (j < len(times)) & (times[right] == query) &
             (segments[right] >= 0) & np.isfinite(values[right]))
    output[exact] = values[right[exact]]
    labels[exact] = segments[right[exact]]
    interval = times[right] - times[left]
    inside = (finite & (j > 0) & (j < len(times)) & ~exact &
              (interval > 0) & (interval <= max_gap) &
              (segments[left] == segments[right]) & (segments[left] >= 0) &
              np.isfinite(values[left]) & np.isfinite(values[right]))
    a, b = left[inside], right[inside]
    weight = (query[inside] - times[a]) / interval[inside]
    output[inside] = values[a] + weight * (values[b] - values[a])
    labels[inside] = segments[a]
    return output, labels


@dataclass(frozen=True)
class CaptureAlignment:
    """Calibrated common time, expressed in seconds from the first LiDAR center."""

    reference_realtime_ns: int
    offset_ns: int
    valid_realtime_ns: tuple[int, int]
    evidence: str
    center_s: np.ndarray
    beam_s: np.ndarray
    quality: str = "independently calibrated"

    def inside(self, relative_s):
        start, stop = ((n - self.reference_realtime_ns) / NS for n in self.valid_realtime_ns)
        return (relative_s >= start) & (relative_s <= stop)


def make_alignment(scans, timing, run_id):
    """Require independent evidence for camera clock semantics and LiDAR lock."""
    if timing.get("run_id") != run_id:
        raise ValueError("timing.run_id must identify the recording being analyzed")
    evidence = timing.get("evidence")
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("timing.evidence must identify the independent timing and lock verification")
    start, stop = timing["valid_realtime_ns"]
    if type(start) is not int or type(stop) is not int or not 0 < start < stop:
        raise ValueError("timing.valid_realtime_ns needs a verified start and stop as integer ns")
    offset = timing["lidar_native_to_realtime_offset_ns"]
    if type(offset) is not int:
        raise ValueError("LiDAR native-to-realtime offset must be an integer ns")
    native = scans.sensor_time_s
    if not np.isfinite(native).any():
        raise ValueError("the recording has no LiDAR acquisition timestamps")
    reference_native = float(native[np.isfinite(native)][0])
    reference_ns = round(reference_native * NS) + offset
    low, high = (start - reference_ns) / NS, (stop - reference_ns) / NS
    center = native - reference_native
    # Broad transport sanity check only. Independent timing evidence is required above.
    receive_delta = np.median(scans.host_receive_time_s, axis=1) - (native + offset / NS)
    supported = ((center >= low) & (center <= high) &
                 (receive_delta >= -0.025) & (receive_delta < 0.10))
    center = np.where(supported, center, np.nan)
    if supported.sum() < 2 or np.any(np.diff(center[supported]) <= 0):
        raise ValueError("LiDAR acquisition time has insufficient ordered support in the verified window")
    beam = center[:, None] + (scans.beam_time_s - scans.time_s[:, None])
    beam = np.where((beam >= low) & (beam <= high), beam, np.nan)
    return CaptureAlignment(reference_ns, offset, (start, stop), evidence, center, beam)


def _camera_common_time(rows, camera_dir, timing, alignment):
    clock = timing["camera_clock"]
    event = timing["camera_timestamp_event"]
    signs = {"first_row_readout": -1, "first_row_exposure_start": 1}
    if clock not in ("CLOCK_MONOTONIC", "CLOCK_BOOTTIME") or event not in signs:
        raise ValueError("unsupported camera clock or timestamp event in timing calibration")
    row_time, center_row, optical_offset = (
        timing[key] for key in ("camera_row_time_ns", "camera_center_sensor_row", "camera_offset_ns")
    )
    if (not all(math.isfinite(x) for x in (row_time, center_row, optical_offset)) or
            row_time <= 0 or center_row < 0):
        raise ValueError("camera timing needs positive line time, a sensor row, and an optical offset")

    anchors = list(read_jsonl(camera_dir.parent / "clock" / "anchors.jsonl"))
    clock_records = [anchor["clocks"][clock] for anchor in anchors]
    if len(clock_records) < 2:
        raise ValueError("two or more native clock anchors are required")
    midpoints = [(c["before_ns"] + c["after_ns"]) // 2 for c in clock_records]
    clock_origin = midpoints[0]
    x = np.array([m - clock_origin for m in midpoints], dtype=float) / NS
    y = np.array([c["realtime_ns"] - alignment.reference_realtime_ns for c in clock_records],
                 dtype=float) / NS
    segments = np.array([row["host_clock_segment"] if row["valid_host_bracket"] else -1
                         for row in anchors], dtype=int)
    native_midpoint = np.array([
        record["SensorTimestamp_ns"] - clock_origin + signs[event] * record["ExposureTime_us"] * 500 +
        row_time * center_row + optical_offset
        if record.get("SensorTimestamp_ns") is not None and record.get("ExposureTime_us") is not None
        else np.nan for record in rows
    ]) / NS
    times, labels = interpolate_connected(native_midpoint, x, y, segments, max_gap=3.0)
    inside = alignment.inside(times)
    return np.where(inside, times, np.nan), np.where(inside, labels, -1)


def load_v2_frames(camera_dir, *, timing=None, alignment=None):
    directory = Path(camera_dir)
    rows = list(read_jsonl(directory / "frames.jsonl"))
    if alignment is None:
        base = next((r["SensorTimestamp_ns"] for r in rows if r.get("SensorTimestamp_ns") is not None), 0)
        times = np.array([(r["SensorTimestamp_ns"] - base) / NS
                          if r.get("SensorTimestamp_ns") is not None else np.nan for r in rows])
        labels = np.zeros(len(rows), dtype=int)
        source = "native camera timestamp, relative"
    else:
        times, labels = _camera_common_time(rows, directory, timing, alignment)
        source = "calibrated center-row time on Pi realtime"

    consecutive_sensor_sequence = all(type(r.get("sensor_sequence")) is int for r in rows)
    consecutive_request_sequence = all(type(r.get("request_sequence")) is int for r in rows)
    if consecutive_sensor_sequence:
        sequence_key = "sensor_sequence"
    elif consecutive_request_sequence:
        sequence_key = "request_sequence"
    else:
        sequence_key = "frame_index"
    frames = []
    for row, stamp, label in zip(rows, times, labels):
        relative = Path(row["image"])
        if relative.parts != ("camera", relative.name) or not relative.name.lower().endswith((".jpg", ".jpeg")):
            raise ValueError(f"invalid V2 image reference {row['image']!r}")
        frames.append(FrameRecord(directory / relative.name, stamp, source, row[sequence_key],
                                  int(label), np.isfinite(stamp)))
    return frames


def _legacy_metadata_prefix(path):
    """Read complete metadata entries even if interrupted before the final bracket."""
    content = path.read_text(encoding="utf-8-sig").lstrip()
    if not content.startswith("["):
        raise ValueError("expected array of legacy camera metadata")
    decoder = json.JSONDecoder()
    rows = []
    remaining = content[1:].lstrip()
    while remaining and remaining[0] != "]":
        try:
            row, end = decoder.raw_decode(remaining)
        except json.JSONDecodeError:
            break
        if not isinstance(row, dict):
            raise ValueError("expected an object for each legacy metadata record")
        rows.append(row)
        remaining = remaining[end:].lstrip()
        if not remaining.startswith(","):
            break
        remaining = remaining[1:].lstrip()
    return rows


def reconstruct_legacy_time(scans, camera_dir, run, journal, line_time_us, extra_offset_ms=0.0):
    """Recover the Nov 18 IMX219 camera clock using Pi journal receive clock pairs."""
    capture = json.loads((run / "collection.json").read_text())
    settings = capture["camera_settings"]
    dimensions = (settings["width"], settings["height"])
    if "imx219" not in settings["sensor"].lower() or dimensions not in ((3280, 2464), (1640, 1232)):
        raise ValueError("journal reconstruction supports the archived Pi4 IMX219 full/binned settings")
    marks = capture["clock_marks_pi_realtime"]
    begin, end = (round(marks[key] * 1_000_000) for key in ("camera_start", "camera_end"))
    anchors = []
    for row in read_jsonl(journal):
        wall = int(row["__REALTIME_TIMESTAMP"])
        if begin - 90_000_000 <= wall <= end + 90_000_000:
            anchors.append((wall, int(row["__MONOTONIC_TIMESTAMP"]), row["_BOOT_ID"]))
    if len(anchors) < 4 or len({a[2] for a in anchors}) != 1:
        raise ValueError("no uniquely identified Pi boot surrounds the legacy capture")
    anchors.sort()
    offset = np.array([wall - mono for wall, mono, _ in anchors], dtype=np.int64)
    if np.ptp(offset) > 1000:
        raise ValueError("legacy journal camera clock varies by more than 1 ms near the capture")
    if anchors[0][0] > begin or anchors[-1][0] < end:
        raise ValueError("legacy journal times do not bracket the capture")
    wall0_us = int(np.median(offset))

    relative_frames = load_camera_frames(camera_dir)
    metadata = _legacy_metadata_prefix(camera_dir / "meta.json")
    if not metadata or type(metadata[0].get("SensorTimestamp")) is not int:
        raise ValueError("legacy run needs native per-frame SensorTimestamp")
    stamp0_ns = metadata[0]["SensorTimestamp"]
    center_delay_ns = (dimensions[1] - 1) * line_time_us * 500 + extra_offset_ms * 1_000_000

    evidence = ("Reconstructed from Pi journal CLOCK_MONOTONIC/CLOCK_REALTIME pairs, "
                "archived IMX219 frame metadata and same-epoch LiDAR packet timing. "
                "Exposure row model and camera-to-LiDAR timing lack optical validation.")
    usable_start = min(begin, round(min(scans.sensor_time_s[np.isfinite(scans.sensor_time_s)]) * 1e6))
    alignment = make_alignment(scans, {
        "run_id": run.name, "evidence": evidence,
        "valid_realtime_ns": (usable_start * 1000, (end + 1_000_000) * 1000),
        "lidar_native_to_realtime_offset_ns": 0,
    }, run.name)
    # Exclude scan segments whose receive/transmit timing fails the independent sanity check.
    same_epoch = np.isfinite(scans.host_time_s)
    if not same_epoch.any():
        raise ValueError("LiDAR transmit and host clocks have no consistent same-epoch interval")
    alignment = replace(alignment, quality="reconstructed field timing",
                        center_s=np.where(same_epoch, alignment.center_s, np.nan),
                        beam_s=np.where(same_epoch[:, None], alignment.beam_s, np.nan))

    indexed_pts = {}
    for record in relative_frames:
        if record.timing_valid and record.frame_id < len(metadata):
            native = metadata[record.frame_id].get("SensorTimestamp")
            if type(native) is int:
                indexed_pts[record.frame_id] = 1000 * ((native - stamp0_ns) / NS - record.time_s)
    agreement_ms = [abs(error) for error in indexed_pts.values() if abs(error) <= 3]
    valid_prefix = [i for i, error in indexed_pts.items() if abs(error) <= 3]
    last_match = max(valid_prefix, default=-1)
    max_indexed = max(indexed_pts, default=-1)
    native_stamps = [row.get("SensorTimestamp") for row in metadata]
    expected_step_s = 1 / settings["fps"]
    metadata_cadence = (np.diff(native_stamps) / NS
                        if all(type(n) is int for n in native_stamps) else np.array([]))
    trust_tail = (len(relative_frames) - len(metadata) in (0, 1) and
                  all(f.frame_id == i for i, f in enumerate(relative_frames)) and
                  last_match >= 19 and len(valid_prefix) == last_match + 1 and
                  max_indexed <= last_match + 1 and len(metadata_cadence) > 0 and
                  np.all(abs(metadata_cadence - expected_step_s) <= 0.08 * expected_step_s))

    frames = []
    recovered = 0
    for record in relative_frames:
        index = record.frame_id
        row = metadata[index] if index < len(metadata) else {}
        native, exposure = row.get("SensorTimestamp"), row.get("ExposureTime")
        stamp = np.nan
        indexed_match = abs(indexed_pts.get(index, np.inf)) <= 3
        suffix_match = trust_tail and index > last_match
        if (indexed_match or suffix_match) and type(native) is int and isinstance(exposure, (int, float)):
            center_us = wall0_us + (native - 500 * exposure + center_delay_ns) / 1000
            if begin <= center_us <= end:
                common_ns = native + wall0_us * 1000 - alignment.reference_realtime_ns
                stamp = (common_ns - 500 * exposure + center_delay_ns) / NS
                recovered += int(suffix_match)
        frames.append(replace(record, time_s=stamp, timing_valid=np.isfinite(stamp),
                              timing_source="IMX219 native timestamp on reconstructed Pi journal clock"))
    if sum(frame.timing_valid for frame in frames) < 4:
        raise ValueError("legacy JPEG indices, PTS and same-index camera metadata do not agree")
    diagnostics = {
        "source": str(journal), "boot_id": anchors[0][2], "clock_anchor_count": len(anchors),
        "wall_minus_monotonic_us": wall0_us, "anchor_offset_spread_us": int(np.ptp(offset)),
        "matched_metadata_frames": len(agreement_ms), "native_metadata_records": len(metadata),
        "recovered_native_tail_frames": recovered,
        "timed_jpegs": sum(frame.timing_valid for frame in frames),
        "metadata_pts_max_abs_ms": max(agreement_ms), "assumed_camera_line_time_us": line_time_us,
        "native_cadence_fps": float(1 / np.median(metadata_cadence)) if len(metadata_cadence) else None,
        "extra_camera_offset_ms": extra_offset_ms,
        "packet_timing_supported_scans": int(np.isfinite(alignment.center_s).sum()),
    }
    return frames, alignment, diagnostics
