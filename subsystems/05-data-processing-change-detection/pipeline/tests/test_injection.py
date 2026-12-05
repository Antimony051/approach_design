import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import cv2
import numpy as np

from findings.canvas import Grid, load_canvas, sha256
from findings.inject import deform, inject, raster_marks, targets
from findings.score import score_injection


class InjectionTests(unittest.TestCase):
    def test_ten_controls_are_deterministic_and_preserve_source_sweeps(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            original = root / "replay"
            original.mkdir()
            grid = Grid(0, 3, .005, 800, 600)
            (original / "metrics.json").write_text(json.dumps({"raster": {
                "run": "synthetic", "raster_size_px": [grid.width, grid.height],
                "pixel_size_m": grid.step, "local_bounds_edges_m": [0, 0, 4, 3]}}))
            cv2.imwrite(str(original / "orthomosaic.png"), np.full((*grid.shape, 4), 255, np.uint8))
            x, y = np.meshgrid(np.arange(0, 4, .012), np.arange(0, 3, .010), indexing="ij")
            sweep = np.repeat(np.arange(len(x)), x.shape[1])
            xyz = np.column_stack((x.ravel(), y.ravel(), np.zeros(x.size))).astype(np.float32)
            held = sweep % 5 == 2
            arrays = {"points_xyz_m": xyz, "sweep_index": sweep, "pose_withheld": held,
                      "intensity": np.ones(x.size), "surface_candidate": np.ones(x.size, bool),
                      "operator_corridor": np.zeros(x.size, bool), "sensor_cross_m": y.ravel(),
                      "acquisition_time_s": sweep * .02 + y.ravel() * .00001}
            np.savez_compressed(original / "returns.npz", **arrays)
            source_hash = sha256(original / "returns.npz")
            canvas = load_canvas(original)
            one = list(targets(canvas, 12, 10))
            self.assertEqual(one, list(targets(canvas, 12, 10)))
            self.assertIn("crack_network", [r["type"] for r in one])
            change = deform(arrays, one)[:, 2]
            self.assertTrue((change[held] > 0).any())
            self.assertTrue((change[~held] < 0).any())
            records = inject(original, root / "injected", root / "truth.jsonl", 12, 10, with_camera=False)
            self.assertEqual(len(records), 10)
            self.assertEqual(sha256(original / "returns.npz"), source_hash)
            final = load_canvas(root / "injected").returns
            np.testing.assert_array_equal(final.held, held)
            self.assertGreater(np.count_nonzero(final.xyz[:, 2]), 100)

    def test_oblique_motion_and_width_are_applied_in_linear_light(self):
        image = np.full((60, 90, 3), 180, np.uint8)
        bar = np.array([[20, 29], [70, 29], [70, 31], [20, 31]])
        raster_marks(image, [(bar, .60)], .8, [0, 4])
        self.assertLess(int(image[30, 45, 0]), 165)
        self.assertLess(int(image[33, 45, 0]), 180)
        self.assertEqual(int(image[38, 45, 0]), 180)

    def test_scoring_counts_findings_and_signed_errors(self):
        truth = [{"truth_id": "I-1", "type": "depression", "centroid_local_m": [0, 0],
                  "amplitude_mm": 15., "size_m": [.10, .10]}]
        record = {"type": "depression", "finding_id": "F-1", "status": "confirmed",
                  "centroid_local_m": [.01, 0, 0], "measurements": {"depth_p95_mm": {"value": 13.}}}
        report = score_injection(truth, [record, {**record, "status": "unconfirmed", "finding_id": "F-2"}])
        self.assertEqual(report["controls"][0]["matching_findings"], 2)
        self.assertEqual(report["controls"][0]["errors"], {"centroid_m": .01, "amplitude_mm": -2.})
