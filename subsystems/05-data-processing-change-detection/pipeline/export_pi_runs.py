#!/usr/bin/env python3
"""Export PaveWatch collections from the mounted Raspberry Pi microSD card."""

import argparse
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


RUN_LOCATION = Path("home/pavewatch/data/collections-v2")
RUN_NAME = re.compile(r"(\d{8}T\d{6})(\d{1,6})?Z_.+")
SHA256 = re.compile(r"[0-9a-f]{64}")
BLOCK_BYTES = 1024 * 1024
PI_GROUP = 1001


@dataclass(frozen=True)
class RunFile:
    relative: Path
    size: int


@dataclass(frozen=True)
class Run:
    path: Path
    start: datetime
    status: str
    directories: tuple[Path, ...]
    files: tuple[RunFile, ...]
    size: int


def position_source(location):
    location = Path(location).expanduser().resolve()
    candidates = [location / RUN_LOCATION, location / RUN_LOCATION.name]
    if location.name == RUN_LOCATION.name:
        candidates.insert(0, location)
    for candidate in candidates:
        if candidate.is_dir():
            with os.scandir(candidate):
                pass
            return candidate
    raise FileNotFoundError("Choose the mounted rootfs partition or its collections-v2 folder.")


def discover_source():
    result = subprocess.check_output(
        ["lsblk", "--json", "--list", "--output", "LABEL,MOUNTPOINTS"],
        text=True, timeout=6,
    )
    devices = json.loads(result)["blockdevices"]
    unreadable = None
    for device in sorted(devices, key=lambda item: item["label"] != "rootfs"):
        for mount in device.get("mountpoints") or []:
            if not mount:
                continue
            mount = Path(mount)
            if not mount.is_absolute() or mount == Path("/") or mount.is_relative_to("/boot"):
                continue
            try:
                return position_source(mount)
            except FileNotFoundError:
                continue
            except PermissionError as error:
                if device["label"] == "rootfs" and unreadable is None:
                    unreadable = error
    if unreadable:
        raise unreadable
    raise FileNotFoundError("Mount the SD card’s rootfs partition, then click Find SD card.")


def read_json(path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def raise_error(error):
    raise error


def inventory(path, match):
    start = datetime.strptime(match[1], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    if match[2]:
        start = start.replace(microsecond=int(match[2].ljust(6, "0")))
    try:
        capture = read_json(path / "manifest.json")
        status = {
            "complete": "Complete",
            "incomplete": "Stopped early" if capture.get("stop_reason") == "interrupted" else "Partial",
            "in_progress": "Partial",
        }.get(capture.get("status"), "Unknown")
    except (FileNotFoundError, ValueError, AttributeError):
        status = "Partial"

    directories = []
    files = []
    for directory, children, names in os.walk(path, onerror=raise_error):
        current = Path(directory)
        for name in children:
            child = current / name
            if child.is_symlink():
                raise OSError(f"Run contains a linked directory: {child.relative_to(path)}")
            directories.append(child.relative_to(path))
        for name in sorted(names):
            child = current / name
            info = child.stat(follow_symlinks=False)
            relative = child.relative_to(path)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"Run contains a non-regular file: {relative}")
            files.append(RunFile(relative, info.st_size))
    return Run(path, start, status, tuple(directories), tuple(files), sum(f.size for f in files))


def list_runs(source):
    runs = []
    issues = []
    for path in sorted(source.iterdir(), reverse=True):
        match = RUN_NAME.fullmatch(path.name)
        if match and path.is_dir() and not path.is_symlink():
            try:
                runs.append(inventory(path, match))
            except OSError as error:
                issues.append(f"{path.name}\n{error}")
    return runs, issues


def recorded_hashes(run):
    """Read original SHA-256 values without opening any path named by the manifest."""
    found = {file.relative.as_posix(): file.size for file in run.files}
    hashes = {}

    def add(name, digest, size=None):
        if name not in found:
            raise OSError(f"{run.path.name} is missing recorded file {name}")
        if size is not None and found[name] != size:
            raise OSError(f"Source file size differs from the recorder manifest: {name}")
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise ValueError(f"Invalid recorder SHA-256 for {name}")
        hashes[name] = digest

    if "runkit_manifest.json" in found:
        manifest = read_json(run.path / "runkit_manifest.json")
        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
            raise ValueError(f"Invalid checksum manifest in {run.path.name}")
        for item in manifest["files"]:
            add(item["path"], item["sha256"], item["size"])
        return hashes

    if "lidar/summary.json" in found:
        summary = read_json(run.path / "lidar/summary.json")
        if digest := summary.get("raw_sha256"):
            add("lidar/raw.bin", digest)
    if "camera/frames.jsonl" in found:
        with (run.path / "camera/frames.jsonl").open(encoding="utf-8") as handle:
            for line in handle:
                if not line.endswith("\n"):
                    break
                frame = json.loads(line)
                if digest := frame.get("image_sha256"):
                    add(frame["image"], digest, frame.get("image_bytes"))
    return hashes


def digest_file(path, progress, target=None):
    digest = hashlib.sha256()
    read_bytes = 0
    with path.open("rb") as source:
        while block := source.read(BLOCK_BYTES):
            if target is not None:
                target.write(block)
            digest.update(block)
            read_bytes += len(block)
            progress(len(block))
    return digest.hexdigest(), read_bytes


def export_run(run, destination, progress):
    expected = recorded_hashes(run)
    target = destination / run.path.name
    with tempfile.TemporaryDirectory(prefix=".pavewatch-copy-", dir=destination) as folder:
        staging = Path(folder)
        for directory in run.directories:
            (staging / directory).mkdir()

        copy_started = time.monotonic()
        source_hashes = {}
        progress("Copying", 0)
        for file in run.files:
            source = run.path / file.relative
            exported = staging / file.relative
            with exported.open("xb") as handle:
                digest, size = digest_file(source, lambda n: progress("Copying", n), handle)
            if size != file.size:
                raise OSError(f"Source file changed after scanning: {file.relative}")
            if expected.get(file.relative.as_posix(), digest) != digest:
                raise OSError(f"Source SHA-256 differs from the recorder manifest: {file.relative}")
            source_hashes[file.relative] = digest
            shutil.copystat(source, exported)
        copy_seconds = time.monotonic() - copy_started

        verify_started = time.monotonic()
        progress("Checking SHA-256", 0)
        for file in run.files:
            digest, size = digest_file(staging / file.relative, lambda n: progress("Checking SHA-256", n))
            if size != file.size or digest != source_hashes[file.relative]:
                raise OSError(f"Copied file failed its SHA-256 check: {file.relative}")
        verify_seconds = time.monotonic() - verify_started

        # Reserve the final name so concurrent exports cannot replace an existing run.
        target.mkdir()
        try:
            staging.rename(target)
        except OSError:
            try:
                target.rmdir()
            except OSError:
                pass
            raise
    return copy_seconds, verify_seconds, len(expected)


def format_time(seconds):
    minutes, tenths = divmod(round(seconds * 10), 600)
    return f"{minutes:02d}:{tenths / 10:04.1f}"


def group_arguments(source=None):
    command = [
        "sudo", "--preserve-env=DISPLAY,XAUTHORITY", "-g", f"#{PI_GROUP}", "--",
        "/usr/bin/python3", str(Path(__file__).resolve()),
    ]
    if source is not None:
        command.extend(("--source", str(source)))
    return command


class Exporter:
    def __init__(self, root, source=None):
        self.root = root
        self.source = None
        self.runs = {}
        self.events = queue.Queue()
        self.cancelled = threading.Event()
        self.busy = False
        self.closing = False
        self.started = None
        self.source_text = tk.StringVar(value="No SD card selected")
        self.status_text = tk.StringVar(value="Finding the SD card…")
        self.selection_text = tk.StringVar(value="0 selected")
        self.elapsed_text = tk.StringVar()

        root.title("PaveWatch Run Exporter")
        root.geometry("920x550")
        root.minsize(710, 420)
        root.protocol("WM_DELETE_WINDOW", self.close)
        panel = ttk.Frame(root, padding=16)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)

        ttk.Label(panel, text="PaveWatch Run Exporter", font=("TkDefaultFont", 16, "bold")).grid(sticky="w")
        source_row = ttk.Frame(panel)
        source_row.grid(row=1, column=0, sticky="ew", pady=(10, 10))
        self.browse_button = ttk.Button(source_row, text="Choose source…", command=self.choose_source)
        self.browse_button.pack(side="right", padx=(6, 0))
        self.detect_button = ttk.Button(source_row, text="Find SD card", command=self.load)
        self.detect_button.pack(side="right")
        ttk.Label(source_row, textvariable=self.source_text).pack(side="left", fill="x", expand=True)

        listing = ttk.Frame(panel)
        listing.grid(row=2, column=0, sticky="nsew")
        self.table = ttk.Treeview(listing, columns=("run", "date", "status", "size"),
                                  show="headings", selectmode="extended")
        for column, heading, width, anchor in (
            ("run", "Run", 335, "w"), ("date", "Start time", 185, "w"),
            ("status", "Status", 105, "w"), ("size", "Size (GB)", 90, "e"),
        ):
            self.table.heading(column, text=heading)
            self.table.column(column, width=width, anchor=anchor, stretch=column == "run")
        scroll = ttk.Scrollbar(listing, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", self.selection_changed)
        self.table.bind("<Control-a>", self.select_all)

        controls = ttk.Frame(panel)
        controls.grid(row=3, column=0, sticky="ew", pady=(10, 8))
        ttk.Label(controls, textvariable=self.selection_text).pack(side="left")
        self.export_button = ttk.Button(controls, text="Export selected…", command=self.choose_destination)
        self.export_button.pack(side="right")
        ttk.Label(controls, text="Ctrl-click or Shift-click to select multiple runs").pack(side="right", padx=12)
        self.bar = ttk.Progressbar(panel, maximum=100)
        self.bar.grid(row=4, column=0, sticky="ew")
        ttk.Label(panel, textvariable=self.status_text, wraplength=670).grid(row=5, column=0, sticky="w", pady=(6, 0))
        ttk.Label(panel, textvariable=self.elapsed_text).grid(row=6, column=0, sticky="w")
        self.root.after(100, self.update)
        self.load(source)

    def selection_changed(self, _event=None):
        selected = [self.runs[item] for item in self.table.selection() if item in self.runs]
        total = sum(run.size for run in selected)
        self.selection_text.set(f"{len(selected)} selected   •   {total / 1e9:.3f} GB")
        self.export_button.configure(state="normal" if selected and not self.busy else "disabled")

    def select_all(self, _event):
        if not self.busy:
            self.table.selection_set(self.table.get_children())
        return "break"

    def set_busy(self, busy):
        self.busy = busy
        for button in (self.detect_button, self.browse_button):
            button.configure(state="disabled" if busy else "normal")
        self.selection_changed()

    def start_task(self, job):
        self.set_busy(True)
        self.cancelled.clear()

        def run():
            try:
                self.events.put(("finished", job()))
            except Exception as error:
                self.events.put(("error", error))

        threading.Thread(target=run, daemon=True).start()

    def load(self, location=None):
        self.status_text.set("Reading run sizes…")
        self.elapsed_text.set("")
        self.bar["value"] = 0

        def scan():
            source = position_source(location) if location else discover_source()
            runs, issues = list_runs(source)
            return ("scan", source, runs, issues)

        self.start_task(scan)

    def choose_source(self):
        path = filedialog.askdirectory(parent=self.root, title="Choose the SD card or collections-v2 folder")
        if path:
            self.load(path)

    def show_runs(self, source, runs, issues):
        self.source_text.set(str(source))
        self.source = source
        self.table.delete(*self.table.get_children())
        self.runs.clear()
        for run in runs:
            row = self.table.insert("", "end", values=(
                run.path.name, run.start.astimezone().strftime("%b %d %Y, %H:%M:%S"),
                run.status, f"{run.size / 1e9:.3f}",
            ))
            self.runs[row] = run
        self.status_text.set(f"{len(runs)} runs found" + (f"   •   {len(issues)} unreadable" if issues else ""))
        if issues:
            messagebox.showwarning("Some runs could not be read", "\n\n".join(issues), parent=self.root)

    def choose_destination(self):
        selected = [self.runs[item] for item in self.table.selection()]
        if not selected:
            return
        location = filedialog.askdirectory(parent=self.root, title="Choose a local export folder", mustexist=True)
        if not location:
            return
        destination = Path(location).resolve()
        self.bar["value"] = 0
        self.status_text.set("Preparing export…")
        self.exported_count = 0
        self.started = time.monotonic()
        self.start_task(lambda: self.export_selected(selected, destination))

    def export_selected(self, selected, destination):
        source = self.source.resolve()
        card = source
        if source.parts[-len(RUN_LOCATION.parts):] == RUN_LOCATION.parts:
            card = source.parents[len(RUN_LOCATION.parts) - 1]
        if destination.is_relative_to(card):
            raise ValueError("Choose an export folder outside the source card.")
        for run in selected:
            if os.path.lexists(destination / run.path.name):
                raise FileExistsError(f"The destination already contains {run.path.name}.")
        size = sum(run.size for run in selected)
        if shutil.disk_usage(destination).free < size:
            raise OSError(f"The destination needs {size / 1e9:.3f} GB of free space.")

        processed = 0
        last_update = 0
        copy_seconds = verify_seconds = file_count = original_hash_count = 0
        for number, run in enumerate(selected, 1):
            def progress(phase, amount):
                nonlocal processed, last_update
                if self.cancelled.is_set():
                    raise InterruptedError("Export cancelled.")
                processed += amount
                now = time.monotonic()
                if amount == 0 or now - last_update >= 0.1:
                    percent = 100 * processed / (2 * size) if size else 0
                    self.events.put(("progress", percent, f"{phase} {number} of {len(selected)}  •  {run.path.name}"))
                    last_update = now

            copied, verified, original = export_run(run, destination, progress)
            copy_seconds += copied
            verify_seconds += verified
            file_count += len(run.files)
            original_hash_count += original
            self.events.put(("exported", number))
        return ("export", destination, len(selected), size, file_count, original_hash_count, copy_seconds, verify_seconds)

    def update(self):
        while not self.events.empty():
            event, *values = self.events.get_nowait()
            if event == "progress":
                self.bar["value"], caption = values
                self.status_text.set(caption)
            elif event == "exported":
                self.exported_count = values[0]
            else:
                self.set_busy(False)
                if self.closing:
                    self.root.destroy()
                    return
                self.task_finished(event, values[0])
        if self.started is not None:
            self.elapsed_text.set(f"Elapsed {format_time(time.monotonic() - self.started)}")
        self.root.after(100, self.update)

    def task_finished(self, event, result):
        elapsed = time.monotonic() - self.started if self.started is not None else None
        self.started = None
        if event == "error":
            self.status_text.set("Export stopped" if elapsed is not None else "Unable to read runs")
            if elapsed is not None:
                self.elapsed_text.set(f"Elapsed {format_time(elapsed)}   •   {self.exported_count} runs exported and verified")
            details = str(result)
            if isinstance(result, PermissionError) and elapsed is None:
                details += f"\n\nFor a group-readable Pi card, run in your terminal:\n{shlex.join(group_arguments())}"
            messagebox.showerror("PaveWatch Run Exporter", details, parent=self.root)
        elif result[0] == "scan":
            self.show_runs(*result[1:])
        else:
            _, destination, count, size, files, original, copied, verified = result
            self.bar["value"] = 100
            self.status_text.set(f"Exported {count} runs ({size / 1e9:.3f} GB) to {destination}")
            self.elapsed_text.set(
                f"Copy {format_time(copied)}   •   SHA-256 {format_time(verified)}   •   Total {format_time(elapsed)}"
            )
            messagebox.showinfo(
                "Export verified",
                f"{files:,} files passed the SHA-256 copy check.\n"
                f"{original:,} also matched the Pi’s recorded checksums.\n\n"
                f"Copy time {format_time(copied)}\nChecksum time {format_time(verified)}\n"
                f"Total time {format_time(elapsed)}\n\n{destination}",
                parent=self.root,
            )

    def close(self):
        if self.started is not None:
            self.closing = True
            self.cancelled.set()
            self.status_text.set("Finishing cleanup…")
        else:
            self.root.destroy()


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, epilog=f"For the Pi’s group-readable SD card: {shlex.join(group_arguments())}",
    )
    parser.add_argument("--source", type=Path, help="Mounted rootfs or collections-v2 directory to open.")
    args = parser.parse_args()
    if sys.stdin.isatty() and os.geteuid() != 0 and PI_GROUP not in {os.getegid(), *os.getgroups()}:
        try:
            position_source(args.source) if args.source else discover_source()
        except PermissionError:
            print("PaveWatch needs temporary group access to read the Pi card.", file=sys.stderr, flush=True)
            return subprocess.call(group_arguments(args.source))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # The exporter reports discovery errors in the window.
    try:
        root = tk.Tk()
    except tk.TclError as error:
        print(f"Could not open the graphical session: {error}", file=sys.stderr)
        return 1
    Exporter(root, args.source)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
