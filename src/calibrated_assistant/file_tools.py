"""Organise, rename, convert, compress and back up files, never deleting (toolkit batch 3, 28 Dec 2026).

* `plan_organise` proposes moves into folders by type and clean names; `apply_plan` runs a plan it is given (moves
  inside the same root only, never over an existing file) and writes an undo manifest; `undo` moves everything back.
* `backup` zips a folder into <root>/backups/<name>-<time>.zip; `compress` zips chosen files.
* `convert` CSV <-> XLSX and text encodings to UTF-8, always into a NEW file.

No function here deletes or overwrites anything. Standard library (openpyxl for Excel when installed).
"""
from __future__ import annotations

import json
import re
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path

TYPES = {
    "documents": {".pdf", ".doc", ".docx", ".odt", ".txt", ".md", ".rtf"},
    "sheets": {".csv", ".tsv", ".xlsx", ".xls", ".ods"},
    "images": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".svg"},
    "media": {".mp3", ".m4a", ".wav", ".ogg", ".mp4", ".mov", ".mkv", ".webm"},
    "code": {".py", ".js", ".ts", ".sh", ".ps1", ".json", ".toml", ".yaml", ".yml", ".html", ".css"},
    "archives": {".zip", ".7z", ".tar", ".gz"},
}


class FileToolError(ValueError):
    pass


def _inside(root: Path, p: Path) -> Path:
    root = root.resolve()
    rp = p.resolve()
    if rp != root and root not in rp.parents:
        raise FileToolError("outside the folder")
    return rp


def clean_name(name: str) -> str:
    stem, ext = Path(name).stem, Path(name).suffix.lower()
    s = unicodedata.normalize("NFKC", stem).strip()
    s = re.sub(r"[\\/:*?\"<>|]+", "-", s)
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-.") or "file"
    return s[:80] + ext


def _kind(p: Path) -> str:
    for k, exts in TYPES.items():
        if p.suffix.lower() in exts:
            return k
    return "other"


def plan_organise(root: Path) -> list[tuple[str, str]]:
    """[(from, to)] relative to root, for files directly in root. Nothing moves until apply_plan."""
    root = Path(root)
    plan, taken = [], set()
    for p in sorted(root.iterdir()):
        if not p.is_file() or p.is_symlink() or p.name.startswith("."):
            continue
        dest = Path(_kind(p)) / clean_name(p.name)
        base, i = dest, 2
        while str(dest) in taken or (root / dest).exists():
            dest = base.with_name(f"{base.stem}-{i}{base.suffix}")
            i += 1
        taken.add(str(dest))
        plan.append((p.name, dest.as_posix()))
    return plan


def apply_plan(root: Path, plan: list[tuple[str, str]], *, approved: bool) -> Path:
    """Moves inside root only, never over an existing file; writes an undo manifest. Needs Allan's yes."""
    if not approved:
        raise FileToolError("needs Allan's approval")
    root = Path(root)
    done = []
    for src, dst in plan:
        s, d = _inside(root, root / src), _inside(root, root / dst)
        if not s.is_file():
            continue
        if d.exists():
            raise FileToolError(f"exists: {dst}")
        d.parent.mkdir(parents=True, exist_ok=True)
        s.rename(d)
        done.append((src, dst))
    man = root / f".organise-undo-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    man.write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding="utf-8")
    return man


def undo(root: Path, manifest: Path) -> int:
    root = Path(root)
    n = 0
    for src, dst in reversed(json.loads(Path(manifest).read_text(encoding="utf-8"))):
        s, d = _inside(root, root / dst), _inside(root, root / src)
        if s.is_file() and not d.exists():
            s.rename(d)
            n += 1
    return n


def backup(folder: Path, dest_dir: Path | None = None) -> Path:
    folder = Path(folder)
    dest_dir = Path(dest_dir) if dest_dir else folder.parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / f"{folder.name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    i = 2
    while out.exists():
        out = out.with_name(f"{folder.name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{i}.zip")
        i += 1
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_file() and not p.is_symlink() and dest_dir not in p.parents:
                z.write(p, p.relative_to(folder).as_posix())
    return out


def compress(files: list[Path], out: Path) -> Path:
    out = Path(out)
    if out.exists():
        raise FileToolError("exists, not overwritten")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, Path(p).name)
    return out


def convert(src: Path, to: str) -> Path:
    """csv -> xlsx, xlsx -> csv, any text -> utf8 (.txt/.csv kept). The output is always a new file."""
    src = Path(src)
    to = to.lower().lstrip(".")
    dst = src.with_suffix("." + ("txt" if to == "utf8" and src.suffix.lower() not in (".csv", ".md") else
                                 (src.suffix.lstrip(".") if to == "utf8" else to)))
    if to == "utf8":
        dst = dst.with_name(dst.stem + "-utf8" + dst.suffix)
    if dst.exists():
        raise FileToolError(f"exists, not overwritten: {dst.name}")
    from .commerce import tables
    if src.suffix.lower() == ".csv" and to == "xlsx" or src.suffix.lower() in (".xlsx", ".xlsm") and to == "csv":
        rows = tables.read_table(src)
        return tables.write_table(dst, rows)
    if to == "utf8":
        raw = src.read_bytes()
        for enc in ("utf-8-sig", "cp1256", "iso-8859-6", "utf-16"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise FileToolError("unknown encoding")
        dst.write_text(text, encoding="utf-8")
        return dst
    raise FileToolError(f"unsupported conversion: {src.suffix} -> {to}")
