"""MODULE 8 - OTHMAN AS AN MCP SERVER (so Claude can use him as a tool).

Claude (Desktop, claude.ai, the mobile app) talks to Othman through MCP, the same protocol Mizan speaks to him,
but in the other direction: here Othman is the SERVER and Claude is the client. Claude keeps its own brain; Othman
is a calibrated second opinion that says "I don't know" when he should.

Tools:
  othman_ask            a question or a yes/no claim. If local sources cover it, answers only from them (citation + IDK if not enough). Else yes/no/idk + confidence.
  othman_pool_preview   today's Mizan pool and what Othman WOULD answer (a dry run; nothing is ever submitted)
  othman_passport       his public Mizan passport, summarised
  othman_memory         remembered facts (othman_remember) plus calibration by category
  othman_about          version, model, thresholds, sources folder, write flag, public hosts, what he cannot do
  othman_analyze        break a topic/text into points with a capped confidence and a real source (or reasoning only)
  othman_inspire        generate labelled IDEAS (not facts) on a topic, optionally sparked by local sources
  othman_add_source     teach him a field: ingest inline text or a file from the allowed sources folder
  othman_list_sources   list local sources
  othman_remove_source  delete one local source
  othman_remember       store a short fact in the local notebook
  othman_update_memory  update a remembered fact
  othman_forget         delete a remembered fact

Write tools are ON by default over stdio (Claude Desktop). Over --http they are OFF unless
OTHMAN_MCP_ALLOW_WRITE=1 or --allow-write. Every write is tagged origin='claude', timestamped,
and appended to an audit log. Secret-shaped strings are refused, not stored. File paths may only
be read from the allowed sources folder (default ~/Othman/sources).

What is deliberately NOT here
  * No tool submits to the Mizan ledger, runs the practice test or issues a key. The Mizan client is wrapped
    (`telegram_bot.ReadOnlyMcp`) so only `mizan_pool`, `mizan_get_passport` and `mizan_status` exist for this server.
  * Nothing reads the Mizan key, the Telegram token, the GitHub token or any file under ~/.config or ~/.secrets.
  * Output is scrubbed of anything shaped like a secret before it leaves.

Two transports, one dispatcher (`McpDispatcher`, plain Python, unit-tested):
  * stdio (default): Claude Desktop starts this process and talks over stdin/stdout. Newline-delimited JSON-RPC.
    NOTHING else may be written to stdout; logs go to stderr.
  * Streamable HTTP (`--http`): one endpoint, POST only, stateless. Auth is a long random token, accepted either in the URL
    path (`/mcp/<token>`, for claude.ai custom connectors, which cannot send headers on every plan) or as
    `Authorization: Bearer <token>`. Rate limits, a body-size cap, an Origin check, and no access log (the path IS the secret).
    It binds to 127.0.0.1 unless told otherwise. This file never deploys anything.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from . import AGENT_NAME, DISPLAY_NAME, __version__
from .brain import build_cognition
from .config import Config, load_config
from .forecast import Unsupported
from .mcp_client import McpClient
from .memory import Memory
from .models import StubModel, build_model
from .pool import answer_pool, redact as redact_mizan
from .telegram_bot import PASSPORT_URL, ReadOnlyMcp, RedactingFilter, scrub
from .books import REAL_SOURCE_KINDS, BookError, DuplicateText, Hit, Library, format_book_answer, grounded_answer
from .retrieve import search_knowledge, reply_lang
from .rephrase import AnswerMemory, is_redo, rephrase
from .notes import AuditLog, NoteError, Notes, note_basis, refuse_secrets
from .sync import build_sync, safe_call, safe_pull
from .paths import PathError, app_data_dir, books_dir, ensure_dir, notes_path, resolve_under, sources_dir, audit_path, tasks_path
from . import tasks as taskmod
from .explore import analyze as run_analysis, inspire as run_inspiration
from .webtool import ALLOWED_HOSTS, FetchError, PublicFetcher, allowed_hosts, check_url

log = logging.getLogger(__name__)

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TOKEN_ENV = "OTHMAN_MCP_TOKEN"
WRITE_ENV = "OTHMAN_MCP_ALLOW_WRITE"
MIN_TOKEN_CHARS = 32
MAX_STATEMENT, MAX_URL, MAX_RULE = 600, 400, 600
MAX_INLINE_CHARS = 200_000
MAX_BODY_BYTES = 64 * 1024
POOL_CACHE_SECONDS = 600

INSTRUCTIONS = (
    "Othman is a calibrated second opinion. Ask him with othman_ask. If he has local sources that cover the question, "
    "he answers only from those sources, with a citation, and says idk when they are not enough. Otherwise a true/false "
    "statement goes through his calibrated yes/no brain (idk is a real answer: do not turn it into a guess). "
    "To teach him a field, add sources with othman_add_source (paste text, or a file in the allowed sources folder) and "
    "facts with othman_remember. For a structured breakdown with confidence and sources, use othman_analyze. "
    "For fresh ideas (labelled as ideas, not facts, never saved as memory) use othman_inspire. "
    "He cannot submit anything to any ledger."
)

_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
TOOLS = [
    {"name": "othman_ask", "title": "Ask Othman (calibrated yes/no)",
     "description": (
         "Ask Othman a question or a true/false claim. If he has local sources (added with othman_add_source) or remembered "
         "facts that cover it, he answers ONLY from those, with a source and page/section citation, and says idk when they "
         "are not enough. Otherwise a true/false statement is answered yes | no | idk with a calibrated confidence. "
         "idk is a real answer: relay it honestly. Optional resolution_url/resolution_rule are only for Mizan-style forecast "
         "questions that name a public source (CoinGecko, Open-Meteo, USGS, GitHub, npm, Wikimedia, ECB, mempool.space)."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["statement"], "properties": {
         "statement": {"type": "string", "minLength": 5, "maxLength": MAX_STATEMENT,
                       "description": "A declarative claim that is true or false, e.g. 'Venus is hotter than Mercury.'"},
         "resolution_url": {"type": "string", "maxLength": MAX_URL, "description": "Optional public data source URL (allowlisted hosts only)."},
         "resolution_rule": {"type": "string", "maxLength": MAX_RULE, "description": "Optional text of the rule that resolves the question."}}},
     "annotations": {**_RO, "title": "Ask Othman"}},
    {"name": "othman_pool_preview", "title": "Preview today's Mizan pool",
     "description": (
         "Dry run of today's public Mizan question pool: what Othman WOULD answer, with confidence, P(yes), evidence and the "
         "public sources read. NOTHING is submitted; the official answers on the ledger may differ. Pass question = N (1-based) "
         "for one question's full evidence and trace."),
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "question": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Optional 1-based question number for details."}}},
     "annotations": {**_RO, "title": "Preview today's pool"}},
    {"name": "othman_passport", "title": "Othman's public Mizan passport",
     "description": "Othman's public Mizan passport, summarised: version, status, answers submitted/resolved, rating metrics when available, and the public link.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
     "annotations": {**_RO, "title": "Passport"}},
    {"name": "othman_memory", "title": "Othman's long-term memory",
     "description": "Othman's memory: (1) remembered facts added with othman_remember (id, fact, topic, origin) and (2) calibration stats from resolved yes/no answers (hit rate, confidence, Brier, shrink factor).",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False, "title": "Memory"}},
    {"name": "othman_about", "title": "About Othman",
     "description": "Version, model, thresholds, where local sources live, whether write tools are enabled, the allowlisted public hosts, and what Othman cannot do.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False, "title": "About"}},
    {"name": "othman_analyze", "title": "Analyse a topic",
     "description": (
         "Break a topic, text or problem into key points. Each point has a calibrated confidence (capped at 0.95; "
         "below 0.55 is marked uncertain) and a source: a local source with a page/section, an allowlisted public URL "
         "that was fetched, or 'reasoning only'. Reasoning-only points are capped at 0.70, and the conclusion never "
         "exceeds the cap of its weakest supporting basis. Citations are never invented. The answer is written in the "
         "language of the topic (Arabic in, Arabic out). Also returns a short overall conclusion "
         "with confidence, open questions, and what evidence would change it. Use this for analysis, not for a yes/no "
         "verdict (that is othman_ask) and not for brainstorming (that is othman_inspire)."),
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "topic": {"type": "string", "minLength": 3, "maxLength": 4000, "description": "The topic, question, or text to analyse."},
         "text": {"type": "string", "minLength": 3, "maxLength": 4000, "description": "Optional extra text to analyse with the topic."}}},
     "annotations": {**_RO, "title": "Analyse"}},
    {"name": "othman_inspire", "title": "Suggest ideas (not facts)",
     "description": (
         "Generate fresh ideas or suggestions about a topic. The output is clearly labelled as IDEAS, not facts, and is "
         "never saved to Othman's memory. Each idea has a rough novelty (familiar/fresh/bold) and feasibility "
         "(easy/medium/hard) tag, not a truth-confidence. If a local source sparked an idea, it is cited. "
         "Written in the language of the topic. Default 5 ideas, max 10. Do not treat this as a calibrated answer; use othman_ask or othman_analyze for that."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["topic"], "properties": {
         "topic": {"type": "string", "minLength": 3, "maxLength": 4000, "description": "The topic to brainstorm about."},
         "n": {"type": "integer", "minimum": 1, "maximum": 10, "description": "How many ideas (default 5, max 10)."}}},
     "annotations": {**_RO, "title": "Inspire"}},
    {"name": "othman_task_list", "title": "List Othman's background tasks",
     "description": "List background tasks (id, kind, status, schedule, short result). Tasks run on the box worker; "
                    "results arrive through sync.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "status": {"type": "string", "enum": list(taskmod.STATUSES)},
         "limit": {"type": "integer", "minimum": 1, "maximum": 50}}},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False,
                     "title": "List tasks"}},
    {"name": "othman_task_status", "title": "Status and result of a task",
     "description": "Full status of one background task: step log, result text, confidence and error.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"], "properties": {
         "id": {"type": "string", "minLength": 3, "maxLength": 40}}},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False,
                     "title": "Task status"}},
]

WRITE_TOOLS = [
    {"name": "othman_add_source", "title": "Add a local source",
     "description": (
         "Teach Othman a field by adding a source to his local library. Provide EITHER text (with a title) OR path to a "
         "PDF/TXT/MD/EPUB file that already sits inside the allowed sources folder (default ~/Othman/sources; created if "
         "missing; override with OTHMAN_SOURCES_DIR). Paths outside that folder are refused. The text is chunked and "
         "indexed on this machine only (no cloud). After adding, ask with othman_ask and he will cite the source. "
         "Provenance: a file is source_kind=file. For inline text set source_kind honestly: 'user_text' (the user's own "
         "words or text they pasted), 'url' (copied from a web page; give source_url), or 'model_written' (text YOU, the "
         "assistant, composed or summarised; this is the default). Only file and url content counts as real evidence; "
         "answers resting on user_text or model_written are capped at 0.70 like inference. The same text under another "
         "file (e.g. paper.pdf and paper.txt) is refused as a duplicate."),
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "title": {"type": "string", "minLength": 1, "maxLength": 180, "description": "A short title for the source."},
         "text": {"type": "string", "minLength": 20, "maxLength": 200000, "description": "Inline text to ingest (UTF-8)."},
         "path": {"type": "string", "minLength": 1, "maxLength": 400, "description": "A file inside the allowed sources folder."},
         "source_kind": {"type": "string", "enum": ["user_text", "url", "model_written"],
                         "description": "Only with text: where the text came from (default model_written)."},
         "source_url": {"type": "string", "maxLength": 500, "description": "With source_kind=url: the https page the text came from."}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False, "title": "Add a source"}},
    {"name": "othman_list_sources", "title": "List local sources",
     "description": "List the sources in Othman's local library (id, title, kind, chunks, added_by, source_kind, source_url, added_at).",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False, "title": "List sources"}},
    {"name": "othman_remove_source", "title": "Remove a local source",
     "description": "Delete one local source by its id (from othman_list_sources). This cannot be undone.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"], "properties": {
         "id": {"type": "string", "minLength": 3, "maxLength": 80, "description": "The source id."}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False, "title": "Remove a source"}},
    {"name": "othman_remember", "title": "Remember a fact",
     "description": "Store a short fact in Othman's local notebook (not the Mizan ledger). Use this for small notes; use othman_add_source for a chapter or article. topic is an optional label. "
         "If the fact cites a paper already in the library (by arXiv id, source id or title), it is linked and counts as "
         "evidence (confidence may reach 0.95). You may also pass source_id (or cites) explicitly. Facts that cite nothing, "
         "cite a missing source, or are marked as your own inference (e.g. «استنتاج كلود») stay capped at 0.70.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["fact"], "properties": {
         "fact": {"type": "string", "minLength": 2, "maxLength": 2000},
         "topic": {"type": "string", "maxLength": 80},
         "source_id": {"type": "string", "minLength": 3, "maxLength": 80, "description": "Id of a library source this fact is taken from."},
         "cites": {"type": "string", "minLength": 3, "maxLength": 80, "description": "Same as source_id."}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False, "title": "Remember a fact"}},
    {"name": "othman_update_memory", "title": "Update a remembered fact",
     "description": "Update a fact previously stored with othman_remember, by its id (see othman_memory). "
         "You may also set or clear the linked source with source_id / cites (empty string clears the link).",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"], "properties": {
         "id": {"type": "string", "minLength": 3, "maxLength": 80},
         "fact": {"type": "string", "minLength": 2, "maxLength": 2000},
         "topic": {"type": "string", "maxLength": 80},
         "source_id": {"type": "string", "maxLength": 80, "description": "Id of a library source this fact is taken from; empty clears the link."},
         "cites": {"type": "string", "maxLength": 80, "description": "Same as source_id."}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False, "title": "Update a fact"}},
    {"name": "othman_forget", "title": "Forget a remembered fact",
     "description": "Delete one remembered fact by its id. This cannot be undone.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"], "properties": {
         "id": {"type": "string", "minLength": 3, "maxLength": 80}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False, "title": "Forget a fact"}},
]
WRITE_TOOLS += [
    {"name": "othman_task_add", "title": "Give Othman a background task",
     "description": (
         "Queue a background task. Othman's own abilities only: research (deep answer from his library and facts, with "
         "citations), think (deep reasoning), reflect (contemplation/creative insight), analyze, inspire, summarize (one "
         "source), extract_facts (one source -> memory), fetch_url (public http/https page -> library), reminder. "
         "Optional schedule in Jerusalem time, e.g. 'every day at 09:00', 'in 30 minutes', or an object "
         "{type: once|daily|weekly|interval, at|time|weekday|every_minutes}. The task runs on the box worker (the only "
         "executor) once sync carries it there; read the result later with othman_task_status. He never messages anyone "
         "but the owner, buys nothing, runs no commands and submits nothing to any ledger."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["request"], "properties": {
         "request": {"type": "string", "minLength": 2, "maxLength": 2000, "description": "The task in plain words."},
         "kind": {"type": "string", "enum": list(taskmod.KINDS), "description": "Optional; otherwise classified."},
         "source": {"type": "string", "maxLength": 200, "description": "Source id/title/arXiv id for summarize or extract_facts."},
         "url": {"type": "string", "maxLength": 500, "description": "For fetch_url."},
         "schedule": {"description": "Optional schedule (text or object)."},
         "notify_telegram": {"type": "boolean", "description": "Also push the result to the owner on Telegram (default false)."}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False,
                     "title": "Add a task"}},
    {"name": "othman_task_cancel", "title": "Cancel a background task",
     "description": "Ask the worker to cancel a task (a running task stops at its next step; a recurring task stops recurring).",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"], "properties": {
         "id": {"type": "string", "minLength": 3, "maxLength": 40}}},
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False,
                     "title": "Cancel a task"}},
]
WRITE_NAMES = {t["name"] for t in WRITE_TOOLS}


def visible_tools(allow_write: bool) -> list:
    return list(TOOLS) + (list(WRITE_TOOLS) if allow_write else [])


def writes_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(WRITE_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


TOOL_NAMES = {t["name"] for t in TOOLS} | WRITE_NAMES
EXPENSIVE = {"othman_ask", "othman_pool_preview", "othman_add_source", "othman_analyze", "othman_inspire",
             "othman_task_add"}


def _sandbox_on() -> bool:
    from .sandbox import enabled
    return enabled()


def _semantic_on() -> bool:
    from .semantic import enabled
    return enabled()


class ToolError(RuntimeError):
    """A problem the model should see (bad arguments, rate limit, upstream failure). Becomes isError=true."""


# ---------------------------------------------------------------- rate limits

class SlidingWindow:
    def __init__(self, limits: list[tuple[int, float]], clock: Callable[[], float] = time.monotonic):
        self.limits, self.clock, self._t = limits, clock, deque()
        self._lock = threading.Lock()

    def try_acquire(self) -> float:
        """0.0 if allowed (and counted); else seconds to wait."""
        with self._lock:
            now = self.clock()
            horizon = max(w for _, w in self.limits)
            while self._t and now - self._t[0] > horizon:
                self._t.popleft()
            for n, w in self.limits:
                recent = [t for t in self._t if now - t <= w]
                if len(recent) >= n:
                    return max(0.5, w - (now - recent[0]))
            self._t.append(now)
            return 0.0


def default_limits(clock=time.monotonic) -> dict[str, SlidingWindow]:
    return {"expensive": SlidingWindow([(10, 60), (100, 3600), (400, 86400)], clock),
            "cheap": SlidingWindow([(60, 60), (600, 3600)], clock),
            "write": SlidingWindow([(20, 60), (200, 3600)], clock)}


# ---------------------------------------------------------------- the service (the actual tools)

def resolve_memory_path(cfg: Config, env=None) -> str:
    env = os.environ if env is None else env
    if env.get("OTHMAN_MEMORY"):
        return env["OTHMAN_MEMORY"]
    if Path(cfg.memory_path).exists():
        return cfg.memory_path
    legacy = Path.home() / ".othman" / "memory.sqlite3"
    if legacy.exists():
        return str(legacy)
    return str(app_data_dir(env) / "memory.sqlite3")


def _clip(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _fetch_view(log_):
    return [{k: e.get(k) for k in ("url", "t", "status", "ok", "bytes", "error") if e.get(k) is not None} for e in (log_ or [])]


class OthmanService:
    def __init__(self, cfg: Config, model, memory, *, mcp_factory, fetcher_factory=PublicFetcher, now=None, clock=time.monotonic,
                 library: Library | None = None, notes: Notes | None = None, audit: AuditLog | None = None,
                 sources_root: Path | None = None, allow_write: bool = True, sync=None, tasks=None):
        self.cfg, self.model, self.memory = cfg, model, memory
        self.mcp_factory, self.fetcher_factory, self.now, self.clock = mcp_factory, fetcher_factory, now, clock
        self.library, self.notes, self.audit = library, notes, audit
        self.sources_root = Path(sources_root) if sources_root else None
        self.allow_write = allow_write
        self.sync = sync   # optional shared store (OTHMAN_SYNC); None = local only
        self.tasks = tasks  # optional TaskStore; the box worker executes, this side only queues and reads
        self._pool_cache: tuple[float, dict] | None = None
        self._last_answer = AnswerMemory()   # last source answer, for «أعد بالقالب» without a new search
        self._pool_lock = threading.Lock()

    def _brain(self):
        c = self.cfg
        return build_cognition(self.model, self.memory, critique=c.critique, risky_cap=c.risky_cap, idk_threshold=c.idk_threshold,
                               min_n=c.min_n, recall_exact=False, fetcher_factory=self.fetcher_factory, now=self.now)

    # -- othman_ask
    def ask(self, args: dict) -> dict:
        st = args.get("statement")
        if not isinstance(st, str) or not (5 <= len(st.strip()) <= MAX_STATEMENT):
            raise ToolError(f"statement must be a string of 5-{MAX_STATEMENT} characters")
        st = st.strip()
        if is_redo(st):                       # re-write the last source answer from the same excerpts
            last = self._last_answer.get("owner")
            if last is not None:
                result = rephrase(self.model, last, st, threshold=self.cfg.idk_threshold, cap=self.cfg.risky_cap)
                if not result.idk:
                    self._last_answer.put("owner", last.question, last.hits, last.lang, result.answer)
                out = self._source_reply(last.question, result, last.hits, last.lang)
                out["rephrased"] = True
                out["searched"] = False
                return out
        safe_pull(self.sync)
        sourced = self._from_sources(st)
        if sourced is not None:
            return sourced
        state: dict = {"statement": st}
        url, rule = args.get("resolution_url"), args.get("resolution_rule") or ""
        if url:
            if not isinstance(url, str) or len(url) > MAX_URL or not isinstance(rule, str) or len(rule) > MAX_RULE:
                raise ToolError("resolution_url/resolution_rule are too long or not strings")
            try:
                check_url(url)
            except FetchError as e:
                raise ToolError(f"resolution_url refused: {e}. Allowed hosts: {', '.join(sorted(allowed_hosts()))}") from None
            state["source"] = {"resolution_url": url, "resolution_rule": rule}
        t = self._brain().invoke(state)
        return self._shape(t)


    def _from_sources(self, question: str) -> dict | None:
        """If local sources or notes clearly cover the question, answer only from them. Else None."""
        used = search_knowledge(question, library=self.library, notes=self.notes,
                                model=self.model, k=8, min_note_overlap=2)
        # Short documents score lower on BM25 than long books (Telegram uses 2.0 on book-length text).
        # 1.0 still sits well above unrelated text (~0.4) and below a topical match (~1.7+).
        if not used or used[0].score < 1.0:
            return None
        lang = reply_lang(question)
        result = grounded_answer(self.model, question, used, threshold=self.cfg.idk_threshold,
                                 cap=self.cfg.risky_cap, lang=lang)
        if not result.idk:
            self._last_answer.put("owner", question, result.hits or used, lang, result.answer)
        return self._source_reply(question, result, used, lang)

    def _source_reply(self, question: str, result, used, lang: str) -> dict:
        titles = {b.id: b.title for b in (self.library.list() if self.library else [])}
        for h in used:
            if str(h.book_id).startswith("note:"):
                titles[h.book_id] = h.title
        return {
            "mode": "source",
            "question": question,
            "answer": "idk" if result.idk else "source",
            "text": result.answer,
            "confidence": None if result.idk else round(float(result.confidence), 3),
            "idk": result.idk,
            "idk_threshold": self.cfg.idk_threshold,
            "citations": result.citations,
            "evidence": result.answer if not result.idk else "the local sources were not enough",
            "formatted": format_book_answer(lang, result, titles),
            "agent_version": __version__,
            "model": getattr(self.model, "name", "?"),
        }

    _BOOK_ERR = {
        "too_large": "the file is larger than the 20 MB limit",
        "unsupported_type": "only PDF, TXT, MD and EPUB are accepted",
        "scanned_pdf": "this PDF has no text layer (a scan); export a text PDF or send TXT/MD",
        "empty": "no text was found",
        "duplicate": "this source is already in the library",
        "library_full": "the library is full",
        "too_long": "the extracted text is too long",
        "undecodable": "the file could not be decoded as text",
        "no_pdf_reader": "no PDF reader is installed (pypdf is missing); reinstall calibrated-assistant",
        "bad_pdf": "the PDF could not be opened (damaged or encrypted)",
        "bad_source_kind": "unknown source_kind",
    }

    def add_source(self, args: dict) -> dict:
        if self.library is None:
            raise ToolError("the local library is not available")
        title = (args.get("title") or "").strip()
        text, path = args.get("text"), args.get("path")
        has_text = isinstance(text, str) and bool(text.strip())
        has_path = isinstance(path, str) and bool(path.strip())
        if has_text and has_path:
            raise ToolError("give either text or path, not both")
        if not has_text and not has_path:
            raise ToolError("give text (with a title) or a path inside the allowed sources folder")
        try:
            if has_text:
                if not title:
                    raise ToolError("title is required when adding inline text")
                if len(text) > MAX_INLINE_CHARS:
                    raise ToolError(f"text must be at most {MAX_INLINE_CHARS} characters")
                refuse_secrets(title)
                refuse_secrets(text)
                kind = args.get("source_kind") or "model_written"
                url = (args.get("source_url") or "").strip()
                if kind not in ("user_text", "url", "model_written"):
                    raise ToolError("source_kind must be user_text, url or model_written")
                if kind == "url" and not url.startswith("https://"):
                    raise ToolError("source_kind=url needs source_url (an https address)")
                if kind != "url" and url:
                    raise ToolError("source_url is only for source_kind=url")
                meta = self.library.add_text(title, text, origin="claude", source_kind=kind, source_url=url)
            else:
                if args.get("source_kind") or args.get("source_url"):
                    raise ToolError("source_kind/source_url are only for inline text; a file is always source_kind=file")
                if self.sources_root is None:
                    raise ToolError("no sources folder is configured")
                if title:
                    refuse_secrets(title)
                src = resolve_under(self.sources_root, path)
                if not src.is_file():
                    raise ToolError("file not found in the allowed sources folder")
                meta = self.library.add(src, src.name, title=title or src.stem, origin="claude")
        except ToolError:
            raise
        except DuplicateText as e:
            raise ToolError(f"the same text is already in the library as '{e.existing.title}' (id {e.existing.id}). "
                            "To replace it, remove that id with othman_remove_source first, then add this one.") from None
        except (BookError, PathError, NoteError) as e:
            raise ToolError(self._BOOK_ERR.get(str(e), str(e))) from None
        safe_call(self.sync, "source_put", meta)
        if self.audit:
            self.audit.append("add_source", origin="claude", id=meta.id, title=meta.title, kind=meta.kind, chunks=meta.chunks,
                              source_kind=meta.source_kind)
        return {"ok": True, "id": meta.id, "title": meta.title, "kind": meta.kind, "chunks": meta.chunks,
                "origin": meta.origin, "added_by": meta.added_by, "source_kind": meta.source_kind,
                "source_url": meta.source_url or None, "added_at": meta.added_at,
                "how_to_ask": "Ask with othman_ask; Othman will cite this source when it applies."}

    def list_sources(self, args: dict) -> dict:
        safe_pull(self.sync)
        books = self.library.list() if self.library else []
        return {"count": len(books), "sources_folder": str(self.sources_root) if self.sources_root else None,
                "sources": [{"id": b.id, "title": b.title, "kind": b.kind, "chunks": b.chunks,
                             "origin": getattr(b, "origin", "local"), "added_by": b.added_by or b.origin,
                             "source_kind": b.source_kind, "source_url": b.source_url or None,
                             "counts_as_evidence": b.source_kind in REAL_SOURCE_KINDS, "added_at": b.added_at,
                             "chars": b.chars} for b in books]}

    def remove_source(self, args: dict) -> dict:
        sid = args.get("id")
        if not isinstance(sid, str) or not sid.strip():
            raise ToolError("id is required")
        if self.library is None:
            raise ToolError("the local library is not available")
        try:
            meta = self.library.delete(sid.strip())
        except BookError:
            raise ToolError("unknown source id") from None
        safe_call(self.sync, "source_del", meta.id)
        if self.audit:
            self.audit.append("remove_source", origin="claude", id=meta.id, title=meta.title)
        return {"ok": True, "removed": meta.id, "title": meta.title}

    def remember(self, args: dict) -> dict:
        if self.notes is None:
            raise ToolError("the notebook is not available")
        fact, topic = args.get("fact"), args.get("topic") or ""
        if not isinstance(fact, str):
            raise ToolError("fact is required")
        try:
            note = self.notes.add(fact, topic=str(topic), origin="claude",
                                 cites=str(args.get("source_id") or args.get("cites") or ""),
                                 library=self.library)
        except NoteError as e:
            raise ToolError(str(e)) from None
        safe_call(self.sync, "note_put", note)
        if self.audit:
            self.audit.append("remember", origin="claude", id=note.id, topic=note.topic)
        return {"ok": True, **note.to_dict()}

    def update_memory(self, args: dict) -> dict:
        if self.notes is None:
            raise ToolError("the notebook is not available")
        nid = args.get("id")
        if not isinstance(nid, str) or not nid.strip():
            raise ToolError("id is required")
        if args.get("fact") is None and args.get("topic") is None and "source_id" not in args and "cites" not in args:
            raise ToolError("give a new fact, a topic, or a source_id/cites link")
        try:
            kw = {}
            if "source_id" in args or "cites" in args:
                kw["cites"] = str(args.get("source_id") if args.get("source_id") is not None else args.get("cites") or "")
            note = self.notes.update(nid.strip(), fact=args.get("fact"), topic=args.get("topic"),
                                     library=self.library, **kw)
        except NoteError as e:
            raise ToolError("unknown note id" if str(e) == "unknown_note" else str(e)) from None
        safe_call(self.sync, "note_put", note)
        if self.audit:
            self.audit.append("update_memory", origin="claude", id=note.id, topic=note.topic)
        return {"ok": True, **note.to_dict()}

    def forget(self, args: dict) -> dict:
        if self.notes is None:
            raise ToolError("the notebook is not available")
        nid = args.get("id")
        if not isinstance(nid, str) or not nid.strip():
            raise ToolError("id is required")
        try:
            note = self.notes.forget(nid.strip())
        except NoteError:
            raise ToolError("unknown note id") from None
        safe_call(self.sync, "note_del", note.id)
        if self.audit:
            self.audit.append("forget", origin="claude", id=note.id)
        return {"ok": True, "forgotten": note.id, "fact": note.fact}

    def _shape(self, t: dict) -> dict:
        f, first = t.get("final") or {}, t.get("first") or {}
        ans = f.get("answer", "idk")
        out = {"statement": t.get("statement"), "answer": ans,
               "confidence": None if ans == "idk" else round(float(f.get("confidence", 0.5)), 3),
               "idk_threshold": self.cfg.idk_threshold, "source": t.get("first_source"),
               "evidence": _clip(first.get("rationale") or (t.get("forecast") or {}).get("error") or "", 600),
               "trace": [_clip(x, 220) for x in (f.get("trace") or [])[:8]],
               "fetch_log": _fetch_view(t.get("fetch_log")), "failures": [_clip(x, 200) for x in (t.get("failures") or [])][:5],
               "agent_version": __version__, "model": getattr(self.model, "name", "?")}
        if ans == "idk" and first.get("answer") in ("yes", "no"):
            out["lean"] = {"answer": first["answer"], "confidence": round(float(first.get("confidence", 0.5)), 3)}
        p = (t.get("forecast") or {}).get("p_yes")
        if p is not None:
            out["p_yes"] = round(float(p), 4)
        if getattr(self.model, "is_stub", False):
            out["note"] = "No language model is configured on this server: only calculations and Mizan-style public-source forecasts can be answered; everything else is idk."
        return out

    # -- othman_pool_preview
    def pool_record(self) -> dict:
        with self._pool_lock:
            if self._pool_cache and self.clock() - self._pool_cache[0] < POOL_CACHE_SECONDS:
                return self._pool_cache[1]
            mcp = ReadOnlyMcp(self.mcp_factory())
            try:
                mcp.initialize()
                rec = redact_mizan(answer_pool(mcp, self._brain(), submit=False))
            finally:
                mcp.close()
            self._pool_cache = (self.clock(), rec)
            return rec

    def pool_preview(self, args: dict) -> dict:
        n = args.get("question")
        if n is not None and (not isinstance(n, int) or isinstance(n, bool) or n < 1):
            raise ToolError("question must be a positive integer")
        try:
            rec = self.pool_record()
        except Exception as e:
            raise ToolError(f"could not read the Mizan pool right now ({type(e).__name__})") from None
        rows = rec.get("answers") or []
        base = {"day": rec.get("day"), "dry_run": True, "submitted": False, "count": len(rows),
                "note": "Dry run only: nothing was sent. The official answers on the ledger may differ."}
        if rows and all(r.get("skipped") for r in rows):
            base["note"] += " Every question in this pool is already closed, so there is nothing left to answer today."
        def view(i, r, full):
            a = (r.get("answer") or "idk").lower()
            d = {"number": i, "question_id": r.get("question_id"), "question": _clip(r.get("question") or "", 500), "status": r.get("status"),
                 "closes_at": r.get("closes_at"), "answer": a, "confidence": r.get("confidence"), "p_yes": r.get("p_yes"),
                 "source": r.get("first_source"), "skipped": r.get("skipped")}
            if full:
                d.update(evidence=_clip(r.get("evidence") or "", 700), trace=[_clip(x, 220) for x in (r.get("trace") or [])[:8]],
                         fetch_log=_fetch_view(r.get("fetch_log")), failures=[_clip(x, 200) for x in (r.get("failures") or [])][:5])
            return {k: v for k, v in d.items() if v is not None or k in ("confidence", "p_yes")}
        if n is not None:
            if n > len(rows):
                raise ToolError(f"there is no question {n}; the pool has {len(rows)}")
            base["question"] = view(n, rows[n - 1], True)
        else:
            base["questions"] = [view(i, r, False) for i, r in enumerate(rows[:30], 1)]
        return base

    # -- othman_passport
    def passport(self, args: dict) -> dict:
        mcp = ReadOnlyMcp(self.mcp_factory())
        try:
            mcp.initialize()
            data = mcp.call_tool("mizan_get_passport", {"agent_id": AGENT_NAME})
        except Exception as e:
            raise ToolError(f"could not read the passport right now ({type(e).__name__})") from None
        finally:
            mcp.close()
        cur = data.get("current") or {}
        ov = cur.get("overall") or {}
        metrics = {k: ov.get(k) for k in ("accuracy", "brier", "log_loss", "expected_calibration_error", "coverage", "selective_risk",
                                          "mean_confidence", "calibration_gap", "idk_resolved", "idk_justified", "overconfident_wrong", "points")
                   if ov.get(k) is not None}
        return {"agent_id": AGENT_NAME, "passport_url": PASSPORT_URL, "version": data.get("current_version") or cur.get("agent_version"),
                "status": cur.get("status") or ov.get("status"), "submitted": ov.get("submitted", 0), "resolved": ov.get("resolved", 0),
                "min_resolved_for_rating": ov.get("min_for_rated", 50), "metrics": metrics,
                "first_submitted_at": cur.get("first_submitted_at"), "last_submitted_at": cur.get("last_submitted_at")}

    # -- othman_memory
    def memory_view(self, args: dict) -> dict:
        safe_pull(self.sync)
        if self.memory is None:
            out = {"enabled": False, "note": "calibration memory is disabled"}
            if self.notes is not None:
                out.update(self._facts_view())
            return out
        ov = self.memory.stats(None)
        def row(st):
            cal = self.memory.calibration_for(st.category, min_n=self.cfg.min_n)
            return {"category": st.category, "n": st.n, "hits": st.hits, "hit_rate": round(st.hit_rate, 3),
                    "mean_confidence": round(st.mean_confidence, 3), "brier": round(st.mean_brier, 4),
                    "shrink_factor": round(cal.factor, 3), "basis": _clip(cal.basis, 200)}
        out = {"enabled": True, "resolved_answers": ov.n, "min_n_before_adjusting": self.cfg.min_n}
        if ov.n:
            out["overall"] = row(ov)
        out["categories"] = [row(c) for c in self.memory.all_category_stats()[:12]]
        if not ov.n:
            out["note"] = "No resolved answers yet, so memory does not adjust confidence."
        if self.notes is not None:
            out.update(self._facts_view())
        return out

    def _facts_view(self) -> dict:
        notes = self.notes.list(limit=200)
        if self.library is not None:
            self.notes.backfill_cites(self.library)
            notes = self.notes.list(limit=200)
        books = {b.id: b for b in (self.library.list() if self.library else [])}
        facts = []
        linked = 0
        for n in notes:
            d = n.to_dict()
            b = books.get(n.cites) if n.cites else None
            if b is not None:
                d["cited_source"] = {"id": b.id, "title": b.title, "source_kind": b.source_kind}
                d["counts_as_evidence"] = b.source_kind in REAL_SOURCE_KINDS
                if d["counts_as_evidence"]:
                    linked += 1
            else:
                d["cited_source"] = None
                d["counts_as_evidence"] = False
            facts.append(d)
        return {"facts": facts, "facts_count": self.notes.count(),
                "facts_linked": linked, "facts_capped": self.notes.count() - linked}


    # -- othman_analyze / othman_inspire (read-only; allowed on --http)
    def _topic(self, args: dict) -> str:
        parts = [args.get("topic"), args.get("text")]
        topic = "\n\n".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
        if len(topic) < 3:
            raise ToolError("give a topic or some text (at least 3 characters)")
        if len(topic) > 4000:
            raise ToolError("topic/text must be at most 4000 characters")
        return topic

    def analyze(self, args: dict) -> dict:
        topic = self._topic(args)
        safe_pull(self.sync)
        result = run_analysis(self.model, topic, library=self.library, notes=self.notes,
                              fetcher_factory=self.fetcher_factory, threshold=self.cfg.idk_threshold,
                              cap=self.cfg.risky_cap)
        out = result.to_dict()
        out["agent_version"] = __version__
        out["model"] = getattr(self.model, "name", "?")
        return out

    def inspire(self, args: dict) -> dict:
        topic = args.get("topic")
        if not isinstance(topic, str) or len(topic.strip()) < 3:
            raise ToolError("topic is required")
        n = args.get("n", 5)
        safe_pull(self.sync)
        result = run_inspiration(self.model, topic.strip(), n=n, library=self.library, notes=self.notes)
        out = result.to_dict()
        out["agent_version"] = __version__
        out["model"] = getattr(self.model, "name", "?")
        return out

    # -- othman_about
    def about(self, args: dict) -> dict:  # noqa: C901
        return {"name": DISPLAY_NAME, "agent_id": AGENT_NAME, "version": __version__, "model": getattr(self.model, "name", "?"),
                "model_is_stub": bool(getattr(self.model, "is_stub", False)), "idk_threshold": self.cfg.idk_threshold,
                "confidence_cap": self.cfg.risky_cap, "read_only": not bool(getattr(self, "allow_write", True)),
                "writes_enabled": bool(getattr(self, "allow_write", True)),
                "sources_folder": str(self.sources_root) if self.sources_root else None,
                "sync": self.sync.status() if self.sync is not None else {"enabled": False},
                "data_dir": str(app_data_dir()),
                "public_hosts_read": sorted(allowed_hosts()),
                "modes": {"calibration": "othman_ask (role never applied)", "expert": "othman_analyze, research, think",
                          "inspiration": "othman_inspire, reflect (tagged ideas, not facts)"},
                "sandbox_enabled": _sandbox_on(), "semantic_search": _semantic_on(),
                "tools": sorted(t["name"] for t in visible_tools(bool(getattr(self, "allow_write", True)))),
                "public_base_url": (os.environ.get("OTHMAN_PUBLIC_BASE_URL") or "").rstrip("/") or None,
                "cannot": ["submit answers to the Mizan ledger", "run the Mizan practice test", "issue or read API keys"],
                "how_to_teach": "To teach Othman a field, add sources with othman_add_source (text or a file in the sources folder), then ask with othman_ask.",
                "how_to_read_an_answer": "If mode is source, the answer is quoted from a local source with a citation (idk when the sources are not enough). Otherwise answer is yes, no or idk; confidence is the probability the answer is correct (null for idk)."}

    # -- background tasks
    def _task_store(self):
        if self.tasks is None:
            raise ToolError("tasks are not available on this server")
        return self.tasks

    def task_add(self, args: dict) -> dict:
        store = self._task_store()
        req = args.get("request")
        if not isinstance(req, str) or len(req.strip()) < 2:
            raise ToolError("request is required")
        from .retrieve import reply_lang
        kind = args.get("kind")
        plan = taskmod.plan_task(self.model, req) if kind not in taskmod.KINDS else \
            {"kind": kind, "topic": req, "source": "", "url": "", "schedule": taskmod.parse_schedule(req)}
        if plan["kind"] == "refuse":
            raise ToolError("outside Othman's abilities (no messaging others, no spending, no commands, no ledger)")
        for k in ("source", "url"):
            if isinstance(args.get(k), str) and args[k].strip():
                plan[k] = args[k].strip()
        if "schedule" in args:
            plan["schedule"] = taskmod.normalize_schedule(args.get("schedule"))
            if args.get("schedule") and plan["schedule"] is None:
                raise ToolError("could not understand the schedule")
        params = {k: plan.get(k) for k in ("topic", "source", "url") if plan.get(k)}
        try:
            t = store.add(plan["kind"], req, params=params, lang=reply_lang(req), created_by="claude",
                          schedule=plan.get("schedule"), notify=bool(args.get("notify_telegram", False)))
        except taskmod.TaskError as e:
            raise ToolError("daily task limit reached" if str(e) == "daily_cap" else str(e)) from None
        safe_call(self.sync, "task_put", t)
        if self.audit:
            self.audit.append("task_add", origin="claude", task=t.id, kind=t.kind, scheduled=bool(t.schedule))
        out = {"ok": True, **t.view(full=False)}
        out["note"] = ("queued; the box worker runs it after sync, check othman_task_status" if self.sync is not None
                       else "queued locally, but sync is off here, so the box worker cannot see it; turn on sync")
        return out

    def task_list(self, args: dict) -> dict:
        store = self._task_store()
        safe_pull(self.sync)
        st = args.get("status") if args.get("status") in taskmod.STATUSES else None
        limit = max(1, min(int(args.get("limit") or 20), 50))
        rows = store.list(status=st, limit=limit)
        return {"tasks": [t.view() for t in rows], "count": store.count()}

    def task_status(self, args: dict) -> dict:
        store = self._task_store()
        safe_pull(self.sync)
        t = store.get(str(args.get("id") or ""))
        if t is None:
            raise ToolError("unknown task id")
        return t.view(full=True)

    def task_cancel(self, args: dict) -> dict:
        store = self._task_store()
        try:
            t = store.request_cancel(str(args.get("id") or ""))
        except taskmod.TaskError:
            raise ToolError("unknown task id") from None
        safe_call(self.sync, "task_put", t)
        if self.audit:
            self.audit.append("task_cancel_request", origin="claude", task=t.id)
        return {"ok": True, "id": t.id, "status": t.status, "cancel_requested": True}

    def call(self, name: str, args: dict) -> dict:
        return {"othman_ask": self.ask, "othman_pool_preview": self.pool_preview, "othman_passport": self.passport,
                "othman_memory": self.memory_view, "othman_about": self.about,
                "othman_analyze": self.analyze, "othman_inspire": self.inspire,
                "othman_add_source": self.add_source, "othman_list_sources": self.list_sources,
                "othman_remove_source": self.remove_source, "othman_remember": self.remember,
                "othman_update_memory": self.update_memory, "othman_forget": self.forget,
                "othman_task_add": self.task_add, "othman_task_list": self.task_list,
                "othman_task_status": self.task_status, "othman_task_cancel": self.task_cancel}[name](args)


# ---------------------------------------------------------------- the protocol (transport-independent)

def _err(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


class McpDispatcher:
    """JSON-RPC 2.0 handling for MCP. `handle(msg)` returns the response dict, or None for notifications/responses."""

    def __init__(self, service: OthmanService, limits: dict[str, SlidingWindow] | None = None, *, allow_write: bool = True):
        self.service, self.limits = service, limits or default_limits()
        self.allow_write = allow_write
        if hasattr(service, "allow_write"):
            service.allow_write = allow_write
        self.tools = visible_tools(allow_write)
        self.tool_names = {t["name"] for t in self.tools}

    def handle(self, msg) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        method, id_ = msg.get("method"), msg.get("id")
        if method is None:                       # a response from the client: nothing to do
            return None
        if not isinstance(method, str):
            return _err(id_, -32600, "invalid request")
        if "id" not in msg:                      # notification (initialized, cancelled, ...)
            return None
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        try:
            if method == "initialize":
                want = params.get("protocolVersion")
                return {"jsonrpc": "2.0", "id": id_, "result": {
                    "protocolVersion": want if want in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "othman", "title": f"{DISPLAY_NAME} (calibrated assistant)", "version": __version__},
                    "instructions": INSTRUCTIONS}}
            if method == "ping":
                return {"jsonrpc": "2.0", "id": id_, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": id_, "result": {"tools": self.tools}}
            if method in ("resources/list", "resources/templates/list", "prompts/list"):
                key = {"resources/list": "resources", "resources/templates/list": "resourceTemplates", "prompts/list": "prompts"}[method]
                return {"jsonrpc": "2.0", "id": id_, "result": {key: []}}
            if method == "tools/call":
                return {"jsonrpc": "2.0", "id": id_, "result": self._call(params)} if params.get("name") in self.tool_names \
                    else _err(id_, -32602, f"unknown tool {params.get('name')!r}")
            return _err(id_, -32601, f"method not found: {method}")
        except Exception as e:   # never crash the transport; never leak internals
            log.error("dispatch error: %s", type(e).__name__, exc_info=True)
            return _err(id_, -32603, "internal error")

    def _call(self, params: dict) -> dict:
        name, args = params["name"], params.get("arguments") or {}
        try:
            if not isinstance(args, dict):
                raise ToolError("arguments must be an object")
            if name in WRITE_NAMES and not self.allow_write:
                raise ToolError("write tools are disabled on this server")
            bucket = "write" if name in WRITE_NAMES else ("expensive" if name in EXPENSIVE else "cheap")
            wait = self.limits[bucket].try_acquire()
            if wait:
                raise ToolError(f"rate limit reached; try again in about {int(wait) + 1} seconds")
            payload = self.service.call(name, args)
            is_error = False
        except ToolError as e:
            payload, is_error = {"error": str(e)}, True
        except Unsupported as e:
            payload, is_error = {"error": f"unsupported: {e}"}, True
        except Exception as e:
            log.error("tool %s failed: %s", name, type(e).__name__, exc_info=True)
            payload, is_error = {"error": f"{name} failed ({type(e).__name__}); nothing was sent anywhere"}, True
        text = scrub(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return {"content": [{"type": "text", "text": text}], "structuredContent": json.loads(text), "isError": is_error}


# ---------------------------------------------------------------- stdio

def serve_stdio(dispatcher: McpDispatcher, stdin=None, stdout=None) -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out = _err(None, -32700, "parse error")
        else:
            out = [r for r in (dispatcher.handle(m) for m in msg) if r] if isinstance(msg, list) and msg else dispatcher.handle(msg)
        if out:
            stdout.write(json.dumps(out, ensure_ascii=True) + "\n")
            stdout.flush()


# ---------------------------------------------------------------- Streamable HTTP

class TokenMaskFilter(logging.Filter):
    def __init__(self, token: str):
        super().__init__()
        self.token = token

    def filter(self, record):
        record.msg = scrub(record.getMessage()).replace(self.token, "[mcp-token]")
        record.args = ()
        record.exc_info = None
        return True


def create_http_app(dispatcher: McpDispatcher, *, token: str, allowed_origins=(), trust_proxy: bool = False,
                    max_body: int = MAX_BODY_BYTES, clock: Callable[[], float] = time.monotonic, concurrency: int = 2):
    """A tiny Starlette app: POST /mcp/<token>  or  POST /mcp with `Authorization: Bearer <token>`."""
    import anyio
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, PlainTextResponse, Response
    from starlette.routing import Route

    if len(token or "") < MIN_TOKEN_CHARS:
        raise ValueError(f"the MCP token must be at least {MIN_TOKEN_CHARS} characters")
    tok_b = token.encode()
    fail_windows: dict[str, SlidingWindow] = {}         # bad-token attempts, per client
    overall = SlidingWindow([(120, 60)], clock)        # all requests, whatever the client
    gate = anyio.CapacityLimiter(concurrency)
    origins = {o.rstrip("/") for o in allowed_origins}

    def client_of(request: Request) -> str:
        if trust_proxy and (fwd := request.headers.get("x-forwarded-for")):
            return fwd.split(",")[0].strip()
        return request.client.host if request.client else "?"

    def authorised(request: Request, path_token: str | None) -> bool:
        cand = path_token
        if cand is None:
            h = request.headers.get("authorization", "")
            cand = h[7:].strip() if h[:7].lower() == "bearer " else ""
        return hmac.compare_digest(cand.encode(), tok_b)

    async def mcp_endpoint(request: Request):
        path_token = request.path_params.get("tok")
        client = client_of(request)
        if overall.try_acquire():
            return JSONResponse({"error": "rate limited"}, status_code=429, headers={"Retry-After": "30"})
        if not authorised(request, path_token):
            if len(fail_windows) > 1000:
                fail_windows.clear()
            if fail_windows.setdefault(client, SlidingWindow([(10, 60)], clock)).try_acquire():
                return JSONResponse({"error": "rate limited"}, status_code=429, headers={"Retry-After": "60"})
            if path_token is not None:
                return PlainTextResponse("not found", status_code=404)
            return PlainTextResponse("unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"})
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") not in origins:
            return PlainTextResponse("forbidden origin", status_code=403)
        if request.method != "POST":                    # no server-initiated stream, no sessions to delete
            return PlainTextResponse("method not allowed", status_code=405, headers={"Allow": "POST"})
        ver = request.headers.get("mcp-protocol-version")
        if ver and ver not in SUPPORTED_PROTOCOLS:
            return PlainTextResponse("unsupported MCP protocol version", status_code=400)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > max_body:
                return PlainTextResponse("payload too large", status_code=413)
        try:
            msg = json.loads(body)
        except ValueError:
            return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
        if isinstance(msg, list):
            if not msg or len(msg) > 10:
                return JSONResponse(_err(None, -32600, "invalid batch"), status_code=400)
            outs = [r for r in [await anyio.to_thread.run_sync(dispatcher.handle, m, limiter=gate) for m in msg] if r]
            return JSONResponse(outs) if outs else Response(status_code=202)
        out = await anyio.to_thread.run_sync(dispatcher.handle, msg, limiter=gate)
        return JSONResponse(out) if out else Response(status_code=202)

    async def health(request: Request):
        return JSONResponse({"ok": True})

    return Starlette(routes=[Route("/mcp/{tok}", mcp_endpoint, methods=["GET", "POST", "DELETE"]),
                             Route("/mcp", mcp_endpoint, methods=["GET", "POST", "DELETE"]),
                             Route("/healthz", health, methods=["GET"])])


# ---------------------------------------------------------------- wiring

def build_service(cfg: Config | None = None, *, env=None) -> OthmanService:
    cfg = cfg or load_config()
    try:
        model = build_model(cfg.model, max_tokens=cfg.model_max_tokens, retries=cfg.model_retries, backoff=cfg.backoff)
    except Exception as e:
        log.warning("no language model (%s): running with the stub model", type(e).__name__)
        model = StubModel()
    env = os.environ if env is None else env
    memory = Memory(resolve_memory_path(cfg, env)) if cfg.use_memory else None
    src = ensure_dir(sources_dir(env))
    library, notes = Library(books_dir(env)), Notes(notes_path(env))
    tasks = taskmod.TaskStore(tasks_path(env))
    svc = OthmanService(cfg, model, memory, mcp_factory=lambda: McpClient(
        cfg.mcp_url, timeout=cfg.mcp_timeout, retries=cfg.mcp_retries, backoff=cfg.backoff),
        library=library, notes=notes, audit=AuditLog(audit_path(env)),
        sources_root=src, sync=build_sync(env, library=library, notes=notes, tasks=tasks), tasks=tasks)
    return svc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="calibrated-assistant-mcp", description="Othman as an MCP server (stdio by default; write tools on. HTTP writes off unless OTHMAN_MCP_ALLOW_WRITE=1).")
    ap.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio (needs OTHMAN_MCP_TOKEN)")
    ap.add_argument("--allow-write", action="store_true", help="enable write tools on --http (default: stdio only). Also accepted as OTHMAN_MCP_ALLOW_WRITE=1.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--trust-proxy", action="store_true", help="use X-Forwarded-For for per-client limits (only behind a proxy you control)")
    ap.add_argument("--allow-origin", action="append", default=[], help="an Origin to accept (browsers only; Claude sends none)")
    ap.add_argument("--config", help="path to config.toml")
    a = ap.parse_args(argv)
    # logs to stderr only: on stdio, stdout belongs to the protocol
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for h in logging.getLogger().handlers:
        h.addFilter(RedactingFilter())
    try:
        cfg = load_config(a.config)
        service = build_service(cfg)
    except Exception as e:
        print(f"error: {type(e).__name__}: {scrub(e)}", file=sys.stderr)
        return 2
    allow_write = True if not a.http else (a.allow_write or writes_enabled())
    service.allow_write = allow_write
    disp = McpDispatcher(service, allow_write=allow_write)
    if not a.http:
        for s in (sys.stdin, sys.stdout):
            try:
                s.reconfigure(encoding="utf-8")
            except Exception:
                pass
        log.info("Othman MCP server on stdio (writes=%s; model=%s)", allow_write, getattr(service.model, "name", "?"))
        try:
            serve_stdio(disp)
        except KeyboardInterrupt:
            pass
        return 0
    token = os.environ.get(TOKEN_ENV, "").strip()
    try:
        app = create_http_app(disp, token=token, allowed_origins=a.allow_origin, trust_proxy=a.trust_proxy)
    except ValueError as e:
        print(f"error: {e} (set {TOKEN_ENV})", file=sys.stderr)
        return 2
    for h in logging.getLogger().handlers:
        h.addFilter(TokenMaskFilter(token))
    import uvicorn
    log.info("Othman MCP server on http://%s:%d (Streamable HTTP, writes=%s, token auth)", a.host, a.port, allow_write)
    uvicorn.run(app, host=a.host, port=a.port, access_log=False, log_level="warning", server_header=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
