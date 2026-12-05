import unittest
from unittest.mock import patch

import numpy as np

from pavement import camera_noise_cuda
from pavement.camera_evidence import local_noise


class CameraNoiseTests(unittest.TestCase):
    def test_cpu_is_used_when_cuda_is_unavailable(self):
        residual = np.full((120, 140), 3.0, np.float32)
        valid = np.ones(residual.shape, bool)
        with patch.object(camera_noise_cuda, "_cuda_torch", return_value=None) as probe:
            result = local_noise(residual, valid, .003, (5, 9), floor=.8)
        probe.assert_called_once()
        np.testing.assert_allclose(result, .8, atol=1e-7, rtol=0)

    def test_cuda_error_falls_back_to_cpu(self):
        residual = np.full((120, 140), 3.0, np.float32)
        valid = np.ones(residual.shape, bool)
        with (patch.object(camera_noise_cuda, "_cuda_torch", return_value=object()),
              patch.object(camera_noise_cuda, "_cuda_failed", False),
              patch.object(camera_noise_cuda, "_sample_mad", side_effect=RuntimeError("device unavailable")) as run):
            with self.assertWarnsRegex(RuntimeWarning, "fell back to CPU"):
                result = local_noise(residual, valid, .003, (5, 9), floor=.8)
            repeated = local_noise(residual, valid, .003, (5, 9), floor=.8)
        run.assert_called_once()
        np.testing.assert_allclose(result, .8, atol=1e-7, rtol=0)
        np.testing.assert_array_equal(repeated, result)

    def test_cuda_matches_cpu_on_masked_edges_and_different_lattices(self):
        if camera_noise_cuda._cuda_torch() is None:
            self.skipTest("Optional CUDA backend is unavailable")
        rng = np.random.default_rng(45)
        residual = rng.normal(0, 3, (125, 153)).astype(np.float32)
        valid = rng.random(residual.shape) > .28
        valid[:, :39] = False
        for pixel, origin in ((.003, (5, 9)), (.001, (50, 13))):
            with self.subTest(pixel=pixel, origin=origin):
                with patch.object(camera_noise_cuda, "_cuda_torch", return_value=None):
                    expected = local_noise(residual, valid, pixel, origin, floor=.37)
                with patch.object(camera_noise_cuda, "_sample_mad",
                                  wraps=camera_noise_cuda._sample_mad) as run:
                    actual = local_noise(residual, valid, pixel, origin, floor=.37)
                run.assert_called_once()
                np.testing.assert_array_equal(actual, expected)
