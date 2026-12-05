# Processing ablations, pass 2

## Run the tools

From the pipeline directory, use `uv venv --python 3.12` and `uv pip sync requirements.txt` to create the environment used by the batch scripts. Set `PAVEWATCH_CAPTURES` to the Collection V2 archive when it is outside `collections_v2/`.

- `bash experiments/ablations/regenerate.sh` replays and scores the seven November 28 captures under `runs/`.
- `bash experiments/ablations/refindings.sh` uses `PAVEWATCH_REPLAYS`, `PAVEWATCH_FINDINGS`, and `PAVEWATCH_CAPTURES` to regenerate findings on existing replays.
- `bash experiments/ablations/regenerate_before.sh` uses `PAVEWATCH_HISTORICAL` and `PAVEWATCH_ARCHIVED_REPLAYS` to run the archived baseline checkout. Pass absolute paths to the batch scripts.
- Run the audit modules and `experiments.ablations.g1_harness` with `uv run --no-project --python 3.12 --with-requirements requirements.txt python -m MODULE --help` for their input options. The dense audit requires the pass-1 workspace.

The remaining sections record the original working locations and experiment status.

## Gates and provenance

The seven-run field regeneration on `gpu-dev-vm` uses `58026557fcc3be4aeb8ed66d001c79d1b808b669`, the commit containing P0-1 through P0-7 and P1-1 through P1-11. The approved server workspace is `/opt/pavewatch-ablation-redo-HOFA8vod/complete-p1/`. Each replay starts with an empty pose-checkpoint slot. An earlier checkout at `0695ee6` supplied three diagnostic replays while the P1 fixes were being finished.

| Gate | Status | Evidence needed |
| --- | --- | --- |
| G0 field evidence | Running | Seven 3 mm replays and findings products, individual P0 field checks and historical counts. |
| G1 harness validity | Pending | Raw-frame crack appearance per run, easy-target recall, and per-target loss codes from the canonical harness. The historical dense-collapse diagnosis is recorded below. |
| G2 labels and controls | BLOCKED | User-reviewed crack labels and ordinary pavement control strips. |

Remote run logs and measurements are under `pavewatch-pipeline/results/ablations/20261129/g0/` in the complete-P1 workspace. They record the commit, host, calibration digest, dependency versions, and replay and findings resource usage. Replays publish under `pavewatch-pipeline/runs/<capture>/`. The coordinator runs the field audit after regeneration. The historical batch supplies the before-P0 counts from the archived replays.

The [initial field audit](../results/ablations/20261129/g0/preflight-0695ee6/field-audit.md) covers the three required fresh solves. All rendered at 3 mm. Replays took 271–345 s with 728–774 MiB peak RSS. The 22:55:44 replay remained unverified. The 22:51:14 and 23:07:19 registration shifts agreed with the calibration reference to within 0.33 mm.

Held-out LiDAR p95 changed by more than 5% on those runs, which needs explanation in the field verification. For the 22:55:44 replay, applying the old eligibility masks at the same solved pose moved p95 from 14.66 mm to 18.72 mm, near the archived 18.32 mm. The 22:51:14 replay also changed after the old masks were restored, so its change cannot be attributed to the masks alone. [Held-out mask audit](../results/ablations/20261129/g0/preflight-0695ee6/held-out-mask-attribution.json)

## Historical diagnostics

The first pass at `b2b9e08` is a record of the old pilot. Its camera and geometry stages and operating points differ from the protocol for this pass.

### Dense proposal collapse on 23:03:26

The saved truth contains 36 targets. The archived code reproduced all four matched proposal IDs. Six targets had any cell or adjacent-beam pair inside their footprint that cleared the seed rule. The two windows had median local plane scatter of about 3.5 and 12.1 mm. The median step gates were 56.5 and 69.6 mm, versus 16.4 and 11.7 mm in the 22:51:14 reference windows. Pass 1 used 6–24 mm injections.

Capping only the plane-scatter component at 3 mm in the archived code raised proposal hits from 4 to 20 on 23:03:26 and from 22 to 23 on 22:51:14. The sensitivity check isolates the local noise term as a major cause of the proposal loss. It offers no measured false-positive trade-off. The dim capture's image brightness was outside the proposal calculation.

[Per-target dense diagnostics](../results/ablations/20261129/g0/preflight-0695ee6/pass1-dense-collapse.json)

### Paint stripe elevation on 22:51:14

The regenerated replay gave a median offset of +22.4 mm across the two pavement flanks in 14 sections at the stripe. The painted and asphalt supports shared zero sweeps in those sections. The 90th percentile of the sections' terrain support distances at p95 was 0.4 mm. The fitted camera-height departure was +6.3 mm at the painted returns. Within 38 sweeps with local paint and asphalt, the 63 boundary comparisons gave a median of +1.6 mm and a 10th to 90th percentile range of −13.9 to +21.1 mm. Pose and physical surface shape remain confounded across the stripe. [Stripe audit](../results/ablations/20261129/g0/preflight-0695ee6/pass1-stripe-investigation.json)

## Comparison status

`NOT RUN` means the paired comparison awaits its gates. `BLOCKED` identifies a missing labeled control or physical capture. The baseline, samples, metric intervals and rule clauses are recorded when a comparison completes.

| Candidate | Status | Baseline | Data | Samples | Metric difference and 95% CI | Rule clauses | Artifacts or reason |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A1 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| A2 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| A3 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| A4 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| A5 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| A6 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| A7 | BLOCKED | — | — | — | — | pending | G2 labels |
| B1 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| B2 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| B3 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| B4 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| B5 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| B6 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| B7 | BLOCKED | — | — | — | — | pending | G2 curb, grass and pavement controls |
| C1 | BLOCKED | — | — | — | — | pending | Out-and-back pass with surveyed levels |
| C2 | NOT RUN | — | — | — | — | pending | G0 and G1 |
| C3 | BLOCKED | — | — | — | — | pending | Two crossing passes over the same strip |
| D1 | BLOCKED | — | — | — | — | pending | G2 labels |

## Required captures

- C1 needs an out-and-back capture over the same strip, three control points and digital-level readings at three marked spots.
- C3 needs two crossing passes over the same strip with sufficient common pavement and stable features.

## Acceptance criteria

Each completed comparison uses identical windows and targets, at least five operating points, and a paired window bootstrap with at least 2,000 resamples. At the matched false-positive level, the pooled improvement interval must exclude zero and the point estimate must improve on at least five of seven runs. Each other primary metric must avoid a confidence interval entirely beyond a 5% relative regression. False findings must stay at or below the reference. The original method protocol also sets a twofold limit on end-to-end runtime.
