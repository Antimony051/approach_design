"""Choose a PaveWatch viewer from the Linux desktop."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import tkinter as tk
from tkinter import messagebox, ttk


REPO = Path(__file__).resolve().parents[1]
PORTAL = REPO.parents[1] / "06-reporting-database-alerts" / "pavewatch-portal"
READY = re.compile(r"^PaveWatch · (http://127\.0\.0\.1:[0-9]+/(?:findings)?)$", re.MULTILINE)
PORTAL_READY = re.compile(r"Uvicorn running on (http://127\.0\.0\.1:[0-9]+)\b")


@dataclass(frozen=True)
class Viewer:
    label: str
    path: Path
    option: str = ""
    run: str = ""
    preview: bool = False
    modified: float = 0.


def capture_time(run):
    try:
        stamp = datetime.strptime(run[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return run
    return stamp.astimezone().strftime("%b %d %H:%M:%S %Z")


def findings(workspace=REPO):
    entries = []
    roots = (REPO,) if workspace == REPO else (REPO, workspace, workspace / "pavewatch-pipeline")
    bases = dict.fromkeys((root / name).resolve() for root in roots for name in ("results", "runs"))
    for base in bases:
        for folder, directories, files in os.walk(base):
            directories[:] = [name for name in directories
                              if not name.startswith(".") and name not in {"source", "replay", "evidence", "coverage"}]
            if "manifest.json" not in files or "findings.jsonl" not in files:
                continue
            path = Path(folder)
            manifest = path / "manifest.json"
            try:
                report = json.loads(manifest.read_text())
                if report["status"] != "completed":
                    continue
                run = report["run"]
                metrics = path / report["product"] / "metrics.json"
                preview = metrics.is_file() and "field_preview" in json.loads(metrics.read_text())
                counts = report["counts"]
                modified = manifest.stat().st_mtime
            except (OSError, ValueError, KeyError, TypeError):
                continue
            label = f"{capture_time(run)}    {counts['confirmed']} confirmed, {counts['unconfirmed']} unconfirmed"
            entries.append(Viewer(label, path, "--findings", run, preview, modified))
    return sorted(entries, key=lambda entry: (entry.run, entry.modified), reverse=True)


def other_viewers(workspace=REPO):
    reviews = workspace / "reviews"
    survey = workspace / "viewer" / "survey-viewer.html"
    registered = workspace / "viewer" / "binned-lidar-registered.html"
    builtin = REPO / "viewer"
    choices = [
        Viewer("Patch viewer · all captures", reviews / "field-calibrated", "--reviews"),
        Viewer("3D survey", survey if survey.is_file() else builtin / "survey-viewer.html"),
        Viewer("Camera and LiDAR alignment", reviews / "alignment" / "index.html"),
        Viewer("Surface review · November 18 sessions", reviews / "2026-11-18" / "index.html"),
        Viewer("Registered LiDAR archive", registered if registered.is_file() else builtin / registered.name),
        Viewer("LiDAR point cloud · open a PLY file", builtin / "lidar_viewer.html"),
    ]
    available = [entry for entry in choices if entry.path.exists()]
    if (PORTAL / "backend" / "app" / "main.py").is_file():
        available.insert(0, Viewer("PaveWatch Portal", PORTAL, "portal"))
    return available


def build_portal_frontend(portal, log):
    frontend = portal / "frontend"
    if (frontend / "dist" / "index.html").is_file():
        return
    npm = shutil.which("npm")
    if npm is None:
        raise RuntimeError("Node.js and npm are required to build the PaveWatch Portal frontend.")
    with log.open("a") as output:
        if not (frontend / "node_modules" / ".bin" / "vite").is_file():
            install = subprocess.run([npm, "ci"], cwd=frontend, stdout=output, stderr=subprocess.STDOUT,
                                     timeout=300)
            if install.returncode:
                raise RuntimeError(f"Could not install the portal frontend dependencies. Log: {log}")
        build = subprocess.run([npm, "run", "build"], cwd=frontend, stdout=output, stderr=subprocess.STDOUT,
                               timeout=180)
        if build.returncode or not (frontend / "dist" / "index.html").is_file():
            raise RuntimeError(f"Could not build the PaveWatch Portal frontend. Log: {log}")


def server_url(viewer):
    portal = viewer.option == "portal"
    directory = viewer.path / "backend" if portal else REPO
    ready = PORTAL_READY if portal else READY
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "pavewatch-viewers"
    runtime.mkdir(mode=0o700, exist_ok=True)
    identity = hashlib.sha256(f"{REPO}\n{viewer.option}\n{viewer.path.resolve()}".encode()).hexdigest()[:16]
    service = f"pavewatch-viewer-{identity}.service"
    log = runtime / f"{identity}.log"

    def active():
        return subprocess.run(["systemctl", "--user", "is-active", "--quiet", service],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0

    with log.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not active():
            uv = shutil.which("uv")
            if uv is None:
                raise RuntimeError("Could not find uv on PATH.")
            log.write_text("")
            if portal:
                build_portal_frontend(viewer.path, log)
                app = ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "0"]
            else:
                app = ["viewer.patch_viewer", viewer.option, str(viewer.path), "--port", "0"]
            cmd = ["systemd-run", "--user", "--collect", f"--unit={service}", f"--working-directory={directory}",
                   f"--property=StandardOutput=append:{log}", "--property=StandardError=inherit",
                   uv, "run", "--no-project", "--python", "3.12", "--with-requirements", "requirements.txt",
                   "python", "-m", *app]
            startup = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if startup.returncode:
                raise RuntimeError(startup.stderr.strip() or "Could not start the local viewer service.")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            output = log.read_text(errors="replace")
            match = ready.search(output)
            if match:
                return match[1]
            if not active():
                raise RuntimeError(output.strip() or "The local viewer exited during startup.")
            time.sleep(.25)
        raise RuntimeError(f"The viewer is still starting. Log: {log}")


def open_viewer(entry):
    url = server_url(entry) if entry.option else entry.path.as_uri()
    subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=REPO,
                        help="Also browse findings and review pages in an existing data workspace.")
    args = parser.parse_args()
    workspace = args.workspace.expanduser().resolve()
    if not workspace.is_dir():
        parser.error(f"Workspace directory does not exist: {workspace}")

    window = tk.Tk()
    window.title("PaveWatch viewers")
    window.geometry("610x445")
    window.minsize(500, 345)
    panel = ttk.Frame(window, padding=14)
    panel.pack(fill="both", expand=True)
    tabs = ttk.Notebook(panel)
    tabs.pack(fill="both", expand=True)
    saved = ttk.Frame(tabs, padding=8)
    tools = ttk.Frame(tabs, padding=8)
    tabs.add(saved, text="Findings review")
    tabs.add(tools, text="Other viewers")

    def list_view(parent):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        rows = tk.Listbox(parent, exportselection=False, activestyle="dotbox", font="TkDefaultFont")
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=rows.yview)
        rows.configure(yscrollcommand=scrollbar.set)
        rows.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        return rows

    saved_rows = list_view(saved)
    tool_rows = list_view(tools)
    versions = tk.BooleanVar()
    status = tk.StringVar()
    all_saved = findings(workspace)
    available = {saved_rows: [], tool_rows: other_viewers(workspace)}

    def fill(rows):
        rows.delete(0, "end")
        for entry in available[rows]:
            rows.insert("end", f"{entry.label}{'    · Cropped preview' if entry.preview else ''}")
        if available[rows]:
            rows.selection_set(0)

    def show_versions():
        latest = {}
        for entry in all_saved:
            latest.setdefault((entry.run, entry.preview), entry)
        available[saved_rows] = all_saved if versions.get() else list(latest.values())
        fill(saved_rows)
        selection_changed()

    ttk.Checkbutton(saved, text="Show older results", variable=versions, command=show_versions).grid(
        row=1, column=0, sticky="w", pady=(8, 0))
    footer = ttk.Frame(panel)
    footer.pack(fill="x", pady=(10, 0))
    ttk.Label(footer, textvariable=status, wraplength=450).pack(side="left", fill="x", expand=True)
    launch = ttk.Button(footer, text="Open viewer")
    launch.pack(side="right", padx=(10, 0))
    executor = ThreadPoolExecutor(max_workers=1)
    pending = None

    def selected():
        rows = saved_rows if tabs.index("current") == 0 else tool_rows
        choice = rows.curselection()
        return available[rows][choice[0]] if choice else None

    def selection_changed(_event=None):
        if pending is not None:
            return
        entry = selected()
        status.set(os.path.relpath(entry.path, REPO) if entry else "No viewers available.")
        launch.configure(state="normal" if entry else "disabled")

    def finished():
        nonlocal pending
        if not pending.done():
            window.after(100, finished)
            return
        try:
            pending.result()
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            messagebox.showerror("Could not open viewer", str(error), parent=window)
        pending = None
        selection_changed()

    def start(_event=None):
        nonlocal pending
        entry = selected()
        if entry is None or pending is not None:
            return
        launch.configure(state="disabled")
        status.set(f"Opening {entry.label}…")
        pending = executor.submit(open_viewer, entry)
        window.after(100, finished)

    launch.configure(command=start)
    for rows in available:
        rows.bind("<<ListboxSelect>>", selection_changed)
        rows.bind("<Double-1>", start)
    tabs.bind("<<NotebookTabChanged>>", selection_changed)
    window.bind("<Return>", start)
    fill(tool_rows)
    show_versions()
    window.mainloop()
    executor.shutdown(wait=False)


if __name__ == "__main__":
    main()
