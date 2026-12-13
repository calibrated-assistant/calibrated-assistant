"""Semantic (vector) search, added NEXT TO the keyword search (the owner's brief, item 8). OFF by default.

Before this module Othman searched only with keywords: BM25 over library chunks (books.Library.search), a
keyword overlap over remembered facts (notes.search), an English expansion of Arabic questions and title/entity
boosts (retrieve.search_knowledge). There were no vectors.

What this adds when OTHMAN_SEMANTIC=1:
  * a LOCAL multilingual embedding model (fastembed + ONNX Runtime on the CPU; no text leaves the machine, no cost).
    Default: sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 (384 dims, about 0.22 GB, Arabic + English).
    Override with OTHMAN_EMBED_MODEL (e.g. intfloat/multilingual-e5-small, about 0.47 GB).
  * a local store <data dir>/semantic.sqlite3: one float32 vector per library chunk, remembered fact and skill
    recipe. Similarity runs inside SQLite with sqlite-vec (vec_distance_cosine); numpy is the fallback.
  * hybrid ranking: the BM25 results stay exactly as they are; a passage the vectors find gets a bonus on top of its
    keyword score (or enters the list with only that bonus). Nothing is replaced.
  * the index updates itself: new / changed / deleted chunks, facts and recipes are noticed by content hash.

The dependencies are an optional extra (pip / uvx: calibrated-assistant[semantic]); without them, or when the flag
is off, everything works exactly as before. The calibration mode is not changed: othman_ask keeps its threshold
(0.55) and cap (0.95); only the passages it may read can differ.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
E5_SMALL = "intfloat/multilingual-e5-small"
# hybrid fusion per model: bonus = ALPHA * max(top keyword score, MIN_SCALE) * (cos - FLOOR) / (top cos - FLOOR)
# so the best vector match weighs ALPHA times the best keyword match, whatever the BM25 scale of the query. FLOOR sits above the cosine of
# unrelated questions (tuned on the 20-question eval; off-topic controls stayed below it).
TUNING = {DEFAULT_MODEL: (0.5, 0.45), E5_SMALL: (0.5, 0.83)}
MIN_SCALE = 4.0
MAX_TEXT = 2000


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_SEMANTIC", "")).strip().lower() in ("1", "true", "yes", "on")


def model_name(env=None) -> str:
    env = os.environ if env is None else env
    return (env.get("OTHMAN_EMBED_MODEL") or DEFAULT_MODEL).strip()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


class Embedder:
    """fastembed wrapper. e5 models need 'query: ' / 'passage: ' prefixes; MiniLM does not."""

    def __init__(self, name: str = DEFAULT_MODEL, cache_dir: str | None = None):
        from fastembed import TextEmbedding
        self.name = name
        self.e5 = "e5" in name.lower()
        if name == E5_SMALL and name not in {m["model"] for m in TextEmbedding.list_supported_models()}:
            from fastembed.common.model_description import ModelSource, PoolingType
            TextEmbedding.add_custom_model(model=E5_SMALL, pooling=PoolingType.MEAN, normalization=True,
                                           sources=ModelSource(hf=E5_SMALL), dim=384, model_file="onnx/model.onnx")
        self._m = TextEmbedding(name, cache_dir=cache_dir, threads=max(1, (os.cpu_count() or 2) // 2))

    def passages(self, texts: list[str]):
        pre = "passage: " if self.e5 else ""
        return list(self._m.embed([pre + t[:MAX_TEXT] for t in texts], batch_size=32))

    def query(self, text: str):
        pre = "query: " if self.e5 else ""
        return list(self._m.embed([pre + text[:MAX_TEXT]]))[0]


@dataclass
class VecHit:
    key: str
    kind: str          # chunk | note | skill
    ref: str           # book_id / note id / skill id
    locator: str
    title: str
    text: str
    ordinal: int
    cosine: float


class SemanticIndex:
    def __init__(self, path: Path | str, embedder=None, *, model: str | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.model = model or getattr(embedder, "name", DEFAULT_MODEL)
        self._embedder = embedder
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self.vec = self._load_vec()
        self._db.executescript(
            "CREATE TABLE IF NOT EXISTS items (key TEXT PRIMARY KEY, kind TEXT, ref TEXT, locator TEXT, title TEXT, "
            "text TEXT, ordinal INTEGER, sha TEXT, model TEXT, emb BLOB);"
            "CREATE INDEX IF NOT EXISTS items_kind ON items(kind);")
        self._db.commit()

    def _load_vec(self) -> bool:
        try:
            import sqlite_vec
            self._db.enable_load_extension(True)
            sqlite_vec.load(self._db)
            self._db.enable_load_extension(False)
            return True
        except Exception as e:     # numpy fallback
            log.info("sqlite-vec unavailable (%s); numpy similarity", type(e).__name__)
            return False

    @property
    def embedder(self):
        if self._embedder is None:     # the model files live next to the index, in Othman's data folder
            self._embedder = Embedder(self.model, cache_dir=str(self.path.parent / "embed-models"))
        return self._embedder

    def close(self):
        with self._lock:
            self._db.close()

    def count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM items").fetchone()[0]

    # ------------------------------------------------------------------ indexing
    def sync(self, items: list[dict], kinds: tuple[str, ...] | None = None) -> dict:
        """items: dicts with key, kind, ref, locator, title, text, ordinal. Embeds only what is new or changed.
        Only the given `kinds` are managed (an item of such a kind that is no longer in `items` is removed);
        None = every kind."""
        import numpy as np
        want = {it["key"]: it for it in items if (it.get("text") or "").strip()}
        with self._lock:
            have = {k: (s, m) for k, s, m, kd in self._db.execute("SELECT key, sha, model, kind FROM items")
                    if kinds is None or kd in kinds}
        stale = [k for k in have if k not in want]
        todo = [it for k, it in want.items() if have.get(k) != (_sha(it["text"]), self.model)]
        for i in range(0, len(todo), 64):
            batch = todo[i:i + 64]
            vecs = self.embedder.passages([b["text"] for b in batch])
            rows = [(b["key"], b["kind"], b["ref"], b.get("locator", ""), b.get("title", ""), b["text"][:MAX_TEXT],
                     int(b.get("ordinal", 0)), _sha(b["text"]), self.model,
                     np.asarray(v, dtype=np.float32).tobytes()) for b, v in zip(batch, vecs)]
            with self._lock:
                self._db.executemany("INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
                self._db.commit()
        if stale:
            with self._lock:
                self._db.executemany("DELETE FROM items WHERE key = ?", [(k,) for k in stale])
                self._db.commit()
        return {"embedded": len(todo), "removed": len(stale), "total": len(want)}

    # ------------------------------------------------------------------ search
    def search(self, query: str, k: int = 8, kinds: tuple[str, ...] | None = None,
               ref: str | None = None) -> list[VecHit]:
        import numpy as np
        if not (query or "").strip() or self.count() == 0:
            return []
        q = np.asarray(self.embedder.query(query), dtype=np.float32)
        where, args = ["model = ?"], [self.model]
        if kinds:
            where.append("kind IN (%s)" % ",".join("?" * len(kinds)))
            args += list(kinds)
        if ref:
            where.append("ref = ?")
            args.append(ref)
        cond = " AND ".join(where)
        with self._lock:
            if self.vec:
                rows = self._db.execute(
                    f"SELECT key, kind, ref, locator, title, text, ordinal, 1 - vec_distance_cosine(emb, ?) AS cos "
                    f"FROM items WHERE {cond} ORDER BY cos DESC LIMIT ?", [q.tobytes()] + args + [k]).fetchall()
            else:
                rows = self._db.execute(f"SELECT key, kind, ref, locator, title, text, ordinal, emb FROM items "
                                        f"WHERE {cond}", args).fetchall()
        if not self.vec:
            qn = q / (np.linalg.norm(q) or 1.0)
            scored = []
            for r in rows:
                v = np.frombuffer(r[7], dtype=np.float32)
                scored.append((*r[:7], float(v @ qn / (np.linalg.norm(v) or 1.0))))
            rows = sorted(scored, key=lambda r: -r[7])[:k]
        return [VecHit(r[0], r[1], r[2], r[3] or "", r[4] or "", r[5] or "", int(r[6] or 0), float(r[7])) for r in rows]


# ---------------------------------------------------------------- what gets indexed

def collect_items(library=None, notes=None, skills=None) -> list[dict]:
    items: list[dict] = []
    if library is not None:
        from .books import looks_like_references     # reference lists are not indexed (they match every query)
        for c in getattr(library, "_chunks", []) or []:
            if looks_like_references(c.text):
                continue
            items.append({"key": f"chunk:{c.book_id}:{c.ordinal}", "kind": "chunk", "ref": c.book_id,
                          "locator": c.locator, "title": c.title, "text": c.text, "ordinal": c.ordinal})
    if notes is not None:
        try:
            for n in notes.list(limit=5000):
                items.append({"key": f"note:{n.id}", "kind": "note", "ref": n.id, "locator": "note",
                              "title": n.topic or "remembered fact", "text": n.fact, "ordinal": 0})
        except Exception as e:
            log.info("notes not indexed (%s)", type(e).__name__)
    if skills is not None:
        try:
            for s in skills.list():
                items.append({"key": f"skill:{s.id}", "kind": "skill", "ref": s.id, "locator": "skill",
                              "title": s.name, "text": s.search_text(), "ordinal": 0})
        except Exception as e:
            log.info("skills not indexed (%s)", type(e).__name__)
    return items


_shared: dict[str, SemanticIndex] = {}
_shared_lock = threading.Lock()
_last_sync: dict[str, tuple] = {}


def shared_index(env=None) -> SemanticIndex | None:
    """The process-wide index when the flag is on and the extra is installed; None otherwise (keyword search only)."""
    if not enabled(env):
        return None
    from .paths import app_data_dir
    path = str(app_data_dir(env) / "semantic.sqlite3")
    with _shared_lock:
        if path not in _shared:
            try:
                import fastembed  # noqa: F401
                _shared[path] = SemanticIndex(path, model=model_name(env))
            except Exception as e:
                log.warning("semantic search unavailable (%s); keyword search only", type(e).__name__)
                return None
        return _shared[path]


def ensure_synced(index: SemanticIndex, library=None, notes=None, skills=None) -> None:
    """Re-sync when the library / notes / recipes changed since the last call (cheap fingerprint check)."""
    kinds = tuple(k for k, src in (("chunk", library), ("note", notes), ("skill", skills)) if src is not None)
    if not kinds:
        return
    fp = (len(getattr(library, "_chunks", []) or []) if library is not None else None,
          tuple(sorted(b.id for b in library.list())) if library is not None else None,
          tuple(sorted((n.id, n.fact) for n in notes.list(limit=5000))) if notes is not None else None,
          tuple(sorted((s.id, s.search_text()) for s in skills.list())) if skills is not None else None)
    key = (str(index.path), kinds)
    if _last_sync.get(key) == fp:
        return
    stats = index.sync(collect_items(library, notes, skills), kinds=kinds)
    _last_sync[key] = fp
    if stats["embedded"] or stats["removed"]:
        log.info("semantic index: %d embedded, %d removed, %d total", stats["embedded"], stats["removed"], stats["total"])


def bonus(cosine: float, model: str, top_keyword: float = 0.0, top_cosine: float = 1.0, *,
          tuning: tuple | None = None) -> float:
    alpha, floor = tuning or TUNING.get(model, TUNING[DEFAULT_MODEL])
    if cosine <= floor or top_cosine <= floor:
        return 0.0
    return round(alpha * max(top_keyword, MIN_SCALE) * (cosine - floor) / (top_cosine - floor), 4)
