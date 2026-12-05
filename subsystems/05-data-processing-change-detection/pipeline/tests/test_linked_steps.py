from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np

from findings.associate import step_groups
from findings.canvas import load_canvas
from findings.geometry import Refit, measured, result, step_refit
from findings.line_context import curb_context
from findings.observations import Observation
from findings.spatial import coordinates, line
from tests.test_findings import write_replay


def observation(index, path, magnitude=15.):
    tangent = path[1] - path[0]
    width = np.linalg.norm(tangent)
    normal = tangent[::-1] * [-1., 1.] / width
    return Observation(str(index), "sweep", "step", line(path), tuple(np.mean(path, axis=0)),
                       magnitude, {"width_m": width, "axis": normal.tolist(), "state": "held-out"})


class LinkedStepTests(unittest.TestCase):
    def test_curved_step_links_and_refits_along_arc(self):
        angle = np.linspace(-.61, .61, 7)
        curve = np.column_stack((np.sin(angle), 1. - np.cos(angle)))
        rows = [observation(i, curve[i:i+2]) for i in range(len(curve)-1)]
        groups = step_groups(rows)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0][0]), len(rows))
        with TemporaryDirectory() as folder:
            product = Path(folder) / "replay"
            write_replay(product)
            x, y = np.meshgrid(np.arange(-.75, .76, .009), np.arange(-.24, .41, .006), indexing="ij")
            z = .015 * (y > 1. - np.sqrt(1 - x ** 2))
            xyz = np.column_stack((x.ravel(), y.ravel(), z.ravel())).astype(np.float32)
            sweep = np.repeat(np.arange(len(x)), x.shape[1])
            np.savez_compressed(product / "returns.npz", points_xyz_m=xyz, sweep_index=sweep,
                                acquisition_time_s=sweep * .02 + y.ravel() * .001,
                                intensity=np.ones(len(xyz)), surface_candidate=np.ones(len(xyz), bool),
                                pose_withheld=sweep % 5 == 2, sensor_cross_m=y.ravel())
            canvas = load_canvas(product)
            fit = step_refit(canvas, groups[0][0], 6.4, groups[0][1])
            self.assertGreater(fit.measurements["length_m"]["value"], 1.15)
            self.assertAlmostEqual(fit.measurements["step_height_mm"]["value"], 15., delta=.8)
            self.assertEqual(fit.checks["planarity"]["state"], "passed")
            self.assertGreater(np.ptp(coordinates(fit.geometry)[:, 1]), .13)

    def test_straight_100_mm_curb_at_swath_edge(self):
        fit = Refit(line(np.array([[-.31, .43], [.31, .43]])), [0., .43, .05],
                    {"step_height_mm": measured(100., "mm", 2., "Synthetic"),
                     "length_m": measured(.62, "m", .02, "Synthetic")},
                    checks={"planarity": result("passed", "PLANAR_SIDES")})
        canvas = SimpleNamespace(travel_direction=lambda xy: np.array([0., 1.]),
                                 photo_fraction=lambda xy: float((xy[:, 1] < .4).mean()))
        self.assertTrue(curb_context(canvas, fit))
        fit.checks["foreground"] = result("failed", "FOREGROUND")
        self.assertFalse(curb_context(canvas, fit))
