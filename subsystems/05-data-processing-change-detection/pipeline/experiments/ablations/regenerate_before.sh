#!/usr/bin/env bash
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
historical=${PAVEWATCH_HISTORICAL:?Set PAVEWATCH_HISTORICAL to the before-P0 pipeline checkout}
archived=${PAVEWATCH_ARCHIVED_REPLAYS:?Set PAVEWATCH_ARCHIVED_REPLAYS to the archived replay directory}
captures=${PAVEWATCH_CAPTURES:-$repo/collections_v2}
diagnostics=${PAVEWATCH_DIAGNOSTICS:-$repo/results/ablations/20261129/g0}
calibration=$historical/calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json
python=${PAVEWATCH_PYTHON:-$repo/.venv/bin/python}
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export TMPDIR="${TMPDIR:-$diagnostics/tmp}"
mkdir -p "$diagnostics/before-p0" "$TMPDIR"
shopt -s nullglob
products=("$archived"/20261128*_button-terrain-orthomosaic)
if (( ${#products[@]} == 0 )); then
    printf 'No historical replay products under %s\n' "$archived" >&2
    exit 1
fi
cd "$historical"
printf '%s\n' "$(git rev-parse HEAD)" >"$diagnostics/before-p0/pipeline-commit.txt"
failed=0
for product in "${products[@]}"; do
    run=${product##*/}
    run=${run%-terrain-orthomosaic}
    result=$diagnostics/before-p0/$run
    if [[ -f $result/hypotheses.jsonl && -f $result/manifest.json ]]; then
        printf '%s previous full-run result available\n' "$run"
        continue
    fi
    printf '%s historical baseline %s started\n' "$(date -u +%FT%TZ)" "$run"
    status=0
    nice -n 8 /usr/bin/time -v -o "$diagnostics/$run-before-p0.time" "$python" -B -m findings "$product" \
        --out "$result" --recording "$captures/$run" \
        --calibration "$calibration" --jobs 1 >"$diagnostics/$run-before-p0.log" 2>&1 || status=$?
    printf '%s\n' "$status" >"$diagnostics/$run-before-p0.exit"
    printf '%s historical baseline %s exit=%s\n' "$(date -u +%FT%TZ)" "$run" "$status"
    if (( status )); then failed=1; fi
done
printf '%s\n' "$failed" >"$diagnostics/before-p0/batch.exit"
exit "$failed"
