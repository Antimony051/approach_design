from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from findings.canvas import load_canvas
from findings.geometry import compact_refit
from findings.observations import Observation
from findings.spatial import rectangle
from terrain_quality import scan_motion
from tests.test_findings import write_replay


class DwellTests(unittest.TestCase):
    def test_twenty_stationary_sweeps_do_not_support_a_bump(self):
        with TemporaryDirectory() as temporary:
            run = Path(temporary) / "replay"
            count, arrays = write_replay(run)
            xyz = arrays["points_xyz_m"]
            sweep = arrays["sweep_index"]
            stopped = (sweep >= 20) & (sweep < 40)
            xyz[stopped, 0] = 0.
            xyz[:, 2] = .020 * (stopped & (abs(xyz[:, 1]) < .037))
            time = arrays["acquisition_time_s"]
            motion = scan_motion(xyz, time, sweep)
            self.assertEqual(np.unique(motion.track[stopped]).size, 1)
            np.savez_compressed(run / "returns.npz", **arrays, pose_withheld=sweep % 5 == 2,
                                foreground_risk=np.zeros(count, bool), sensor_cross_m=xyz[:, 1],
                                sweep_track_cluster=motion.track, dwell=stopped)
            canvas = load_canvas(run)
            shape = rectangle((-.033, -.037, .033, .037))
            observation = Observation("bump", "sweep", "rise", shape, (0., 0.), 20.)
            fit = compact_refit(canvas, observation, 1)
            self.assertEqual(fit.checks["sweep_support"]["code"], "LOW_SUPPORT")
            self.assertEqual(fit.checks["held_out"]["code"], "HELD_OUT_NOT_INDEPENDENT")

    def test_beam_speed_and_dwell_come_from_the_trajectory(self):
        time = np.linspace(0., 2., 101)
        path = np.column_stack((np.maximum(time - 1., 0.), time * 0))
        motion = scan_motion(np.column_stack((path, time * 0)), time, np.arange(len(time)), time, path)
        self.assertTrue((motion.speed_m_s[time < .9] < .1).all())
        self.assertTrue(motion.dwell[time < .9].all())
        self.assertEqual(np.unique(motion.track[time < .9]).size, 1)
        self.assertAlmostEqual(motion.dwell_duration_s, .97, delta=.06)
