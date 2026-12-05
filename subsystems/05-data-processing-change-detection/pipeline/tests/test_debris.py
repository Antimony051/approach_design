from types import SimpleNamespace
import unittest

import numpy as np

from findings.canvas import Grid
from findings.context import Context, matching_debris
from findings.geometry import Refit
from findings.spatial import Footprint


class DebrisTests(unittest.TestCase):
    def test_raised_outline_requires_coverage_and_coincident_boundary(self):
        grid = Grid(-.05, .1, .01, 24, 24)
        mask = np.zeros(grid.shape, bool)
        mask[6:14, 6:14] = True
        footprint = Footprint(grid, mask)
        shape = footprint.outline()
        fit = Refit(shape, [0., 0., .015], footprint=footprint)
        canvas = SimpleNamespace(image=np.full((*grid.shape, 4), (99, 99, 99, 255), np.uint8), grid=grid)
        ring = np.asarray(shape["coordinates"][0])
        bigger = (ring - ring.mean(axis=0)) * 2.5 + ring.mean(axis=0)
        context = Context([], [], None, {"status": "verified"}, None, [bigger])
        self.assertIsNone(matching_debris(canvas, context, fit))
        context.debris = [ring]
        detail = matching_debris(canvas, context, fit)
        self.assertEqual(detail["source"], "color debris mask")
        self.assertGreaterEqual(detail["footprint_fraction"], .5)
        self.assertGreaterEqual(detail["outline_fraction_within_15mm"], .5)
