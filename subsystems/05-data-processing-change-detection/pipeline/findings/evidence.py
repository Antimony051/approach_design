"""Write local plans, measurement sections and source-image evidence."""

from datetime import datetime, timezone

import cv2
import numpy as np

from .canvas import sha256
from .coverage import bounds
from .privacy import EvidencePrivacy
from .spatial import bounds_of, coordinates, grid_for
from alignment.registration import registration_at


INK = (249, 191, 67)
PAPER = (30, 23, 17)
DISCOVERY = (235, 222, 205)
HELD = (110, 187, 255)


def write_image(path, image):
    if image.size == 0 or not cv2.imwrite(str(path), image):
        raise OSError(f"Could not write image {path}")


def incidence_plot(model, path):
    bins = model.get("angle_bins", [])
    if not bins:
        return
    image = np.full((300, 720, 3), PAPER, np.uint8)
    angles = np.asarray([entry["angle_deg"] for entry in bins])
    scatter = np.asarray([entry["scatter_mm"] for entry in bins])
    scale = 210 / max(1., 1.1 * scatter.max())
    x = 70 + (angles + 45) * 600 / 90
    y = 244 - scale * scatter
    cv2.line(image, (66, 245), (683, 245), DISCOVERY, 1)
    cv2.line(image, (66, 35), (66, 245), DISCOVERY, 1)
    cv2.polylines(image, [np.rint(np.column_stack((x, y))).astype(np.int32)], False, INK, 2)
    nadir = model.get("nadir_scatter_mm")
    if nadir:
        limit = round(244 - scale * 1.5 * nadir)
        cv2.line(image, (66, limit), (680, limit), HELD, 1)
    for angle in range(-40, 41, 20):
        px = round(70 + (angle+45) * 600 / 90)
        cv2.putText(image, str(angle), (px-12, 265), cv2.FONT_HERSHEY_SIMPLEX, .44, DISCOVERY, 1)
    for value in np.linspace(0, scatter.max(), 5):
        cv2.putText(image, f"{value:.1f}", (23, round(248 - scale * value)),
                    cv2.FONT_HERSHEY_SIMPLEX, .42, DISCOVERY, 1)
    cv2.putText(image, "Within-sweep scatter (mm)", (70, 24), cv2.FONT_HERSHEY_SIMPLEX, .53, INK, 1)
    cv2.putText(image, "Beam angle from nadir (deg)", (235, 289), cv2.FONT_HERSHEY_SIMPLEX, .48, DISCOVERY, 1)
    write_image(path, image)


def pose_plot(model, path):
    samples = model.get("samples", [])
    if not samples:
        return
    image = np.full((300, 840, 3), PAPER, np.uint8)
    time = np.asarray([sample["time_s"] for sample in samples])
    sigma = np.asarray([sample["sigma_mm"] for sample in samples])
    ymax = max(1., 1.1 * sigma.max())
    x = 66 + (time - time[0]) / max(1., float(np.ptp(time))) * 744
    y = 245 - sigma / ymax * 204
    points = np.rint(np.column_stack((x, y))).astype(np.int32)
    for part in np.split(points, np.flatnonzero(np.diff(time) > 1.5) + 1):
        cv2.polylines(image, [part], False, INK, 2)
    cv2.line(image, (66, 245), (812, 245), DISCOVERY, 1)
    cv2.line(image, (66, 40), (66, 245), DISCOVERY, 1)
    for value in np.linspace(0, ymax, 5):
        cv2.putText(image, f"{value:.1f}", (12, round(249 - value / ymax * 204)),
                    cv2.FONT_HERSHEY_SIMPLEX, .44, DISCOVERY, 1)
    for p, t in zip(np.linspace(66, 810, 7), np.linspace(time[0], time[-1], 7)):
        cv2.putText(image, f"{t:.0f}", (round(p-9), 263), cv2.FONT_HERSHEY_SIMPLEX, .44, DISCOVERY, 1)
    cv2.putText(image, "Held-out sweep height scatter (mm)", (66, 26),
                cv2.FONT_HERSHEY_SIMPLEX, .56, INK, 1)
    cv2.putText(image, "Elapsed run time (s)", (340, 287), cv2.FONT_HERSHEY_SIMPLEX, .46, DISCOVERY, 1)
    write_image(path, image)


def intensity_plot(model, path):
    rows = model.get("bins", [])
    if not rows:
        return
    image = np.full((270, 730, 3), PAPER, np.uint8)
    angle = np.asarray([row["angle_deg"] for row in rows])
    ratio = np.asarray([row["normalized_median"] for row in rows])
    raw = np.asarray([row["raw_median"] for row in rows])
    raw /= np.median(raw[abs(angle) < 5]) if np.any(abs(angle) < 5) else np.median(raw)
    low, high = min(.85, ratio.min(), raw.min()), max(1.15, ratio.max(), raw.max())
    x = 64 + (angle + 44) * 629 / 88

    def y(values):
        return 224 - 177 * (values - low) / (high - low)

    a, b = round(y(1.10)), round(y(.90))
    cv2.rectangle(image, (63, a), (693, b), (64, 50, 34), -1)
    for values, color in ((raw, (124, 128, 133)), (ratio, INK)):
        xy = np.rint(np.column_stack((x, y(values)))).astype(np.int32)
        cv2.polylines(image, [xy], False, color, 2, cv2.LINE_AA)
    for level in (.90, 1., 1.10):
        cv2.putText(image, f"{level:.2f}", (14, round(y(level)+4)),
                    cv2.FONT_HERSHEY_SIMPLEX, .43, DISCOVERY, 1)
    for angle_deg in range(-40, 41, 20):
        px = round(64 + (angle_deg + 44) * 629 / 88)
        cv2.putText(image, f"{angle_deg}", (px-10, 241), cv2.FONT_HERSHEY_SIMPLEX, .43, DISCOVERY, 1)
    cv2.putText(image, "Median pavement intensity by beam angle", (65, 25),
                cv2.FONT_HERSHEY_SIMPLEX, .53, INK, 1)
    cv2.putText(image, "Raw, relative to nadir", (65, 259), cv2.FONT_HERSHEY_SIMPLEX, .43, (124, 128, 133), 1)
    cv2.putText(image, "Angle and range normalized", (414, 259), cv2.FONT_HERSHEY_SIMPLEX, .43, INK, 1)
    write_image(path, image)


def site_plan(canvas, output):
    extent = bounds(canvas)
    step = max(.010, canvas.grid.step, max(extent[2] - extent[0], extent[3] - extent[1]) / 6000)
    grid = grid_for(extent, step)
    image = canvas.resample(grid)
    photo = image[:, :, 3] > 127
    image[~photo, :3] = PAPER
    write_image(output / "site_plan.jpg", image[:, :, :3])
    return grid


SNR_RANGE = (2., 8.)


def crack_snr_raster(signal, canvas, plan, output, tile=512):
    """Write the crack ridge SNR on the site-plan grid, keeping each pixel's strongest response."""
    grid = canvas.grid
    ratio = plan.step / grid.step
    kernel = np.ones((max(1, int(np.ceil(ratio))),) * 2, np.uint8)
    low, high = SNR_RANGE
    image = np.zeros((plan.height, plan.width, 4), np.uint8)
    for top in range(0, plan.height, tile):
        rows = np.arange(top, min(plan.height, top + tile))
        v = (grid.top - (plan.top - (rows + .5) * plan.step)) / grid.step
        for left in range(0, plan.width, tile):
            cols = np.arange(left, min(plan.width, left + tile))
            u = (plan.left + (cols + .5) * plan.step - grid.left) / grid.step
            x0, x1 = max(0, int(np.floor(u[0] - ratio))), min(grid.width, int(np.ceil(u[-1] + ratio)) + 1)
            y0, y1 = max(0, int(np.floor(v[0] - ratio))), min(grid.height, int(np.ceil(v[-1] + ratio)) + 1)
            if x1 <= x0 or y1 <= y0:
                continue
            scores = signal.window((x0, y0), (x1, y1))
            if not scores.any():
                continue
            # Dilating before sampling keeps one-pixel ridges visible after reduction.
            pooled = cv2.dilate(scores, kernel)
            inside_x = (u >= x0) & (u < x1)
            inside_y = (v >= y0) & (v < y1)
            sample = pooled[np.ix_(np.floor(v[inside_y] - y0).astype(int), np.floor(u[inside_x] - x0).astype(int))]
            strength = np.clip((sample - low) / (high - low), 0, 1)
            colors = np.zeros((*sample.shape, 4), np.uint8)
            colors[..., 0] = 40
            colors[..., 1] = np.rint(230 - 170 * strength)
            colors[..., 2] = 255
            colors[..., 3] = np.where(sample >= low, np.rint(70 + 170 * strength), 0)
            image[np.ix_(rows[inside_y], cols[inside_x])] = colors
    write_image(output, image)
    return {**plan.metadata(), "snr_range": list(SNR_RANGE), "pooling": "maximum within each pixel"}


def mark(image, uv, geometry_type):
    points = np.rint(uv - .5).astype(np.int32)
    cv2.polylines(image, [points], geometry_type == "Polygon", (16, 20, 27), 5, cv2.LINE_AA)
    cv2.polylines(image, [points], geometry_type == "Polygon", INK, 2, cv2.LINE_AA)


def closeup(canvas, geometry, output):
    xy = coordinates(geometry)
    region = canvas.grid.window(bounds_of(xy), .14)
    image = canvas.image[region]
    if not image.size or not image[:, :, 3].any():
        return None
    uv = canvas.grid.pixels(xy) - [region[1].start, region[0].start]
    scale = min(1., 900 / max(image.shape[:2]))
    size = tuple(max(1, round(n * scale)) for n in image.shape[:2][::-1])
    image = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
    bgr = np.ascontiguousarray(image[:, :, :3])
    bgr[image[:, :, 3] == 0] = PAPER
    if geometry["type"] == "MultiPolygon":
        for polygon in geometry["coordinates"]:
            for ring in polygon:
                local = canvas.grid.pixels(ring) - [region[1].start, region[0].start]
                mark(bgr, local * scale, "Polygon")
    else:
        mark(bgr, uv * scale, geometry["type"])
    write_image(output, bgr)
    return True


def crack_views(path, views):
    panels = []
    for encoded, outline, frame, shift in views:
        crop = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        mark(crop, outline + .5, "LineString")
        text = f"Frame {frame}   transverse shift {shift:+.1f} mm"
        panel = cv2.copyMakeBorder(crop, 24, 0, 0, 0, cv2.BORDER_CONSTANT, value=PAPER)
        cv2.putText(panel, text, (5, 16), cv2.FONT_HERSHEY_SIMPLEX, .44, (240, 240, 240), 1, cv2.LINE_AA)
        panels.append(panel)
    height = max(panel.shape[0] for panel in panels)
    write_image(path, np.hstack([cv2.copyMakeBorder(panel, 0, height - panel.shape[0], 0, 4,
                                                    cv2.BORDER_CONSTANT, value=PAPER) for panel in panels]))


def crack_overviews(canvas, target, records):
    traces = [(coordinates(record["geometry_local_m"]), record["status"]) for record in records
              if record["type"] == "crack" and record["geometry_local_m"]["type"] == "LineString"]
    bounds = [(bounds_of(xy), xy, status) for xy, status in traces]
    native = canvas.grid
    colors = {"confirmed": (101, 221, 112), "unconfirmed": (30, 191, 255), "rejected": (169, 89, 210),
              "context": (215, 173, 101)}
    paths = []
    span = max(1, round(4 / native.step))
    for start in range(0, native.width, span):
        stop = min(start + span, native.width)
        strip = canvas.image[:, start:stop]
        covered = np.flatnonzero((strip[:, :, 3] > 0).any(axis=1))
        if not len(covered):
            continue
        top, bottom = int(covered[0]), int(covered[-1]) + 1
        raw = strip[top:bottom]
        output = cv2.resize(raw, (max(1, round(raw.shape[1] * native.step / .005)),
                                  max(1, round(raw.shape[0] * native.step / .005))), interpolation=cv2.INTER_AREA)
        image = np.ascontiguousarray(output[:, :, :3])
        image[output[:, :, 3] == 0] = PAPER
        x0, y1 = native.local([start, top])
        x1, y0 = native.local([stop, bottom])
        for (a, b, c, d), xy, status in bounds:
            if a > x1 or c < x0 or b > y1 or d < y0:
                continue
            uv = np.rint((xy - [x0, y1]) / [.005, -.005] - .5).astype(np.int32)
            cv2.polylines(image, [uv], False, colors[status], 1 if status == "rejected" else 2, cv2.LINE_AA)
        heading = f"X = {x0:.2f} to {x1:.2f} m   5 mm/px"
        image = cv2.copyMakeBorder(image, 27, 0, 0, 0, cv2.BORDER_CONSTANT, value=PAPER)
        cv2.putText(image, heading, (9, 18), cv2.FONT_HERSHEY_SIMPLEX, .47, (245, 245, 245), 1, cv2.LINE_AA)
        path = target / f"crack_overview_{len(paths)+1:02d}.jpg"
        write_image(path, image)
        paths.append(f"evidence/{path.name}")
    return paths


def plot_section(section, output):
    x = np.asarray(section["distance_mm"])
    measured = np.asarray(section["height_mm"])
    reference = np.asarray(section["reference_mm"])
    low = float(np.minimum(np.min(measured), np.min(reference)))
    high = float(np.maximum(np.max(measured), np.max(reference)))
    padding = max(1., (high - low) * .12)
    low, high = low - padding, high + padding
    left, right = float(x.min()), max(float(x.max()), float(x.min() + 1.))
    image = np.full((360, 730, 3), PAPER, dtype=np.uint8)

    def xy(a, b):
        horizontal = 70 + 626 * (a - left) / (right - left)
        vertical = 298 - 243 * (b - low) / (high - low)
        return np.rint(np.column_stack(np.broadcast_arrays(horizontal, vertical))).astype(np.int32)

    def label(value, origin, color=(218, 210, 194), size=.50):
        cv2.putText(image, value, origin, cv2.FONT_HERSHEY_SIMPLEX, size, color, 1, cv2.LINE_AA)

    for h in np.linspace(low, high, 5):
        a, b = xy(np.array([left, right]), h)
        cv2.line(image, a, b, (62, 56, 46), 1)
        label(f"{h:.0f}", (13, int(a[1]) + 5))
    for u in np.linspace(left, right, 5):
        a, b = xy(u, np.array([low, high]))
        cv2.line(image, a, b, (53, 47, 38), 1)
        label(f"{u:.0f}", (int(a[0]) - 15, 320))
    # Break the line at gaps in sampled sections.
    pieces = np.split(xy(x, reference), np.flatnonzero(np.diff(x) > 25) + 1)
    for piece in pieces:
        if len(piece) > 1:
            cv2.polylines(image, [piece], False, INK, 2, cv2.LINE_AA)
    for point, held in zip(xy(x, measured), section["held"]):
        cv2.circle(image, point, 3 if held else 2, HELD if held else DISCOVERY, -1, cv2.LINE_AA)
    label("Height (mm)", (18, 27), size=.57)
    label("Discovery", (312, 27), DISCOVERY)
    label("Held-out", (427, 27), HELD)
    label("Reference", (552, 27), INK)
    label("Distance across section (mm)", (265, 346))
    write_image(output, image)


def raw_closeup(frames, fit, output, hashes, operator=None):
    if frames is None or fit.time_s is None or fit.centroid[2] is None:
        return None
    frame = frames.nearest(fit.time_s)
    if frame is None:
        return None
    track = frames.track.trajectory
    xy = coordinates(fit.geometry)
    candidates = []
    privacy = EvidencePrivacy(operator)
    for index in range(max(0, frame - 3), min(len(track.times), frame + 4)):
        if abs(track.times[index] - fit.time_s) > .34:
            continue
        frame_id = int(track.frame_ids[index])
        path = frames.paths.get(frame_id)
        if path is None:
            continue
        px, valid = frames.project(xy, fit.centroid[2], index)
        if not valid.all():
            continue
        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if image is None:
            continue
        name = (str(path.relative_to(frames.run)) if path.is_relative_to(frames.run)
                else f"synthetic_frames/{path.name}")
        if name not in hashes:
            hashes[name] = sha256(path)
        lower = np.maximum(0, np.floor(px.min(axis=0) - 36)).astype(int)
        upper = np.minimum(image.shape[:2][::-1], np.ceil(px.max(axis=0) + 36)).astype(int)
        x0, y0 = lower
        x1, y1 = upper
        crop = privacy.crop(image, (x0, y0, x1, y1))
        if crop is None:
            continue
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        sharpness = float(cv2.Laplacian(gray, cv2.CV_32F).var())
        candidates.append((sharpness, index, frame_id, crop.copy(), px + .5 - lower))
    if not candidates:
        return None
    _, index, frame_id, crop, px = max(candidates, key=lambda entry: (entry[0], -entry[1]))
    mark(crop, px, fit.geometry["type"])
    write_image(output, crop)
    epoch_ns = frames.epoch_ns + round(track.times[index] * 1e9)
    iso = datetime.fromtimestamp(epoch_ns / 1e9, timezone.utc).isoformat()
    return {"frame_index": frame_id, "time_ns": epoch_ns, "detected_at": iso,
            "outline_reference": "constant local Z at the refit centroid"}


def evidence_files(canvas, context, fit, directory, fid, status, reasons, hashes):
    files, provenance = {}, {}
    reviewed_rejection = {"REFLECTANCE_BOUNDARY", "FOREGROUND", "POSSIBLE_FOREGROUND",
                          "NON_PLANAR_SIDE", "NOT_A_SURFACE", "DEBRIS"}
    if status == "rejected" and (not reviewed_rejection.intersection(reasons) or not fit.measurements):
        return files, provenance
    crop = directory / f"{fid}_closeup.png"
    if closeup(canvas, fit.geometry, crop):
        files["closeup"] = f"evidence/{crop.name}"
    if fit.section is not None:
        section = directory / f"{fid}_section.png"
        plot_section(fit.section, section)
        files["section"] = f"evidence/{section.name}"
    if fit.views:
        views = directory / f"{fid}_views.jpg"
        crack_views(views, fit.views)
        files["views"] = f"evidence/{views.name}"
    if (status != "rejected" and registration_at(context.registration, fit.time_s)["status"] == "verified"
            and fit.geometry["type"] != "MultiPolygon" and "multiview" not in fit.checks):
        raw = directory / f"{fid}_raw.jpg"
        details = raw_closeup(context.frames, fit, raw, hashes, context.operator)
        if details is not None:
            files["raw"] = f"evidence/{raw.name}"
            provenance.update(details)
    if context.frames is not None and not ({"raw", "views"} & files.keys()):
        if fit.time_s is not None or fit.support.get("views"):
            provenance["raw_evidence_status"] = "RAW_EVIDENCE_WITHHELD"
    return files, provenance


def raw_contact_sheet(output, records):
    crops = sorted({record["files"][key] for record in records for key in ("raw", "views")
                    if key in record["files"]})
    if not crops:
        return None
    columns = 6
    width, height = 220, 132
    image = np.full((height * ((len(crops)+columns-1)//columns), width * columns, 3), PAPER, np.uint8)
    for i, item in enumerate(crops):
        row, col = divmod(i, columns)
        source = cv2.imread(str(output / item), cv2.IMREAD_COLOR)
        if source is None:
            continue
        scale = min((height-22)/source.shape[0], (width-8)/source.shape[1])
        sample = cv2.resize(source, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        y, x = row*height + 3, col*width + (width-sample.shape[1])//2
        image[y:y+sample.shape[0], x:x+sample.shape[1]] = sample
        cv2.putText(image, item.rsplit("/", 1)[-1], (col*width+8, (row+1)*height-7),
                    cv2.FONT_HERSHEY_SIMPLEX, .42, DISCOVERY, 1)
    path = "evidence/raw_contact_sheet.jpg"
    write_image(output / path, image)
    return path
