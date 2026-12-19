"""Running background tasks: one runner per kind, a worker thread, and the result push to the owner."""
from __future__ import annotations

import json
import logging
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .books import NARRATIVE_CAP, REAL_SOURCE_KINDS, BookError, Hit, basis_cap, _html_text, _html_title
from .retrieve import extract_entities, search_knowledge
from .retry import RetryableError
from .tasks import (
    DAILY_CAP, FACTS_PER_DAY, FACTS_PER_TASK, MAX_ATTEMPTS, MAX_RESULT, T, TERMINAL, FetchRefused, Task,
    TaskCanceled, TaskError, TaskStore, TaskTimeout, describe_schedule, iso, kind_label, next_run, parse_iso,
    pct, safe_fetch, utc_now,
)

log = logging.getLogger(__name__)

REASONING_CAP = 0.70
PROGRESS_AFTER = 20.0     # seconds: a long task sends one "still working" note


class LostLeader(Exception):
    """This host stopped being the leader mid-task: abandon it silently; the new leader re-runs it."""


class Ctx:
    """What a runner may touch. Every step goes through ctx.step(), which also enforces cancel and max runtime."""

    def __init__(self, task: Task, store: TaskStore, *, clock=time.monotonic, on_progress=None, publish=None, gate=None):
        self.task, self.store, self.clock = task, store, clock
        self.gate = gate
        self.t0 = clock()
        self.on_progress, self.publish = on_progress, publish

    def check(self) -> None:
        if self.gate is not None and not self.gate():
            raise LostLeader("not the leader any more")
        cur = self.store.get(self.task.id)
        if cur is not None and cur.cancel_requested:
            raise TaskCanceled("canceled")
        if self.clock() - self.t0 > self.task.max_runtime:
            raise TaskTimeout("max runtime reached")

    def step(self, msg: str) -> None:
        self.check()
        cur = self.store.get(self.task.id) or self.task
        cur.step(msg)
        cur.rev += 1
        self.task.steps, self.task.rev = cur.steps, cur.rev
        self.store.save(cur)
        if self.publish:
            self.publish(cur)
        if (self.on_progress and not self.task.progress_sent and self.clock() - self.t0 > PROGRESS_AFTER):
            self.task.progress_sent = True
            self.on_progress(self.task, msg)


def _json(model, system: str, user: str, *, max_tokens: int = 1200, temperature: float = 0) -> dict:
    raw = model.complete_json(system, user, max_tokens=max_tokens, temperature=temperature)
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        raise ValueError("no json")
    return json.loads(m.group(0))


LANG_LINE = {"ar": "Write every text field in natural Palestinian/Levantine Arabic (simple, friendly, not stiff MSA). "
                   "Keep names, numbers and ids as written.",
             "en": "Write every text field in clear English."}


# ---------------------------------------------------------------- source lookup

def find_source(library, ref: str):
    """By id, arXiv id or title words. Returns BookMeta or None."""
    if library is None or not (ref or "").strip():
        return None
    ref = ref.strip()
    b = library.get(ref)
    if b is not None:
        return b
    books = library.list()
    low = ref.casefold()
    from .notes import arxiv_ids
    for aid in arxiv_ids(ref):
        for b in books:
            if aid in " ".join((b.title, b.filename or "", b.id, b.source_url or "")):
                return b
    ents = [e.casefold() for e in extract_entities(ref)]
    scored = []
    for b in books:
        hay = (b.title + " " + (b.filename or "")).casefold()
        score = sum(2 for e in ents if e in hay) + (3 if hay and hay in low else 0) + (3 if low in hay else 0)
        if score:
            scored.append((score, b))
    scored.sort(key=lambda x: -x[0])
    return scored[0][1] if scored else None


def _sample_chunks(chunks: list[tuple[str, str]], budget: int) -> list[tuple[str, str]]:
    if not chunks:
        return []
    out, used = [], 0
    step = max(1, len(chunks) // max(1, budget // 1200))
    for i in range(0, len(chunks), step):
        loc, text = chunks[i]
        piece = text[:1400]
        if used + len(piece) > budget:
            break
        out.append((loc, piece))
        used += len(piece)
    return out


# ---------------------------------------------------------------- runners

RESEARCH_PLAN = ("Break the owner's question into 2-4 focused sub-questions that the local research library can answer. "
                 "Add English search keywords for each (keep names like ReAct, Toolformer, MemGPT and arXiv ids). "
                 'Reply with ONLY JSON: {"sub_questions":[{"q":"...","keywords":"..."}]}.')
RESEARCH_SYNTH = (
    "You are Othman, a calibrated research assistant. Answer the owner's question using ONLY the sub-answers and "
    "excerpts given. Distinguish what the sources say from your own inference. "
    'Reply with ONLY JSON: {"answer":"<under 1200 characters>","points":[{"text":"...","citations":[{"book_id":"...",'
    '"locator":"..."}]}],"confidence":<0.5-1.0>,"enough":<true|false>,"open_question":"<what is still unknown>"}. '
    "Cite only book_id/locator pairs that appear in the excerpts. If the material does not answer it, enough=false.")


def run_research(model, task: Task, ctx: Ctx, *, library, notes, threshold: float, cap: float) -> tuple[str, float | None, dict]:
    from .books import grounded_answer
    from . import roles
    q, lang = task.params.get("topic") or task.request, task.lang
    model = roles.for_mode(model, "expert", topic=q, kind="research")            # role layer (brief item 1)
    ctx.step("planning sub-questions")
    try:
        subs = [s for s in (_json(model, RESEARCH_PLAN, q, max_tokens=500).get("sub_questions") or [])
                if isinstance(s, dict) and str(s.get("q") or "").strip()][:4]
    except Exception:
        subs = []
    if not subs:
        subs = [{"q": q, "keywords": ""}]
    sub_answers, all_hits = [], {}
    for i, s in enumerate(subs, 1):
        ctx.step(f"sub-question {i}/{len(subs)}: {str(s['q'])[:80]}")
        query = f"{s['q']} {s.get('keywords') or ''}".strip()
        hits = search_knowledge(query, library=library, notes=notes, model=None, k=6, min_note_overlap=1)
        for h in hits:
            all_hits.setdefault((h.book_id, h.locator), h)
        r = grounded_answer(model, str(s["q"]), hits, threshold=threshold, cap=cap, lang=lang)
        sub_answers.append({"q": s["q"], "answer": r.answer, "confidence": None if r.idk else r.confidence,
                            "citations": r.citations})
    ctx.step("synthesizing the answer")
    hits = sorted(all_hits.values(), key=lambda h: -h.score)[:12]
    if not hits:
        idk = "ما بعرف: ما لقيت بالمكتبة ولا بالمعلومات المحفوظة شي بغطّي هالسؤال." if lang == "ar" else \
            "I don't know: nothing in the library or remembered facts covers this."
        return idk, None, {"sub_answers": sub_answers}
    blocks, used = [], 0
    for h in hits:
        b = f"[{h.title} | {h.locator} | id={h.book_id}]\n{h.text[:900]}"
        if used + len(b) > 9000:
            break
        blocks.append(b)
        used += len(b)
    subs_txt = "\n".join(f"- {a['q']}: {a['answer']} (confidence {a['confidence']})" for a in sub_answers)
    try:
        obj = _json(model, RESEARCH_SYNTH + " " + LANG_LINE[lang],
                    f"Question: {q}\n\nSub-answers:\n{subs_txt}\n\nExcerpts:\n\n" + "\n\n".join(blocks), max_tokens=1600)
    except Exception as e:
        raise RetryableError(f"synthesis failed ({type(e).__name__})")
    allowed = {(h.book_id, h.locator) for h in hits}
    basis_of = {h.book_id: getattr(h, "basis", "file") for h in hits}
    cites = []
    for pnt in obj.get("points") or []:
        for c in (pnt.get("citations") or []) if isinstance(pnt, dict) else []:
            key = (str(c.get("book_id")), str(c.get("locator")))
            if key in allowed and key not in cites:
                cites.append(key)
    try:
        conf = max(0.5, min(1.0, float(obj.get("confidence"))))
    except (TypeError, ValueError):
        conf = 0.5
    sub_confs = [a["confidence"] for a in sub_answers if a["confidence"] is not None]
    ccap = basis_cap([basis_of.get(b, "file") for b, _ in cites], cap) if cites else min(cap, REASONING_CAP)
    if sub_confs:
        ccap = min(ccap, max(sub_confs))   # the synthesis cannot be surer than its best-supported part
    conf = min(conf, ccap)
    enough = bool(obj.get("enough", True))
    titles = {h.book_id: h.title for h in hits}
    pts = [p for p in obj.get("points") or [] if isinstance(p, dict) and p.get("text")][:5]
    if not enough or conf < threshold:
        # below the bar: no free-written answer, only the points the sources actually back
        def backed(p):
            return any((str(c.get("book_id")), str(c.get("locator"))) in allowed
                       for c in (p.get("citations") or []) if isinstance(c, dict))
        pts = [p for p in pts if backed(p)]
        if lang == "ar":
            text = "ما بعرف بشكل أكيد: المصادر عندي ما بتغطي هالسؤال كفاية." + \
                (" هاد اللي بتقوله المصادر فعلاً:" if pts else "")
        else:
            text = "I don't know for sure: my sources don't cover this well enough." + \
                (" Here is what they do say:" if pts else "")
        conf_out = None
    else:
        text = str(obj.get("answer") or "").strip()
        conf_out = round(conf, 2)
    lines = [text]
    if pts:
        lines.append("")
        lines += [f"• {p['text']}" for p in pts]
    if conf_out is not None:
        lines.append("")
        lines.append((f"ثقتي: {pct(conf_out)}" if lang == "ar" else f"Confidence: {pct(conf_out)}"))
    if obj.get("open_question"):
        lines.append(("لسا مش معروف: " if lang == "ar" else "Still open: ") + str(obj["open_question"]))
    if cites:
        lines.append("المصادر:" if lang == "ar" else "Sources:")
        seen = set()
        for b, loc in cites[:6]:
            if (b, loc) in seen:
                continue
            seen.add((b, loc))
            lines.append(f"• {titles.get(b, b)} — {loc}")
    return "\n".join(lines).strip(), conf_out, {"sub_answers": sub_answers, "citations": [list(c) for c in cites]}


SUMMARY_PROMPT = ("Summarize this source for the owner using ONLY the excerpts. "
                  'Reply with ONLY JSON: {"summary":"<under 900 characters>","key_points":["...", "..."],'
                  '"coverage":<0.5-1.0, how well the excerpts represent the whole source>}.')


def run_summarize(model, task: Task, ctx: Ctx, *, library, cap: float) -> tuple[str, float | None, dict]:
    lang = task.lang
    ref = task.params.get("source") or task.params.get("topic") or task.request
    ctx.step("finding the source")
    b = find_source(library, ref)
    if b is None:
        raise TaskError("source not found in the library" if lang == "en" else "ما لقيت هالمصدر بالمكتبة")
    chunks = library.chunks_of(b.id)
    sample = _sample_chunks(chunks, 12000)
    ctx.step(f"reading {len(sample)} of {len(chunks)} parts of {b.title}")
    obj = _json(model, SUMMARY_PROMPT + " " + LANG_LINE[lang],
                f"Source: {b.title}\n\n" + "\n\n".join(f"[{loc}]\n{t}" for loc, t in sample), max_tokens=1400)
    try:
        cov = max(0.5, min(1.0, float(obj.get("coverage"))))
    except (TypeError, ValueError):
        cov = 0.6
    conf = round(min(cov, basis_cap([b.source_kind or "file"], cap), NARRATIVE_CAP), 2)   # a summary: max 0.75
    lines = [str(obj.get("summary") or "").strip(), ""]
    lines += [f"• {k}" for k in (obj.get("key_points") or [])[:7] if str(k).strip()]
    lines.append("")
    lines.append((f"ثقتي إنه الملخّص بيمثّل المصدر: {pct(conf)} (قريت {len(sample)} من {len(chunks)} جزء)" if lang == "ar"
                  else f"Confidence the summary represents the source: {pct(conf)} (read {len(sample)} of {len(chunks)} parts)"))
    lines.append(("المصدر: " if lang == "ar" else "Source: ") + b.title)
    return "\n".join(lines).strip(), conf, {"source_id": b.id}


FACTS_PROMPT = ("Extract short, self-contained factual claims that this source actually states (no opinions, no "
                "inferences of your own). Each fact under 300 characters, in English, naming the paper. "
                'Reply with ONLY JSON: {"facts":["...", "..."]}.')


def run_extract_facts(model, task: Task, ctx: Ctx, *, library, notes, store: TaskStore, sync=None, audit=None
                      ) -> tuple[str, float | None, dict]:
    lang = task.lang
    if notes is None:
        raise TaskError("no notebook")
    ref = task.params.get("source") or task.params.get("topic") or task.request
    ctx.step("finding the source")
    b = find_source(library, ref)
    if b is None:
        raise TaskError("source not found in the library" if lang == "en" else "ما لقيت هالمصدر بالمكتبة")
    left_today = FACTS_PER_DAY - store.counter("facts")
    limit = max(0, min(FACTS_PER_TASK, left_today))
    if limit == 0:
        raise TaskError("daily fact limit reached" if lang == "en" else "وصلنا حد المعلومات لليوم")
    sample = _sample_chunks(library.chunks_of(b.id), 12000)
    ctx.step(f"reading {len(sample)} parts of {b.title}")
    obj = _json(model, FACTS_PROMPT, f"Source: {b.title}\nAt most {limit} facts.\n\n" +
                "\n\n".join(f"[{loc}]\n{t}" for loc, t in sample), max_tokens=1800)
    existing = {n.fact.strip().casefold() for n in notes.list(limit=5000)}
    real = (b.source_kind or "file") in REAL_SOURCE_KINDS
    saved, linked = [], 0
    for f in (obj.get("facts") or [])[:limit]:
        f = str(f).strip()
        if len(f) < 12 or f.casefold() in existing:
            continue
        ctx.check()
        try:
            # a fact read from written (not original) text is marked so it never links to a paper, even by arXiv id
            fact = f if real else f"{f} (model-written source)"
            note = notes.add(fact, topic=b.title[:80], origin="task", cites=b.id if real else "", library=library)
        except Exception as e:
            log.info("fact skipped (%s)", type(e).__name__)
            continue
        saved.append(note.id)
        linked += 1 if note.cites else 0
        existing.add(f.casefold())
        if sync is not None:
            from .sync import safe_call
            safe_call(sync, "note_put", note)
    store.bump("facts", len(saved))
    if audit:
        audit.append("task_extract_facts", origin="task", task=task.id, source=b.id, saved=len(saved), linked=linked)
    ctx.step(f"saved {len(saved)} facts ({linked} linked to the source)")
    if lang == "ar":
        kind_note = "مربوطة بالمصدر وبتنحسب دليل" if real else "المصدر نص مكتوب مش أصلي، فسقفها 70%"
        text = f"حفظت {len(saved)} معلومة من «{b.title}» ({kind_note})."
    else:
        kind_note = "linked to the source, so they count as evidence" if real else "the source is written text, so they stay capped at 70%"
        text = f"Saved {len(saved)} facts from “{b.title}” ({kind_note})."
    return text, None, {"source_id": b.id, "saved": saved}


def run_fetch_url(task: Task, ctx: Ctx, *, library, sync=None, audit=None, fetch=safe_fetch) -> tuple[str, float | None, dict]:
    lang = task.lang
    url = (task.params.get("url") or "").strip()
    if not url:
        m = re.search(r"https?://\S+", task.request)
        url = m.group(0) if m else ""
    if not url:
        raise TaskError("no url")
    ctx.step(f"fetching {url[:120]}")
    try:
        body, ctype, final = fetch(url)
    except FetchRefused as e:
        raise TaskError(f"fetch refused: {e}") from None
    title = ""
    if ctype in ("application/pdf",) or body[:5] == b"%PDF-":
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "page.pdf"
            p.write_bytes(body)
            try:
                meta = library.add(p, "page.pdf", title=task.params.get("title") or final.rsplit("/", 1)[-1][:120],
                                   origin="task", added_by="task", source_kind="url", source_url=final)
            except BookError as e:
                raise TaskError(f"could not add: {e}") from None
    else:
        raw = body.decode("utf-8", errors="replace")
        if "html" in ctype or "<html" in raw[:2000].lower():
            title = _html_title(raw)
            text = _html_text(raw)
        else:
            text = raw
        if len(text.strip()) < 200:
            raise TaskError("page has too little text")
        try:
            meta = library.add_text(task.params.get("title") or title or final[:120], text, origin="task",
                                    filename="page.md", source_kind="url", source_url=final)
        except BookError as e:
            raise TaskError(f"could not add: {e}") from None
    if sync is not None:
        from .sync import safe_call
        safe_call(sync, "source_put", meta)
    if audit:
        audit.append("task_fetch_url", origin="task", task=task.id, id=meta.id, url=final, chunks=meta.chunks)
    ctx.step(f"added source {meta.id} ({meta.chunks} parts)")
    text = (f"ضفت الصفحة للمكتبة: «{meta.title}» ({meta.chunks} جزء). المعرّف: {meta.id}" if lang == "ar"
            else f"Added the page to the library: “{meta.title}” ({meta.chunks} parts). id: {meta.id}")
    return text, None, {"source_id": meta.id, "url": final}


# ---------------------------------------------------------------- the worker

def thought_result(th, t: Task) -> tuple[str, float | None, dict]:
    """A Thought as a task result: the short message (+ how to see the full chain) and the chain in result_data."""
    tail = (f"\n\n(التفاصيل الكاملة: /details {t.id})" if t.lang == "ar" else f"\n\n(Full chain: /details {t.id})")
    data = dict(th.data)
    data["details"] = th.details[:12000]
    return th.text + tail, th.confidence, data


CALIBRATED_KINDS = ("research", "analyze", "summarize", "think", "inspire", "reflect", "extract_facts")
_HAS_CONF = ("ثقتي", "ثقة:", "Confidence", "confidence", "ما بعرف بشكل أكيد", "I don't know for sure")


def calibration_note(t: Task) -> str:
    """A one-line calibration footer for a finished background task (same philosophy as live answers): the confidence
    when there is one, an honest «hypothesis» label when there is not. Nothing is added when the text already
    states its confidence, or for kinds that make no claim (reminders, fetches, the radar has its own note)."""
    if t.kind not in CALIBRATED_KINDS or any(m in (t.result or "") for m in _HAS_CONF):
        return ""
    ar = t.lang != "en"
    if t.kind in ("inspire", "reflect"):
        return ("\n\n📏 هاي أفكار وإلهام، يعني فرضيات مش حقائق." if ar else
                "\n\n📏 These are ideas: hypotheses, not facts.")
    if t.confidence is None:
        return ("\n\n📏 ثقتي أقل من إني أعتبرها مؤكدة، فتعامل معها كمسودة وراجع المصادر." if ar else
                "\n\n📏 My confidence is below what I call sure: treat this as a draft and check the sources.")
    pct = round(100 * float(t.confidence))
    return (f"\n\n📏 ثقتي: {pct}% (معايرة: تحت 55% بقول ما بعرف)." if ar else
            f"\n\n📏 Confidence: {pct}% (calibrated: below 55% I say I don't know).")


class TaskWorker:
    """Background executor. Only the Telegram bot process on the box runs one (avoids double runs)."""

    def __init__(self, store: TaskStore, *, model, library=None, notes=None, sync=None, audit=None,
                 send: Callable[[Task, str, bool], None] | None = None, executor: str = "box",
                 threshold: float = 0.55, cap: float = 0.95, workers: int = 1, poll: float = 5.0,
                 fetcher=None, daily_cap: int = DAILY_CAP, clock=time.monotonic, sleep=time.sleep,
                 analyze_fn=None, inspire_fn=None, think_fn=None, reflect_fn=None, fetch=safe_fetch, gate=None,
                 skills=None, radar_fn=None):
        self.store, self.model, self.library, self.notes = store, model, library, notes
        self.sync, self.audit, self.send, self.executor = sync, audit, send, executor
        self.threshold, self.cap, self.poll = threshold, cap, poll
        self.workers = max(1, min(int(workers or 1), 2))
        self.fetcher, self.daily_cap, self.clock, self.sleep = fetcher, daily_cap, clock, sleep
        self.analyze_fn, self.inspire_fn, self.think_fn, self.reflect_fn = analyze_fn, inspire_fn, think_fn, reflect_fn
        self.fetch = fetch
        self.gate = gate                 # callable -> bool: only the leader host runs tasks (None = always)
        self.skills = skills             # optional SkillStore: a sure expert answer is kept as an (untested) recipe
        self.radar_fn = radar_fn         # the daily AI radar (ai_radar.Radar.run_task); None = not on this host
        self._active = 0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._claim = threading.Lock()
        self._paused = threading.Event()   # /stop: no new task starts until /resume

    # -- sync glue
    def publish(self, t: Task) -> None:
        if self.sync is not None:
            from .sync import safe_call
            safe_call(self.sync, "task_put", t)

    def _pull(self) -> None:
        if self.sync is not None:
            from .sync import safe_pull
            safe_pull(self.sync)

    def _audit(self, action: str, t: Task, **kw) -> None:
        if self.audit:
            try:
                self.audit.append(action, origin="task", task=t.id, kind=t.kind, created_by=t.created_by, **kw)
            except Exception:
                pass

    # -- lifecycle
    def adopt(self, previous: str | None = None) -> int:
        """This host just became the leader: tasks another host left running are queued again for us."""
        if self._active:
            return 0
        n = 0
        for t in self.store.recover(self.executor):
            self._audit("task_recovered", t, status=t.status, previous=previous or "")
            self.publish(t)
            n += 1
        if n:
            log.info("took over %d task(s) from %s", n, previous or "another host")
        return n

    def start(self) -> None:
        if self.gate is None or self.gate():
            self.adopt()
        for i in range(self.workers):
            th = threading.Thread(target=self._loop, name=f"othman-task-{i}", daemon=True)
            th.start()
            self._threads.append(th)
        log.info("task worker on (%d thread%s, executor %s)", self.workers, "" if self.workers == 1 else "s", self.executor)

    def stop(self) -> None:
        self._stop.set()

    # ---------------------------------------------------------------- /stop and /resume (owner's spec, stage 2)
    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def running(self) -> list[Task]:
        return self.store.list(status="running", limit=50)

    def stop_all(self, why: str = "stopped by the owner (/stop)") -> list[Task]:
        """Stop every worker NOW: no new task starts, and each running task is marked canceled at once (its thread
        finds out at its next step and its late result is thrown away). Returns the tasks that were stopped."""
        self._paused.set()
        stopped = []
        for t in self.running():
            t.cancel_requested = True
            t.status, t.finished_at = "canceled", iso(utc_now())
            t.rev += 1
            t.step(why)
            self.store.save(t)
            self.publish(t)
            self._audit("task_stop", t)
            stopped.append(t)
        return stopped

    def resume(self) -> None:
        self._paused.clear()

    def _stopped(self, t: Task) -> bool:
        cur = self.store.get(t.id)
        return cur is not None and cur.status == "canceled"

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                did = self.tick()
            except Exception as e:   # the worker must never die
                log.warning("task worker tick failed (%s)", type(e).__name__)
                did = False
            if not did:
                self._stop.wait(self.poll)

    def tick(self, now: datetime | None = None) -> bool:
        """One round: pull, settle cancels, run at most one due task. True if a task ran."""
        if self.gate is not None and not self.gate():
            return False                 # standby: the leader host runs the tasks
        if self._paused.is_set():
            return False                 # /stop: nothing new starts until /resume
        self._pull()
        now = now or utc_now()
        for t in self.store.list(status="queued", limit=200):
            if t.cancel_requested:
                self._finish_cancel(t)
        if self.store.counter("runs", now=now) >= self.daily_cap:
            return False
        with self._claim:
            t = self.store.claim_next(self.executor, now=now)
        if t is None:
            return False
        self.store.bump("runs", now=now)
        self.publish(t)
        self._audit("task_start", t, attempt=t.attempts)
        self._active += 1
        try:
            self.run_task(t)
        finally:
            self._active -= 1
        return True

    def _finish_cancel(self, t: Task) -> None:
        t.status, t.finished_at = "canceled", iso(utc_now())
        t.rev += 1
        t.step("canceled")
        self.store.save(t)
        self.publish(t)
        self._audit("task_cancel", t)
        if self.send and t.notify:
            self.send(t, T[t.lang]["canceled"].format(id=t.id), False)

    def _progress(self, t: Task, msg: str) -> None:
        return                           # no progress chatter: one line when it starts, then just the answer

    def run_task(self, t: Task) -> None:
        ctx = Ctx(t, self.store, clock=self.clock, on_progress=self._progress, publish=self.publish, gate=self.gate)
        try:
            text, conf, data = self._dispatch(t, ctx)
            cur = self.store.get(t.id) or t
            if cur.cancel_requested:
                raise TaskCanceled("canceled")
            if self._stopped(t):
                return                       # /stop already settled it: the late result is thrown away
            cur.result, cur.confidence, cur.result_data = text[:MAX_RESULT], conf, data or {}
            cur.error, cur.runs, cur.finished_at = "", cur.runs + 1, iso(utc_now())
            cur.rev += 1
            cur.steps = ctx.task.steps
            cur.step("done")
            nxt = next_run(cur.schedule, utc_now()) if cur.schedule and cur.schedule.get("type") != "once" else None
            if nxt is not None:
                cur.status, cur.next_run_at, cur.attempts = "queued", iso(nxt), 0
                cur.step("next run " + describe_schedule(cur.schedule, "en"))
            else:
                cur.status = "done"
            self.store.save(cur)
            self.publish(cur)
            self._audit("task_done", cur, confidence=conf)
            self._save_recipe(cur)
            self._deliver(cur)
        except LostLeader:
            log.info("task %s abandoned: this host is no longer the leader", t.id)
        except TaskCanceled:
            cur = self.store.get(t.id) or t
            if cur.status != "canceled":     # /stop already told the owner; no second message
                self._finish_cancel(cur)
        except Exception as e:
            if self._stopped(t):
                return
            self._handle_failure(t, e)

    def _handle_failure(self, t: Task, e: Exception) -> None:
        if isinstance(e, RetryableError):
            self._retry_or_fail(t, f"model busy or unreachable ({e})", backoff=True)
        elif isinstance(e, TaskTimeout):
            self._fail(t, "max runtime reached")
        elif isinstance(e, TaskError):
            self._fail(t, str(e))
        else:
            log.warning("task %s failed: %s", t.id, type(e).__name__, exc_info=(type(e), e, e.__traceback__))
            self._retry_or_fail(t, type(e).__name__, backoff=True)

    def _save_recipe(self, t: Task) -> None:
        """Voyager-style: a research / think / analyze task that ended with a sure answer becomes a recipe.
        Never marked tested here (only a successful sandbox run does that)."""
        if self.skills is None or t.kind not in ("research", "think", "analyze") or t.confidence is None \
                or t.confidence < self.threshold or not (t.result or "").strip():
            return
        try:
            from .skills import candidate_from_answer
            data = t.result_data or {}
            pts = [str(p.get("text") if isinstance(p, dict) else p) for p in (data.get("key_points") or [])]
            q = t.params.get("topic") or t.request
            sk = candidate_from_answer(f"{t.kind}: {q}", t.result, pts, t.confidence, t.kind)
            sk.problem = q[:1000]
            self.skills.save(sk)
        except Exception as e:
            log.info("recipe not saved (%s)", type(e).__name__)

    def _retry_or_fail(self, t: Task, why: str, *, backoff: bool) -> None:
        cur = self.store.get(t.id) or t
        if cur.attempts < MAX_ATTEMPTS:
            wait = 60 * (2 ** (cur.attempts - 1))
            cur.status, cur.next_run_at, cur.error = "queued", iso(utc_now() + timedelta(seconds=wait)), why
            cur.rev += 1
            cur.step(f"will retry in {wait}s: {why}")
            self.store.save(cur)
            self.publish(cur)
            self._audit("task_retry", cur, why=why)
        else:
            self._fail(cur, why)

    def _fail(self, t: Task, why: str) -> None:
        cur = self.store.get(t.id) or t
        cur.status, cur.error, cur.finished_at = "failed", why[:300], iso(utc_now())
        cur.rev += 1
        cur.step(f"failed: {why[:200]}")
        if cur.schedule and cur.schedule.get("type") != "once":
            nxt = next_run(cur.schedule, utc_now())
            if nxt is not None:      # a recurring task keeps its schedule after a failed run
                cur.status, cur.next_run_at, cur.attempts = "queued", iso(nxt), 0
        self.store.save(cur)
        self.publish(cur)
        self._audit("task_failed", cur, why=why[:200])
        if self.send and cur.notify:
            self.send(cur, T[cur.lang]["failed"].format(id=cur.id, why=why[:200]), False)

    def _deliver(self, t: Task) -> None:
        if not (self.send and t.notify):
            return
        if t.kind == "radar" and not (t.result or "").strip():
            return                           # the radar skipped today (learning off, already ran): no message
        if t.kind == "reminder":
            self.send(t, T[t.lang]["reminder"].format(text=t.result), t.voice)
            return
        head = T[t.lang]["done"].format(id=t.id, kind=kind_label(t.kind, t.lang))
        body = t.result + calibration_note(t) if t.status == "done" else t.result
        self.send(t, (head + "\n\n" if head else "") + body, t.voice)

    # -- kinds
    def _dispatch(self, t: Task, ctx: Ctx) -> tuple[str, float | None, dict]:
        topic = t.params.get("topic") or t.request
        if t.kind == "reminder":
            ctx.step("reminding")
            return (topic, None, {})
        if t.kind == "research":
            return run_research(self.model, t, ctx, library=self.library, notes=self.notes,
                                threshold=self.threshold, cap=self.cap)
        if t.kind == "summarize":
            return run_summarize(self.model, t, ctx, library=self.library, cap=self.cap)
        if t.kind == "extract_facts":
            return run_extract_facts(self.model, t, ctx, library=self.library, notes=self.notes, store=self.store,
                                     sync=self.sync, audit=self.audit)
        if t.kind == "fetch_url":
            return run_fetch_url(t, ctx, library=self.library, sync=self.sync, audit=self.audit, fetch=self.fetch)
        if t.kind == "analyze":
            ctx.step("analyzing")
            from .explore import analyze as run_analysis, format_analysis
            r = run_analysis(self.model, topic, library=self.library, notes=self.notes, fetcher_factory=self.fetcher,
                             threshold=self.threshold, cap=self.cap, lang=t.lang)
            return format_analysis(r), (None if r.conclusion_uncertain else r.conclusion_confidence), {}
        if t.kind in ("inspire", "reflect"):     # inspiration defaults to the تأمل mode
            if self.reflect_fn is not None:
                return self.reflect_fn(t, ctx)
            from .reasoning import contemplate
            th = contemplate(self.model, topic, library=self.library, notes=self.notes, lang=t.lang,
                             threshold=self.threshold, cap=self.cap, step=ctx.step)
            return thought_result(th, t)
        if t.kind == "think":
            if self.think_fn is not None:
                return self.think_fn(t, ctx)
            from .reasoning import think
            th = think(self.model, topic, library=self.library, notes=self.notes, lang=t.lang,
                       threshold=self.threshold, cap=self.cap, step=ctx.step)
            return thought_result(th, t)
        if t.kind == "radar":
            if self.radar_fn is None:
                raise TaskError("the AI radar is not available on this host")
            return self.radar_fn(t, ctx)
        raise TaskError("unknown kind")
