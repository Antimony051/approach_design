"""Serve the exported detector patches for local review."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import struct
from urllib.parse import parse_qs, unquote, urlsplit

try:
    import numpy as np
except ImportError:
    raise SystemExit("NumPy is required. Run with `uv run --no-project --with numpy python ...`.")

from pavement.terrain_features import FEATURE_WIDTHS_CM, read_elevation, tile_line_responses, tile_response_mm
from pavement.evidence_thresholds import EVIDENCE_THRESHOLDS, parse_thresholds
from .findings_review import FindingsReview


VIEWER = Path(__file__).resolve().parent
DEFAULT_REVIEWS = VIEWER.parent / "reviews" / "field-calibrated"
STATIC_FILES = {
    "/": ("patch-viewer.html", "text/html; charset=utf-8"),
    "/patch-viewer.html": ("patch-viewer.html", "text/html; charset=utf-8"),
    "/patch-viewer.js": ("patch-viewer.js", "text/javascript; charset=utf-8"),
    "/sweep-review.js": ("sweep-review.js", "text/javascript; charset=utf-8"),
    "/evidence-review.js": ("evidence-review.js", "text/javascript; charset=utf-8"),
    "/findings": ("findings-viewer.html", "text/html; charset=utf-8"),
    "/findings-viewer.js": ("findings-viewer.js", "text/javascript; charset=utf-8"),
    "/findings-viewer.css": ("findings-viewer.css", "text/css; charset=utf-8"),
}


def read_catalog(reviews):
    product_index = reviews / "tiles" / "index.jsonl"
    indexes = [product_index] if product_index.is_file() else sorted(reviews.glob("*/tiles/index.jsonl"))
    catalog = []
    products = {}
    for index in indexes:
        product = index.parent.parent
        report = json.loads((product / "metrics.json").read_text(encoding="utf-8"))
        tiles = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines() if line.strip()]
        key = product.name
        catalog.append({"key": key, "run": report["raster"]["run"], "tiles": tiles,
                        "has_terrain": (product / "terrain.npz").is_file()})
        products[key] = (index.parent, {tile["id"]: tile for tile in tiles})
    return catalog, products


def color_range(values):
    finite = values[np.isfinite(values)]
    return np.percentile(finite, [2, 98]) if finite.size else (0, 0)


def lidar_payload(path, count, size):
    with np.load(path, allow_pickle=False) as tile:
        pixels = tile["point_pixels_xy"]
        xyz = tile["points_xyz_m"]
        intensity = tile["intensity"]
        sweep = tile["sweep_index"]
        support = tile["support"]
    if pixels.shape != (count, 2) or xyz.shape != (count, 3) or support.shape != (size, size):
        raise ValueError("LiDAR dimensions disagree with the tile index")

    # Four little-endian float32 limits, then one 28-byte record per return,
    # then the row-major support grid as unsigned bytes.
    points = np.empty(count, dtype=[("pixel", "<f4", 2), ("xyz", "<f4", 3),
                                    ("intensity", "<f4"), ("sweep", "<u4")])
    points["pixel"] = pixels
    points["xyz"] = xyz
    points["intensity"] = intensity
    points["sweep"] = sweep
    limits = struct.pack("<4f", *color_range(xyz[:, 2]), *color_range(intensity))
    return limits + points.tobytes() + support.astype(np.uint8, copy=False).tobytes()


class PatchHandler(BaseHTTPRequestHandler):
    def send_data(self, data, content_type, encoding=None):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        try:
            if path == "/" and self.server.findings and not self.server.products:
                self.send_response(302)
                self.send_header("Location", "/findings")
                self.end_headers()
            elif path == "/findings" and self.server.findings is None:
                self.send_error(404, "Start the viewer with --findings RESULTS")
            elif path in STATIC_FILES:
                filename, content_type = STATIC_FILES[path]
                self.send_data((VIEWER / filename).read_bytes(), content_type)
            elif path == "/api/patches":
                self.send_data(self.server.catalog, "application/json")
            elif path == "/api/evidence-thresholds":
                self.send_data(json.dumps(EVIDENCE_THRESHOLDS).encode("utf-8"), "application/json")
            elif path.startswith("/patch/"):
                self.send_patch(path, url.query)
            elif path == "/api/findings" or path.startswith(("/api/findings/", "/results/", "/mosaic/")):
                self.send_findings(path)
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            # The browser cancels requests when the selection changes.
            pass
        except FileNotFoundError:
            self.send_error(404, "Patch file is missing")
        except (OSError, ValueError, KeyError) as error:
            self.log_error("%s", error)
            self.send_error(500, "Could not read patch data")

    def send_json(self, value):
        self.send_data(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"), "application/json")

    def local_host(self):
        allowed = {f"{host}:{self.server.server_port}" for host in ("127.0.0.1", "localhost")}
        return self.headers.get("Host") in allowed

    def send_findings(self, path):
        findings = self.server.findings
        if not self.local_host() or findings is None:
            self.send_error(404)
        elif path == "/api/findings":
            self.send_json({**findings.index(), "has_patches": bool(self.server.products)})
        elif path.startswith("/api/findings/"):
            fid = path.removeprefix("/api/findings/")
            if fid in findings.records:
                self.send_json(findings.record(fid))
            else:
                self.send_error(404)
        elif path.startswith("/mosaic/"):
            asset = findings.mosaic_asset(unquote(path.removeprefix("/mosaic/")))
            if asset is None:
                self.send_error(404)
                return
            self.send_data(asset.read_bytes(), "image/png")
        else:
            asset = findings.asset(unquote(path.removeprefix("/results/")))
            if asset is None:
                self.send_error(404)
                return
            self.send_data(asset.read_bytes(), "image/png" if asset.suffix == ".png" else "image/jpeg")

    def do_POST(self):
        origin = self.headers.get("Origin")
        if (self.path not in ("/api/findings/review", "/api/findings/labels") or self.server.findings is None
                or not self.local_host() or (origin and urlsplit(origin).netloc != self.headers["Host"])):
            self.send_error(403)
            return
        try:
            count = int(self.headers.get("Content-Length", "0"))
            maximum = 48_000 if self.path.endswith("/labels") else 8192
            if not 0 < count < maximum or self.headers.get_content_type() != "application/json":
                raise ValueError("Expected a JSON review decision.")
            change = json.loads(self.rfile.read(count))
            if self.path.endswith("/labels"):
                self.send_json({"labels": self.server.findings.labels.add(change)})
            else:
                self.send_json({"decision": self.server.findings.update(change)})
        except (ValueError, KeyError) as error:
            self.send_error(400, str(error))
        except OSError as error:
            self.log_error("%s", error)
            self.send_error(500, "Could not save review.json")

    def send_patch(self, path, query):
        parts = [unquote(part) for part in path.split("/")[2:]]
        if len(parts) != 3:
            self.send_error(404)
            return
        run, tile_id, asset = parts
        directory, tiles = self.server.products.get(run, (None, {}))
        tile = tiles.get(tile_id)
        if tile is None or asset not in ("rgb.png", "lidar.npz", "overlay", "features", "sweep-shapes", "evidence"):
            self.send_error(404)
            return
        filename = tile["rgb"] if asset == "rgb.png" else tile["lidar"]
        source = (directory / filename).resolve()
        if not source.is_relative_to(directory.resolve()):
            self.send_error(404)
            return
        if asset == "overlay":
            payload = lidar_payload(source, tile["first_returns"], tile["size_px"])
            self.send_data(payload, "application/octet-stream")
        elif asset == "features":
            self.send_features(source, directory.parent, tile, query)
        elif asset == "sweep-shapes":
            self.send_sweep_shapes(source, tile)
        elif asset == "evidence":
            self.send_evidence(source, directory, tile, query)
        else:
            content_type = "image/png" if asset == "rgb.png" else "application/octet-stream"
            self.send_data(source.read_bytes(), content_type)

    def send_evidence(self, source, directory, tile, query):
        parameters = parse_qs(query, keep_blank_values=True)
        methods = parameters.get("cue", [])
        if len(methods) != 1 or (methods[0] != "lidar" and methods[0] not in EVIDENCE_THRESHOLDS):
            self.send_error(400, "Unsupported evidence cue")
            return
        method = methods[0]
        try:
            thresholds = None if method == "lidar" else parse_thresholds(method, parameters)
        except ValueError:
            self.send_error(400, "Invalid proposal threshold")
            return
        try:
            size, scale = tile["size_px"], tile["pixel_size_m"]
            if method in ("lidar", "relief", "steps"):
                from .tile_evidence import review_lidar
                left, top = tile["local_upper_left_corner_xy_m"]
                payload = review_lidar(source, source.stat().st_mtime_ns, tile["first_returns"],
                                        size, scale, left, top, method, thresholds)
            else:
                from .tile_evidence import review_camera
                from mosaic_tiles import INDEX
                rgb = (directory / tile["rgb"]).resolve()
                if not rgb.is_relative_to(directory.resolve()):
                    self.send_error(404)
                    return
                candidate = (directory.parent / INDEX)
                mosaic = (candidate if candidate.is_file() else directory.parent / "orthomosaic.png").resolve()
                if not mosaic.is_relative_to(directory.parent.resolve()) or not mosaic.is_file():
                    mosaic = None
                col, row = tile["origin_col_row"]
                payload = review_camera(rgb, rgb.stat().st_mtime_ns, mosaic,
                                        mosaic.stat().st_mtime_ns if mosaic else None,
                                        size, col, row, scale, method, thresholds)
        except ModuleNotFoundError as exc:
            if exc.name not in ("scipy", "cv2"):
                raise
            self.send_error(503, "LiDAR evidence requires SciPy" if method in ("lidar", "relief", "steps") else
                            "Detection evidence requires SciPy and OpenCV")
            return
        self.send_data(payload, "application/octet-stream", encoding="gzip")

    def send_sweep_shapes(self, source, tile):
        try:
            from .tile_evidence import review_patch
        except ModuleNotFoundError as exc:
            if exc.name != "scipy":
                raise
            self.send_error(503, "Sweep geometry requires SciPy")
            return
        review = review_patch(source, tile["first_returns"], source.stat().st_mtime_ns)
        self.send_data(json.dumps(review, allow_nan=False).encode("utf-8"), "application/json")

    def send_features(self, source, product, tile, query):
        widths = parse_qs(query, keep_blank_values=True).get("width_cm")
        if widths is None:
            # Two little-endian float32 rasters, intensity (%) followed by ToF height (mm).
            response = tile_line_responses(source, tile)
        else:
            if len(widths) != 1 or widths[0] not in tuple(map(str, FEATURE_WIDTHS_CM)):
                self.send_error(400, "Unsupported feature width")
                return
            terrain = (product / "terrain.npz").resolve()
            if not terrain.is_relative_to(product.resolve()) or not terrain.is_file():
                self.send_error(404, "Replay elevation grid is missing")
                return
            response = tile_response_mm(read_elevation(terrain), tile, int(widths[0]))
        self.send_data(response.tobytes(), "application/octet-stream")

    def log_request(self, code="-", size="-"):
        if isinstance(code, int) and code >= 400 and self.path != "/favicon.ico":
            super().log_request(code, size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reviews", type=Path,
                        help="Replay product directory or parent folder of replay products")
    parser.add_argument("--findings", type=Path, help="Completed local findings results directory")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    try:
        findings = FindingsReview(args.findings) if args.findings is not None else None
        reviews = args.reviews or (findings.product if findings else DEFAULT_REVIEWS)
        catalog, products = read_catalog(reviews)
        for item in catalog:
            item["has_findings"] = findings is not None and item["run"] == findings.manifest["run"]
    except (OSError, ValueError, KeyError) as error:
        parser.error(f"Could not load replay catalog: {error}")
    if not any(product["tiles"] for product in catalog) and findings is None:
        parser.error(f"No detector patches found under {reviews}")

    with ThreadingHTTPServer(("127.0.0.1", args.port), PatchHandler) as server:
        server.catalog = json.dumps(catalog).encode("utf-8")
        server.products = products
        server.findings = findings
        page = "/findings" if findings else "/"
        print(f"PaveWatch · http://127.0.0.1:{server.server_port}{page}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
