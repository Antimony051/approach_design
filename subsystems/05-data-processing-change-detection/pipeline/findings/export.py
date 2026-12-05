"""Publish the reproducible local results for a completed replay."""

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import time

import cv2
import numpy as np

from provenance import compare, software

from . import VERSION
from .associate import associate_sweeps
from .canvas import load_canvas, sha256
from .context import read_context, registration_and_frames
from .coverage import build_coverage
from .crack_findings import attach_step_cracks, build_cracks
from .decide import apply_survey_checks, check_dispositions, classify_potholes, decision, fuse_network, refit_sweeps
from .evidence import crack_overviews, crack_snr_raster, evidence_files, incidence_plot, intensity_plot, pose_plot, raw_contact_sheet, site_plan
from .line_context import CONTEXT_TYPES, apply_joints
from .observations import detection_file, network_observations, sweep_observations
from .rate import rating, read_profile
from .slope import slope_windows
from .spatial import bounds_of, coordinates


@contextmanager
def new_output(output):
    """Publish one directory after success, including when runs overlap in time."""
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(f"Output directory already exists: {output}")
    lock = output.with_name(f".{output.name}.lock")
    with lock.open("x", encoding="utf-8") as stream:
        stream.write(f"{os.getpid()}\n")
    try:
        with TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as temporary:
            staged = Path(temporary)
            yield staged
            if output.exists():
                raise FileExistsError(f"Output directory already exists: {output}")
            staged.rename(output)
    finally:
        lock.unlink()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def write_lines(path, rows):
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")


def pixel_geometry(geometry, grid):
    if geometry["type"] == "MultiPolygon":
        polygons = [[grid.pixels(ring).round(3).tolist() for ring in poly] for poly in geometry["coordinates"]]
        return {"type": "MultiPolygon", "coordinates": polygons}
    xy = coordinates(geometry)
    pixel = grid.pixels(xy).round(3).tolist()
    return {"type": geometry["type"], "coordinates": [pixel] if geometry["type"] == "Polygon" else pixel}


def exported_records(canvas, context, profile, hypotheses, plan, target, raw_hashes):
    evidence = target / "evidence"
    evidence.mkdir()
    records, overlay = [], []
    ordered = sorted(hypotheses, key=lambda h: (*np.round(h.fit.centroid[:2], 6), h.type, h.observations[0].id))
    prepared, references = [], {}
    published = 0
    for index, item in enumerate(ordered, 1):
        hid = f"H-{index:05d}"
        status, reasons, primary = decision(item, profile)
        fid = None
        if status != "rejected" and item.member_of is None:
            published += 1
            fid = f"F-{published:04d}"
        prepared.append((item, hid, fid, status, reasons, primary))
        references[item.observations[0].id] = fid or hid
        if item.type == "crack_network":
            references[item.group_id] = fid or hid
    for item, hid, fid, status, reasons, primary in prepared:
        fit = item.fit
        failed, unrun = check_dispositions(item, profile)
        files, provenance = evidence_files(canvas, context, fit, evidence, fid or hid, status, reasons, raw_hashes)
        xy = coordinates(fit.geometry)
        tiles = canvas.tile_ids(bounds_of(xy))
        family = ("context" if item.type in CONTEXT_TYPES else "appearance" if item.type in ("crack", "crack_network", "pothole")
                  else "geometry")
        observation_ids = sorted(observation.id for observation in item.observations)
        record = {
            "finding_id": fid, "hypothesis_id": hid, "run": canvas.run,
            "status": status, "reasons": reasons, "type": item.type,
            "primary_reason": primary, "failed_checks": failed, "unrun_checks": unrun,
            "family": family, "interpretation": item.interpretation or {
                "label": item.type, "basis": ["refit of registered first returns"], "alternatives": []},
            "geometry_local_m": fit.geometry, "centroid_local_m": fit.centroid,
            "measurements": fit.measurements, "checks": fit.checks,
            "support": fit.support, "observations": observation_ids,
            "shared_observations": sorted(observation.id for observation in item.related),
            "rating": rating(profile, item.type, fit),
            "quality_warnings": [check["code"] for check in fit.checks.values() if check["state"] == "unknown"],
            "files": files, "provenance": {**provenance, "tiles": tiles, "beam_time_s": fit.time_s},
        }
        if item.group_id is not None:
            record["group_id"] = item.group_id
        if item.member_of is not None:
            record["member_of"] = references.get(item.member_of, item.member_of)
        if item.type == "crack" and fit.measurements.get("width_mm", {}).get("approximate"):
            record["quality_warnings"].append("CRACK_WIDTH_UNCALIBRATED")
        if provenance.get("raw_evidence_status"):
            record["quality_warnings"].append(provenance["raw_evidence_status"])
        records.append(record)
        overlay.append({
            "finding_id": fid, "hypothesis_id": hid, "type": item.type,
            "status": status, "reasons": reasons,
            **({"member_of": record["member_of"]} if "member_of" in record else {}),
            "geometry_local_m": fit.geometry,
            "geometry_site_plan_px": pixel_geometry(fit.geometry, plan),
            "geometry_mosaic_px": pixel_geometry(fit.geometry, canvas.grid),
            "centroid_local_m": fit.centroid,
            "centroid_site_plan_px": plan.pixels(fit.centroid[:2]).round(3).tolist(),
        })
    return records, overlay


def generate(product, target, *, profile_name="pavement-ltpp", calibration=None, recording=None, detections=None,
             block_m=2., jobs=4, product_reference=None):
    start = time.monotonic()
    cv2.setNumThreads(2)
    profile = read_profile(profile_name)
    canvas = load_canvas(product)
    print(f"Loaded {len(canvas.returns.xyz):,} unique first returns from {canvas.return_source}", flush=True)
    detections = detection_file(canvas, detections)
    network = network_observations(canvas, detections)
    registration, raw, hashes = registration_and_frames(canvas, calibration, recording)
    context = read_context(canvas, registration, raw)
    if detections is not None:
        hashes["detections"] = sha256(detections)
    sweep, statistics = sweep_observations(canvas, profile, block_m, jobs)
    hypotheses = associate_sweeps(sweep, context, canvas)
    print(f"Refitting {len(hypotheses):,} grouped LiDAR and context hypotheses", flush=True)
    hypotheses = refit_sweeps(canvas, context, hypotheses, profile)
    cracks, crack_signal, crack_statistics = build_cracks(canvas, context, profile, block_m, jobs)
    hypotheses += cracks
    hypotheses = fuse_network(canvas, context, hypotheses, network, profile)
    apply_survey_checks(canvas, hypotheses)
    hypotheses = attach_step_cracks(hypotheses, profile)
    hypotheses = apply_joints(canvas, hypotheses, profile)
    slopes, slope_layers, slope_summary = slope_windows(canvas, hypotheses, profile)
    hypotheses.extend(slopes)
    classify_potholes(hypotheses, profile)
    plan = site_plan(canvas, target)
    snr = crack_snr_raster(crack_signal, canvas, plan, target / "crack_snr.png")
    coverage = build_coverage(canvas, context, detections is not None, target, slopes=slope_layers, profile=profile)
    records, overlay = exported_records(canvas, context, profile, hypotheses, plan, target, hashes)
    overviews = crack_overviews(canvas, target / "evidence", records)
    incidence = canvas.metrics.get("incidence_noise", {})
    incidence_plot(incidence, target / "evidence" / "incidence_scatter.png")
    pose_quality = canvas.metrics.get("pose_quality", {})
    pose_plot(pose_quality, target / "evidence" / "pose_quality.png")
    intensity_model = canvas.metrics.get("intensity_model", {})
    intensity_plot(intensity_model, target / "evidence" / "intensity_normalized.png")
    contact_sheet = raw_contact_sheet(target, records) if canvas.run.startswith("20261128T225114") else None
    observations = {o.id: o for h in hypotheses for o in h.observations}
    ramps = {o.id: o for o in sweep if o.kind == "ramp"}
    if len(observations) != sum(len(h.observations) for h in hypotheses) or not observations.keys() >= {
        o.id for o in sweep + network if o.kind != "ramp"
    }:
        raise ValueError("Each observation must have one owning hypothesis.")
    observations.update(ramps)

    write_lines(target / "observations.jsonl", (o.record(canvas) for _, o in sorted(observations.items())))
    write_lines(target / "hypotheses.jsonl", records)
    write_lines(target / "findings.jsonl", (r for r in records if r["finding_id"] is not None))
    write_json(target / "coverage.json", coverage)
    path = [[float(row["x_m"]), float(row["y_m"])] for row in canvas.trajectory]
    write_json(target / "overlay.json", {
        "site_plan": {"file": "site_plan.jpg", **plan.metadata()},
        "crack_snr": {"file": "crack_snr.png", **snr},
        "mosaic": canvas.grid.metadata(), "findings": overlay,
        "path_site_plan_px": plan.pixels(path).round(3).tolist() if path else [],
    })
    counts = Counter(record["status"] for record in records if record["status"] == "rejected" or record["finding_id"])
    counts = {status: counts[status] for status in ("confirmed", "unconfirmed", "context", "rejected")}
    area = coverage["surveyed_area_m2"]
    unconfirmed = counts["unconfirmed"]
    rate = round(100 * unconfirmed / area, 5) if area else None
    qa_flags = ["HIGH_UNCONFIRMED_RATE"] if rate is not None and rate > 5 else []
    current_software, replay_software = software(), canvas.metrics.get("software")
    source_flags = compare(current_software, replay_software)
    qa_flags += source_flags
    if source_flags:
        print(f"Source provenance warnings: {', '.join(source_flags)}", flush=True)
    fingerprints = sorted({(str(o.details["model"] or ""), o.details["model_sha256"])
                           for o in network if o.details["model_sha256"]})
    run_warnings = [*canvas.metrics.get("warnings", [])]
    if slopes:
        run_warnings.append("GRADE_REFERENCE_UNVERIFIED")
    write_json(target / "manifest.json", {
        "schema_version": 1, "status": "completed", "run": canvas.run, "software_version": VERSION,
        "software": current_software, "replay_software": replay_software,
        "product": str(canvas.product) if product_reference is None else str(product_reference),
        "input_hashes": canvas.hashes, "external_input_hashes": hashes,
        "returns_source": canvas.return_source, "returns": len(canvas.returns.xyz),
        "dwell_duration_s": canvas.metrics.get("returns", {}).get("dwell_duration_s"),
        "registration": registration, "replay_trajectory": canvas.metrics.get("trajectory", {}),
        "pavement_scatter_mm": canvas.metrics.get("pavement_scatter_mm"),
        "planarity_limit_mm": canvas.planarity_limit_mm,
        "incidence_noise": incidence,
        "pose_quality": pose_quality, "run_warnings": run_warnings, "slope_summary": slope_summary,
        "capture_qa": canvas.metrics.get("capture_qa", {}),
        "intensity_model_source": intensity_model.get("source"),
        "unconfirmed_per_100_m2": rate, "qa_flags": qa_flags,
        "profile": profile_name, "thresholds": profile,
        "detectors": {"sweep_shapes": statistics, "camera_context": VERSION,
                      "camera_cracks": {**crack_statistics, "overview_files": overviews},
                      "network_models": sorted({str(o.details["model"]) for o in network if o.details["model"]}),
                      "network_checkpoints": [{"model": model, "sha256": digest} for model, digest in fingerprints]},
        "elapsed_s": round(time.monotonic() - start, 2), "counts": counts,
        "hypothesis_count": len(records), "member_count": sum("member_of" in r for r in records),
        "raw_evidence_contact_sheet": contact_sheet,
    })
    return counts
