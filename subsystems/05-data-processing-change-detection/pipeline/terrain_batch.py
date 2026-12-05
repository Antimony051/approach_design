"""Replay a folder of captures and update the offline survey viewer catalog."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo


HERE = Path(__file__).resolve().parent
SUFFIX = "-terrain-orthomosaic"
REQUIRED = (
    "metrics.json", "trajectory.csv", "terrain.npz", "alignment-data.js",
    "alignment-viewer.html", "tiles/index.jsonl",
)


def complete(product):
    return product.is_dir() and all(
        (product / name).is_file() and (product / name).stat().st_size > 0 for name in REQUIRED
    ) and ((product / "mosaic/index.json").is_file() or (product / "orthomosaic.png").is_file())


def capture_time(run):
    try:
        stamp = datetime.strptime(run[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return run
    return stamp.astimezone(ZoneInfo("America/Chicago")).strftime("%b %d %H:%M:%S %Z")


def publish_catalog(reviews, catalog):
    entries = []
    for product in sorted(reviews.glob(f"*{SUFFIX}")):
        if not complete(product):
            continue
        report = json.loads((product / "metrics.json").read_text())
        run = report["raster"]["run"]
        entries.append({
            "id": run,
            "folder": Path(os.path.relpath(product, catalog.parent)).as_posix(),
            "time": capture_time(run),
            "frames": report["trajectory"]["frames"],
            "bridges": len(report["trajectory"].get("motion_prior_only_links", [])),
            "areaM2": round(report["raster"]["observed_area_m2"], 1),
            "gridMm": round(report["raster"]["pixel_size_m"] * 1000, 3),
            "tiles": report["tiles"],
        })
    catalog.parent.mkdir(parents=True, exist_ok=True)
    staging = catalog.with_name(f".{catalog.name}.pending")
    staging.write_text("window.PaveWatchSurveys = " + json.dumps(entries, indent=2) + ";\n")
    staging.replace(catalog)
    print(f"Published {len(entries)} complete capture(s) to {catalog}", flush=True)


def replay(run, target, args):
    """Replay one capture in a child process with its output in a per-run log."""
    log = target.parent / ".logs" / f"{run.name}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(HERE / "terrain_mosaic.py"), str(run),
               "--calibration", str(args.calibration), "--out", str(target),
               "--rig", args.rig, "--pixel-m", str(args.pixel_m)]
    if args.checkpoints is not None:
        command.extend(("--checkpoint", str(args.checkpoints / f"{run.name}.npz")))
    env = os.environ.copy()
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    print(f"Replaying {run.name} (log: {log})", flush=True)
    with log.open("w") as stream:
        child = subprocess.run(command, env=env, stdout=stream, stderr=subprocess.STDOUT, check=False)
    ok = child.returncode == 0 and complete(target)
    print(f"{'Completed' if ok else 'Failed'} {run.name}", flush=True)
    return ok


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--collections", type=Path, default=HERE / "collections_v2")
    cli.add_argument("--reviews", type=Path, default=HERE / "reviews")
    cli.add_argument("--calibration", type=Path)
    cli.add_argument("--catalog", type=Path, default=HERE / "viewer" / "survey-catalog.js")
    cli.add_argument("--rig", choices=("handheld", "open-view"), default="handheld")
    cli.add_argument("--pixel-m", type=float, default=.003)
    cli.add_argument("--checkpoints", type=Path, help="Save solved poses here so an interrupted render can resume.")
    cli.add_argument("--catalog-only", action="store_true")
    cli.add_argument("--jobs", type=int, default=4,
                     help="Captures replayed at once. Each uses about 1 GB of memory and up to 4 cores.")
    args = cli.parse_args()
    if not args.catalog_only and args.calibration is None:
        cli.error("--calibration is required to replay captures.")
    failures = []
    if not args.catalog_only:
        runs = sorted(path.parent for path in args.collections.glob("*/manifest.json"))
        if not runs:
            cli.error(f"No recordings found under {args.collections}")
        pending = []
        for run in runs:
            target = args.reviews / f"{run.name}{SUFFIX}"
            if complete(target):
                print(f"Already complete: {run.name}", flush=True)
            else:
                pending.append((run, target))
        # Start the longest captures first so they overlap the short ones.
        pending.sort(key=lambda item: (item[0] / "lidar" / "raw.bin").stat().st_size, reverse=True)
        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            results = list(pool.map(lambda item: replay(*item, args), pending))
        failures = [run.name for (run, _), ok in zip(pending, results) if not ok]
    publish_catalog(args.reviews, args.catalog)
    if failures:
        raise SystemExit("Incomplete captures: " + ", ".join(failures))


if __name__ == "__main__":
    main()
