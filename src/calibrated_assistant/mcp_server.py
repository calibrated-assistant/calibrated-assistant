"""MODULE 8 - OTHMAN AS AN MCP SERVER (so Claude can use him as a tool).

Claude (Desktop, claude.ai, the mobile app) talks to Othman through MCP, the same protocol Mizan speaks to him,
but in the other direction: here Othman is the SERVER and Claude is the client. Claude keeps its own brain; Othman
is a calibrated second opinion that says "I don't know" when he should.

Tools (all READ-ONLY; there is no tool that writes anywhere):
  othman_ask            a yes/no claim or forecast -> yes / no / idk + confidence + evidence + trace + fetch log
  othman_pool_preview   today's Mizan pool and what Othman WOULD answer (a dry run; nothing is ever submitted)
  othman_passport       his public Mizan passport, summarised
  othman_memory         what his long-term memory has learned (calibration by category)
  othman_about          version, model, thresholds, the allowlisted public hosts, what he cannot do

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
from .webtool import ALLOWED_HOSTS, FetchError, PublicFetcher, check_url

log = logging.getLogger(__name__)

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TOKEN_ENV = "OTHMAN_MCP_TOKEN"
MIN_TOKEN_CHARS = 32
MAX_STATEMENT, MAX_URL, MAX_RULE = 600, 400, 600
MAX_BODY_BYTES = 64 * 1024
POOL_CACHE_SECONDS = 600

INSTRUCTIONS = (
    "Othman is a calibrated second opinion. Ask him yes/no claims or forecasts with othman_ask. His answer is yes, no or "
    "idk (\"I don't know\"), with a confidence that is the probability his answer is correct. idk is a real answer: do "
    "not turn it into a guess, and do not drop the confidence or the caveats when you relay him. He is read-only: he "
    "cannot submit anything to any ledger, and he only reads a fixed list of public data sources."
)

_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
TOOLS = [
    {"name": "othman_ask", "title": "Ask Othman (calibrated yes/no)",
     "description": (
         "Ask Othman, a calibrated assistant, whether a claim is true or a forecast will come true. Give ONE self-contained "
         "declarative statement that is either true or false (not a question), with every number, name, unit and date. "
         "Returns answer = yes | no | idk, confidence (the probability the answer is correct; null when idk), a short "
         "evidence line, the confidence trace and the list of public URLs fetched. idk means he is below his threshold: "
         "relay that honestly. Optional resolution_url/resolution_rule are only for Mizan-style questions that name a public "
         "source (CoinGecko, Open-Meteo, USGS, GitHub, npm, Wikimedia, ECB, mempool.space); other hosts are refused."),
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
     "description": "What Othman's long-term memory has learned from resolved answers: hit rate, mean confidence, Brier score and the calibration shrink factor, overall and by category.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False, "title": "Memory"}},
    {"name": "othman_about", "title": "About Othman",
     "description": "Version, model, IDK threshold and confidence cap, the allowlisted public hosts, and what Othman cannot do.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False, "title": "About"}},
]
TOOL_NAMES = {t["name"] for t in TOOLS}
EXPENSIVE = {"othman_ask", "othman_pool_preview"}      # they call the language model and/or public APIs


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
            "cheap": SlidingWindow([(60, 60), (600, 3600)], clock)}


# ---------------------------------------------------------------- the service (the actual tools)

def resolve_memory_path(cfg: Config, env=None) -> str:
    env = os.environ if env is None else env
    if env.get("OTHMAN_MEMORY"):
        return env["OTHMAN_MEMORY"]
    if Path(cfg.memory_path).exists():
        return cfg.memory_path
    return str(Path.home() / ".othman" / "memory.sqlite3")


def _clip(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _fetch_view(log_):
    return [{k: e.get(k) for k in ("url", "t", "status", "ok", "bytes", "error") if e.get(k) is not None} for e in (log_ or [])]


class OthmanService:
    def __init__(self, cfg: Config, model, memory, *, mcp_factory, fetcher_factory=PublicFetcher, now=None, clock=time.monotonic):
        self.cfg, self.model, self.memory = cfg, model, memory
        self.mcp_factory, self.fetcher_factory, self.now, self.clock = mcp_factory, fetcher_factory, now, clock
        self._pool_cache: tuple[float, dict] | None = None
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
        state: dict = {"statement": st.strip()}
        url, rule = args.get("resolution_url"), args.get("resolution_rule") or ""
        if url:
            if not isinstance(url, str) or len(url) > MAX_URL or not isinstance(rule, str) or len(rule) > MAX_RULE:
                raise ToolError("resolution_url/resolution_rule are too long or not strings")
            try:
                check_url(url)
            except FetchError as e:
                raise ToolError(f"resolution_url refused: {e}. Allowed hosts: {', '.join(sorted(ALLOWED_HOSTS))}") from None
            state["source"] = {"resolution_url": url, "resolution_rule": rule}
        t = self._brain().invoke(state)
        return self._shape(t)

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
        if self.memory is None:
            return {"enabled": False, "note": "memory is disabled"}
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
        return out

    # -- othman_about
    def about(self, args: dict) -> dict:
        return {"name": DISPLAY_NAME, "agent_id": AGENT_NAME, "version": __version__, "model": getattr(self.model, "name", "?"),
                "model_is_stub": bool(getattr(self.model, "is_stub", False)), "idk_threshold": self.cfg.idk_threshold,
                "confidence_cap": self.cfg.risky_cap, "read_only": True,
                "public_hosts_read": sorted(ALLOWED_HOSTS), "tools": sorted(TOOL_NAMES),
                "public_base_url": (os.environ.get("OTHMAN_PUBLIC_BASE_URL") or "").rstrip("/") or None,
                "cannot": ["submit answers to the Mizan ledger", "run the Mizan practice test", "issue or read API keys",
                           "read anything except the public pool, public passport and the allowlisted public data hosts"],
                "how_to_read_an_answer": "answer is yes, no or idk; confidence is the probability the answer is correct (null for idk); idk means below the threshold."}

    def call(self, name: str, args: dict) -> dict:
        return {"othman_ask": self.ask, "othman_pool_preview": self.pool_preview, "othman_passport": self.passport,
                "othman_memory": self.memory_view, "othman_about": self.about}[name](args)


# ---------------------------------------------------------------- the protocol (transport-independent)

def _err(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


class McpDispatcher:
    """JSON-RPC 2.0 handling for MCP. `handle(msg)` returns the response dict, or None for notifications/responses."""

    def __init__(self, service: OthmanService, limits: dict[str, SlidingWindow] | None = None):
        self.service, self.limits = service, limits or default_limits()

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
                return {"jsonrpc": "2.0", "id": id_, "result": {"tools": TOOLS}}
            if method in ("resources/list", "resources/templates/list", "prompts/list"):
                key = {"resources/list": "resources", "resources/templates/list": "resourceTemplates", "prompts/list": "prompts"}[method]
                return {"jsonrpc": "2.0", "id": id_, "result": {key: []}}
            if method == "tools/call":
                return {"jsonrpc": "2.0", "id": id_, "result": self._call(params)} if params.get("name") in TOOL_NAMES \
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
            wait = self.limits["expensive" if name in EXPENSIVE else "cheap"].try_acquire()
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
    memory = Memory(resolve_memory_path(cfg, env)) if cfg.use_memory else None
    return OthmanService(cfg, model, memory, mcp_factory=lambda: McpClient(
        cfg.mcp_url, timeout=cfg.mcp_timeout, retries=cfg.mcp_retries, backoff=cfg.backoff))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="calibrated-assistant-mcp", description="Othman as a read-only MCP server (stdio by default).")
    ap.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio (needs OTHMAN_MCP_TOKEN)")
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
    disp = McpDispatcher(service)
    if not a.http:
        for s in (sys.stdin, sys.stdout):
            try:
                s.reconfigure(encoding="utf-8")
            except Exception:
                pass
        log.info("Othman MCP server on stdio (read-only; model=%s)", getattr(service.model, "name", "?"))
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
    log.info("Othman MCP server on http://%s:%d (Streamable HTTP, read-only, token auth)", a.host, a.port)
    uvicorn.run(app, host=a.host, port=a.port, access_log=False, log_level="warning", server_header=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
