"""Offline picoScan150 Compact timing and sensor-local pavement height.

Zero degrees is mounted down. Cross-track is positive toward positive azimuth,
and positive residual height is above the estimated surface below the sensor.
Data still needs a calibrated pose for crossfall, grade, or world elevations.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby
from pathlib import Path
import struct
import warnings
import zlib

import numpy as np


_RECORD = struct.Struct("<QI")
_HEADER = struct.Struct("<IIQQII")
_MODULE = struct.Struct("<QQIIIIQQffffI4B")
_MAGIC = 0x02020202


@dataclass
class Scans:
    scan_id: np.ndarray
    clock_segment: np.ndarray
    time_s: np.ndarray
    beam_time_s: np.ndarray
    sensor_time_s: np.ndarray
    host_time_s: np.ndarray
    host_receive_time_s: np.ndarray  # scans x segments, CLOCK_REALTIME receipt
    angle_deg: np.ndarray
    range_echoes_m: np.ndarray  # scans x angles x recorded echoes
    rssi_echoes: np.ndarray  # same shape, NaN where the channel is absent
    quality: np.ndarray  # unmodified Compact properties byte
    cross_m: np.ndarray
    down_m: np.ndarray
    valid: np.ndarray
    diagnostics: dict

    @property
    def range_m(self):
        return self.range_echoes_m[..., 0]

    @property
    def rssi(self):
        return self.rssi_echoes[..., 0]

    @property
    def beam_sensor_time_s(self):
        return self.sensor_time_s[:, None] + (self.beam_time_s - self.time_s[:, None])

    @property
    def beam_host_time_s(self):
        slopes = np.asarray(self.diagnostics["host_map_slopes"])[self.clock_segment]
        return self.host_time_s[:, None] + slopes[:, None] * (self.beam_time_s - self.time_s[:, None])


@dataclass
class HeightReference:
    depth_m: np.ndarray
    uncertainty_m: np.ndarray
    status: np.ndarray
    slope: np.ndarray
    center_depth_m: np.ndarray


@dataclass
class Surface:
    height_raw_m: np.ndarray
    height_row_m: np.ndarray
    height_corrected_m: np.ndarray
    height_beam_compensated: np.ndarray
    station_m: np.ndarray
    station_center_m: np.ndarray
    cross_m: np.ndarray
    height_reference_m: np.ndarray
    height_uncertainty_m: np.ndarray
    height_status: np.ndarray
    near_mask: np.ndarray
    analysis_mask: np.ndarray


@dataclass
class _Packet:
    frame: int
    segment: int
    counter: int
    sender: int
    receive_ns: int
    transmit_us: int
    start_us: int
    stop_us: int
    angle_deg: np.ndarray
    elapsed_us: np.ndarray
    ranges_m: np.ndarray
    rssi: np.ndarray
    props: np.ndarray


@lru_cache(maxsize=16)
def _beam_dtype(echo_count, echo_flags, beam_flags):
    echo = [("distance", "<u2")]
    if echo_flags & 2:
        echo.append(("rssi", "<u2"))
    beam = [("echoes", np.dtype(echo), (echo_count,))]
    if beam_flags & 1:
        beam.append(("props", "u1"))
    if beam_flags & 2:
        beam.append(("azimuth", "<u2"))
    return np.dtype(beam)


def _read_packet(payload, receive_ns, angle_limit_deg, counts):
    if len(payload) < _HEADER.size:
        counts["malformed_packets"] += 1
        return
    magic, kind, counter, tx, version, module_size = _HEADER.unpack_from(payload)
    if magic == _MAGIC and kind != 1:
        counts["non_scan_packets"] += 1
        return
    if (magic != _MAGIC or version != 4 or
            len(payload) != _HEADER.size + module_size + 4 or module_size < _MODULE.size):
        counts["malformed_packets"] += 1
        return
    if zlib.crc32(payload[:-4]) != struct.unpack_from("<I", payload, len(payload) - 4)[0]:
        counts["crc_failures"] += 1
        return
    (seg, frame, sender, layers, n, echoes, start, stop, phi, theta_start,
     theta_stop, scale, next_size, _, echo_flags, beam_flags, _) = _MODULE.unpack_from(
        payload, _HEADER.size
    )
    metadata = (phi, theta_start, theta_stop, scale)
    if (layers != 1 or next_size or not 1 <= echoes <= 3 or not n or abs(phi) > 1e-4
            or not echo_flags & 1 or echo_flags & ~3 or beam_flags & ~3
            or not np.all(np.isfinite(metadata)) or theta_stop < theta_start or scale <= 0):
        counts["unsupported_modules"] += 1
        return
    dtype = _beam_dtype(echoes, echo_flags, beam_flags)
    if module_size != _MODULE.size + n * dtype.itemsize:
        counts["malformed_packets"] += 1
        return
    beams = np.frombuffer(payload, dtype=dtype, count=n, offset=_HEADER.size + _MODULE.size)
    if beam_flags & 2:
        theta = (beams["azimuth"].astype(np.float64) - 16384) / 5215
        # Some picoScan segments contain padded slots beyond the metadata stop angle.
        last = int(np.argmin(abs(theta - theta_stop)))
        endpoint_error = max(abs(theta[0] - theta_start), abs(theta[last] - theta_stop))
        if endpoint_error > 0.0003 or np.any(np.diff(theta[:last + 1]) <= 0):
            counts["inconsistent_geometry_packets"] += 1
            return
    else:
        theta = np.linspace(theta_start, theta_stop, n)
        last = n - 1

    angle = np.rad2deg(theta[:last + 1])
    keep = abs(angle) <= angle_limit_deg + 0.006
    slots = np.flatnonzero(keep)
    # Record acquisition on the original beam index, including beams with no return.
    elapsed_us = np.full(slots.size, np.nan, dtype=np.float32)
    if (start > 0 and (start < stop or (last == 0 and start == stop)) and stop <= tx
            and stop - start < 500_000):
        elapsed_us = (slots * ((stop - start) / max(last, 1))).astype(np.float32)
    else:
        counts["invalid_timing_packets"] += 1
    samples = beams[slots]
    rssi = (samples["echoes"]["rssi"].astype(np.float32) if echo_flags & 2
            else np.full((slots.size, echoes), np.nan, dtype=np.float32))
    props = samples["props"] if beam_flags & 1 else np.zeros(slots.size, dtype=np.uint8)
    return _Packet(
        frame, seg, counter, sender, receive_ns, tx, start, stop, angle[keep].astype(np.float32),
        elapsed_us, samples["echoes"]["distance"].astype(np.float32) * (scale / 1000), rssi, props
    )


def _record_packets(raw_path, angle_limit_deg, counts):
    with Path(raw_path).open("rb") as source:
        while header := source.read(_RECORD.size):
            if len(header) < _RECORD.size:
                counts["truncated_records"] += 1
                break
            receive_ns, size = _RECORD.unpack(header)
            if not 0 < size <= 65_535:
                counts["invalid_record_lengths"] += 1
                break
            payload = source.read(size)
            if len(payload) < size:
                counts["truncated_records"] += 1
                break
            counts["records"] += 1
            packet = _read_packet(payload, receive_ns, angle_limit_deg, counts)
            if packet is not None:
                yield packet


def _clock_map(receipts, transmits, sensor_times, segments):
    """Estimate good same-epoch segments from receipt and transmit residuals."""
    host = np.full(sensor_times.shape, np.nan)
    slopes = []
    details = []
    for segment in np.unique(segments):
        selected = segments == segment
        tx = transmits[selected].ravel()
        receipt = receipts[selected].ravel()
        elapsed = tx - tx[0]
        offset = receipt - tx
        start = elapsed <= min(2, elapsed[-1] / 3)
        end = elapsed >= elapsed[-1] - min(2, elapsed[-1] / 3)
        offset_delta = np.quantile(offset[end], 0.1) - np.quantile(offset[start], 0.1)
        fit_span = float(np.median(elapsed[end]) - np.median(elapsed[start]))
        drift = float(offset_delta / fit_span) if fit_span > 0 else 0.0
        residual = offset - elapsed * drift
        baseline = float(np.quantile(residual, 0.1))
        spread = float(np.quantile(residual, 0.95) - np.quantile(residual, 0.05))
        usable = bool(
            len(tx) >= 12 and elapsed[-1] >= 0.4 and max(abs(offset).min(), abs(baseline)) < 0.05
            and abs(drift) < 0.005 and spread < 0.012 and np.all(np.diff(receipt) >= 0)
        )
        if usable:
            host[selected] = sensor_times[selected] + baseline + drift * (sensor_times[selected] - tx[0])
        slopes.append(1.0 + drift)
        details.append({
            "segment": int(segment),
            "usable_receive_clock_proxy": usable,
            "median_receive_minus_transmit_ms": float(np.median(offset) * 1e3),
            "relative_rate_difference_ppm": drift * 1e6,
            "receive_fit_90pct_spread_ms": spread * 1e3,
        })
    return host, slopes, details


def decode_scans(raw_path, *, angle_limit_deg=85.0):
    """Read legacy or collector v2 scan records with <u64 receipt ns, u32 length> framing.

    Supports single-layer Type 1 v4, one module per packet. A dominant stationary
    angular grid is kept. Partial/changed-layout frames are counted and omitted.
    Beam and center times in the native sensor clock derive from Compact endpoints.
    Relative time is stitched across resets for indexing, with continuity IDs for
    resets and gaps. Pi clock values are conservative arrival-derived proxies.
    """
    raw_path = Path(raw_path)
    if raw_path.is_dir():
        raw_path /= "raw.bin"
    if not 0 < angle_limit_deg <= 180:
        raise ValueError("angle_limit_deg must be in (0, 180]")
    counts = Counter()
    groups = []
    previous = None
    for _, group in groupby(_record_packets(raw_path, angle_limit_deg, counts), lambda p: p.frame):
        by_segment = {}
        for packet in group:
            if previous is not None:
                step = packet.counter - previous.counter
                if step > 1:
                    counts["missing_telegram_count"] += step - 1
                elif step <= 0:
                    counts["nonincreasing_telegram_count"] += 1
            previous = packet
            if packet.segment in by_segment:
                counts["duplicate_segments"] += 1
            else:
                by_segment[packet.segment] = packet
        layout = tuple(sorted(by_segment))
        groups.append((layout, [by_segment[i] for i in layout]))
    if not groups:
        raise ValueError(f"No supported Compact Type 1 v4 scan datagrams in {raw_path} ({dict(counts)})")
    layouts = Counter(layout for layout, _ in groups)
    expected = max(layouts, key=lambda layout: (len(layout), layouts[layout]))
    rows = []
    geometries = Counter()
    complete = []
    for layout, packets in groups:
        if layout != expected:
            counts["incomplete_scans"] += 1
            continue
        angle = np.concatenate([p.angle_deg for p in packets])
        echoes = packets[0].ranges_m.shape[1]
        if (not angle.size or angle[0] > 0 or angle[-1] < 0 or np.any(np.diff(angle) <= 0)
                or any(p.ranges_m.shape[1] != echoes or p.sender != packets[0].sender for p in packets)):
            counts["inconsistent_scans"] += 1
            continue
        geometry = (packets[0].sender, echoes, len(angle), round(float(angle[0]), 2), round(float(angle[-1]), 2))
        geometries[geometry] += 1
        complete.append((geometry, packets, angle))
    if not complete:
        raise ValueError(f"No consistent, nadir-containing scan grid in {raw_path} ({dict(counts)})")
    geometry = geometries.most_common(1)[0][0]
    grid = next(angle for key, _, angle in complete if key == geometry)
    for key, packets, angle in complete:
        if key != geometry or np.any(abs(angle - grid) > 0.03):
            counts["inconsistent_scans"] += 1
            continue
        base = packets[0].start_us
        offsets = np.concatenate([p.start_us - base + p.elapsed_us.astype(float) for p in packets])
        ordered_offsets = offsets[np.isfinite(offsets)]
        if (not len(ordered_offsets) or np.any(np.diff(ordered_offsets) <= 0)
                or ordered_offsets[-1] - ordered_offsets[0] > 500_000):
            counts["invalid_scan_timing"] += 1
            offsets[:] = np.nan
        center_us = np.interp(0.0, angle, offsets)
        if not np.isfinite(center_us):
            counts["center_time_fallback_scans"] += 1
            # Preserve geometry on scans with damaged timing. Receipt fallback is
            # used only to index those rows. No station or beam times are inferred.
            center_us = 0.0
            offsets[:] = np.nan
        rows.append((packets, angle, base, center_us, offsets))
    scan_id = np.array([packets[0].frame for packets, *_ in rows], dtype=np.int64)
    start_us = np.array([base for _, _, base, _, _ in rows], dtype=np.int64)
    center_offset_us = np.array([center for _, _, _, center, _ in rows])
    receipts = np.array([[p.receive_ns for p in packets] for packets, *_ in rows], dtype=np.int64) / 1e9
    transmits = np.array([[p.transmit_us for p in packets] for packets, *_ in rows], dtype=np.int64) / 1e6
    received_center = np.median(receipts, axis=1)
    scan_deltas = (np.diff(start_us) + np.diff(center_offset_us)) / 1e6
    receipt_deltas = np.diff(received_center)
    consecutive = np.diff(scan_id) == 1
    native_ok = np.array([np.isfinite(offsets).any() for *_, offsets in rows])
    good_delta = consecutive & (scan_deltas > 0) & (scan_deltas < 0.25)
    nominal = float(np.median(scan_deltas[good_delta])) if good_delta.any() else np.nan
    frame_period = nominal if np.isfinite(nominal) else 0.02
    frame_steps = np.diff(scan_id)
    reset = ((scan_deltas <= 0) | (frame_steps <= 0)
             | (scan_deltas > np.maximum(0.25, 4 * frame_steps * frame_period)))
    timed_pair = native_ok[1:] & native_ok[:-1]
    receive_jump = abs(scan_deltas - receipt_deltas) > 0.25
    discontinuity = (reset | receive_jump | ~timed_pair | ~consecutive
                     | (scan_deltas > max(0.08, 2.5 * frame_period)))
    clock_segment = np.r_[0, np.cumsum(discontinuity)]
    elapsed = np.where(reset | ~timed_pair, np.maximum(receipt_deltas, frame_period), scan_deltas)
    time_s = np.r_[0.0, np.cumsum(elapsed)]
    sensor_time_s = (start_us + center_offset_us) / 1e6
    sensor_time_s[~native_ok] = np.nan
    host_time_s, slopes, maps = _clock_map(receipts, transmits, sensor_time_s, clock_segment)
    relative_offsets = np.stack([(offsets - center) / 1e6 for _, _, _, center, offsets in rows])
    beam_time_s = time_s[:, None] + relative_offsets
    angle_deg = np.stack([angle for _, angle, *_ in rows])
    ranges = np.stack([np.concatenate([p.ranges_m for p in packets]) for packets, *_ in rows])
    rssi = np.stack([np.concatenate([p.rssi for p in packets]) for packets, *_ in rows])
    props = np.stack([np.concatenate([p.props for p in packets]) for packets, *_ in rows])
    radians = np.deg2rad(angle_deg)
    cross = ranges[..., 0] * np.sin(radians)
    down = ranges[..., 0] * np.cos(radians)

    first_receipt = min(p.receive_ns for p in groups[0][1])
    last_receipt = max(p.receive_ns for p in groups[-1][1])
    sweep_ms = 1e3 * (relative_offsets[:, -1] - relative_offsets[:, 0])
    timed_sweep_ms = sweep_ms[np.isfinite(sweep_ms)]
    diagnostics = {
        **{k: int(counts[k]) for k in (
            "records", "non_scan_packets", "malformed_packets", "crc_failures", "unsupported_modules",
            "inconsistent_geometry_packets", "invalid_timing_packets", "invalid_scan_timing",
            "truncated_records", "invalid_record_lengths", "missing_telegram_count",
            "nonincreasing_telegram_count", "duplicate_segments", "incomplete_scans",
            "inconsistent_scans", "center_time_fallback_scans",
        )},
        "sender_id": geometry[0],
        "scans": len(rows),
        "segments_per_scan": len(expected),
        "native_center_period_ms": nominal * 1e3 if np.isfinite(nominal) else None,
        "native_scan_hz": 1 / nominal if np.isfinite(nominal) else None,
        "native_transmit_span_s": groups[-1][1][-1].transmit_us / 1e6 - groups[0][1][0].transmit_us / 1e6,
        "receive_span_s": (last_receipt - first_receipt) / 1e9,
        "max_gap_native_s": float(max(scan_deltas, default=0)),
        "max_gap_receive_s": float(max(receipt_deltas, default=0)),
        "discontinuities": np.flatnonzero(discontinuity).astype(int).tolist(),
        "host_map_slopes": slopes,
        "host_maps": maps,
        "angle_crop_deg": angle_limit_deg,
        "beam_sweep_median_ms": float(np.median(timed_sweep_ms)) if timed_sweep_ms.size else None,
        "raw_beam_time_source": "Compact Type 1 segment acquisition endpoints interpolated by beam index",
    }
    return Scans(
        scan_id, clock_segment, time_s, beam_time_s, sensor_time_s, host_time_s, receipts, angle_deg,
        ranges, rssi, props, cross, down, ranges[..., 0] > 0, diagnostics
    )


def _row_median(values, mask):
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", "All-NaN slice encountered", RuntimeWarning)
        return np.nanmedian(np.where(mask, values, np.nan), axis=1)


def _time_runs(time_s, clock_segment, max_gap_s):
    split = np.r_[True, (np.diff(clock_segment) != 0) | (np.diff(time_s) <= 0)
                  | (np.diff(time_s) > max_gap_s)]
    return zip(np.flatnonzero(split), np.r_[np.flatnonzero(split)[1:], len(time_s)])


def estimate_height_reference(
        time_s, angle_deg, cross_m, down_m, valid, *, clock_segment=None,
        nadir_deg=4.0, shoulder_deg=24.0, max_gap_s=0.12, max_recovery_s=0.22):
    """Estimate nadir depth from independent left/right pavement returns.

    A central median wins when consistent with the shoulder surface. Opposing
    shoulder pairs guard against wide near clusters; a local temporal gate
    rejects large collapses in both the center and shoulders. Only short gaps
    bracketed by credible measurements are interpolated. A direct reference
    estimates platform height minus any change in the pavement below nadir.
    """
    time_s = np.asarray(time_s, dtype=float)
    down_m = np.asarray(down_m)
    cross_m = np.asarray(cross_m)
    angle_deg = np.broadcast_to(np.asarray(angle_deg), down_m.shape)
    clock_segment = np.zeros(len(time_s), dtype=int) if clock_segment is None else np.asarray(clock_segment)
    if not (0 < nadir_deg < shoulder_deg < 85):
        raise ValueError("Require 0 < nadir_deg < shoulder_deg < 85")
    if (down_m.ndim != 2 or cross_m.shape != down_m.shape or np.shape(valid) != down_m.shape
            or down_m.shape[0] != len(time_s) or clock_segment.shape != time_s.shape
            or not np.isfinite(time_s).all()):
        raise ValueError("Expected finite row times and matching scan-by-angle geometry")
    if not len(time_s):
        raise ValueError("No scan rows available for estimating sensor height")

    usable = np.asarray(valid, dtype=bool) & np.isfinite(cross_m) & (down_m > 0) & np.isfinite(down_m)
    center = usable & (abs(angle_deg) <= nadir_deg)
    center_depth = _row_median(down_m, center)
    center_mad = _row_median(abs(down_m - center_depth[:, None]), center)
    good_center = (center.sum(axis=1) >= 3) & (center_mad < np.maximum(0.035, 0.025 * center_depth))
    edges = np.linspace(nadir_deg, shoulder_deg, 5)
    candidates = []
    slopes = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        shoulders = (
            usable & (angle_deg >= lo) & (angle_deg < hi),
            usable & (angle_deg <= -lo) & (angle_deg > -hi),
        )
        right, left = [_row_median(down_m, side) for side in shoulders]
        xr, xl = [_row_median(cross_m, side) for side in shoulders]
        sr, sl = [
            _row_median(abs(down_m - h[:, None]), side)
            for h, side in zip((right, left), shoulders)
        ]
        dx = xr - xl
        with np.errstate(invalid="ignore", divide="ignore"):
            slope = (right - left) / dx
            nadir = (xr * left - xl * right) / dx
        believable = ((xr > 0) & (xl < 0) & (abs(slope) <= 0.45) & (nadir > 0)
                      & (sr <= np.maximum(0.035, 0.025 * right)) & (sl <= np.maximum(0.035, 0.025 * left))
                      & (shoulders[0].sum(axis=1) >= 3) & (shoulders[1].sum(axis=1) >= 3))
        candidates.append(np.where(believable, nadir, np.nan))
        slopes.append(slope)
    candidates = np.column_stack(candidates)
    slopes = np.column_stack(slopes)

    count = len(time_s)
    ref = np.full(count, np.nan)
    sigma = np.full(count, np.nan)
    cross_slope = np.full(count, np.nan)
    status = np.full(count, "missing", dtype="<U16")
    for i in range(count):
        values = candidates[i]
        finite = np.isfinite(values)
        if not finite.any():
            continue
        tol = np.maximum(0.055, 0.038 * values)
        support = abs(values[None, :] - values[:, None]) <= tol[:, None]
        vote = support.sum(axis=1)
        top = np.flatnonzero(finite & (vote == vote.max()))
        best = top[np.argmax(values[top])]
        matches = support[best]
        shoulder_depth = np.median(values[matches])
        center_matches = good_center[i] and abs(center_depth[i] - shoulder_depth) <= tol[best]
        if vote[best] < 2 and not center_matches:
            continue
        cross_slope[i] = np.median(slopes[i, matches])
        spread = 1.4826 * np.median(abs(values[matches] - shoulder_depth))
        sigma[i] = max(0.01, spread)
        if center_matches:
            ref[i] = center_depth[i]
            status[i] = "center"
            sigma[i] = max(sigma[i], 1.4826 * center_mad[i], abs(ref[i] - shoulder_depth))
        else:
            ref[i] = shoulder_depth
            status[i] = "shoulders"
            sigma[i] = max(sigma[i], 0.025)

    for start, end in _time_runs(time_s, clock_segment, max_gap_s):
        t = time_s[start:end]
        anchors = ref[start:end].copy()
        reject = []
        for i in np.flatnonzero(np.isfinite(anchors)):
            near_lo, inner_lo, inner_hi, near_hi = np.searchsorted(
                t, (t[i] - 0.36, t[i] - 0.05, t[i] + 0.05, t[i] + 0.36)
            )
            before = anchors[near_lo:inner_lo]
            after = anchors[inner_hi:near_hi]
            before = before[np.isfinite(before)]
            after = after[np.isfinite(after)]
            start_distance, stop_distance = t[i] - t[0], t[-1] - t[i]
            if min(start_distance, stop_distance) < 0.30:
                # At a boundary use the side with more time coverage to veto
                # a collapse. Filling still needs anchors on both sides.
                inward = after if start_distance < stop_distance else before
                levels = [np.quantile(inward, 0.60)] if inward.size >= 3 else []
            else:
                levels = [np.quantile(before, 0.60), np.quantile(after, 0.60)] if (
                    before.size >= 3 and after.size >= 3) else []
            if levels:
                low = min(levels)
                if anchors[i] < low - max(0.095, 0.095 * low):
                    reject.append(start + i)
        ref[reject] = np.nan
        sigma[reject] = np.nan
        cross_slope[reject] = np.nan
        status[reject] = "near_rejected"

        reliable = np.flatnonzero(np.isfinite(ref[start:end])) + start
        for a, b in zip(reliable[:-1], reliable[1:]):
            gap = time_s[b] - time_s[a]
            if b == a + 1 or gap > max_recovery_s:
                continue
            idx = np.arange(a + 1, b)
            ref[idx] = np.interp(time_s[idx], time_s[[a, b]], ref[[a, b]])
            cross_slope[idx] = np.interp(time_s[idx], time_s[[a, b]], cross_slope[[a, b]])
            sigma[idx] = max(sigma[a], sigma[b], 0.04) + abs(ref[b] - ref[a]) / 2
            status[idx] = "interpolated"
    return HeightReference(ref, sigma, status, cross_slope, center_depth)


def correct_surface(
        time_s, beam_time_s, angle_deg, cross_m, down_m, valid, *, clock_segment=None,
        station_at=None, station_times=None, station_beam_times=None, **reference_options):
    """Apply row/beam height correction and signed along-track translation.

    station_at accepts arrays of elapsed LiDAR seconds and returns station in
    metres, with NaN wherever it has no support. Alternate clock values can be
    supplied explicitly in station_times and station_beam_times. Beam time NaN
    permits row-height correction while leaving per-beam station unavailable.
    """
    time_s = np.asarray(time_s, dtype=float)
    beam_time_s = np.asarray(beam_time_s, dtype=float)
    if beam_time_s.shape != np.shape(down_m):
        raise ValueError("Beam times must match the scan-by-angle geometry")
    cross_m = np.asarray(cross_m)
    down_m = np.asarray(down_m)
    valid = np.asarray(valid, dtype=bool)
    clock_segment = np.zeros(len(time_s), dtype=int) if clock_segment is None else np.asarray(clock_segment)
    ref = estimate_height_reference(time_s, angle_deg, cross_m, down_m, valid,
                                    clock_segment=clock_segment, **reference_options)
    raw_height = np.where(valid, -down_m, np.nan)
    row_height = raw_height + ref.depth_m[:, None]
    height = row_height.copy()
    beam_compensated = np.zeros(height.shape, dtype=bool)
    for start, end in _time_runs(time_s, clock_segment, reference_options.get("max_gap_s", 0.12)):
        usable = np.isfinite(ref.depth_m[start:end])
        for a, b in _time_runs(time_s[start:end], ~usable, np.inf):
            lo, hi = start + a, start + b
            if not usable[a] or hi - lo < 2:
                continue
            t = time_s[lo:hi]
            sub = slice(max(start, lo - 1), min(end, hi + 1))
            beam_t = beam_time_s[sub]
            estimate = np.interp(beam_t, t, ref.depth_m[lo:hi], left=np.nan, right=np.nan)
            keep = valid[sub] & np.isfinite(estimate) & np.isfinite(ref.depth_m[sub, None])
            height[sub] = np.where(keep, raw_height[sub] + estimate, height[sub])
            beam_compensated[sub] |= keep

    # The side slope is used only to screen returns high above expected pavement.
    # It is never removed from height, since the scan cannot identify roll vs crossfall.
    compared_to_pavement = height - ref.slope[:, None] * cross_m
    near_limit = np.maximum(0.080, 0.080 * ref.depth_m)[:, None]
    near_mask = valid & (down_m > 0) & (compared_to_pavement > near_limit)
    analysis = valid & np.isfinite(height) & ~near_mask & (down_m > 0)
    if station_at is None:
        station_center = np.full(time_s.shape, np.nan)
        station = np.full(beam_time_s.shape, np.nan)
    else:
        center_clock = time_s if station_times is None else np.asarray(station_times)
        beam_clock = beam_time_s if station_beam_times is None else np.asarray(station_beam_times)
        station_center = np.full(time_s.shape, np.nan)
        station = np.full(beam_time_s.shape, np.nan)
        center_available = np.isfinite(center_clock)
        beam_available = np.isfinite(beam_time_s) & np.isfinite(beam_clock)
        station_center[center_available] = station_at(center_clock[center_available])
        station[beam_available] = station_at(beam_clock[beam_available])
    return Surface(raw_height, row_height, height, beam_compensated, station, station_center,
                   cross_m, ref.depth_m, ref.uncertainty_m, ref.status, near_mask, analysis)


def correct_scans(scans, *, station_at=None, station_clock="lidar", **reference_options):
    """Apply surface correction to decoded scans, with an optional station clock."""
    if station_clock == "lidar":
        center_times = np.where(np.isfinite(scans.sensor_time_s), scans.time_s, np.nan)
        beam_times = scans.beam_time_s
    elif station_clock == "sensor":
        center_times, beam_times = scans.sensor_time_s, scans.beam_sensor_time_s
    elif station_clock == "host":
        center_times, beam_times = scans.host_time_s, scans.beam_host_time_s
    else:
        raise ValueError("station_clock must be 'lidar', 'sensor', or 'host'")
    return correct_surface(scans.time_s, scans.beam_time_s, scans.angle_deg, scans.cross_m, scans.down_m,
                           scans.valid, clock_segment=scans.clock_segment, station_at=station_at,
                           station_times=center_times, station_beam_times=beam_times, **reference_options)
