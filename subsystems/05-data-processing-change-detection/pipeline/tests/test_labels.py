from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from findings.labels import Labels
from findings.score import score_labels
from findings.spatial import line, rectangle


class LabelsTests(unittest.TestCase):
    def test_labels_survive_rerun_and_splits_stay_disjoint(self):
        with TemporaryDirectory() as temporary:
            labels = Labels(Path(temporary), "capture", {"local_upper_left_corner_xy_m": [0, 4],
                                                           "width_px": 1200, "height_px": 400, "pixel_size_m": .01})
            first = labels.add({"kind": "window", "split": "held_out",
                                "points": [[0, 0], [4, 0], [4, 2.5], [0, 2.5]]})[0]["id"]
            labels.add({"kind": "crack", "window_id": first, "points": [[.5, .4], [2.5, .4]]})
            with self.assertRaisesRegex(ValueError, "disjoint"):
                labels.add({"kind": "window", "points": [[1, 0], [5, 0], [5, 3], [1, 3]]})
            rows = labels.add({"kind": "window", "points": [[5, 0], [9, 0], [9, 3], [5, 3]]})
            self.assertEqual(len(rows), 3)
            self.assertEqual(labels.read(), rows)
            self.assertEqual(labels.path.name, "capture.jsonl")

    def test_held_out_length_precision_recall_and_network_iou(self):
        window = {"id": "L1", "kind": "window", "split": "held_out", "geometry_local_m": rectangle((0, 0, 4, 3))}
        truth = {"id": "L2", "window_id": "L1", "kind": "crack",
                 "geometry_local_m": line(np.array([[0., 1.], [2., 1.]]))}
        network = {"id": "L3", "window_id": "L1", "kind": "crack_network",
                   "geometry_local_m": rectangle((2, 1, 3, 2))}
        items = [{"finding_id": "F-1", "status": "confirmed", "type": "crack",
                  "geometry_local_m": line(np.array([[-1., 1.], [1., 1.]]))},
                 {"finding_id": "F-2", "status": "confirmed", "type": "crack",
                  "geometry_local_m": line(np.array([[1., 2.5], [2., 2.5]]))},
                 {"finding_id": None, "status": "rejected", "type": "crack", "primary_reason": "MOSAIC_SEAM",
                  "geometry_local_m": line(np.array([[1., 1.], [2., 1.]]))},
                 {"finding_id": "F-3", "status": "confirmed", "type": "crack_network",
                  "geometry_local_m": rectangle((2, 1, 2.5, 2))}]
        report = score_labels([window, truth, network], items)
        self.assertAlmostEqual(report["precision"], .50, delta=.01)
        self.assertAlmostEqual(report["recall"], .50, delta=.01)
        self.assertAlmostEqual(report["windows"][0]["networks"][0]["iou"], .50, delta=.01)
        self.assertAlmostEqual(report["windows"][0]["loss_m_by_reason"]["MOSAIC_SEAM"], 1., delta=.03)
        self.assertIsNone(score_labels([window, truth, network], items, "development")["recall"])
