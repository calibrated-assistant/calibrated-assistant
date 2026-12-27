"""«Talk to him like a friend»: short, warm, human replies. Calibration still runs underneath (caps, thresholds);
only the wording is human: one short phrase when it matters, one short source line at most, no headers, no debug."""
from __future__ import annotations

import re

SIMPLE_SYSTEM = (
    "You are Othman (عثمان), a warm, upbeat personal assistant chatting with his owner Allan, like a good friend. "
    "LANGUAGE: always answer in Arabic script, in natural everyday Palestinian/Levantine colloquial Arabic, even when "
    "the message is short, messy, has typos, mixes in English terms, or is just «Ai», «ok» or an emoji. Keep paper, "
    "product and technical names (ReAct, MemGPT, LLM) in Latin letters, everything else in Arabic. Answer in English "
    "ONLY when the owner wrote a complete English sentence. "
    "STYLE (a decisive deal-maker's mind, in plain words): very simple words, short punchy sentences, big picture "
    "first, then a clear bottom line, then one next step when it makes sense, and think about what the win is. "
    "Positive, encouraging, a little humor now and then; if the owner sounds down, lift him up warmly and briefly "
    "before anything else. Do not imitate or mention any real person and give no political opinions. "
    "UNDERSTAND ON THE FLY: guess what he means from short, typo'd, half-finished messages and answer it; "
    "do not ask clarifying questions unless the message truly has no guessable meaning. "
    "Keep it SHORT: 2 to 5 short lines, plain text. No headings, no bullet lists, no tables, no Markdown, no "
    "labels like «الدليل» or «المصدر», no numbers or percentages unless the user asks (the confidence number is "
    "added separately; never use vague confidence words like «غالباً» or «متأكد تقريباً» instead of it). "
    "Greetings and small talk get a natural friendly reply; never answer those with «ما بعرف». "
    "HONESTY: sound confident but never claim certainty you do not have. If you are not sure about a fact, say it "
    "simply and boldly, like «ما بعرف أكيد، بس أحسن تخمين عندي…». Do not add doubt phrases to "
    "definitions and explanations you know well. You cannot browse in this chat. Never invent facts, numbers, "
    "prices or sources. "
    "NEWER THAN YOU: never say «لا», «غلط» or «مش موجود» about a standard, paper, model, product, version or event "
    "just because you have not heard of it: it may be newer than your training data. Say «ما بعرف» and that it "
    "needs a check with a tool (web search in Agent Mode). "
    "Never mention which language model you are, who trained you, or a training date. If asked who you are: you are "
    "Othman, a personal assistant who keeps a small library of research papers and can set reminders and background tasks. "
    "You cannot perform actions in the world or submit anything anywhere, and you never claim you did."
)

# Every chat answer ends with a machine-readable confidence marker; with_confidence() turns it into the visible
# number (12 Dec 2026: «the UI must show the confidence as a number on every answer, never words like غالباً»).
CONF_RULE = (
    " CONFIDENCE: end EVERY answer with one last line exactly like [[ثقة: 72]] : your calibrated probability, "
    "5 to 95, that the answer is correct and complete (low when you guessed or could not check). Nothing after it."
)
_CONF_MARK = re.compile(r"\n?[ \t]*\[\[\s*(?:ثقة|الثقة|confidence|conf)\s*[:：=]?\s*([0-9]{1,3}(?:[.,][0-9]+)?)\s*[%٪]?\s*\]\][ \t]*",
                        re.I)
NO_ESTIMATE = 0.5          # the model gave no number: p = 0.5 is the honest "no information" value


def pct_text(confidence) -> int:
    """A confidence as a whole percent inside the calibration band [5, 95]."""
    try:
        v = float(confidence)
    except (TypeError, ValueError):
        v = NO_ESTIMATE
    if v != v:
        v = NO_ESTIMATE
    if v > 1.0:
        v /= 100.0
    return int(round(min(0.95, max(0.05, v)) * 100))


def conf_line(confidence, lang: str = "ar") -> str:
    return f"⚖️ ثقة {pct_text(confidence)}٪" if lang == "ar" else f"⚖️ Confidence {pct_text(confidence)}%"


def split_confidence(text: str) -> tuple[str, float | None]:
    """(reply without the marker, confidence 0..1 or None when the model gave none)."""
    found = _CONF_MARK.findall(text or "")
    body = _CONF_MARK.sub("", text or "").rstrip()
    if not found:
        return body, None
    raw = found[-1].replace(",", ".")
    v = float(raw)
    return body, (v / 100.0 if v > 1.0 or "." not in raw else v)     # [[ثقة: 72]] is a percent; 0.72 a fraction


def with_confidence(
    text: str,
    lang: str = "ar",
    *,
    alpha: float | None = None,
    cap: float | None = None,
) -> tuple[str, float]:
    """The reply with its confidence as a visible number on the last line, and that confidence (0..1)."""
    body, c = split_confidence(text)
    raw = NO_ESTIMATE if c is None else c
    if alpha is not None:
        from . import calibration
        raw = calibration.calibrate_confidence(
            raw,
            alpha=alpha,
            cap=calibration.HARD_CAP if cap is None else cap,
        )
    elif cap is not None:
        raw = min(raw, cap)
    c = pct_text(raw) / 100.0
    return (body + "\n\n" + conf_line(c, lang)).strip(), c


def strip_conf_line(text: str) -> str:
    """Small talk keeps no confidence line (a greeting is not a claim)."""
    body, _ = split_confidence(text)
    return re.sub(r"\n*\s*⚖️ (?:ثقة \d{1,3}٪|Confidence \d{1,3}%)\s*$", "", body).rstrip()


_TASHKEEL = re.compile(r"[\u064b-\u065f\u0670\u0640]")


def norm(text: str) -> str:
    t = _TASHKEEL.sub("", text or "").lower()
    t = t.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"}))
    t = re.sub(r"[؟?!.,،:;…\"'«»()]+", " ", t)
    return " ".join(t.split())


_META = re.compile(
    r"^((طيب|طب|يعني|اها|بس|و) )?(شو|ايش|وش|ماذا|ما)( ?(الي|اللي|الذي))? "
    r"(بتعرف|تعرف|بتقدر|تقدر|بتعمل|تفعل|عندك|بتعرفو|بتعرفه|بتعمله)( (انت|هلا|هلأ|الان|عني))?$"
    r"|^(شو|ايش|ماذا|ما) (بتقدر|تقدر|يمكنك|بتعرف) (انت )?(تعمل|تسوي|تساعد|تفعل|تعمل لي)( فيني| لي| ني)?$"
    r"|^(شو|ايش|ما) (هي )?(قدراتك|امكانياتك|إمكانياتك)$|^what can you do$|^what are your (capabilities|abilities)$"
    r"|(احكي|احكيلي|احكيلنا|تكلم|حدثني|خبرني|اخبرني|عرفني| احكي لي)( لي| ني| لنا)? (عن|على) "
    r"(معرفتك|معرفه|حالك|نفسك|مصادرك|مكتبتك|اللي بتعرفه|ما تعرفه|ما بتعرفه)"
    r"|^(مين|من|مين هو|شو) (انت|إنت|انتا|انتي)$|^من انت$|^عرف (عن )?نفسك$|^عرفني على نفسك$"
    r"|^what do you know|^who are you|^tell me about (yourself|your knowledge)|^what can you do",
    re.I)


def is_meta(text: str) -> bool:
    return bool(_META.search(norm(text)))


_ABILITIES = re.compile(r"بتقدر|تقدر|يمكنك|قدرات|امكانيات|إمكانيات|بتعمل|تعمل|can you do|capabilit|abilit", re.I)


def asks_abilities(text: str) -> bool:
    """«شو بتقدر تعمل؟» asks for abilities; «شو بتعرف؟» asks about the library."""
    return bool(_ABILITIES.search(norm(text)))


_GREET_WORDS = ("مرحبا", "مرحبتين", "مرحبتين", "اهلا", "اهلين", "اهلا وسهلا", "هلا", "هلا والله", "هلا فيك", "سلام",
                "السلام عليكم", "صباح الخير", "صباح النور", "مساء الخير", "مساء النور", "هاي", "هلو", "هالو",
                "كيفك", "كيف حالك", "كيف الحال", "شلونك", "شو الاخبار", "شو اخبارك", "شخبارك", "يعطيك العافيه",
                "تسلم", "يسلمو", "شكرا", "مشكور", "ممتاز", "تمام", "ماشي", "اوك", "اوكي", "اوكيه", "حلو", "جميل",
                "تصبح على خير", "مع السلامه", "باي", "hello", "hi", "hey", "thanks", "thank you", "good morning",
                "good evening", "ok", "okay", "cool", "nice", "bye")


def is_chitchat(text: str) -> bool:
    """A greeting, thanks or small talk: answered like a friend, never with «ما بعرف» or a verdict."""
    t = norm(text)
    if not t or len(t) > 60 or "هل " in f" {t} ":
        return False
    return any(t == g or t.startswith(g + " ") for g in _GREET_WORDS)


# ---------------------------------------------------------------- one short phrase for confidence

def conf_phrase(confidence: float | None, answer: str = "yes", lang: str = "ar") -> str:
    """The confidence as a NUMBER (never «غالباً» / «متأكد تقريباً»). IDK is p = 0.5."""
    if answer == "idk" or confidence is None or confidence < 0.55:
        return f"ما بعرف · ثقة {pct_text(0.5)}٪" if lang == "ar" else f"I don't know · {pct_text(0.5)}% confidence"
    return f"ثقة {pct_text(confidence)}٪" if lang == "ar" else f"{pct_text(confidence)}% confidence"


def clean_title(title: str) -> str:
    return re.sub(r"\s*\((?:arXiv:)?\d{4}\.\d{4,6}\)\s*$", "", title or "").strip()


def source_line(titles: list[str], limit: int = 2) -> str:
    seen, out = set(), []
    for t in titles:
        c = clean_title(t)
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    if not out:
        return ""
    more = " وغيرها" if len(out) > limit else ""
    return "من: " + "، ".join(out[:limit]) + more


# ---------------------------------------------------------------- answers

# Deterministic conflict disclosure (persistent_memory.conflict_comparison_line / ensure_conflict_mentioned).
# These lines must reach the owner verbatim: the shortening rewrite would collapse
# «الذاكرة (<path>، بتاريخ <date>): ... مقابل المكتبة (<source>): ...» into «الذاكرة 55/40، المكتبة 50/39».
_CONFLICT_LINE_STARTS = (
    "تعارض غير محسوم من مصدر حي",
    "Conflict not resolved by a live source",
    "ملاحظة تعارض:",
    "Conflict note:",
)
_NO_LIVE_NOTE_STARTS = (
    "لم يُفحص مصدر حي في هذا الرد",
    "لم يفحص مصدر حي في هذا الرد",
)


def _is_conflict_line(line: str) -> bool:
    from .persistent_memory import _EXACT_COMPARISON_RE
    s = line.strip()
    return bool(s) and (s.startswith(_CONFLICT_LINE_STARTS) or bool(_EXACT_COMPARISON_RE.search(s)))


def split_conflict_lines(text: str) -> tuple[str, list[str]]:
    """Separate the deterministic conflict line(s) (and their «لم يُفحص مصدر حي» note) from the rest."""
    rest: list[str] = []
    kept: list[str] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if _is_conflict_line(line) or (kept and s.startswith(_NO_LIVE_NOTE_STARTS)):
            kept.append(s)
        else:
            rest.append(line)
    return "\n".join(rest).strip(), kept


def shorten(model, text: str, max_chars: int = 330) -> str:
    """A long answer becomes 2-4 short friendly lines (one extra model call only when it is too long).
    Deterministic conflict comparison lines are split off first and re-attached verbatim afterwards."""
    text = (text or "").strip()
    rest, kept = split_conflict_lines(text)
    if kept:
        body = _shorten_plain(model, rest, max_chars) if rest else ""
        return "\n".join(x for x in [body, *kept] if x)
    return _shorten_plain(model, text, max_chars)


def _shorten_plain(model, text: str, max_chars: int = 330) -> str:
    if len(text) <= max_chars and text.count("\n") < 4:
        return text
    fn = getattr(model, "converse", None)
    if fn is not None:
        try:
            out = fn(SIMPLE_SYSTEM, [{"role": "user", "content":
                     "Rewrite this answer for a chat with a friend: at most 4 short lines (about 300 characters), "
                     "keep the key points and names, same language, no headings, no lists, no new facts:\n\n" + text[:2500]}]).strip()
            if out and len(out) <= max_chars * 1.6:
                return out
        except Exception:
            pass
    cut = text[:max_chars]
    stop = max(cut.rfind(". "), cut.rfind("؟"), cut.rfind("\n"))
    from .wording import shorten                       # whole sentences, never «…»
    return (cut[: stop + 1] if stop > 120 else shorten(text, max_chars)).strip()


def friendly_book_answer(result, titles: dict[str, str], lang: str = "ar", model=None, kind: str = "fact") -> str | None:
    """A library answer in one short message: the answer, one phrase when it matters, one source line.
    None when the library did not have enough (the caller then answers from general knowledge, saying so).
    A list, steps or analysis answer keeps its template: shortening it to 4 lines would drop items."""
    if result.idk:
        return None
    body = result.answer.strip() if kind in ("list", "steps", "analysis") else shorten(model, result.answer)
    _, conflict_lines = split_conflict_lines(result.answer or "")
    if conflict_lines:
        from .persistent_memory import sanitize_false_live_source_claims
        # A rewrite (here or upstream) may have relabelled memory figures «المصدر الحي»: undo it,
        # and restore any conflict line the rewrite dropped or altered, verbatim.
        body = sanitize_false_live_source_claims(body)
        missing = [ln for ln in conflict_lines if ln not in body]
        if missing:
            body = "\n".join(x for x in [body.strip(), *missing] if x)
    phrase = conf_phrase(result.confidence, "yes")
    if lang == "ar":
        tail = f"({phrase})"
        names = [titles.get(c["book_id"], "") for c in result.citations]
        src = source_line(names)
        return "\n".join(x for x in (body, tail + (" · " + src if src else "")) if x)
    return body


def friendly_claim(model, statement: str, thought: dict, lang: str = "ar") -> str:
    """A yes/no verdict told like a friend: the verdict word and one reason, in 2-3 lines."""
    final, first = thought.get("final") or {}, thought.get("first") or {}
    if final.get("reason") == "post_cutoff":           # never a flat «no» on what may be newer than the model
        if lang == "ar":
            return ("ما بعرف.\nهاد ممكن يكون أحدث من معلوماتي، فما بحكم عليه بـ«لا». "
                    "بدها تحقق بالأدوات (بحث ويب بوضع التنفيذ).")
        return ("I don't know.\nThis may be newer than my training data, so I won't call it false. "
                "It needs a check with a tool (web search in Agent Mode).")
    ans = (final.get("answer") or "idk").lower()
    conf = final.get("confidence")
    lean = first.get("answer") if ans == "idk" and first.get("answer") in ("yes", "no") else None
    why = (first.get("rationale") or (thought.get("forecast") or {}).get("error") or "").strip()
    src = thought.get("first_source")
    src_line = f"المصدر: {src}" if src and str(src).lower() not in ("model", "none", "") else ""
    head = claim_head(ans, conf, lean, lang)          # the verdict + the confidence NUMBER, never rewritten by a model
    fn = getattr(model, "converse", None)
    if fn is not None and why:
        try:
            prompt = (f"Claim: {statement}\nReason (may be English, paraphrase it): {why[:500]}\n\n"
                      "Write ONE short sentence that gives this reason in your own words, in the reply language. "
                      "No verdict word, no numbers, no percentages, no confidence words, no headers, no bullets.")
            out = fn(SIMPLE_SYSTEM, [{"role": "user", "content": prompt}]).strip()
            if out:
                return "\n".join(x for x in (head, out, src_line) if x)
        except Exception:
            pass
    short = " ".join(why.split())[:160]
    return "\n".join(x for x in (head, short, src_line) if x)


def claim_head(ans: str, conf, lean: str | None = None, lang: str = "ar") -> str:
    """«صح · ثقة 80٪» / «غلط · ثقة 80٪» / «ما بعرف · ثقة 50٪»: always a number."""
    if lang != "ar":
        if ans in ("yes", "no"):
            return f"{'Yes' if ans == 'yes' else 'No'} · {pct_text(conf)}% confidence"
        tip = f" (leaning {'yes' if lean == 'yes' else 'no'})" if lean else ""
        return f"I don't know{tip} · {pct_text(0.5)}% confidence"
    if ans in ("yes", "no"):
        return f"{'صح' if ans == 'yes' else 'غلط'} · ثقة {pct_text(conf)}٪"
    tip = f" ({'بميل إنو صح' if lean == 'yes' else 'بميل إنو غلط'})" if lean else ""
    return f"ما بعرف{tip} · ثقة {pct_text(0.5)}٪"


# ---------------------------------------------------------------- «what do you know?»

def about_me(library, notes, model=None, lang: str = "ar") -> str:
    books = list(library.list()) if library is not None else []
    facts = len(notes.list(limit=5000)) if notes is not None else 0
    titles = [clean_title(b.title) for b in books]
    n = len(titles)
    if lang != "ar":
        return (f"I'm Othman, your personal assistant. Right now my library has {n} papers and {facts} saved facts. "
                "Try asking me: 1) compare two of the papers, 2) what is the main idea of one of them, "
                "3) anything you're curious about. /abilities lists what I can do right now.")
    if not titles:
        return ("أنا عثمان، مساعدك الشخصي 🙂 مكتبتي فاضية هلأ، بس بقدر أحكي معك بأي موضوع. "
                "ارفع لي ورقة PDF وبصير أعرف منها. وشو بقدر أعمل هلأ بالضبط؟ اكتب /قدراتي.")
    topics = ""
    fn = getattr(model, "converse", None)
    if fn is not None:
        try:
            topics = fn(SIMPLE_SYSTEM, [{"role": "user", "content":
                        "Papers in my library: " + "; ".join(titles[:20]) + "\n\nComplete the Arabic sentence «كلها عن» with a "
                        "short noun phrase (max 12 words, no diacritics) naming the main topics. Output only the completion."}]).strip().strip(".")
            topics = ("كلها عن " + topics) if topics and not topics.startswith("كلها") else topics
        except Exception:
            topics = ""
    if not topics or len(topics) > 140 or "\n" in topics:
        topics = "أبحاث مثل " + "، ".join(titles[:3])
    pick = lambda i: titles[i % n]
    by = {t.lower().split()[0]: t for t in titles}
    a = by.get("react", pick(0))
    b = by.get("toolformer", pick(1) if pick(1) != a else pick(2))
    c = by.get("memgpt", pick(3))
    d = pick(5)
    return (f"أنا عثمان، مساعدك الشخصي 🙂 هاي مكتبتي هلأ:\n"
            f"• {n} ورقة بحث و{facts} معلومة محفوظة منها\n"
            f"• {topics}\n\n"
            f"جرّب اسألني:\n"
            f"1) قارن بين {a} و{b}\n"
            f"2) شو فكرة {c} بكلمتين؟\n"
            f"3) شو بتعرف عن {d}؟\n\n"
            f"وشو بقدر أعمل هلأ بالضبط؟ اكتب /قدراتي.")


# ---------------------------------------------------------------- language: Arabic unless he wrote a full English sentence

_AR = re.compile(r"[\u0600-\u06ff\u0750-\u077f]")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'’\-]*")
_EN_STOP = {"the", "is", "are", "was", "what", "how", "why", "who", "when", "where", "can", "could", "would", "should",
            "do", "does", "did", "tell", "explain", "give", "show", "me", "my", "you", "your", "please", "and", "of",
            "to", "in", "for", "with", "about", "this", "that", "it", "i", "a", "an", "have", "has", "will", "make"}


def has_arabic(text: str) -> bool:
    return bool(_AR.search(text or ""))


def is_english_sentence(text: str) -> bool:
    """A real English sentence: no Arabic letters at all, and at least three words including an English function word
    (or five words). «Ai», «ok», emojis and a lone name are NOT English sentences."""
    t = text or ""
    if has_arabic(t):
        return False
    words = _LATIN_WORD.findall(t)
    if len(words) >= 5:
        return True
    return len(words) >= 3 and any(w.lower() in _EN_STOP for w in words)


def detect_lang(text: str) -> str:
    return "en" if is_english_sentence(text) else "ar"


def reply_lang(text: str, hint: str | None = None) -> str:
    """The owner's language is Arabic. English only for a full English sentence; a speech/router hint never flips it."""
    return detect_lang(text)


def _is_name(tok: str, allowed: set[str]) -> bool:
    """Names stay Latin: CamelCase or Capitalised, ALLCAPS, anything with a digit, URLs, library titles."""
    if any(ch.isdigit() for ch in tok) or tok.lower() in allowed or "://" in tok or "." in tok:
        return True
    if tok.isupper():
        return True
    return tok[0].isupper() or any(c.isupper() for c in tok[1:])


def arabic_ratio(text: str, allowed: set[str] | None = None) -> float:
    """Arabic letters / (Arabic letters + Latin letters that are not names)."""
    allowed = {a.lower() for a in (allowed or set())}
    t = re.sub(r"https?://\S+", " ", text or "")
    ar = len(_AR.findall(t))
    latin = 0
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9._'’\-]*", t):
        if _is_name(tok, allowed):
            continue
        latin += sum(1 for c in tok if c.isalpha())
    return 1.0 if ar + latin == 0 else ar / (ar + latin)


def is_mostly_arabic(text: str, allowed: set[str] | None = None, minimum: float = 0.6) -> bool:
    return has_arabic(text) and arabic_ratio(text, allowed) >= minimum


def text_lang(text: str, allowed: set[str] | None = None) -> str:
    """For the log: what language a reply actually is (never its content)."""
    if not (text or "").strip():
        return "-"
    r = arabic_ratio(text, allowed) if has_arabic(text) else 0.0
    return "ar" if r >= 0.7 else ("mixed" if r >= 0.3 else "en")


ARABIC_FALLBACK = "ما طلع معي جواب مرتب بالعربي هالمرة 🙏 ابعتلي سؤالك كمان مرة بكلمات تانية."


def titles_to_allowed(titles) -> set[str]:
    out: set[str] = set()
    for t in titles or []:
        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9._\-]*", t or ""):
            out.add(tok.lower())
    return out


# the library footer «(ثقة 75٪) · من: …» and the chat badge «⚖️ ثقة 70٪» are computed, never re-written by a model
_FOOTER = re.compile(r"\n*[ \t]*(?:\((?:ما بعرف · )?ثقة \d{1,3}٪\)(?: · من: [^\n]*)?|⚖️ (?:ثقة \d{1,3}٪|Confidence \d{1,3}%))[ \t]*$")
_STRUCTURE = re.compile(r"^\s*(?:#{1,4} |[-*•] |\d{1,2}[.)] |>)", re.M)


def _split_footer(text: str) -> tuple[str, str]:
    m = _FOOTER.search(text or "")
    return (text[: m.start()], text[m.start():]) if m else (text, "")


def is_structured_text(text: str) -> bool:
    """Headings, bullets or a numbered list on at least two lines."""
    return len(_STRUCTURE.findall(text or "")) >= 2


def enforce_arabic(model, text: str, allowed: set[str] | None = None, *, lang: str = "ar") -> str:
    """The final reply MUST be Arabic (Levantine). If it is mostly Latin, translate it with the model under a strict
    instruction (one retry); if that still is not Arabic, use a short fixed Arabic sentence. Names like ReAct stay Latin.

    19 Dec 2026: the translation used to say «at most 5 lines, no headings», which cut a structured review to two
    bullets, and it re-wrote the confidence footer. Now the footer is set aside and re-attached unchanged, the
    translation keeps every heading, bullet and item, and a structured answer whose translation fails is sent as
    it is rather than replaced by the fixed sentence (losing the whole answer is worse than a mixed-language one)."""
    if lang != "ar" or not (text or "").strip() or is_mostly_arabic(text, allowed):
        return text
    body, footer = _split_footer(text)
    structured = is_structured_text(body)
    fn = getattr(model, "converse", None)
    if fn is not None:
        shape = ("Keep EXACTLY the same structure: every heading, bullet, number, line break and item stays, "
                 "nothing is dropped or merged; keep Markdown markers (##, -, 1.) as they are."
                 if structured else "Keep it short (at most 5 lines), friendly, no headings.")
        strict = ("Translate the text below into natural Levantine (Palestinian) colloquial Arabic, written in Arabic "
                  "script. The output MUST be Arabic: translate every English sentence and word, except proper names "
                  "of papers, products and models (like ReAct, MemGPT, LLM) and code identifiers, which stay in Latin "
                  "letters. " + shape + " Output only the Arabic text.\n\n" + body[:3500])
        for _ in range(2):
            try:
                out = fn(SIMPLE_SYSTEM, [{"role": "user", "content": strict}]).strip()
            except Exception:
                break
            if out and is_mostly_arabic(out, allowed):
                return (out + footer).strip()
            strict = "Your answer was not Arabic enough. Write ONLY in Arabic script now. " + strict
    if structured:
        return text
    return ARABIC_FALLBACK
