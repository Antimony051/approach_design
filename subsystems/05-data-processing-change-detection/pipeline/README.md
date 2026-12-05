# PaveWatch processing pipeline

The pipeline takes a Collection V2 capture through camera/LiDAR alignment, terrain replay, pavement detection, and local review. The findings stage fits LiDAR geometry from sweep evidence and detects cracks and crack networks using camera ridges checked against the original frames. Crack and pothole boxes from an RGB network are optional supporting evidence.

The implementation comes from the November 2026 `pavewatch-pipeline` workspace at `5bac5bc` with its subsequent working changes. The examples use the handheld picoScan150 and binned IMX219 ground-survey profile. Use the calibration for the rig that made the recording.

## Setup

From the design repository root, enter `subsystems/05-data-processing-change-detection/pipeline`. The commands below use Python 3.12 and UV with the pinned dependencies in `requirements.txt`. Copy or link recording directories into `collections_v2/`, or pass an absolute path. Generated replay, findings, and review outputs can go under `runs/`, `results/`, or `reviews/`.

## Import Pi recordings

On a Linux desktop with Tk, mount the Raspberry Pi card's root filesystem and open the import utility.

```bash
./bin/pavewatch-import
./bin/pavewatch-import --source /path/to/mounted/rootfs
```

Select the runs and choose a destination such as `collections_v2/`. The importer verifies the copied files with SHA-256 and checks the original recorder hashes where available. It publishes each run after verification and rejects an existing destination with the same run name.

## Run an existing replay

The following example processes the November 28 22:51:14 field run. Set the capture and replay paths to your exported files.

```bash
capture=20261128T225114134411Z_button
calibration=calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json
product="reviews/field-calibrated/${capture}-terrain-orthomosaic"
result=results/20261128T225114-findings

OPENBLAS_NUM_THREADS=1 uv run --no-project --python 3.12 --with-requirements requirements.txt \
  python -m findings "$product" --out "$result" \
  --calibration "$calibration" --recording "collections_v2/$capture"
```

For a replay in a different folder, set `product` to its path. `--calibration` supplies the exact replay calibration and its field registration results. `--recording` supplies the original camera frames and beam-clock origin for foreground checks and frame evidence. A replay with its own calibration metadata can run without those two arguments. The findings stage uses `returns.npz` when present and deduplicates the older overlapping tile returns by sweep and beam time otherwise. Old tile products may omit returns outside their tiles.

Camera noise estimation uses CUDA for large image blocks when the UV environment has a CUDA-enabled PyTorch build and a usable NVIDIA GPU. It falls back to CPU when CUDA is unavailable. Set `CUDA_VISIBLE_DEVICES=""` to force the CPU path.

## Run from a capture

```bash
OPENBLAS_NUM_THREADS=1 uv run --no-project --python 3.12 --with-requirements requirements.txt \
  python run_pipeline.py "collections_v2/$capture" \
  --calibration "$calibration" --out "runs/$capture"
```

The output contains `replay/` and `findings/`. Use `--checkpoint PATH` to save or reuse the replay solution. Use `--rig open-view` for rigs with an unobstructed camera. The tested replay profile uses a full-field binned IMX219 at 1640 × 1232 with identity orientation, Pi boottime anchors, and picoScan150 Compact scans and IMU samples. See [alignment](alignment/README.md) for calibration and batch replay. [Detector interface](DETECTOR-INTERFACE.md) documents pixel coordinates and the paired tile files.

## Review locally

On Linux, use the desktop picker to open saved findings, survey maps, camera/LiDAR alignment, and point clouds. It uses Tk, `xdg-open`, and the systemd user session for local viewer services. Pass `--workspace` to browse existing reviews and findings from the original `data_processing` workspace.

```bash
./bin/pavewatch-viewers
./bin/pavewatch-viewers --workspace /path/to/data_processing
```

In **Other viewers**, open **Registered LiDAR archive** and choose an original registered preview HTML file or its embedded archive JSON. The view supports camera-track and constant-speed placement, vertical exaggeration, and the mosaic overlay. With the original workspace selected, the picker can open its archived preview directly. The [PLY viewer](viewer/lidar_viewer.html) opens quicklook point clouds. The [3D survey viewer](viewer/survey-viewer.html) lists replay products after `terrain_batch.py` writes the catalog.

```bash
uv run --no-project --python 3.12 --with-requirements requirements.txt \
  python -m viewer.patch_viewer --findings "$result"
```

Open the loopback address printed by the server. The default is [Findings review](http://127.0.0.1:8765/findings). Use `--port 8772` if another viewer is already using the default. Click an outline or choose an item from the list. Pan and zoom, filter by status or type, and turn on a coverage layer to see where sampling was limited. A finding card shows its measurements, check outcomes, and available close-up, measured LiDAR section, and source-frame crop. Confirm, reject, retype, and reset save decisions to `review.json` alongside the automatic results. The status chips and filters reflect applied reviewer decisions. The Patch viewer link opens the existing per-tile inspection modes for the same replay. Run with `--reviews PATH` to browse a replay or a directory of products by itself. The findings page can also open a copied results folder on its own. Crack findings show their raw-frame multi-view crops, persistence, fitted width profile and any context-mask overlap. **Crack SNR** overlays the camera ridge strength on the run map.

## Optional RGB network detections

Run a supplied RDD-style detector over the mosaic with `python -m findings.network REPLAY --weights MODEL.onnx --out DETECTIONS.jsonl`. ONNX models need `onnxruntime` and `.pt` checkpoints need `ultralytics` in the UV environment. The adapter resamples the mosaic to 5, 8 and 12 mm per pixel, because RDD2022 checkpoints were trained on forward-facing road photos, then merges the boxes with class-wise non-maximum suppression. `--classes` gives the model's class names in index order (default `D00 D10 D20 D40`). Each detection records the checkpoint's SHA-256, and the findings manifest lists every checkpoint under `detectors.network_checkpoints`. Never commit weights.

Pass the file to the findings command with `--detections DETECTIONS.jsonl`. Each line defines a detection in original pixel-edge coordinates after undoing resize and letterboxing. Omit `tile_id` for full-mosaic coordinates. Supported types are `crack` and `pothole`.

```json
{"tile_id":"r000768_c004608","bbox_xyxy":[105,82,290,211],"type":"pothole","score":0.81,"model":"example-checkpoint"}
```

A box that overlaps a camera crack trace adds network evidence to it. Unmatched crack boxes fall back to tracing inside the box. A refitted LiDAR depression at least 0.15 m long can appear as an unconfirmed pothole without a box. Limited footprint coverage is allowed for review when the rim and scan tracks still meet the sampling checks and independent held-out returns reproduce the depression. RGB boxes can add evidence when registration supports the match. Model scores remain provisional pending labeled development data.

### Pothole RGB experiment

The optional experiment runs the team's `camera-v0` segmentation bundle. Set `subsystem` to the `camera-pipeline` directory on the `pavewatch-camera-processing` branch in a separate checkout and `camera_bundle` to the directory holding the supplied model bundle. Use a UV environment with the pipeline requirements and PyTorch and torchvision installed.

```bash
PYTHONPATH="$subsystem/src" uv run --no-project --python "$VIRTUAL_ENV/bin/python" \
  python -m experiments.rgb_potholes REPLAY --camera-bundle "$camera_bundle" \
  --out results/rgb-potholes
```

Pass multiple replay paths to scan several captures. For comparison, use `--rdd-weights MODEL.safetensors` with the four-class `dronefreak/rdd2022-yolov8s` checkpoint and install `ultralytics` and `safetensors` in the environment. Use `--device cpu` without CUDA. Each capture exports a `RUN.jsonl` accepted by `--detections` and a `RUN.json` with the input raster, model hash, thresholds, and runtime. Pixel coordinates belong to the listed replay grid. Use separate output directories for different crops or models.

Screen existing exports against their source mosaics without rerunning inference.

```bash
uv run --no-project --python 3.12 --with-requirements requirements.txt \
  python -m experiments.prune_rgb_potholes REPLAY --sources TEAM_OUTPUT RDD_OUTPUT \
  --out results/pruned-rgb-potholes
```

The screen checks physical box dimensions, elongation, image coverage, and yellow or orange foreground relative to nearby pavement. It also merges overlapping proposals. The per-capture JSONL files contain surviving boxes in the original mosaic coordinates. The summary and discarded rows record the checks that fired. A box can fail more than one check. These thresholds are provisional and the surviving RGB boxes need review.

Pass the screened output directory to `--detections` in either findings command. The pipeline selects the matching `RUN.jsonl` and validates its mosaic grid when the export includes raster metadata. A screened RGB pothole can appear as unconfirmed after passing the model score floor, even below the 0.15 m LiDAR measurement floor. Automatic confirmation requires a single registered LiDAR match with adequate scan coverage, independent held-out reproduction, a better fit than a flat plane, and depth above measurement uncertainty. Other unresolved checks can still keep that match unconfirmed.

## Outputs and first-pass scope

| File | Contents |
| --- | --- |
| `manifest.json` | Completed run, input hashes, calibration and detector metadata, thresholds and counts |
| `findings.jsonl` | Confirmed, unconfirmed and context records with run-local geometries and measurements |
| `hypotheses.jsonl` and `observations.jsonl` | All hypotheses and their source observations, including rejected proposals and their reasons |
| `coverage.npz` and `coverage.json` | 20 mm sampling and image-quality grids, provisional coverage summaries and warning polygons |
| `overlay.json`, `site_plan.jpg`, and `evidence/` | Map overlays and review images |
| `review.json` | Optional reviewer decisions, tied to the result manifest |

This first pass refits compact depressions, rises and open steps on individual returns. It measures utility fixtures when a repeated slot pattern and verified registration are available. Sweep ramp proposals remain available for development of grade-break findings. Absolute slope, later catalogue types, label-based P2/P3 scoring, and field calibration of detectability are follow-on work. The coverage values describe a preliminary sampling screen. A zero count paired with that screen gives no surveyed absence claim.

Results are staged in a temporary directory and published after success. Choose a new output path for each run. Generated results, captures and model weights are ignored by Git.

## Source and checks

- The [acquisition subsystem](../../03-sensor-payload-acquisition/recorder/README.md) contains the Collection V2 recorder for Raspberry Pi OS.
- `terrain_*.py`, `mosaic_camera.py`, `lidar_motion.py`, and `alignment/` implement replay and calibration.
- `pavement/` contains the sweep, LiDAR relief and intensity, and camera cue detectors shared by the findings and patch review code.
- `legacy/` reads the older survey recordings and quicklook PLY files. From the pipeline root, run `python -m legacy.survey_analyze CAPTURE_OR_PLY --out reviews/legacy` in the UV environment.
- [Rubric experiments](experiments/rubric/README.md) hold the P1–P3 evaluation and report sources. [Ablation notes](docs/ABLATIONS.md) describe the archived comparison and its inputs. The optional field range check runs as `python -m range_check.quick_capture --help` with Matplotlib available.

```bash
uv run --no-project --python 3.12 --with-requirements requirements.txt python -m unittest discover -q
```

`tests/test_replay_smoke.py` replays a 10 s excerpt of the 22:51:14 capture when it is available under `collections_v2/` or in the directory named by `PAVEWATCH_CAPTURES`. The test skips when the capture is absent. Replay `metrics.json` and findings `manifest.json` record the repository commit, tracked changes within the pipeline, and the NumPy, SciPy and OpenCV versions. Findings flag `REPLAY_COMMIT_DIFFERS` when the two stages came from different commits.

### Synthetic calibration targets

Run `python -m findings.inject REPLAY --out INJECTED --truth TRUTH.jsonl --seed 4512` in the same UV environment. Supply `--recording` and `--calibration` when the matching Collection V2 capture and calibration cannot be found in the workspace. `--existing` accepts a baseline findings directory or JSONL so the controls can avoid real features. `--lidar-only` selects geometry controls. For injected cracks, pass the original recording and calibration when generating findings on the injected replay, so multi-view checks read the synthetic overrides.

Run `python -m findings.score FINDINGS --truth TRUTH.jsonl --out SCORE.json` to compare the resulting hypotheses with the planted controls.

### Replay imagery

New replays preserve the requested mosaic spacing and store covered areas in `mosaic/index.json` and native PNG tiles, with registered source-frame provenance beside each tile. `orthomosaic.pgw` describes the index's global pixel grid. The preview PNGs are for display. The findings and patch viewers also read earlier single-image replays.

Use **Label cracks** in the findings viewer to draw evaluation windows, crack lines and network outlines. Label two or three windows of at least 4 × 2.5 m per run, with one designated **Held out**. Labels are stored in `labels/<capture>.jsonl` across reruns. Score the held-out windows with `python -m findings.score FINDINGS --labels LABELS.jsonl --out SCORE.json`. Use `--split development` to inspect settings on development windows.
