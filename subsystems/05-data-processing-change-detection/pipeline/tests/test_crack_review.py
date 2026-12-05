"""Crack SNR overlay and observation details for the findings viewer."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import cv2
import numpy as np

from findings.canvas import Grid
from findings.crack_detect import Signal
from findings.evidence import crack_snr_raster
from viewer.findings_review import FindingsReview


class CrackReviewTests(unittest.TestCase):
    def test_one_pixel_ridge_survives_reduction_to_the_site_plan(self):
        mosaic = Grid(0., 1.2, .003, 400, 400)
        block = np.zeros((400, 400), np.uint8)
        block[200, 50:350] = 60
        block[100, 120] = 15
        signal = Signal(mosaic, [0, 400], [0, 400], {(0, 0): block})
        plan = Grid(0., 1.2, .010, 120, 120)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "crack_snr.png"
            metadata = crack_snr_raster(signal, SimpleNamespace(grid=mosaic), plan, path, tile=37)
            image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        self.assertEqual(image.shape, (120, 120, 4))
        self.assertEqual(metadata["width_px"], 120)
        self.assertEqual(metadata["snr_range"], [2., 8.])
        row = int((200 + .5) * .003 / .010)
        self.assertTrue((image[row, 20:100, 3] > 0).all())
        self.assertEqual(int(np.count_nonzero(image[:, :, 3])), int(np.count_nonzero(image[row, :, 3])))
        # An SNR below the display floor stays transparent.
        self.assertEqual(image[int(100.5 * .3), int(120.5 * .3), 3], 0)

    def test_grouped_members_use_their_record_status_in_legacy_overlays(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            manifest = {"status": "completed", "schema_version": 1, "run": "synthetic", "product": "../replay",
                        "profile": "pavement-ltpp", "registration": {}, "counts": {}}
            plan = {"file": "site_plan.jpg", **Grid(0., 1., .010, 100, 100).metadata()}
            parent = {"finding_id": "F-0001", "hypothesis_id": "H-00001", "status": "confirmed", "files": {}}
            confirmed = {"hypothesis_id": "H-00002", "status": "confirmed", "member_of": "F-0001", "files": {}}
            rejected = {"hypothesis_id": "H-00003", "status": "rejected", "member_of": "F-0001", "files": {}}
            original = {"site_plan": plan, "findings": [parent, {"hypothesis_id": "H-00002", "status": "rejected"},
                                                        {"hypothesis_id": "H-00003", "status": "rejected"}]}
            for name, value in (("manifest", manifest), ("overlay", original), ("coverage", {"types": {}})):
                (directory / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
            (directory / "hypotheses.jsonl").write_text(
                "".join(json.dumps(record) + "\n" for record in (parent, confirmed, rejected)), encoding="utf-8")

            review = FindingsReview(directory, directory / "labels")
            _, grouped, failed = review.index()["findings"]
            self.assertEqual(grouped["status"], "confirmed")
            self.assertEqual(grouped["member_of"], "F-0001")
            self.assertEqual(failed["status"], "rejected")
            self.assertEqual(failed["member_of"], "F-0001")
            self.assertEqual(review.read("overlay.json"), original)


if __name__ == "__main__":
    unittest.main()
