import unittest

import numpy as np

from findings.canvas import Grid
from findings.network import class_nms, detect, onnx_boxes


class RgbAdapterTests(unittest.TestCase):
    def test_box_projection_and_model_hash(self):
        grid = Grid(0., 1., .003, 75, 78)
        image = np.full((*grid.shape, 4), 150, np.uint8)
        rows = detect(grid, image, lambda _: np.array([[15, 20, 25, 30, .80, 3]]),
                      64, ["D00", "D10", "D20", "D40"], "supplied.onnx", "d"*64, gsds=[.005])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model_sha256"], "d"*64)
        self.assertEqual(rows[0]["type"], "pothole")
        self.assertEqual(rows[0]["bbox_xyxy"], [25.0, 33.3333, 41.6667, 50.0])

    def test_classwise_nms_and_onnx_yolo_decode(self):
        base = {"class": "D00", "bbox_xyxy": [1, 1, 20, 30], "score": .8}
        kept = class_nms([base, {**base, "score": .6}, {**base, "class": "D10"}])
        self.assertEqual([row["class"] for row in kept], ["D00", "D10"])
        tensor = np.array([[[20., 17., 12., 8., .08, .2, .44, .3]]])
        np.testing.assert_allclose(onnx_boxes(tensor, 4), [[14., 13., 26., 21., .44, 2.]])
