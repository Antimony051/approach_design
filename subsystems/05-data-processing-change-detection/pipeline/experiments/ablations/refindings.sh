#!/usr/bin/env bash
# Rerun only the findings stage on published replays, writing to a new results root.
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
replays=${PAVEWATCH_REPLAYS:?Set PAVEWATCH_REPLAYS to a directory of <capture>/replay products}
out=${PAVEWATCH_FINDINGS:?Set PAVEWATCH_FINDINGS to a new results directory}
captures=${PAVEWATCH_CAPTURES:?Set PAVEWATCH_CAPTURES to the Collection V2 directory}
python=${PAVEWATCH_PYTHON:-$repo/.venv/bin/python}
jobs=${PAVEWATCH_JOBS:-4}
calibration=$repo/calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
mkdir -p "$out"
cd "$repo"
if [[ ${1:-} == --capture ]]; then
    run=$2
    if [[ -f $out/$run/manifest.json ]]; then
        printf '%s already published\n' "$run"; exit 0
    fi
    printf '%s %s findings started\n' "$(date -u +%FT%TZ)" "$run"
    status=0
    /usr/bin/time -v -o "$out/$run.time" "$python" -B -m findings "$replays/$run/replay" --out "$out/$run" \
        --calibration "$calibration" --recording "$captures/$run" --jobs "$jobs" >"$out/$run.log" 2>&1 || status=$?
    printf '%s %s findings exit=%s\n' "$(date -u +%FT%TZ)" "$run" "$status"
    exit "$status"
fi
git rev-parse HEAD >"$out/pipeline-commit.txt"
ls "$replays" | grep '_button$' | sort | xargs -r -P "${PAVEWATCH_WORKERS:-3}" -n 1 bash "$0" --capture
