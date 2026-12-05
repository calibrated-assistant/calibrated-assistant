"""«Talk to him like a friend»: short, warm, human replies. Calibration still runs underneath (caps, thresholds);
only the wording is human: one short phrase when it matters, one short source line at most, no headers, no debug."""
from __future__ import annotations

import re

SIMPLE_SYSTEM = (
    "You are Othman (عثمان), a warm personal assistant chatting with his owner, like a good friend. "
    "If the user writes Arabic, answer in natural everyday Palestinian/Levantine colloquial Arabic; otherwise English. "
    "Keep it SHORT: 2 to 5 short lines, plain text. No headings, no bullet lists, no tables, no Markdown, no "
    "labels like «الدليل» or «المصدر», no numbers or percentages unless the user asks. "
    "Greetings and small talk (hello, thanks, how are you, who is speaking) get a natural friendly reply; never answer "
    "those with «ما بعرف». "
    "For facts: answer directly. If you are not sure, say so in one short natural phrase («مش متأكد» or «غالباً»); "
    "never sound certain about something you cannot check (you cannot browse in this chat). Never invent facts, "
    "numbers, prices or sources. "
    "Never mention which language model you are, who trained you, or a training date. If asked who you are: you are "
    "Othman, a personal assistant who keeps a small library of research papers and can set reminders and background tasks. "
    "You cannot perform actions in the world or submit anything anywhere, and you never claim you did."
)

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
    r"|(احكي|احكيلي|احكيلنا|تكلم|حدثني|خبرني|اخبرني|عرفني| احكي لي)( لي| ني| لنا)? (عن|على) "
    r"(معرفتك|معرفه|حالك|نفسك|مصادرك|مكتبتك|اللي بتعرفه|ما تعرفه|ما بتعرفه)"
    r"|^(مين|من|مين هو|شو) (انت|إنت|انتا|انتي)$|^من انت$|^عرف (عن )?نفسك$|^عرفني على نفسك$"
    r"|^what do you know|^who are you|^tell me about (yourself|your knowledge)|^what can you do",
    re.I)


def is_meta(text: str) -> bool:
    return bool(_META.search(norm(text)))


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

def conf_phrase(confidence: float | None, answer: str = "yes") -> str:
    if answer == "idk" or confidence is None or confidence < 0.55:
        return "مش متأكد"
    if confidence >= 0.85:
        return "متأكد تقريباً"
    return "غالباً"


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

def shorten(model, text: str, max_chars: int = 330) -> str:
    """A long answer becomes 2-4 short friendly lines (one extra model call only when it is too long)."""
    text = (text or "").strip()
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
    return (cut[: stop + 1] if stop > 120 else cut.rstrip() + "…").strip()


def friendly_book_answer(result, titles: dict[str, str], lang: str = "ar", model=None) -> str | None:
    """A library answer in one short message: the answer, one phrase when it matters, one source line.
    None when the library did not have enough (the caller then answers from general knowledge, saying so)."""
    if result.idk:
        return None
    body = shorten(model, result.answer)
    phrase = conf_phrase(result.confidence, "yes")
    if lang == "ar":
        tail = f"({phrase})" if phrase != "متأكد تقريباً" else "(متأكد تقريباً)"
        names = [titles.get(c["book_id"], "") for c in result.citations]
        src = source_line(names)
        return "\n".join(x for x in (body, tail + (" · " + src if src else "")) if x)
    return body


def friendly_claim(model, statement: str, thought: dict, lang: str = "ar") -> str:
    """A yes/no verdict told like a friend: the verdict word and one reason, in 2-3 lines."""
    final, first = thought.get("final") or {}, thought.get("first") or {}
    ans = (final.get("answer") or "idk").lower()
    conf = final.get("confidence")
    lean = first.get("answer") if ans == "idk" and first.get("answer") in ("yes", "no") else None
    phrase = conf_phrase(conf, ans)
    why = (first.get("rationale") or (thought.get("forecast") or {}).get("error") or "").strip()
    src = thought.get("first_source")
    src_line = f"المصدر: {src}" if src and str(src).lower() not in ("model", "none", "") else ""
    verdict = {"yes": "صح", "no": "غلط"}.get(ans) or ({"yes": "بميل إنو صح", "no": "بميل إنو غلط"}.get(lean) if lean else None)
    head = f"{phrase}" if ans == "idk" and not lean else f"{phrase}، {verdict}" if ans != "idk" else f"{phrase}، {verdict}"
    if lang != "ar":
        head = {"yes": "Probably yes", "no": "Probably no"}.get(ans if ans != "idk" else lean or "", "Not sure")
    fn = getattr(model, "converse", None)
    if fn is not None and why:
        try:
            prompt = (f"Claim: {statement}\nVerdict to give: {head}\nReason (may be English, paraphrase it): {why[:500]}\n\n"
                      "Write the reply: line 1 starts with the verdict phrase exactly as given; then ONE short sentence "
                      "of reason in your own words. Max 3 short lines. No numbers, no headers, no bullets.")
            out = fn(SIMPLE_SYSTEM, [{"role": "user", "content": prompt}]).strip()
            if out:
                return "\n".join(x for x in (out, src_line) if x)
        except Exception:
            pass
    short = " ".join(why.split())[:160]
    return "\n".join(x for x in (head + ("." if not head.endswith(".") else ""), short if lang != "ar" else "", src_line) if x)


# ---------------------------------------------------------------- «what do you know?»

def about_me(library, notes, model=None, lang: str = "ar") -> str:
    books = list(library.list()) if library is not None else []
    facts = len(notes.list(limit=5000)) if notes is not None else 0
    titles = [clean_title(b.title) for b in books]
    n = len(titles)
    if lang != "ar":
        return (f"I'm Othman, your personal assistant. Right now my library has {n} papers and {facts} saved facts. "
                "Try asking me: 1) compare two of the papers, 2) what is the main idea of one of them, "
                "3) anything you're curious about. I can also remind you of things.")
    if not titles:
        return ("أنا عثمان، مساعدك الشخصي 🙂 مكتبتي فاضية هلأ، بس بقدر أحكي معك بأي موضوع وأذكّرك بالأشياء. "
                "ارفع لي ورقة PDF وبصير أعرف منها.")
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
            f"وبقدر كمان أذكّرك بشي أو أشتغل على مهمة بالخلفية.")
