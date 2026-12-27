"""MODULE 9 - A LOCAL BOOKSHELF (documents the owner sends; answers grounded only in them).

What it is
  The owner can send Othman a document (PDF, text, Markdown, EPUB). The text is extracted, split into
  overlapping chunks with a page or section label, and stored on this machine under
  ~/.local/share/calibrated-assistant/books/ (mode 0700; files 0600). A simple BM25 index (plus an
  Arabic-aware lexical score) is kept in SQLite next to the books. No paid API, no cloud, no vector DB.

What a question does
  The query is scored against every chunk. The top few (enough to stay inside the language-model context)
  are given to the model with a strict instruction: answer ONLY from these excerpts, cite book + page, and
  say "I don't know" / «ما بعرف» if the excerpts are not enough. Confidence is then capped (0.95) and the
  usual IDK threshold (0.55) is applied. The model is never shown anything except the retrieved excerpts.

Limits (all visible and tested)
  * Telegram's bot-API file cap is 20 MiB; anything larger is refused before a download is attempted.
  * A book after extraction may be at most 2 million characters; a library at most 60 books / 12 million
    characters in total. A scanned PDF with no text layer is refused with a clear message.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import unicodedata
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

log_name = "calibrated_assistant.books"

TELEGRAM_MAX_BYTES = 20 * 1024 * 1024
MAX_EXTRACTED_CHARS = 2_000_000
MAX_BOOKS, MAX_LIBRARY_CHARS = 60, 12_000_000
CHUNK_CHARS, CHUNK_OVERLAP = 1200, 200
TOP_K, MAX_CONTEXT_CHARS = 6, 5500
NARRATIVE_CAP = 0.75     # list / recount / summary answers: an omitted item is invisible to the model
SUPPORTED = (".pdf", ".txt", ".md", ".markdown", ".epub")
def _default_root() -> Path:
    try:
        from .paths import books_dir
        return books_dir()
    except Exception:
        return Path.home() / ".local" / "share" / "calibrated-assistant" / "books"

DEFAULT_ROOT = _default_root()

# Arabic presentation forms, tatweel, and diacritics (tashkeel) so "كتاب" matches "اَلْكِتَابُ".
_TASHKEEL = dict.fromkeys(range(0x064B, 0x065F + 1), None)
_TASHKEEL.update(dict.fromkeys((0x0670, 0x0640, 0x0610, 0x0611, 0x0612, 0x0613, 0x0614, 0x0615, 0x06D6,
                                0x06D7, 0x06D8, 0x06D9, 0x06DA, 0x06DB, 0x06DC, 0x06DF, 0x06E0, 0x06E1,
                                0x06E2, 0x06E3, 0x06E4, 0x06EA, 0x06EB, 0x06EC, 0x06ED), None))
_ALEF = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ؤ": "و", "ئ": "ي", "ة": "ه",
                       "گ": "ك", "ک": "ك"})
# Letters and digits only: exclude Arabic punctuation (؟،؛) which sits in the Arabic block.
_TOKEN = re.compile(r"[0-9A-Za-z\u0621-\u063A\u0641-\u064A\u0660-\u0669]+", re.U)
_WS = re.compile(r"\s+")


class BookError(RuntimeError):
    """A problem the owner should see, in a short English phrase the bot localises."""


SOURCE_KINDS = ("file", "url", "user_text", "model_written", "preprint")
REAL_SOURCE_KINDS = frozenset({"file", "url"})   # only these count as evidence; the rest are capped like inference
UNSOURCED_CAP = 0.70
# an arXiv preprint (AI radar) is a claim, not a fact: capped like inference, and the answer must say so
PREPRINT_NOTE_AR = "حسب بحث أولي لسا ما انراجع"
PREPRINT_NOTE_EN = "According to a preliminary paper that has not been peer reviewed yet"
FP_MIN, FP_SAME = 40, 0.5


class DuplicateText(BookError):
    """The same text is already in the library under another file (e.g. paper.pdf vs paper.txt)."""

    def __init__(self, existing: "BookMeta"):
        super().__init__("duplicate_text")
        self.existing = existing


def fingerprint(texts, *, max_tokens: int = 40000) -> set[int]:
    """A sample of hashed word 3-grams: robust to line breaks, hyphenation and PDF-vs-text extraction differences."""
    import zlib
    toks: list[str] = []
    for t in texts:
        toks.extend(tokens(t))
        if len(toks) >= max_tokens:
            break
    out = set()
    for i in range(len(toks) - 2):
        h = zlib.crc32(" ".join(toks[i:i + 3]).encode("utf-8"))
        if h % 4 == 0:
            out.add(h)
    return out


def basis_cap(bases, cap: float = 0.95) -> float:
    """Cap for an answer resting on these bases: any non-file/url basis holds it to UNSOURCED_CAP."""
    bases = list(bases)
    if not bases or any(b not in REAL_SOURCE_KINDS for b in bases):
        return min(cap, UNSOURCED_CAP)
    return cap


# ---------------------------------------------------------------- text hygiene

def normalize_ar(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "")
    s = s.translate(_TASHKEEL).translate(_ALEF)
    return _WS.sub(" ", s).strip().casefold()


def _mostly_arabic(text: str) -> bool:
    ar = sum(1 for c in text or "" if "\u0600" <= c <= "\u06ff")
    la = sum(1 for c in text or "" if c.isascii() and c.isalpha())
    return ar > la


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(normalize_ar(text))


def _safe_name(name: str) -> str:
    base = Path(name or "book").name
    base = re.sub(r"[^\w.\- \u0600-\u06FF]+", "_", base).strip("._") or "book"
    return base[:180]


def new_id(title: str, digest: str) -> str:
    slug = re.sub(r"[^a-z0-9\u0600-\u06ff]+", "-", normalize_ar(title))[:24].strip("-") or "book"
    return f"{slug}-{digest[:8]}"


# ---------------------------------------------------------------- extraction

def extract(path: Path, filename: str = "") -> tuple[list[tuple[str, str]], str]:
    """Return ([(locator, text), ...], kind). Raises BookError."""
    name = filename or path.name
    ext = Path(name).suffix.lower()
    if ext not in SUPPORTED:
        raise BookError("unsupported_type")
    if ext == ".pdf":
        return _pdf(path), "pdf"
    if ext == ".epub":
        return _epub(path), "epub"
    raw = path.read_bytes()
    for enc in ("utf-8", "utf-8-sig", "cp1256", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            text = None
    if text is None:
        raise BookError("undecodable")
    text = text.replace("\x00", "")
    if not text.strip():
        raise BookError("empty")
    return [("§1", text)], "md" if ext in {".md", ".markdown"} else "txt"


def _pdf(path: Path) -> list[tuple[str, str]]:
    """Text-layer PDF -> pages. pypdf (pure Python, works on Windows with nothing else installed) first;
    poppler's pdftotext only as a fallback when pypdf finds no text. "scanned_pdf" is raised only after a
    reader actually ran and found no text; a missing reader is reported as such, never as a scan."""
    pages: list[str] = []
    readers = 0
    got = _pdf_pypdf(path)
    if got is not None:
        readers += 1
        pages = got
    if not any(p.strip() for p in pages) and (pdftotext := _which("pdftotext")):
        try:
            out = subprocess.run([pdftotext, "-layout", "-enc", "UTF-8", str(path), "-"],
                                 check=False, capture_output=True, timeout=60)
            if out.returncode == 0:
                readers += 1
                pages = (out.stdout.decode("utf-8", "replace")).split("\f")
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not readers:
        raise BookError("no_pdf_reader")
    pages = [p.replace("\x00", "") for p in pages]
    locators = [(f"p.{i}", p) for i, p in enumerate(pages, 1) if p.strip()]
    if not locators:
        raise BookError("scanned_pdf")
    return locators


def _pdf_pypdf(path: Path) -> list[str] | None:
    """None if pypdf is not importable (it is a declared dependency, so this means a broken install)."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(path))
    except Exception as e:
        raise BookError("bad_pdf") from e
    out = []
    for page in reader.pages:
        try:
            out.append(page.extract_text() or "")
        except Exception:
            out.append("")
    return out


def _which(name: str) -> str | None:
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = Path(d) / name
        if os.name == "nt" and not p.suffix:
            p = p.with_suffix(".exe")
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


_HREF = re.compile(r"href=['\"]([^'\"]+)['\"]", re.I)
_BODY = re.compile(r"(?is)<body[^>]*>(.*)</body>")


def _epub(path: Path) -> list[tuple[str, str]]:
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise BookError("bad_epub") from e
    try:
        names = set(z.namelist())
        opf = _epub_opf(z, names)
        docs = _epub_spine(z, opf, names) or [n for n in names if n.lower().endswith((".xhtml", ".html", ".htm", ".xml"))]
        out = []
        for i, name in enumerate(docs, 1):
            try:
                raw = z.read(name).decode("utf-8", "replace")
            except KeyError:
                continue
            text = _html_text(raw)
            if text.strip():
                title = _html_title(raw) or Path(name).stem
                out.append((f"ch.{i} {title}"[:80], text))
        if not out:
            raise BookError("empty")
        return out
    finally:
        z.close()


def _epub_opf(z: zipfile.ZipFile, names: set[str]) -> str | None:
    if "META-INF/container.xml" in names:
        try:
            root = ET.fromstring(z.read("META-INF/container.xml"))
            for el in root.iter():
                if el.tag.endswith("rootfile") and el.attrib.get("full-path"):
                    return el.attrib["full-path"]
        except ET.ParseError:
            pass
    return next((n for n in names if n.lower().endswith(".opf")), None)


def _epub_spine(z: zipfile.ZipFile, opf: str | None, names: set[str]) -> list[str]:
    if not opf:
        return []
    try:
        root = ET.fromstring(z.read(opf))
    except (KeyError, ET.ParseError):
        return []
    ids = {el.attrib.get("id"): el.attrib.get("href") for el in root.iter() if el.tag.endswith("item")}
    base = str(Path(opf).parent).replace("\\", "/").rstrip(".")
    out = []
    for itemref in root.iter():
        if not itemref.tag.endswith("itemref"):
            continue
        href = ids.get(itemref.attrib.get("idref") or "")
        if not href:
            continue
        path = href if not base or base == "." else f"{base}/{href}"
        path = os.path.normpath(path).replace("\\", "/")
        if path in names:
            out.append(path)
    return out


def _html_title(raw: str) -> str:
    m = re.search(r"(?is)<(?:title|h1)[^>]*>(.*?)</(?:title|h1)>", raw)
    return _html_text(m.group(1)) if m else ""


def _html_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    body = _BODY.search(raw)
    raw = body.group(1) if body else raw
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?i)</(p|div|h[1-6]|li|tr|section|article|blockquote)>", "\n", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return _WS.sub(" ", html.unescape(raw)).strip()


# ---------------------------------------------------------------- reference lists

# A paper's bibliography matches almost any query on names, years and "arXiv", so it used to crowd the top hits
# (a search for "agent memory" returned four reference-list chunks out of six). A chunk that reads like a
# reference list is demoted in keyword search and left out of the vector index. It stays stored: a question
# about a citation can still reach it. In-text citations such as "(Yao et al., 2023)" are prose and do not count.
REF_DEMOTE = 0.15
REF_MIN_CHARS, REF_MIN_DENSITY, REF_MIN_CAPS = 150, 3.0, 0.45
_REF_PAREN = re.compile(r"\([^()]{0,200}\)")
_REF_SIGNALS = (
    re.compile(r"arXiv(?: preprint)?[: ]?\s*(?:abs/)?\d{4}\.\d{4,5}|\babs/\d{4}\.\d{4,5}", re.I),
    re.compile(r"\bdoi[:\s]|doi\.org/", re.I),
    re.compile(r"\bet al\.", re.I),
    re.compile(r"\bProceedings of\b|\bCoRR\b|\b[Pp]reprint\b"),
    re.compile(r"\b(?:19|20)\d{2}[a-z]?[.,;:]"),
    re.compile(r"\[\d{1,3}\]"),
)
_REF_WORD = re.compile(r"[A-Za-z][A-Za-z'-]*")


def looks_like_references(text: str) -> bool:
    """True when a chunk is mostly a bibliography: many citation marks per 1000 characters AND mostly
    capitalised words (author names, titles). Ordinary prose, Arabic text and in-text citations stay False."""
    t = _REF_PAREN.sub(" ", text or "")
    if len(t.strip()) < REF_MIN_CHARS:
        return False
    marks = sum(len(p.findall(t)) for p in _REF_SIGNALS)
    words = _REF_WORD.findall(t)
    if not words:
        return False
    caps = sum(1 for w in words if w[0].isupper()) / len(words)
    return marks * 1000 / len(t) >= REF_MIN_DENSITY and caps >= REF_MIN_CAPS


# ---------------------------------------------------------------- chunking

@dataclass
class Chunk:
    book_id: str
    title: str
    locator: str
    text: str
    ordinal: int


def chunk_pages(pages: list[tuple[str, str]], *, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[tuple[str, str]]:
    from .chunking import is_structured, structural_chunks
    out: list[tuple[str, str]] = []
    for loc, text in pages:
        if is_structured(text):           # headings / lists: cut at headings and between list items
            parts = structural_chunks(text, size=size, overlap=overlap)
            out += [(f"{loc} #{n}" if len(parts) > 1 else loc, p) for n, p in enumerate(parts, 1)]
            continue
        t = _WS.sub(" ", text).strip()
        if not t:
            continue
        if len(t) <= size:
            out.append((loc, t))
            continue
        i, part = 0, 1
        while i < len(t):
            piece = t[i: i + size]
            # break on a space when we can, so we don't split a word
            if i + size < len(t):
                cut = piece.rfind(" ")
                if cut > size // 2:
                    piece = piece[:cut]
            out.append((f"{loc} #{part}" if part > 1 or i + len(piece) < len(t) else loc, piece.strip()))
            if i + len(piece) >= len(t):
                break
            i += max(1, len(piece) - overlap)
            part += 1
    return out


# ---------------------------------------------------------------- BM25

class BM25:
    """Okapi BM25 over a frozen list of token lists. k1=1.5, b=0.75."""

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.docs, self.k1, self.b = docs, k1, b
        self.N = len(docs) or 1
        self.avg = sum(len(d) for d in docs) / self.N
        df: dict[str, int] = {}
        for d in docs:
            for t in set(d):
                df[t] = df.get(t, 0) + 1
        self.idf = {t: math.log(1 + (self.N - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        out = [0.0] * len(self.docs)
        for i, d in enumerate(self.docs):
            if not d:
                continue
            tf: dict[str, int] = {}
            for t in d:
                tf[t] = tf.get(t, 0) + 1
            s, dl = 0.0, len(d)
            for t in query:
                f = tf.get(t, 0)
                if not f:
                    continue
                idf = self.idf.get(t, 0.0)
                s += idf * (f * (self.k1 + 1)) / (f + self.k1 * (1 - self.b + self.b * dl / self.avg))
            out[i] = s
        return out


# ---------------------------------------------------------------- store

@dataclass
class BookMeta:
    id: str
    title: str
    filename: str
    kind: str
    sha256: str
    bytes: int
    chars: int
    pages: int
    chunks: int
    added_at: str
    origin: str = "local"          # legacy: kept equal to added_by for old readers
    added_by: str = ""             # claude | telegram | cli | local
    source_kind: str = "file"      # file | url | user_text | model_written
    source_url: str = ""


@dataclass
class Hit:
    book_id: str
    title: str
    locator: str
    text: str
    score: float
    ordinal: int
    basis: str = "file"            # source_kind of the source (or "note" / "url" for facts and fetches)
    url: str = ""                  # source_url of the source (a preprint's arxiv.org/abs link)


class Library:
    def __init__(self, root: Path | str = DEFAULT_ROOT):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        self.db_path = self.root / "index.sqlite3"
        self._db = sqlite3.connect(self.db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS books (
                  id TEXT PRIMARY KEY, title TEXT, filename TEXT, kind TEXT, sha256 TEXT UNIQUE,
                  bytes INTEGER, chars INTEGER, pages INTEGER, chunks INTEGER, added_at TEXT,
                  origin TEXT NOT NULL DEFAULT 'local'
                );
                CREATE TABLE IF NOT EXISTS chunks (
                  book_id TEXT, ordinal INTEGER, locator TEXT, text TEXT,
                  PRIMARY KEY (book_id, ordinal)
                );
                """
            )
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(books)").fetchall()}
            if "origin" not in cols:
                self._db.execute("ALTER TABLE books ADD COLUMN origin TEXT NOT NULL DEFAULT 'local'")
                self._db.commit()
            # provenance split (no data loss: origin is kept, the new columns are derived from it)
            if "added_by" not in cols:
                self._db.execute("ALTER TABLE books ADD COLUMN added_by TEXT NOT NULL DEFAULT ''")
                self._db.execute("UPDATE books SET added_by = origin WHERE added_by = ''")
            if "source_kind" not in cols:
                self._db.execute("ALTER TABLE books ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'file'")
                # inline text added through add_text() was stored as 'note.md'; its author is unknown -> user_text
                self._db.execute("UPDATE books SET source_kind = 'user_text' WHERE filename = 'note.md'")
            if "source_url" not in cols:
                self._db.execute("ALTER TABLE books ADD COLUMN source_url TEXT NOT NULL DEFAULT ''")
            self._db.commit()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        self._index: BM25 | None = None
        self._chunks: list[Chunk] = []
        self._refs: list[bool] = []
        self._reload()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _run(self, sql, args=(), fetch=None):
        with self._lock:
            cur = self._db.execute(sql, args)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            self._db.commit()
            return None

    def _reload(self) -> None:
        rows = self._run("SELECT book_id, title, locator, text, ordinal FROM chunks "
                         "JOIN books ON books.id = chunks.book_id ORDER BY book_id, ordinal", fetch="all") or []
        self._chunks = [Chunk(r["book_id"], r["title"], r["locator"], r["text"], r["ordinal"]) for r in rows]
        meta = self._run("SELECT id, source_kind, source_url FROM books", fetch="all") or []
        self._basis = {r["id"]: r["source_kind"] or "file" for r in meta}
        self._urls = {r["id"]: r["source_url"] or "" for r in meta}
        self._fp = {k: v for k, v in getattr(self, "_fp", {}).items() if k in self._basis}
        self._refs = [looks_like_references(c.text) for c in self._chunks]
        self._index = BM25([tokens(c.text) for c in self._chunks]) if self._chunks else None

    def list(self) -> list[BookMeta]:
        rows = self._run("SELECT * FROM books ORDER BY added_at", fetch="all") or []
        return [BookMeta(**dict(r)) for r in rows]

    def get(self, book_id: str) -> BookMeta | None:
        r = self._run("SELECT * FROM books WHERE id=?", (book_id,), fetch="one")
        return BookMeta(**dict(r)) if r else None

    def add(self, path: Path, filename: str, *, title: str | None = None, max_bytes: int = TELEGRAM_MAX_BYTES,
            origin: str = "local", added_by: str | None = None, source_kind: str = "file",
            source_url: str = "") -> BookMeta:
        if source_kind not in SOURCE_KINDS:
            raise BookError("bad_source_kind")
        added_by = (added_by or origin or "local")[:20]
        size = path.stat().st_size
        if size > max_bytes:
            raise BookError("too_large")
        if size <= 0:
            raise BookError("empty")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if self._run("SELECT id FROM books WHERE sha256=?", (digest,), fetch="one"):
            raise BookError("duplicate")
        existing = self.list()
        if len(existing) >= MAX_BOOKS:
            raise BookError("library_full")
        pages, kind = extract(path, filename)
        chunks = chunk_pages(pages)
        chars = sum(len(t) for _, t in chunks)
        if chars > MAX_EXTRACTED_CHARS:
            raise BookError("too_long")
        if sum(b.chars for b in existing) + chars > MAX_LIBRARY_CHARS:
            raise BookError("library_full")
        if not chunks:
            raise BookError("empty")
        dup = self.find_same_text(chunks)
        if dup:
            raise DuplicateText(dup)
        stem = Path(filename).stem or "book"
        meta = BookMeta(id=new_id(title or stem, digest), title=(title or stem)[:180], filename=_safe_name(filename),
                        kind=kind, sha256=digest, bytes=size, chars=chars, pages=len(pages), chunks=len(chunks),
                        added_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), origin=added_by,
                        added_by=added_by, source_kind=source_kind, source_url=(source_url or "")[:500])
        dest = self.root / f"{meta.id}.bin"
        data = path.read_bytes()
        dest.write_bytes(data)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        try:
            with self._lock:
                self._db.execute(
                    "INSERT INTO books(id,title,filename,kind,sha256,bytes,chars,pages,chunks,added_at,origin,"
                    "added_by,source_kind,source_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (meta.id, meta.title, meta.filename, meta.kind, meta.sha256, meta.bytes, meta.chars,
                     meta.pages, meta.chunks, meta.added_at, meta.origin, meta.added_by, meta.source_kind,
                     meta.source_url))
                self._db.executemany(
                    "INSERT INTO chunks(book_id,ordinal,locator,text) VALUES(?,?,?,?)",
                    [(meta.id, i, loc, text) for i, (loc, text) in enumerate(chunks, 1)])
                self._db.commit()
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        self._reload()
        return meta

    def rechunk(self, book_id: str | None = None) -> dict[str, int]:
        """Re-cut stored sources with the current chunker, from the original file kept as <id>.bin.
        Local only (no sync push, no network). Returns {book_id: new chunk count}; sources whose original
        file is missing (e.g. received from another device) are skipped."""
        done: dict[str, int] = {}
        for meta in self.list():
            if book_id and meta.id != book_id:
                continue
            src = self.root / f"{meta.id}.bin"
            if not src.exists():
                continue
            try:
                pages, _ = extract(src, meta.filename or f"x.{meta.kind}")
            except BookError:
                continue
            chunks = chunk_pages(pages)
            if not chunks:
                continue
            with self._lock:
                self._db.execute("DELETE FROM chunks WHERE book_id=?", (meta.id,))
                self._db.executemany(
                    "INSERT INTO chunks(book_id,ordinal,locator,text) VALUES(?,?,?,?)",
                    [(meta.id, i, loc, text) for i, (loc, text) in enumerate(chunks, 1)])
                self._db.execute("UPDATE books SET chunks=? WHERE id=?", (len(chunks), meta.id))
                self._db.commit()
            done[meta.id] = len(chunks)
        self._reload()
        return done

    def add_text(self, title: str, text: str, *, origin: str = "claude", filename: str = "note.md",
                 source_kind: str = "user_text", source_url: str = "") -> BookMeta:
        """Ingest a titled blob of text as if it were a Markdown file."""
        body = (text or "").replace("\x00", "").strip()
        if len(body) < 20:
            raise BookError("empty")
        if len(body) > MAX_EXTRACTED_CHARS:
            raise BookError("too_long")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / _safe_name(filename if filename.endswith((".md", ".txt")) else "note.md")
            path.write_text(body, encoding="utf-8")
            return self.add(path, path.name, title=title, origin=origin, source_kind=source_kind,
                            source_url=source_url)

    def delete(self, book_id: str) -> BookMeta:
        meta = self.get(book_id)
        if meta is None:
            raise BookError("unknown_book")
        with self._lock:
            self._db.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
            self._db.execute("DELETE FROM books WHERE id=?", (book_id,))
            self._db.commit()
        (self.root / f"{book_id}.bin").unlink(missing_ok=True)
        self._reload()
        return meta

    # ---- same text under another file (e.g. a .pdf and the .txt extracted from it)
    def _fingerprint_of(self, book_id: str) -> set[int]:
        fp = self._fp.get(book_id)
        if fp is None:
            fp = fingerprint(t for _, t in self.chunks_of(book_id))
            self._fp[book_id] = fp
        return fp

    def find_same_text(self, chunks) -> BookMeta | None:
        new = fingerprint(t for _, t in chunks)
        if len(new) < FP_MIN:
            return None
        for b in self.list():
            old = self._fingerprint_of(b.id)
            if len(old) >= FP_MIN and len(new & old) / min(len(new), len(old)) >= FP_SAME:
                return b
        return None

    # ---- used by sync: export a source as chunks, and materialize one that arrived from another device
    def chunks_of(self, book_id: str) -> list[tuple[str, str]]:
        rows = self._run("SELECT locator, text FROM chunks WHERE book_id=? ORDER BY ordinal", (book_id,), fetch="all") or []
        return [(r["locator"], r["text"]) for r in rows]

    def put_remote(self, meta: BookMeta, chunks: list[tuple[str, str]]) -> bool:
        """Insert a source exactly as another device stored it. False if it (or its content) is already here."""
        if self.get(meta.id) is not None:
            return False
        if self._run("SELECT id FROM books WHERE sha256=?", (meta.sha256,), fetch="one"):
            return False
        if not chunks:
            return False
        with self._lock:
            self._db.execute(
                "INSERT INTO books(id,title,filename,kind,sha256,bytes,chars,pages,chunks,added_at,origin,"
                "added_by,source_kind,source_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (meta.id, meta.title, meta.filename, meta.kind, meta.sha256, meta.bytes, meta.chars,
                 meta.pages, len(chunks), meta.added_at, meta.origin or "local", meta.added_by or meta.origin or "local",
                 meta.source_kind if meta.source_kind in SOURCE_KINDS else "user_text", meta.source_url or ""))
            self._db.executemany(
                "INSERT INTO chunks(book_id,ordinal,locator,text) VALUES(?,?,?,?)",
                [(meta.id, i, str(loc), str(text)) for i, (loc, text) in enumerate(chunks, 1)])
            self._db.commit()
        self._reload()
        return True

    def search(self, query: str, *, k: int = TOP_K, book_id: str | None = None) -> list[Hit]:
        q = tokens(query)
        if not q or self._index is None:
            return []
        scores = self._index.scores(q)
        refs = self._refs if len(self._refs) == len(scores) else [False] * len(scores)
        scores = [s * REF_DEMOTE if r else s for s, r in zip(scores, refs)]
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        hits = []
        for i in ranked:
            if scores[i] <= 0:
                break
            c = self._chunks[i]
            if book_id and c.book_id != book_id:
                continue
            hits.append(Hit(c.book_id, c.title, c.locator, c.text, round(scores[i], 4), c.ordinal,
                            self._basis.get(c.book_id, "file"), self._urls.get(c.book_id, "")))
            if len(hits) >= k:
                break
        return hits


# ---------------------------------------------------------------- answering, grounded only in the excerpts

BOOK_ANSWER_PROMPT = (
    "You are Othman (عثمان). You are given excerpts from books the user uploaded. Answer the user's question "
    "using ONLY those excerpts. Reply with ONLY a JSON object: "
    '{"answer": "<plain text, under 700 characters>", "confidence": <number between 0.5 and 1.0>, '
    '"enough": <true if the excerpts actually contain the answer, else false>, '
    '"citations": [{"book_id": "...", "locator": "..."}]}. '
    "If the excerpts are missing the answer, or only hint at it, set enough=false, confidence<=0.5, and "
    "answer with a short 'I don't know' (or «ما بعرف» if the question is in Arabic) plus one sentence on what is missing. "
    "Never use knowledge from outside the excerpts. Never invent a page, a name, a number or a quote. "
    "When you do answer, cite every excerpt you used. Match the user's language (Palestinian/Levantine Arabic or English)."
)


@dataclass
class BookAnswer:
    answer: str
    confidence: float
    enough: bool
    citations: list[dict] = field(default_factory=list)
    hits: list[Hit] = field(default_factory=list)
    idk: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


def parse_book_answer(text: str) -> tuple[str, float, bool, list[dict]]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("no JSON object in model output")
    obj = json.loads(m.group(0))
    ans = str(obj.get("answer") or "").strip()
    conf = float(obj.get("confidence", 0.5))
    if not (0.0 <= conf <= 1.0) or not ans:
        raise ValueError("bad confidence or empty answer")
    enough = bool(obj.get("enough"))
    cites = []
    for c in obj.get("citations") or []:
        if isinstance(c, dict) and c.get("book_id") and c.get("locator"):
            cites.append({"book_id": str(c["book_id"]), "locator": str(c["locator"])})
    return ans, max(0.5, conf), enough, cites


def grounded_answer(model, question: str, hits: list[Hit], *, threshold: float = 0.55, cap: float = 0.95,
                    lang: str = "ar", memory_context: str = "",
                    calibrate_alpha: float | None = None) -> BookAnswer:
    """Answer `question` using only `hits`. Empty hits or a shy model -> IDK. Never invents."""
    idk = "ما بعرف" if lang == "ar" else "I don't know"
    from .relevance import relevant_hits
    hits = relevant_hits(question, hits)     # weak or off-topic passages never reach the answer
    if not hits:
        return BookAnswer(idk, 0.5, False, idk=True)
    from .textclean import dedupe_lines
    budget = MAX_CONTEXT_CHARS
    blocks = []
    seen_lines: set[str] = set()         # overlapping chunks repeat lines: send each line to the model once
    for h in hits:
        body = dedupe_lines(h.text, seen_lines)
        if not body.strip():
            continue
        block = f"[{h.title} | {h.locator} | id={h.book_id}]\n{body}"
        if sum(len(b) for b in blocks) + len(block) > budget:
            break
        blocks.append(block)
    lang_line = ("LANGUAGE: the question is in Arabic. Write the answer field in clear simple Arabic "
                 "(Palestinian/Levantine if it fits). Do not answer in English."
                 if lang == "ar" else
                 "LANGUAGE: the question is in English. Write the answer field in English.")
    conflicts: list[str] = []
    if memory_context:
        from . import persistent_memory as _pm
        conflicts = _pm.detect_memory_conflicts(memory_context, hits)
    conflict_part = f"\n\n{_pm.format_conflict_prompt(conflicts)}" if conflicts else ""
    mem_part = f"\n\n{memory_context}" if memory_context else ""
    user = f"{lang_line}\n\nQuestion: {question}{mem_part}{conflict_part}\n\nExcerpts:\n\n" + "\n\n".join(blocks)
    fn = getattr(model, "complete_json", None)
    if fn is None:
        return BookAnswer(idk, 0.5, False, hits=hits, idk=True)
    from .templates import ANSWER_CHARS, system_with_template, template_for
    kind, _ = template_for(question)
    limit = ANSWER_CHARS[kind]
    system = system_with_template(BOOK_ANSWER_PROMPT.replace("under 700 characters", f"under {limit} characters"),
                                  question)                 # the answer's shape follows the kind of request
    if memory_context:
        system += (
            "\nPERSISTENT MEMORY PROVIDED: You may use BOTH the Persistent Memory section and the Excerpts. "
            "Conflict precedence: live source > newest memory file > library lesson/excerpt. "
            "If Persistent Memory conflicts with an excerpt, state the conflict explicitly with dates. "
            "For pending-approval questions («شو مستني موافقتي»), answer from the «ينتظر قرار Allan» sections."
        )
    try:
        raw = fn(system, user, max_tokens=max(700, limit))
        ans, conf, enough, cites = parse_book_answer(raw)
    except Exception:
        return BookAnswer(idk, 0.5, False, hits=hits, idk=True)
    # if the model ignored the language, keep the numbers and ask it once to translate the answer
    if lang == "ar" and ans and not _mostly_arabic(ans):
        try:
            fixed = fn("Translate the 'answer' field of this JSON into simple Arabic. Keep keys, numbers, "
                       "ids and locators unchanged. Reply with ONLY the JSON object.",
                       json.dumps({"answer": ans, "confidence": conf, "enough": enough, "citations": cites},
                                  ensure_ascii=False),
                       max_tokens=700)
            a2, c2, e2, ci2 = parse_book_answer(fixed)
            if a2 and _mostly_arabic(a2):
                ans = a2
        except Exception:
            pass
    allowed = {(h.book_id, h.locator) for h in hits}
    cites = [c for c in cites if (c["book_id"], c["locator"]) in allowed] or [
        {"book_id": h.book_id, "locator": h.locator} for h in hits[:3]
    ]
    if not enough or conf < threshold:
        return BookAnswer(idk, 0.5, False, citations=cites, hits=hits, idk=True)
    basis_of = {h.book_id: getattr(h, "basis", "file") for h in hits}
    cap = basis_cap([basis_of.get(c["book_id"], "file") for c in cites], cap)
    from .request_kind import LIST, request_kind
    if request_kind(question) == LIST:      # a list or summary can silently miss items: never above 0.75
        cap = min(cap, NARRATIVE_CAP)
    ans = preprint_note([h for h in hits if any(c["book_id"] == h.book_id for c in cites)],
                        dedupe_lines(ans)[:limit + 200], lang)
    from . import calibration as _cal
    if conflicts:
        from . import persistent_memory as _pm
        ans = _pm.ensure_conflict_mentioned(ans, conflicts, lang=lang)
        cap = min(cap, _cal.UNRESOLVED_CONFLICT_CAP)
    if memory_context:                       # Allan's rule 27/12: memory figures always carry their source date
        from . import daily_memory as _dm
        ans = _dm.enforce_source_date(ans, memory_context, lang=lang)
    eff_alpha = calibrate_alpha if calibrate_alpha is not None else (_cal.MIZAN_ALPHA if memory_context else None)
    if eff_alpha is not None:
        final_conf = _cal.calibrate_confidence(conf, alpha=eff_alpha, cap=cap)
        if cap >= threshold:
            final_conf = max(threshold, final_conf)
    else:
        final_conf = min(conf, cap)
    return BookAnswer(ans, final_conf, True, citations=cites, hits=hits, idk=False)


def preprint_note(hits, answer: str, lang: str = "ar") -> str:
    """An answer resting on a preprint opens with «حسب بحث أولي لسا ما انراجع» and its link (once)."""
    urls = []
    for h in hits:
        if getattr(h, "basis", "") == "preprint":
            u = getattr(h, "url", "") or h.title
            if u not in urls:
                urls.append(u)
    if not urls:
        return answer
    note = PREPRINT_NOTE_AR if lang == "ar" else PREPRINT_NOTE_EN
    if note in answer:
        return answer
    return f"{note} ({'، '.join(urls[:3]) if lang == 'ar' else ', '.join(urls[:3])}):\n{answer}"


def format_book_answer(lang: str, result: BookAnswer, titles: dict[str, str] | None = None) -> str:
    titles = titles or {}
    if result.idk:
        head = "ما بعرف. ما لقيت إجابة كافية بهاد الكتاب." if lang == "ar" else "I don't know. I couldn't find a sufficient answer in the book."
        if result.hits:
            bits = ", ".join(f"{titles.get(h.book_id, h.title)} ({h.locator})" for h in result.hits[:3])
            extra = f"\nأقرب مقاطع دوّرت فيها: {bits}" if lang == "ar" else f"\nClosest passages I looked at: {bits}"
            return head + extra
        return head
    lines = [result.answer.strip(), ""]
    if lang == "ar":
        lines.append(f"ثقتي: {round(100 * result.confidence)}%")
        lines.append("المصدر:")
    else:
        lines.append(f"Confidence: {round(100 * result.confidence)}%")
        lines.append("Source:")
    seen = set()
    for c in result.citations:
        key = (c["book_id"], c["locator"])
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"• {titles.get(c['book_id'], c['book_id'])} — {c['locator']}")
    from .textclean import dedupe_lines
    return dedupe_lines("\n".join(lines).strip())
