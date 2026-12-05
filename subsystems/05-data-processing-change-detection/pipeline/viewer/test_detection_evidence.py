"""Regression checks for the cue comparisons and unavailable coverage."""

from importlib.util import find_spec
import unittest

import numpy as np

from pavement.evidence_thresholds import default_thresholds
from pavement.lidar_evidence import lidar_evidence, lidar_proposals, lidar_responses


@unittest.skipUnless(find_spec("cv2"), "Camera evidence requires OpenCV")
class CameraEvidenceTests(unittest.TestCase):
    def test_lower_seed_can_admit_a_new_line_from_cached_responses(self):
        from pavement.camera_evidence import line_proposals, line_responses

        image = np.full((176, 176), 135, np.uint8)
        image[85:92, :] = 130
        raw = line_responses(image, np.ones(image.shape, bool), .003, (0, 0))
        defaults = default_thresholds("lines")
        initial = line_proposals(raw, .003, defaults)
        sensitive = line_proposals(raw, .003, {**defaults, "seed": 1.8})
        self.assertFalse(initial.labels[88, 88])
        self.assertTrue(sensitive.labels[88, 88])
        np.testing.assert_array_equal(initial.response, sensitive.response)

    def test_line_contrast_requires_two_flanks(self):
        from pavement.camera_evidence import line_evidence

        valid = np.ones((176, 176), bool)
        stripe = np.full(valid.shape, 135, np.uint8)
        stripe[85:92, :] = 105
        edge = np.full(valid.shape, 135, np.uint8)
        edge[88:] = 105
        line = line_evidence(stripe, valid, .003)
        shadow = line_evidence(edge, valid, .003)
        self.assertGreater(line.response[88, 88], 20.)
        self.assertLess(shadow.response[88, 88], 3.)
        self.assertTrue(line.labels[88, 88])
        self.assertEqual(line.fields["angle"][88, 88], 0.)

    def test_alpha_is_excluded_and_coarse_widths_are_skipped(self):
        from pavement.camera_evidence import line_evidence

        image = np.full((96, 96), 120, np.uint8)
        image[:, :32] = 0
        valid = image != 0
        result = line_evidence(image, valid, .0137)
        self.assertTrue(np.isnan(result.response[~valid]).all())
        self.assertLess(np.nanmax(result.response), .01)
        widths = result.fields["width"]
        self.assertEqual(set(widths[np.isfinite(widths)]), {40})

    def test_stable_regions_and_texture_have_independent_responses(self):
        from pavement.camera_evidence import mser_proposals, mser_responses, texture_proposals, texture_responses

        y, x = np.mgrid[:256, :256]
        dark = (x - 66) ** 2 + (y - 78) ** 2 < 23 ** 2
        bright = (x - 189) ** 2 + (y - 78) ** 2 < 23 ** 2
        image = np.full(x.shape, 125., np.float32) + .07 * x
        image[dark] -= 32
        image[bright] += 38
        valid = np.ones(image.shape, bool)
        valid[189:, :50] = False
        image[~valid] = 0
        regions = mser_responses(image.astype(np.uint8), valid, .003)
        defaults = default_thresholds("mser")
        stable = mser_proposals(regions, .003, defaults)
        self.assertLess(stable.response[78, 66], -20.)
        self.assertGreater(stable.response[78, 189], 25.)
        self.assertTrue(np.isnan(stable.response[~valid]).all())
        large = mser_proposals(regions, .003, {**defaults, "diameter": 250})
        self.assertFalse(large.proposals)
        np.testing.assert_array_equal(stable.response, large.response)

        rough = (x - 128) ** 2 + (y - 130) ** 2 < 31 ** 2
        image = np.where(rough, 130 + 24 * (1 - 2 * ((x + y) % 2)), 130).astype(np.uint8)
        raw = texture_responses(image, valid, .003, (0, 0), np.s_[:256, :256])
        defaults = default_thresholds("texture")
        texture = texture_proposals(raw, .003, defaults)
        self.assertGreater(texture.response[130, 128], 16.)
        self.assertTrue(texture.labels[130, 128])
        self.assertTrue(np.isnan(texture.response[~valid]).all())
        large = texture_proposals(raw, .003, {**defaults, "area": 10000})
        self.assertFalse(large.proposals)
        np.testing.assert_array_equal(texture.response, large.response)


class LidarEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.y, self.x = np.meshgrid(np.arange(.008, .57, .012),
                                    np.arange(.005, .57, .006), indexing="ij")
        height, width = self.x.shape
        self.sweep = np.repeat(np.arange(height), width)
        self.time = self.sweep * .02 + np.tile(np.arange(width), height) * 9e-6
        self.tile = {"size_px": 192, "pixel_size_m": .003, "local_upper_left_corner_xy_m": (0., 0.)}
        self.flat = 19 * self.x - 22 * self.y

    def evaluate(self, offset, keep=slice(None)):
        xyz = np.column_stack((self.x.ravel(), -self.y.ravel(), (self.flat + offset).ravel() / 1000))
        maps, _ = lidar_evidence(xyz[keep], self.sweep[keep], self.time[keep], self.tile)
        return maps

    def test_sign_and_unknown_support(self):
        feature = np.exp(-.5 * ((self.x - .27) ** 2 + (self.y - .30) ** 2) / .022 ** 2)
        for sign in (-1, 1):
            with self.subTest(sign=sign):
                result = self.evaluate(sign * 12 * feature)["relief"]
                self.assertGreater(sign * result.response[100, 90], 6.)
                self.assertTrue(result.labels[100, 90])
        gap = abs(self.x.ravel() - .27) > .035
        result = self.evaluate(0, gap)["relief"]
        self.assertTrue(np.isnan(result.response[100, 90]))
        self.assertEqual(result.coverage[100, 90], 0)
        self.assertFalse(result.proposals)

    def test_jump_uses_an_abrupt_difference_between_measured_returns(self):
        step = self.evaluate(17 * (self.x >= .3))["steps"]
        ramp = self.evaluate(170 * np.maximum(self.x - .3, 0))["steps"]
        band = np.s_[40:150, 97:104]
        self.assertGreater(np.nanmax(abs(step.response[band])), 14.)
        self.assertLess(np.nanmax(abs(ramp.response[band])), 3.)
        self.assertTrue(step.labels[band].any())
        self.assertFalse(ramp.labels[band].any())

    def test_each_lidar_signal_can_filter_footprints_by_sweep_support(self):
        rise = 14 * np.exp(-.5 * ((self.x - .17) ** 2 + (self.y - .30) ** 2) / .022 ** 2)
        height = self.flat + rise + 17 * (self.x >= .36)
        xyz = np.column_stack((self.x.ravel(), -self.y.ravel(), height.ravel() / 1000))
        raw, _ = lidar_responses(xyz, self.sweep, self.time, self.tile)
        for method in ("relief", "steps"):
            with self.subTest(method=method):
                defaults = default_thresholds(method)
                normal = lidar_proposals(raw, method, defaults)
                supported = lidar_proposals(raw, method, {**defaults, "sweeps": 1000})
                self.assertTrue(normal.proposals)
                self.assertFalse(supported.proposals)
                np.testing.assert_array_equal(normal.response, supported.response)
