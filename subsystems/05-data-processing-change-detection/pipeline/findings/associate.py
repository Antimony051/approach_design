"""Join localized observations before measuring run-level hypotheses."""

from dataclasses import dataclass, field

import cv2
import numpy as np
from scipy.spatial import cKDTree

from alignment.registration import registration_at
from .observations import Observation, box_overlap
from .spatial import coordinates, in_polygon, polygon


@dataclass
class Hypothesis:
    type: str
    observations: list[Observation]
    fit: object = None
    related: list[Observation] = field(default_factory=list)
    interpretation: dict = field(default_factory=dict)
    group_id: str | None = None
    member_of: str | None = None
    boundary: np.ndarray | None = None


def rectangle_contains(ring, points, margin):
    center, (width, height), angle = cv2.minAreaRect(np.asarray(ring, np.float32))
    padded = cv2.boxPoints((center, (width + 2 * margin, height + 2 * margin), angle))
    return in_polygon(points, padded)


def compact_rank(observation):
    state = observation.details["state"]
    return (state != "held-out", -abs(observation.score), -observation.details["width_m"], observation.id)


def compact_groups(observations, kind):
    rows = sorted((o for o in observations if o.kind == kind), key=compact_rank)
    if not rows:
        return []
    centers = np.asarray([row.xy for row in rows])
    radii = np.asarray([row.details["width_m"] for row in rows]) / 2
    largest = float(np.max(radii))
    tree = cKDTree(centers)
    assigned = np.zeros(len(rows), bool)
    groups = []
    for i, row in enumerate(rows):
        if assigned[i]:
            continue
        near = np.asarray(tree.query_ball_point(row.xy, radii[i] + largest, return_sorted=True))
        distance = np.linalg.norm(centers[near] - centers[i], axis=1)
        # Seed footprints are approximate. The measured footprints are merged
        # against their shared metric cells after the annulus refit.
        overlaps = .8 * np.maximum(radii[i], radii[near]) + .25 * np.minimum(radii[i], radii[near])
        members = near[(distance <= overlaps) & ~assigned[near]]
        assigned[members] = True
        groups.append([rows[j] for j in members])
    return groups


def step_groups(observations):
    rows = sorted((o for o in observations if o.kind == "step"), key=compact_rank)
    if not rows:
        return []
    paths = np.array([coordinates(row.geometry)[:2] for row in rows])
    vectors = paths[:, 1] - paths[:, 0]
    lengths = np.linalg.norm(vectors, axis=1)
    direction = vectors / np.maximum(lengths[:, None], 1e-9)
    upper = np.array([np.asarray(row.details["axis"]) * np.sign(row.score) for row in rows])
    centers = paths.mean(axis=1)
    center_tree = cKDTree(centers)
    members = [[row] for row in rows]
    hidden = set()
    compatible = np.cos(np.deg2rad(35))
    # Remove duplicate traces first. Overlap is measured along the longer
    # segment, with a one-sample normal tolerance.
    for i in np.argsort(-lengths, kind="stable"):
        if i in hidden:
            continue
        for j in center_tree.query_ball_point(centers[i], lengths[i] + .04, return_sorted=True):
            if j == i or j in hidden or (lengths[j], -j) > (lengths[i], -i):
                continue
            if (upper[i] @ upper[j]) < compatible:
                continue
            delta = paths[j] - paths[i, 0]
            u = delta @ direction[i]
            v = delta @ (direction[i, ::-1] * [-1, 1])
            overlap = min(lengths[i], max(u)) - max(0., min(u))
            if np.max(abs(v)) <= .019 and overlap >= .56 * lengths[j]:
                members[i].extend(members[j])
                hidden.add(j)

    ends = paths.reshape(-1, 2)
    outward = np.stack((-direction, direction), axis=1).reshape(-1, 2)
    pairs = cKDTree(ends).query_pairs(.060, output_type="ndarray")
    edges = []
    for a, b in pairs:
        i, j = a // 2, b // 2
        if i == j or i in hidden or j in hidden or (upper[i] @ upper[j]) < compatible:
            continue
        if outward[a] @ -outward[b] < compatible:
            continue
        gap = ends[b] - ends[a]
        along = float(gap @ outward[a])
        lateral = abs(float(gap @ (outward[a, ::-1] * [-1, 1])))
        if along >= -.036 and lateral <= min(.032, .013 + abs(along) * .57):
            edges.append((lateral + np.linalg.norm(gap), a, b))
    connected = {}
    for _, a, b in sorted(edges):
        if a not in connected and b not in connected:
            connected[a], connected[b] = b, a

    assigned, groups = set(hidden), []
    for endpoint in sorted(range(len(ends)), key=lambda i: (i in connected, i)):
        if endpoint // 2 in assigned:
            continue
        chain, group = [ends[endpoint]], []
        while endpoint // 2 not in assigned:
            index = endpoint // 2
            assigned.add(index)
            chain.append(centers[index])
            group.extend(members[index])
            exit_end = endpoint ^ 1
            if exit_end not in connected or connected[exit_end] // 2 in assigned:
                chain.append(ends[exit_end])
                break
            endpoint = connected[exit_end]
        groups.append((sorted(group, key=compact_rank), np.asarray(chain)))
    return groups


def associate_sweeps(observations, context, canvas=None):
    xy = np.asarray([item.xy for item in observations]).reshape(-1, 2)
    taken = np.zeros(len(observations), bool)
    hypotheses = []
    for index, (outline, slots) in enumerate(context.fixtures, 1):
        center = tuple(outline.mean(axis=0))
        time = canvas.time_at(center) if canvas is not None else None
        if registration_at(context.registration, time)["status"] != "verified":
            continue
        fixture = Observation(f"fixture:{index:03}", "camera_slots", "utility_fixture",
                              polygon(outline), center, None,
                              {"slots": len(slots), "apertures_local_m": slots})
        mask = rectangle_contains(outline, xy, .13) & ~taken
        taken |= mask
        hypotheses.append(Hypothesis("utility_fixture", [fixture, *[observations[j] for j in np.flatnonzero(mask)]],
                                     interpretation={"label": "utility_fixture",
                                                     "basis": [f"{len(slots)} repeated slots in the orthomosaic"],
                                                     "alternatives": ["depression"]}))
    remaining = [item for index, item in enumerate(observations) if not taken[index]]
    for kind, type_ in (("dip", "depression"), ("rise", "raised_area")):
        hypotheses.extend(Hypothesis(type_, group) for group in compact_groups(remaining, kind))
    hypotheses.extend(Hypothesis("vertical_step", group, boundary=path) for group, path in step_groups(remaining))
    return hypotheses


def network_groups(observations):
    """Class-wise suppression keeps the discarded boxes as provenance."""
    rows = sorted(observations, key=lambda o: (-o.score, o.kind, *o.xy, o.id))
    groups = []
    for row in rows:
        a = np.asarray(row.details["box_local_m"])
        area = float(np.prod(a[2:] - a[:2]))
        for group in groups:
            if group[0].kind != row.kind:
                continue
            b = np.asarray(group[0].details["box_local_m"])
            intersection = box_overlap(a, b)
            if intersection / (area + float(np.prod(b[2:] - b[:2])) - intersection) >= .45:
                group.append(row)
                break
        else:
            groups.append([row])
    return groups


def close_boundaries(hypotheses):
    compact = [h for h in hypotheses if h.fit.footprint is not None and h.type != "steep_slope"]
    if not compact:
        return hypotheses
    centers = np.asarray([h.fit.centroid[:2] for h in compact])
    tree = cKDTree(centers)
    buffered = [item.fit.footprint.dilate(.028) for item in compact]
    radius = max(np.max(np.linalg.norm(h.fit.footprint.points() - h.fit.centroid[:2], axis=1))
                 for h in compact) + .06
    output = []
    for hypothesis in hypotheses:
        if hypothesis.type != "vertical_step" or hypothesis.fit.geometry["type"] != "LineString":
            output.append(hypothesis)
            continue
        points = coordinates(hypothesis.fit.geometry)
        distance = np.linalg.norm(points[-1] - points[0])
        probes = np.linspace(points[0], points[-1], max(2, int(distance / .01) + 1))
        near = tree.query_ball_point(hypothesis.fit.centroid[:2], radius + distance / 2)
        coverage = [(buffered[j].membership(probes).mean(), j) for j in near]
        score, index = max(coverage, default=(0., 0))
        if score < .8:
            output.append(hypothesis)
            continue
        owner = compact[index]
        owner.observations.extend(hypothesis.observations)
        height = hypothesis.fit.measurements.get("step_height_mm")
        old = owner.fit.measurements.get("edge_height_mm")
        if height and height["value"] is not None and (old is None or height["value"] > old["value"]):
            owner.fit.measurements["edge_height_mm"] = height
    return output
