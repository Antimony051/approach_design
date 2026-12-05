# Findings review verification

Field outputs and evidence paths are relative to the repository root. Generated rasters and capture data are stored locally.

## P1-2 · Mosaic provenance

- The 22:51:14 field capture was rerendered at 3 mm with 244 source frames. Of 11,746,932 valid pixels, 11,258,040 had at least two contributors above 10% of the winning weight. The two images in [the X = 10–14 m strip](../results/review-verification/evidence/225114-seams.jpg) show the mosaic and its seam overlay. The run has 664,059 seam pixels, including 94,329 in this strip.
- The provenance grid and orthomosaic alpha agreed at every pixel. `MosaicProvenanceTests.test_count_uses_final_best_weight` verifies the relative count after the strongest frame changes. `test_seams_include_blend_modes_and_ignore_alpha_edge` covers both seam triggers and the alpha edge.
- Crack rejection counts depend on the P0-1 detector and the regenerated P1-1 products.

## P1-11 · Synthetic injection and scoring

- `InjectionTests.test_ten_controls_are_deterministic_and_preserve_source_sweeps` plants ten controls in a 4 × 3 m fixture and checks the seeded layout, the input hash, and the discovery and held-out response. `test_oblique_motion_and_width_are_applied_in_linear_light` checks subpixel rendering and the motion kernel. `test_scoring_counts_findings_and_signed_errors` checks duplicate counts and measurement error.
- A ten-control run on the 22:51:14 replay (seed 4512) rerendered the mosaic around the injected cracks and produced 141 altered source-frame overrides in `/tmp/pavewatch-review-injection`. The baseline had no traced crack observations, so this trial used the documented control contrast and tortuosity distribution.
- Per-run recall curves and any profile-floor changes require the P0-1 and P0-4 fixes and the P1-1 field replays.

## P0-1 · Run-level crack detection

- `CrackDetectorTests` covers dark 2/4/8-pixel bars and their fitted widths, a tan b* ridge, a single-flank brightness edge and compact blob, a 30 mm gap, equivalent detections across block sizes, and enclosed block-network cells. All five tests pass.
- Field acceptance requires the regenerated seven-run batch. Longitudinal coverage, transverse counts, block-network counts, suppression counts and runtimes are recorded only after inspecting those outputs.

## P0-2 · Foreground and surface planarity

- `ForegroundTests.test_curved_and_scattered_upper_side_fails_planarity` and `test_planar_15_mm_step_passes` exercise the discovery-side residual gate in the refit.
- `test_step_amplitude_reaches_counterpart_and_foreground_is_primary` checks that an 80 mm step runs the image check and records its foreground failure ahead of planarity and significance.
- `test_one_frame_foreground_and_two_agreeing_distant_views` checks an obstacle confined to the beam-time crop. `test_replay_retains_pavement_level_corridor_returns` checks that the replay flags elevated returns while retaining the pavement under them.
- Field checks for F-0315 and F-0398 and the complete ≥40 mm path inventory are tied to the P1-1 batch.

## P0-3 · Survey area and scan incidence

- `SurveyAreaTests.test_boundary_clearance_and_lidar_only_area` checks the 30 mm alpha erosion and the area and polygon of LiDAR support beyond the image. `test_incidence_bins_reflect_residual_scatter` checks 5° bins against a fixture with higher scatter off nadir.
- Field rates and the swath-edge dispositions depend on the P1-1 replays and the P1-3 boundary classification.

## P0-4 · Independent plateau and significance

- `ReproductionTests.test_20_seed_noise_control_never_exports_a_geometry_hypothesis` runs sweep proposals and refits on twenty separate 3 mm Gaussian noise patches. Zero geometry hypotheses reached confirmed or unconfirmed.
- `test_ten_mm_depression_reproduces_on_frozen_footprint` passes the held-out check on an 80 × 80 mm, 10 mm depression. `test_held_out_noise_extreme_is_not_reproduction` catches upward-biased interior extremes.
- Before and after field counts depend on P1-1. The revised amplitude uses the plateau or the difference between interior and annulus p95. The reported interior p95 remains available for inspection.

## P0-5 · Replay-measured registration

- `RegistrationTests.test_run_renaming_does_not_use_calibration_run_index` loads the same measured report under two names with misleading calibration history and checks the local boundary. `test_peak_contrast_and_residual_are_measured_separately` checks submillimetre peak interpolation and a flat, unverified score curve.
- Replay and calibration share the band-passed intensity and image scoring functions. The replay records both ±8 mm curves overall and for each 5 m segment. Field residual deltas are part of P1-1.

The first 22:51:14 registration probe measured 0.522 mm residual over 109 frames. Computing peak contrast relative to the median of the narrow ±8 mm window gave only 0.02022 on the weaker axis, while the held-out calibration table measured 0.2042 for its full ±0.8° reference. The replay now retains the ±8 mm search for residual localization and computes contrast against the same ±0.8° displacement reference as the calibration. Both curves are saved and the decision thresholds are unchanged.

A replay smoke test on a 10 s excerpt of 22:51:14 (frames 150–249, fresh pose solve) found two faults in the run-level registration. The excerpt's path split into a 5.0 m segment and a 0.97 m remainder, and the pooled correlation sums let the remainder's frames, which view the drain grate, flatten the run curve so its peak sat on the +8 mm search limit. The segment itself measured 0.73 mm with peak contrast 0.28. Each sampled frame now contributes its own normalized correlation, a remainder shorter than 2.5 m joins the previous segment, a peak on the search limit is reported in `peak_at_search_limit` and is never verified, and the run status follows the share of sampled frames in verified segments (at least 80 %). The excerpt now measures 0.85 mm with peak contrast 0.26 in one segment. `RegistrationTests.test_peak_on_the_search_limit_is_not_localized` and `test_run_status_follows_frames_in_verified_segments` cover the new rules.

## P0-6 · Native-GSD tiled replay

- `TiledMosaicTests.test_sparse_replay_preserves_gsd_and_frame_provenance` renders a sparse synthetic traverse wider than 32,760 native pixels at the requested 3 mm. It checks sampling in unobserved space, indexed tile dimensions, per-pixel provenance and the preview.
- The seven field runtimes, memory high-water marks, and the 22:45:07 strip are reported with the P1-1 batch.

## P0-7 · Local pose quality

- `PoseQualityTests.test_signed_mad_uses_one_second_windows` covers the signed residual MAD and empty-window handling. `test_frame_quality_marks_coverage_and_local_uncertainty` checks interpolation, both low-confidence frame triggers and the resulting footprint layer.
- New pose solves store the final bundle's trained-track counts and reprojection errors. Legacy checkpoints lack the landmark tracks, so their held poses are retracked and the resulting diagnostic is marked `retracked_legacy_checkpoint`. The height series is measured from withheld sweeps on both paths.
- Per-run pose plots and the 23:07:19 unconfirmed breakdown are part of P1-1.

## P1-1 · Seven-run regeneration

The batch uses both entry points of `run_pipeline.py` under `runs/<capture>/`, with the field-refined calibration, 3 mm requested spacing and the handheld profile recorded by the old replays. The first batch reuses the saved pose solutions and rebuilds the terrain, mosaic, returns and diagnostics. `PipelineStagesTests.test_stage_replay_then_findings_preserves_the_replay` verifies stage publication and the shared input reference.

## P1-3 · Linked steps and designed boundaries

- `LinkedStepTests.test_curved_step_links_and_refits_along_arc` joins six segments on a 1 m radius and refits the 15 mm step along the 1.2 m arc. `test_straight_100_mm_curb_at_swath_edge` covers edge context and a foreground veto.
- The X = 23.1–24.0 m field cluster and legacy F-6571 and F-6419 are checked by location against the P1-1 outputs.

## P1-4 · Compact debris

- `DebrisTests.test_raised_outline_requires_coverage_and_coincident_boundary` checks that the color region must agree with both the rise footprint and its boundary. A larger region that only contains the rise does not cause rejection.
- F-2343 and the ranked rejection and surviving-rise close-ups are tracked by the field verification batch.

## P1-5 · Hypothesis and finding records

- `FindingsTests.test_end_to_end_refit_stable_across_blocks_and_review_is_separate` checks stable and contiguous H and F identifiers, the candidate-only ramp records, check dispositions, and review access by H identifier.
- The same regression verifies that automatic records and evidence stay unchanged when a reviewer acts or the processing block size changes.

## P1-6 · Persistent crack labels and scoring

- `LabelsTests.test_labels_survive_rerun_and_splits_stay_disjoint` checks durable local labels and development/held-out isolation. `test_held_out_length_precision_recall_and_network_iou` checks symmetric length scoring, clipping, a 0.50 network IoU and a seam loss.
- The field precision and recall table requires user-drawn labels in the held-out windows. Synthetic controls are reported separately.

## P1-7 · Dwell and independent scans

- `DwellTests.test_twenty_stationary_sweeps_do_not_support_a_bump` gives `LOW_SUPPORT` and `HELD_OUT_NOT_INDEPENDENT` for twenty repeats of a single scanline over a 20 mm bump. `test_beam_speed_and_dwell_come_from_the_trajectory` checks speed, duration and collapse of the dwell to one track.
- Per-run dwell durations are included in the field batch table.

## P1-8 · Incidence and range normalization of RSSI

- On regenerated 22:51:14 pavement, the 42 signed 2° bins had normalized medians from 0.98814 to 1.00335. The [swath intensity plot](../results/review-verification/evidence/225114-normalized-intensity.png) includes the uncorrected profile and the ±10% range.
- `IntensityTests.test_angle_and_range_correction_preserves_material_ratio` imposes independent range and incidence effects, checks the flattened pavement, and recovers a 1.7× reflectance patch.

## P1-9 · Raw-evidence privacy

- `EvidencePrivacyTests.test_margin_and_detected_people_are_withheld` checks the 50-pixel obstruction clearance, withholding after a positive detector result, and the bundled OpenCV models on an empty scene.
- The legacy 22:51:14 review exposed ten crops created before screening, including F-0398. Those assets were removed from the results and their references were marked `RAW_EVIDENCE_WITHHELD`. The originals and their index are in the local verification archive outside the viewer's results.
- Generated raw close-ups and raw multi-view panels use the same screen. The new 22:51:14 contact sheet is part of the P1-1 review.

## P1-10 · Capture health

- `CaptureHealthTests.test_native_gaps_and_camera_drops_reach_the_replay_clock` checks native clock conversion, overlapping gap duration, both camera queues and the low-light warning.
- The P1-1 table includes the four camera metadata medians, LiDAR receive-gap duration and camera drops for each capture.

## P2-1 · Approximate steep surfaces

- `SlopeTests.test_plane_windows_measure_slope_and_keep_tilt_uncertainty` measures a known 14% by 3% plane in all three window sizes, maintains at least 1.75 percentage points of tilt uncertainty and produces the fall-line section.
- The 22:51:14 median and 95th-percentile values per window size are recorded with the field batch.

## P2-2 · Width and multi-view coverage

- `CrackCoverageTests.test_legacy_resolution_screen_and_per_cell_frame_count` verifies that a 13.7 mm grid fails the 20 mm screen throughout the survey area, that the lower width bound is 27.4 mm, and that one-view and two-view cells have different availability.
- The coverage archive includes the local PSF FWHM, minimum resolvable width, frame count, incidence-limited and LiDAR-only rasters.

## P2-3 · Optional RGB network adapter

- `python -m findings.network` resamples the mosaic to 5, 8 and 12 mm, runs a supplied ONNX or Ultralytics checkpoint, maps boxes back to mosaic pixels and merges them with class-wise non-maximum suppression. Every detection carries the checkpoint SHA-256, and the findings manifest lists the checkpoints under `detectors.network_checkpoints`.
- `RgbAdapterTests.test_box_projection_and_model_hash` checks the window-to-mosaic box mapping and the class mapping. `test_classwise_nms_and_onnx_yolo_decode` checks suppression within a class and decoding of an ONNX YOLO tensor.
- No checkpoint is stored in the repository, so no field detections were produced. Camera crack findings do not depend on this adapter.

## P2-5 · Replay tests and provenance

- Replay `metrics.json` and findings `manifest.json` record `software`: the repository commit, whether tracked pipeline files had uncommitted changes, the Python version and the NumPy, SciPy and OpenCV versions. The findings manifest also copies the replay's record as `replay_software` and adds `REPLAY_COMMIT_DIFFERS`, `REPLAY_PACKAGES_DIFFER`, `REPLAY_SOFTWARE_UNRECORDED` or `UNCOMMITTED_SOURCE` to `qa_flags`. `ProvenanceTests` covers both.
- `tests/capture_excerpt.py` cuts a self-consistent excerpt: 100 saved frames, the IMU samples and LiDAR records within 1.5 s of them, the clock anchors, configuration and health files. `ReplaySmokeTests.test_excerpt_replay_and_findings` runs `run_pipeline.py` on frames 150–249 of 22:51:14 with a fresh pose solve. It asserts the metrics schema, the 3 mm tiled mosaic, a verified registration with at most 2.5 mm residual, the `returns.npz` fields, matching software records, the findings outputs, and held-out residuals within 20 % of `tests/data/replay_excerpt_reference.json` (LiDAR p50 1.40 mm, visual p50 3.43 mm). It passed in 193 s and skips when the capture is absent.
- The first excerpt run found the registration faults recorded under P0-5.

## P2-4 · Crack review in the findings viewer

- Crack lines and network outlines are drawn from their run-local geometry and colored by status. Rejected crack candidates appear with their reason codes when the Rejected filter is on.
- The finding card for a crack or network shows persistence, the raw-frame views with their applied shift and matched stations, ridge SNR, channel and polarity, angle to travel, any context-mask overlap, network-box overlap and the fitted width profile. The `F-xxxx_views.jpg` crops appear with the other evidence images.
- Findings write `crack_snr.png` on the site-plan grid, keeping the strongest ridge response in each pixel, and record its grid in `overlay.json`. **Crack SNR** toggles it on the run map.
- `CrackReviewTests.test_one_pixel_ridge_survives_reduction_to_the_site_plan` checks that a one-pixel ridge survives reduction from 3 mm to 10 mm and that responses below SNR 2 stay transparent. `FindingsTests.test_end_to_end_refit_stable_across_blocks_and_review_is_separate` now also checks that the SNR raster is block-invariant and served as a viewer asset, and that the record API returns observation details.
- Check that the pothole filter shows unconfirmed LiDAR candidates in a run generated without RGB detections.
