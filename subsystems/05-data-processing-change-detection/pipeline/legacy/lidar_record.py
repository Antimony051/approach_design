#!/usr/bin/env python3
"""Record raw picoScan UDP scan data into a session folder.

Usage (on the Pi): python3 lidar_record.py [--seconds 10] [--label bench-orientation] [--keep-running] [--port 2115] [--ip 192.168.0.1]

Creates /home/pavewatch/data/sessions/<YYYY-MM-DD_HH-MM-SS>_<label>_<seconds>s/ (the hand-off data folder, kept apart from the collection code) containing:
  raw.bin          records of  <u64 recv_time_ns (CLOCK_REALTIME)><u32 length><payload>
  config_before.txt / config_after.txt   read-only CoLa-A snapshots of the sensor
  summary.json     counts, rates, inter-arrival stats, checksum
The sensor only measures while recording: the recorder starts the measurement ('sMN LMCstartmeas'), switches the
UDP output on, waits up to 8 s for the first packet (motor spin-up; the wait is reported as 'first packet after X s' and
stored as first_packet_wait_s in summary.json), and records the requested number of seconds counted FROM THE FIRST PACKET.
Afterwards it always switches the output off and, unless --keep-running is given, stops the measurement
('sMN LMCstopmeas') so the sensor cools down between recordings. Service login from ~/LIDAR_CREDENTIALS.txt; a setting
change is applied with 'sMN Run'. These states are temporary: a sensor power cycle starts measuring again by itself.
"""
import argparse
import datetime
import hashlib
import json
import os
import socket
import statistics
import struct
import sys
import time

VARS = ["DeviceIdent", "SerialNumber", "FirmwareVersion", "OrdNum", "SCdevicestate",
        "ScanDataEnable", "ScanDataEthSettings", "ScanDataFormat", "LMPscancfg",
        "EIIpAddr", "TSCRole", "TSCTCSrvAddr"]


def cola(ip, cmd, timeout=3.0):
    s = socket.create_connection((ip, 2111), timeout)
    s.settimeout(timeout)
    s.sendall(b"\x02" + cmd.encode() + b"\x03")
    try:
        d = s.recv(4096)
    except OSError as e:
        d = repr(e).encode()
    s.close()
    return d.replace(b"\x02", b"").replace(b"\x03", b"").decode("latin1")


def set_stream(ip, on, stop_measurement=True):
    """Start/stop the sensor for a recording. Needs the Service login in ~/LIDAR_CREDENTIALS.txt (one connection).
    on=True : login, sMN LMCstartmeas, sWN ScanDataEnable 1, sMN Run.
    on=False: login, sWN ScanDataEnable 0, sMN Run, then (if stop_measurement) login again and sMN LMCstopmeas.
    A ScanDataEnable change only takes effect after 'sMN Run' (SICK: values are activated after log out / re-entering
    Run mode); Run also drops the user level, so the login is repeated before LMCstopmeas.
    Returns all replies joined with ' | '."""
    import re
    txt = open(os.path.expanduser("~/LIDAR_CREDENTIALS.txt")).read()
    pw = re.search(r"^password:\s*(.+?)\s*$", txt, re.M).group(1)
    wd = struct.unpack("<4I", hashlib.md5(pw.encode()).digest())  # CoLa-A hash: MD5, XOR of 4 LE words
    h = "%08X" % (wd[0] ^ wd[1] ^ wd[2] ^ wd[3])
    s = socket.create_connection((ip, 2111), 3)
    s.settimeout(3)

    def q(c):
        s.sendall(b"\x02" + c.encode() + b"\x03")
        return s.recv(4096).replace(b"\x02", b"").replace(b"\x03", b"").decode("latin1")

    login = "sMN SetAccessMode 4 " + h
    if on:
        replies = [q(login), q("sMN LMCstartmeas"), q("sWN ScanDataEnable 1"), q("sMN Run")]
        if not replies[1].startswith("sAN"):
            print("WARNING: LMCstartmeas was not acknowledged:", replies[1], file=sys.stderr)
    else:
        replies = [q(login), q("sWN ScanDataEnable 0"), q("sMN Run")]
        if stop_measurement:
            replies += [q(login), q("sMN LMCstopmeas")]
            if not replies[-1].startswith("sAN"):
                print("WARNING: LMCstopmeas was not acknowledged:", replies[-1], file=sys.stderr)
    s.close()
    return " | ".join(replies)


def snapshot(ip, path):
    with open(path, "w") as f:
        f.write(f"# {datetime.datetime.now().isoformat()}\n")
        for v in VARS:
            f.write(f"{v} -> {cola(ip, 'sRN ' + v)}\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=10)
    ap.add_argument("--port", type=int, default=2115)
    ap.add_argument("--ip", default="192.168.0.1")
    ap.add_argument("--label", default="", help="short description for the folder name, e.g. bench-orientation")
    ap.add_argument("--out", default="/home/pavewatch/data/sessions")
    ap.add_argument("--keep-running", action="store_true",
                    help="leave the sensor measuring after the recording (default: stop it so it cools down)")
    a = ap.parse_args()

    # readable and software-safe: 2026-11-16_19-28-51_<label>_60s (digits, lowercase letters, - and _ only)
    import re
    label = re.sub(r"[^a-z0-9]+", "-", a.label.lower()).strip("-")
    name = "_".join(p for p in (datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S"), label, "%gs" % a.seconds) if p)
    sess = os.path.join(a.out, name)
    os.makedirs(sess)
    print("session:", sess)
    snapshot(a.ip, os.path.join(sess, "config_before.txt"))

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    sock.bind(("0.0.0.0", a.port))
    sock.settimeout(1.0)

    times, sizes, srcs = [], [], {}
    first = None
    enable_reply = disable_reply = None
    t_start = t_end = None
    first_wait = None
    try:
        enable_reply = set_stream(a.ip, True)
        print("enable ->", enable_reply)
        t_enable = time.time()
        # wait up to 8 s for the first packet (motor spin-up); the timed recording starts at that packet
        pending = None
        while time.time() - t_enable < 8.0:
            try:
                pending = sock.recvfrom(65535) + (time.time_ns(),)
                break
            except socket.timeout:
                continue
        if pending is not None:
            first_wait = round(time.time() - t_enable, 3)
            print("first packet after %.2f s" % first_wait)
        else:
            print("WARNING: no packet within 8 s of enabling the stream; recording anyway", file=sys.stderr)
        t_start = time.time()
        deadline = t_start + a.seconds
        with open(os.path.join(sess, "raw.bin"), "wb") as raw:
            while pending is not None or time.time() < deadline:
                if pending is not None:
                    data, src, t = pending
                    pending = None
                else:
                    try:
                        data, src = sock.recvfrom(65535)
                    except socket.timeout:
                        continue
                    t = time.time_ns()
                raw.write(struct.pack("<QI", t, len(data)) + data)
                times.append(t)
                sizes.append(len(data))
                srcs[src[0]] = srcs.get(src[0], 0) + 1
                if first is None:
                    first = data[:64].hex()
        t_end = time.time()
    finally:
        disable_reply = set_stream(a.ip, False, stop_measurement=not a.keep_running)
        print("disable ->", disable_reply)
        snapshot(a.ip, os.path.join(sess, "config_after.txt"))

    gaps = [(b - x) / 1e6 for x, b in zip(times, times[1:])]  # ms
    summary = {
        "session": sess,
        "seconds_requested": a.seconds,
        "wall_seconds": round((t_end or t_start) - t_start, 3) if t_start else None,
        "packets": len(times),
        "bytes": sum(sizes),
        "sources": srcs,
        "packet_size_min_mean_max": [min(sizes), round(statistics.mean(sizes), 1), max(sizes)] if sizes else None,
        "packets_per_second": round(len(times) / ((t_end - t_start) or 1), 2) if t_start else None,
        "gap_ms_mean_p95_max": [round(statistics.mean(gaps), 3),
                                round(sorted(gaps)[int(0.95 * (len(gaps) - 1))], 3),
                                round(max(gaps), 3)] if gaps else None,
        "first_packet_hex_64B": first,
        "first_packet_wait_s": first_wait,
        "measurement_left_running": bool(a.keep_running),
        "enable_reply": enable_reply,
        "disable_reply": disable_reply,
        "raw_sha256": hashlib.sha256(open(os.path.join(sess, "raw.bin"), "rb").read()).hexdigest(),
    }
    with open(os.path.join(sess, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)
    # per-session checksums, so a pipeline can verify a copy with: sha256sum -c SHA256SUMS
    with open(os.path.join(sess, "SHA256SUMS"), "w") as f:
        for name in sorted(os.listdir(sess)):
            if name != "SHA256SUMS":
                f.write(f"{hashlib.sha256(open(os.path.join(sess, name), 'rb').read()).hexdigest()}  {name}\n")
    # one line per session in the data index, so pipeline users can find and verify runs
    try:
        index = os.path.join(os.path.dirname(os.path.abspath(a.out)), "INDEX.csv")
        new = not os.path.exists(index)
        with open(index, "a") as f:
            if new:
                f.write("session,recorded_at,seconds,packets,bytes,raw_sha256\n")
            f.write(f"{os.path.basename(sess)},{datetime.datetime.now().isoformat(timespec='seconds')},"
                    f"{summary['wall_seconds']},{summary['packets']},{summary['bytes']},{summary['raw_sha256']}\n")
    except OSError as e:
        print("could not update INDEX.csv:", e)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    sys.exit(main())
