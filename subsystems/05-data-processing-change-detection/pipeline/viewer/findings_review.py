"""Read a completed findings directory and save separate reviewer decisions."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from findings.canvas import json_lines, sha256
from findings.labels import Labels
from mosaic_tiles import INDEX, MosaicTiles


CONTEXT_TYPES = ("utility_fixture", "joint", "curb_or_edge", "designed_joint", "curb", "pavement_edge")
FINDING_TYPES = ("depression", "raised_area", "vertical_step", "steep_slope", "crack", "crack_network", "pothole")


def record_key(row):
    return row.get("finding_id") or row["hypothesis_id"]


class FindingsReview:
    def __init__(self, directory, labels_root=None):
        self.directory = directory.resolve()
        manifest_path = self.directory / "manifest.json"
        self.manifest = self.read("manifest.json")
        if self.manifest["status"] != "completed" or self.manifest["schema_version"] != 1:
            raise ValueError("Choose a completed local findings directory.")
        self.digest = sha256(manifest_path)
        self.coverage = self.read("coverage.json")
        self.overlay = self.read("overlay.json")
        self.records = {record_key(row): row for row in json_lines(self.directory / "hypotheses.jsonl")}
        if self.records.keys() != {record_key(row) for row in self.overlay["findings"]}:
            raise ValueError("Finding IDs disagree between the overlay and hypothesis records.")
        # Older overlays put grouped members in the rejected filter regardless of their checks.
        for row in self.overlay["findings"]:
            record = self.records[record_key(row)]
            row["status"] = record["status"]
            if "member_of" in record:
                row["member_of"] = record["member_of"]
        self.assets = {self.overlay["site_plan"]["file"], *(row["file"] for row in self.coverage["types"].values())}
        if "crack_snr" in self.overlay:
            self.assets.add(self.overlay["crack_snr"]["file"])
        observations = self.directory / "observations.jsonl"
        self.observations = ({row["observation_id"]: row for row in json_lines(observations)}
                             if observations.is_file() else {})
        self.assets.update(name for row in self.records.values() for name in row["files"].values())
        self.review_file = self.directory / "review.json"
        self.lock = Lock()
        labels_root = labels_root if labels_root is not None else Path(__file__).resolve().parents[1] / "labels"
        self.labels = Labels(labels_root, self.manifest["run"], self.overlay["site_plan"])
        mosaic_index = self.product / INDEX
        self.native = MosaicTiles(mosaic_index) if mosaic_index.is_file() else None
        self.native_assets = {item["image"] for item in self.native.tiles.values()} if self.native else set()

    def read(self, name):
        return json.loads((self.directory / name).read_text(encoding="utf-8"))

    @property
    def product(self):
        return (self.directory / Path(self.manifest["product"])).resolve()

    def index(self):
        return {
            **self.overlay, "coverage": self.coverage,
            "run": self.manifest["run"], "profile": self.manifest["profile"],
            "registration": self.manifest["registration"], "counts": self.manifest["counts"],
            "review": self.decisions(),
            "labels": self.labels.read(),
            "native_tiles": [{"file": entry["image"], "bounds_local_m": entry["bounds_local_m"]}
                             for entry in self.native.tiles.values()] if self.native else [],
        }

    def record(self, fid):
        """A hypothesis with the details of its camera and network observations."""
        record = self.records[fid]
        details = [self.observations[oid] for oid in record["observations"]
                   if oid in self.observations and self.observations[oid]["source"] in ("camera_line", "rgb_network")]
        return {**record, "observation_details": details[:6]}

    def mosaic_asset(self, name):
        return self.native.asset(name) if self.native is not None and name in self.native_assets else None

    def asset(self, name):
        if name not in self.assets:
            return None
        path = (self.directory / name).resolve()
        return path if path.is_relative_to(self.directory) and path.is_file() else None

    def decisions(self):
        if not self.review_file.is_file():
            return {}
        review = self.read("review.json")
        if review.get("schema_version") != 1 or review.get("manifest_sha256") != self.digest:
            raise ValueError("review.json belongs to a different findings result.")
        return review["decisions"]

    def update(self, change):
        if not isinstance(change, dict):
            raise ValueError("Expected a review decision object.")
        fid = change.get("finding_id")
        action = change.get("action")
        if not isinstance(fid, str) or fid not in self.records:
            raise ValueError("Unknown finding ID.")
        if action not in ("confirm", "reject", "retype", "reset"):
            raise ValueError("Unknown review action.")
        note = change.get("note", "")
        if not isinstance(note, str) or len(note) > 1000:
            raise ValueError("Review notes must be 1000 characters or shorter.")
        type_ = change.get("type")
        if action == "retype" and type_ not in CONTEXT_TYPES + FINDING_TYPES:
            raise ValueError("Choose a type from the findings catalogue.")
        with self.lock:
            decisions = self.decisions()
            if action == "reset":
                decisions.pop(fid, None)
            else:
                record = {"action": action, "note": note.strip()}
                if action == "retype":
                    record["type"] = type_
                decisions[fid] = record
            data = {"schema_version": 1, "manifest_sha256": self.digest, "decisions": decisions}
            with NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".review-", dir=self.directory,
                                    delete=False) as stream:
                pending = Path(stream.name)
                json.dump(data, stream, indent=2, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
            try:
                pending.replace(self.review_file)
            finally:
                pending.unlink(missing_ok=True)
        return decisions.get(fid)
