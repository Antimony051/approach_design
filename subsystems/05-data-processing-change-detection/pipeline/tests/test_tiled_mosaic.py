import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import cv2
import numpy as np
from scipy.spatial.transform import Rotation, Slerp

from findings.canvas import load_canvas
from terrain_raster import preview, render
from terrain_surface import Terrain
from tests.test_findings import write_replay


class TiledMosaicTests(unittest.TestCase):
    def test_sparse_replay_preserves_gsd_and_frame_provenance(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            run = root / "replay"
            write_replay(run)
            rgb = root / "frame.png"
            rng = np.random.default_rng(18)
            cv2.imwrite(str(rgb), rng.integers(30, 180, (96, 128, 3), dtype=np.uint8))
            recording = SimpleNamespace(times=np.array([0., 30., 60.]), paths=[rgb] * 3,
                                        frame_ids=np.arange(3) + 10)
            axis = np.array([[0, 0, .55], [60, 0, .55], [120, 0, .55]])
            matrices = np.broadcast_to(np.diag([1., -1., -1.]), (3, 3, 3))
            gyro = Slerp([-1, 62], Rotation.identity(2))
            k = np.array([[120., 0, 64], [0, 120., 48], [0, 0, 1.]])
            grid_shape = (40, 2510)
            zero = np.zeros(grid_shape, np.float32)
            terrain = Terrain(-1., -1., .05, zero, zero.astype(np.uint16), zero, zero, zero, zero == 0)
            raster, mosaic, ids, coverage = render(recording, axis, matrices, gyro, k, np.zeros(5),
                                                    (128, 96), np.full((96, 128), 255, np.uint8),
                                                    terrain, .003, run, tile_px=256)
            self.assertEqual(raster.step, .003)
            self.assertGreater(raster.width, 32760)
            self.assertLess(len(mosaic.tiles), 12)
            self.assertEqual(ids, [0, 2])
            self.assertGreater(coverage[2], 1000)
            self.assertEqual(mosaic.at(np.array([raster.height//2]), np.array([raster.width//2]))[0, 3], 0)
            tile = next(iter(mosaic.tiles.values()))
            x, y = tile["origin_col_row"]
            w, h = tile["size_px"]
            zone = np.s_[y:y+h, x:x+w]
            alpha = mosaic[zone][:, :, 3] > 0
            np.testing.assert_array_equal(mosaic.provenance["frame_count"][zone] == 1, alpha)
            self.assertEqual(preview(mosaic).shape[1], 2800)
            path = run / "metrics.json"
            metrics = json.loads(path.read_text())
            metrics["raster"].update(raster_size_px=[raster.width, raster.height],
                                      local_bounds_edges_m=raster.bounds, pixel_size_m=raster.step)
            path.write_text(json.dumps(metrics))
            canvas = load_canvas(run)
            self.assertEqual(canvas.grid.width, raster.width)
            np.testing.assert_array_equal(canvas.image[zone], mosaic[zone])
