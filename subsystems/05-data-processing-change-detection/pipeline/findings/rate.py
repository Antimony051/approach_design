"""Apply the configured rating rules to recorded measurements."""

import json
from pathlib import Path


PROFILES = ("pavement-ltpp", "walkway-ada-prowag")


def read_profile(name):
    return json.loads((Path(__file__).parent / "profiles" / f"{name}.json").read_text(encoding="utf-8"))


def value(fit, field):
    return fit.measurements.get(field, {}).get("value")


def rating(profile, kind, fit):
    record = {"profile": profile["name"], "severity": None, "rules": []}
    if profile["name"] == "pavement-ltpp":
        rule = {"crack": ("width_mm", "crack_width_bins_mm", "LTPP_CRACK_WIDTH"),
                "pothole": ("depth_p95_mm", "pothole_depth_bins_mm", "LTPP_POTHOLE_DEPTH")}.get(kind)
        if rule:
            key, bins, code = rule
            measurement = value(fit, key)
            if measurement is not None:
                low, high = profile[bins]
                is_low = measurement <= low if kind == "crack" else measurement < low
                level = "low" if is_low else "medium" if measurement <= high else "high"
                record["severity"] = level
                record["rules"].append({"rule": code, "measured": measurement, "bin": level, "unit": "mm"})
        return record
    limits = profile["limits"]
    if kind == "vertical_step":
        height = value(fit, "step_height_mm")
        bevel = value(fit, "bevel_slope_percent")
        if height is not None and height > limits["ramp_required_mm"]:
            record["rules"].append({"rule": "WALKWAY_RAMP_REQUIRED", "measured": height,
                                    "limit": limits["ramp_required_mm"], "unit": "mm"})
        elif height is not None and height > limits["level_change_mm"] and bevel is not None:
            if bevel > limits["bevel_slope_percent"]:
                record["rules"].append({"rule": "WALKWAY_BEVEL_SLOPE", "measured": bevel,
                                        "limit": limits["bevel_slope_percent"], "unit": "%"})
    if kind == "crack":
        width = value(fit, "width_mm")
        if width is not None and width > limits["opening_mm"]:
            record["rules"].append({"rule": "WALKWAY_OPENING", "measured": width,
                                    "limit": limits["opening_mm"], "unit": "mm"})
    for direction in ("running", "cross"):
        key = f"{direction}_slope_percent"
        slope = fit.measurements.get(key)
        limit = limits[key]
        if (slope and slope["value"] is not None and slope["uncertainty"] is not None
                and abs(slope["value"]) - 2 * slope["uncertainty"] > limit):
            record["rules"].append({"rule": f"WALKWAY_{direction.upper()}_SLOPE", "measured": slope["value"],
                                    "limit": limit, "unit": "%"})
    return record
