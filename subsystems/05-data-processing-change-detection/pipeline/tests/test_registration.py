"""Check capture-name independence and local registration segmentation."""

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

import numpy as np

from alignment.registration import evaluate, registration_at, registered_times, segment_status, summarize_shift
from findings.canvas import load_canvas
from findings.context import registration_and_frames
from tests.test_findings import write_replay


class RegistrationTests(unittest.TestCase):
    def test_run_renaming_does_not_use_calibration_run_index(self):
        report = {"status": "verified", "residual_mm": 1.2,
                  "segments": [{"time_start_s": 0., "time_end_s": 4., "status": "verified"},
                               {"time_start_s": 4., "time_end_s": 9., "status": "unverified"}]}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            calibration = root / "calibration.json"
            calibration.write_text(json.dumps({"camera_intrinsics": {"camera_matrix_px": np.eye(3).tolist(),
                                            "distortion_k1_k2_p1_p2_k3": [0.] * 5},
                                            "T_camera_from_lidar_4x4_m": np.eye(4).tolist(),
                                            "field_refinement": {"runs": {"original": {"held_out": {"residual": {
                                                "image_right_mm": 10., "image_down_mm": 10.,
                                                "image_right_contrast": .01, "image_down_contrast": .01}}}}}}))
            reports = []
            for name in ("original", "renamed"):
                product = root / name
                write_replay(product)
                path = product / "metrics.json"
                metrics = json.loads(path.read_text())
                metrics["raster"]["run"] = name
                metrics["registration"] = report
                path.write_text(json.dumps(metrics))
                saved, _, _ = registration_and_frames(load_canvas(product), calibration, None)
                reports.append(saved)
            self.assertEqual(reports, [report, report])
            self.assertEqual(registration_at(reports[1], 6.)["status"], "unverified")
            np.testing.assert_array_equal(registered_times(reports[1], np.array([2., 4., 6.])), [True, False, False])

    def test_peak_contrast_and_residual_are_measured_separately(self):
        offsets = np.arange(-8., 9.)
        terms = np.ones((2, len(offsets), 4))
        terms[0, :, 0] = .1 + .28 * np.exp(-((offsets + 1.2) / 2.6) ** 2)
        terms[1, :, 0] = .1 + .20 * np.exp(-((offsets - .6) / 3.2) ** 2)
        found = summarize_shift(terms, offsets)
        self.assertEqual(found["status"], "verified")
        self.assertAlmostEqual(found["image_right_mm"], 1.2, delta=.1)
        self.assertAlmostEqual(found["image_down_mm"], -.6, delta=.1)
        terms[:, :, 0] = .1
        self.assertEqual(summarize_shift(terms, offsets)["status"], "unverified")

    def test_peak_on_the_search_limit_is_not_localized(self):
        offsets = np.arange(-8., 9.)
        terms = np.ones((2, len(offsets), 4))
        terms[0, :, 0] = .1 + .28 * np.exp(-((offsets + 1.2) / 2.6) ** 2)
        terms[1, :, 0] = .1 + .02 * offsets
        found = summarize_shift(terms, offsets)
        self.assertEqual(found["peak_at_search_limit"], ["image_down"])
        self.assertEqual(found["status"], "unverified")

    def test_run_status_follows_frames_in_verified_segments(self):
        segments = [{"status": "verified", "sampled_frames": 24}, {"status": "unverified", "sampled_frames": 13}]
        self.assertEqual(segment_status(segments), ("unverified", .6486))
        segments[1]["sampled_frames"] = 5
        self.assertEqual(segment_status(segments), ("verified", .8276))
        self.assertEqual(segment_status([]), ("unverified", 0.))

    def test_stored_measurements_are_reevaluated_with_the_fusion_margin(self):
        section = lambda residual, contrast, limits=(): {
            "residual_mm": residual, "minimum_peak_contrast": contrast, "peak_at_search_limit": list(limits),
            "sampled_frames": 10, "status": "unverified"}
        report = {"source": "replay_texture_correlation", "residual_mm": 3.3, "minimum_peak_contrast": .2,
                  "peak_at_search_limit": [], "status": "unverified",
                  "segments": [section(3.3, .21), section(4.9, .06), section(6.1, .3),
                               section(1., .3, ["image_down"]), section(2., .02)]}
        updated = evaluate(report)
        self.assertEqual([item["status"] for item in updated["segments"]],
                         ["verified", "verified", "unverified", "unverified", "unverified"])
        self.assertEqual(updated["verified_frame_share"], .4)
        self.assertEqual(updated["status"], "unverified")
        self.assertEqual(updated["pooled_status"], "verified")
        legacy = {"status": "verified", "residual_mm": 1.}
        self.assertIs(evaluate(legacy), legacy)
