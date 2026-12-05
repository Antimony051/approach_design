"""Replay a Collection V2 capture and generate its local findings."""

import argparse
import json
from pathlib import Path

import cv2

from findings.__main__ import generation_arguments, settings
from findings.canvas import sha256
from findings.export import generate, new_output
from terrain_mosaic import replay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="Original Collection V2 capture directory.")
    parser.add_argument("--calibration", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--rig", choices=("handheld", "open-view"), default="handheld")
    parser.add_argument("--pixel-m", type=float, default=.003)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--stage", choices=("all", "replay", "findings"), default="all",
                        help="Run both stages, or publish and consume the replay separately under the same --out.")
    generation_arguments(parser)
    args = parser.parse_args()
    options = settings(parser, args)
    if not .001 <= args.pixel_m <= .1:
        parser.error("Choose a pixel size from .001 to .1 m.")
    try:
        cv2.setNumThreads(4)
        if args.stage == "findings":
            product = args.out / "replay"
            metrics = json.loads((product / "metrics.json").read_text())
            if (metrics["raster"]["run"] != args.run.name
                    or metrics["calibration"]["sha256"] != sha256(args.calibration)):
                raise ValueError("The requested capture or calibration differs from the saved replay.")
            with new_output(args.out / "findings") as results:
                generate(product, results, calibration=args.calibration, recording=args.run,
                         product_reference="../replay", **options)
        else:
            with new_output(args.out) as stage:
                product = stage / "replay"
                product.mkdir()
                replay(args.run, args.calibration, product, args.rig, args.pixel_m, 512, 384, args.checkpoint)
                if args.stage == "all":
                    results = stage / "findings"
                    results.mkdir()
                    generate(product, results, calibration=args.calibration, recording=args.run,
                             product_reference="../replay", **options)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Pipeline failed: {error}\n")
    print(f"Completed {args.out}")


if __name__ == "__main__":
    main()
