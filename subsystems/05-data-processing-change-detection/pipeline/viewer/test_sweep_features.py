"""Regression checks for shape classification and the sweep holdout."""

import unittest

import numpy as np

from pavement.sweep_features import detect_shapes


class SweepShapeTests(unittest.TestCase):
    def setUp(self):
        self.y, self.x = np.meshgrid(np.arange(-.25, .251, .013),
                                    np.arange(-.28, .281, .006), indexing="ij")
        rows, columns = self.x.shape
        self.sweep = np.repeat(np.arange(rows), columns)
        self.time = self.sweep * .02 + np.tile(np.arange(columns), rows) * 9e-6
        self.xy = np.column_stack((self.x.ravel(), self.y.ravel()))
        self.flat = 34 * self.x - 12 * self.y
        self.flat += np.random.default_rng(93).normal(0, .22, self.x.shape)
        self.compact = 10 * np.exp(-.5 * ((self.x - .02) ** 2 + (self.y + .03) ** 2) / .022 ** 2)

    def detect(self, displacement):
        return detect_shapes(self.xy, (self.flat + displacement).ravel(), self.sweep, self.time)

    def test_ordinary_grade(self):
        self.assertEqual(self.detect(0)["candidates"], [])

    def test_contrast_of_either_sign(self):
        for sign, kind in ((-1, "Dip"), (1, "Rise")):
            with self.subTest(kind=kind):
                matching = [c for c in self.detect(sign * self.compact)["candidates"]
                            if c["kind"] == kind and c["state"] == "held-out"]
                self.assertTrue(matching)
                closest = min(matching, key=lambda c: np.linalg.norm(np.subtract(c["xy_m"], [.02, -.03])))
                self.assertLess(np.linalg.norm(np.subtract(closest["xy_m"], [.02, -.03])), .015)
                self.assertGreater(sign * closest["height_mm"], 4)

    def test_discovery_only_signal_is_unresolved(self):
        discovery = (self.sweep % 3 != 2).reshape(self.x.shape)
        result = self.detect(self.compact * discovery)
        self.assertGreater(result["proposals"], 0)
        self.assertFalse(any(c["state"] == "held-out" for c in result["candidates"]))

    def test_step_and_ramp(self):
        step = self.detect(17 * (self.x > 0))["candidates"]
        self.assertEqual(step[0]["kind"], "Step")
        self.assertEqual(step[0]["state"], "held-out")
        self.assertAlmostEqual(abs(step[0]["height_mm"]), 17, delta=1.5)

        ramp = [c for c in self.detect(185 * np.maximum(self.x, 0))["candidates"] if c["state"] == "held-out"]
        self.assertTrue(ramp)
        self.assertEqual({c["kind"] for c in ramp}, {"Ramp"})
        self.assertIsNone(ramp[0]["height_mm"])

    def test_a_height_shift_between_sweeps_is_pose_ambiguous(self):
        candidates = self.detect(17 * (self.y > 0))["candidates"]
        self.assertTrue(any(c["kind"] == "Step" and c["state"] == "pose-ambiguous" for c in candidates))
        self.assertFalse(any(c["state"] == "held-out" for c in candidates))


if __name__ == "__main__":
    unittest.main()
