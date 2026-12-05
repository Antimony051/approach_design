"""Generate local pavement findings from an existing terrain replay."""

import argparse
from pathlib import Path

from .export import generate, new_output
from .rate import PROFILES


def generation_arguments(parser):
    parser.add_argument("--profile", choices=PROFILES, default=PROFILES[0])
    parser.add_argument("--detections", type=Path,
                        help="Optional RGB detection JSONL, or a directory containing one RUN.jsonl per replay.")
    parser.add_argument("--block-m", type=float, default=2., help="Metric block size for scheduling sweep fits.")
    parser.add_argument("--jobs", type=int, default=4, help="Concurrent sweep fit workers.")


def settings(parser, args):
    if not .5 <= args.block_m <= 10 or not 1 <= args.jobs <= 16:
        parser.error("Choose a block size from 0.5 to 10 m and 1 to 16 workers.")
    return {"profile_name": args.profile, "detections": args.detections, "block_m": args.block_m, "jobs": args.jobs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("product", type=Path, help="Replay directory with metrics.json and a mosaic.")
    parser.add_argument("--out", required=True, type=Path, help="New directory for local findings artifacts.")
    parser.add_argument("--calibration", type=Path, help="Calibration used to build the replay.")
    parser.add_argument("--recording", type=Path, help="Original Collection V2 run for frame evidence.")
    generation_arguments(parser)
    args = parser.parse_args()
    options = settings(parser, args)
    if args.recording is not None and args.calibration is None:
        parser.error("--recording requires the replay's --calibration.")
    try:
        with new_output(args.out) as target:
            counts = generate(args.product, target, calibration=args.calibration, recording=args.recording, **options)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Findings failed: {error}\n")
    print(f"Completed {args.out} ({counts['confirmed']} confirmed, {counts['unconfirmed']} unconfirmed, "
          f"{counts['context']} context, {counts['rejected']} rejected)")


if __name__ == "__main__":
    main()
