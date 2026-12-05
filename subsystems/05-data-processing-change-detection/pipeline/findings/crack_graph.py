"""Direction-constrained image graphs and metric crack polylines."""

from collections import defaultdict
import heapq

import cv2
import numpy as np
from scipy import sparse
from scipy.sparse.csgraph import connected_components, dijkstra
from scipy.spatial import cKDTree

from pavement.camera_evidence import thin
from .spatial import in_polygon, sample_line


FORWARD = ((1, 0), (0, 1), (1, 1), (-1, 1))
NEIGHBORS = FORWARD + tuple((-x, -y) for x, y in FORWARD)


def skeleton_paths(skeleton, origin):
    points = {(int(c), int(r)) for r, c in zip(*np.nonzero(skeleton))}
    edges = {}
    for x, y in sorted(points):
        adjacent = []
        for dx, dy in NEIGHBORS:
            if (x + dx, y + dy) not in points:
                continue
            if dx and dy and ((x + dx, y) in points or (x, y + dy) in points):
                continue
            adjacent.append((x + dx, y + dy))
        edges[x, y] = adjacent
    used = set()
    nodes = [point for point, neighbors in edges.items() if len(neighbors) != 2]
    for node in nodes + list(edges):  # The second pass also handles closed loops.
        for first in edges[node]:
            if (node, first) in used:
                continue
            path = [node, first]
            used.update(((node, first), (first, node)))
            previous, current = node, first
            while len(edges[current]) == 2:
                following = next(q for q in edges[current] if q != previous)
                if (current, following) in used:
                    break
                path.append(following)
                used.update(((current, following), (following, current)))
                previous, current = current, following
            yield np.asarray(path, dtype=np.int32) + origin


CLOSE_M = .015  # Gaps narrower than this join before thinning.
SPUR_M = .015  # Side spurs shorter than this are pruned before measuring a system.
SPAN_M = .25  # A crack system must span at least this far along its skeleton.


def pixel_graph(ids, width):
    """Symmetric 8-neighbor graph of skeleton pixels without corner shortcuts."""
    present = lambda q: ids[np.searchsorted(ids, q).clip(0, len(ids) - 1)] == q
    col = ids % width
    edges = []
    for dx, dy in FORWARD:
        q = ids + dx + dy * width
        j = np.searchsorted(ids, q).clip(0, len(ids) - 1)
        good = (ids[j] == q) & (col + dx >= 0) & (col + dx < width)
        if dx and dy:
            # A diagonal step around a corner duplicates two orthogonal steps.
            good &= ~present(ids + dx) & ~present(ids + dy * width)
        edges.append(np.column_stack((np.flatnonzero(good), j[good], np.full(good.sum(), np.hypot(dx, dy)))))
    a, b, w = np.concatenate(edges).T
    a, b = a.astype(int), b.astype(int)
    graph = sparse.coo_matrix((np.r_[w, w], (np.r_[a, b], np.r_[b, a])), shape=(len(ids),) * 2).tocsr()
    return graph


def prune_spurs(graph, steps):
    """Remove end pixels repeatedly, which deletes spurs up to `steps` pixels long."""
    alive = np.ones(graph.shape[0], bool)
    unweighted = (graph > 0).astype(np.int32)
    for _ in range(steps):
        degree = unweighted @ alive.astype(np.int32)
        ends = alive & (degree <= 1)
        if not ends.any():
            break
        alive &= ~ends
    return alive


def geodesic_span(graph):
    """Longest shortest path in a connected skeleton, by double sweep."""
    distance = dijkstra(graph, directed=False, indices=0)
    far = int(np.argmax(np.where(np.isfinite(distance), distance, -1)))
    distance = dijkstra(graph, directed=False, indices=far)
    return float(np.max(distance[np.isfinite(distance)]))


def continue_junctions(paths, max_turn_deg=65):
    """Join the most collinear pair of edges at each junction into one chain."""
    paths = [np.asarray(path) for path in paths if len(path) >= 2]
    ends = defaultdict(list)
    for i, path in enumerate(paths):
        reach = min(len(path) - 1, 6)
        ends[tuple(path[0])].append((i, 0, path[0] - path[reach]))
        ends[tuple(path[-1])].append((i, 1, path[-1] - path[-1 - reach]))
    partner = {}
    limit = np.cos(np.deg2rad(max_turn_deg))
    for items in ends.values():
        pairs = []
        for a in range(len(items)):
            for b in range(a + 1, len(items)):
                (i, _, u), (j, _, v) = items[a], items[b]
                cosine = -(u @ v) / max(1e-9, np.linalg.norm(u) * np.linalg.norm(v))
                if i != j and cosine >= limit:
                    pairs.append((cosine, a, b))
        used = set()
        for _, a, b in sorted(pairs, reverse=True):
            if a in used or b in used:
                continue
            used |= {a, b}
            partner[items[a][:2]] = items[b][:2]
            partner[items[b][:2]] = items[a][:2]
    seen, chains = set(), []
    for start in sorted(range(len(paths)), key=lambda i: ((i, 0) in partner) + ((i, 1) in partner)):
        if start in seen:
            continue
        index, side, steps = start, 0, 0
        while (index, side) in partner and steps < len(paths):
            following, entry = partner[index, side]
            if following in seen or following == start:
                break
            index, side, steps = following, 1 - entry, steps + 1
        chain, entry = [], side
        while index not in seen:
            seen.add(index)
            path = paths[index]
            chain.append(path if entry == 0 else path[::-1])
            if (index, 1 - entry) not in partner:
                break
            index, entry = partner[index, 1 - entry]
        chains.append(np.concatenate([part if k == 0 else part[1:] for k, part in enumerate(chain)]))
    return chains


def extract_systems(ids, width, pixel, span_m=SPAN_M, spur_m=SPUR_M):
    """Crack chains from connected skeleton systems that span at least `span_m`."""
    if not len(ids):
        return [], {"systems": 0, "rejected_systems": 0}
    graph = pixel_graph(ids, width)
    alive = prune_spurs(graph, max(1, round(spur_m / pixel)))
    kept_ids = np.flatnonzero(alive)
    graph = graph[kept_ids][:, kept_ids]
    count, component = connected_components(graph, directed=False)
    sizes = np.bincount(component, minlength=count)
    order = np.argsort(component, kind="stable")
    starts = np.r_[0, np.cumsum(sizes)]
    paths, spans, rejected, rejected_length = [], [], 0, 0.
    for label in range(count):
        members = order[starts[label]:starts[label + 1]]
        # Geodesic span cannot exceed the skeleton's pixel count.
        if len(members) * pixel * np.sqrt(2) < span_m:
            rejected += 1
            rejected_length += len(members) * pixel
            continue
        span = geodesic_span(graph[members][:, members]) * pixel
        if span < span_m:
            rejected += 1
            rejected_length += len(members) * pixel
            continue
        r, c = np.divmod(ids[kept_ids[members]], width)
        x, y = c.min(), r.min()
        mask = np.zeros((r.max() - y + 1, c.max() - x + 1), bool)
        mask[r - y, c - x] = True
        edges = list(skeleton_paths(mask, (x, y)))
        for chain in continue_junctions(edges):
            if len(chain) >= 2:
                paths.append(chain)
        spans.append(span)
    return paths, {"systems": len(spans), "system_span_m_median": float(np.median(spans)) if spans else None,
                   "rejected_systems": rejected, "rejected_skeleton_m": round(rejected_length, 3),
                   "span_floor_m": span_m, "spur_m": spur_m, "close_m": CLOSE_M}


def heading(path, pixel):
    target = min(len(path) - 1, max(1, round(.025 / pixel)))
    direction = path[0] - path[target]
    return direction / max(1e-8, np.linalg.norm(direction))


def shortest_crossing(signal, a, b):
    lo = np.maximum(0, np.minimum(a, b) - 4)
    hi = np.minimum([signal.grid.width, signal.grid.height], np.maximum(a, b) + 5)
    snr = signal.window(lo, hi)
    shape = np.array(snr.shape[::-1])
    a, b = tuple(a - lo), tuple(b - lo)
    queue = [(0., a)]
    visited = {a: (0., None)}
    while queue:
        cost, point = heapq.heappop(queue)
        if point == b:
            break
        if cost > visited[point][0]:
            continue
        for dx, dy in NEIGHBORS:
            col, row = point[0] + dx, point[1] + dy
            if not (0 <= col < shape[0] and 0 <= row < shape[1]):
                continue
            step = (np.sqrt(2) if dx and dy else 1.) / max(.15, snr[row, col])
            previous = visited.get((col, row))
            if previous is None or cost + step < previous[0]:
                visited[col, row] = (cost + step, point)
                heapq.heappush(queue, (cost + step, (col, row)))
    if b not in visited:
        return None, np.empty(0)
    path = [b]
    while path[-1] != a:
        path.append(visited[path[-1]][1])
    path = np.array(path[::-1])
    return path + lo, snr[path[:, 1], path[:, 0]]


def join_gaps(paths, signal, debris):
    if len(paths) < 2:
        return paths
    grid = signal.grid
    ends = np.array([point for path in paths for point in (path[0], path[-1])])
    tangents = np.array([heading(view, grid.step) for path in paths for view in (path, path[::-1])])
    locations = grid.local(ends + .5)
    endpoint_tree = cKDTree(locations)
    pairs = endpoint_tree.query_pairs(.060, output_type="ndarray")
    if not len(pairs):
        return paths
    a, b = pairs.T
    displacement = locations[a] - locations[b]
    # Convert to image coordinates because the endpoint headings are pixel based.
    displacement[:, 1] *= -1
    distance = np.linalg.norm(displacement, axis=1)
    axis = displacement / np.maximum(distance[:, None], 1e-8)
    alignment = np.einsum("ij,ij->i", tangents[a], -tangents[b])
    facing = np.minimum(np.einsum("ij,ij->i", tangents[a], -axis), np.einsum("ij,ij->i", tangents[b], axis))
    eligible = (a // 2 != b // 2) & (alignment >= np.cos(np.deg2rad(30))) & (facing >= np.cos(np.deg2rad(30)))
    eligible |= (a // 2 != b // 2) & (distance <= grid.step * 1.5) & (alignment >= np.cos(np.deg2rad(30)))
    choices = np.flatnonzero(eligible)
    choices = choices[np.lexsort((b[choices], a[choices], distance[choices]))]
    crossed = {}
    for i in choices:
        u, v = pairs[i]
        if u in crossed or v in crossed:
            continue
        extended = distance[i] > .040
        if extended and facing[i] < np.cos(np.deg2rad(15)):
            continue
        bridge, snr = shortest_crossing(signal, ends[u], ends[v])
        if bridge is None:
            continue
        if len(bridge) > 2 and np.linalg.norm(np.diff(bridge, axis=0), axis=1).sum() * grid.step > distance[i] + .018:
            continue
        through_debris = False
        if debris and facing[i] >= np.cos(np.deg2rad(15)) and alignment[i] >= np.cos(np.deg2rad(15)):
            samples = grid.local(bridge + .5)
            middle = samples[len(samples) // 2:len(samples) // 2 + 1]
            through_debris = any(in_polygon(middle, region)[0] for region in debris)
        if distance[i] > grid.step * 1.5 and not through_debris:
            if extended:
                continue
            # Include image support at both visible shoulders of a gap.
            stations = []
            for end in (u, v):
                path = paths[end // 2][::-1] if end % 2 else paths[end // 2]
                shoulder = path[:max(1, round(.015 / grid.step))]
                lo, hi = shoulder.min(axis=0), shoulder.max(axis=0) + 1
                response = signal.window(lo, hi)
                c, r = (shoulder - lo).T
                stations.extend(response[r, c])
            if np.mean(np.r_[snr, stations]) < 1.5:
                continue
        crossed[u] = (v, bridge)
        crossed[v] = (u, bridge[::-1])
    visited = set()
    joined = []
    end_order = sorted(range(len(ends)), key=lambda i: (i in crossed, i))
    for end in end_order:
        if end // 2 in visited:
            continue
        chain = []
        while end // 2 not in visited:
            index, reverse = divmod(end, 2)
            visited.add(index)
            chain.append(paths[index][::-1] if reverse else paths[index])
            exit_end = end ^ 1
            if exit_end not in crossed:
                break
            end, gap = crossed[exit_end]
            if end // 2 not in visited:
                chain.append(gap[1:-1])
        joined.append(np.concatenate(chain))
    return joined


NETWORK_CELL_M = .05
NETWORK_WINDOW_M = .50
NETWORK_DENSITY = 3.  # Metres of traced crack per square metre, a spacing near 0.67 m.
NETWORK_COHERENCE = .60  # Cracks in one dominant direction are a single crack, not a network.
NETWORK_AREA_M2 = .25


def crack_networks(paths, surveyed=None):
    """Regions of dense, multi-directional cracking, with their member paths.

    Hairline block cracks are often traced with gaps of a few centimetres, so
    closed cells rarely survive. Density and direction diversity in a 0.5 m
    window identify networked cracking without requiring every edge.
    Returns (member indices, polygons, subtype, area m², mean spacing m).
    """
    if len(paths) < 3:
        return []
    samples = [sample_line(np.asarray(path), .010) for path in paths]
    points = np.concatenate(samples)
    owners = np.repeat(np.arange(len(paths)), list(map(len, samples)))
    angle = np.concatenate([np.arctan2(*np.gradient(sample, axis=0)[:, ::-1].T) for sample in samples])
    cell = NETWORK_CELL_M
    lo = points.min(axis=0) - NETWORK_WINDOW_M
    shape = tuple(np.ceil((points.max(axis=0) + NETWORK_WINDOW_M - lo) / cell).astype(int)[::-1])
    col, row = ((points - lo) / cell).astype(int).T
    fields = np.zeros((3, *shape), np.float32)
    np.add.at(fields, (0, row, col), .010)
    np.add.at(fields, (1, row, col), .010 * np.cos(2 * angle))
    np.add.at(fields, (2, row, col), .010 * np.sin(2 * angle))
    size = max(1, round(NETWORK_WINDOW_M / cell))
    length, cos2, sin2 = (cv2.blur(field, (size, size), borderType=cv2.BORDER_CONSTANT) for field in fields)
    density = length / cell ** 2
    coherence = np.hypot(cos2, sin2) / np.maximum(length, 1e-9)
    mask = (density >= NETWORK_DENSITY) & (coherence <= NETWORK_COHERENCE)
    if surveyed is not None:
        yy, xx = np.indices(shape)
        mask &= surveyed(lo + (np.column_stack((xx.ravel(), yy.ravel())) + .5) * cell).reshape(shape)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    networks = []
    for label in range(1, count):
        area = float(stats[label, cv2.CC_STAT_AREA] * cell ** 2)
        if area < NETWORK_AREA_M2:
            continue
        region = labels == label
        inside = region[row, col]
        share = np.bincount(owners, weights=inside, minlength=len(paths)) / np.bincount(owners, minlength=len(paths))
        members = np.flatnonzero(share >= .5).tolist()
        if len(members) < 3:
            continue
        outlines, _ = cv2.findContours(region.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        polygons = [lo + (outline.reshape(-1, 2) + .5) * cell for outline in outlines if len(outline) >= 3]
        traced = sum(float(np.linalg.norm(np.diff(samples[i], axis=0), axis=1).sum()) for i in members)
        spacing = 2 * area / max(traced, 1e-9)
        networks.append((members, polygons, "fatigue" if spacing < .30 else "block", area, spacing))
    return networks
