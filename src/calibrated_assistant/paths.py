"""Where Othman keeps his local files (Windows and Linux).

Nothing here is on a company domain. Layout:

  data dir (indexes, notes, audit, calibration memory fallback)
    Windows:  %LOCALAPPDATA%\\calibrated-assistant
    Linux:    $XDG_DATA_HOME/calibrated-assistant  (default ~/.local/share/calibrated-assistant)

  sources drop-folder (the only folder file-path writes may read from)
    default:  ~/Othman/sources   (override with OTHMAN_SOURCES_DIR)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


class PathError(ValueError):
    """A user-supplied path was refused (outside the allow-folder, missing, ...)."""


def _env(env=None):
    return os.environ if env is None else env


def app_data_dir(env=None) -> Path:
    env = _env(env)
    if env.get("OTHMAN_DATA_DIR"):
        return Path(env["OTHMAN_DATA_DIR"]).expanduser()
    if sys.platform == "win32":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "calibrated-assistant"
    xdg = env.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "calibrated-assistant"


def books_dir(env=None) -> Path:
    env = _env(env)
    if env.get("OTHMAN_BOOKS"):
        return Path(env["OTHMAN_BOOKS"]).expanduser()
    return app_data_dir(env) / "books"


def sources_dir(env=None) -> Path:
    """The folder the owner (or Claude) may drop PDF/TXT/MD/EPUB files into."""
    env = _env(env)
    if env.get("OTHMAN_SOURCES_DIR"):
        return Path(env["OTHMAN_SOURCES_DIR"]).expanduser()
    return Path.home() / "Othman" / "sources"


def notes_path(env=None) -> Path:
    return app_data_dir(env) / "notes.sqlite3"


def tasks_path(env=None) -> Path:
    return app_data_dir(env) / "tasks.sqlite3"


def audit_path(env=None) -> Path:
    return app_data_dir(env) / "audit.jsonl"


def ensure_dir(path: Path, mode: int = 0o700) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path


def resolve_under(allowed: Path, user_path: str) -> Path:
    """Resolve `user_path` and require it to be inside `allowed` (after symlinks).

    Relative paths are resolved against `allowed`. Rejects `..` escapes, other drives,
    and anything that does not stay under the allow-folder.
    """
    if not user_path or not str(user_path).strip():
        raise PathError("missing path")
    allowed = allowed.expanduser()
    try:
        allowed_r = allowed.resolve()
    except OSError as e:
        raise PathError(f"cannot resolve the sources folder: {e}") from e
    raw = Path(str(user_path).strip())
    candidate = raw if raw.is_absolute() else allowed_r / raw
    try:
        resolved = candidate.expanduser().resolve()
    except OSError as e:
        raise PathError(f"cannot resolve path: {e}") from e
    try:
        resolved.relative_to(allowed_r)
    except ValueError:
        raise PathError("path is outside the allowed sources folder")
    return resolved
