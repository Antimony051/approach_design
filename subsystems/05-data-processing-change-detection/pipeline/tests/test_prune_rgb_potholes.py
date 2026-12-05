import unittest

import numpy as np

from experiments.prune_rgb_potholes import inspect
from findings.canvas import Grid


class PotholePruningTests(unittest.TestCase):
    def setUp(self):
        self.grid = Grid(0., 0., .003, 96, 96)
        self.mosaic = np.full((*self.grid.shape, 4), [82, 86, 88, 255], dtype=np.uint8)
        self.box = [30, 30, 66, 66]

    def test_keeps_compact_patch_and_warm_uniform_background(self):
        self.assertEqual(inspect(self.box, self.grid, self.mosaic)["reasons"], [])
        self.mosaic[:, :, :3] = [99, 114, 130]
        self.assertEqual(inspect(self.box, self.grid, self.mosaic)["reasons"], [])

    def test_pale_leaf_against_gray_pavement(self):
        self.mosaic[39:57, 40:56, :3] = [117, 130, 147]
        audit = inspect(self.box, self.grid, self.mosaic)
        self.assertLess(audit["warm_fraction"], .30)
        self.assertEqual(audit["reasons"], ["yellow_or_orange"])

    def test_tiny_thin_and_cut_off_boxes(self):
        audit = inspect([25, 42, 71, 49], self.grid, self.mosaic)
        self.assertEqual(audit["reasons"], ["too_small", "elongated"])
        self.mosaic[30:35, 30:66, 3] = 0
        self.assertEqual(inspect(self.box, self.grid, self.mosaic)["reasons"], ["image_edge_or_gap"])
