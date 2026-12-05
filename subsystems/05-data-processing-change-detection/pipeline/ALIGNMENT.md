# Alignment and validation

## How the modalities reach the same grid

1. **Map the clocks.** The replay maps camera sensor time to Pi realtime using the boottime anchors and the binned IMX219 rolling-shutter model. It dates each picoScan beam from the Compact segment's acquisition timing and beam position. The LiDAR scans and the camera frames share this clock without an added offset. Fitting an offset against the photographs gave +0.2 ms on the November 28 runs. The picoScan's IMU stamps trail the motion they record. For each run, the replay measures that lag by cross-correlating the in-plane image rotation rate with the gyro rate about the optical axis, then shifts the IMU stamps by it. The lag was 11–12 ms on the November 28 runs. `metrics.json` records the measurement under `clock`.
2. **Estimate the camera poses.** Forward–backward Lucas–Kanade tracks, IMU attitude information, and LiDAR clearance initialize a metric path. Bundle adjustment refines the camera centers and orientations and estimates 3D landmark positions. The optimizer rebuilds the LiDAR elevation surface between passes, then refines poses against the surface used for rendering.
3. **Register the LiDAR.** The calibration maps a LiDAR point into the camera frame as `p_camera = R_camera_from_lidar @ p_lidar + t_camera_from_lidar`, in metres. The replay interpolates the rigid rig pose at each beam time. Camera centers provide translation, and the gyro supplies orientation between exposure poses.
4. **Orthorectify the RGB.** The renderer projects each map pixel's XY and fitted terrain Z into eligible photos using the camera calibration and estimated row time. It blends the available views and records usable photo coverage in alpha. The LiDAR terrain fit uses a 40 mm grid. Areas without surface support can show imagery projected near the reference plane. Consult the support mask for geometric checks there.
5. **Cut the paired tiles.** The exporter takes overlapping windows on the finished orthomosaic and uses the same metric bounds to select registered first returns. It saves each return's XYZ and fractional tile pixel location. Foreground or deep returns screened by the surface fit remain available with a flag. [Detector interface](DETECTOR-INTERFACE.md)

The calibration JSON supplies `T_camera_from_lidar_4x4_m`, `camera_intrinsics.camera_matrix_px`, `camera_intrinsics.distortion_k1_k2_p1_p2_k3`, and `timing.imu_lag_s`. The replay scales the full-resolution intrinsics to the binned image with a pixel-center correction. It uses the IMU lag in the calibration only when a run's own image/gyro correlation is below 0.9. Use the calibration for the mount and camera setup that produced the recording.

## Calibration for the November 28 runs

Use [`calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json`](calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json). Its `field_refinement` block records the fit and the per-run checks. It starts from the bench calibration and corrects its rotation against the survey data. The picoScan's return intensity shows paint, sealed cracks and debris, and those features are also visible in the photographs. The fit places every pavement return with the rig pose at its beam time, projects it into nearby frames, and maximizes the correlation between LiDAR intensity and image texture over all seven runs.

The bench rotation needed +2.35° about image-right, +1.47° about image-down and −0.64° about the optical axis. At the 2.7 m operating height, the bench calibration therefore placed returns about 110 mm and 70 mm from the matching image features. The translation is unchanged from the bench fit, because a small translation and a small rotation cannot be separated on level pavement at a fixed height. The method and per-run results are in the [alignment stage README](alignment/README.md).

## Pose and timing conventions

- XYZ is in local survey metres. X follows the traverse or its dominant direction, Y is the horizontal left of X, and Z is up relative to the reconstruction datum. Coordinates belong to one replay, so across-run comparisons require a shared surveyed reference or registration.
- In `trajectory.csv`, `x_m,y_m,z_m` are the camera center. The `q_camera_from_local_*` quaternion is stored as `w,x,y,z` and rotates local displacement vectors into camera optical axes. `clearance_above_lidar_surface_m` estimates height above the fitted surface and can be blank when that surface lacks support.
- `camera_elapsed_s` starts at the first solved exposure midpoint. The tile's `acquisition_time_s` uses the mapped time origin of the first usable raw camera timestamp. Use the estimated realtime exposure midpoints and the replay clock model when joining by time. The detector tile already contains the XYZ-to-pixel mapping.

## What the checks establish

The replay records held-out image-track agreement and held-out LiDAR elevation agreement. It also reports camera gaps and motion-prior links when available. These residuals check the internal consistency of each sensor's solution.

Cross-sensor agreement comes from the calibration fit. With each run held out of the fit in turn, the remaining runs predicted its alignment to within 2.4 mm on the ground for six of the seven November 28 runs. The 22:55:44 run, on concrete sidewalk at dusk, has too little shared texture to measure. Replaying with the refined calibration also lowered the median held-out LiDAR elevation disagreement from 4.3–4.6 mm to 1.8–1.9 mm on the 22:51 and 22:53 runs. These checks compare the two sensors with each other. Absolute position accuracy still requires surveyed ground control.
