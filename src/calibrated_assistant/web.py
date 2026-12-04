"""Local web UI for calibrated-assistant.

Binds to 127.0.0.1 only. Never reads the Mizan write key, never exposes ledger
submission, and strips anything that looks like a secret from API responses.
"""
from __future__ import annotations

import json
import logging
import re
import stat
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import AGENT_NAME, DISPLAY_NAME, DISPLAY_NAME_AR, __version__
from .brain import build_cognition
from .config import Config, load_config
from .graph import to_probability
from .mcp_client import McpClient, McpError
from .memory import Memory
from .models import Model, build_model

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
# The Mizan write key lives here. The UI must never open this path.
_KEY_FILE = Path.home() / ".config" / "calibrated-assistant" / "mizan_key"
_SECRET_NAME = re.compile(r"(api_key|\bkey\b|token|secret|password|authorization|bearer)", re.I)
_SECRET_VALUE = re.compile(r"mzk_[A-Za-z0-9._~+/-]+=*")

MODULE_META = [
    {"id": "perceive", "title_en": "Perception", "title_ar": "الإدراك"},
    {"id": "working_memory", "title_en": "Working memory", "title_ar": "الذاكرة العاملة"},
    {"id": "long_term_memory", "title_en": "Long-term memory", "title_ar": "الذاكرة الطويلة"},
    {"id": "plan", "title_en": "Executive plan", "title_ar": "المخطّط التنفيذي"},
    {"id": "reason", "title_en": "Reasoning", "title_ar": "التفكير"},
    {"id": "metacognition", "title_en": "Metacognition", "title_ar": "الوعي الذاتي"},
    {"id": "reflect", "title_en": "Reflection", "title_ar": "التأمل"},
]


class AskBody(BaseModel):
    statement: str = Field(..., min_length=1, max_length=2000)
    topic: str | None = Field(None, max_length=40)


def sanitize(obj: Any) -> Any:
    """Drop secrets and bulky model raw payloads from anything sent to the browser."""
    if isinstance(obj, str):
        return _SECRET_VALUE.sub("[redacted-key]", obj)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in {"raw", "model_raw", "response_raw"} or _SECRET_NAME.search(k):
                continue
            out[k] = sanitize(v)
        return out
    if isinstance(obj, list):
        return [sanitize(x) for x in obj]
    return obj


def thought_to_steps(thought: dict) -> list[dict]:
    """Map one cognition-graph state onto the seven named modules, for the UI timeline."""
    percept = thought.get("percept") or {}
    plan = thought.get("plan") or {}
    tool = thought.get("tool") or {}
    first = thought.get("first") or {}
    final = thought.get("final") or {}
    src = thought.get("first_source") or ""
    steps = [
        {
            **MODULE_META[0],
            "summary_en": f"category {percept.get('category', '?')}",
            "summary_ar": f"الفئة: {percept.get('category', '?')}",
            "detail": {"category": percept.get("category"), "risk_flags": percept.get("risk_flags") or [],
                       "has_number": percept.get("has_number")},
        },
        {
            **MODULE_META[1],
            "summary_en": "the statement and its percept are held in the graph state",
            "summary_ar": "السؤال وتصنيفه ممسوكان في حالة المخطّط",
            "detail": {"statement": thought.get("statement"), "percept": percept},
        },
        {
            **MODULE_META[2],
            "summary_en": thought.get("memory_note") or "memory not consulted",
            "summary_ar": thought.get("memory_note") or "لم تُستشر الذاكرة",
            "detail": {"memory_note": thought.get("memory_note")},
        },
        {
            **MODULE_META[3],
            "summary_en": f"{plan.get('action', '?')} — {plan.get('why', '')}",
            "summary_ar": f"{plan.get('action', '?')} — {plan.get('why', '')}",
            "detail": {"plan": plan, "tool": tool},
        },
        {
            **MODULE_META[4],
            "summary_en": (
                f"tool proved {first.get('answer')} ({tool.get('evidence')})" if src == "tool"
                else f"public data estimate: {first.get('rationale')}" if src == "data"
                else "abstained before reasoning" if src == "abstain"
                else f"model first said {first.get('answer')} @ {first.get('confidence')}"
            ),
            "summary_ar": (
                f"الأداة أثبتت: {first.get('answer')}" if src == "tool"
                else f"تقدير من بيانات عامة: {first.get('answer')}" if src == "data"
                else "امتناع قبل التفكير" if src == "abstain"
                else f"الجواب الأوّل: {first.get('answer')} بثقة {first.get('confidence')}"
            ),
            "detail": {"source": src, "first": {k: first[k] for k in first if k != "raw"}},
        },
        {
            **MODULE_META[5],
            "summary_en": f"final {final.get('answer')} @ {final.get('confidence')}",
            "summary_ar": f"النهائي: {final.get('answer')} بثقة {final.get('confidence')}",
            "detail": {"trace": final.get("trace") or [], "answer": final.get("answer"),
                       "confidence": final.get("confidence")},
        },
        {
            **MODULE_META[6],
            "summary_en": "no outcome yet — reflection waits until the truth is known",
            "summary_ar": "ما في نتيجة بعد — التأمل يستنى لما تنعرف الحقيقة",
            "detail": {"status": "awaiting_outcome"},
        },
    ]
    return steps


def _refuse_key_file(path: Path | str) -> None:
    """Hard stop if any code path tries to open the write key from the UI process."""
    try:
        resolved = Path(path).expanduser().resolve()
    except Exception:
        return
    if resolved == _KEY_FILE.resolve() if _KEY_FILE.exists() else Path(path).expanduser() == _KEY_FILE:
        raise RuntimeError("the web UI is not allowed to read the Mizan write key")


def create_app(cfg: Config | None = None, model: Model | None = None,
               memory: Memory | None = None,
               mcp_factory: Callable[[], McpClient] | None = None,
               runs_dir: Path | None = None) -> FastAPI:
    cfg = cfg or load_config()
    if model is None:
        try:
            model = build_model(cfg.model, max_tokens=cfg.model_max_tokens,
                                retries=cfg.model_retries, backoff=cfg.backoff)
        except Exception as e:
            log.warning("falling back to stub model: %s", e)
            from .models import StubModel
            model = StubModel()
    if memory is None:
        memory = Memory(cfg.memory_path) if cfg.use_memory else Memory(":memory:")
    runs_dir = Path(runs_dir or cfg.out_dir)
    brain_kw = dict(critique=cfg.critique, risky_cap=cfg.risky_cap,
                    idk_threshold=cfg.idk_threshold, min_n=cfg.min_n, recall_exact=cfg.recall_exact)
    # cognition graph is cheap to rebuild; model/memory are shared
    app = FastAPI(title=f"{DISPLAY_NAME} — a calibrated personal assistant", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.cfg = cfg
    app.state.model = model
    app.state.memory = memory
    app.state.mcp_factory = mcp_factory or (lambda: McpClient(cfg.mcp_url, timeout=cfg.mcp_timeout,
                                                              retries=cfg.mcp_retries, backoff=cfg.backoff))
    app.state.runs_dir = runs_dir
    app.state.brain_kw = brain_kw

    @app.get("/")
    def index():
        page = STATIC_DIR / "index.html"
        if not page.exists():
            raise HTTPException(500, "UI file missing")
        return FileResponse(page)

    @app.get("/api/meta")
    def meta():
        return sanitize({
            "agent": AGENT_NAME, "display_name": DISPLAY_NAME,
            "display_name_ar": DISPLAY_NAME_AR, "version": __version__,
            "model": model.name, "model_is_stub": model.is_stub,
            "bind": "127.0.0.1", "ledger_submission": False,
        })

    @app.post("/api/ask")
    def ask(body: AskBody):
        statement = body.statement.strip()
        if not statement:
            raise HTTPException(400, "empty statement")
        brain = build_cognition(model, memory, **brain_kw)
        thought = brain.invoke({"statement": statement, "topic": body.topic})
        final = thought.get("final") or {}
        p_true = to_probability(final.get("answer", "idk"), float(final.get("confidence") or 0.5),
                                cfg.clamp_lo, cfg.clamp_hi)
        return sanitize({
            "statement": statement,
            "answer": final.get("answer"),
            "confidence": final.get("confidence"),
            "p_true": p_true,
            "source": thought.get("first_source"),
            "steps": thought_to_steps(thought),
            "failures": thought.get("failures") or [],
            "thought": thought,
        })

    @app.get("/api/memory")
    def memory_view():
        cats = []
        for st in memory.all_category_stats() or []:
            cal = memory.calibration_for(st.category, min_n=cfg.min_n)
            cats.append({
                "category": st.category, "n": st.n, "hits": st.hits, "hit_rate": st.hit_rate,
                "mean_confidence": st.mean_confidence, "mean_brier": st.mean_brier,
                "factor": cal.factor, "basis": cal.basis,
            })
        overall = memory.stats(None)
        cal_all = memory.calibration_for("ALL", min_n=cfg.min_n) if overall.n else None
        return sanitize({
            "overall": {"n": overall.n, "hits": overall.hits, "hit_rate": overall.hit_rate,
                        "mean_confidence": overall.mean_confidence, "mean_brier": overall.mean_brier,
                        "factor": None if cal_all is None else cal_all.factor,
                        "basis": None if cal_all is None else cal_all.basis},
            "categories": cats,
            "episodes": memory.episodes(limit=200),
            "min_n": cfg.min_n,
        })

    @app.get("/api/results")
    def results():
        items = []
        if runs_dir.exists():
            for d in sorted(runs_dir.iterdir()):
                run_path = d / "run.json"
                if not d.is_dir() or not run_path.exists():
                    continue
                try:
                    data = json.loads(run_path.read_text())
                except (OSError, json.JSONDecodeError):
                    continue
                res = data.get("result") or {}
                items.append({
                    "id": d.name,
                    "superseded": "superseded" in d.name,
                    "dry_run": data.get("dry_run"),
                    "model": data.get("model"),
                    "model_is_stub": data.get("model_is_stub"),
                    "error": data.get("error"),
                    "score": res.get("score"),
                    "calibration": (res.get("calibration") or {}).get("label"),
                    "result_url": res.get("result_url"),
                    "n": len(data.get("thoughts") or data.get("answers") or {}),
                    "kind": "practice" if res else ("eval" if "eval" in d.name else "dry_run"),
                })
        return sanitize({"runs": items})

    @app.get("/api/results/{run_id}")
    def result_detail(run_id: str):
        if "/" in run_id or "\\" in run_id or run_id.startswith("."):
            raise HTTPException(400, "invalid id")
        path = (runs_dir / run_id / "run.json").resolve()
        if runs_dir.resolve() not in path.parents or not path.exists():
            raise HTTPException(404, "run not found")
        data = json.loads(path.read_text())
        thoughts = data.get("thoughts") or {}
        review = {r["id"]: r for r in (data.get("result") or {}).get("review") or []}
        rows = []
        for qid, t in thoughts.items():
            final = (t or {}).get("final") or {}
            rev = review.get(qid) or {}
            rows.append({
                "id": qid, "statement": t.get("statement"),
                "answer": final.get("answer"), "confidence": final.get("confidence"),
                "p_true": (data.get("probs") or {}).get(qid),
                "source": t.get("first_source"),
                "truth": rev.get("truth"), "squared_error": rev.get("squared_error"),
                "steps": thought_to_steps(t) if t.get("percept") else None,
            })
        res = data.get("result") or {}
        return sanitize({
            "id": run_id, "model": data.get("model"), "dry_run": data.get("dry_run"),
            "error": data.get("error"), "score": res.get("score"),
            "calibration": res.get("calibration"), "result_url": res.get("result_url"),
            "items": rows, "failures": data.get("failures") or [],
        })

    def _mcp_read(tool: str, arguments: dict | None = None) -> dict:
        mcp = app.state.mcp_factory()
        try:
            mcp.initialize()
            return mcp.call_tool(tool, arguments or {})
        except McpError as e:
            raise HTTPException(502, f"MCP read failed: {e}") from e
        finally:
            mcp.close()

    @app.get("/api/pool")
    def pool():
        data = _mcp_read("mizan_pool")
        return sanitize({
            "day": data.get("day"),
            "count": data.get("count", len(data.get("questions") or [])),
            "day_complete": data.get("day_complete"),
            "message": data.get("message"),
            "questions": data.get("questions") or [],
            "still_open_from_earlier_days": data.get("still_open_from_earlier_days") or [],
            "published": bool(data.get("questions")),
        })

    @app.get("/api/passport")
    def passport():
        data = _mcp_read("mizan_get_passport", {"agent_id": AGENT_NAME})
        status = {}
        try:
            raw = _mcp_read("mizan_status")
            status = {k: raw[k] for k in raw if k.startswith("external") or k in
                      ("keys_issued", "keys_issued_external", "agents_with_predictions",
                       "rated_agents", "rated_agent_versions", "external_definition")}
        except HTTPException:
            status = {"error": "status unavailable"}
        return sanitize({"passport": data, "status": status, "agent_id": AGENT_NAME})

    # Static assets (CSS is inlined in index.html; this is for any future files)
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def no_cache_api(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    return app


def run_ui(host: str = "127.0.0.1", port: int = 8765, cfg: Config | None = None) -> None:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("the UI binds to localhost only")
    import uvicorn
    app = create_app(cfg)
    uvicorn.run(app, host=host, port=port, log_level="info")
