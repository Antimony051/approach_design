"""Run the complete pipeline on a 10 s excerpt of a field capture when it is present."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from tests.capture_excerpt import excerpt


ROOT = Path(__file__).resolve().parents[1]
REFERENCE = json.loads((ROOT / "tests/data/replay_excerpt_reference.json").read_text())
CAPTURES = Path(os.environ.get("PAVEWATCH_CAPTURES", ROOT / "collections_v2")).expanduser()
CAPTURE = CAPTURES.resolve() / REFERENCE["capture"]
CALIBRATION = ROOT / "calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json"
METRICS = {"raster", "trajectory", "terrain", "validation", "pose_quality", "clock", "warnings", "capture_qa",
           "calibration", "registration", "returns", "pavement_scatter_mm", "incidence_noise",
           "intensity_model", "tiles", "rig_profile", "software"}
RETURNS = {"points_xyz_m", "sweep_index", "acquisition_time_s", "intensity", "intensity_normalized",
           "surface_candidate", "pose_withheld", "foreground_risk", "sensor_cross_m", "sensor_down_m",
           "sweep_ground_residual_mm", "ground_speed_m_s", "dwell", "sweep_track_cluster"}


@unittest.skipUnless(CAPTURE.is_dir(), "The 22:51:14 field capture is not in this workspace.")
class ReplaySmokeTests(unittest.TestCase):
    def test_excerpt_replay_and_findings(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            run = root / CAPTURE.name
            excerpt(CAPTURE, run, REFERENCE["first_frame"], REFERENCE["frames"])
            out = root / "out"
            completed = subprocess.run(
                [sys.executable, str(ROOT / "run_pipeline.py"), str(run), "--calibration", str(CALIBRATION),
                 "--out", str(out), "--jobs", "4"],
                cwd=ROOT, capture_output=True, text=True, timeout=1800,
                env={"OPENBLAS_NUM_THREADS": "1", "PATH": "/usr/bin:/bin"})
            self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])

            metrics = json.loads((out / "replay/metrics.json").read_text())
            self.assertTrue(METRICS <= metrics.keys(), METRICS - metrics.keys())
            self.assertEqual(metrics["trajectory"]["frames"], REFERENCE["frames"])
            self.assertEqual(metrics["raster"]["pixel_size_m"], .003)
            self.assertTrue((out / "replay" / metrics["raster"]["mosaic_index"]).is_file())
            self.assertIsNotNone(metrics["software"]["git_commit"])

            registration = metrics["registration"]
            self.assertEqual(registration["status"], "verified")
            self.assertTrue(registration["segments"])
            self.assertLessEqual(registration["residual_mm"], 2.5)
            with np.load(out / "replay/returns.npz", allow_pickle=False) as returns:
                self.assertTrue(RETURNS <= set(returns.files), RETURNS - set(returns.files))
                self.assertEqual(len({returns[name].shape[0] for name in RETURNS}), 1)

            validation = metrics["validation"]
            lidar = validation["lidar_sweeps_withheld"]["height_disagreement_mm_p50_p90_p95"][0]
            visual = validation["all_with_surface_support"]["refined_poses_on_terrain_mm_p50_p90_p95"][0]
            self.assertAlmostEqual(lidar, REFERENCE["lidar_heldout_p50_mm"], delta=.2 * REFERENCE["lidar_heldout_p50_mm"])
            self.assertAlmostEqual(visual, REFERENCE["visual_heldout_p50_mm"], delta=.2 * REFERENCE["visual_heldout_p50_mm"])

            manifest = json.loads((out / "findings/manifest.json").read_text())
            self.assertEqual(manifest["status"], "completed")
            self.assertEqual(manifest["software"]["git_commit"], manifest["replay_software"]["git_commit"])
            self.assertNotIn("REPLAY_COMMIT_DIFFERS", manifest["qa_flags"])
            for name in ("findings.jsonl", "hypotheses.jsonl", "coverage.json", "overlay.json", "site_plan.jpg"):
                self.assertTrue((out / "findings" / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
