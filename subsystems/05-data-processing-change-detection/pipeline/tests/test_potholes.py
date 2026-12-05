from types import SimpleNamespace
import unittest

import numpy as np

from findings.associate import Hypothesis
from findings.canvas import Grid
from findings.decide import apply_survey_checks, classify_potholes, fuse_network, status_for
from findings.geometry import Refit, measured, result
from findings.observations import Observation
from findings.rate import read_profile
from findings.spatial import Footprint, rectangle


def sparse_depression():
    footprint = Footprint(Grid(0., .1, .01, 17, 10), np.ones((10, 17), bool))
    fit = Refit(
        footprint.outline(), [.085, .05, -.036],
        {key: measured(value, unit, None, "test")
         for key, value, unit in (("length_m", .17, "m"), ("width_m", .10, "m"),
                                  ("significance_amplitude_mm", 34., "mm"), ("depth_p95_mm", 36., "mm"))},
        support={"track_and_rim_support": True, "interior_coverage": .62},
        checks={"sweep_support": result("failed", "LOW_SUPPORT"),
                "held_out": result("passed", "HELD_OUT_REPRODUCED"),
                "model": result("passed", "BEATS_PLANE"),
                "amplitude": result("passed", "MEASURED_AMPLITUDE")},
        footprint=footprint)
    return Hypothesis("depression", [], fit)


class PotholeTests(unittest.TestCase):
    def setUp(self):
        self.profile = read_profile("pavement-ltpp")
        self.canvas = SimpleNamespace(grid=Grid(0., .2, .003, 100, 100), time_at=lambda _: None,
                                      survey_contains=lambda _: False, nearby=lambda *_: [],
                                      surface=SimpleNamespace(sweep=np.array([])))
        self.context = SimpleNamespace(registration={"status": "verified"})

    def box(self, bounds, index=1, screen=None):
        x0, y0, x1, y1 = bounds
        details = {"box_local_m": bounds}
        if screen is not None:
            details["screen"] = {"reasons": screen}
        return Observation(f"rgb:{index:05d}", "rgb_network", "pothole", rectangle(bounds),
                           ((x0 + x1) / 2, (y0 + y1) / 2), .9, details)

    def test_sparse_but_independently_reproduced_pocket_is_unconfirmed(self):
        item = sparse_depression()
        classify_potholes([item], self.profile)
        self.assertEqual(item.type, "pothole")
        self.assertEqual(status_for(item, self.profile),
                         ("unconfirmed", ["POTHOLE_LIDAR_COVERAGE_LIMITED", "POTHOLE_TYPE_UNVERIFIED"]))
        self.assertEqual(item.fit.support["interior_coverage"], .62)

    def test_sparse_pocket_with_additional_failure_is_rejected(self):
        for change in ("missing_rim", "held_out_disagrees", "outside_survey"):
            with self.subTest(change=change):
                item = sparse_depression()
                if change == "missing_rim":
                    item.fit.support["track_and_rim_support"] = False
                elif change == "held_out_disagrees":
                    item.fit.checks["held_out"] = result("failed", "HELD_OUT_DISAGREES")
                else:
                    item.fit.checks["context_survey"] = result("failed", "OUTSIDE_SURVEY_AREA")
                classify_potholes([item], self.profile)
                self.assertEqual(item.type, "depression")
                self.assertEqual(status_for(item, self.profile)[0], "rejected")

    def test_optional_rgb_box_attaches_to_sparse_pocket_without_duplication(self):
        box = self.box((-.02, -.02, .19, .12))
        item = sparse_depression()
        hypotheses = fuse_network(self.canvas, self.context, [item], [box], self.profile)
        classify_potholes(hypotheses, self.profile)
        self.assertEqual(hypotheses, [item])
        self.assertEqual(item.type, "pothole")
        self.assertEqual(item.observations, [box])
        self.assertEqual(status_for(item, self.profile),
                         ("unconfirmed", ["POTHOLE_LIDAR_COVERAGE_LIMITED", "NETWORK_THRESHOLD_PROVISIONAL"]))

    def test_screened_rgb_candidate_survives_without_lidar_at_survey_edge(self):
        box = self.box((0., 0., .108, .108), screen=[])
        hypotheses = fuse_network(self.canvas, self.context, [], [box], self.profile)
        apply_survey_checks(self.canvas, hypotheses)
        item, = hypotheses
        status, reasons = status_for(item, self.profile)
        self.assertEqual(status, "unconfirmed")
        self.assertIn("NO_LIDAR_COVERAGE", reasons)
        self.assertIn("RGB_NEAR_SURVEY_EDGE", reasons)
        self.assertNotIn("depth_p95_mm", item.fit.measurements)

    def test_screened_box_confirmed_only_with_a_unique_independent_lidar_match(self):
        first = self.box((-.02, -.02, .115, .12), screen=[])
        second = self.box((.055, -.02, .21, .12), index=2, screen=[])
        item = sparse_depression()
        item.fit.checks["sweep_support"] = result("passed", "SWEEP_SUPPORT")
        hypotheses = fuse_network(self.canvas, self.context, [item], [first, second], self.profile)
        self.assertEqual(hypotheses, [item])
        self.assertEqual(item.observations, [first, second])
        self.assertEqual(status_for(item, self.profile), ("confirmed", []))
        item = sparse_depression()
        item.fit.checks["sweep_support"] = result("passed", "SWEEP_SUPPORT")
        item.fit.checks["held_out"] = result("passed", "LOSO_PLATEAU_STABLE")
        fused, = fuse_network(self.canvas, self.context, [item], [first], self.profile)
        self.assertEqual(status_for(fused, self.profile)[0], "unconfirmed")

    def test_box_spanning_two_lidar_footprints_stays_unconfirmed(self):
        first, second = sparse_depression(), sparse_depression()
        for item in (first, second):
            item.fit.checks["sweep_support"] = result("passed", "SWEEP_SUPPORT")
        second.fit.footprint = Footprint(Grid(.19, .1, .01, 17, 10), np.ones((10, 17), bool))
        second.fit.centroid[0] += .19
        box = self.box((-.01, -.01, .37, .11), screen=[])
        items = fuse_network(self.canvas, self.context, [first, second], [box], self.profile)
        self.assertEqual(len(items), 2)
        for item in items:
            status, reasons = status_for(item, self.profile)
            self.assertEqual(status, "unconfirmed")
            self.assertIn("BOX_SPANS_MULTIPLE_FEATURES", reasons)
