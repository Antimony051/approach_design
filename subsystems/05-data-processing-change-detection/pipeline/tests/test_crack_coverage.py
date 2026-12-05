from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

import numpy as np

from findings.canvas import load_canvas
from findings.context import Context
from findings.coverage import FLAGS, build_coverage
from tests.test_findings import write_replay


class CrackCoverageTests(unittest.TestCase):
    def test_legacy_resolution_screen_and_per_cell_frame_count(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            product = root / "legacy"
            write_replay(product)
            path = product / "metrics.json"
            report = json.loads(path.read_text())
            step = .0137
            report["raster"].update(pixel_size_m=step,
                                    local_bounds_edges_m=[-.42, .36-240*step, -.42+280*step, .36])
            path.write_text(json.dumps(report))
            shape = (240, 280)
            frames = np.ones(shape, np.uint16)
            frames[:, 140:] = 2
            np.savez_compressed(product / "mosaic_provenance.npz", best_frame=np.ones(shape, np.int32),
                                top_weight=np.ones(shape, np.float32), frame_count=frames,
                                prefer_best=np.zeros(shape, bool), seams=np.zeros(shape, bool))
            out = root / "output"
            out.mkdir()
            canvas = load_canvas(product)
            summary = build_coverage(canvas, Context([], [], None, {"status": "verified"}, None), False, out)
            with np.load(out / "coverage.npz") as data:
                survey = data["surveyed"]
                self.assertTrue(((data["crack"][survey] & FLAGS["IMAGE_RESOLUTION_LIMITED"]) != 0).all())
                self.assertGreaterEqual(data["min_resolvable_width_mm"][survey].min(), 27.399)
                self.assertEqual(set(data["multiview_frames"][survey]), {1, 2})
                self.assertTrue((data["crack"][survey & (data["multiview_frames"] == 1)] & FLAGS["MULTIVIEW_UNAVAILABLE"]).all())
                self.assertFalse((data["crack"][survey & (data["multiview_frames"] == 2)] & FLAGS["MULTIVIEW_UNAVAILABLE"]).any())
            self.assertEqual(summary["types"]["crack"]["sampling_screen_area_m2"], 0.)
