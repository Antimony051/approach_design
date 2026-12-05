import unittest

import numpy as np

from terrain_quality import normalize_intensity


class IntensityTests(unittest.TestCase):
    def test_angle_and_range_correction_preserves_material_ratio(self):
        rng = np.random.default_rng(13)
        angle, radius = np.meshgrid(np.deg2rad(np.linspace(-40., 40., 181)), np.linspace(1.8, 4.8, 240))
        angle, radius = angle.ravel(), radius.ravel()
        cross, down = radius * np.sin(angle), radius * np.cos(angle)
        intensity = 50000 * np.cos(angle) ** 1.3 * (2.5 / radius) ** 1.2
        intensity = (intensity * (1 + rng.normal(0, .015, len(angle)))).astype(np.float32)
        paint = (abs(angle-.2) < .03) & (abs(radius-2.5) < .2)
        intensity[paint] *= 1.7
        normalized, model = normalize_intensity(cross, down, intensity, ~paint)
        deviations = np.asarray([abs(row["normalized_median"]-1.) for row in model["bins"]])
        self.assertLess(deviations.max(), .10)
        self.assertAlmostEqual(np.median(normalized[paint]), 1.7, delta=.08)
        self.assertGreater(np.ptp([row["raw_median"] for row in model["bins"]]), 7000)
