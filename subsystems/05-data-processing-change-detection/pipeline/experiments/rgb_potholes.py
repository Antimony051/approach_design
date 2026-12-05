"""Export pothole boxes from the team camera model or RDD2022 YOLOv8s weights."""

import argparse
import json
from itertools import islice
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import cv2
import numpy as np
import torch

from findings.canvas import read_mosaic, sha256
from findings.export import write_json, write_lines
from findings.network import class_nms, windows
from findings.observations import network_observations


class Segmentation:
    def __init__(self, bundle, device, seed, score):
        from pavewatch.prediction import open_inference
        from pavewatch.regions import components

        inference = open_inference(bundle, device=device)
        self.predict = inference.predictor
        self.components = components
        self.rule = inference.region_rules[1]
        self.seed = self.rule.seed if seed is None else seed
        self.score = self.rule.decision if score is None else score
        self.size = inference.image.tile_size
        self.name = inference.version
        self.weights = bundle / "weights.pt"

    def boxes(self, patches, masks):
        maps = self.predict([cv2.cvtColor(patch, cv2.COLOR_BGR2RGB) for patch in patches])
        for scores, mask in zip(maps[:, 1], masks, strict=True):
            regions = self.components(np.where(mask, scores, 0), self.seed)
            keep = regions.supported(self.rule.min_area, self.rule.min_fill) & (regions.means >= self.score)
            yield [(x, y, x + width, y + height, confidence)
                   for (x, y, width, height, _), confidence in
                   zip(regions.boxes[keep], regions.means[keep], strict=True)]


class RoadDamage:
    def __init__(self, weights, device, score):
        from safetensors.torch import load_file
        from ultralytics import YOLO
        from ultralytics.nn.tasks import DetectionModel

        self.model = YOLO("yolov8s.yaml")
        self.model.model = DetectionModel("yolov8s.yaml", nc=4, verbose=False)
        self.model.model.load_state_dict(load_file(weights), strict=True)
        self.model.model.names = dict(enumerate(("D00", "D10", "D20", "D40")))
        self.device = device
        self.score = .45 if score is None else score
        self.size = 640
        self.name = "dronefreak/rdd2022-yolov8s"
        self.weights = weights

    def boxes(self, patches, masks):
        results = self.model.predict(patches, imgsz=self.size, device=self.device,
                                     conf=self.score, classes=[3], verbose=False)
        for result in results:
            yield result.boxes.data[:, :5].cpu().numpy()


def scan(grid, image, detector, spacings, batch_size, fingerprint):
    patches = iter(windows(grid, image, detector.size, gsds=spacings))
    rows = []
    count = 0
    while batch := list(islice(patches, batch_size)):
        count += len(batch)
        scales, origins, images, masks = zip(*batch, strict=True)
        detections = detector.boxes(list(images), masks)
        for spacing, origin, mask, boxes in zip(scales, origins, masks, detections, strict=True):
            for x0, y0, x1, y1, score in boxes:
                if not np.isfinite([x0, y0, x1, y1, score]).all() or not detector.score <= score <= 1:
                    continue
                local = np.clip([x0, y0, x1, y1], 0, detector.size)
                left, top = np.floor(local[:2]).astype(int)
                right, bottom = np.ceil(local[2:]).astype(int)
                visible = mask[top:bottom, left:right]
                if not visible.size or visible.mean() < .85:
                    continue
                box = local * (spacing / grid.step) + np.tile(origin, 2)
                box = np.clip(box, 0, np.tile([grid.width, grid.height], 2))
                if np.any(box[2:] <= box[:2]):
                    continue
                rows.append({"type": "pothole", "class": "POTHOLE", "score": float(score),
                             "bbox_xyxy": box.round(4).tolist(), "model": detector.name,
                             "model_sha256": fingerprint, "inference_pixel_m": spacing})
    return count, class_nms(rows, iou=.4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("products", type=Path, nargs="+")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--camera-bundle", type=Path)
    source.add_argument("--rdd-weights", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    parser.add_argument("--spacing", nargs="+", type=float, default=[.003, .005, .008])
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--seed", type=float, help="Pixel probability for the segmentation mask")
    parser.add_argument("--score", type=float, help="Minimum component or box score")
    args = parser.parse_args()
    if args.batch < 1 or any(not np.isfinite(s) or s <= 0 for s in args.spacing):
        parser.error("Provide a positive batch size and positive finite pixel spacings.")
    if any(value is not None and not 0 < value <= 1 for value in [args.seed, args.score]):
        parser.error("Provide thresholds in (0, 1].")
    if args.seed is not None and args.rdd_weights:
        parser.error("--seed applies to the camera segmentation bundle.")
    if args.device == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA is unavailable. Select --device cpu to run without a GPU.")

    products = []
    run_ids = set()
    for product in args.products:
        metrics_path = product / "metrics.json"
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        run = metrics["raster"]["run"]
        if run in run_ids:
            parser.error(f"Run {run} appears twice. Use separate output directories for crops.")
        run_ids.add(run)
        products.append((product, metrics_path, metrics, run))

    cv2.setNumThreads(1)
    detector = (Segmentation(args.camera_bundle, args.device, args.seed, args.score)
                if args.camera_bundle else RoadDamage(args.rdd_weights, args.device, args.score))
    fingerprint = sha256(detector.weights)
    args.out.mkdir(parents=True, exist_ok=True)
    for product, metrics_path, metrics, run in products:
        start = monotonic()
        grid, image = read_mosaic(product, metrics)
        count, rows = scan(grid, image, detector, args.spacing, args.batch, fingerprint)
        output = args.out / f"{run}.jsonl"
        staged = output.with_suffix(".jsonl.tmp")
        write_lines(staged, rows)
        # Full-mosaic boxes use the same edge-coordinate grid as the findings importer.
        network_observations(SimpleNamespace(grid=grid, tiles=[]), staged)
        staged.replace(output)
        report = {
            "run": run, "replay": str(product.resolve()), "raster": metrics["raster"],
            "metrics_sha256": sha256(metrics_path), "model": detector.name,
            "model_sha256": fingerprint, "spacing_m": args.spacing, "score": detector.score,
            "segmentation_seed": getattr(detector, "seed", None),
            "device": torch.cuda.get_device_name() if args.device == "cuda" else "cpu",
            "torch": torch.__version__, "cuda_runtime": torch.version.cuda,
            "windows": count, "boxes": len(rows), "elapsed_s": round(monotonic() - start, 2),
        }
        write_json(output.with_suffix(".json"), report)
        print(f"{run}: {len(rows)} boxes from {count} windows in {report['elapsed_s']} s", flush=True)


if __name__ == "__main__":
    main()
