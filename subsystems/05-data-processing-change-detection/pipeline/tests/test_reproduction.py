from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from findings.associate import associate_sweeps
from findings.canvas import load_canvas
from findings.context import Context
from findings.decide import refit_sweeps, status_for
from findings.geometry import compact_refit, withheld_plateau
from findings.observations import Observation, sweep_observations
from findings.rate import read_profile
from findings.spatial import rectangle
from tests.test_findings import write_replay


def patch(root, rng, sigma, depth=0.):
    count, arrays = write_replay(root)
    xyz = arrays["points_xyz_m"]
    x, y = xyz[:, :2].T
    xyz[:, 2] = rng.normal(0, sigma, count) - depth * ((abs(x) <= .04) & (abs(y) <= .04))
    np.savez_compressed(root / "returns.npz", **arrays, pose_withheld=arrays["sweep_index"] % 5 == 2,
                        foreground_risk=np.zeros(count, bool), sensor_cross_m=y)
    return load_canvas(root)


class ReproductionTests(unittest.TestCase):
    def test_20_seed_noise_control_never_exports_a_geometry_hypothesis(self):
        profile = read_profile("pavement-ltpp")
        context = Context([], [], None, {"status": "verified"}, None)
        with TemporaryDirectory() as temporary:
            for seed in range(20):
                canvas = patch(Path(temporary) / str(seed), np.random.default_rng(seed), .003)
                observations, _ = sweep_observations(canvas, profile, 2, 1)
                hypotheses = refit_sweeps(canvas, context, associate_sweeps(observations, context), profile)
                self.assertEqual([item for item in hypotheses if status_for(item, profile)[0] != "rejected"], [])

    def test_ten_mm_depression_reproduces_on_frozen_footprint(self):
        with TemporaryDirectory() as temporary:
            canvas = patch(Path(temporary) / "replay", np.random.default_rng(0), .001, .010)
            source = Observation("dep", "sweep", "dip", rectangle((-.04, -.04, .04, .04)), (0., 0.), 10.)
            fit = compact_refit(canvas, source, -1)
            self.assertEqual(fit.checks["held_out"]["code"], "HELD_OUT_REPRODUCED")
            self.assertAlmostEqual(fit.support["held_out_amplitude_mm"], 10., delta=1.5)
            self.assertGreater(fit.support["held_out_amplitude_mm"], 3 * fit.support["held_out_standard_error_mm"])

    def test_held_out_noise_extreme_is_not_reproduction(self):
        values = np.array([-2, 0, 1, 5, 8, -3, -2, -1, 1, 1, 4], float)
        inside = np.arange(len(values)) < 5
        amplitude, sem, accepted = withheld_plateau(values, inside, ~inside, 8.)
        self.assertLess(amplitude, 4.)
        self.assertGreater(sem, 0.)
        self.assertFalse(accepted)
