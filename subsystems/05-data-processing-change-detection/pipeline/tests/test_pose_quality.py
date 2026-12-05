import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from findings.canvas import load_canvas
from findings.context import Context
from findings.coverage import build_coverage
from terrain_quality import heldout_series
from tests.test_findings import write_replay


class PoseQualityTests(unittest.TestCase):
    def test_signed_mad_uses_one_second_windows(self):
        times = np.repeat([.2, 1.2, 3.2], 21)
        offsets = np.tile(np.arange(-10, 11) / 10, 3) * np.repeat([1., 2., 4.], 21)
        result = heldout_series(times, offsets + np.repeat([5., 10., -10.], 21))
        self.assertEqual([item["time_s"] for item in result], [.5, 1.5, 3.5])
        np.testing.assert_allclose([item["sigma_mm"] for item in result], np.array([1., 2., 4.]) * .7413)

    def test_frame_quality_marks_coverage_and_local_uncertainty(self):
        with TemporaryDirectory() as folder:
            run, output = Path(folder) / "replay", Path(folder) / "findings"
            write_replay(run)
            report_path = run / "metrics.json"
            report = json.loads(report_path.read_text())
            report["pose_quality"] = {"samples": [{"time_s": .5, "sigma_mm": 1.5},
                                                   {"time_s": 1.5, "sigma_mm": 5.5}]}
            report_path.write_text(json.dumps(report))
            with (run / "trajectory.csv").open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["camera_elapsed_s", "x_m", "y_m", "median_reprojection_error_px",
                                 "motion_prior_bridge"])
                writer.writerows([[0., -.28, 0., .9, 0], [1., 0., 0., 2.1, 0], [2., .28, 0., .9, 1]])
            canvas = load_canvas(run)
            self.assertAlmostEqual(canvas.pose_at(1.), 3.5)
            self.assertAlmostEqual(canvas.pose_at(4.), canvas.pose_mm)
            self.assertFalse(canvas.pose_low(.05))
            self.assertTrue(canvas.pose_low(1.1))
            self.assertTrue(canvas.pose_low(2.))
            output.mkdir()
            coverage = build_coverage(canvas, Context([], [], None, {"status": "verified"}, None), False, output)
            region = next(item for item in coverage["warnings"] if item["code"] == "POSE_LOW_CONFIDENCE")
            self.assertGreater(region["area_m2"], .2)
            self.assertLess(region["area_m2"], coverage["surveyed_area_m2"])
