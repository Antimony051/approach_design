from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from findings.canvas import load_canvas
from findings.rate import read_profile
from findings.slope import slope_windows
from tests.test_findings import write_replay


class SlopeTests(unittest.TestCase):
    def test_plane_windows_measure_slope_and_keep_tilt_uncertainty(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "replay"
            count, arrays = write_replay(path)
            xyz = arrays["points_xyz_m"]
            xyz[:, 2] = .14 * xyz[:, 0] + .03 * xyz[:, 1]
            np.savez_compressed(path / "returns.npz", **arrays, pose_withheld=arrays["sweep_index"] % 5 == 2,
                                foreground_risk=np.zeros(count, bool), sensor_cross_m=xyz[:, 1])
            items, layers, summary = slope_windows(load_canvas(path), [], read_profile("pavement-ltpp"))
            self.assertEqual(set(layers), {"30", "60", "120"})
            self.assertAlmostEqual(summary["60"]["median_percent"], np.hypot(14., 3.), delta=.15)
            self.assertEqual(len(items), 1)
            self.assertTrue(items[0].fit.measurements["slope_percent"]["approximate"])
            self.assertGreaterEqual(items[0].fit.measurements["slope_percent"]["uncertainty"], 1.75)
            self.assertTrue(items[0].fit.section["distance_mm"])
