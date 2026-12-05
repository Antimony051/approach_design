#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
capture_root=${PAVEWATCH_CAPTURES:-$repo/collections_v2}
diagnostics=${PAVEWATCH_DIAGNOSTICS:-$repo/results/ablations/20261129/g0}
calibration=$repo/calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json
python=${PAVEWATCH_PYTHON:-$repo/.venv/bin/python}
checkpoints=${PAVEWATCH_CHECKPOINTS:-$diagnostics/checkpoints}
jobs=${PAVEWATCH_JOBS:-2}
run_root=${PAVEWATCH_RUNS:-$repo/runs}
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export TMPDIR="${TMPDIR:-$diagnostics/tmp}"
mkdir -p "$diagnostics" "$run_root" "$checkpoints" "$TMPDIR"
cd "$repo"

commit=$(git rev-parse HEAD)
if [[ -f $diagnostics/pipeline-commit.txt && $(<"$diagnostics/pipeline-commit.txt") != "$commit" ]]; then
    printf 'This results directory belongs to a different pipeline commit.\n' >&2
    exit 1
fi

stage() {
    local run=$1 step=$2
    local output=$run_root/$run
    local checkpoint=$checkpoints/$run.npz
    local result=0
    printf '%s %s %s started\n' "$(date -u +%FT%TZ)" "$run" "$step"
    if [[ $step == replay && -f $output/replay/metrics.json ]]; then
        printf '%s replay already published\n' "$run"
        return
    fi
    if [[ $step == findings && -f $output/findings/manifest.json ]]; then
        printf '%s findings already published\n' "$run"
        return
    fi
    /usr/bin/time -v -o "$diagnostics/$run-$step.time" "$python" -B run_pipeline.py \
        "$capture_root/$run" --stage "$step" --out "$output" --calibration "$calibration" \
        --checkpoint "$checkpoint" --rig handheld --pixel-m .003 --jobs "$jobs" \
        >"$diagnostics/$run-$step.log" 2>&1 || result=$?
    printf '%s\n' "$result" >"$diagnostics/$run-$step.exit"
    printf '%s %s %s exit=%s\n' "$(date -u +%FT%TZ)" "$run" "$step" "$result"
    return "$result"
}

if [[ ${1:-} == --capture ]]; then
    stage "$2" replay && stage "$2" findings
    exit
fi

printf '%s\n' "$commit" >"$diagnostics/pipeline-commit.txt"
hostname >"$diagnostics/host.txt"
sha256sum "$calibration" >"$diagnostics/calibration-sha256.txt"
env OPENBLAS_NUM_THREADS=1 "$python" -B -c 'import cv2,numpy,scipy,sys; print(sys.version); print(numpy.__version__, scipy.__version__, cv2.__version__)' \
    >"$diagnostics/versions.txt"

runs=(
    20261128T225114134411Z_button
    20261128T225544878192Z_button
    20261128T230719239009Z_button
    20261128T224507382630Z_button
    20261128T225315678290Z_button
    20261128T230326611730Z_button
    20261128T231036551193Z_button
)
parallel=${PAVEWATCH_ABLATION_WORKERS:-3}
result=0
printf '%s\n' "${runs[@]}" | xargs -r -P "$parallel" -n 1 bash "$repo/experiments/ablations/regenerate.sh" --capture || result=$?
printf '%s\n' "$result" >"$diagnostics/batch.exit"
printf '%s batch exit=%s\n' "$(date -u +%FT%TZ)" "$result"
exit "$result"
