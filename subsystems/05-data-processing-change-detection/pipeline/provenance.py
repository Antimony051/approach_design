"""Identify the source tree and numerical packages that produced a result."""

import platform
import subprocess
from pathlib import Path

import cv2
import numpy as np
import scipy


ROOT = Path(__file__).resolve().parent


def git(*args):
    try:
        completed = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,
                                   timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip()


def software():
    """Commit, tracked-file state and package versions for manifests."""
    commit = git("rev-parse", "HEAD")
    changes = git("status", "--porcelain", "--untracked-files=no", "--", ".")
    return {
        "git_commit": commit or None,
        "git_dirty": None if changes is None else bool(changes),
        "python": platform.python_version(),
        "packages": {"numpy": np.__version__, "scipy": scipy.__version__, "opencv": cv2.__version__},
    }


def compare(current, replay):
    """Return QA flags for a findings run made from a replay with different source."""
    flags = []
    if replay is None or replay.get("git_commit") is None:
        flags.append("REPLAY_SOFTWARE_UNRECORDED")
    elif current.get("git_commit") != replay["git_commit"]:
        flags.append("REPLAY_COMMIT_DIFFERS")
    if current.get("git_dirty") or (replay or {}).get("git_dirty"):
        flags.append("UNCOMMITTED_SOURCE")
    if replay is not None and replay.get("packages") not in (None, current.get("packages")):
        flags.append("REPLAY_PACKAGES_DIFFER")
    return flags
