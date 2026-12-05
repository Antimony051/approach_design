"""Run an optional RDD-style RGB detector on metric mosaic windows."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from mosaic_tiles import MosaicTiles, resample
from .canvas import read_mosaic, sha256
from .export import write_lines
from .observations import box_overlap


CLASSES = ("D00", "D10", "D20", "D40")
MAPPING = {"D00": ("crack", "longitudinal"), "D10": ("crack", "transverse"),
           "D20": ("crack", "alligator"), "D40": ("pothole", None),
           "CRACK": ("crack", None), "POTHOLE": ("pothole", None)}
GSDS = (.005, .008, .012)


def onnx_boxes(prediction, class_count):
    values = np.asarray(prediction)
    if values.ndim == 3 and values.shape[0] == 1:
        values = values[0]
    if values.ndim != 2:
        raise ValueError("Expected one YOLO detection tensor.")
    if values.shape[0] in (class_count + 4, class_count + 5) and values.shape[1] > values.shape[0]:
        values = values.T
    if values.shape[1] == 6 and np.allclose(values[:, 5], np.rint(values[:, 5])):
        return values
    if values.shape[1] not in (class_count + 4, class_count + 5):
        raise ValueError("ONNX class count disagrees with the detector output.")
    class_scores = values[:, -class_count:]
    ids = np.argmax(class_scores, axis=1)
    confidence = class_scores[np.arange(len(ids)), ids]
    if values.shape[1] == class_count + 5:
        confidence *= values[:, 4]
    center, size = values[:, :2], values[:, 2:4]
    return np.column_stack((center-size/2, center+size/2, confidence, ids))


def backend(model, engine, size, classes, threshold):
    if engine == "onnx":
        import onnxruntime as ort

        session = ort.InferenceSession(str(model), providers=["CPUExecutionProvider"])
        entry = session.get_inputs()[0]
        dims = entry.shape[-2:]
        if all(isinstance(value, int) for value in dims):
            if dims[0] != dims[1]:
                raise ValueError("The ONNX model must accept square images.")
            size = dims[0]

        def predict(image):
            tensor = np.ascontiguousarray(image[:, :, ::-1].transpose(2, 0, 1)[None], dtype=np.float32) / 255
            if entry.type == "tensor(float16)":
                tensor = tensor.astype(np.float16)
            return onnx_boxes(session.run(None, {entry.name: tensor})[0], len(classes))

        return size, predict

    from ultralytics import YOLO

    model_instance = YOLO(str(model))

    def predict(image):
        result = model_instance.predict(image, imgsz=size, conf=threshold, verbose=False)[0]
        return result.boxes.data.cpu().numpy() if result.boxes is not None else np.empty((0, 6))

    return size, predict


def windows(grid, image, size, gsds=GSDS):
    for spacing in gsds:
        footprint = size * spacing / grid.step
        stride = max(1, int(.73 * footprint))
        for top in range(0, grid.height, stride):
            for left in range(0, grid.width, stride):
                right, bottom = left + footprint, top + footprint
                if isinstance(image, MosaicTiles) and not any(
                    image.bounds_touched(left, top, min(grid.width, int(np.ceil(right))),
                                         min(grid.height, int(np.ceil(bottom))))):
                    continue
                pixels = resample(image, (left, top, right, bottom), (size, size))
                if np.count_nonzero(pixels[:, :, 3] > 0) < .10 * size * size:
                    continue
                rgb = np.ascontiguousarray(pixels[:, :, :3])
                rgb[pixels[:, :, 3] == 0] = 114
                yield spacing, (left, top), rgb, pixels[:, :, 3] != 0


def class_nms(rows, iou=.5):
    winners = []
    for row in sorted(rows, key=lambda item: (-item["score"], item["class"], item["bbox_xyxy"])):
        box = np.asarray(row["bbox_xyxy"])
        area = np.prod(box[2:] - box[:2])
        suppress = False
        for other in winners:
            if other["class"] != row["class"]:
                continue
            accepted = np.asarray(other["bbox_xyxy"])
            shared = box_overlap(box, accepted)
            union = area + np.prod(accepted[2:] - accepted[:2]) - shared
            if shared > iou * union:
                suppress = True
                break
        if not suppress:
            winners.append(row)
    return winners


def detect(grid, image, predict, size, classes, model_name, fingerprint, score=.25, gsds=GSDS):
    records = []
    for spacing, origin, patch, valid in windows(grid, image, size, gsds):
        for x0, y0, x1, y1, confidence, index in predict(patch):
            if not np.isfinite([x0, y0, x1, y1, confidence, index]).all() or not score <= confidence <= 1:
                continue
            index = int(index)
            if not 0 <= index < len(classes):
                continue
            name = classes[index].upper()
            if name not in MAPPING:
                continue
            factor = spacing / grid.step
            box = np.asarray([x0, y0, x1, y1]) * factor + np.tile(origin, 2)
            box = np.clip(box, 0, np.tile([grid.width, grid.height], 2))
            if np.any(box[2:] <= box[:2]):
                continue
            local = np.floor(np.asarray([(x0+x1)/2, (y0+y1)/2])).astype(int)
            if (local < 0).any() or (local >= size).any() or not valid[local[1], local[0]]:
                continue
            kind, subtype = MAPPING[name]
            records.append({"type": kind, "subtype": subtype, "class": name, "score": float(confidence),
                            "bbox_xyxy": box.round(4).tolist(), "model": model_name,
                            "model_sha256": fingerprint, "inference_pixel_m": spacing})
    return class_nms(records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("product", type=Path)
    parser.add_argument("--weights", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--backend", choices=("yolo", "onnx"))
    parser.add_argument("--classes", nargs="+", default=CLASSES, help="Model classes in index order.")
    parser.add_argument("--size", type=int, default=640)
    parser.add_argument("--score", type=float, default=.25)
    args = parser.parse_args()
    if args.size < 64 or not 0 < args.score <= 1:
        parser.error("Choose an image size of at least 64 and a score from 0 to 1.")
    engine = args.backend or ("onnx" if args.weights.suffix.casefold() == ".onnx" else "yolo")
    try:
        metrics = json.loads((args.product / "metrics.json").read_text())
        grid, image = read_mosaic(args.product, metrics)
        fingerprint = sha256(args.weights)
        size, predict = backend(args.weights, engine, args.size, args.classes, args.score)
        rows = detect(grid, image, predict, size, args.classes, args.weights.name, fingerprint, args.score)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        write_lines(args.out, rows)
    except ModuleNotFoundError as error:
        parser.exit(1, f"Install the optional {engine} backend in the UV environment ({error.name}).\n")
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"RGB detections failed: {error}\n")
    print(f"Wrote {len(rows)} RGB detections to {args.out}")


if __name__ == "__main__":
    main()
