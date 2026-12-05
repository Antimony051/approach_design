import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from findings.associate import Hypothesis
from findings.canvas import load_canvas
from findings.decide import decision, geometry_checks
from findings.foreground import transient_outcome
from findings.geometry import Refit, measured, result, step_refit
from findings.observations import Observation
from findings.rate import read_profile
from findings.spatial import line
from terrain_quality import sweep_ground
from tests.test_findings import write_replay


class ForegroundTests(unittest.TestCase):
    def fit(self, raised):
        with TemporaryDirectory() as folder:
            product = Path(folder) / "replay"
            count, arrays = write_replay(product)
            xyz = arrays["points_xyz_m"]
            x, y = xyz[:, :2].T
            xyz[:, 2] = .006 * y + np.where(y >= 0, raised(x, y), 0.)
            np.savez_compressed(product / "returns.npz", **arrays,
                                pose_withheld=arrays["sweep_index"] % 5 == 2,
                                foreground_risk=np.zeros(count, bool), sensor_cross_m=y)
            canvas = load_canvas(product)
            boundary = line(np.array([[-.16, 0.], [.16, 0.]]))
            o = Observation("step", "sweep", "step", boundary, (0., 0.), 15.,
                            {"axis": [0., 1.], "width_m": .32})
            return step_refit(canvas, [o], 6.4)

    def test_curved_and_scattered_upper_side_fails_planarity(self):
        fit = self.fit(lambda x, y: .15 - .08 * (y / .15 - .45) ** 2 + .061 * np.sin(y * 265 + x * 37))
        self.assertEqual(fit.checks["planarity"], result("failed", "NON_PLANAR_SIDE"))

    def test_planar_15_mm_step_passes(self):
        fit = self.fit(lambda x, y: np.full_like(y, .015))
        self.assertEqual(fit.checks["planarity"], result("passed", "PLANAR_SIDES"))
        self.assertAlmostEqual(fit.measurements["step_height_mm"]["value"], 15, delta=.06)

    def test_step_amplitude_reaches_counterpart_and_foreground_is_primary(self):
        canvas = SimpleNamespace()
        context = SimpleNamespace(registration={"status": "verified"})
        profile = read_profile("pavement-ltpp")
        shape = line(np.array([[0., 0.], [.08, 0.]]))
        fit = Refit(shape, [.04, 0., .08],
                    {"max_step_height_mm": measured(80, "mm", 3., "Synthetic"),
                     "length_m": measured(.08, "m", .01, "Synthetic")},
                    checks={"planarity": result("failed", "NON_PLANAR_SIDE")})
        with (patch("findings.decide.reflection", return_value=result("passed", "CLEAR")),
              patch("findings.decide.ground_offset", return_value=78.),
              patch("findings.decide.transient_check", return_value=("failed", "FOREGROUND", {})),
              patch("findings.decide.visible_outline", return_value=True) as check):
            # A measurement footprint need not exist for a vertical step.
            fit.probe_xy = np.array([[.04, 0.]])
            fit.probe_z = np.array([.08])
            canvas.photo_fraction = lambda points: 1.
            context.operator = None
            geometry_checks(canvas, context, "vertical_step", fit)
        check.assert_called_once()
        status, reasons, primary = decision(Hypothesis("vertical_step", [], fit), profile)
        self.assertEqual((status, primary), ("rejected", "FOREGROUND"))
        self.assertIn("BELOW_FLOOR", reasons)

    def test_one_frame_foreground_and_two_agreeing_distant_views(self):
        rng = np.random.default_rng(332)
        pavement = rng.integers(80, 121, size=(48, 60, 3), dtype=np.uint8)
        blocked = pavement.copy()
        blocked[4:44, 4:56] = (29, 50, 31)
        mask = np.ones(pavement.shape[:2], bool)
        a, b = (pavement, mask), (blocked, mask)
        self.assertEqual(transient_outcome(b, [a, a], a)[:2], ("failed", "FOREGROUND"))
        self.assertEqual(transient_outcome(a, [a, a], a)[0], "passed")
        self.assertEqual(transient_outcome(b, [], a)[0], "unknown")

    def test_replay_retains_pavement_level_corridor_returns(self):
        cross = np.linspace(-1.7, 1.7, 257)
        obstacle = (cross > .1) & (cross < .25)
        down = 2.1 + cross * .08 - .14 * obstacle
        sample = SimpleNamespace(cross=cross, down=down, candidate=np.ones(len(down), bool),
                                 sweep=np.zeros(len(down), int))
        quality = sweep_ground(sample)
        np.testing.assert_array_equal(quality.risk, obstacle)
        self.assertLess(quality.scatter_mm, .10)
