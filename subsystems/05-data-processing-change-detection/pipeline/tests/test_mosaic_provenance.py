import unittest

import numpy as np

from terrain_raster import Blend, frame_seams


class MosaicProvenanceTests(unittest.TestCase):
    def test_count_uses_final_best_weight(self):
        blend = Blend(1, 3, track_frames=True)
        active = np.s_[:, :]
        weights = [np.array([row], np.float32) for row in ([.04, .08, 0], [.7, .4, 0], [.2, .02, 0])]
        for frame, weight in enumerate(weights, 7):
            blend.add(active, np.full((1, 3, 3), 120, np.uint8), weight, frame)
        for weight in weights:
            blend.count_frame(active, weight)
        blend.raster()
        provenance = blend.provenance()
        np.testing.assert_array_equal(provenance["best_frame"], [[8, 8, -1]])
        np.testing.assert_array_equal(provenance["frame_count"], [[2, 2, 0]])
        np.testing.assert_allclose(provenance["top_weight"], [[.7, .4, 0]])

    def test_seams_include_blend_modes_and_ignore_alpha_edge(self):
        source = np.array([[1, 1, 2, 2, -1], [1, 1, 2, 2, -1]])
        best = np.array([[0, 0, 0, 0, 0], [1, 0, 0, 0, 0]], bool)
        expected = [[True, True, True, False, False], [True, True, True, False, False]]
        np.testing.assert_array_equal(frame_seams(source, best), expected)
