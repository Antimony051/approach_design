"""Regression checks for replay compatibility, refits and frozen results."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import cv2
import numpy as np

from findings.canvas import Grid, json_lines, load_canvas, sha256
from findings.export import generate, new_output
from viewer.findings_review import FindingsReview


def write_replay(path, x_bias=0.):
    path.mkdir()
    grid = Grid(-.42 + x_bias, .36, .003, 280, 240)
    raster = {"run": "synthetic", "raster_size_px": [grid.width, grid.height], "pixel_size_m": grid.step,
              "local_bounds_edges_m": [grid.left, -.36, .42 + x_bias, .36]}
    metrics = {"raster": raster, "rig_profile": "open-view",
               "validation": {"lidar_sweeps_withheld": {"height_disagreement_mm_p50_p90_p95": [1., 2., 3.]}}}
    (path / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    image = np.full((*grid.shape, 4), (90, 88, 85, 255), np.uint8)
    cv2.imwrite(str(path / "orthomosaic.png"), image)
    scan, beam = np.meshgrid(np.arange(62), np.arange(112), indexing="ij")
    x = (scan.ravel() - 30) * .012
    y = (beam.ravel() - 55) * .006
    z = .018 * x - .012 * y - .029 * ((abs(x + .025) <= .106) & (abs(y - .06) <= .102))
    returns = {"points_xyz_m": np.column_stack((x + x_bias, y, z)).astype(np.float32),
               "sweep_index": scan.ravel(), "acquisition_time_s": (scan * .02 + beam * .000012).ravel(),
               "intensity": np.full(len(x), 50000, np.float32), "surface_candidate": np.ones(len(x), bool)}
    tiles = path / "tiles"
    tiles.mkdir()
    entries = []
    for i, (col, mask) in enumerate(((0, x < .125), (90, x >= -.15))):
        name = f"tile-{i}"
        np.savez_compressed(tiles / f"{name}.npz", **{key: value[mask] for key, value in returns.items()})
        entries.append({"id": name, "lidar": f"{name}.npz", "rgb": f"{name}.png", "origin_col_row": [col, 0],
                        "local_upper_left_corner_xy_m": grid.local([col, 0]).tolist(),
                        "pixel_size_m": grid.step, "size_px": 240, "first_returns": int(mask.sum())})
    (tiles / "index.jsonl").write_text("".join(json.dumps(item) + "\n" for item in entries), encoding="utf-8")
    return len(x), returns


class FindingsTests(unittest.TestCase):
    def test_old_tiles_dedupe_and_new_returns_keep_pose_split(self):
        with TemporaryDirectory() as folder:
            product = Path(folder) / "product"
            count, arrays = write_replay(product)
            legacy = load_canvas(product)
            self.assertEqual(legacy.return_source, "tiles")
            self.assertEqual(len(legacy.returns.xyz), count)
            self.assertEqual(legacy.grid.local([.5, .5]).tolist(), [-.4185, .3585])
            np.savez_compressed(product / "returns.npz", **arrays, pose_withheld=arrays["sweep_index"] % 5 == 2,
                                operator_corridor=np.zeros(count, bool), sensor_cross_m=arrays["points_xyz_m"][:, 1])
            full = load_canvas(product)
            self.assertEqual(full.return_source, "returns.npz")
            np.testing.assert_array_equal(legacy.returns.held, full.returns.held)
            np.testing.assert_array_equal(legacy.returns.xyz, full.returns.xyz)

    def test_end_to_end_refit_stable_across_blocks_and_review_is_separate(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            product = root / "product"
            write_replay(product, x_bias=1.)
            for size in (1, 2):
                with new_output(root / str(size)) as stage:
                    generate(product, stage, block_m=size, jobs=1)
            first, second = root / "1", root / "2"
            for file in ("findings.jsonl", "hypotheses.jsonl", "observations.jsonl", "overlay.json"):
                self.assertEqual(sha256(first / file), sha256(second / file))
            review = FindingsReview(first)
            hypotheses = list(json_lines(first / "hypotheses.jsonl"))
            exported = list(json_lines(first / "findings.jsonl"))
            self.assertEqual([r["hypothesis_id"] for r in hypotheses],
                             [f"H-{i:05d}" for i in range(1, len(hypotheses)+1)])
            self.assertEqual([r["finding_id"] for r in exported],
                             [f"F-{i:04d}" for i in range(1, len(exported)+1)])
            observations = list(json_lines(first / "observations.jsonl"))
            used = {identifier for record in hypotheses for identifier in record["observations"]}
            self.assertEqual({o["observation_id"] for o in observations if o["kind"] != "ramp"}, used)
            self.assertTrue(any(o["kind"] == "ramp" for o in observations))
            for record in hypotheses:
                self.assertEqual(record["reasons"], list(dict.fromkeys(record["failed_checks"] + record["unrun_checks"])))
                if record["status"] == "rejected":
                    self.assertIsNone(record["finding_id"])
                    self.assertEqual(record["primary_reason"], record["failed_checks"][0])
                    self.assertIn(record["hypothesis_id"], review.records)
            defects = [r for r in exported if r["type"] == "pothole"]
            self.assertEqual(len(defects), 1)
            record = defects[0]
            self.assertEqual(record["status"], "unconfirmed")
            self.assertIn("POTHOLE_TYPE_UNVERIFIED", record["unrun_checks"])
            self.assertFalse(review.coverage["network_boxes_imported"])
            self.assertAlmostEqual(record["measurements"]["depth_p95_mm"]["value"], 29., delta=1.)
            self.assertTrue((first / record["files"]["section"]).is_file())
            self.assertEqual(sha256(first / record["files"]["section"]), sha256(second / record["files"]["section"]))
            fid = record["finding_id"]
            self.assertEqual(review.record(fid)["observation_details"], [])
            self.assertIsNotNone(review.asset(review.overlay["crack_snr"]["file"]))
            self.assertEqual(sha256(first / "crack_snr.png"), sha256(second / "crack_snr.png"))
            before = sha256(first / "findings.jsonl")
            review.update({"finding_id": fid, "action": "retype", "type": "utility_fixture", "note": "Checked."})
            self.assertEqual(FindingsReview(first).decisions()[fid]["type"], "utility_fixture")
            self.assertEqual(sha256(first / "findings.jsonl"), before)
            with self.assertRaises(FileExistsError):
                with new_output(first):
                    self.fail("An existing result directory must be preserved.")

    def test_screened_rgb_directory_enters_findings_without_a_lidar_match(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            product = root / "product"
            write_replay(product)
            detections = root / "screened"
            detections.mkdir()
            raster = json.loads((product / "metrics.json").read_text())["raster"]
            sidecar = detections / "synthetic.json"
            sidecar.write_text(json.dumps({"raster": raster}), encoding="utf-8")
            box = {"bbox_xyxy": [210, 170, 246, 206], "type": "pothole", "score": .9,
                   "box_id": "screen:001", "screen": {"reasons": []}}
            (detections / "synthetic.jsonl").write_text(json.dumps(box) + "\n", encoding="utf-8")
            out = root / "findings"
            with new_output(out) as stage:
                generate(product, stage, detections=detections, jobs=1)
            review = FindingsReview(out)
            row, = (item for item in review.records.values() if "rgb:00001" in item["observations"])
            self.assertIsNotNone(row["finding_id"])
            self.assertEqual(row["status"], "unconfirmed")
            self.assertNotIn("depth_p95_mm", row["measurements"])
            self.assertEqual(review.record(row["finding_id"])["observation_details"][0]["details"]["box_id"],
                             "screen:001")
            raster["local_bounds_edges_m"][0] -= .01
            sidecar.write_text(json.dumps({"raster": raster}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "do not match this replay grid"):
                generate(product, root / "other", detections=detections, jobs=1)


if __name__ == "__main__":
    unittest.main()
