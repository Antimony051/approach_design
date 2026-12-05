from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from capture_health import capture_health


class CaptureHealthTests(unittest.TestCase):
    def test_native_gaps_and_camera_drops_reach_the_replay_clock(self):
        with TemporaryDirectory() as temporary:
            run = Path(temporary)
            for name in ("camera", "lidar", "clock"):
                (run / name).mkdir()
            (run / "manifest.json").write_text(json.dumps({"quality_flags": ["pi_undervoltage_observed"],
                "workers": {"camera": {"camera_disk_queue_drops": 2, "encoder_queue_drops": 8}}}))
            (run / "camera/frames.jsonl").write_text(json.dumps({"metadata":
                {"Lux": 12., "AnalogueGain": 8., "ExposureTime": 9999, "FocusFoM": 420}}) + "\n")
            (run / "clock/anchors.jsonl").write_text(json.dumps({"valid_host_bracket": True, "clocks":
                {"CLOCK_MONOTONIC": {"realtime_minus_midpoint_ns": 10_000_000_000}}}) + "\n")
            events = [
                {"event": "lidar_receive_gap", "monotonic_ns": 1_950_000_000,
                 "last_receive_monotonic_ns": 1_500_000_000},
                {"event": "lidar_kernel_receive_gap", "monotonic_ns": 2_050_000_000, "gap_ns": 200_000_000}]
            (run / "lidar/health.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
            qa = capture_health(run, 11_000_000_000)
            self.assertEqual(qa["camera_medians"]["lux"], 12.)
            self.assertEqual(qa["camera_medians"]["focus_figure_of_merit"], 420.)
            self.assertEqual(qa["camera_drop_counts"], {"encoder_queue": 8, "disk_queue": 2})
            self.assertEqual(qa["warnings"], ["LOW_LIGHT"])
            self.assertEqual(len(qa["lidar_receive_gaps"]), 2)
            self.assertAlmostEqual(qa["lidar_receive_gaps"][0]["start_s"], .5)
            self.assertAlmostEqual(qa["lidar_gap_time_s"], .55)
