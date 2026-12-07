"""How Othman thinks: three levels.

fast    the normal chat / book answer (unchanged, elsewhere)
deep    think(): frame -> decompose -> first principles, base rates, Fermi -> competing hypotheses -> evidence per
        sub-question (claims cited to excerpts) -> steelman + pre-mortem -> self-critique and revision -> 2 samples
        (self-consistency) -> reconcile -> calibrated answer + what would change my mind + next best step
تأمل    contemplate(): slow observation without judgment -> divergent angles -> distant analogies -> inversion and
        constraints -> incubation (second pass, other persona, hotter) -> synthesis -> analytic critique + calibration

Calibration is enforced in code, not left to the model:
  * global cap 0.95; anything not resting on a file/url source is capped at 0.70 (INFERENCE_CAP)
  * disagreement between samples lowers confidence
  * below 0.55 the answer opens with «ما بعرف بشكل أكيد» and only labelled hypotheses follow
  * contemplation ideas are «إلهام/فرضية», never facts; their confidence never exceeds 0.70
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from .books import basis_cap
from .retrieve import search_knowledge

log = logging.getLogger(__name__)

GLOBAL_CAP = 0.95
INFERENCE_CAP = 0.70
IDK_THRESHOLD = 0.55
DEEP_BUDGET_S = 240.0
REFLECT_BUDGET_S = 240.0

THINKING_STYLE = (
    "Thinking style (Othman): be honest before being impressive. Separate what a source says (fact) from what you "
    "infer (inference) and say which is which. Think in probabilities, not certainties. When evidence is weak, say "
    "«ما بعرف» / \"I don't know\" plainly instead of filling the gap. Prefer first principles and base rates over "
    "authority; look for the strongest case against your own view.")
ARTIST_STYLE = (
    "Artist mind (Othman in تأمل): curious, patient, connects distant things, has an aesthetic sense for what is "
    "simple and alive, and stays humble: everything you produce here is inspiration and hypothesis, not fact.")

SELF = ("Context about yourself: you are Othman (عثمان), an AI personal assistant (a Telegram bot on a Linux box and a "
        "tool inside Claude) with a local library of research papers, a notes memory, background tasks, and calibrated "
        "confidence. When the owner asks about Othman, he means you, this AI system, not a human.")

LANG = {"ar": "Write every text field in natural Palestinian/Levantine Arabic (simple, warm, not stiff MSA). "
              "Keep names, numbers and paper ids as written.",
        "en": "Write every text field in clear, plain English."}


def _json(model, system: str, user: str, *, max_tokens: int = 2500, temperature: float = 0,
          effort: str | None = "high") -> dict:
    """One JSON call; reasoning_effort when the model supports it; one re-ask on a malformed reply."""
    last: Exception | None = None
    for attempt in range(2):
        try:
            try:
                raw = model.complete_json(system, user, max_tokens=max_tokens, temperature=temperature,
                                          reasoning_effort=effort)
            except TypeError:   # models without reasoning_effort (stub, tests)
                raw = model.complete_json(system, user, max_tokens=max_tokens, temperature=temperature)
            m = re.search(r"\{.*\}", raw or "", re.S)
            if not m:
                raise ValueError("no json")
            return json.loads(m.group(0))
        except Exception as e:
            from .retry import RetryableError
            if isinstance(e, RetryableError):
                raise
            last = e
            max_tokens = int(max_tokens * 1.5)
    raise ValueError(f"model reply unusable ({type(last).__name__})")


def _f(x, lo=0.5, hi=1.0, default=0.6) -> float:
    try:
        return max(lo, min(hi, float(x)))
    except (TypeError, ValueError):
        return default


def pct(x: float) -> str:
    return f"{round(100 * x)}%"


# ------------------------------------------------------------------ routing

_FORCE = [
    (re.compile(r"^\s*(?:/reflect|/تأمل|/تامل|تأمّل|تأمل|تامل)\b[\s:،,-]*", re.I), "reflect"),
    (re.compile(r"^\s*(?:/think|فكّر بعمق|فكر بعمق|فكّر|فكر|think deeply|think hard)\b[\s:،,-]*", re.I), "deep"),
    (re.compile(r"^\s*(?:/fast|بسرعة|quick)\b[\s:،,-]*", re.I), "fast"),
]
_DEEP_HINTS = re.compile(
    r"(قارن|مقارنة|الفرق بين|أحسن طريقة|افضل طريقة|أفضل طريقة|ليش|لماذا|كيف بقدر|كيف أبني|كيف ابني|استراتيجي|"
    r"خطة|إيجابيات|سلبيات|إيش الأفضل|شو الأفضل|شو أحسن|بتنصحني|حلّل|trade-?off|compare|versus|\bvs\.?\b|"
    r"\bwhy\b|best way|how should|strategy|pros and cons|should i|design|architecture)", re.I)
_REFLECT_HINTS = re.compile(
    r"(معنى|إلهام|الهام|تخيّل|تخيل|شو لو|ماذا لو|فلسف|جمال|إبداع|ابداع|أفكار جديدة|كيف ممكن .{0,40}يصير|"
    r"meaning|inspir|imagine|what if|creative|beauty|philosoph|how might)", re.I)


def force_mode(text: str) -> tuple[str | None, str]:
    """An explicit trigger at the start of the message wins: returns (mode, text without the trigger)."""
    for rx, mode in _FORCE:
        m = rx.match(text or "")
        if m and (text[m.end():].strip() or mode == "fast"):
            return mode, text[m.end():].strip()
    return None, (text or "").strip()


def route(text: str) -> str:
    """fast | deep | reflect. Simple questions stay fast; complex ones think; open-ended/creative ones contemplate."""
    mode, body = force_mode(text)
    if mode:
        return mode
    words = len(body.split())
    if _REFLECT_HINTS.search(body) and words >= 4:
        return "reflect"
    if _DEEP_HINTS.search(body) and words >= 5:
        return "deep"
    if words >= 40 and body.count("?") + body.count("؟") >= 2:
        return "deep"
    return "fast"


# ------------------------------------------------------------------ results

@dataclass
class Thought:
    mode: str                     # "deep" | "reflect"
    text: str                     # the message for the owner (short conclusion + compact how-I-thought)
    confidence: float | None      # None = below the IDK threshold (or ideas only)
    details: str                  # the full chain for /details
    data: dict = field(default_factory=dict)


class _Budget:
    def __init__(self, seconds: float, clock=time.monotonic):
        self.clock, self.t0, self.seconds = clock, clock(), seconds

    def left(self) -> float:
        return self.seconds - (self.clock() - self.t0)


# ------------------------------------------------------------------ deep thinking

FRAME = (
    "You are Othman thinking carefully before answering. " + THINKING_STYLE + " " + SELF + " Do the first moves of a strong "
    "thinker: restate the real question, define what a good answer must satisfy, break it into 2-4 sub-questions a "
    "research library can answer (with English search keywords; keep names like ReAct, Toolformer, MemGPT), reason "
    "from first principles, give a base rate or reference class if one applies, a quick Fermi estimate if numbers "
    "matter (else empty), and 2-3 genuinely competing hypotheses/answers (one short sentence each). Keep every field brief. "
    'Reply with ONLY JSON: {"restated":"...","success_criteria":["..."],"sub_questions":[{"q":"...","keywords":"..."}],'
    '"first_principles":"...","base_rate":"...","fermi":"...","hypotheses":["...","..."]}.')

EVIDENCE = (
    "You are Othman reading evidence. For EACH sub-question write 1-4 short claims using the numbered excerpts. "
    "A claim that an excerpt directly supports is type \"fact\" and lists the excerpt ids it rests on (e.g. [\"E3\"]). "
    "Anything you add from your own knowledge or reasoning is type \"inference\" with no ids. Synthesize across "
    "excerpts (comparisons are fine when each side has its own excerpt). Never invent ids. "
    'Reply with ONLY JSON: {"subs":[{"q":"...","claims":[{"text":"...","type":"fact|inference","evidence":["E1"]}],'
    '"gap":"<what the excerpts do not cover>"}]}.')

REASON = (
    "You are Othman, reasoning to a final answer. " + THINKING_STYLE + " Using the framing and the claims: write a "
    "draft answer; steelman the strongest opposing view; run a pre-mortem («لو طلع جوابي غلط، ليش؟» / if my answer "
    "turns out wrong, why?); critique your draft and revise it. Then give the revised answer (short, direct), 3-5 key "
    "points (each type fact with the excerpt ids it rests on, or type inference), a calibrated probability that the "
    "revised answer is right, what evidence would change your mind, and the next best step for the owner. "
    "Keep facts and inferences separate. Every field except answer is at most 2 short sentences. "
    'Reply with ONLY JSON: {"draft":"...","steelman":"...","premortem":"...","critique":"...","answer":"<under 700 '
    'characters>","core":"<the answer in one line>","key_points":[{"text":"...","type":"fact|inference",'
    '"evidence":["E1"]}],"confidence":<0.5-1.0>,"change_mind":"...","next_step":"..."}.')

RECONCILE = (
    "Two independent reasoning passes answered the same question. Judge how much they agree on the substance "
    "(0 = contradict, 1 = same conclusion), then write one merged answer that keeps only what survives both "
    "(where they disagree, say so). Keep fact/inference labels and excerpt ids. "
    'Reply with ONLY JSON: {"agreement":<0-1>,"disagreement":"<where they differ, or empty>","answer":"<under 700 '
    'characters>","key_points":[{"text":"...","type":"fact|inference","evidence":["E1"]}],"change_mind":"...",'
    '"next_step":"..."}.')


def _evidence_blocks(hits, limit_chars: int = 11000) -> tuple[list[str], dict]:
    blocks, by_id, used = [], {}, 0
    for i, h in enumerate(hits, 1):
        eid = f"E{i}"
        b = f"[{eid}] {h.title} | {h.locator}\n{(h.text or '')[:850]}"
        if used + len(b) > limit_chars:
            break
        blocks.append(b)
        by_id[eid] = h
        used += len(b)
    return blocks, by_id


_IDS = re.compile(r"\s*[\(\[]?\bE\d{1,2}(?:\s*[,،و]\s*E\d{1,2})*\b[\)\]]?")


def _no_ids(text) -> str:
    """Excerpt ids are for the pipeline; the owner sees source titles instead."""
    return _IDS.sub("", str(text or "")).strip()


def _clean_points(points, by_id: dict) -> list[dict]:
    out = []
    for p in points or []:
        if not isinstance(p, dict) or not str(p.get("text") or "").strip():
            continue
        ev = [str(e).strip("[] ") for e in (p.get("evidence") or []) if str(e).strip("[] ") in by_id]
        kind = "fact" if ev and str(p.get("type", "fact")).lower() != "inference" else "inference"
        out.append({"text": str(p["text"]).strip(), "type": kind, "evidence": ev if kind == "fact" else []})
    return out


def calibrate(sample_confs: list[float], points: list[dict], by_id: dict, *, agreement: float | None,
              cap: float = GLOBAL_CAP) -> tuple[float, list[str]]:
    """Deterministic confidence. Returns (confidence, notes on what limited it)."""
    notes = []
    conf = sum(sample_confs) / len(sample_confs) if sample_confs else 0.6
    facts = [p for p in points if p["type"] == "fact"]
    infer = [p for p in points if p["type"] == "inference"]
    if facts:
        bases = [getattr(by_id[e], "basis", "file") for p in facts for e in p["evidence"]]
        ccap = basis_cap(bases, cap)
    else:
        ccap = min(cap, INFERENCE_CAP)
        notes.append("no sourced point: capped at 70%")
    if infer and len(infer) > len(facts):
        ccap = min(ccap, INFERENCE_CAP)
        notes.append("mostly inference: capped at 70%")
    if conf > ccap:
        conf = ccap
    if len(sample_confs) >= 2:
        spread = max(sample_confs) - min(sample_confs)
        if spread > 0.15:
            conf -= spread / 2
            notes.append(f"samples' confidence differed by {round(100 * spread)} points")
    if agreement is None:
        conf -= 0.05
        notes.append("only one reasoning pass (budget)")
    elif agreement < 0.8:
        conf -= (0.8 - agreement) * 0.6
        notes.append(f"passes agreed {round(100 * agreement)}%")
    return round(max(0.5, min(conf, cap, ccap)), 2), notes


T = {
    "ar": {"idk": "ما بعرف بشكل أكيد.", "idk_tail": "هاد اللي بقدر أقوله، وأغلبه فرضيات مش مؤكدة:",
           "how": "كيف فكّرت", "hyp": "الاحتمالات اللي وزنتها", "against": "أقوى رأي ضدي", "pm": "لو طلعت غلطان، ليش",
           "change": "شو بيغيّر رأيي", "next": "الخطوة الجاية", "conf": "ثقتي", "src": "المصادر", "inf": "استنتاج",
           "agree": "اتفاق المحاولتين", "details": "للتفاصيل الكاملة: /details", "fact": "حقيقة من مصدر"},
    "en": {"idk": "I don't know for sure.", "idk_tail": "Here is what I can say; most of it is unconfirmed hypothesis:",
           "how": "How I thought", "hyp": "Hypotheses I weighed", "against": "Strongest view against me",
           "pm": "If I'm wrong, why", "change": "What would change my mind", "next": "Next best step",
           "conf": "Confidence", "src": "Sources", "inf": "inference", "agree": "agreement between passes",
           "details": "Full chain: /details", "fact": "sourced fact"},
}


def _point_line(p: dict, by_id: dict, lang: str) -> str:
    if p["type"] == "fact":
        tags = ", ".join(f"{by_id[e].title} {by_id[e].locator}" for e in p["evidence"][:2])
        return f"• {p['text']} [{tags}]"
    return f"• {p['text']} ({T[lang]['inf']})"


def budget_low(model) -> bool:
    """True when the model's free-tier budget is tight (it has fallen back, or the per-minute allowance is low)."""
    fn = getattr(model, "budget_low", None)
    try:
        return bool(fn()) if callable(fn) else False
    except Exception:
        return False


def think(model, question: str, *, library=None, notes=None, lang: str = "ar", threshold: float = IDK_THRESHOLD,
          cap: float = GLOBAL_CAP, samples: int = 2, budget_s: float = DEEP_BUDGET_S, effort: str = "high",
          step: Callable[[str], None] | None = None, clock=time.monotonic) -> Thought:
    step = step or (lambda m: None)
    from . import roles
    model = roles.for_mode(model, "expert", topic=question, kind="think")       # role layer (brief item 1)
    lang = lang if lang in T else "en"
    tt = T[lang]
    cap = min(cap, GLOBAL_CAP)
    budget = _Budget(budget_s, clock)
    low = budget_low(model)
    if low:                       # near the limit: one pass, lighter thinking, smaller replies; normal chat keeps its budget
        samples, effort = 1, ("low" if effort == "medium" else "medium" if effort == "high" else effort)
        log.info("deep: free-tier budget is tight, using %d sample at effort=%s", samples, effort)
    mt = 2500 if low else 5000

    step("framing the question")
    try:
        frame = _json(model, FRAME + " " + LANG[lang], question, max_tokens=3000, temperature=0.2, effort=effort)
    except ValueError:
        frame = {}
    subs = [s for s in (frame.get("sub_questions") or []) if isinstance(s, dict) and str(s.get("q") or "").strip()][:4]
    if not subs:
        subs = [{"q": question, "keywords": ""}]

    # evidence per sub-question (several named papers each get their own share)
    merged = {}
    per_sub = []
    for i, s in enumerate(subs, 1):
        step(f"evidence {i}/{len(subs)}: {str(s['q'])[:70]}")
        q = f"{s['q']} {s.get('keywords') or ''}".strip()
        hits = search_knowledge(q, library=library, notes=notes, model=None, k=5, min_note_overlap=1)
        per_sub.append([(h.book_id, h.locator) for h in hits])
        for h in hits:
            key = (h.book_id, h.locator)
            if key not in merged or h.score > merged[key].score:
                merged[key] = h
    # keep each sub-question's top hits first, then the rest by score
    order, seen = [], set()
    for keys in per_sub:
        for key in keys[:3]:
            if key not in seen:
                seen.add(key); order.append(merged[key])
    for h in sorted(merged.values(), key=lambda h: -h.score):
        if (h.book_id, h.locator) not in seen:
            seen.add((h.book_id, h.locator)); order.append(h)
    blocks, by_id = _evidence_blocks(order[:16])

    claims_txt, ev = "", {"subs": []}
    if blocks:
        step("reading the evidence")
        sq = "\n".join(f"- {s['q']}" for s in subs)
        try:
            ev = _json(model, EVIDENCE + " " + LANG[lang],
                       f"Question: {question}\nSub-questions:\n{sq}\n\nExcerpts:\n\n" + "\n\n".join(blocks),
                       max_tokens=4000, temperature=0, effort="medium")
        except ValueError:
            ev = {"subs": []}
        lines = []
        for sub in ev.get("subs") or []:
            if not isinstance(sub, dict):
                continue
            lines.append(f"Sub-question: {sub.get('q', '')}")
            for c in _clean_points(sub.get("claims"), by_id):
                tag = ",".join(c["evidence"]) if c["type"] == "fact" else "inference"
                lines.append(f"  - [{tag}] {c['text']}")
            if sub.get("gap"):
                lines.append(f"  gap: {sub['gap']}")
        claims_txt = "\n".join(lines)
    framing = json.dumps({k: frame.get(k) for k in ("restated", "success_criteria", "first_principles", "base_rate",
                                                     "fermi", "hypotheses")}, ensure_ascii=False)
    # the reasoning passes see the claims and an id->source index, not the raw excerpts again (fewer tokens, so
    # fewer rate-limit stalls); claims already carry the evidence
    index = "\n".join(f"{e} = {h.title} {h.locator}" for e, h in by_id.items())
    user = (f"Question: {question}\n\nFraming: {framing}\n\nClaims from evidence (ids refer to excerpts):\n"
            f"{claims_txt or '(no library evidence found: everything you say is inference)'}\n\n"
            + (f"Excerpt index:\n{index}" if index else ""))

    passes = []
    temps = [0.2, 0.7, 1.0][:max(1, min(samples, 3))]
    for i, temp in enumerate(temps, 1):
        if i > 1 and budget.left() < 60:
            step("time budget: skipping the extra pass")
            break
        step(f"reasoning pass {i}/{len(temps)} (steelman, pre-mortem, self-critique)")
        try:
            passes.append(_json(model, REASON + " " + LANG[lang], user, max_tokens=mt, temperature=temp,
                                effort=effort))
        except ValueError:
            continue
    if not passes:
        raise ValueError("no reasoning pass succeeded")

    agreement, disagreement = None, ""
    final = passes[0]
    if len(passes) >= 2:
        step("checking the passes against each other")
        both = json.dumps([{k: p.get(k) for k in ("answer", "core", "key_points", "confidence", "change_mind",
                                                     "next_step")} for p in passes], ensure_ascii=False)
        try:
            rec = _json(model, RECONCILE + " " + LANG[lang], f"Question: {question}\n\nPasses:\n{both}",
                        max_tokens=3500, temperature=0, effort="medium")
            agreement = _f(rec.get("agreement"), 0.0, 1.0, 0.5)
            disagreement = str(rec.get("disagreement") or "").strip()
            final = {**passes[0], **{k: v for k, v in rec.items() if v}}
        except ValueError:
            agreement = 0.5
    points = _clean_points(final.get("key_points"), by_id)[:5]
    confs = [_f(p.get("confidence")) for p in passes]
    conf, limits = calibrate(confs, points, by_id, agreement=agreement, cap=cap)
    sure = conf >= threshold

    for k in ("answer", "steelman", "premortem", "change_mind", "next_step"):
        final[k] = _no_ids(final.get(k))
    for p in points:
        p["text"] = _no_ids(p["text"])
    answer = str(final.get("answer") or "").strip()
    out = []
    if sure:
        out.append(answer)
    else:
        out.append(f"{tt['idk']} {tt['idk_tail']}")
        out.append(answer + (f" ({tt['inf']})" if answer else ""))
    if points:
        out.append("")
        out += [_point_line(p, by_id, lang) for p in points]
    hyps = [str(h) for h in (frame.get("hypotheses") or []) if str(h).strip()][:3]
    how = [f"{tt['how']}:"]
    if hyps:
        how.append(f"– {tt['hyp']}: " + " / ".join(hyps))
    if final.get("steelman"):
        how.append(f"– {tt['against']}: {final['steelman']}")
    if final.get("premortem"):
        how.append(f"– {tt['pm']}: {final['premortem']}")
    if final.get("change_mind"):
        how.append(f"– {tt['change']}: {final['change_mind']}")
    if final.get("next_step"):
        how.append(f"– {tt['next']}: {final['next_step']}")
    out.append("")
    out += how
    out.append("")
    agree_s = f" · {tt['agree']} {round(100 * agreement)}%" if agreement is not None else ""
    out.append(f"{tt['conf']}: {pct(conf)}{agree_s}" if sure else f"{tt['conf']}: {pct(conf)} ({tt['idk']}){agree_s}")
    srcs = []
    for p in points:
        for e in p["evidence"]:
            h = by_id[e]
            line = f"• {h.title} — {h.locator}"
            if line not in srcs:
                srcs.append(line)
    if srcs:
        out.append(f"{tt['src']}:")
        out += srcs[:6]

    # the full chain for /details
    d = [f"# {'التفكير العميق' if lang == 'ar' else 'Deep thinking'}: {question}", ""]
    d.append(f"Restated: {frame.get('restated', '')}")
    d.append("Success criteria: " + "; ".join(map(str, frame.get("success_criteria") or [])))
    d.append(f"First principles: {frame.get('first_principles', '')}")
    if frame.get("base_rate"):
        d.append(f"Base rate: {frame['base_rate']}")
    if frame.get("fermi"):
        d.append(f"Fermi: {frame['fermi']}")
    d.append("Hypotheses: " + " | ".join(hyps))
    d.append("Sub-questions: " + " | ".join(str(s["q"]) for s in subs))
    d.append("")
    d.append("Evidence claims:")
    d.append(claims_txt or "(none)")
    for i, p in enumerate(passes, 1):
        d.append("")
        d.append(f"Pass {i}: draft: {p.get('draft', '')}")
        d.append(f"  steelman: {p.get('steelman', '')}")
        d.append(f"  pre-mortem: {p.get('premortem', '')}")
        d.append(f"  critique: {p.get('critique', '')}")
        d.append(f"  revised: {p.get('answer', '')}  (model confidence {p.get('confidence')})")
    d.append("")
    d.append(f"Agreement: {agreement}  {disagreement}")
    d.append(f"Confidence {pct(conf)}; limited by: " + ("; ".join(limits) or "nothing"))
    d.append("Excerpt ids: " + ", ".join(f"{e}={h.title} {h.locator}" for e, h in by_id.items()))
    data = {"mode": "deep", "confidence_raw": confs, "agreement": agreement, "limits": limits,
            "points": points, "citations": sorted({(by_id[e].book_id, by_id[e].locator) for p in points
                                                   for e in p["evidence"]})}
    return Thought("deep", "\n".join(out).strip(), conf if sure else None, "\n".join(d), data)


# ------------------------------------------------------------------ تأمل (contemplation)

OBSERVE = (
    "You are Othman in تأمل, the deepest, slowest mode. " + ARTIST_STYLE + " " + SELF + " Stage 1-4: (1) observe the question "
    "slowly without judging it: what is really there, what is felt, what is assumed; (2) look from 5-7 divergent "
    "angles; (3) bring analogies from fields far away (nature, music, architecture, cooking, history, sport, "
    "biology...); (4) invert it (what if the opposite were true? how would we make it worse?) and add a constraint "
    "that forces creativity. "
    'Reply with ONLY JSON: {"observation":"...","angles":["..."],"analogies":[{"field":"...","link":"..."}],'
    '"inversion":"...","constraint":"..."}.')
INCUBATE = (
    "You are a different mind looking at the same question after a night's sleep: {persona}. "
    "(If the question is about Othman, Othman is an AI assistant, not a person.) You only see the "
    "question and a quiet observation of it, not anyone's ideas. Offer 4-6 fresh ideas, each tied to an analogy "
    "from a distant field. "
    'Reply with ONLY JSON: {{"ideas":[{{"idea":"...","analogy":"..."}}]}}.')
PERSONAS = ["a naturalist who studies how ecosystems learn and heal",
            "a jazz musician who improvises and listens to mistakes",
            "an old craftsman who builds with very few tools"]
SYNTH = (
    "You are Othman finishing a contemplation. " + ARTIST_STYLE + " " + SELF + " From the observation, angles, analogies, "
    "inversion and two waves of ideas: write one short insight (poetic but clear, at most 2 sentences); pick the 3-5 "
    "best ideas (merge duplicates), each with its analogy; choose the strongest and a first small experiment that "
    "could be tried this week and how to know if it worked. "
    'Reply with ONLY JSON: {"insight":"...","ideas":[{"idea":"...","analogy":"..."}],"strongest":"...",'
    '"experiment":"...","signal":"<how we will know it worked>"}.')
CRITIC = (
    "Now switch to the analytic mind. " + THINKING_STYLE + " For the strongest idea: what is its weakest point, "
    "what could go wrong, and how likely is it that the first experiment gives a useful positive signal "
    "(a probability 0.5-1.0)? Use the excerpts if any support or contradict it (cite ids like E1). "
    'Reply with ONLY JSON: {"weakness":"...","risk":"...","support":[{"text":"...","evidence":["E1"]}],'
    '"probability":<0.5-1.0>}.')

RT = {
    "ar": {"ideas": "الأفكار (إلهام/فرضية، مش حقائق):", "analogy": "تشبيه", "strongest": "الأقوى",
           "exp": "أول تجربة صغيرة", "signal": "كيف بنعرف إنها زبطت", "weak": "نقطة ضعفها",
           "conf": "ثقتي إنها تستاهل التجربة", "hyp": "فرضية", "how": "كيف تأملت", "details": "/details",
           "src": "سند من المصادر"},
    "en": {"ideas": "Ideas (inspiration/hypothesis, not facts):", "analogy": "analogy", "strongest": "Strongest",
           "exp": "First small experiment", "signal": "How we'll know it worked", "weak": "Its weak point",
           "conf": "Confidence it is worth trying", "hyp": "hypothesis", "how": "How I contemplated",
           "details": "/details", "src": "Support from sources"},
}


def contemplate(model, question: str, *, library=None, notes=None, lang: str = "ar", threshold: float = IDK_THRESHOLD,
                cap: float = GLOBAL_CAP, budget_s: float = REFLECT_BUDGET_S, step: Callable[[str], None] | None = None,
                clock=time.monotonic) -> Thought:
    step = step or (lambda m: None)
    from . import roles
    model = roles.for_mode(model, "inspiration", topic=question, kind="reflect")   # role layer; ideas, not facts
    lang = lang if lang in RT else "en"
    rt = RT[lang]
    budget = _Budget(budget_s, clock)
    low = budget_low(model)
    if low:
        log.info("reflect: free-tier budget is tight, skipping the incubation wave")
    step("observing slowly, without judging")
    obs = _json(model, OBSERVE + " " + LANG[lang], question, max_tokens=3000, temperature=0.9, effort="medium")
    waves = []
    persona = PERSONAS[sum(map(ord, question)) % len(PERSONAS)]
    if budget.left() > 60 and not low:
        step("incubating: a second look with fresh eyes")
        try:
            inc = _json(model, INCUBATE.format(persona=persona) + " " + LANG[lang],
                        f"Question: {question}\nObservation: {obs.get('observation', '')}",
                        max_tokens=2500, temperature=1.0, effort="low")
            waves = [i for i in (inc.get("ideas") or []) if isinstance(i, dict) and i.get("idea")]
        except ValueError:
            waves = []
    step("synthesizing")
    syn = _json(model, SYNTH + " " + LANG[lang],
                f"Question: {question}\n\nContemplation: {json.dumps(obs, ensure_ascii=False)}\n\n"
                f"Second wave ({persona}): {json.dumps(waves, ensure_ascii=False)}",
                max_tokens=3000, temperature=0.6, effort="medium")
    ideas = [i for i in (syn.get("ideas") or []) if isinstance(i, dict) and str(i.get("idea") or "").strip()][:5]

    step("critique and calibration")
    hits = search_knowledge(f"{syn.get('strongest', '')} {question}", library=library, notes=notes, model=None, k=6,
                            min_note_overlap=1)
    blocks, by_id = _evidence_blocks(hits, 6000)
    try:
        crit = _json(model, CRITIC + " " + LANG[lang],
                     f"Question: {question}\nStrongest idea: {syn.get('strongest', '')}\nExperiment: "
                     f"{syn.get('experiment', '')}\n\n" + ("Excerpts:\n\n" + "\n\n".join(blocks) if blocks else ""),
                     max_tokens=3000, temperature=0, effort="high")
    except ValueError:
        crit = {}
    support = _clean_points([{**s, "type": "fact"} for s in (crit.get("support") or []) if isinstance(s, dict)], by_id)
    support = [s for s in support if s["type"] == "fact"][:3]
    # ideas are hypotheses: never above INFERENCE_CAP, even with supporting excerpts
    prob = min(_f(crit.get("probability")), INFERENCE_CAP, cap)
    if not support:
        prob = min(prob, INFERENCE_CAP - 0.05)
    prob = round(prob, 2)

    out = [f"💡 {roles.IDEAS_TAG}", f"✨ {syn.get('insight', '').strip()}", "", rt["ideas"]]
    for n, i in enumerate(ideas, 1):
        an = str(i.get("analogy") or "").strip()
        out.append(f"{n}. {i['idea'].strip()}" + (f" — {rt['analogy']}: {an}" if an else ""))
    out.append("")
    out.append(f"{rt['strongest']}: {syn.get('strongest', '').strip()} ({rt['hyp']})")
    if syn.get("experiment"):
        out.append(f"{rt['exp']}: {syn['experiment']}")
    if syn.get("signal"):
        out.append(f"{rt['signal']}: {syn['signal']}")
    if crit.get("weakness"):
        out.append(f"{rt['weak']}: {crit['weakness']}")
    if support:
        out.append(f"{rt['src']}: " + "; ".join(f"{s['text']} [{by_id[s['evidence'][0]].title} "
                                                  f"{by_id[s['evidence'][0]].locator}]" for s in support))
    out.append("")
    out.append(f"{rt['conf']}: {pct(prob)} ({rt['hyp']})")

    d = [f"# {rt['how']}: {question}", "", f"1. Observation: {obs.get('observation', '')}",
         "2. Angles: " + " | ".join(map(str, obs.get("angles") or [])),
         "3. Distant analogies: " + " | ".join(f"{a.get('field')}: {a.get('link')}" for a in (obs.get("analogies") or [])
                                                if isinstance(a, dict)),
         f"4. Inversion: {obs.get('inversion', '')}", f"   Constraint: {obs.get('constraint', '')}",
         f"5. Incubation ({persona}): " + " | ".join(f"{w.get('idea')} ({w.get('analogy', '')})" for w in waves),
         f"6. Synthesis: {syn.get('insight', '')}",
         f"7. Critique: weakness: {crit.get('weakness', '')}; risk: {crit.get('risk', '')}; "
         f"model probability {crit.get('probability')} -> {pct(prob)} (ideas capped at {pct(INFERENCE_CAP)})"]
    data = {"mode": "reflect", "label": roles.IDEAS_TAG, "ideas": ideas, "strongest": syn.get("strongest"), "probability": prob,
            "support": support}
    # a contemplation never claims a fact: confidence is about "worth trying", reported, but labelled hypothesis
    return Thought("reflect", "\n".join(out).strip(), prob if prob >= threshold else None, "\n".join(d), data)
