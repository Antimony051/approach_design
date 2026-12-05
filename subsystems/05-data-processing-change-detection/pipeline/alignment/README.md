# Camera/LiDAR alignment

This stage measures how the camera and the picoScan line up in the field data, corrects the calibration, and provides a viewer for checking the result on the original photographs. It sits between the recorder output and the terrain replay in `terrain_mosaic.py`.

## Pipeline

Run every command from the pipeline directory that holds `terrain_mosaic.py`. Set `COLLECTIONS` to the folder of recorded runs and `CAL` to the calibration folder for the rig. To fit a starting calibration from C1 fixture observations, run `python -m alignment.calibrate_lidar_camera SESSION --out OUTPUT` with the pinned requirements and Matplotlib available.

~~~sh
UV="uv run --no-project --python 3.12 --with-requirements requirements.txt python"
COLLECTIONS=collections_v2
CAL=calibration/session_20261128T081014Z_PwsVha
BENCH=$CAL/extrinsic_calibration/transform.json
FIELD=$CAL/field_refinement/transform.json

# 1. Replay the runs once with the starting calibration to get a trajectory for each.
$UV terrain_batch.py --collections "$COLLECTIONS" --calibration "$BENCH" \
    --reviews reviews/bench --checkpoints reviews/bench/.checkpoints

# 2. Self-calibrate the LiDAR rotation and clock from the survey runs.
$UV -m alignment.calibrate --collections "$COLLECTIONS" --calibration "$BENCH" \
    --products reviews/bench --out "$CAL/field_refinement" --cross-validate

# 3. Replay the runs with the refined calibration. The bench replays can be deleted afterwards.
$UV terrain_batch.py --collections "$COLLECTIONS" --calibration "$FIELD" \
    --reviews reviews/field-calibrated --checkpoints reviews/field-calibrated/.checkpoints

# 4. Check that the calibration is stable on the new trajectories. The correction should be near zero.
$UV -m alignment.calibrate --collections "$COLLECTIONS" --calibration "$FIELD" --products reviews/field-calibrated \
    --out reviews/field-calibrated/calibration-check --start 0 0 0 0

# 5. Export the viewer.
$UV -m alignment.export_viewer --collections "$COLLECTIONS" --calibration "$FIELD" \
    --products reviews/field-calibrated --out reviews/alignment
~~~

`terrain_batch.py` replays four runs at once by default. Lower `--jobs` on a machine with less than about 8 GB of free memory.

Open `reviews/alignment/index.html` in a browser. Keep the recorded runs in place, because the viewer loads the original JPEGs from them.

## How the clocks are aligned

The camera timestamps come from the Pi, and the LiDAR scans and IMU samples carry the picoScan's native clock. The recorder keeps the two within a few milliseconds of each other, but nothing in the recording proves it. Two measurements do.

- **Camera against IMU.** When the rig yaws, the downward photographs rotate about the image centre, and translation does not rotate them. The in-plane rotation rate between frames is therefore a direct copy of the gyro rate about the optical axis. Cross-correlating the two gives the lag of the IMU stamps behind the camera (`alignment/clocks.py`). The terrain replay measures this lag on every run and uses it when the correlation is at least 0.9. Otherwise it uses the rig default stored in the calibration.
- **Camera against LiDAR scans.** The self-calibration fits a LiDAR time offset together with the rotation. Changes in walking speed separate a timing error from a mounting error, because a timing error moves the returns in proportion to speed.

### Why the IMU lags and the scans do not

The scans and the IMU share the picoScan's clock, which follows the Pi through PTP, so the IMU lag comes from inside the sensor rather than the clock sync. SICK's Compact format description (8028133) defines the scan stamps as the acquisition times of the first and last beam. It defines the IMU stamp only as "time in the sensor system", without tying it to the sampling instant. On the November 28 runs the IMU stamps trail the image motion by 10–12 ms and reach the Pi only 3 ms after their stamp. The response from image rotation to gyro rate has a gain of 0.97–1.00 and a nearly constant delay from 0.15 to 4 Hz. That behaves like a fixed delay of about one 10 ms output cycle, not a heavy filter. The camera's `SensorTimestamp` marks the start of readout and the scans mark acquisition, so those two agree to within a millisecond.

Use the native stamps, never the Pi arrival times. Camera callbacks arrive 35–74 ms after the frame's sensor timestamp. Under the Pi's recurring under-voltage, the recorder's receive loop also stalls, so LiDAR packets can reach it up to 3 s late and IMU telegrams up to 1.3 s late. The kernel queue keeps those packets, and their native stamps are unaffected.

## How the self-calibration works

The picoScan's return intensity shows paint, sealed cracks, debris and the operator's feet. Those features are also visible in the photographs. For a trial calibration, `alignment/calibrate.py` places each pavement return with the rig pose at its beam time and projects it into a nearby frame at the frame's readout row. The score is the correlation between band-passed LiDAR intensity and band-passed image brightness at the projected pixels. Each comparison uses returns within ±0.3 s of the frame, so it depends on the local accuracy of the trajectory rather than its long-range drift. Bright outliers such as retroreflectors are clipped so a few returns cannot dominate the score.

A coarse grid search finds the basin, and Nelder–Mead then refines the three rotation angles. The LiDAR time offset is scanned between rotation fits. On level pavement at a fixed height, a small LiDAR translation is indistinguishable from a small rotation, so the bench translation is kept.

Each run is also fitted on its own. With `--cross-validate`, the joint fit is repeated with each run held out, and that run's residual is measured. The residual is the ground offset, in millimetres along the image axes, that would maximize the held-out run's score.

## Viewer

- **Frame view** projects the LiDAR returns into the original JPEG at each beam's own pose and the frame's readout row. **Checker**, **Swipe**, **Overlay** and **LiDAR** compare the two sensors directly. Returns can be colored by intensity, relief above the local surface, range or time from the exposure. The calibration nudges add rotations and a time offset on top of the exported calibration, which shows how sensitive the overlay is to each one.
- **Map view** shows the orthomosaic with the LiDAR intensity or relief on the same grid. Clicking a point opens the nearest frame.
- The **score strip** under the timeline shows the per-frame correlation at the exported calibration. Green is above 0.25, amber is above 0.10 and red is lower. Low values mark frames with little shared texture or a local trajectory problem.

## Results for the November 28 runs

The bench calibration was rotated by a few degrees relative to the field rig. The joint fit over the seven handheld runs added **+2.35°** about image-right, **+1.47°** about image-down and **−0.64°** about the optical axis. At the 2.7 m operating height, that moves the LiDAR by about 110 mm along the image's down axis and 70 mm across it. The bench certificate noted that removing one bench pose changed its rotation by 12.6°, so a correction of this size is plausible.

| Run (UTC) | Score, bench | Score, refined | Held-out residual ↓ / → (mm) | Peak contrast |
| --- | ---: | ---: | ---: | ---: |
| 22:45:07 | 0.044 | 0.475 | +0.0 / −2.4 | 0.19 |
| 22:51:14 | 0.094 | 0.490 | +0.8 / −0.3 | 0.20 |
| 22:53:15 | 0.109 | 0.501 | +1.3 / +1.1 | 0.28 |
| 22:55:44 | 0.068 | 0.102 | −5.3 / +4.9 | 0.02 |
| 23:03:26 | 0.039 | 0.244 | −0.8 / +0.6 | 0.11 |
| 23:07:19 | 0.106 | 0.303 | +0.2 / −0.2 | 0.09 |
| 23:10:36 | 0.087 | 0.292 | −1.8 / +0.5 | 0.12 |

The 22:55:44 run crosses concrete sidewalk, curbs and planted beds at dusk. Concrete returns a nearly uniform intensity, so the run has too little shared texture to locate the peak, as its low contrast shows. The other six runs agree within 2.4 mm when each is held out of the fit.

- **LiDAR clock.** The fitted offset is +0.2 ms. The joint score falls by 40% at ±30 ms, so the scans and camera frames share a clock to within a few milliseconds. There is no 100 ms offset.
- **IMU clock.** The IMU stamps trail the camera by 11–12 ms on the five runs where image rotation and gyro correlate at r ≥ 0.98. The rig default is 11.9 ms.
- **Convergence.** After the runs were replayed with the refined calibration, a second fit on the new trajectories moved the rotation by less than 0.01° (`reviews/field-calibrated/calibration-check`).
- **Replay checks.** The terrain replay's own held-out checks also improved. The median LiDAR sweep height disagreement fell from 4.3–4.6 mm to 1.8–1.9 mm on the 22:51 and 22:53 runs, and the median image-track disagreement fell by 0.5–2 mm on most runs.
