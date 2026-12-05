import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import cv2
import numpy as np

from findings.canvas import load_canvas
from findings.context import Context
from findings.coverage import build_coverage
from terrain_quality import incidence_curve, sweep_ground
from tests.test_findings import write_replay


class SurveyAreaTests(unittest.TestCase):
    def test_boundary_clearance_and_lidar_only_area(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            product, output = path / "replay", path / "results"
            write_replay(product)
            image = cv2.imread(str(product / "orthomosaic.png"), cv2.IMREAD_UNCHANGED)
            image[:, 140:, 3] = 0
            cv2.imwrite(str(product / "orthomosaic.png"), image)
            canvas = load_canvas(product)
            self.assertTrue(canvas.survey_contains([-.05, 0.]))
            self.assertFalse(canvas.survey_contains([-.02, 0.]))
            self.assertFalse(canvas.survey_contains([.05, 0.]))
            output.mkdir()
            result = build_coverage(canvas, Context([], [], None, {"status": "verified"}, None), False, output)
            self.assertGreater(result["lidar_only_area_m2"], .15)
            self.assertLess(result["surveyed_area_m2"], .42 * .72)
            self.assertGreater(result["lidar_image_union_area_m2"], result["surveyed_area_m2"])
            lidar_only = next(row for row in result["warnings"] if row["code"] == "LIDAR_ONLY_AREA")
            self.assertEqual(lidar_only["geometry_local_m"]["type"], "MultiPolygon")

    def test_incidence_bins_reflect_residual_scatter(self):
        rng = np.random.default_rng(343)
        cross = np.linspace(-1.7, 1.7, 317)
        x = np.tile(cross, 30)
        down = 2.4 + .03 * x + rng.normal(0, np.where(abs(x) > .9, .007, .001), len(x))
        returns = SimpleNamespace(sweep=np.repeat(np.arange(30), len(cross)), cross=x, down=down,
                                  candidate=np.ones(len(x), bool))
        model = incidence_curve(returns, sweep_ground(returns))
        edge = [row["scatter_mm"] for row in model["angle_bins"] if abs(row["angle_deg"]) > 25]
        self.assertGreater(min(edge), 1.5 * model["nadir_scatter_mm"])
