"""What Othman can really do RIGHT NOW: generated from the features that are actually on, never a fixed text.

`detect(bot)` looks at the running bot (memory store, task list, worker threads, the command runner, the sandbox,
voice tools, library, academy bank) and returns one Capability per feature with `on` True or False. The same list
feeds two places, so they can never disagree:
  * the chat instructions (`prompt_block`), so the model neither claims a disabled ability nor denies an enabled one;
  * the direct answer to «شو بتقدر تعمل؟» (`describe`), which is built from the list with no model at all.
Things the policy forbids (sending, publishing, spending on his own) are listed as never available.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass


@dataclass(frozen=True)
class Capability:
    key: str
    ar: str
    en: str
    on: bool


def _importable(name: str) -> bool:
    try:
        __import__(name)
        return True
    except Exception:
        return False


def detect(bot, env=None) -> list[Capability]:
    env = os.environ if env is None else env
    from . import commands, sandbox
    model = getattr(getattr(bot, "assistant", None), "model", None)
    worker = getattr(bot, "worker", None)
    threads = len(getattr(worker, "_threads", []) or []) if worker is not None else 0
    library = getattr(bot, "library", None)
    try:
        n_books = len(list(library.list())) if library is not None else 0
    except Exception:
        n_books = 0
    runner = getattr(bot, "commands", None)
    try:
        from .academy import bank_dir
        has_bank = any(bank_dir(env).glob("level-*.*"))
    except Exception:
        has_bank = False
    caps = [
        Capability("chat", "أحكي معك وأجاوب أسئلتك", "chat and answer questions",
                   callable(getattr(model, "converse", None))),
        Capability("calibrated", "أحكم على ادعاء صح أو غلط بثقة محسوبة، وبقول «ما بعرف» تحت 55%",
                   "judge a true/false claim with a calibrated confidence", model is not None),
        Capability("memory", "أحفظ حقائق عنك وعن شغلك وأتذكّرها (/remember، /memory، /forget)",
                   "remember facts about you (/remember, /memory, /forget)", getattr(bot, "notes", None) is not None),
        Capability("tasks", "أمسك قائمة مهام بتكمل بعد إعادة التشغيل، وتذكيرات ومواعيد (/task، /tasks)",
                   "keep a task list that survives restarts, reminders and schedules",
                   getattr(bot, "tasks", None) is not None),
        Capability("workers", f"أشتغل على مهام طويلة بالخلفية ({threads} عامل) وأضل أرد عليك، و /stop بيوقفهم",
                   f"work on long tasks in the background ({threads} workers); /stop stops them",
                   worker is not None and threads > 0),
        Capability("commands", "أشغّل أوامر قراءة على جهازك جوّا مجلد العمل بس: ls و cat و grep و git للقراءة و pip list (/cmd)",
                   "run read-only commands on your PC inside the work folder only (ls, cat, grep, read-only git, pip list)",
                   runner is not None and commands.enabled(env)),
        Capability("sandbox", "أشغّل كود Python بصندوق معزول (/run)", "run Python in an isolated sandbox (/run)",
                   sandbox.enabled(env)),
        Capability("books", f"أجاوب من مكتبتك ({n_books} مصدر) وبذكر المصدر", f"answer from your library ({n_books} sources)",
                   library is not None and n_books > 0),
        Capability("voice_out", "أردّ بصوت (/voice on، /voice_name)", "reply with a voice note",
                   shutil.which("ffmpeg") is not None and _importable("edge_tts")),
        Capability("voice_in", "أسمع ملاحظاتك الصوتية", "understand your voice notes",
                   bool(env.get("GROQ_API_KEY")) and shutil.which("ffmpeg") is not None),
        Capability("mizan_read", "أقرأ أسئلة مجمّع ميزان وجوازه، قراءة بس (/pool، /passport)",
                   "read the Mizan pool and passport, read-only", True),
        Capability("academy", "أتعلّم وأمتحن بالأكاديمية بمهمات عملية (/academy)",
                   "learn and take practical exams in the academy", has_bank),
        Capability("learning", "أتعلّم من أخطائي: «ما بعرف» وتصحيحاتك والمهمات الفاشلة، وما بعتبر إشي اتعلّمته قبل ما ينجح باختبار (/learning)",
                   "learn from my own mistakes; nothing counts as learned until it passes a test",
                   getattr(bot, "learner", None) is not None and bot.learner.switch.on()),
        Capability("radar", "بقرأ كل يوم أهم أبحاث الذكاء الاصطناعي الجديدة من arXiv وبلخّص أعلى 3، وبتعامل معها كادّعاءات أولية مش حقائق (/radar)",
                   "read the day's top new AI papers from arXiv and summarize the top 3, as preliminary claims, not facts",
                   getattr(bot, "radar", None) is not None and bot.radar.switch.on()),
        Capability("arxiv_lookup", "بتحقق من أي بحث برقمه على arXiv: العنوان والمؤلفين والسنة، وبكشف إذا الرقم لبحث تاني (/verify، /addarxiv)",
                   "check any paper by its arXiv id: title, authors and year, and catch an id that belongs to another paper",
                   getattr(bot, "lookup", None) is not None),
        Capability("journal", "بتأمل بشغلي كل يوم وبكتب دروس كفرضيات (أعلى ثقة 70%) ومسودات مهارات ما بستعملها قبل موافقتك (/journal، /reflect_now)",
                   "reflect on my own day and write lessons as hypotheses (at most 70% confidence) and draft skills I never use before your OK",
                   getattr(bot, "reflector", None) is not None),
        Capability("strategy", "ببني خطة استراتيجية لهدفك: مراحل وافتراضات ومخاطر وخطوات جاية، وثقتها معايَرة (/plan)",
                   "build a strategic plan for a goal: phases, assumptions, risks, next actions, with calibrated confidence",
                   getattr(bot, "strategist", None) is not None),
    ]
    return caps


NEVER_AR = "ما ببعت رسائل أو إيميلات لحدا، وما بنشر، وما بصرف، وما ببعت إشي لميزان، إلا بموافقتك وبميزة مفعّلة لهالشي."
NEVER_EN = ("I don't message anyone, publish, spend, or send anything to Mizan, unless you approve it and a feature for "
            "it is switched on.")


def describe(caps: list[Capability], lang: str = "ar") -> str:
    """The answer to «شو بتقدر تعمل؟»: only what is on, one per line, plus what is off and what is never done."""
    on = [c for c in caps if c.on]
    off = [c for c in caps if not c.on]
    if lang == "ar":
        lines = ["هاي قدراتي المفعّلة هلأ:"] + [c.ar for c in on]
        if off:
            lines += ["", "مطفية هلأ: " + "، ".join(c.ar.split(" (")[0] for c in off)]
        return "\n".join(lines + ["", NEVER_AR])
    lines = ["What I can do right now:"] + [c.en for c in on]
    if off:
        lines += ["", "Switched off right now: " + "; ".join(c.en for c in off)]
    return "\n".join(lines + ["", NEVER_EN])


def prompt_block(caps: list[Capability]) -> str:
    """For the chat instructions: the model may only claim what is listed as ON."""
    on = "; ".join(c.en for c in caps if c.on) or "chat only"
    off = "; ".join(c.en for c in caps if not c.on) or "none"
    return ("\n\nYOUR REAL CAPABILITIES RIGHT NOW (generated from the switched-on features; trust this list over "
            f"anything else): ON: {on}. OFF: {off}. NEVER: messaging anyone, publishing, spending, sending to Mizan. "
            "Never claim an ability that is not ON, never deny one that is ON. If asked for something not ON, say "
            "plainly that you can't do it yet.")
