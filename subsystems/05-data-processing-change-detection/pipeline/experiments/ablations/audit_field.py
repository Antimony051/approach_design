"""Collect G0 evidence from the normal replay and findings entry points."""

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re

import numpy as np
from scipy.spatial import cKDTree

from alignment.common import registration_evidence
from findings.canvas import json_lines, read_returns


GEOMETRY = {"depression", "raised_area", "vertical_step"}
SHOE_IDS = ("F-0315", "F-0398")
COVERAGE_IDS = ("F-6571", "F-6419")
REFERENCE_FIELDS = ("height_plateau_mm", "height_p95_mm", "median_step_height_mm",
                    "max_step_height_mm", "step_height_mm")
HEIGHT_CHECK = "height_disagreement_mm_p50_p90_p95"


def read(path):
    return json.loads(path.read_text()) if path.is_file() else None


def path_time(path):
    if not path.is_file():
        return None
    report = path.read_text()
    elapsed = re.search(r"Elapsed \(wall clock\) time \(h:mm:ss or m:ss\):\s+([\d:.]+)", report)
    memory = re.search(r"Maximum resident set size \(kbytes\):\s+(\d+)", report)
    if not elapsed or not memory:
        return None
    value = 0.
    for part in elapsed.group(1).split(":"):
        value = 60 * value + float(part)
    return {"wall_s": value, "peak_rss_mib": float(memory.group(1)) / 1024}


def size_counts(records):
    counts = Counter((r["type"], r["status"]) for r in records if r["status"] == "rejected" or r["finding_id"])
    return [{"type": k, "status": s, "count": n} for (k, s), n in sorted(counts.items())]


def flags(records, code):
    return [r for r in records if code in r.get("reasons", [])]


def trajectory(path):
    with path.open(newline="") as handle:
        return {row["frame_index"]: np.array([float(row["x_m"]), float(row["y_m"])])
                for row in csv.DictReader(handle)}


def align_legacy(current, prior):
    frames = sorted(current.keys() & prior.keys())
    if len(frames) < 3:
        return np.eye(2), np.zeros(2), None
    source = np.stack([prior[f] for f in frames])
    target = np.stack([current[f] for f in frames])
    center, goal = source.mean(axis=0), target.mean(axis=0)
    u, _, vh = np.linalg.svd((source - center).T @ (target - goal))
    sign = np.diag([1., np.linalg.det(u @ vh)])
    matrix = u @ sign @ vh
    shift = goal - center @ matrix
    errors = np.linalg.norm(source @ matrix + shift - target, axis=1)
    return matrix, shift, float(np.median(errors))


def geometry_amplitude(record):
    fit = record.get("measurements", {})
    values = [fit[k]["value"] for k in REFERENCE_FIELDS if fit.get(k, {}).get("value") is not None]
    return max(values) if values else None


def hypothesis_info(r, path):
    return {k: r.get(k) for k in ("hypothesis_id", "finding_id", "type", "status",
                                "centroid_local_m", "primary_reason", "reasons", "files")} | {
        "amplitude_mm": geometry_amplitude(r),
        "distance_to_path_m": round(float(path.query(r["centroid_local_m"][:2])[0]), 4),
    }


def foreground(records, path):
    near = []
    for record in records:
        if record["type"] not in ("raised_area", "vertical_step"):
            continue
        amplitude = geometry_amplitude(record)
        if amplitude is not None and amplitude >= 40:
            candidate = hypothesis_info(record, path)
            if candidate["distance_to_path_m"] <= .6:
                near.append(candidate)
    return sorted(near, key=lambda r: (-r["amplitude_mm"], r["hypothesis_id"]))


def historical_locations(legacy, records, path, matrix, shift):
    old = {record["finding_id"]: record for record in legacy if record["finding_id"]}
    active = [r for r in records if r["type"] in GEOMETRY | {"curb_or_edge", "joint"}]
    xy = np.asarray([r["centroid_local_m"][:2] for r in active], dtype=float).reshape(-1, 2)
    geometry = cKDTree(xy)
    result = {}
    swath = [r["finding_id"] for r in old.values() if r["type"] == "vertical_step"
             and r["centroid_local_m"][1] < -1.6]
    for fid in sorted(set(SHOE_IDS + COVERAGE_IDS + tuple(swath))):
        feature = old.get(fid)
        if feature is None:
            continue
        center = np.array(feature["centroid_local_m"][:2]) @ matrix + shift
        indices = geometry.query_ball_point(center, .32, return_sorted=True)
        nearest = sorted(indices, key=lambda j: float(np.linalg.norm(xy[j] - center)))[:12]
        options = [hypothesis_info(active[j], path) | {"offset_from_legacy_m": round(
            float(np.linalg.norm(xy[j] - center)), 4)} for j in nearest]
        result[fid] = {"prior_type": feature["type"], "prior_status": feature["status"],
                       "prior_centroid_m": feature["centroid_local_m"], "aligned_centroid_m": center.tolist(),
                       "nearby_hypotheses": options}
    return result


def replay_evidence(product, prior, calibration, timing):
    metrics = read(product / "replay/metrics.json")
    baseline = read(prior / "metrics.json")
    if metrics is None:
        return None
    return_manifest = metrics["returns"]
    archive_index = list(json_lines(prior / "tiles/index.jsonl"))
    old_returns, _ = read_returns(prior.resolve(), archive_index, {})
    validation = metrics["validation"]["lidar_sweeps_withheld"][HEIGHT_CHECK]
    archived = baseline["validation"]["lidar_sweeps_withheld"][HEIGHT_CHECK]
    deltas = [100 * (new - old) / old if old else None for new, old in zip(validation, archived)]
    registration = metrics["registration"]
    held = registration_evidence(calibration, product.name)
    old_shift = held.get("held_out_residual_mm")
    shift = registration.get("residual_mm")
    agree = abs(shift - old_shift) if shift is not None and old_shift is not None else None
    warnings = metrics.get("warnings", [])
    return {
        "requested_gsd_mm": metrics["raster"]["requested_pixel_size_m"] * 1000,
        "gsd_mm": metrics["raster"]["pixel_size_m"] * 1000,
        "archived_gsd_mm": baseline["raster"]["pixel_size_m"] * 1000,
        "mosaic_tiles": metrics["raster"]["mosaic_tile_count"],
        "returns": return_manifest["count"],
        "archived_tiles_unique_returns": len(old_returns.xyz),
        "reused_pose_checkpoint": metrics["trajectory"]["reused_pose_checkpoint"],
        "registration_status": registration["status"], "reference_registration_status": held["status"],
        "registration_residual_mm": shift, "reference_registration_residual_mm": old_shift,
        "difference_from_reference_registration_mm": agree,
        "registration_segments": registration.get("segments", []),
        "held_out_lidar_disagreement_mm_p50_p90_p95": validation,
        "archived_lidar_disagreement_mm_p50_p90_p95": archived,
        "held_out_lidar_disagreement_pct_change": deltas,
        "pose_quality_samples": len(metrics["pose_quality"]["samples"]),
        "run_warnings": warnings, "replay_resource": timing,
    }


def findings_evidence(product, prior, before, timing):
    manifest = read(product / "findings/manifest.json")
    if manifest is None:
        return None
    old_path = before / product.name / "hypotheses.jsonl"
    old = list(json_lines(old_path)) if old_path.is_file() else None
    recent = list(json_lines(product / "findings/hypotheses.jsonl"))
    current = trajectory(product / "replay/trajectory.csv")
    tree = cKDTree(np.stack(list(current.values())))
    foreground_inventory = foreground(recent, tree)
    detector = manifest["detectors"]["camera_cracks"]
    photos = detector.get("overview_files", [])
    known = {}
    delta = None
    if old and "225114" in product.name:
        rotation, shift, delta = align_legacy(current, trajectory(prior / "trajectory.csv"))
        known = historical_locations(old, recent, tree, rotation, shift)
    close = [item for item in foreground_inventory if item["finding_id"]]
    fine = [r for r in recent if r["type"] in ("crack", "crack_network")]
    context_flags = ("CONTEXT_FIXTURE", "PAINT_EDGE", "DEBRIS", "MOSAIC_SEAM", "MULTIVIEW_UNAVAILABLE")
    return {
        "counts": manifest["counts"],
        "per_type_and_status": size_counts(recent),
        "prior_per_type_and_status": size_counts(old) if old is not None else None,
        "unconfirmed_per_100_m2": manifest.get("unconfirmed_per_100_m2"),
        "unconfirmed_pose_low_confidence": sum(r["status"] == "unconfirmed" for r in flags(recent, "POSE_LOW_CONFIDENCE")),
        "prior_unconfirmed": sum(r["status"] == "unconfirmed" and r["finding_id"] is not None for r in old) if old is not None else None,
        "geometry_outside_survey_area": len(flags(recent, "OUTSIDE_SURVEY_AREA")),
        "returns_source": manifest["returns_source"],
        "crack_detector": detector,
        "crack_context_code_counts": {code: len(flags(fine, code)) for code in context_flags},
        "exported_cracks_with_context_code": {code: sum(r["finding_id"] is not None for r in flags(fine, code))
                                              for code in context_flags},
        "crack_overview_files": photos,
        "missing_overviews": [name for name in photos if not (product / "findings" / name).is_file()],
        "pose_plot": "findings/evidence/pose_quality.png" if (product / "findings/evidence/pose_quality.png").is_file() else None,
        "pose_alignment_residual_m": delta,
        "old_locations": known,
        "high_geometry_near_path": foreground_inventory,
        "exported_high_geometry_near_path": close,
        "findings_resource": timing,
    }


def markdown(data, report_path):
    rows = [
        "## G0 field regeneration", "",
        "The complete field checks and the full path-side inventory are available in the per-run audit JSON. "
        "Registration comparisons use the original held-out field-refinement residual.", "",
        "| Run UTC | GSD mm | Fresh solve | Returns, now / archival tiles | Registration | Findings C/U/X/R | "
        "Unconfirmed / 100 m² | Replay s / peak MiB | Findings s / peak MiB |",
        "| --- | ---: | --- | ---: | --- | --- | ---: | ---: | ---: |",
    ]
    for run, r in data.items():
        replay, findings = r["replay"], r["findings"]
        time = run[9:11] + ":" + run[11:13] + ":" + run[13:15]
        if replay is None:
            rows.append(f"| {time} | pending | — | — | — | — | — | — | — |")
            continue
        stage = replay["replay_resource"]
        stage = f"{stage['wall_s']:.1f} / {stage['peak_rss_mib']:.0f}" if stage else "pending"
        later = findings["findings_resource"] if findings else None
        later = f"{later['wall_s']:.1f} / {later['peak_rss_mib']:.0f}" if later else "pending"
        counts = "/".join(str(findings["counts"][key]) for key in ("confirmed", "unconfirmed", "context", "rejected")) if findings else "pending"
        unconf = findings["unconfirmed_per_100_m2"] if findings else None
        gsd = replay["gsd_mm"]
        reuse = "yes" if not replay["reused_pose_checkpoint"] else "no"
        rows.append(f"| {time} | {gsd:g} | {reuse} | {replay['returns']:,} / {replay['archived_tiles_unique_returns']:,} | "
                    f"{replay['registration_status']} | {counts} | {unconf if unconf is not None else '—'} | {stage} | {later} |")
    rows += ["", "C/U/X/R denote confirmed, unconfirmed, context, and rejected.", ""]
    for run, r in data.items():
        findings = r["findings"]
        if findings:
            prefix = f"../../../../runs/{run}/"
            evidence = [f"[Crack overviews for {run}]({prefix}findings/{findings['crack_overview_files'][0]})"] if findings["crack_overview_files"] else []
            if findings["pose_plot"]:
                evidence.append(f"[Pose quality]({prefix}{findings['pose_plot']})")
            if evidence:
                rows.append("- " + " · ".join(evidence))
    report_path.write_text("\n".join(rows) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Workspace containing inputs/archived-replays.")
    parser.add_argument("--archived", type=Path, help="Directory of the archived replay products.")
    parser.add_argument("--results", type=Path, help="Batch diagnostics directory.")
    parser.add_argument("--runs", type=Path, help="Directory of the regenerated run products.")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    workspace = args.root or repo
    results = args.results or repo / "results/ablations/20261129/g0"
    calibration = read(repo / "calibration/session_20261128T081014Z_PwsVha/field_refinement/transform.json")
    archived = sorted((args.archived or workspace / "inputs/archived-replays").glob("*_button-terrain-orthomosaic"))
    reports = {}
    for prior in archived:
        run = prior.name.removesuffix("-terrain-orthomosaic")
        product = (args.runs or repo / "runs") / run
        reports[run] = {
            "replay": replay_evidence(product, prior, calibration,
                                      path_time(results / f"{run}-replay.time")),
            "findings": findings_evidence(product, prior, results / "before-p0",
                                          path_time(results / f"{run}-findings.time")),
        }
    if len(reports) != 7:
        raise ValueError(f"Expected seven archived runs, found {len(reports)}")
    target = results / "field-audit.json"
    staging = target.with_suffix(".pending")
    staging.write_text(json.dumps(reports, indent=2, allow_nan=False) + "\n")
    staging.replace(target)
    markdown(reports, results / "field-audit.md")
    print(f"G0 field audit: {sum(row['replay'] is not None for row in reports.values())}/7 replays, "
          f"{sum(row['findings'] is not None for row in reports.values())}/7 findings products.")


if __name__ == "__main__":
    main()
