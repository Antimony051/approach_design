import unittest
from types import SimpleNamespace

import cv2
import numpy as np
from scipy.special import erf

from findings.canvas import Grid
from findings.crack_detect import detect, ridge_responses
from findings.crack_graph import continue_junctions, crack_networks, skeleton_paths
from findings.crack_measure import fit_bar_profile


def surface(scene, noise=1.):
    height, width = scene.shape[:2]
    image = np.full((height, width, 4), 255, np.uint8)
    rng = np.random.default_rng(343)
    image[:, :, :3] = np.clip(scene + rng.normal(0, noise, (height, width, 1)), 0, 255)
    return SimpleNamespace(image=image, grid=Grid(0., height * .003, .003, width, height))


def paths(canvas, block=.5):
    return detect(canvas, SimpleNamespace(debris=[]), block, 1)[0]


class CrackDetectorTests(unittest.TestCase):
    def test_dark_bars_and_linear_light_width(self):
        for width in (2, 4, 8):
            with self.subTest(width=width):
                image = np.full((132, 220, 1), 108., np.float32)
                image[61:61+width, 12:-12] = 72.
                traces = paths(surface(image))
                self.assertGreater(max((d["length_m"] for _, d in traces), default=0), .48)
                offsets = np.arange(-10., 10.5, .5)
                sigma = .85
                signal = .24 - .1 * .5 * (erf((offsets + width / 2) / (np.sqrt(2) * sigma))
                                          - erf((offsets - width / 2) / (np.sqrt(2) * sigma)))
                self.assertAlmostEqual(fit_bar_profile(signal, offsets, sigma, -1), width, delta=1)

    def test_tan_b_only(self):
        lab = np.full((128, 220, 3), (48., 0., 0.), np.float32)
        lab[60:64, 12:-12, 2] = 21.
        traces = paths(surface(cv2.cvtColor(lab, cv2.COLOR_Lab2BGR) * 255))
        self.assertTrue(any(d["length_m"] >= .48 and d["channel"].endswith("_b") for _, d in traces))

    def test_step_brightness_and_compact_blob_are_not_significant_lines(self):
        image = np.full((145, 220, 3), 105., np.float32)
        image[75:, :] = 151
        cv2.circle(image, (90, 35), 8, (51., 65., 100.), -1)
        traces = paths(surface(image))
        self.assertFalse(any(d["length_m"] >= .20 for _, d in traces))

    def test_gap_is_bridged_and_native_path_is_block_invariant(self):
        image = np.full((181, 544, 1), 112., np.float32)
        image[89:94, 9:-9] = 58
        image[89:94, 252:262] = 112
        # Gaussian shoulders extend into the missing 30 mm.
        canvas = surface(image)
        first = paths(canvas, .51)
        second = paths(canvas, .87)
        a = sorted(d["length_m"] for _, d in first if d["length_m"] >= .20)
        b = sorted(d["length_m"] for _, d in second if d["length_m"] >= .20)
        np.testing.assert_allclose(a, b, atol=.003)
        self.assertGreater(max(a, default=0), 1.45)

    def test_dense_multidirectional_cracking_is_a_network(self):
        grid = [np.array([[0., y], [1.20, y]]) for y in np.arange(0, 1.21, .4)]
        grid += [np.array([[x, 0.], [x, 1.20]]) for x in np.arange(0, 1.21, .4)]
        networks = crack_networks(grid)
        self.assertEqual(len(networks), 1)
        members, polygons, subtype, area, spacing = networks[0]
        self.assertTrue({1, 2, 3, 5, 6, 7} <= set(members))
        self.assertEqual(subtype, "block")
        self.assertGreater(area, 1.)
        parallel = [np.array([[0., y], [1.20, y]]) for y in np.arange(0, 1.21, .2)]
        self.assertEqual(crack_networks(parallel), [])
        self.assertEqual(crack_networks(grid, lambda xy: np.zeros(len(xy), bool)), [])

    def test_branches_do_not_split_the_main_crack(self):
        image = np.full((161, 300, 1), 110., np.float32)
        image[79:82, 20:-20] = 70.
        for x in range(45, 260, 30):
            image[82:96, x:x + 3] = 74.
        traces = paths(surface(image))
        self.assertGreater(max(d["length_m"] for _, d in traces), .70)

    def test_scattered_short_texture_has_no_significant_system(self):
        rng = np.random.default_rng(7)
        image = np.full((200, 300, 1), 112., np.float32)
        for x, y in ((x, y) for x in range(20, 280, 40) for y in range(20, 180, 40)):
            x, y = x + rng.integers(-8, 9), y + rng.integers(-8, 9)
            angle = rng.uniform(0, np.pi)
            dx, dy = np.rint(9 * np.array([np.cos(angle), np.sin(angle)])).astype(int)
            cv2.line(image, (int(x), int(y)), (int(x + dx), int(y + dy)), 76., 2)
        self.assertFalse(paths(surface(image, noise=5.)))

    def test_drawn_block_cracking_forms_one_network(self):
        image = np.full((300, 300, 1), 112., np.float32)
        for v in (40, 140, 250):
            image[v:v + 3, 30:-30] = 70.
            image[30:-30, v:v + 3] = 70.
        traces = paths(surface(image))
        networks = crack_networks([xy for xy, _ in traces])
        self.assertEqual(len(networks), 1)
        self.assertEqual(networks[0][2], "block")

    def test_collinear_edges_continue_through_a_junction(self):
        edges = [np.array([[0, 0], [10, 0]]), np.array([[10, 0], [20, 1]]), np.array([[10, 0], [10, 6]])]
        chains = sorted(continue_junctions(edges), key=len)
        self.assertEqual([len(chain) for chain in chains], [2, 3])
        np.testing.assert_array_equal(chains[1][[0, -1]], [[0, 0], [20, 1]])

    def test_every_skeleton_edge_steps_between_neighbors(self):
        mask = np.zeros((40, 60), bool)
        mask[20, 5:55] = True
        mask[5:20, 30] = True
        mask[21:35, 12] = True
        edges = list(skeleton_paths(mask, (0, 0)))
        self.assertEqual(len(edges), 5)
        for edge in edges:
            self.assertLessEqual(np.abs(np.diff(edge, axis=0)).max(), 1)
        self.assertEqual(sum(len(edge) - 1 for edge in edges), int(mask.sum()) - 1)
