"""Windows / Linux data-dir and the sources-folder sandbox."""
import sys
from pathlib import Path

import pytest

from calibrated_assistant.paths import PathError, app_data_dir, books_dir, notes_path, resolve_under, sources_dir


def test_linux_data_dir_follows_xdg(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    env = {"XDG_DATA_HOME": str(tmp_path / "share")}
    assert app_data_dir(env) == tmp_path / "share" / "calibrated-assistant"
    assert books_dir(env) == tmp_path / "share" / "calibrated-assistant" / "books"
    assert notes_path(env) == tmp_path / "share" / "calibrated-assistant" / "notes.sqlite3"


def test_linux_default_books_path_matches_the_old_telegram_location(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    env = {}
    assert books_dir(env) == tmp_path / ".local" / "share" / "calibrated-assistant" / "books"


def test_windows_data_dir_uses_localappdata(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    env = {"LOCALAPPDATA": r"C:\Users\admin\AppData\Local"}
    assert app_data_dir(env) == Path(r"C:\Users\admin\AppData\Local") / "calibrated-assistant"
    assert books_dir(env) == Path(r"C:\Users\admin\AppData\Local") / "calibrated-assistant" / "books"


def test_windows_default_sources_folder_is_under_home_othman(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: Path(r"C:\Users\admin"))
    env = {}
    assert sources_dir(env) == Path(r"C:\Users\admin") / "Othman" / "sources"


def test_othman_env_overrides(tmp_path):
    env = {"OTHMAN_DATA_DIR": str(tmp_path / "data"), "OTHMAN_BOOKS": str(tmp_path / "bks"),
           "OTHMAN_SOURCES_DIR": str(tmp_path / "drop")}
    assert app_data_dir(env) == tmp_path / "data"
    assert books_dir(env) == tmp_path / "bks"
    assert sources_dir(env) == tmp_path / "drop"


def test_resolve_under_accepts_relative_and_absolute_inside(tmp_path):
    allowed = tmp_path / "Othman" / "sources"
    allowed.mkdir(parents=True)
    f = allowed / "notes.md"
    f.write_text("hello world " * 10, encoding="utf-8")
    assert resolve_under(allowed, "notes.md") == f.resolve()
    assert resolve_under(allowed, str(f)) == f.resolve()
    sub = allowed / "ch" / "a.txt"
    sub.parent.mkdir()
    sub.write_text("x", encoding="utf-8")
    assert resolve_under(allowed, "ch/a.txt") == sub.resolve()


def test_resolve_under_rejects_escape(tmp_path):
    allowed = tmp_path / "Othman" / "sources"
    allowed.mkdir(parents=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")
    with pytest.raises(PathError, match="outside"):
        resolve_under(allowed, "../secret.txt")
    with pytest.raises(PathError, match="outside"):
        resolve_under(allowed, str(outside))
    with pytest.raises(PathError, match="outside"):
        resolve_under(allowed, allowed / ".." / "secret.txt")
    with pytest.raises(PathError):
        resolve_under(allowed, "")


def test_resolve_under_rejects_symlink_escape(tmp_path):
    allowed = tmp_path / "sources"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")
    link = allowed / "sneak.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not available")
    with pytest.raises(PathError, match="outside"):
        resolve_under(allowed, "sneak.txt")
