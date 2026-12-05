"""Speech in and speech out for the Telegram bot.

Transcription uses Groq Whisper (whisper-large-v3-turbo, falling back to whisper-large-v3)
with the existing GROQ_API_KEY — no new account. Synthesis uses Microsoft Edge neural voices
through the edge-tts library (no account, no key) and ffmpeg to wrap OGG/Opus for sendVoice.

Default: reply with a voice note only when the incoming message was voice, or when the owner
has turned /voice on. Typed messages stay text-only unless that toggle is on.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

GROQ_AUDIO_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
WHISPER_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")
# Levantine Edge voices (no account, no key). Jordanian is the closest locale to Palestinian speech.
# The default is chosen in docs (see VOICE_NOTES); override with OTHMAN_TTS_VOICE or /voice_name.
LEVANTINE_VOICES = {
    "taim": "ar-JO-TaimNeural",     # male, Jordan
    "sana": "ar-JO-SanaNeural",     # female, Jordan
    "laith": "ar-SY-LaithNeural",   # male, Syria
    "amany": "ar-SY-AmanyNeural",   # female, Syria
    "rami": "ar-LB-RamiNeural",     # male, Lebanon
    "layla": "ar-LB-LaylaNeural",   # female, Lebanon
}
# Compared on 5 Dec 2026: one colloquial Levantine sentence per voice, read back by Whisper (share of words heard
# right): Rami 0.89, Taim 0.79 (at -4%), Layla 0.79, Laith 0.74, Sana 0.70, Amany 0.64. Rami is clearest.
VOICE_AR = "ar-LB-RamiNeural"
VOICE_EN = "en-US-AndrewNeural"
TTS_RATE = "-4%"      # a touch slower than default sounds less rushed in Arabic
TTS_PITCH = "+0Hz"
MAX_AUDIO_SECONDS = 120
MAX_AUDIO_BYTES = 20 * 1024 * 1024
MAX_SPEAK_CHARS = 900
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

# Spoken command words (Arabic and English) -> the slash command they mean.
_SPOKEN = [
    (re.compile(r"^(?:slash\s+)?(?:analyze|analyse|حل[ّل]لي?|تحليل)\b", re.I), "/analyze"),
    (re.compile(r"^(?:slash\s+)?(?:inspire|إلهام|ألهمني|أفكار)\b", re.I), "/inspire"),
    (re.compile(r"^(?:slash\s+)?(?:help|مساعدة|الأوامر|الأوامر)\b", re.I), "/help"),
    (re.compile(r"^(?:slash\s+)?(?:books|الكتب|كتبي)\b", re.I), "/books"),
    (re.compile(r"^(?:slash\s+)?(?:book\s+delete|احذف(?:\s+ال)?كتاب)\b", re.I), "/book_delete"),
    (re.compile(r"^(?:slash\s+)?(?:book|كتاب)\b", re.I), "/book"),
    (re.compile(r"^(?:slash\s+)?(?:pool|البركة|بركة)\b", re.I), "/pool"),
    (re.compile(r"^(?:slash\s+)?(?:passport|الجواز|جواز)\b", re.I), "/passport"),
    (re.compile(r"^(?:slash\s+)?(?:memory|الذاكرة|ذاكرتك)\b", re.I), "/memory"),
    (re.compile(r"^(?:slash\s+)?(?:reset|امسح(?:\s+ال)?سياق|صفّر)\b", re.I), "/reset"),
    (re.compile(r"^(?:slash\s+)?(?:start|ابدأ|أهلا)\b", re.I), "/start"),
    (re.compile(r"^(?:slash\s+)?voice\s+off\b|أوقف(?:\s+ال)?صوت|سكّر\s+الصوت", re.I), "/voice off"),
    (re.compile(r"^(?:slash\s+)?voice\s+on\b|شغّل(?:\s+ال)?صوت|افتح\s+الصوت", re.I), "/voice on"),
    (re.compile(r"^(?:slash\s+)?(?:voice|الصوت)\b", re.I), "/voice"),
]


class VoiceError(RuntimeError):
    pass


def spoken_command(text: str) -> str | None:
    """If the transcript starts with a spoken command, return it as '/cmd rest'."""
    t = (text or "").strip()
    if not t:
        return None
    if t.startswith("/"):
        return t
    for pat, cmd in _SPOKEN:
        m = pat.search(t)
        if m and m.start() <= 1:
            rest = t[m.end():].strip(" \t,.:;،")
            return f"{cmd} {rest}".strip()
    return None


def _duration_seconds(path: Path) -> float | None:
    probe = shutil.which("ffprobe") or "ffprobe"
    try:
        out = subprocess.run(
            [probe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            check=False, capture_output=True, timeout=15, text=True)
        if out.returncode == 0 and out.stdout.strip():
            return float(out.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return None


def transcribe(path: Path, *, api_key: str, timeout: float = 45.0, language: str | None = "ar",
               transport: httpx.BaseTransport | None = None) -> tuple[str, str]:
    """Return (text, language). Language is a short code like 'ar' or 'en' when Groq reports one."""
    if not api_key:
        raise VoiceError("no_key")
    size = path.stat().st_size
    if size <= 0:
        raise VoiceError("empty")
    if size > MAX_AUDIO_BYTES:
        raise VoiceError("too_long")
    dur = _duration_seconds(path)
    if dur is not None and dur > MAX_AUDIO_SECONDS + 1:
        raise VoiceError("too_long")
    last = VoiceError("transcribe_failed")
    headers = {"Authorization": f"Bearer {api_key}"}
    with httpx.Client(timeout=httpx.Timeout(connect=10.0, read=timeout, write=10.0, pool=10.0), transport=transport) as http:
        for model in WHISPER_MODELS:
            try:
                with open(path, "rb") as f:
                    form = {
                        "model": model,
                        "response_format": "verbose_json",
                        # the owner speaks Arabic: forcing it stops Whisper from guessing English / a romanized transcript.
                        # OTHMAN_VOICE_LANG=auto (or empty) turns auto-detection back on.
                        "prompt": "كلام بالعربي الفلسطيني أو الشامي.",
                    }
                    if language and language.lower() != "auto":
                        form["language"] = language
                    else:
                        form["prompt"] = "كلام بالعربي الفلسطيني أو الشامي، أو بالإنجليزي."
                    r = http.post(GROQ_AUDIO_URL, headers=headers, data=form, files={"file": (path.name or "audio.ogg", f, "application/octet-stream")})
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = VoiceError(f"network:{type(e).__name__}")
                continue
            if r.status_code in (429, 500, 502, 503) or (r.status_code == 400 and "model" in (r.text or "").lower()):
                last = VoiceError(f"http:{r.status_code}")
                continue
            if r.status_code != 200:
                raise VoiceError(f"http:{r.status_code}")
            try:
                data = r.json()
            except ValueError:
                raise VoiceError("bad_response") from None
            text = (data.get("text") or "").strip()
            lang = (data.get("language") or "").strip().lower()[:8]
            if not text:
                raise VoiceError("empty_transcript")
            return text, lang or "ar"
    raise last


_CONF = re.compile(
    r"(?:الثقة|ثقتي|confidence)\s*[:：]?\s*(\d{1,3})\s*%"
    r"|(\d{1,3})\s*%\s*(?:ثقة|confidence)?"
    r"|confidence\s*[:：]?\s*(\d{1,3})\s*%",
    re.I,
)
_HEADER = re.compile(r"^(تحليل|Analysis|أفكار عن|Ideas about|الخلاصة|Conclusion)\s*[:：]", re.M)
_BULLET = re.compile(r"^[\s]*([•\-\*]|\d+[).])\s+")
_SKIP_LINE = re.compile(
    r"^(المصدر|source|ملاحظة|Note:|أسئلة مفتوحة|Open questions|"
    r"شو ممكن يغيّر|What evidence|sparked by|مستوحى من)\b",
    re.I,
)


def speakable(text: str, *, lang: str = "ar", limit: int = MAX_SPEAK_CHARS) -> str:
    """The short spoken form of a reply: confidences said naturally, tables and long source lists dropped."""
    raw = (text or "").strip()
    if not raw:
        return ""
    lines = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("|") or set(s) <= set("|-: "):
            continue
        if s.startswith("`") and s.endswith("`") and " " not in s.strip("`"):
            continue
        if _SKIP_LINE.match(s):
            continue
        if s.startswith("```"):
            continue
        lines.append(s)
    body = " ".join(lines) if lines else raw
    body = _CONF.sub(_say_conf, body)
    # tighten leftover "الثقة:  seventy" artefacts already rewritten
    body = re.sub(r"[ \t]{2,}", " ", body).strip()
    if len(body) > limit:
        cut = body.rfind(" ", 0, limit)
        body = (body[:cut] if cut > limit // 2 else body[:limit]).rstrip() + ("…" if lang != "ar" else "…")
    return body


def _say_conf(m: re.Match) -> str:
    n = int(next(g for g in m.groups() if g is not None))
    n = max(0, min(100, n))
    # decide language from the match itself
    src = m.group(0)
    if re.search(r"[A-Za-z]", src) and not re.search(r"[\u0600-\u06ff]", src):
        return f"my confidence is about {n} percent"
    return f"ثقتي حوالي {_ar_num(n)} بالمية"


_AR_ONES = ["صفر", "واحد", "اتنين", "ثلاثة", "أربعة", "خمسة", "ستة", "سبعة", "ثمانية", "تسعة"]
_AR_TENS = ["", "عشرة", "عشرين", "ثلاثين", "أربعين", "خمسين", "ستين", "سبعين", "ثمانين", "تسعين"]


def _ar_num(n: int) -> str:
    if n == 100:
        return "مية"
    if n == 0:
        return "صفر"
    if n < 10:
        return _AR_ONES[n]
    if n == 10:
        return "عشرة"
    if n < 20:
        # 11-19
        ones = ["", "حداعش", "اطناعش", "ثلطعش", "أرُبعطعش", "خمستعش", "ستعش", "سبعتعش", "ثمنطعش", "تسعتعش"]
        return ones[n - 10]
    tens, ones = divmod(n, 10)
    if ones == 0:
        return _AR_TENS[tens]
    return f"{_AR_ONES[ones]} و{_AR_TENS[tens]}"


def resolve_voice_name(name: str | None) -> str | None:
    """'laith' / 'ar-SY-LaithNeural' -> the full Levantine voice name, else None."""
    n = (name or "").strip()
    if not n:
        return None
    if n.lower() in LEVANTINE_VOICES:
        return LEVANTINE_VOICES[n.lower()]
    for full in LEVANTINE_VOICES.values():
        if full.lower() == n.lower():
            return full
    return None


def default_ar_voice(env=None) -> str:
    env = os.environ if env is None else env
    return resolve_voice_name(env.get("OTHMAN_TTS_VOICE")) or VOICE_AR


def pick_voice(lang: str, preferred: str | None = None) -> str:
    """Arabic requests always get an Arabic voice (never English, even for «ما بعرف»)."""
    if (lang or "ar").startswith("ar"):
        return resolve_voice_name(preferred) or default_ar_voice()
    return VOICE_EN


SPOKEN_PROMPT = (
    "Rewrite the assistant's reply as a SHORT spoken voice note in natural everyday Palestinian/Levantine Arabic "
    "(عامية شامية عادية وودودة، مش فصحى رسمية), as if talking to a friend. Rules: plain sentences only; no markdown, "
    "bullets, emojis, URLs, ids or symbols; keep product/paper names like MemGPT as they are; write numbers as spoken "
    "Arabic words, EXCEPT the confidence: copy it exactly as digits with a percent sign (e.g. «ثقتي 92%»); mention the source "
    "in a few words at most (e.g. «حسب ورقة MemGPT»); if the reply says it doesn't know, say «ما بعرف» plainly and why "
    "in one sentence. At most 450 characters. Reply with ONLY JSON: {\"spoken\": \"...\"}."
)


def _mostly_latin(text: str) -> bool:
    ar = sum(1 for c in text or "" if "\u0600" <= c <= "\u06ff")
    la = sum(1 for c in text or "" if c.isascii() and c.isalpha())
    return la > ar


_SYMBOLS = re.compile(r"[*_#`>|•▪●■◆→←⇒✅⚠️📌⏰⏳🛑🤷\[\]{}<>~^=+]+")


def spoken_numbers_ar(text: str) -> str:
    """Write small numbers and percentages as spoken Levantine words."""
    def pct(m):
        return f"{_ar_num(max(0, min(100, int(m.group(1)))))} بالمية"
    text = re.sub(r"(\d{1,3})\s*[%٪]", pct, text)

    def num(m):
        n = int(m.group(0))
        return _ar_num(n) if n <= 100 else m.group(0)
    return re.sub(r"(?<![\w.])\d{1,3}(?![\w.])", num, text)


_CONF_IN_REPLY = re.compile(r"(?:ثقتي|الثقة|confidence)\D{0,12}(\d{1,3})\s*[%٪]", re.I)


def spoken_version(model, reply: str, lang: str) -> str:
    """The text to speak. Arabic: a short Levantine rewrite (model), with a safe fallback that never turns English."""
    # citation lines ("• Title — §1 #7") are for reading, not for hearing
    plain = "\n".join(l for l in (reply or "").splitlines()
                       if not re.search(r"§|—\s*(p\.|ص|#)|^\s*•\s.*\(\d{4}\.\d{4,5}\)", l))
    base = speakable(plain, lang=lang)
    if not (lang or "ar").startswith("ar"):
        return base
    out = ""
    fn = getattr(model, "complete_json", None) if model is not None else None
    if fn is not None and base:
        import json as _json
        for attempt in range(2):     # Groq json mode sometimes rejects one output; one more try is cheap
            try:
                raw = fn(SPOKEN_PROMPT, (reply or "")[:2500], max_tokens=1500, temperature=0.3)
                m = re.search(r"\{.*\}", raw or "", re.S)
                out = str((_json.loads(m.group(0)) if m else {}).get("spoken") or "").strip()
                if out:
                    break
            except Exception as e:
                log.info("spoken rewrite failed (%s)%s", type(e).__name__, "; retrying" if attempt == 0 else "; using the plain reply")
                out = ""
    if not out or _mostly_latin(out):
        out = base
    if _mostly_latin(out):
        # never read an English text in an English voice for an Arabic question
        out = "الجواب مكتوب بالرسالة، بس ما قدرت أحكيه بالعربي هلأ."
    out = _SYMBOLS.sub(" ", out)
    out = spoken_numbers_ar(out)
    # the spoken confidence must be the reply's confidence, word for word
    m = _CONF_IN_REPLY.search(reply or "")
    if m:
        want = f"{_ar_num(max(0, min(100, int(m.group(1)))))} بالمية"
        if want not in out:
            out = re.sub(r"ثقتي[^.،]{0,40}بالمية[.،]?", "", out).strip()
            out = f"{out} ثقتي {want}."
    return re.sub(r"\s{2,}", " ", out).strip()[:MAX_SPEAK_CHARS]


def synthesize(text: str, dest: Path, *, lang: str = "ar", voice: str | None = None,
               rate: str | None = None, pitch: str | None = None) -> Path:
    """Write an OGG/Opus voice note to dest. Raises VoiceError on failure."""
    spoken = speakable(text, lang=lang)
    if not spoken:
        raise VoiceError("empty")
    if not shutil.which("ffmpeg"):
        raise VoiceError("no_ffmpeg")
    try:
        import edge_tts
    except ImportError as e:
        raise VoiceError("no_tts") from e
    voice = voice or pick_voice(lang)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        mp3 = Path(td) / "out.mp3"
        try:
            _edge_save(spoken, voice, mp3, rate=rate or os.environ.get("OTHMAN_TTS_RATE") or TTS_RATE,
                       pitch=pitch or os.environ.get("OTHMAN_TTS_PITCH") or TTS_PITCH)
        except Exception as e:
            log.warning("tts failed (%s)", type(e).__name__)
            raise VoiceError("tts_failed") from None
        _to_opus(mp3, dest)
    return dest


def _edge_save(text: str, voice: str, dest: Path, *, rate: str = TTS_RATE, pitch: str = TTS_PITCH) -> None:
    import asyncio
    import edge_tts

    async def run():
        await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(str(dest))

    try:
        asyncio.run(run())
    except RuntimeError:
        # already inside a loop (shouldn't happen in the bot); run in a fresh loop in a thread
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: asyncio.run(run())).result(timeout=60)


def _to_opus(src: Path, dest: Path) -> None:
    try:
        out = subprocess.run(
            [FFMPEG, "-y", "-i", str(src), "-c:a", "libopus", "-b:a", "24k", "-vbr", "on",
             "-application", "voip", str(dest)],
            check=False, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise VoiceError("ffmpeg_failed") from e
    if out.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 0:
        raise VoiceError("ffmpeg_failed")


def parse_voice_args(args: list[str] | tuple[str, ...]) -> str | None:
    """'/voice on' -> 'on', '/voice off' -> 'off', bare /voice -> None (toggle)."""
    parts = [a.strip().lower() for a in args if str(a).strip()]
    if not parts:
        return None
    w = parts[0]
    if w in {"on", "شغل", "شغّل", "افتح", "1", "true", "yes"}:
        return "on"
    if w in {"off", "سكر", "سكّر", "وقف", "أوقف", "0", "false", "no"}:
        return "off"
    return None
