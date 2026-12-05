"""Proposal threshold definitions shared by the patch viewer and generators."""

import math


def threshold(key, label, default, minimum, maximum, step, help_text):
    return {"key": key, "label": label, "default": default, "min": minimum,
            "max": maximum, "step": step, "help": help_text}


def lidar_thresholds(seed, grow, ratio):
    return (
        threshold("seed", "Seed height (mm)", seed, .5, 200, .5, "Minimum peak height contrast in a proposal."),
        threshold("grow", "Grow height (mm)", grow, .5, 200, .5, "Minimum height contrast for a cell to join a proposal."),
        threshold("ratio", "Min height / scatter", ratio, .2, 20, .1, "Minimum height contrast relative to local scatter."),
        threshold("cells", "Min cells", 2, 1, 2000, 1, "Minimum number of connected, measured LiDAR cells."),
        threshold("sweeps", "Min sweeps", 1, 1, 1000, 1, "Minimum distinct sweeps inside the footprint."),
        threshold("rim", "Min rim sectors", 0, 0, 8, 1, "Minimum sampled sectors, out of eight, around the response."),
    )


EDGE_COVERAGE = threshold("edge", "Min edge coverage (%)", 0, 0, 100, 1,
                          "Minimum share of the evaluated perimeter with a Scharr edge.")
EVIDENCE_THRESHOLDS = {
    "lines": (
        threshold("seed", "Seed (× noise)", 2.8, .5, 20, .1, "Minimum peak contrast relative to local noise."),
        threshold("grow", "Grow (× noise)", 1.6, .3, 20, .1, "Minimum contrast to trace the line through a pixel."),
        threshold("length", "Min path (mm)", 85, 5, 10000, 5, "Minimum supported path length, including neighboring image context."),
    ),
    "mser": (
        threshold("contrast", "Min contrast (gray)", 2.5, 0, 125, .5, "Minimum absolute luminance contrast against the surrounding ring."),
        threshold("diameter", "Min equivalent diameter (mm)", 50, 35, 500, 1, "Diameter of a disk with the same area as the stable region."),
        EDGE_COVERAGE,
    ),
    "texture": (
        threshold("seed", "Seed contrast (gray)", 3, .25, 50, .25, "Minimum peak difference in disk and ring texture."),
        threshold("grow", "Grow contrast (gray)", 1.5, .25, 50, .25, "Minimum texture contrast for a pixel to join a proposal."),
        threshold("area", "Min area (cm²)", 20, 1, 10000, 1, "Minimum supported area of the texture response."),
        EDGE_COVERAGE,
    ),
    "relief": lidar_thresholds(5, 3.5, 1.6),
    "steps": lidar_thresholds(6, 4.5, 2.1),
}


def default_thresholds(method):
    return {spec["key"]: spec["default"] for spec in EVIDENCE_THRESHOLDS[method]}


def parse_thresholds(method, query):
    result = default_thresholds(method)
    for spec in EVIDENCE_THRESHOLDS[method]:
        key = spec["key"]
        values = query.get(key)
        if values is None:
            continue
        if len(values) != 1:
            raise ValueError(f"Specify {key} once")
        value = float(values[0])
        steps = (value - spec["min"]) / spec["step"]
        if (not math.isfinite(steps) or not spec["min"] <= value <= spec["max"]
                or abs(steps - round(steps)) > 1e-6):
            raise ValueError(f"Invalid threshold for {key}")
        result[key] = value
    return tuple(result.items())
