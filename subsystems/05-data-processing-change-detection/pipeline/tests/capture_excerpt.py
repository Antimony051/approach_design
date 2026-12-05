"""Cut a short, self-consistent Collection V2 excerpt for replay smoke tests."""

import json
import os
from pathlib import Path
import shutil
import struct


RECORD = struct.Struct("<QI")
PADDING_NS = 1_500_000_000


def lines(path):
    with path.open(encoding="utf-8") as stream:
        return [line for line in stream if line.strip()]


def excerpt(capture, target, first_frame, frames):
    """Keep `frames` saved images from `first_frame` and the sensor records around them."""
    capture, target = Path(capture), Path(target)
    rows = lines(capture / "camera/frames.jsonl")[first_frame:first_frame + frames]
    if len(rows) < frames:
        raise ValueError("The capture is shorter than the requested excerpt.")
    stamps = [json.loads(row)["observed_realtime_ns"] for row in rows]
    lo, hi = min(stamps) - PADDING_NS, max(stamps) + PADDING_NS
    for folder in ("camera", "clock", "imu", "lidar"):
        (target / folder).mkdir(parents=True)
    for name in ("manifest.json", "camera/configuration.json", "clock/anchors.jsonl", "lidar/health.jsonl"):
        if (capture / name).is_file():
            shutil.copyfile(capture / name, target / name)
    (target / "camera/frames.jsonl").write_text("".join(rows), encoding="utf-8")
    for row in rows:
        image = json.loads(row)["image"]
        os.symlink((capture / image).resolve(), target / image)
    imu = [row for row in lines(capture / "imu/samples.jsonl") if lo <= json.loads(row)["recv_realtime_ns"] <= hi]
    (target / "imu/samples.jsonl").write_text("".join(imu), encoding="utf-8")
    kept = 0
    with (capture / "lidar/raw.bin").open("rb") as source, (target / "lidar/raw.bin").open("wb") as sink:
        while header := source.read(RECORD.size):
            if len(header) < RECORD.size:
                break
            received, size = RECORD.unpack(header)
            payload = source.read(size)
            if lo <= received <= hi:
                sink.write(header + payload)
                kept += 1
    if not imu or not kept:
        raise ValueError("The excerpt window has no IMU or LiDAR records.")
    return {"frames": frames, "imu_samples": len(imu), "lidar_records": kept}
