from __future__ import annotations

import os
import sys
from pathlib import Path

from .system import find_tool


def bundle_root() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def bundled_bin_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = os.environ.get("SDVR_BUNDLED_BIN")
    if env_dir:
        dirs.append(Path(env_dir))
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
        dirs.append(Path(sys.executable).resolve().parent.parent / "Resources" / "bin")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass) / "bin")
    else:
        root = bundle_root()
        dirs.append(root / "vendor" / "bin")
        dirs.append(root / "build" / "bin")
    unique: list[Path] = []
    for directory in dirs:
        if directory not in unique:
            unique.append(directory)
    return unique


def runtime_tool(name: str) -> str | None:
    env_name = "SDVR_" + name.upper().replace("-", "_")
    override = os.environ.get(env_name)
    if override and Path(override).is_file() and os.access(override, os.X_OK):
        return override
    for directory in bundled_bin_dirs():
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = find_tool(name)
    if found:
        return found
    for directory in ("/opt/homebrew/bin", "/usr/local/bin"):
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def app_support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "SDVideoRescue"


def default_image_root() -> Path:
    return Path.home() / "Movies" / "SDVideoRescue"


def default_recovery_root() -> Path:
    return Path.home() / "Movies" / "SDVideoRescue" / "Recovered"
