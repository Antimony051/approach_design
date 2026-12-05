#!/usr/bin/env bash
# Reproduce the first-pass rubric analysis using the archived inputs.
set -euo pipefail
cd "$(dirname "$0")"

RUN1=raw/runs/run1_walk_20261129T071934268503Z_button
RUN2=raw/runs/run2_static_20261129T072109622771Z_button
REPLAY=replay/run1_20261129T071934268503Z_button
PIPE=$(cd ../.. && pwd)
CAL=$PIPE/calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json
UV=(uv run -q --no-project --python 3.12 --with-requirements "$PIPE/requirements.txt")
UVP=("${UV[@]}" python)
UVA=("${UV[@]}" --with pillow --with matplotlib python -I)
UVT=("${UV[@]}" --with torch --with torchvision --with scikit-learn python -I)
OUTDOOR=${PAVEWATCH_OUTDOOR_REPLAYS:-$PIPE/runs}
OUTDOOR_RUNS="224507382630 225114134411 225315678290 225544878192 230326611730 230719239009 231036551193"
export OPENBLAS_NUM_THREADS=1

for input in "$RUN1" "$RUN2" raw/runs/run{3,4,5}_walk_* raw/p3_frames raw/setup_video/1000010285.mp4; do
  if [[ ! -e $input ]]; then
    printf 'Missing rubric input: %s\n' "$input" >&2
    exit 1
  fi
done
for r in $OUTDOOR_RUNS; do
  product=$OUTDOOR/20261128T${r}Z_button/replay
  if [[ ! -f $product/metrics.json ]]; then
    printf 'Missing outdoor replay: %s\n' "$product" >&2
    exit 1
  fi
done
mkdir -p replay figures

# Replays of the walking runs: run 1 (29 Nov) and the repeat runs 3-5 (30 Nov)
for run in raw/runs/run*_walk_*; do
  name=$(basename "$run"); out="replay/${name/_walk/}"
  if [ ! -d "$out" ]; then
    tmp=$(mktemp -d -p replay .replay.XXXX)
    rmdir "$tmp"
    "${UVP[@]}" "$PIPE/run_pipeline.py" "$run" --calibration "$CAL" --out "$tmp" --stage replay
    mv "$tmp/replay" "$out" && rmdir "$tmp"
  fi
done

"${UVA[@]}" scripts/video_board_heights.py raw/setup_video/1000010285.mp4 --out results/setup_video
"${UVP[@]}" scripts/static_rig_pose.py "$RUN2" --calibration "$CAL" \
  --video-heights results/setup_video/video_board_heights.json --out results/run2_static
"${UVA[@]}" scripts/mosaic_reference.py "$REPLAY" --out results/mosaic_reference.json --review figures/mosaic_reference_review.jpg
"${UVA[@]}" scripts/evaluate_p1.py "$REPLAY" --recording "$RUN1" --calibration "$CAL" \
  --reference results/mosaic_reference.json --static results/run2_static/static_rig_pose.json --out results/p1
"${UVA[@]}" scripts/detect_targets.py "$REPLAY" --out results/detection
for h in 0.010 0.015 0.020 0.025 0.030; do
  "${UVA[@]}" scripts/evaluate_p2.py "$REPLAY" --detections results/detection/detections.json \
    --reference results/mosaic_reference.json --boxes raw/box_dimensions.txt \
    --out "results/p2_threshold_sweep/h$h" --height-min "$h" > /dev/null
done
"${UVA[@]}" scripts/evaluate_p2.py "$REPLAY" --detections results/detection/detections.json \
  --reference results/mosaic_reference.json --boxes raw/box_dimensions.txt --out results/p2
# P1 repeat runs: post-its tracked in the frames, scored against the tape distances
for n in 3 4 5; do
  "${UVA[@]}" scripts/p1_tape_runs.py replay/run${n}_* --recording raw/runs/run${n}_walk_* --calibration "$CAL" \
    --seeds labels/p1_postit_seeds.csv --tape raw/p1_tape_distances.csv --out results/p1_runs/run$n > /dev/null
done
"${UVA[@]}" scripts/p1_tape_figures.py --results results/p1_runs --replays replay/run3_* replay/run4_* replay/run5_* \
  --out figures
# P3: LiDAR potholes per outdoor run, the crack patch classifier, scoring and figures
for r in $OUTDOOR_RUNS; do
  "${UVA[@]}" scripts/p3_depressions.py "$OUTDOOR/20261128T${r}Z_button/replay" --calibration "$CAL" \
    --out "results/p3/depressions/20261128T${r}Z_button.json" > /dev/null
done
"${UVT[@]}" scripts/p3_cracks.py train --labels labels/p3_dev_patches.txt --frames raw/p3_frames \
  --out results/p3/crack_model > /dev/null
"${UVT[@]}" scripts/p3_cracks.py predict --model results/p3/crack_model/crack_model.npz \
  --images labels/p3_test_images.csv --frames raw/p3_frames --out results/p3/crack_predictions.csv > /dev/null
"${UVP[@]}" -I scripts/p3_evaluate.py --labels labels/p3_test_images.csv --cracks results/p3/crack_predictions.csv \
  --depressions results/p3/depressions --training results/p3/crack_model/crack_training.json --out results/p3
"${UVA[@]}" scripts/p3_figures.py --frames raw/p3_frames --replays "$OUTDOOR" --results results/p3 \
  --calibration "$CAL" --out figures
"${UVA[@]}" scripts/make_figures.py --work results --replay "$REPLAY" \
  --video raw/setup_video/1000010285.mp4 --run2 "$RUN2" --out figures
(cd report && pdflatex -interaction=nonstopmode -halt-on-error PaveWatch_P1_P2_first_pass.tex > /dev/null \
  && pdflatex -interaction=nonstopmode PaveWatch_P1_P2_first_pass.tex > /dev/null \
  && mv PaveWatch_P1_P2_first_pass.pdf .. && rm -f ./*.aux ./*.log ./*.out)
echo "Done."
