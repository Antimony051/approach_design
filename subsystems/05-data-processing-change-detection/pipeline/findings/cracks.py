"""Trace camera cue paths inside imported RGB crack detections."""

import cv2
import numpy as np
from scipy import sparse
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree

from pavement.camera_evidence import line_proposals, line_responses, thin
from pavement.evidence_thresholds import default_thresholds
from .geometry import Refit, measured, result, unknown
from .spatial import line, sample_line


def longest_path(mask):
    pixels = np.column_stack(np.nonzero(thin(mask)))
    if len(pixels) < 2:
        return None
    edges = cKDTree(pixels).query_pairs(np.sqrt(2) + 1e-8, output_type="ndarray")
    if len(edges) < 1:
        return None
    a, b = edges.T
    distance = np.linalg.norm(pixels[a] - pixels[b], axis=1)
    graph = sparse.csr_matrix((distance, (a, b)), shape=(len(pixels), len(pixels)))
    seed = np.argmax(graph.getnnz(axis=0) + graph.getnnz(axis=1))
    dist = dijkstra(graph, directed=False, indices=seed)
    start = np.argmax(np.where(np.isfinite(dist), dist, -1))
    dist, prev = dijkstra(graph, directed=False, indices=start, return_predecessors=True)
    end = np.argmax(np.where(np.isfinite(dist), dist, -1))
    ids = [end]
    while ids[-1] != start:
        ids.append(prev[ids[-1]])
    return pixels[ids, ::-1], dist[end]


def trace_candidate(canvas, bounds):
    region = canvas.grid.window(bounds, .10)
    image = canvas.image[region]
    if image.shape[0] < 8 or image.shape[1] < 8 or not image[:, :, 3].any():
        return None
    row, col = region[0].start, region[1].start
    gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
    pixel = canvas.grid.step
    settings = {**default_thresholds("lines"), "seed": 2.2, "grow": 1.35, "length": 100}
    response = line_responses(gray, image[:, :, 3] != 0, pixel, (col, row))
    evidence = line_proposals(response, pixel, settings)
    candidates = []
    for k in range(1, len(evidence.proposals) + 1):
        path = longest_path(evidence.labels == k)
        if path is None:
            continue
        uv, length = path
        xy = canvas.grid.local(uv + [col + .5, row + .5])
        inside = (xy[:, 0] >= bounds[0]) & (xy[:, 0] <= bounds[2]) & (xy[:, 1] >= bounds[1]) & (xy[:, 1] <= bounds[3])
        if inside.mean() < .50 or inside.sum() * pixel < .5 * max(bounds[2] - bounds[0], bounds[3] - bounds[1]):
            continue
        curve = cv2.approxPolyDP(xy.astype(np.float32), pixel, False).reshape(-1, 2)
        if len(curve) >= 2:
            candidates.append((float(length * pixel), curve))
    return max(candidates, key=lambda item: item[0], default=None)


def crack_refit(canvas, observation):
    bounds = observation.details["box_local_m"]
    trace = trace_candidate(canvas, bounds)
    width = unknown("mm", "Optical width needs calibration on measured cracks.")
    if trace is None:
        diagonal = np.hypot(bounds[2] - bounds[0], bounds[3] - bounds[1])
        return Refit(observation.geometry, [*observation.xy, None],
                     {"length_m": unknown("m", "No continuous path could be traced."),
                      "box_diagonal_m": measured(diagonal, "m", canvas.grid.step, "Diagonal of RGB detection box",
                                                 approximate=True), "width_mm": width},
                     checks={"path": result("unknown", "CRACK_PATH_UNRESOLVED")})
    length, points = trace
    samples = sample_line(points)
    location = samples[len(samples) // 2]
    return Refit(line(points), [*location.tolist(), None],
                 {"length_m": measured(length, "m", 2 * canvas.grid.step, "Longest camera cue skeleton in box",
                                        approximate=True), "width_mm": width},
                 checks={"width": result("unknown", "CRACK_WIDTH_UNCALIBRATED")})


def orientation(geometry):
    if geometry["type"] != "LineString":
        return None
    points = np.asarray(geometry["coordinates"])
    direction = np.linalg.svd(points - np.mean(points, axis=0), full_matrices=False)[2][0]
    # The replay aligns local X with the overall traverse.
    angle = np.rad2deg(np.arccos(np.clip(abs(direction[0]), 0, 1)))
    if angle <= 30:
        return "longitudinal"
    return "transverse" if angle >= 60 else "diagonal"
