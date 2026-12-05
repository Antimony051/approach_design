from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest

from findings.canvas import sha256
import run_pipeline


class PipelineStagesTests(unittest.TestCase):
    def test_stage_replay_then_findings_preserves_the_replay(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            capture = root / "capture"
            calibration = root / "calibration.json"
            calibration.write_text("{}")
            output = root / "output"
            flags = [str(capture), "--calibration", str(calibration), "--out", str(output)]

            def replay(run, model, staged, *args):
                (staged / "metrics.json").write_text(json.dumps(
                    {"raster": {"run": run.name}, "calibration": {"sha256": sha256(model)}}))

            def generate(product, staged, **options):
                self.assertEqual(product, output / "replay")
                self.assertEqual(options["product_reference"], "../replay")
                (staged / "manifest.json").write_text("{}")

            with patch("run_pipeline.replay", side_effect=replay), patch("run_pipeline.generate", side_effect=generate):
                with patch("sys.argv", ["run_pipeline.py", *flags, "--stage", "replay"]):
                    run_pipeline.main()
                before = sha256(output / "replay" / "metrics.json")
                with patch("sys.argv", ["run_pipeline.py", *flags, "--stage", "findings"]):
                    run_pipeline.main()
                self.assertEqual(sha256(output / "replay" / "metrics.json"), before)
                self.assertTrue((output / "findings" / "manifest.json").is_file())
