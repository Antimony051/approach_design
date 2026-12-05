# P1, P2 and P3 first pass

This is a first attempt at rubric items P1 (per-image pose against ground checkpoints) and P2 (geometric targets and negative regions), using the Collection V2 runs recorded indoors (runs 1–2 on 29 November, repeat post-it runs 3–5 on 30 November), and P3 (crack-like and pothole image classes), using the seven outdoor walks of 28 November. The [report source](report/PaveWatch_P1_P2_first_pass.tex) documents the methods and recorded results.

| Item | Result |
| --- | --- |
| P1 X/Y, run 1 | All 4 post-it anchors held out land within 0.17 m. All 109 per-image checkpoints land within 0.20 m (X) and 0.06 m (Y). |
| P1 X/Y, runs 3–5 | 12 more post-its in two labs and a hallway, taped only between neighbours. Open-floor legs read 2–6% long; the three legs beside lab benches read 26%, 64% and 52% long. Over all four runs: 16/16 anchors and 444/452 images within 1 m with the most favourable turn angles, but 14/16 and 385/452 (85%) with the turns rounded to 45°. |
| P1 Z | Run 1: 398 of 400 poses within 0.2 m of the 2.03 m video/checkerboard reference. Runs 3–5: only run 4 has an independent height (two post-its in one image), and all 11 frames are within 0.2 m. |
| P1 gaps | The turn angles of runs 3–5 were not measured, so X/Y cannot be checked fully. Every run ends with the rig lowered, and those frames get no pose. |
| P2 | Recall is 9/10, with box 4 (26 mm) missed. Precision is 0.82 on the targets plus 17 negative regions. Height error is at most 25 mm and centroid error at most 0.08 m. The floor gradient is 0.59%. |
| P2 caveat | Over every detection in the LiDAR area, precision is 0.20 because floorboard relief creates low blobs. The thresholds were tuned on this run. |
| P3 crack-like | On 59 held-out test images: precision 33/35 = 0.94, recall 33/42 = 0.79, one image short of 0.80. Recall is 0.85 in daylight, 0.71 at dusk and 0.67 at night. |
| P3 pothole | Precision 10/10, recall 10/11. None of the 17 nuisance-only images fired. Only 3 potholes exist in the data (2 in the test set). |
| P3 caveats | One annotator. The crack classifier was revised once after the first test score (recall was 0.52, with no dusk or night cracks found). The pothole thresholds were set with every run's candidates in view. |

## Layout

| Path | Contents |
| --- | --- |
| `raw/runs/run1_walk_*` | Run 1 walk (74 s). These are hard links to the files in `../collections_v2/`, so they are identical and use no extra disk space. |
| `raw/runs/run2_static_*` | Run 2 stationary hold (45 s), also hard-linked. |
| `raw/runs/run{3,4,5}_walk_*` | Repeat post-it runs of 30 November (lab A, lab B, hallway), hard-linked. |
| `raw/p1_tape_distances.csv` | Operator's tape distances between neighbouring post-its for runs 3–5, as given. |
| `labels/p1_postit_seeds.csv` | One or two by-eye pixel seeds per post-it for runs 3–5; tracking starts from these. |
| `raw/setup_video/1000010285.mp4` | Rig setup video: leg ruler and checkerboards. |
| `raw/box_dimensions.txt` | Measured box sizes. The IDs follow first LiDAR contact. |
| [Field calibration](../../calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json) | Camera–LiDAR calibration used for the replay. |
| `replay/run{1,3,4,5}_*` | Output of the existing pipeline (`run_pipeline.py --stage replay`): `trajectory.csv` with per-image poses, the orthomosaic tiles, `returns.npz` and `terrain.npz`. |
| `results/setup_video/` | Board heights measured in the video. |
| `results/run2_static/` | Run 2 rig height and tilt from LiDAR and IMU, and the checkerboard height cross-check. |
| `results/mosaic_reference.json` | Box, stick and post-it centroids segmented from the mosaic. |
| `results/p1/` | `p1_results.json`, `per_image_poses.csv` (every image with local and truth-frame XY and its Z error), and `per_image_checkpoints.csv`. |
| `results/p1_runs/run{3,4,5}/` | `p1_run_results.json` (leg lengths, turns, favourable and 45° fits, Z check), `per_image_checkpoints.csv` and `two_postit_heights.csv`. |
| `results/detection/` | Raised blobs from the new per-sweep LiDAR detector, and the relief grid. |
| `results/p2/`, `results/p2_threshold_sweep/` | P2 scoring at the 10 mm default, and the sweep from 10 to 30 mm. |
| `figures/` | Report figures. |
| `scripts/` | Scripts written for this report. |
| `report/` | LaTeX source of the PDF. |
| `labels/p3_dev_patches.txt` | P3 training labels per 224 px patch (34 frames). The grid is defined in `scripts/p3_cracks.py`. |
| `labels/p3_test_images.csv` | P3 truth per image (59 test frames and 4 dev pothole frames): crack, pothole, split and the nuisances in view. |
| `raw/p3_frames/` | The labelled outdoor frames, hard-linked from `../collections_v2/`. |
| `results/p3/` | `depressions/` (LiDAR depression candidates and the frames that see each pothole, per run), `crack_model/` (weights and leave-one-frame-out training results), `crack_predictions.csv`, `p3_per_image.csv` and `p3_results.json`. |

## Reproduce

Use Python 3.12, UV, and pdfLaTeX. Link or copy the original indoor run folders, setup video and P3 frame sample into the `raw/` layout above. The tape measurements and annotation files are included. Supply the seven outdoor replay products in a directory laid out as `<capture>/replay/`.

```bash
PAVEWATCH_OUTDOOR_REPLAYS=/path/to/outdoor/replays ./run_all.sh
```

The script uses the enclosing pipeline and reuses indoor products already present in `replay/`. The published first pass used the `runs-eb12dd6` outdoor batch. The default outdoor product directory is `pipeline/runs/`. P3 uses PyTorch and torchvision and downloads the ImageNet ResNet18 weights on first use. The generated report is `PaveWatch_P1_P2_first_pass.pdf`.

## Ground truth used

- Post-its: 1→2 is 247 cm. There is a 90° right turn at 2, then 2→3 is 189 cm. There is a 90° left turn at 3, then 3→4 is 130 cm. The path between post-its is straight.
- Runs 3–5 (30 November): tape distances between neighbouring post-its only, in `raw/p1_tape_distances.csv`. The turn angles were not measured.
- The bottom edge of the leg cardboard is 11 cm above the floor. The ruler ticks are 1 inch apart. Both checkerboards are 10 × 10 cm.
- P3 classes: an image is crack-like if any pavement crack is visible outside the operator mask. Crazing inside paint and slab or paver joints do not count. It is a pothole image if part of a pothole floor or its broken edge is visible, and nuisance-only if neither is present. Every test frame is at least 3.5 m from every training frame.
- The Pi was not reachable over SSH or Tailscale on 30 November, so the operator copied both runs by hand. All 792 files matched the recorder's SHA-256 manifests, as did the 877 files of runs 3–5.
