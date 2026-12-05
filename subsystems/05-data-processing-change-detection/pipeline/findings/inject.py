"""Inject reproducible calibration targets into a copy of a terrain replay."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil

import cv2
import numpy as np
from scipy.spatial import cKDTree

from alignment.common import IMAGE_SIZE
from mosaic_camera import make_view, project, velocities
from mosaic_tiles import INDEX, MosaicTiles
from terrain_inputs import camera_recording
from terrain_mosaic import photo_masks
from terrain_raster import Blend, Raster, image_weights, preview, surface_raster, write_raster
from terrain_surface import Terrain

from .canvas import json_lines, load_canvas
from .context import registration_and_frames
from .export import new_output, write_json, write_lines
from .photo import edge_psf, encoded_srgb, linear_srgb
from .spatial import bounds_of, coordinates, line, polygon, sample_line


KINDS = ("depression", "raised_area", "vertical_step", "crack", "crack_network")


def length(path):
    return float(np.linalg.norm(np.diff(path, axis=0), axis=1).sum())


def traced_appearance(canvas, records):
    """Measure center-to-flank contrast and path tortuosity on known traces."""
    examples = []
    for record in records:
        if record["type"] != "crack" or record["geometry_local_m"]["type"] != "LineString":
            continue
        curve = coordinates(record["geometry_local_m"])
        curve = sample_line(curve, .01)
        tangent = np.gradient(curve, axis=0)
        tangent /= np.maximum(np.linalg.norm(tangent, axis=1, keepdims=True), 1e-8)
        normal = tangent[:, ::-1] * [-1, 1]
        probes = np.concatenate((curve, curve + .015 * normal, curve - .015 * normal))
        row, col, inside = canvas.grid.cells(probes)
        if not inside.all():
            continue
        bgra = canvas.image[row, col]
        if (bgra[:, 3] == 0).any():
            continue
        gray = linear_srgb(bgra[:, :3]).mean(axis=1)
        center, left, right = gray.reshape(3, -1)
        surround = np.maximum((left + right) / 2, .01)
        contrast = np.median((surround - center) / surround)
        if .03 <= contrast <= .85:
            examples.append((float(contrast), length(curve) / max(.02, np.linalg.norm(curve[-1] - curve[0]))))
    return examples


def target(kind, center, rng, appearance):
    angle = rng.uniform(0, 2 * np.pi)
    tangent = np.array([np.cos(angle), np.sin(angle)])
    normal = tangent[::-1] * [-1, 1]

    def world(u, v):
        return center + np.asarray(u)[..., None] * tangent + np.asarray(v)[..., None] * normal

    record = {"type": kind, "centroid_local_m": center.tolist(), "heading_rad": float(angle)}
    if kind in ("depression", "raised_area"):
        size = np.exp(rng.uniform(np.log(.04), np.log(.30), 2))
        radius = size / 2
        angles = np.linspace(0, 2 * np.pi, 41)
        record.update(amplitude_mm=float(rng.uniform(4, 40)), size_m=size.tolist(),
                      shape=rng.choice(("raised_cosine", "flat_top")).item(),
                      geometry_local_m=polygon(world(radius[0] * np.cos(angles), radius[1] * np.sin(angles))))
    elif kind == "vertical_step":
        span = rng.uniform(.1, 1.)
        bend = rng.uniform(-.1, .1) if rng.random() < .5 else 0.
        along = np.linspace(-span / 2, span / 2, 21)
        path = world(along, bend * (2 * along / span) ** 2)
        record.update(amplitude_mm=float(rng.uniform(4., 30.)), length_m=length(path), span_m=float(span),
                      bend_m=float(bend), geometry_local_m=line(path))
    else:
        contrast, tortuosity = appearance[rng.integers(len(appearance))] if appearance else (
            rng.uniform(.18, .62), rng.uniform(1., 1.12))
        span = rng.uniform(.2, 1.)
        along = np.linspace(-span / 2, span / 2, 65)
        curve = span / np.pi * np.sqrt(max(0., tortuosity - 1)) * np.sin(along * 2 * np.pi / span)
        paths = [world(along, curve)]
        if kind == "crack_network":
            u, v = rng.uniform(.22, .38, 2)
            paths = [world(np.linspace(-u, u, 65), dy) for dy in (-v, 0., v)]
            paths += [world(dx, np.linspace(-v, v, 65)) for dx in (-u, 0., u)]
            record.update(cell_area_m2=float(u * v), cells=4,
                          geometry_local_m=polygon(world([-u, u, u, -u], [-v, -v, v, v])))
        else:
            record["geometry_local_m"] = line(paths[0])
        record.update(paths=[path.tolist() for path in paths], width_mm=float(rng.uniform(1., 10.)),
                      contrast=float(contrast), length_m=sum(map(length, paths)))
    return record


def targets(canvas, seed, count, existing=(), with_camera=True):
    rng = np.random.default_rng(seed)
    appearance = traced_appearance(canvas, existing)
    source = canvas.surface
    xy = source.xyz[~source.held, :2]
    sampled = xy[rng.choice(len(xy), size=min(len(xy), max(6000, count * 400)), replace=False)]
    blocked = []
    for record in existing:
        geometry = record["geometry_local_m"]
        points = coordinates(geometry)
        if geometry["type"] in ("LineString", "Polygon"):
            blocked.extend(sample_line(points, .025))
        blocked.append(record["centroid_local_m"][:2])
    exclusion = cKDTree(blocked) if blocked else None
    selected = []
    kinds = (*KINDS[:-1], *KINDS) if with_camera else KINDS[:3]
    for center in sampled:
        kind = kinds[len(selected) % len(kinds)]
        feature = target(kind, center, rng, appearance)
        xy = coordinates(feature["geometry_local_m"])
        # The footprint and its reference band must lie inside the photographed pavement.
        margin = .21 if kind == "vertical_step" else .11
        lo, hi = xy.min(axis=0) - margin, xy.max(axis=0) + margin
        ring = np.array([lo, [hi[0], lo[1]], hi, [lo[0], hi[1]], lo])
        if canvas.photo_fraction(np.r_[sample_line(ring, .025), center[None, :]]) < 1.:
            continue
        if exclusion is not None and np.min(exclusion.query(np.r_[sample_line(xy, .025), center[None, :]])[0]) < .30:
            continue
        if any(np.all(lo < upper) and np.all(hi > lower) for lower, upper in selected):
            continue
        selected.append((lo, hi))
        feature["truth_id"] = f"I-{len(selected):04d}"
        yield feature
        if len(selected) >= count:
            return


def deform(arrays, features):
    xyz = arrays["points_xyz_m"].copy()
    tree = cKDTree(xyz[:, :2])
    for feature in features:
        if "amplitude_mm" not in feature:
            continue
        center = np.asarray(feature["centroid_local_m"])
        axis = np.array([np.cos(feature["heading_rad"]), np.sin(feature["heading_rad"])])
        indices = tree.query_ball_point(center, .72, return_sorted=True)
        delta = xyz[indices, :2] - center
        along, across = delta @ axis, delta @ (axis[::-1] * [-1, 1])
        if feature["type"] == "vertical_step":
            normal_distance = across - feature["bend_m"] * (2 * along / feature["span_m"]) ** 2
            window = np.clip((feature["span_m"] / 2 - abs(along)) / .036, 0, 1)
            plateau = np.where(normal_distance >= 0, np.clip((.19 - normal_distance) / .075, 0, 1), 0.)
            shape = plateau * window
        else:
            radius = np.linalg.norm(np.column_stack((along, across)) / (np.asarray(feature["size_m"]) / 2), axis=1)
            if feature["shape"] == "flat_top":
                shape = np.clip((1. - radius) / .30, 0, 1)
            else:
                shape = .5 * (1 + np.cos(np.pi * np.minimum(radius, 1.)))
            if feature["type"] == "depression":
                shape = -shape
        xyz[indices, 2] += (feature["amplitude_mm"] / 1000) * shape
    return xyz


def ribbon(path, width):
    direction = np.gradient(path, axis=0)
    normal = direction[:, ::-1] * [-1, 1] / np.linalg.norm(direction, axis=1, keepdims=True)
    return np.concatenate((path + width / 2 * normal, (path - width / 2 * normal)[::-1]))


def raster_marks(image, marks, psf, motion):
    """Paint subpixel polygons into linear light and convolve by the frame blur."""
    motion = np.asarray(motion, dtype=float)
    margin = int(np.ceil(4 * psf + np.linalg.norm(motion))) + 3
    for ring, contrast in marks:
        lo = np.maximum(0, np.floor(ring.min(axis=0)).astype(int) - margin)
        hi = np.minimum(image.shape[1::-1], np.ceil(ring.max(axis=0)).astype(int) + margin)
        if np.any(lo >= hi):
            continue
        scale = 4
        w, h = hi - lo
        supersampled = np.zeros((h * scale, w * scale), np.uint8)
        cv2.fillPoly(supersampled, [np.rint((ring - lo + .5) * scale - .5).astype(np.int32)], 255)
        mask = cv2.resize(supersampled.astype(np.float32) / 255, (w, h), interpolation=cv2.INTER_AREA)
        mask = cv2.GaussianBlur(mask, (0, 0), psf, borderType=cv2.BORDER_CONSTANT)
        if np.linalg.norm(motion) > .3:
            count = max(3, int(np.ceil(np.linalg.norm(motion) * 2)))
            mask = sum(cv2.warpAffine(mask, np.float32([[1, 0, dx], [0, 1, dy]]), (w, h))
                       for dx, dy in np.linspace(-motion / 2, motion / 2, count)) / count
        region = image[lo[1]:hi[1], lo[0]:hi[0]]
        region[:] = encoded_srgb(linear_srgb(region) * (1 - contrast * mask[:, :, None]))


def project_marks(raw, terrain, features, frame):
    marks = []
    width, height = IMAGE_SIZE
    for feature in features:
        for path in feature.get("paths", []):
            curve = sample_line(np.asarray(path), .006)
            ring = ribbon(curve, feature["width_mm"] / 1000)
            uv, visible = raw.project(ring, terrain.sample(ring)[0], frame)
            if not visible.any() or not np.isfinite(uv).all():
                continue
            if np.ptp(uv, axis=0).max() > 2 * max(width, height):
                continue
            marks.append((uv, feature["contrast"]))
    return marks


def render_window(window, terrain, views, k, distortion, weight):
    z, _ = surface_raster(terrain, window)
    x, y = window.xy(0, 0, window.width, window.height)
    blend = Blend(window.height, window.width)
    for view in views:
        u, v = project(view, x, y, z, k, distortion)
        w = cv2.remap(weight, u, v, cv2.INTER_LINEAR)
        if np.any(w > .00045):
            source = cv2.imread(str(view.path), cv2.IMREAD_COLOR)
            if source is None:
                raise ValueError(f"Cannot decode frame {view.path}")
            blend.add(np.s_[:, :], cv2.remap(source, u, v, cv2.INTER_LINEAR), w)
    return blend.raster()


def inject_camera(canvas, target_path, terrain, raw, features):
    features = [feature for feature in features if "paths" in feature]
    if not features:
        return 0
    track = raw.track.trajectory
    speed = velocities(track.centers, track.times)
    exposure = {int(row["frame_index"]): float(row.get("ExposureTime_us", 10000)) * 1e-6
                for row in json_lines(raw.run / "camera/frames.jsonl")}
    tree = cKDTree([feature["centroid_local_m"] for feature in features])
    overrides = target_path / "synthetic_frames"
    overrides.mkdir()
    projected = []
    for i, (frame, position) in enumerate(zip(track.frame_ids, track.centers)):
        nearby = tree.query_ball_point(position[:2], max(3., 1.1 * position[2] + 1.), return_sorted=True)
        marks = project_marks(raw, terrain, [features[j] for j in nearby], i)
        if not marks:
            continue
        image = cv2.imread(str(raw.paths[frame]), cv2.IMREAD_COLOR)
        px, py = np.rint(np.median(marks[0][0], axis=0)).astype(int).clip(0, np.array(IMAGE_SIZE) - 1)
        sample = image[max(0, py - 60):py + 61, max(0, px - 60):px + 61]
        psf = edge_psf(cv2.cvtColor(sample, cv2.COLOR_BGR2GRAY))
        meters = np.array((features[nearby[0]]["centroid_local_m"],) * 2)
        meters[1] += speed[i, :2] * exposure.get(int(frame), .01)
        uv, _ = raw.project(meters, terrain.sample(meters)[0], i)
        raster_marks(image, marks, psf, uv[1] - uv[0])
        replacement = overrides / f"{frame:08d}.png"
        write_raster(replacement, image, 2)
        raw.paths[frame] = replacement
        projected.append(int(frame))
    if not projected:
        raise ValueError("None of the synthetic crack targets projected into a recorded frame.")

    _, mask = photo_masks(IMAGE_SIZE, canvas.metrics.get("rig_profile", "open-view"))
    k, distortion = raw.calibration.k, raw.calibration.distortion
    weights = image_weights(mask, k)
    selected = {int(row["frame_index"]) for row in canvas.trajectory if int(row["used_in_mosaic"])}
    matrices = track.camera_from_local.as_matrix()
    views = {i: make_view(int(frame), raw.paths[frame], track.times[i], track.centers[i],
                          speed[i], matrices[i], raw.track.gyro, IMAGE_SIZE[1])
             for i, frame in enumerate(track.frame_ids) if int(frame) in selected}
    tiled = isinstance(canvas.image, MosaicTiles)
    mosaic = MosaicTiles(target_path / INDEX) if tiled else canvas.image.copy()
    changed_bounds = [bounds_of(coordinates(feature["geometry_local_m"])) for feature in features]
    for feature, bounds in zip(features, changed_bounds):
        region = canvas.grid.window(bounds, .055)
        row, col = region
        x, y = canvas.grid.local([col.start, row.start])
        window = Raster(x, y, canvas.grid.step, col.stop - col.start, row.stop - row.start)
        nearby = sorted(views.keys() & set(np.flatnonzero(
            np.linalg.norm(track.centers[:, :2] - feature["centroid_local_m"], axis=1)
            <= np.maximum(3., 1.1 * track.centers[:, 2] + 1.))))
        image = render_window(window, terrain, [views[i] for i in nearby], k, distortion, weights)
        original = mosaic[region]
        valid = (original[:, :, 3] > 0) & (image[:, :, 3] > 0)
        original[valid] = image[valid]
        if tiled:
            for x, y in mosaic.bounds_touched(col.start, row.start, col.stop, row.stop):
                specification = mosaic.tiles[x, y]
                tile_pixels = mosaic.asset(specification["image"])
                tile_image = cv2.imread(str(tile_pixels), cv2.IMREAD_UNCHANGED)
                w, h = specification["size_px"]
                a, b = max(x, col.start), min(x + w, col.stop)
                p, q = max(y, row.start), min(y + h, row.stop)
                tile_image[p-y:q-y, a-x:b-x] = original[p-row.start:q-row.start, a-col.start:b-col.start]
                write_raster(tile_pixels, tile_image, 3)
            mosaic = MosaicTiles(target_path / INDEX)
    if tiled:
        write_raster(target_path / "orthomosaic-preview.png", preview(mosaic), 3)
    else:
        write_raster(target_path / "orthomosaic.png", mosaic, 3)
    for tile in canvas.tiles:
        col, row = tile["origin_col_row"]
        size = tile["size_px"]
        x0, y0, x1, y1 = tile["bounds"]
        if any(x0 <= b[2] + .055 and x1 >= b[0] - .055 and y0 <= b[3] + .055 and y1 >= b[1] - .055
               for b in changed_bounds):
            patch = np.zeros((size, size, 4), np.uint8)
            piece = mosaic[row:row + size, col:col + size]
            patch[:piece.shape[0], :piece.shape[1]] = piece
            write_raster(target_path / "tiles" / tile["rgb"], patch, 3)
    return len(projected)


def input_defaults(product, canvas):
    repo = Path(__file__).resolve().parents[1]
    files = sorted(repo.glob("calibration/*/field_refinement/transform.json"))
    recording = repo / "collections_v2" / canvas.run
    if not recording.is_dir():
        recording = repo.parent / "collections_v2" / canvas.run
    findings = product.parent / "findings" / "findings.jsonl"
    return files[-1] if files and recording.is_dir() else None, recording if recording.is_dir() else None, findings


def inject(product, output, truth, seed, count, calibration=None, recording=None, existing=None, with_camera=True):
    canvas = load_canvas(product)
    default_cal, default_run, default_existing = input_defaults(product.resolve(), canvas)
    if with_camera and calibration is None and recording is None:
        calibration, recording = default_cal, default_run
    baseline = existing or default_existing
    if existing is not None and existing.is_dir():
        baseline = existing / "findings.jsonl"
    records = ([record for record in json_lines(baseline) if record["status"] != "rejected"]
               if baseline.is_file() else [])
    if not (product / "returns.npz").is_file():
        raise ValueError("Injection needs the run-level returns.npz. Regenerate this replay first.")
    if output.resolve().is_relative_to(product.resolve()) or truth.resolve().is_relative_to(product.resolve()):
        raise ValueError("Write the injected product and truth file outside the original replay.")
    if truth.exists():
        raise FileExistsError(f"Truth file already exists: {truth}")
    with_camera = with_camera and recording is not None and calibration is not None
    features = list(targets(canvas, seed, count, records, with_camera))
    if len(features) < count:
        raise ValueError(f"Only {len(features)} disjoint targets fit. Select a lower --count.")
    with new_output(output) as staged:
        shutil.copytree(product, staged, dirs_exist_ok=True)
        with np.load(product / "returns.npz", allow_pickle=False) as archive:
            arrays = dict(archive)
        arrays["points_xyz_m"] = deform(arrays, features)
        np.savez_compressed(staged / "returns.npz", **arrays)
        frames = 0
        if with_camera:
            _, raw, _ = registration_and_frames(canvas, calibration, recording)
            frames = inject_camera(canvas, staged, Terrain.read(product / "terrain.npz"), raw, features)
        write_json(staged / "injection.json", {
            "seed": seed, "targets": len(features), "raw_frames_modified": frames,
            "source_product": str(product.resolve()), "recording": str(recording.resolve()) if with_camera else None,
            "calibration": str(calibration.resolve()) if with_camera else None,
            "excluded_existing_findings": len(records),
            "appearance_source": "traced cracks" if traced_appearance(canvas, records) else "documented control distribution",
        })
        write_lines(staged / "injection_truth.jsonl", features)
    truth.parent.mkdir(parents=True, exist_ok=True)
    with truth.open("xb") as stream:
        stream.write((output / "injection_truth.jsonl").read_bytes())
    return features


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("product", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--recording", type=Path)
    parser.add_argument("--calibration", type=Path)
    parser.add_argument("--existing", type=Path, help="Prior findings JSONL, or the directory containing it.")
    parser.add_argument("--lidar-only", action="store_true")
    args = parser.parse_args()
    if args.count < 1 or (args.recording is None) != (args.calibration is None):
        parser.error("Set a positive --count and supply --recording and --calibration together.")
    cv2.setNumThreads(2)
    try:
        features = inject(args.product, args.out, args.truth, args.seed, args.count,
                          args.calibration, args.recording, args.existing, not args.lidar_only)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Injection failed: {error}\n")
    print(f"Wrote {len(features)} seeded controls to {args.out}")


if __name__ == "__main__":
    main()
