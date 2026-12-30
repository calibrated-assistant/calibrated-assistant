"""MODULE 7 - A CHAT FRONT-END: Othman on Telegram (long polling, read-only, one owner).

What it is
  A small bot that lets the owner talk to the same brain from a phone. It uses Telegram's `getUpdates`
  long polling: the process on this machine asks Telegram "anything new?" and answers. No webhook, no
  hosting, no open port.

What it can do
  * free-form questions        -> a normal assistant reply (Palestinian Arabic or English, matching the user)
  * yes/no or forecast claims  -> the cognition graph: answer + confidence + short evidence, or "ما بعرف"
                                  when the final confidence is below the IDK threshold
  * /pool      today's pool questions and what Othman WOULD answer (dry run)
  * /passport  the public passport link and a summary       * /memory   what long-term memory has learned
  * /books, /book, /book_delete  local bookshelf (PDF/TXT/MD/EPUB), answers grounded only in the book
  * /analyze TOPIC   break a topic into points with confidence and a real source (or reasoning only)
  * /inspire TOPIC   labelled ideas (not facts); never saved as memory
  * /help, /start, /reset

What it can NEVER do (enforced in code, not by promise)
  * submit anything to the Mizan ledger or run the practice test: the MCP client it uses is wrapped so that
    only `mizan_pool`, `mizan_get_passport` and `mizan_status` exist (see `ReadOnlyMcp`).
  * talk to a second person: ONE Telegram user is paired (the first private-chat /start after the bot starts);
    his id is stored in a local file outside git (mode 0600). Everyone else gets a polite refusal.
  * leak its token: the token is only read from the environment, only ever put into the request URL, never
    logged (exceptions are re-raised without URLs; the log filter also masks anything shaped like a token).

Everything that is not the network (routing, auth, formatting) is plain Python and unit-tested with fakes.
"""
from __future__ import annotations

import faulthandler
import json
import logging
import os
import re
import queue
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from . import AGENT_NAME, DISPLAY_NAME
from . import calibration
from . import cutoff
from . import persistent_memory
from . import claims as claimsmod
from .context import context_for
from .brain import build_cognition
from .mcp_client import ToolNotAllowed
from .retry import RetryableError
from .textclean import dedupe_lines
from .pool import answer_pool, redact as redact_mizan
from .explore import analyze as run_analysis, format_analysis, format_inspiration, inspire as run_inspiration, parse_inspire_args
from .webtool import PublicFetcher
from . import web_eyes
from . import graph_memory
from .books import (
    DEFAULT_ROOT as BOOKS_ROOT, TELEGRAM_MAX_BYTES, BookError, Hit, Library,
    format_book_answer, grounded_answer,
)
from .books import _safe_name as _safe_download_name
from .voice import (LEVANTINE_VOICES, MAX_AUDIO_SECONDS, VoiceError, parse_voice_args, pick_voice,
                    resolve_voice_name, speakable, spoken_command, spoken_version, synthesize, transcribe)
from . import tasks as taskmod
from .reasoning import force_mode, route
from . import friend, rephrase, tg_extras, ui
from .templates import template_for
from .ui import MAIN_KEYBOARD

log = logging.getLogger(__name__)

TOKEN_ENV = "OTHMAN_TELEGRAM_BOT_TOKEN"
TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")
from . import policy  # noqa: E402  (the one security policy; see policy.py)
from . import wording  # noqa: E402  (how Othman writes to the owner)
from . import capabilities, commands as cmdmod  # noqa: E402  (stage 2)
from . import learning as learnmod  # noqa: E402  (self-learning rule)
from .notes import NoteError  # noqa: E402
from . import language_tools, fact_check, provenance  # noqa: E402  (toolkit batch 1, 28 Dec 2026)
_SECRET_SHAPES = policy.TOKEN_RE    # kept for older imports; the patterns live in policy.py

OWNER_FILE = Path.home() / ".config" / "calibrated-assistant" / "telegram_owner.json"
STATE_DIR = Path.home() / ".local" / "state" / "calibrated-assistant"
PASSPORT_URL = f"https://qants.fyi/passport/{AGENT_NAME}"

MAX_INPUT_CHARS = 1500       # longer messages are cut (and the user is told)
MAX_REPLY_CHARS = 3800       # Telegram's hard limit is 4096
HISTORY_MESSAGES = 12        # short per-chat context (6 turns), in memory only
RATE_MAX, RATE_WINDOW = 12, 60.0   # at most 12 messages per minute from the owner
REFUSAL_EVERY = 60.0         # a stranger is answered at most once per minute
POOL_CACHE_SECONDS = 600
POLL_SECONDS = 25
CONNECT_TIMEOUT = 10.0          # a hung proxy must not block connect forever
CALL_TIMEOUT = 20.0             # ordinary Bot API calls (getMe, sendMessage, …)
WATCHDOG_STALE = 90.0           # no successful getUpdates for this long -> rebuild the HTTP client
HANDLER_SLOW = 20.0             # a reply taking longer than this gets a short "working on it" note
HANDLER_STUCK = 600.0           # one update handled for this long (box-awake time) -> dump threads, exit, supervisor restarts
LEADER_WAIT = 20.0               # a woken-up host waits this long for its lease before it leaves an update to the leader
LATE_EVERY = 3600.0             # at most one «sorry I was asleep» per hour
LATE_AFTER = 180.0              # a message older than this when we read it gets a short apology (the box was asleep)
BUSY_RETRY_AFTER = 45.0         # a model-busy (429) failure is retried once after this long
WATCHDOG_STUCK = 180.0          # the poll loop itself has not returned for this long -> exit, supervisor restarts
READ_ONLY_TOOLS = frozenset({"mizan_pool", "mizan_get_passport", "mizan_status"})


# ---------------------------------------------------------------- secrets hygiene

class TokenError(RuntimeError):
    pass


def extract_token(raw: str | None) -> str:
    """The env value may be a whole pasted BotFather message; pull out the one token in it."""
    found = list(dict.fromkeys(TOKEN_RE.findall(raw or "")))
    if len(found) != 1:
        raise TokenError(f"{TOKEN_ENV} must contain exactly one bot token (found {len(found)})")
    return found[0]


def scrub(text: object) -> str:
    """Mask anything shaped like a secret (bot token, Mizan key, Groq / GitHub token)."""
    return policy.redact(text)


class RedactingFilter(logging.Filter):
    """Attach to every log handler: whatever gets logged, a token-shaped string never reaches the file."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = scrub(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = scrub(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = scrub(record.exc_text)
        return True


def install_log_redaction() -> None:
    f = RedactingFilter()
    for h in logging.getLogger().handlers:
        h.addFilter(f)


# ---------------------------------------------------------------- Telegram HTTP

class TelegramError(RuntimeError):
    """A failed Bot API call. Never carries the URL (the URL contains the token)."""

    def __init__(self, method: str, status: int | None, description: str = "", retry_after: float | None = None):
        super().__init__(f"telegram {method} failed: status={status} {scrub(description)[:200]}")
        self.method, self.status, self.retry_after = method, status, retry_after


def _http_timeout(read: float) -> httpx.Timeout:
    """Every call has a connect cap and a read cap. A proxy that goes silent must not hang us forever."""
    return httpx.Timeout(connect=CONNECT_TIMEOUT, read=read, write=CONNECT_TIMEOUT, pool=CONNECT_TIMEOUT)


class TelegramApi:
    def __init__(self, token: str, *, base: str = "https://api.telegram.org",
                 transport: httpx.BaseTransport | None = None, timeout: float | None = None):
        self._base = base.rstrip("/")
        self._token = token
        self._prefix = f"{self._base}/bot{token}/"
        self._transport = transport
        # Default client timeout is for ordinary calls; getUpdates always passes its own (poll + 10s).
        self._timeout = _http_timeout(float(timeout if timeout is not None else CALL_TIMEOUT))
        self._http = self._new_client()
        self.rebuilds = 0

    def _new_client(self) -> httpx.Client:
        # The default client is used for short calls. getUpdates uses a one-off client with Connection: close
        # so a proxy cannot keep a dead long-poll socket in the pool.
        return httpx.Client(timeout=self._timeout, transport=self._transport)

    def rebuild(self) -> None:
        """Drop pooled connections. Used after a timeout or a stale long poll."""
        old = self._http
        self._http = self._new_client()
        self.rebuilds += 1
        try:
            old.close()
        except Exception:
            pass
        log.warning("telegram HTTP client rebuilt (pooled connections dropped)")

    def __repr__(self) -> str:
        return "TelegramApi(<token hidden>)"

    def close(self) -> None:
        self._http.close()

    def call(self, method: str, params: dict | None = None, *, timeout: float | None = None,
             client: httpx.Client | None = None):
        http = client or self._http
        # Always pass an explicit timeout so a call can never inherit an infinite default.
        to = _http_timeout(float(timeout if timeout is not None else CALL_TIMEOUT))
        try:
            r = http.post(self._prefix + method, json=params or {}, timeout=to)
        except httpx.HTTPError as e:   # str(e) can contain the URL: keep only the class name
            if client is None and isinstance(e, (httpx.TimeoutException, httpx.TransportError, httpx.RemoteProtocolError)):
                self.rebuild()
            raise TelegramError(method, None, type(e).__name__) from None
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code != 200 or not data.get("ok"):
            ra = (data.get("parameters") or {}).get("retry_after")
            raise TelegramError(method, r.status_code, str(data.get("description", "")), float(ra) if ra else None)
        return data.get("result")

    def get_me(self) -> dict:
        return self.call("getMe", timeout=CALL_TIMEOUT)

    def get_updates(self, offset: int | None, timeout: int = POLL_SECONDS) -> list[dict]:
        poll = max(0, min(int(timeout), POLL_SECONDS))
        p: dict = {"timeout": poll, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            p["offset"] = offset
        # One-off client, no keep-alive: a proxy that drops an idle long-poll cannot leave a half-open socket.
        read = poll + 10.0
        http = httpx.Client(timeout=_http_timeout(read), transport=self._transport,
                            headers={"Connection": "close"})
        try:
            return self.call("getUpdates", p, timeout=read, client=http) or []
        except TelegramError:
            self.rebuild()
            raise
        finally:
            http.close()

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None) -> None:
        chunks = split_message(text)
        for i, chunk in enumerate(chunks):
            p = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
            if reply_markup is not None and i == len(chunks) - 1:      # buttons go under the last part
                p["reply_markup"] = reply_markup
            self.call("sendMessage", p)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:180]})

    def send_typing(self, chat_id: int) -> None:
        try:
            self.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        except TelegramError:
            pass

    def send_recording(self, chat_id: int) -> None:
        try:
            self.call("sendChatAction", {"chat_id": chat_id, "action": "record_voice"})
        except TelegramError:
            pass

    def send_voice(self, chat_id: int, path: Path, *, caption: str = "") -> None:
        """Send an OGG/Opus file as a voice note. The path is local; the token stays in the URL only."""
        data = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1024]
        try:
            with open(path, "rb") as f:
                r = self._http.post(self._prefix + "sendVoice", data=data,
                                    files={"voice": (path.name or "reply.ogg", f, "audio/ogg")},
                                    timeout=_http_timeout(60.0))
        except httpx.HTTPError as e:
            if isinstance(e, (httpx.TimeoutException, httpx.TransportError, httpx.RemoteProtocolError)):
                self.rebuild()
            raise TelegramError("sendVoice", None, type(e).__name__) from None
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code != 200 or not body.get("ok"):
            raise TelegramError("sendVoice", r.status_code, str(body.get("description", "")))

    def set_commands(self, commands: list[tuple[str, str]], language_code: str | None = None) -> None:
        p: dict = {"commands": [{"command": c, "description": d} for c, d in commands]}
        if language_code:
            p["language_code"] = language_code
        self.call("setMyCommands", p)

    def get_commands(self) -> list[dict]:
        return self.call("getMyCommands", {}) or []

    def get_file(self, file_id: str) -> dict:
        return self.call("getFile", {"file_id": file_id}) or {}

    def download_file(self, file_path: str, dest: Path, *, max_bytes: int) -> int:
        """Write the file to `dest`. The download URL contains the token: never log it."""
        url = self._prefix.replace("/bot", "/file/bot") + file_path.lstrip("/")
        n = 0
        try:
            with self._http.stream("GET", url, timeout=_http_timeout(60.0)) as r:
                r.raise_for_status()
                dest.parent.mkdir(parents=True, exist_ok=True)
                with open(dest, "wb") as f:
                    for chunk in r.iter_bytes():
                        n += len(chunk)
                        if n > max_bytes:
                            dest.unlink(missing_ok=True)
                            raise TelegramError("getFile", r.status_code, "file too large")
                        f.write(chunk)
        except TelegramError:
            raise
        except httpx.HTTPError:
            dest.unlink(missing_ok=True)
            self.rebuild()
            raise TelegramError("getFile", None, "download failed") from None
        return n


def _update_kind(msg: dict, cmd: str | None) -> str:
    """A short label for the log: text / voice / audio / document / command:/foo. Never the content."""
    if cmd:
        return f"command:{cmd}"
    if msg.get("voice"):
        return "voice"
    if msg.get("audio"):
        return "audio"
    if msg.get("document"):
        return "document"
    if (msg.get("text") or "").strip():
        return "text"
    return "other"


def split_message(text: str, limit: int = MAX_REPLY_CHARS) -> list[str]:
    text = text.strip() or "…"
    out = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    out.append(text)
    return out


# ---------------------------------------------------------------- read-only MCP

class ReadOnlyMcp:
    """Wraps the MCP client: only the three read tools exist. mizan_check / mizan_try / mizan_issue_key do not."""

    def __init__(self, inner):
        self._inner = inner

    def initialize(self):
        return self._inner.initialize()

    def call_tool(self, name: str, arguments: dict | None = None, **kw):
        if name not in READ_ONLY_TOOLS:
            raise ToolNotAllowed(f"tool {name!r} is not available from Telegram (read-only chat)")
        return self._inner.call_tool(name, arguments, **kw)

    def close(self):
        self._inner.close()


# ---------------------------------------------------------------- owner pairing and local state

class OwnerStore:
    """The one paired Telegram user, in a local file outside git (0600)."""

    def __init__(self, path: Path | str = OWNER_FILE):
        self.path = Path(path)

    def load(self) -> dict | None:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d.get("user_id"), int) else None
        except (OSError, ValueError, AttributeError):
            return None

    def adopt_id(self, user_id: int) -> dict | None:
        """A second host (the Windows PC) is told the owner's Telegram id once, so nobody can pair it by /start."""
        if self.load():
            return self.load()
        self.pair({"id": int(user_id), "username": None, "first_name": None})
        return self.load()

    def pair(self, user: dict) -> dict:
        if self.load():
            raise RuntimeError("an owner is already paired")
        rec = {"user_id": int(user["id"]), "username": user.get("username"), "first_name": user.get("first_name"),
               "paired_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".owner-")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(rec, f)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        os.chmod(self.path, 0o600)
        return rec


class OffsetStore:
    """Last handled update id, so a restart does not answer the same message twice."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def load(self) -> int | None:
        try:
            return int(json.loads(self.path.read_text())["offset"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save(self, offset: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"offset": offset}))


class RateLimiter:
    def __init__(self, max_events: int = RATE_MAX, window: float = RATE_WINDOW, clock: Callable[[], float] = time.monotonic):
        self.max, self.window, self.clock, self._t = max_events, window, clock, deque()

    def allow(self) -> bool:
        now = self.clock()
        while self._t and now - self._t[0] > self.window:
            self._t.popleft()
        if len(self._t) >= self.max:
            return False
        self._t.append(now)
        return True


# ---------------------------------------------------------------- language and wording

from .friend import detect_lang, reply_lang  # noqa: E402,F401  (Arabic unless a full English sentence)


TEXT = {
    "ar": {
        "welcome": ui.MENU_AR,
        "paired": "تمام، انربطت فيك. هاد البوت الك لحالك من هلأ، وأي حدا تاني برفضه.\n\n",
        "help": ui.MENU_AR,
        "help_full": ("الأوامر، كل أمر بسطر:\n\n"
                 "ميزان\n"
                 "/pool: أسئلة مجمّع اليوم وشو كنت رح أجاوب (تجربة، ما بنبعت إشي)\n"
                 "/pool 3: السؤال رقم 3 بنصّه الإنجليزي مع الدليل\n"
                 "/mizan_news: آخر أخبار ميزان من qants.fyi\n"
                 "/passport: جواز عثمان العام\n"
                 "/exam: فحص ميزان محلي بدون توكن\n\n"
                 "الذاكرة\n"
                 "/remember الحقيقة: احفظ شي عنك أو عن شغلك\n"
                 "/memory: شو بعرف عنك، أو /memory كلمة للبحث\n"
                 "/forget الرقم: امسح حقيقة\n"
                 "/calibration: ذاكرة المعايرة\n\n"
                 "التفكير\n"
                 "/think السؤال: فكّر بعمق\n"
                 "/analyze الموضوع: حلّل لنقاط، كل نقطة بثقتها ومصدرها\n"
                 "/inspire الموضوع: أفكار مش حقائق\n"
                 "/reflect الموضوع: تأمل\n"
                 "/details: كيف فكّرت آخر مرة\n\n"
                 "الكتب\n"
                 "/books: كتبي\n"
                 "/book السؤال: جاوب من الكتب بس\n"
                 "/book_delete الرقم: احذف كتاب\n\n"
                 "المهام\n"
                 "/task المهمة: مهمة بالخلفية أو تذكير\n"
                 "/tasks: مهامك\n"
                 "/task_status الرقم: تفاصيل مهمة\n"
                 "/task_cancel الرقم: ألغِ مهمة\n\n"
                 "الصوت\n"
                 "/voice on: ردّ بصوت على المكتوب كمان\n"
                 "/voice off: نص بس\n"
                 "/voice_name: اسمع الأصوات واختار واحد" + tg_extras.HELP_AR + "\n\n"
                 "بقدر أسمع ملاحظة صوتية وأردّ بنص وصوت.\n"
                 "ابعتلي ملف PDF أو TXT أو MD أو EPUB وبجاوبك منه، وإذا مش موجود فيه بقولك ما بعرف.\n"
                 "ما ببعت إشي لميزان من هون."),
        "refuse": "عذراً، هاد المساعد خاص ومربوط بمستخدم واحد بس.\nSorry, this assistant is private and paired with a single user.",
        "slow": "على مهلك شوي، كتير رسائل بدقيقة. جرّب كمان لحظات.",
        "too_long": "(الرسالة طويلة، قرأت أول {n} حرف بس.)\n\n",
        "non_text": "ابعتلي سؤالك كتابة أو ملاحظة صوتية، أو ملف PDF أو TXT أو MD أو EPUB.",
        "error": "صار عندي خلل وأنا بجاوب. جرّب كمان شوي.",
        "busy": "مشغول هلأ، رح أرد بعد شوي 🙏",
        "working": "بفكر فيها وبرجعلك 🤔",
        "late": "آسف تأخرت عليك، كنت نايم شوي 🙏",
        "reset": "تمام، مسحت سياق المحادثة.",
        "voice_on": "من هلأ رح أردّ بصوت على رسائلك المكتوبة كمان. اكتب /voice off إذا بدك النص بس.",
        "voice_off": "تمام، الرد الصوتي للرسائل المكتوبة طافي. إذا بتبعت ملاحظة صوتية لسا بردّ عليك بنص وبصوت.",
        "voice_status_on": "الرد الصوتي على المكتوب: شغّال. اكتب /voice off لتطفّيه.",
        "voice_status_off": "الرد الصوتي على المكتوب: طافي (بضل شغّال لما تبعت ملاحظة صوتية). اكتب /voice on لتشغّله.",
        "voice_listen": "عم اسمعك",
        "voice_fail": "ما قدرت أسمع الملاحظة الصوتية. جرّب كمان مرة، أو اكتب سؤالك.",
        "voice_too_long": "الملاحظة الصوتية أطول من دقيقتين، أو أكبر من المسموح. اختصرها وجرّب.",
        "voice_empty": "ما التقطت كلام واضح بالملاحظة. جرّب بمكان أهدى، أو اكتب سؤالك.",
        "voice_say_fail": "كتبلك الجواب تحت، بس ما قدرت أطلع الرد الصوتي هالمرة.",

        "yes": "آه", "no": "لأ", "idk": "ما بعرف",
        "answer": "الجواب", "conf": "ثقتي", "understood": "فهمت السؤال هيك", "evidence": "الدليل", "trace": "كيف وصلت",
        "lean": "كنت بميل لـ", "below": "ثقتي أقل من {t}%، فما بغامر",
        "pool_head": "مجمّع {day}: هيك كنت رح أجاوب (تجربة، ما انبعت إشي)",
        "pool_none": "ما في مجمّع منشور هلأ.",
        "pool_note": "اكتب /pool رقم لتشوف النص الإنجليزي والدليل. الإجابات الرسمية ممكن تختلف عن هاي.",
        "pool_bad": "ما في سؤال بهاد الرقم.",
        "pool_fail": "ما قدرت أقرا المجمّع هلأ: {why}",
        "passport_fail": "ما قدرت أقرا جواز السفر هلأ.",
        "passport": "جواز عثمان العام: {url}\nالإصدار: {ver}\nإجابات مسجّلة: {sub}، منها محسومة: {res}\nالحالة: {status}\nبيحتاج {need} إجابة محسومة من المجمّع قبل ما ينحسب تقييمه رسمياً.",
        "mem_none": "الذاكرة لسا فاضية: ما في نتائج محسومة تعلّمت منها.",
        "mem_head": "الذاكرة طويلة المدى: {n} إجابة محسومة، إصابات {hits} ({rate}%), متوسط الثقة {conf}%، Brier {brier}.",
        "no_model": "هلأ ما عندي نموذج لغوي شغّال، فبقدر أجاوب على الأوامر وأسئلة الحساب البسيطة بس.",
        "source": "المصدر",
        "book_ok": "تمام، خزّنت «{title}» ({kind}، {chunks} مقطع، المعرّف `{id}`). اسألني منه، أو اكتب /book السؤال إذا بدك تجبر الإجابة من الكتاب.",
        "book_list": "الكتب المخزّنة ({n}):",
        "book_none": "ما عندي كتب مخزّنة. ابعتلي PDF أو TXT أو MD أو EPUB (حدّ 20 ميغا).",
        "book_deleted": "حذفت «{title}» (`{id}`).",
        "book_need_id": "اكتب /book_delete وبعديه معرّف الكتاب. شوف المعرّفات بـ /books.",
        "book_need_q": "اكتب /book وبعديه السؤال.",
        "analyze_need": "اكتب /analyze وبعديه الموضوع أو النص اللي بدك أحلّله.",
        "inspire_need": "اكتب /inspire وبعديه الموضوع. اختياري: /inspire 7 الموضوع (من 1 لـ 10 أفكار).",
        "book_too_big": "الملف أكبر من 20 ميغا، وحدّ تلغرام للبوتات 20 ميغا. قسّمه أو ابعت نسخة أصغر.",
        "book_unsupported": "بفهم PDF وTXT وMD وEPUB بس.",
        "book_scanned": "هالـPDF صورة من غير طبقة نص، فما بقدر أقرأه. ابعت نسخة فيها نص قابل للنسخ، أو TXT/MD.",
        "book_empty": "ما لقيت نص بالملف.",
        "book_dup": "هاد الكتاب مخزّن من قبل (`{id}`).",
        "book_full": "المكتبة ممتلئة (حدّ 60 كتاب أو 12 مليون حرف). احذف كتاب بـ /book_delete.",
        "book_bad": "ما قدرت أقرأ الملف ({why}).",
        "book_fail": "فشل تنزيل أو تخزين الملف. جرّب كمان شوي.",
    },
    "en": {
        "welcome": ui.MENU_EN,
        "paired": "Done, I'm paired with you. This bot is yours alone from now on; anyone else is refused.\n\n",
        "help": ui.MENU_EN,
        "help_full": ("Commands:\n"
                 "/pool: today's pool questions and what I would answer (a dry run; nothing is sent)\n"
                 "/pool 3: details and evidence for question 3\n"
                 "/passport: my public passport link and a summary\n"
                 "/memory: what my long-term memory has learned\n"
                 "/books: the books I have stored\n"
                 "/book QUESTION: ask me from the books only\n"
                 "/book_delete ID: delete a book\n"
                 "/analyze TOPIC: break a topic or text into points, each with a confidence and a source (or reasoning only). Below 55% is marked uncertain\n"
                 "/inspire TOPIC: ideas and suggestions (ideas, not facts, and not saved to memory). Optional: /inspire 7 TOPIC\n"
                 "/voice on or /voice off: also reply with a voice note to typed messages (by default I only speak when you send a voice note)\n"
                 "/voice_name: pick my Arabic voice (taim, laith, rami, sana, amany, layla)\n"
                 "/task <request>: a background task (research, summarize, analyze, ideas, extract facts, fetch a link, reminders, schedules like 'every day at 9')\n"
                 "/tasks: your tasks · /task_status <id> · /task_cancel <id>\n"
                 "/think QUESTION: think deeply (hypotheses, evidence, strongest objection, revision) with calibrated confidence\n"
                 "/reflect TOPIC: the top level: contemplation, ideas with analogies, all labelled hypotheses\n"
                 "/details: the full chain of the last deep answer or contemplation (or /details <id>)\n"
                 "/exam (or /فحص): the local single-round Mizan exam, zero tokens (/exam last: latest result)\n"
                 "/status: which machine is answering and whether it leads\n"
                 "/reset: clear the chat context\n\n"
                 "I can listen to a voice note and reply with both text and a voice note. "
                 "Send me a PDF, TXT, MD or EPUB (20 MB limit) and I'll store it, then answer questions from it with a page citation. "
                 "If the answer is not in the book I say I don't know and I will not invent one. "
                 "Ask a true/false question and I'll answer with a confidence. This bot is read-only: it cannot send answers to Mizan or run the practice test."),
        "refuse": "عذراً، هاد المساعد خاص ومربوط بمستخدم واحد بس.\nSorry, this assistant is private and paired with a single user.",
        "slow": "Easy, that's a lot of messages in a minute. Try again in a moment.",
        "too_long": "(Long message: I read only the first {n} characters.)\n\n",
        "non_text": "Please type or send a voice note, or a PDF, TXT, MD or EPUB file.",
        "error": "Something went wrong while answering. Please try again shortly.",
        "busy": "I'm busy right now, I'll answer in a moment 🙏",
        "working": "Thinking about it, I'll get back to you 🤔",
        "late": "Sorry for the delay, I was asleep for a bit 🙏",
        "reset": "Done, the chat context is cleared.",
        "voice_on": "I'll also reply with a voice note to your typed messages. Type /voice off for text only.",
        "voice_off": "Okay, voice replies to typed messages are off. I still reply with text and a voice note when you send a voice note.",
        "voice_status_on": "Voice replies to typed messages: on. Type /voice off to turn them off.",
        "voice_status_off": "Voice replies to typed messages: off (I still speak when you send a voice note). Type /voice on to enable them.",
        "voice_listen": "Listening",
        "voice_fail": "I could not hear that voice note. Please try again, or type your question.",
        "voice_too_long": "That voice note is longer than two minutes, or larger than the limit. Please shorten it and try again.",
        "voice_empty": "I did not catch clear speech in that note. Try a quieter place, or type your question.",
        "voice_say_fail": "I wrote the answer below, but I could not produce the voice reply this time.",

        "yes": "Yes", "no": "No", "idk": "I don't know",
        "answer": "Answer", "conf": "confidence", "understood": "I read the question as", "evidence": "Evidence", "trace": "How I got there",
        "lean": "I lean", "below": "my confidence is below {t}%, so I won't bet",
        "pool_head": "Pool {day}: this is what I would answer (a dry run, nothing sent)",
        "pool_none": "No pool is published right now.",
        "pool_note": "The official answers on the ledger may differ. Type /pool N for the evidence.",
        "pool_bad": "There is no question with that number.",
        "pool_fail": "I couldn't read the pool right now: {why}",
        "passport_fail": "I couldn't read the passport right now.",
        "passport": "Othman's public passport: {url}\nVersion: {ver}\nAnswers on file: {sub}, resolved: {res}\nStatus: {status}\nIt needs {need} resolved pool answers before it is formally rated.",
        "mem_none": "Memory is still empty: no resolved answers to learn from.",
        "mem_head": "Long-term memory: {n} resolved answers, {hits} hits ({rate}%), mean confidence {conf}%, Brier {brier}.",
        "no_model": "I have no working language model right now, so I can only run commands and simple calculations.",
        "source": "Source",
        "book_ok": "Saved «{title}» ({kind}, {chunks} passages, id `{id}`). Ask me about it, or use /book QUESTION to force an answer from the books.",
        "book_list": "Stored books ({n}):",
        "book_none": "I have no books stored. Send me a PDF, TXT, MD or EPUB (20 MB limit).",
        "book_deleted": "Deleted «{title}» (`{id}`).",
        "book_need_id": "Type /book_delete followed by the book id. See /books for ids.",
        "book_need_q": "Type /book followed by your question.",
        "analyze_need": "Type /analyze followed by the topic or text you want me to break down.",
        "inspire_need": "Type /inspire followed by a topic. Optional: /inspire 7 TOPIC (1 to 10 ideas).",
        "book_too_big": "The file is over 20 MB, which is Telegram's bot limit. Split it or send a smaller copy.",
        "book_unsupported": "I only read PDF, TXT, MD and EPUB.",
        "book_scanned": "This PDF is a scan with no text layer, so I cannot read it. Send a copy with selectable text, or a TXT/MD file.",
        "book_empty": "I found no text in the file.",
        "book_dup": "This book is already stored (`{id}`).",
        "book_full": "The library is full (60 books or 12 million characters). Delete one with /book_delete.",
        "book_bad": "I could not read the file ({why}).",
        "book_fail": "Downloading or storing the file failed. Please try again shortly.",
    },
}

_TK_NUMBERS = re.compile(r"^\s*(?:افحص|افحصلي|دقق|تحقق من|راجع)\s+(?:ال)?(?:ارقام|أرقام)|^\s*(?:check|verify) (?:the )?(?:numbers|figures)",
                         re.I)
_TK_ORIGIN = re.compile(r"^\s*(?:شو|ما|وين)\s+(?:هو\s+)?(?:اصل|أصل)|^\s*(?:دورلي على|دوّرلي على|جيبلي)\s+(?:اصل|أصل)|"
                        r"^\s*(?:find|where is) the (?:origin|source) of", re.I)


# linking memory (graph_memory, 30 Dec 2026). These need a colon, so an ordinary «شو تغيّر بالسوق؟» stays a chat question.
_TK_GRAPH = (
    ("graph_link", re.compile(r"^\s*(?:اربط بين|شو بيربط|شو الربط بين|شو العلاقة بين|how (?:are|is) .* linked|link)\b", re.I)),
    ("graph_timeline", re.compile(r"^\s*(?:ال)?خط(?:\s+ال)?\s*زمني|^\s*timeline\b", re.I)),
    ("graph_changes", re.compile(r"^\s*(?:شو|ما|ايش)\s+(?:الي\s+|اللي\s+)?تغي[ّ]?ر|^\s*what changed\b", re.I)),
    ("graph_save", re.compile(r"^\s*(?:احفظ|سجّ?ل)\s+(?:ب|في\s+)?ذاكرة الربط|^\s*remember (?:the )?links\b", re.I)),
)


def toolkit_kind(first_line: str) -> str | None:
    """«افحص أرقام التقرير: …» -> numbers; «شو أصل هالنص: …» -> origin; linking-memory commands with a colon; else None."""
    t = first_line or ""
    if _TK_NUMBERS.search(t):
        return "numbers"
    if _TK_ORIGIN.search(t):
        return "origin"
    if re.search(r"[:：]", t):
        for kind, rx in _TK_GRAPH:
            if rx.search(t):
                return kind
    return None


def _toolkit_body(text: str) -> str:
    m = re.search(r"[:：\n]", text or "")
    return (text[m.end():] if m else "").strip()


_TASK_PHRASE = re.compile(
    r"^\s*(?:(?:ا?عمل(?:ي|لي|ّلي)|اعمللي|سجّ?ل(?:ي|لي)?|ضيف(?:لي)?)\s+مهم[ةه]|مهم[ةه]\s*[:：]|"
    r"(?:ذ|ف)كّ?رني|remind me|(?:new\s+)?task\s*:|background task\s*:?)", re.I)

THINK_TEXT = {
    "ar": {"ack_deep": "تمام، بفكر فيها بعمق وبرجعلك 🧠",
           "ack_reflect": "تمام، رح أتأمل فيها وبرجعلك ✨",
           "need_deep": "اكتب السؤال بعد /think، مثلاً: /think شو أحسن طريقة أبني فيها وكيل بيتعلم من أخطائه؟",
           "need_reflect": "اكتب الموضوع بعد /تأمل أو /reflect، مثلاً: /تأمل كيف ممكن عثمان يصير أذكى كل يوم؟",
           "no_details": "ما عندي تفاصيل تفكير محفوظة لهلأ. جرّب /think أو /تأمل أولاً، أو /details رقم_المهمة."},
    "en": {"ack_deep": "Okay, I'll think it through and get back to you 🧠",
           "ack_reflect": "Okay, I'll reflect on it and get back to you ✨",
           "need_deep": "Write the question after /think, e.g. /think what's the best way to build an agent that learns from mistakes?",
           "need_reflect": "Write the topic after /reflect, e.g. /reflect how could Othman get smarter every day?",
           "no_details": "No saved thinking chain yet. Try /think or /reflect first, or /details <task id>."},
}

COMMANDS = [("pool", "Today's pool: what I'd answer (dry run)"), ("passport", "My public passport"),
            ("memory", "What my memory learned"), ("books", "Books I have stored"),
            ("book", "Ask a question from the books"), ("book_delete", "Delete a stored book"),
            ("analyze", "Break a topic into points with confidence"),
            ("inspire", "Suggest ideas (not facts)"),
            ("voice", "Voice replies to typed messages: /voice on or /voice off"),
            ("voice_name", "Pick my Arabic voice: taim, laith, rami, sana, amany, layla"),
            ("task", "Give me a background task"), ("tasks", "List my tasks"),
            ("task_status", "Status and result of a task"), ("task_cancel", "Cancel a task"),
            ("think", "Think deeply about a question"), ("reflect", "Contemplate (تأمل): ideas and analogies"),
            ("details", "How I thought, step by step"),
            ("reset", "Clear chat context"), ("help", "Help")]


def pct(x: float) -> str:
    return f"{round(100 * float(x))}"


def _clip(s: str, n: int) -> str:
    """Whole sentences only, never cut with «…» (wording.shorten)."""
    return wording.shorten(s, n)


def verdict_text(lang: str, answer: str, confidence: float | None, threshold: float) -> str:
    """«آه، متأكد 82%» / «لأ، متأكد 82%» / «ما بعرف: ثقتي تحت 55%»."""
    a = (answer or "idk").lower()
    return wording.verdict(a, confidence if a in ("yes", "no") else None, threshold, lang=lang)


def format_claim_reply(lang: str, statement: str, thought: dict, threshold: float) -> str:
    t = TEXT[lang]
    final = thought.get("final") or {}
    first = thought.get("first") or {}
    ans = final.get("answer", "idk")
    lines = [f"{t['understood']}: {_clip(statement, 300)}", "", verdict_text(lang, ans, final.get("confidence"), threshold)]
    if ans == "idk" and first.get("answer") in ("yes", "no"):
        lines.append(f"{t['lean']} {t[first['answer']]} ({pct(first.get('confidence', 0.5))}%)")
    why = first.get("rationale") or ""
    fc = thought.get("forecast") or {}
    if fc.get("error"):
        why = fc["error"]
    if why:
        lines += ["", f"{t['evidence']}: {_clip(why, 400)}"]
    src = thought.get("first_source")
    if src:
        lines.append(f"{t['source']}: {src}")
    trace = [x for x in (final.get("trace") or [])][:6]
    if trace:
        lines += ["", f"{t['trace']}:"] + [_clip(x, 170) for x in trace]
    return "\n".join(lines)


def format_pool(lang: str, rec: dict, threshold: float, detail: int | None = None) -> str:
    t = TEXT[lang]
    rows = rec.get("answers") or []
    if not rows:
        return t["pool_none"]
    if detail is not None:
        if not (1 <= detail <= len(rows)):
            return t["pool_bad"]
        r = rows[detail - 1]
        q = r.get("question") or ""
        ar = lang == "ar"
        out = [f"{detail}) {wording.pool_question_ar(q) if ar else q}"]
        if ar:
            out.append(f"النص الأصلي: {q}")                     # the English original appears only here
        out += ["", _pool_verdict(lang, r, threshold)]
        if r.get("p_yes") is not None:
            out.append((f"احتمال آه عندي: {pct(r['p_yes'])}%" if ar else f"My P(yes): {pct(r['p_yes'])}%"))
        if r.get("evidence"):
            out += ["", f"{t['evidence']}: {_clip(r['evidence'], 600)}"]
        if r.get("failures"):
            out.append(_clip("; ".join(map(str, r["failures"])), 300))
        if r.get("trace"):
            out += ["", f"{t['trace']}:"] + [_clip(x, 170) for x in r["trace"][:6]]
        hosts = sorted({(f.get("url") or "").split("/")[2] for f in (r.get("fetch_log") or []) if f.get("url")})
        if hosts:
            out += ["", ("المصادر اللي قريتها: " if ar else "Sources read: ") + "، ".join(hosts)]
        return "\n".join(out)
    day = rec.get("day") or "?"
    out = [t["pool_head"].format(day=wording.date_ar(day) if lang == "ar" else day), ""]
    for i, r in enumerate(rows[:15], 1):
        q = r.get("question") or ""
        out.append(f"{i}) {wording.pool_question_ar(q) if lang == 'ar' else _clip(q, 160)}")
        out.append(_pool_verdict(lang, r, threshold))
        out.append("")
    out.append(t["pool_note"])
    return "\n".join(out)


_SKIP_AR = {"closed": "السؤال تسكّر", "resolved": "السؤال انحسم", "void": "السؤال ألغي", "scheduled": "السؤال لسا ما فتح"}


def _pool_verdict(lang: str, r: dict, threshold: float) -> str:
    """One line: the answer and the confidence, or «ما بعرف» with a short reason."""
    if r.get("skipped"):
        status = str(r["skipped"]).rsplit(" ", 1)[-1].lower()
        why = _SKIP_AR.get(status, "ما قدرت أجاوب عليه") if lang == "ar" else str(r["skipped"])
        return (f"ما بعرف: {why}" if lang == "ar" else f"I don't know: {why}")
    a = (r.get("answer") or "idk").lower()
    return verdict_text(lang, a, r.get("confidence"), threshold)


# ---------------------------------------------------------------- intent routing

@dataclass
class Intent:
    kind: str          # "claim" | "chat"
    lang: str          # "ar" | "en"
    statement: str = ""


ROUTER_PROMPT = (
    "You route chat messages for Othman, an assistant. Decide whether the user's message asks for a yes/no verdict "
    "on a factual claim or a forecast (something that is either true or false), or is anything else (chit-chat, advice, "
    "explanations, open questions, tasks, opinions). Reply with ONLY a JSON object: "
    '{"kind": "claim" | "chat", "lang": "ar" | "en", "statement": "<text>"}. '
    'For "claim", statement = the claim restated as ONE self-contained declarative English sentence that is either true '
    "or false, keeping every number, name, unit and date (no hedging words, no question mark). "
    'For "chat", statement = "". lang = "ar" if the user wrote Arabic (any dialect), otherwise "en".'
)

_EN_Q = re.compile(r"^\s*(is|are|was|were|does|do|did|will|can|could|has|have|had|would|should)\b.*\?\s*$", re.I | re.S)
_EN_TF = re.compile(r"\b(true or false|yes or no|true\?|is it true)\b", re.I)
_AR_Q = re.compile(r"^\s*هل\b|صح ولا|صحيح (أن|إن|انو|إنو)|صح أو خطأ")


def heuristic_intent(text: str) -> Intent:
    lang = detect_lang(text)
    claim = bool(_EN_Q.match(text) or _EN_TF.search(text) or _AR_Q.search(text))
    return Intent("claim" if claim else "chat", lang, text.strip() if claim else "")


CHAT_SYSTEM = (
    "You are Othman (عثمان), a calibrated personal assistant living in a private Telegram chat with its owner. "
    "Reply in the language the user writes: if they write Arabic, answer in natural everyday Palestinian/Levantine "
    "colloquial Arabic (friendly, like talking to a friend; not stiff formal MSA), otherwise English. "
    "Be concise (under 900 characters), friendly, plain text only (no Markdown tables or headings). "
    "Be honest about uncertainty: if you do not know, or cannot check something (you cannot browse in this chat), say "
    "«ما بعرف» / \"I don't know\" and say what would settle it. Never invent facts, numbers, prices or sources. "
    "If the user wants a verdict on a true/false claim or a forecast, tell them to ask it directly as a yes/no question: "
    "then you answer with a confidence. You cannot submit anything to any ledger or perform actions in the world "
    "from this chat, and you must never claim you did. "
    "Thinking style: honesty first; separate fact from inference; speak in probabilities; say «ما بعرف» when the "
    "evidence is weak."
)


class Assistant:
    """Everything that needs the brain, the model, memory or the network, behind a few small methods."""

    def __init__(self, cfg, model, memory, *, mcp_factory, fetcher_factory=PublicFetcher, now=None, clock=time.monotonic):
        self.cfg, self.model, self.memory = cfg, model, memory
        self.mcp_factory, self.fetcher_factory, self.now, self.clock = mcp_factory, fetcher_factory, now, clock
        self._pool_cache: tuple[float, dict] | None = None
        self.last_confidence: float | None = None

    @property
    def threshold(self) -> float:
        return self.cfg.idk_threshold

    def _brain(self):
        c = self.cfg
        return build_cognition(self.model, self.memory, critique=c.critique, risky_cap=c.risky_cap,
                               idk_threshold=c.idk_threshold, min_n=c.min_n, recall_exact=False,
                               cited_cap=c.cited_cap, memory_cap=c.memory_cap,
                               tool_verified_cap=c.tool_verified_cap,
                               fetcher_factory=self.fetcher_factory, now=self.now)

    def classify(self, text: str) -> Intent:
        fn = getattr(self.model, "complete_json", None)
        if fn is None:
            return heuristic_intent(text)
        try:
            d = json.loads(re.search(r"\{.*\}", fn(ROUTER_PROMPT, text[:MAX_INPUT_CHARS]), re.S).group(0))
            kind = d.get("kind")
            lang = d.get("lang") if d.get("lang") in ("ar", "en") else detect_lang(text)
            st = str(d.get("statement") or "").strip()[:500]
            if kind == "claim" and st:
                return Intent("claim", lang, st)
            if kind == "chat":
                return Intent("chat", lang)
        except Exception as e:   # recorded; the heuristic router takes over
            log.warning("router failed (%s); using the heuristic", type(e).__name__)
        return heuristic_intent(text)

    def chat(
        self,
        history: list[dict],
        lang: str,
        *,
        extra: str = "",
        calibrate_alpha: float | None = calibration.MIZAN_ALPHA,
        max_confidence: float | None = None,
    ) -> str:
        fn = getattr(self.model, "converse", None)
        if fn is None:
            return TEXT[lang]["no_model"]
        raw = fn(friend.SIMPLE_SYSTEM + friend.CONF_RULE + extra, history).strip()
        text, conf = friend.with_confidence(
            cutoff.chat_postcheck(calibration.cap_text(raw), lang),
            lang,
            alpha=calibrate_alpha,
            cap=max_confidence,
        )
        self.last_confidence = conf               # the number shown on this reply (front-ends may also show a badge)
        return text

    def judge(self, statement: str) -> dict:
        return self._brain().invoke({"statement": statement})

    def judge_many(self, statements: list[str]) -> list[tuple[str, dict]]:
        """Each claim through the calibration brain ON ITS OWN (own caps, critique and threshold).
        One item failing (busy model) does not sink the others."""
        brain, out = self._brain(), []
        for st in statements:
            try:
                out.append((st, brain.invoke({"statement": st})))
            except RetryableError as e:
                log.warning("list item not judged (%s)", type(e).__name__)
                out.append((st, {"final": {"answer": "idk", "confidence": 0.5, "status": "error_after_retries",
                                           "error": type(e).__name__}}))
        return out

    def pool(self, force: bool = False) -> dict:
        if not force and self._pool_cache and self.clock() - self._pool_cache[0] < POOL_CACHE_SECONDS:
            return self._pool_cache[1]
        mcp = ReadOnlyMcp(self.mcp_factory())
        try:
            mcp.initialize()
            rec = redact_mizan(answer_pool(mcp, self._brain(), submit=False))
        finally:
            mcp.close()
        self._pool_cache = (self.clock(), rec)
        return rec

    def passport(self) -> dict:
        mcp = ReadOnlyMcp(self.mcp_factory())
        try:
            mcp.initialize()
            return mcp.call_tool("mizan_get_passport", {"agent_id": AGENT_NAME})
        finally:
            mcp.close()

    def memory_stats(self) -> tuple[object, list]:
        if self.memory is None:
            return None, []
        return self.memory.stats(None), self.memory.all_category_stats()


def format_passport(lang: str, data: dict, min_for_rated_default: int = 50) -> str:
    cur = data.get("current") or {}
    ov = cur.get("overall") or {}
    return TEXT[lang]["passport"].format(
        url=PASSPORT_URL, ver=data.get("current_version") or cur.get("agent_version") or "?",
        sub=ov.get("submitted", 0), res=ov.get("resolved", 0), status=cur.get("status") or ov.get("status") or "?",
        need=ov.get("min_for_rated", min_for_rated_default))


def format_memory(lang: str, overall, cats: list) -> str:
    t = TEXT[lang]
    if overall is None or not overall.n:
        return t["mem_none"]
    out = [t["mem_head"].format(n=overall.n, hits=overall.hits, rate=pct(overall.hit_rate),
                                conf=pct(overall.mean_confidence), brier=f"{overall.mean_brier:.3f}")]
    for c in cats[:8]:
        out.append(f"• {c.category}: {c.hits}/{c.n} ({pct(c.hit_rate)}%)")
    return "\n".join(out)


# ---------------------------------------------------------------- the bot

class TelegramBot(tg_extras.ExtrasMixin):
    def __init__(self, api, owners: OwnerStore, assistant: Assistant, offsets: OffsetStore, *,
                 library: Library | None = None, notes=None, sync=None, tasks=None, audit=None, threaded: bool = False,
                 lease=None, announce: bool = False, memory_dir: Path | str | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.api, self.owners, self.assistant, self.offsets = api, owners, assistant, offsets
        self.library = library
        self.notes = notes   # facts taught from Claude (othman_remember), shared through sync
        self.memory_dir = Path(memory_dir).expanduser() if memory_dir is not None else None
        self.sync = sync     # optional shared store (OTHMAN_SYNC); None = local only
        self.clock, self.sleep = clock, sleep
        self.rate = RateLimiter(clock=clock)
        self.history: dict[int, deque] = {}
        self.lang_pref: dict[int, str] = {}
        self.voice_on: dict[int, bool] = {}   # reply with voice to typed messages; default False
        self.voice_name: dict[int, str] = {}  # per-chat Arabic voice (/voice_name); default OTHMAN_TTS_VOICE or Taim
        self.voice_name.update(self._load_voice_prefs())   # the owner's choice survives restarts
        self.tasks = tasks    # optional TaskStore (background tasks); the worker runs in this process
        self.learner = None   # self-learning (learning.Learner); /learning on|off
        self.radar = None     # AI radar (ai_radar.Radar): /radar, daily digest; stopped by /learning off
        self.reflector = None  # reflection journal (journal.Reflector): /journal, /reflect_now
        self.strategist = None  # strategic plans (strategy.Strategist): /plan
        self.commands = None  # stage 2: the command runner, only when OTHMAN_COMMANDS=1
        if cmdmod.enabled():
            try:
                self.commands = cmdmod.default_runner()
            except OSError as e:
                log.warning("command runner unavailable: %s", type(e).__name__)
        self.audit = audit
        self.worker = None
        self._voice_turn = False              # True while handling a transcript (so a task remembers it came by voice)
        self._refused_at: dict[int, float] = {}
        self._slow_at = -1e9
        # threaded=True: polling never waits for a model call. Updates go into an ordered inbox and one handler thread.
        self.threaded = threaded
        self._exam_lock = threading.Lock()
        self._started = time.time()
        self.announce = announce                # run_bot: show the keyboard / menu once on start
        self.lease = lease                      # optional leader lease (several hosts, one answers)
        self._was_leader = False
        self.pending: dict[int, tuple[str, float]] = {}   # chat -> (button mode, when): the next message is the input
        self._ctx: dict[str, dict] = {}                   # chat answers the inline buttons can refer to
        self._ctx_n = 0
        self._inbox: queue.Queue = queue.Queue()
        self._handler: threading.Thread | None = None
        self._busy_since: float | None = None   # monotonic start of the update being handled
        self._library_missed = False
        self._last_lib = rephrase.AnswerMemory()     # chat -> last library answer, for «أعد بالقالب» (no new search)
        self._cur_cid: int | None = None
        self._out_lang = "-"                      # language of the last reply (logged per update, never the content)
        self._late_wall = 0.0                    # wall-clock time of the last «sorry I was asleep»

    # ---- one update
    def idle(self) -> bool:
        """No update is being answered right now (the lease hands over only at such a moment)."""
        q = getattr(self, "_inbox", None)
        return self._busy_since is None and (q is None or q.empty())

    def _lease_allows(self, u: dict) -> bool:
        """With a lease, only the leader handles updates, and never one the previous leader already answered."""
        if self.lease is None:
            return True
        if not self.lease.is_leader():
            log.info("dropped update=%s: not the leader", u.get("update_id"))
            return False
        uid = u.get("update_id")
        if uid is not None and not u.get("_retried") and uid < self.lease.shared_offset():
            log.info("dropped update=%s: already handled by the previous leader", uid)
            return False
        return True

    def _ready_to_handle(self, u: dict) -> bool:
        """After a pause the lease may have lapsed a moment ago: wait briefly for it instead of losing the message."""
        if self.lease is None:
            return True
        t0 = time.time()
        while not self.lease.is_leader() and time.time() - t0 < LEADER_WAIT:
            time.sleep(min(0.5, max(LEADER_WAIT / 20, 0.02)))
        return self._lease_allows(u)

    def _mark_handled(self, u: dict) -> None:
        uid = u.get("update_id")
        if uid is None or u.get("_retried"):
            return
        self.offsets.save(max(self.offsets.load() or 0, uid + 1))
        if self.lease is not None:
            self.lease.set_offset(uid + 1)

    def handle_update(self, u: dict) -> None:
        if not self._lease_allows(u):
            return
        if u.get("callback_query"):
            self._handle_callback(u["callback_query"])
            return
        msg = u.get("message")
        if not msg:
            return
        chat, user = msg.get("chat") or {}, msg.get("from") or {}
        if chat.get("type") != "private" or user.get("is_bot") or "id" not in user:
            return                                      # groups, channels, bots: no reply at all
        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else None
        owner = self.owners.load()
        cid = chat["id"]

        if owner is None:                               # nobody paired yet: only /start does anything
            if cmd == "/start":
                self.owners.pair(user)
                log.info("owner paired (id stored in the local owner file)")
                lang = self.lang_pref[cid] = "ar"
                self.api.send_message(cid, TEXT[lang]["paired"] + TEXT[lang]["help"], reply_markup=MAIN_KEYBOARD)
            return
        if user["id"] != owner["user_id"]:
            self._refuse(cid, user["id"])
            return
        if not self.rate.allow():
            if self.clock() - self._slow_at > RATE_WINDOW:
                self._slow_at = self.clock()
                self.api.send_message(cid, TEXT[self.lang_pref.get(cid, "ar")]["slow"])
            return
        lang0 = self.lang_pref.get(cid, "ar")
        slow = None
        if self.threaded:
            slow = threading.Timer(HANDLER_SLOW, self._slow_note, args=(cid, lang0))
            slow.daemon = True
            slow.start()
            age = time.time() - float(msg.get("date") or time.time())
            if age > LATE_AFTER and time.time() - self._late_wall > LATE_EVERY:
                self._late_wall = time.time()
                try:
                    self.api.send_message(cid, TEXT[lang0]["late"])
                except TelegramError:
                    pass
        try:
            t0 = self.clock()
            self._out_lang = "-"
            self._owner_message(cid, text, cmd, msg)
            log.info("handled update=%s type=%s ms=%.0f reply_lang=%s", u.get("update_id"), _update_kind(msg, cmd),
                     (self.clock() - t0) * 1000, self._out_lang)
        except Exception as e:
            busy = isinstance(e, RetryableError) or isinstance(e.__cause__, RetryableError)
            log.error("handler error: %s%s", type(e).__name__, " (model busy)" if busy else "", exc_info=not busy)
            try:
                self.api.send_message(cid, TEXT[self.lang_pref.get(cid, "ar")]["busy" if busy else "error"])
            except TelegramError:
                pass
            if busy and self.threaded and not u.get("_retried"):
                self._retry_later(u)
        finally:
            if slow is not None:
                slow.cancel()

    def _slow_note(self, cid: int, lang: str) -> None:
        try:
            self.api.send_message(cid, TEXT[lang]["working"])
        except Exception:
            pass

    def _retry_later(self, u: dict) -> None:
        """A busy model: answer once more a little later, so the promise «رح أرد بعد شوي» is kept."""
        u2 = {**u, "_retried": True}
        t = threading.Timer(BUSY_RETRY_AFTER, lambda: self._inbox.put(u2))
        t.daemon = True
        t.start()

    # ---- ordered handler thread (polling never blocks on it)
    def _handler_loop(self) -> None:
        while True:
            u = self._inbox.get()
            if u is None:
                return
            if not self._ready_to_handle(u):
                continue                  # NOT marked handled: it stays at Telegram / below the shared offset for the leader
            self._busy_since = self.clock()
            try:
                self.handle_update(u)
            except TelegramError as e:
                log.warning("update %s: %s", u.get("update_id"), e)
            except Exception as e:     # the handler thread never dies
                log.error("handler crashed: %s", type(e).__name__, exc_info=True)
            finally:
                self._busy_since = None
                self._mark_handled(u)

    def _check_handler(self) -> None:
        """Called from the poll loop: «polls succeed but the handler is stuck» is a failure too."""
        if not self.threaded:
            return
        if self._handler is None or not self._handler.is_alive():
            log.error("watchdog: handler thread is gone; exiting so the supervisor can restart")
            raise SystemExit(3)
        b = self._busy_since
        if b is not None and self.clock() - b > HANDLER_STUCK:
            log.error("watchdog: one update has been handled for %.0fs; dumping threads and exiting", self.clock() - b)
            try:
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            except Exception:
                pass
            raise SystemExit(3)

    def _refuse(self, cid: int, uid: int) -> None:
        now = self.clock()
        if now - self._refused_at.get(uid, -1e9) < REFUSAL_EVERY:
            return
        self._refused_at[uid] = now
        log.info("refused a message from a non-owner")
        self.api.send_message(cid, TEXT["ar"]["refuse"])

    def _owner_message(self, cid: int, text: str, cmd: str | None, msg: dict, *, lang_hint: str | None = None) -> None:
        self._cur_cid = cid
        lang = self.lang_pref.get(cid, "ar")
        if msg.get("voice") or msg.get("audio"):
            self._handle_voice(cid, msg, lang)
            return
        if msg.get("document"):
            self._ingest_document(cid, msg, lang)
            return
        if not text:
            self.api.send_message(cid, TEXT[lang]["non_text"])
            return
        if cmd:
            self.pending.pop(cid, None)
            if self._extra_command(cid, cmd, text.split()[1:], lang, raw=text):   # /mode /skills /run /sites /models
                return
            self._command(cid, cmd, text.split()[1:], lang)
            return
        if text.strip() in ui.BUTTON_MODES:
            self._button(cid, ui.BUTTON_MODES[text.strip()], lang)
            return
        pend = self.pending.pop(cid, None)
        if pend and self.clock() - pend[1] < 600:
            self._pending_input(cid, pend[0], text, lang, lang_hint)
            return
        reply_to = msg.get("reply_to_message") or {}
        if self.learner is not None and (reply_to.get("from") or {}).get("is_bot") and learnmod.looks_like_correction(text):
            g = self.learner.note_correction(reply_to.get("text") or "", text)      # a reply that corrects him
            self.api.send_message(cid, f"شكراً، سجّلت تصحيحك وبتعلّم منه" + (f" (فجوة #{g.id})." if g else "."))
            return
        if self.tasks is not None and _TASK_PHRASE.search(text):
            self._create_task(cid, _TASK_PHRASE.sub("", text, count=1).strip(" :،,-") or text,
                              reply_lang(text, hint=lang_hint), raw=text)
            return
        if self._toolkit_turn(cid, text, lang_hint):      # translate / write / proofread / check numbers / origin
            return
        if self._web_turn(cid, text, lang_hint):          # open URL / free web search / multi-source verify
            return
        cut = len(text) > MAX_INPUT_CHARS
        text = text[:MAX_INPUT_CHARS]
        forced, body = force_mode(text)
        if forced in ("deep", "reflect") and self.tasks is not None:      # only when he explicitly asks for it
            self._queue_thinking(cid, forced, body, reply_lang(body, hint=lang_hint))
            return
        if forced == "fast":
            text = body
        self.api.send_typing(cid)
        lang = self.lang_pref[cid] = reply_lang(text, hint=lang_hint)
        prefix = TEXT[lang]["too_long"].format(n=MAX_INPUT_CHARS) if cut else ""
        hist = self.history.setdefault(cid, deque(maxlen=HISTORY_MESSAGES))
        hist.append({"role": "user", "content": text})
        reply = dedupe_lines(self._arabic(self._talk(text, hist, lang, lang_hint), lang))
        hist.append({"role": "assistant", "content": _clip(reply, 800)})
        self._send_answer(cid, prefix + reply, lang, text)
        if self.voice_on.get(cid):
            self._speak_reply(cid, reply, lang)

    # ------------------------------------------------------------ toolkit batch 1 (28 Dec 2026)

    def _toolkit_turn(self, cid: int, text: str, lang_hint: str | None) -> bool:
        """A language / research tool turn. True when it answered. Runs BEFORE the chat path, so a translation is never
        forced into short Arabic, cut at MAX_INPUT_CHARS or translated back by enforce_arabic."""
        model = getattr(self.assistant, "model", None)
        first = (text or "").split("\n", 1)[0]
        kind = toolkit_kind(first)
        if kind is None:
            task = language_tools.detect(text)
            if task is None or model is None or not hasattr(model, "converse"):
                return False
            self.api.send_typing(cid)
            reply_lang = task.reply_lang
            reply = language_tools.run(model, task).render(reply_lang)
        else:
            body = _toolkit_body(text)
            reply_lang = "ar" if language_tools.has_arabic(first) else "en"
            if not body:
                reply = ("ابعت النص بعد نقطتين، مثلاً: «افحص أرقام التقرير: …»" if reply_lang == "ar"
                         else "Send the text after a colon.")
            elif kind == "numbers":
                reply = fact_check.render(fact_check.check_report(body, self._toolkit_sources(body)), reply_lang)
            elif kind.startswith("graph_"):
                reply = self._graph_turn(kind, body, model)
            else:
                reply = provenance.render(provenance.find_origin(body, self._toolkit_records(body)), reply_lang)
        if hasattr(self.assistant, "last_confidence"):
            self.assistant.last_confidence = None       # a tool reply carries its own check line, not a chat badge
        hist = self.history.setdefault(cid, deque(maxlen=HISTORY_MESSAGES))
        hist.append({"role": "user", "content": _clip(text, 800)})
        hist.append({"role": "assistant", "content": _clip(reply, 800)})
        self.lang_pref[cid] = reply_lang
        self._send_answer(cid, reply, reply_lang, text)
        return True

    def _web_turn(self, cid: int, text: str, lang_hint: str | None) -> bool:
        """Natural-language web tools: open a URL, search the web (free/keyless), or verify a claim across >=2 sources."""
        intent = web_eyes.detect_web_intent(text)
        if intent is None:
            return False
        kind, arg = intent
        lang = reply_lang(text, hint=lang_hint)
        self.api.send_typing(cid)
        raw_flag = str(os.environ.get("OTHMAN_WEB_EYES", "")).strip().lower()
        if raw_flag in ("0", "false", "no", "off"):
            reply = (
                "عيون الويب مطفية حالياً (OTHMAN_WEB_EYES=0)، فما بقدر أفتح روابط أو أبحث بالنت."
                if lang == "ar"
                else "Web eyes are currently disabled (OTHMAN_WEB_EYES=0), so I cannot open URLs or search the web."
            )
        else:
            web_fetcher = getattr(self, "web_fetcher", None)
            wiki_fetcher = None
            try:
                wiki_fetcher = getattr(self.assistant, "fetcher_factory", PublicFetcher)()
            except Exception:
                wiki_fetcher = None
            try:
                if kind == "open_url":
                    page = web_eyes.open_url(arg, fetcher=web_fetcher)
                    reply = web_eyes.render_open_url(page, lang=lang)
                elif kind == "verify":
                    vres = web_eyes.verify_claim(arg, lang=lang, fetcher=web_fetcher, wiki_fetcher=wiki_fetcher)
                    reply = web_eyes.render_verification(vres, lang=lang)
                else:
                    hits = web_eyes.search_web(arg, lang=lang, fetcher=web_fetcher, wiki_fetcher=wiki_fetcher)
                    reply = web_eyes.render_search_results(arg, hits, lang=lang)
            finally:
                if wiki_fetcher is not None and hasattr(wiki_fetcher, "close"):
                    try:
                        wiki_fetcher.close()
                    except Exception:
                        pass
        if hasattr(self.assistant, "last_confidence"):
            self.assistant.last_confidence = None
        hist = self.history.setdefault(cid, deque(maxlen=HISTORY_MESSAGES))
        hist.append({"role": "user", "content": _clip(text, 800)})
        hist.append({"role": "assistant", "content": _clip(reply, 800)})
        self.lang_pref[cid] = lang
        self._send_answer(cid, reply, lang, text)
        return True

    def _graph(self):
        if getattr(self, "_graph_mem", None) is None:
            self._graph_mem = graph_memory.GraphMemory(graph_memory.default_path())
        return self._graph_mem

    def _graph_turn(self, kind: str, body: str, model) -> str:
        """Linking memory commands: اربط بين: A | B — خط زمني: X — شو تغيّر: X من 15/12 — احفظ بذاكرة الربط: نص."""
        g = self._graph()
        try:
            from zoneinfo import ZoneInfo
            today = datetime.now(ZoneInfo("Asia/Hebron")).strftime("%Y-%m-%d")
        except Exception:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if kind == "graph_link":
            pair = graph_memory.split_pair(body)
            if not pair:
                return "ابعت الاسمين مفصولين بـ | مثلاً: «اربط بين: Martin | QANTS»"
            return graph_memory.render_path(pair[0], pair[1], g.connect(*pair))
        if kind == "graph_timeline":
            return graph_memory.render_timeline(body, g.timeline(body))
        if kind == "graph_changes":
            day = graph_memory.parse_day(body, today)
            if not day:
                return "حطّلي من أي تاريخ، مثلاً: «شو تغيّر: ميزان من 15/12»"
            name = re.split(r"\s+(?:من|منذ|since)\s+", body)[0].strip()
            name = None if not name or graph_memory.parse_day(name, today) else name
            return graph_memory.render_changes(g.changes_since(day, name), day)
        if model is None or not hasattr(model, "complete_json"):
            return "الموديل مش متاح هلأ، فما بقدر أستخرج الروابط من النص."
        out = g.extract(body, model, source=f"رسالة علان {today}", day=today)
        return (f"حفظت بذاكرة الربط: {out['entities']} كيان، {out['facts']} معلومة، {out['events']} حدث، كلهم «ادعاء» "
                f"بمصدر رسالتك اليوم." + (f" رفضت {len(out['rejected'])} لأنهم ناقصين." if out["rejected"] else ""))

    def _toolkit_sources(self, report: str) -> list:
        """Library passages, notes and memory files that may hold the report's figures, each with its kind and date."""
        out, seen = [], set()
        lib = self.library
        for line in report.splitlines():
            if not language_tools.numbers(line) or lib is None:
                continue
            try:
                hits = lib.search(line, k=4)
            except Exception:
                hits = []
            for h in hits:
                key = (h.book_id, h.ordinal)
                if key in seen:
                    continue
                seen.add(key)
                meta = lib.get(h.book_id) if hasattr(lib, "get") else None
                kind = {"file": "file", "url": "url", "preprint": "preprint", "note": "note"}.get(h.basis, "claim")
                out.append(fact_check.Source(f"{h.title} {h.locator}".strip(), kind, h.text,
                                             (getattr(meta, "added_at", "") or "")[:10], getattr(h, "url", "")))
        try:
            for n in (self.notes.list(limit=200) if self.notes is not None else []):
                out.append(fact_check.Source(f"ملاحظة {n.id}", "note", n.fact, (n.created_at or "")[:10]))
        except Exception:
            pass
        try:
            ctx = self._memory_context(report)
            for m in persistent_memory._MEM_BLOCK_RE.finditer(getattr(ctx, "prompt", "") or ""):
                out.append(fact_check.Source(m.group(1).strip(), "memory", m.group(3), m.group(2).strip()))
        except Exception:
            pass
        if web_eyes.enabled():          # OTHMAN_WEB_EYES=1: Wikipedia / Wikidata (+ Tavily with a key), keywords only
            try:
                fetcher = getattr(self.assistant, "fetcher_factory", PublicFetcher)()
                try:
                    lang = "ar" if language_tools.has_arabic(report) else "en"
                    wf = getattr(self, "web_fetcher", None)
                    if wf is None:
                        from . import site_review as _sr
                        wf = _sr.default_fetch
                    out += web_eyes.sources_for(report.splitlines(), fetcher, lang=lang, web_fetcher=wf)
                finally:
                    fetcher.close()
            except Exception:
                pass
        return out

    def _toolkit_records(self, snippet: str) -> list:
        recs = []
        for s in self._toolkit_sources(snippet + "\n0"):        # the "0" line makes the library search run
            kind = {"memory": "memory", "note": "note"}.get(s.kind, "library")
            recs.append(provenance.Record(kind, s.title, s.text, s.date))
        for m in list(self.history.get(self._cur_cid, []) or [])[:-1]:
            recs.append(provenance.Record("chat", m.get("role", "?"), m.get("content", ""), ""))
        return recs

    def _allowed_names(self) -> set[str]:
        try:
            return friend.titles_to_allowed([b.title for b in (self.library.list() if self.library else [])])
        except Exception:
            return set()

    def _arabic(self, text: str, lang: str) -> str:
        """The final reply to an Arabic-speaking owner MUST be Arabic: translate once if it came out Latin."""
        out = friend.enforce_arabic(getattr(self.assistant, "model", None), text, self._allowed_names(), lang=lang)
        if out is not text:
            log.info("reply was not Arabic (%s); translated", friend.text_lang(text, self._allowed_names()))
        return out

    def _talk(self, text: str, hist, lang: str, lang_hint: str | None) -> str:
        """One mode: a short friendly reply. Calibration (caps, threshold) still runs underneath; the wording is human."""
        if rephrase.is_redo(text):                 # «أعد بالقالب»: re-write the last library answer, no new search
            last = self._last_lib.get(self._cur_cid)
            if last is not None:
                return self._rephrase(last, text)
        if friend.is_meta(text):
            self._sync_pull()
            if friend.asks_abilities(text):              # «شو بتقدر تعمل؟»: only from the switched-on features
                return capabilities.describe(capabilities.detect(self), lang)
            return friend.about_me(self.library, self.notes, getattr(self.assistant, "model", None), lang)
        caps = capabilities.prompt_block(capabilities.detect(self))
        mem_ctx = self._memory_context(text)
        mem_block = mem_ctx.prompt
        items = claimsmod.claim_list(text)
        if items:                              # a LIST of claims: split it and judge every item on its own
            lang = reply_lang(text, hint=lang_hint)
            results = self.assistant.judge_many(items)
            if self.learner is not None:
                for st, th in results:
                    if ((th.get("final") or {}).get("answer") or "idk").lower() == "idk":
                        self.learner.note_idk(st, "confidence below the threshold")
            return claimsmod.format_results(results, lang, total=len(claimsmod.split_items(text)[1]))
        if friend.is_chitchat(text):          # small talk: a greeting is not a claim, so no confidence line
            chat_extra = caps + (f"\n\n{mem_block}" if mem_block else "")
            return friend.strip_conf_line(self.assistant.chat(context_for(hist, text), lang, extra=chat_extra))
        intent = self.assistant.classify(text)
        lang = reply_lang(text, hint=lang_hint or intent.lang)
        if intent.kind == "claim":
            thought = self.assistant.judge(intent.statement)
            final = thought.get("final") or {}
            if self.learner is not None and (final.get("answer") or "idk").lower() == "idk":
                self.learner.note_idk(intent.statement, "confidence below the threshold")   # a gap to learn from
            return friend.friendly_claim(getattr(self.assistant, "model", None), intent.statement, thought, lang)
        if mem_ctx.is_pure_pending_query:
            reply, conf = persistent_memory.format_pending_answer(mem_ctx, lang=lang)
            self.assistant.last_confidence = conf
            return reply
        from . import answer_rules
        routed = self._route_method(text, lang)      # strategy / solution paths / lesson from the last resolution
        if routed is not None:
            return routed
        live_passport_line = ""
        if web_eyes.wants_mizan_stats(text) and (web_eyes.enabled() or getattr(self, "web_fetcher", None) is not None):
            passport_info = web_eyes.fetch_public_passport(fetcher=getattr(self, "web_fetcher", None))
            if passport_info:
                live_passport_line = web_eyes.format_public_passport_block(passport_info, lang=lang)
        book = self._try_book_answer(text, lang, memory_context=mem_block)
        if book is not None:
            if live_passport_line:
                book = f"{live_passport_line}\n\n{book}"
            book, conf = answer_rules.apply_all(text, book, mem_block, lang=lang,
                                                live_source_checked=bool(live_passport_line))
            if conf is not None:
                self.assistant.last_confidence = conf
            return book
        extra = caps + (f"\n\n{mem_block}" if mem_block else "") + "\n\n" + template_for(text)[1]      # the answer's shape follows the kind of request
        if live_passport_line:
            extra = live_passport_line + "\n\n" + extra
        reply = self.assistant.chat(context_for(hist, text), lang, extra=extra)    # clean context unless a follow-up
        if live_passport_line and live_passport_line not in reply:
            reply = f"{live_passport_line}\n\n{reply}"
        reply, conf = answer_rules.apply_all(text, reply, mem_block, lang=lang,
                                             live_source_checked=bool(live_passport_line))   # Allan's live rules 27/12
        if conf is not None:
            self.assistant.last_confidence = conf
        return reply

    def _route_method(self, text: str, lang: str) -> str | None:
        """Allan's methods (27/12/2026): a strategy request gets 3 strategies + one pick, a request for solution
        paths gets 3 different paths, and «درس من آخر حسم» gets the newest proposed lesson (never applied)."""
        from . import answer_rules, resolution_learning as rl
        parts: list[str] = []
        if answer_rules.wants_strategy(text) and self.strategist is not None:
            from .strategy import StrategyError, format_plan
            try:
                mem = self._memory_context(text).prompt
                parts.append(format_plan(self.strategist.build(text, memory=mem)))
            except StrategyError as e:
                parts.append(f"ما قدرت أبني الخطة هلّق: {e}")
        elif answer_rules.wants_paths(text):
            from .explore import format_solutions, solution_paths
            res = solution_paths(getattr(self.assistant, "model", None), text, library=self.library,
                                 notes=self.notes, lang=lang)
            parts.append(format_solutions(res))
        if answer_rules.wants_lesson(text):
            folder = rl.default_folder(memory_dir=self.memory_dir)
            parts.append(rl.format_latest_lesson(rl.latest_lesson(folder)))
        return "\n\n".join(parts) if parts else None

    def _command(self, cid: int, cmd: str, args: list[str], lang: str) -> None:
        t = TEXT[lang]
        if cmd == "/start":
            self.api.send_message(cid, t["welcome"], reply_markup=MAIN_KEYBOARD)
        elif cmd == "/help":
            self.api.send_message(cid, t["help"], reply_markup=MAIN_KEYBOARD)
        elif cmd == "/commands":                       # the old full list, for the curious
            self.api.send_message(cid, t["help_full"])
        elif cmd in ("/mizan_news", "/اخبار_ميزان"):    # read-only public news from qants.fyi; no token, no sending
            self.api.send_typing(cid)
            from . import mizan_news
            self.api.send_message(cid, mizan_news.news_text(lang))
        elif cmd in ("/abilities", "/قدراتي", "/capabilities"):
            self.api.send_message(cid, capabilities.describe(capabilities.detect(self), lang))
        elif cmd in ("/cmd", "/أمر"):
            self._cmd(cid, " ".join(args), lang)
        elif cmd in ("/learning", "/تعلم", "/التعلم"):
            self.api.send_message(cid, self._learning_cmd(args, lang))
        elif cmd in ("/correct", "/صحح", "/تصحيح"):
            self.api.send_message(cid, self._correct(cid, " ".join(args)))
        elif cmd in ("/radar", "/رادار"):               # read-only: the saved top 5, no fetch, no model call
            self.api.send_message(cid, self.radar.top_text() if self.radar is not None else
                                  "رادار الذكاء الاصطناعي مش مفعّل على هالجهاز.")
        elif cmd in ("/gaps", "/فجوات"):
            self.api.send_message(cid, self._gaps_text())
        elif cmd in ("/journal", "/يوميات"):
            self.api.send_message(cid, self._journal_text())
        elif cmd in ("/reflect_now", "/تأمل_الآن"):
            self.api.send_message(cid, self._reflect_now())
        elif cmd in ("/plan", "/خطة"):
            self.api.send_message(cid, self._plan_cmd(" ".join(args)))
        elif cmd in ("/stop", "/وقف"):
            self.api.send_message(cid, self._stop_all(lang))
        elif cmd in ("/resume", "/كمل"):
            self.api.send_message(cid, self._resume(lang))
        elif cmd in ("/tools", "/الأدوات", "/ادوات"):
            self._tools_panel(cid, lang)
        elif cmd == "/reset":
            self.history.pop(cid, None)
            self.api.send_message(cid, t["reset"])
        elif cmd in ("/exam", "/فحص", "/فحص_ميزان"):
            self._exam(cid, args, lang)
        elif cmd in ("/status", "/حالة", "/الحالة"):
            self.api.send_message(cid, self._status_text(lang))
        elif cmd == "/pool":
            self.api.send_typing(cid)
            detail = int(args[0]) if args and args[0].isdigit() else None
            try:
                rec = self.assistant.pool()
            except Exception as e:
                log.warning("pool failed: %s", type(e).__name__)
                self.api.send_message(cid, t["pool_fail"].format(why=type(e).__name__))
                return
            self.api.send_message(cid, format_pool(lang, rec, self.assistant.threshold, detail))
        elif cmd == "/passport":
            try:
                text = format_passport(lang, self.assistant.passport())
            except Exception as e:
                log.warning("passport failed: %s", type(e).__name__)
                text = t["passport_fail"] + f"\n{PASSPORT_URL}"
            self.api.send_message(cid, text)
        elif cmd == "/memory":                       # facts about the owner: list, or search with words after it
            self.api.send_message(cid, self._facts_text(" ".join(args).strip(), lang))
        elif cmd in ("/calibration", "/معايرة"):         # the scored yes/no memory (what /memory showed before)
            self.api.send_message(cid, format_memory(lang, *self.assistant.memory_stats()))
        elif cmd in ("/remember", "/تذكر", "/احفظ"):
            self.api.send_message(cid, self._remember_fact(" ".join(args).strip(), lang))
        elif cmd == "/books":
            self.api.send_message(cid, self._format_books(lang))
        elif cmd in ("/forget", "/انسى"):
            self.api.send_message(cid, self._forget_fact(args[0] if args else "", lang))
        elif cmd == "/book_delete":
            if not args:
                self.api.send_message(cid, t["book_need_id"])
                return
            self.api.send_message(cid, self._delete_book(args[0], lang))
        elif cmd == "/book":
            q = " ".join(args).strip()
            if not q:
                self.api.send_message(cid, t["book_need_q"])
                return
            self.api.send_typing(cid)
            self.api.send_message(cid, self._ask_book(q, lang))
        elif cmd in ("/analyze", "/analyse"):
            q = " ".join(args).strip()
            if not q:                                    # a bare /analyze (e.g. from the menu): ask, then take the next message
                self.pending[cid] = ("analyze", self.clock())
                self.api.send_message(cid, (ui.FOLLOW_UP if lang == "ar" else ui.FOLLOW_UP_EN)["analyze"])
                return
            lang = self.lang_pref[cid] = detect_lang(q)
            self.api.send_typing(cid)
            reply = self._analyze(q, lang)
            self.api.send_message(cid, reply)
            if self.voice_on.get(cid):
                self._speak_reply(cid, reply, lang)
        elif cmd == "/inspire":
            n, q = parse_inspire_args(args)
            if not q:
                self.pending[cid] = ("inspire", self.clock())
                self.api.send_message(cid, (ui.FOLLOW_UP if lang == "ar" else ui.FOLLOW_UP_EN)["inspire"])
                return
            lang = self.lang_pref[cid] = detect_lang(q)
            if self.tasks is not None:          # inspiration defaults to the تأمل mode
                self._queue_thinking(cid, "reflect", q, lang)
                return
            self.api.send_typing(cid)
            reply = self._inspire(q, lang, n=n)
            self.api.send_message(cid, reply)
            if self.voice_on.get(cid):
                self._speak_reply(cid, reply, lang)
            return
        elif cmd == "/voice_name":
            if args:
                self.api.send_message(cid, self._set_voice_name(cid, args, lang))
            else:
                self._voice_samples(cid, lang)
        elif cmd in ("/think", "/reflect", "/تأمل", "/تامل"):
            q = " ".join(args).strip()
            mode = "deep" if cmd == "/think" else "reflect"
            if not q:
                tool = "think" if mode == "deep" else "reflect"
                self.pending[cid] = (tool, self.clock())
                self.api.send_message(cid, (ui.FOLLOW_UP if lang == "ar" else ui.FOLLOW_UP_EN)[tool])
                return
            if self.tasks is None:
                self.api.send_message(cid, taskmod.T[lang]["none"])
                return
            self._queue_thinking(cid, mode, q, reply_lang(q, hint=lang))
        elif cmd == "/details":
            self.api.send_message(cid, self._details(args, lang))
        elif cmd == "/task":
            body = " ".join(args).strip()
            if not body:
                self.api.send_message(cid, taskmod.T[lang]["need"])
                return
            self._create_task(cid, body, reply_lang(body, hint=lang))
        elif cmd == "/tasks":
            if self.tasks is None:
                self.api.send_message(cid, taskmod.T[lang]["none"])
                return
            self._sync_pull()
            listed = self.tasks.list(limit=15)
            active = [x for x in listed if x.status in ("queued", "running", "waiting_on_owner")][:5]
            self.api.send_message(cid, taskmod.format_task_list(listed, lang),
                                  reply_markup=ui.inline([[(f"ألغِ #{x.id} ✖️", f"c|{x.id}")] for x in active]) if active else None)
        elif cmd == "/task_status":
            t = self.tasks.get(args[0]) if (self.tasks is not None and args) else None
            if t is None:
                self.api.send_message(cid, taskmod.T[lang]["unknown"])
                return
            self.api.send_message(cid, taskmod.format_task_status(t, lang))
        elif cmd == "/task_cancel":
            if self.tasks is None or not args:
                self.api.send_message(cid, taskmod.T[lang]["unknown"])
                return
            self._cancel_task(cid, args[0], lang)
        elif cmd == "/remind":
            body = " ".join(args).strip()
            if body:
                self._pending_input(cid, "remind", body, lang, None)
            else:
                self._button(cid, "remind", lang)
        elif cmd == "/voice":
            arg = parse_voice_args(args)
            if arg is None and not args:
                on = self.voice_on.get(cid, False)
                self.api.send_message(cid, t["voice_status_on"] if on else t["voice_status_off"])
                return
            if arg == "on":
                self.voice_on[cid] = True
                self.api.send_message(cid, t["voice_on"])
            elif arg == "off":
                self.voice_on[cid] = False
                self.api.send_message(cid, t["voice_off"])
            else:
                self.api.send_message(cid, t["voice_status_off"] if not self.voice_on.get(cid) else t["voice_status_on"])
        else:
            self.api.send_message(cid, t["help"])

    # ---- the loop

    BOOK_ERR = {"too_large": "book_too_big", "unsupported_type": "book_unsupported", "scanned_pdf": "book_scanned",
                "empty": "book_empty", "undecodable": "book_empty", "duplicate": "book_dup", "library_full": "book_full",
                "unknown_book": "book_need_id", "bad_pdf": "book_bad", "bad_epub": "book_bad"}

    def _format_books(self, lang: str) -> str:
        t = TEXT[lang]
        self._sync_pull()
        if self.library is None:
            return t["book_none"]
        books = self.library.list()
        n_facts = self.notes.count() if self.notes is not None else 0
        if not books:
            if n_facts:
                return (f"ما في كتب، بس عندي {n_facts} معلومة محفوظة من كلود." if lang == "ar"
                        else f"No books, but I have {n_facts} remembered facts from Claude.")
            return t["book_none"]
        unit = "مقطع" if lang == "ar" else "passages"
        lines = [t["book_list"].format(n=len(books)), ""]
        for b in books:
            lines.append(f"• {b.title} (`{b.id}`) — {b.kind}, {b.chunks} {unit}")
        if n_facts:
            lines.append(f"• معلومات محفوظة من كلود: {n_facts}" if lang == "ar" else f"• Remembered facts from Claude: {n_facts}")
        hint = "اسألني سؤال عادي، أو /book السؤال." if lang == "ar" else "Ask a question, or /book QUESTION."
        return "\n".join(lines) + "\n\n" + hint

    def _delete_book(self, book_id: str, lang: str) -> str:
        t = TEXT[lang]
        if self.library is None:
            return t["book_none"]
        try:
            meta = self.library.delete(book_id)
        except BookError as e:
            key = self.BOOK_ERR.get(str(e), "book_need_id")
            msg = t[key]
            return msg.format(id=book_id, why=str(e), title="") if "{" in msg else msg
        self._sync_call("source_del", meta.id)
        return t["book_deleted"].format(title=meta.title, id=meta.id)

    # sync (optional; imported lazily because notes/sync import this module)
    def _sync_pull(self) -> None:
        if self.sync is not None:
            from .sync import safe_pull
            safe_pull(self.sync)

    def _sync_call(self, method: str, *args) -> None:
        if self.sync is not None:
            from .sync import safe_call
            safe_call(self.sync, method, *args)

    def _knowledge_hits(self, question: str, *, min_note_overlap: int = 2) -> list:
        from .retrieve import search_knowledge
        return search_knowledge(question, library=self.library, notes=self.notes,
                                model=getattr(self.assistant, "model", None),
                                min_note_overlap=min_note_overlap)

    def _note_hits(self, question: str, *, min_overlap: int) -> list:
        # kept for tests that call it directly; goes through the same cross-lingual search
        return [h for h in self._knowledge_hits(question, min_note_overlap=min_overlap)
                if str(h.book_id).startswith("note:")]

    def _memory_context(self, question: str) -> persistent_memory.MemoryContext:
        return persistent_memory.build_memory_context(question, memory_dir=self.memory_dir)

    def _try_book_answer(self, question: str, lang: str, *, memory_context: str | None = None) -> str | None:
        """A short friendly answer from the library, or None (then he answers from general knowledge and says so)."""
        self._library_missed = False
        if persistent_memory.is_pure_pending_approval_query(question) and persistent_memory.memory_root(memory_dir=self.memory_dir).is_dir():
            return None
        self._sync_pull()
        hits = self._knowledge_hits(question, min_note_overlap=2)
        if not hits:
            return None
        # a named paper or a linked fact is enough; a weak lexical match on unrelated text is not
        if not (hits and hits[0].score >= 2.0):
            return None
        titles = {b.id: b.title for b in (self.library.list() if self.library else [])}
        for h in hits:
            if str(h.book_id).startswith("note:"):
                titles[h.book_id] = h.title
        lang = reply_lang(question, hint=lang)
        mem_ctx = self._memory_context(question).prompt if memory_context is None else memory_context
        result = grounded_answer(self.assistant.model, question, hits,
                                 threshold=self.assistant.threshold, cap=self.assistant.cfg.risky_cap, lang=lang,
                                 memory_context=mem_ctx, calibrate_alpha=calibration.MIZAN_ALPHA)
        out = friend.friendly_book_answer(result, titles, lang, getattr(self.assistant, "model", None),
                                          kind=template_for(question)[0])
        self._library_missed = out is None
        if not result.idk:
            self._last_lib.put(self._cur_cid, question, result.hits or hits, lang, result.answer)
        return out

    def _ask_book(self, question: str, lang: str) -> str:
        t = TEXT[lang]
        self._sync_pull()
        hits = self._knowledge_hits(question, min_note_overlap=1)
        if not hits:
            return t["book_none"]
        return self._answer_from_hits(question, hits, lang)

    def _analyze(self, topic: str, lang: str) -> str:
        self._sync_pull()
        result = run_analysis(self.assistant.model, topic, library=self.library, notes=self.notes,
                              fetcher_factory=self.assistant.fetcher_factory,
                              threshold=self.assistant.threshold, cap=self.assistant.cfg.risky_cap, lang=lang)
        return self._arabic(format_analysis(result), lang)

    def _inspire(self, topic: str, lang: str, n: int = 5) -> str:
        self._sync_pull()
        result = run_inspiration(self.assistant.model, topic, n=n, library=self.library, notes=self.notes, lang=lang)
        return self._arabic(format_inspiration(result), lang)


    def _answer_from_hits(self, question: str, hits, lang: str) -> str:
        titles = {b.id: b.title for b in (self.library.list() if self.library else [])}
        for h in hits:
            if str(h.book_id).startswith("note:"):
                titles[h.book_id] = h.title
        lang = reply_lang(question, hint=lang)
        mem_ctx = self._memory_context(question).prompt
        result = grounded_answer(self.assistant.model, question, hits,
                                 threshold=self.assistant.threshold, cap=self.assistant.cfg.risky_cap, lang=lang,
                                 memory_context=mem_ctx, calibrate_alpha=calibration.MIZAN_ALPHA)
        if not result.idk:
            self._last_lib.put(self._cur_cid, question, result.hits or hits, lang, result.answer)
        return format_book_answer(lang, result, titles)

    def _rephrase(self, last, request: str) -> str:
        """Re-write the last library answer from the same excerpts (no search), with its confidence and sources."""
        titles = {b.id: b.title for b in (self.library.list() if self.library else [])}
        for h in last.hits:
            if str(h.book_id).startswith("note:"):
                titles[h.book_id] = h.title
        result = rephrase.rephrase(self.assistant.model, last, request,
                                   threshold=self.assistant.threshold, cap=self.assistant.cfg.risky_cap)
        if not result.idk:
            self._last_lib.put(self._cur_cid, last.question, last.hits, last.lang, result.answer)
        return format_book_answer(last.lang, result, titles)

    def _handle_voice(self, cid: int, msg: dict, lang: str) -> None:
        t = TEXT[lang]
        media = msg.get("voice") or msg.get("audio") or {}
        if not media.get("file_id"):
            self.api.send_message(cid, t["voice_fail"])
            return
        duration = int(media.get("duration") or 0)
        size = int(media.get("file_size") or 0)
        if duration > MAX_AUDIO_SECONDS or size > 20 * 1024 * 1024:
            self.api.send_message(cid, t["voice_too_long"])
            return
        key = os.environ.get("GROQ_API_KEY") or ""
        if not key:
            self.api.send_message(cid, t["voice_fail"])
            return
        self.api.send_recording(cid)
        try:
            info = self.api.get_file(media["file_id"])
            path = info.get("file_path") or ""
            if not path:
                raise TelegramError("getFile", None, "no path")
            with tempfile.TemporaryDirectory() as td:
                src = Path(td) / "in.ogg"
                self.api.download_file(path, src, max_bytes=20 * 1024 * 1024)
                text, heard_lang = transcribe(src, api_key=key, language=os.environ.get("OTHMAN_VOICE_LANG", "ar") or None)
        except VoiceError as e:
            key_err = str(e)
            if key_err == "too_long":
                self.api.send_message(cid, t["voice_too_long"])
            elif key_err in {"empty", "empty_transcript"}:
                self.api.send_message(cid, t["voice_empty"])
            else:
                log.warning("transcribe failed: %s", key_err)
                self.api.send_message(cid, t["voice_fail"])
            return
        except TelegramError:
            log.warning("voice download failed")
            self.api.send_message(cid, t["voice_fail"])
            return
        # the transcript is handled exactly like a typed message, then we also speak the reply
        spoken = spoken_command(text) or text
        cmd = spoken.split()[0].split("@")[0].lower() if spoken.startswith("/") else None
        # echo what we heard, briefly, so the owner can correct it
        heard = TEXT[lang]["voice_listen"]
        lang = reply_lang(text, hint=heard_lang)
        self.lang_pref[cid] = lang
        self._reply_and_speak(cid, spoken, cmd, lang, heard_prefix=f"«{text}»\n\n", lang_hint=heard_lang)

    def _reply_and_speak(self, cid: int, text: str, cmd: str | None, lang: str, *, heard_prefix: str = "",
                          lang_hint: str | None = None) -> None:
        """Handle a transcript like a typed message, always send the text, and always attach a voice note."""
        sent: list[str] = []
        orig = self.api.send_message

        def _capture(chat_id, body, *a, **k):
            sent.append(body)
            return orig(chat_id, (heard_prefix if len(sent) == 1 else "") + body, *a, **k)

        was = self.voice_on.get(cid, False)
        self.api.send_message = _capture  # type: ignore[method-assign]
        self.voice_on[cid] = False        # the typed path must not also speak; we speak once below
        self._voice_turn = True
        try:
            if cmd:
                self._command(cid, cmd, text.split()[1:], lang)
            else:
                self._owner_message(cid, text, None, {"text": text}, lang_hint=lang_hint or lang)
        finally:
            self.api.send_message = orig  # type: ignore[method-assign]
            self.voice_on[cid] = was
            self._voice_turn = False
        if sent:
            self._speak_reply(cid, sent[-1], self.lang_pref.get(cid, lang))

    # ---------------------------------------------------------------- stage 2: commands, /stop, /resume
    _CMD_REASON_AR = {"empty command": "ما كتبت أمر.", "command too long": "الأمر طويل كتير.",
                      "could not read the command (quotes)": "ما فهمت الأمر، في مشكلة بعلامات التنصيص.",
                      "the command contains a secret": "الأمر فيه شي شكله سر، فما بشغّله."}

    def _cmd_reason(self, reason: str) -> str:
        if reason.startswith("shell operators"):
            return "ممنوع رموز الشِل (| > < & ; $). بشغّل أمر واحد بس، بدون شِل."
        if reason.startswith("path outside the work folder"):
            return "هاد المسار برّا مجلد العمل، وما بلمس إشي براته أبداً: " + reason.split(": ", 1)[-1]
        if reason.startswith("program outside the work folder"):
            return "هاد البرنامج برّا مجلد العمل، فما بشغّله أبداً: " + reason.split(": ", 1)[-1]
        if reason.startswith("not on the allowed list"):
            extra = ("\nوبموافقتك: mkdir و cp و mv و rm جوا مجلد العمل، و git add و commit و checkout و switch "
                     "و branch و restore و stash، و python لسكربت جوا مجلد العمل."
                     if self.commands is not None and self.commands.approvals_on() else "")
            return ("هاد البرنامج مش بالقائمة المسموحة، فما بشغّله ولا حتى بموافقتك. المسموح هلأ: أوامر القراءة "
                    "(ls، cat، head، tail، wc، grep، tree)، و git للقراءة، و pip list و pip show." + extra +
                    "\nأي إضافة بتصير بتعديل كود بتوافق عليه، مش من هون.")
        if reason.startswith("package installers"):
            return "تثبيت الحزم ممنوع نهائياً (pip install و npm و uv وغيرهم)."
        if reason.startswith("never allowed, even with approval: git") or "submodules, signing" in reason:
            return ("هاد ممنوع ولا حتى بموافقتك: git push و fetch و pull و clone و remote و config وكل إشي بيوصل "
                    "للنت أو بيغيّر الإعدادات.")
        if reason.startswith("never allowed, even with approval: changing the work folder"):
            return "ممنوع ولا حتى بموافقتك: ما بحذف ولا بنقل مجلد العمل نفسه."
        if reason.startswith(("never allowed, even with approval: python options",
                              "never allowed, even with approval: python runs only")):
            return "python بيشغّل بس سكربت .py موجود جوا مجلد العمل، بدون -c أو -m أو أي خيار قبل السكربت."
        if reason.startswith("never allowed"):
            return ("هاد ممنوع ولا حتى بموافقتك: المفسّرات والشِل والسكربتات (زي powershell و cmd و bash و .bat) "
                    "وأوامر git -c و config، لأنه ما في صندوق معزول هون وبيقدروا يوصلوا لأي مكان بالجهاز.")
        if reason.startswith("wildcards"):
            return "ممنوع * و ? بالأوامر اللي بتغيّر ملفات. اكتب اسم كل ملف لحاله."
        if reason.startswith("git commit needs -m"):
            return "git commit بدّه رسالة: اكتب -m \"الرسالة\"."
        if reason.startswith("no such script"):
            return "ما في سكربت بهالاسم جوا مجلد العمل: " + reason.split(": ", 1)[-1]
        return self._CMD_REASON_AR.get(reason, reason)

    def _cmd(self, cid: int, text: str, lang: str) -> None:
        if self.commands is None:
            self.api.send_message(cid, "تشغيل الأوامر مطفي. بيشتغل بس لما تحط OTHMAN_COMMANDS=1 بملف settings.json.")
            return
        if not text.strip():
            self.api.send_message(cid, "اكتب الأمر بعد /cmd، مثلاً: /cmd dir")
            return

        def work():
            try:
                p, pend, res = self.commands.request(text, requested_by="owner_telegram")
                if p.kind == "refused":
                    self.api.send_message(cid, "🚫 ما رح أشغّله: " + self._cmd_reason(p.reason))
                elif res is not None:
                    self.api.send_message(cid, self._cmd_result_text(p.text, res))
                else:
                    self._ask_approval(cid, pend)
            except Exception as e:
                log.warning("command failed: %s", type(e).__name__)
                self.api.send_message(cid, "صار خلل وأنا بشغّل الأمر.")
        threading.Thread(target=work, name="othman-cmd", daemon=True).start()

    def _ask_approval(self, cid: int, pend) -> None:
        """The «وافق / ارفض» message: the exact argv and folder; the buttons carry a one-time nonce."""
        origin = "" if pend.requested_by == "owner_telegram" else \
            "هاد الأمر مش منك: اقترحه النموذج أو إجا من نص قرأته. ما بيتنفّذ إلا إذا وافقت.\n"
        self.api.send_message(
            cid, origin + "هاد الأمر بيغيّر إشي، فبدي موافقتك.\n"
                 f"الأمر: {pend.text}\n"
                 f"بالضبط (argv): {json.dumps(pend.argv, ensure_ascii=False)}\n"
                 f"المجلد: {self.commands.work}\n"
                 f"الموافقة صالحة {int(cmdmod.APPROVAL_TTL // 60)} دقايق، ولمرة وحدة.",
            reply_markup=ui.inline([[("✅ وافق", f"a|{pend.id}"), ("❌ ارفض", f"r|{pend.id}")]]))

    def propose_command(self, text: str, *, origin: str) -> str:
        """A command the model proposed or that came from read text: never runs by itself. It goes to the OWNER
        only (the paired owner id), with the same buttons. Returns the decision kind."""
        owner = self.owners.load()
        if self.commands is None or owner is None:
            return "off"
        p, pend, _ = self.commands.request(text, requested_by=origin)
        if pend is not None:
            self._ask_approval(owner["user_id"], pend)
            return "waiting"
        return p.kind

    def _cmd_decision(self, cid: int, pid: str, approve: bool, lang: str) -> None:
        if self.commands is None:
            return

        def work():
            pend, res, status = self.commands.decide(pid, approve=approve, by="owner_telegram_click", owner_clicked=True)
            if status == "unknown":
                self.api.send_message(cid, "هاد الطلب مش موجود أو انحسم قبل.")
            elif status == "expired":
                self.api.send_message(cid, f"انتهت صلاحية الموافقة ({int(cmdmod.APPROVAL_TTL // 60)} دقايق). "
                                           "ابعت الأمر من جديد إذا لسا بدك إياه.")
            elif status == "changed":
                self.api.send_message(cid, "ما شغّلته: الأمر أو السكربت تغيّر بعد ما طلبت موافقتك. ابعته من جديد.")
            elif status == "denied":
                self.api.send_message(cid, "ما شغّلته: الموافقة ما إجت منك.")
            elif status == "rejected":
                self.api.send_message(cid, f"تمام، ما شغّلته: {pend.text}")
            elif res is not None:
                self.api.send_message(cid, self._cmd_result_text(pend.text, res))
        threading.Thread(target=work, name="othman-cmd", daemon=True).start()

    def _cmd_result_text(self, text: str, res) -> str:
        head = (f"✅ خلص: {text}" if res.ok else f"❌ ما نجح (رمز {res.exit_code}): {text}")
        if res.timed_out:
            head += "\nانتهى الوقت المسموح للأمر فوقّفته."
        if res.killed:
            head += "\nانوقف بأمر /stop."
        body = res.output.strip() or "(ما في مخرجات)"
        tail = "\nالمخرجات أطول من هيك، بعتلك أول جزء منها بس." if res.truncated else ""
        return f"{head}\n\n{body}{tail}"

    def _stop_all(self, lang: str) -> str:
        """/stop: every background worker and every running command stops now; nothing new starts until /resume."""
        worker = getattr(self, "worker", None)
        stopped = worker.stop_all() if worker is not None else []
        killed = self.commands.kill_all() if self.commands is not None else []
        if not stopped and not killed:
            return ("ما كان في إشي شغّال. وقّفت العمّال عن أي مهمة جديدة لحد ما تكتب /resume."
                    if worker is not None else "ما في عمّال شغّالين هون.")
        lines = ["وقّفت هلأ:"]
        lines += [f"المهمة #{t.id}: {wording.shorten(t.request, 60)}" for t in stopped]
        if killed:
            lines.append(f"{len(killed)} أمر كان شغّال، وقّفته.")
        lines.append("ما رح تبلّش أي مهمة جديدة لحد ما تكتب /resume.")
        return "\n".join(lines)

    # ---------------------------------------------------------------- self-learning
    def _learning_cmd(self, args: list, lang: str) -> str:
        if self.learner is None:
            return "التعلّم الذاتي مش مفعّل هون (بدّه الأكاديمية والصندوق المعزول على الجهاز)."
        a = (args[0].lower() if args else "status")
        if a in ("off", "وقف", "اطفي"):
            self.learner.switch.set(False)
            return ("وقّفت التعلّم الذاتي فوراً، ومعه رادار الذكاء الاصطناعي.\n"
                    "ما رح أتعلّم ولا أتدرّب على إشي لحد ما تكتب /learning on.")
        if a in ("on", "شغل", "شغّل"):
            self.learner.switch.set(True)
            return (f"شغّلت التعلّم الذاتي: بالكتير {self.learner.daily_gaps} فجوات و{self.learner.daily_calls} طلب "
                    "للنموذج باليوم، ومن مكتبتك وملاحظاتك بس. /learning off بيوقفه فوراً.")
        if a in ("report", "تقرير"):
            return self.learner.report()
        if a in ("approve", "وافق", "revoke", "الغي"):
            from . import skills as sk
            if len(args) < 2:
                return "اكتب اسم المهارة، مثلاً: /learning approve learned-gap-3"
            try:
                s = (sk.approve if a in ("approve", "وافق") else sk.revoke)(self.learner.skills, args[1])
            except sk.SkillError as e:
                return f"ما زبطت: {e}"
            return (f"تمام، وافقت على «{s.name}»: صار مسموح أستعملها بأجوبتي (على هالكود بالزبط)." if a in ("approve", "وافق")
                    else f"شلت موافقتك عن «{s.name}»: ما رح أستعملها بأجوبتي.")
        if a in ("skills", "مهارات"):
            from . import skills as sk
            mine = [s for s in self.learner.skills.list() if sk.is_self_learned(s)][-12:]
            if not mine:
                return "لسا ما في مهارات تعلّمتها لحالي."
            lines = ["مهارات تعلّمتها لحالي:"]
            for s in mine:
                ok = "✅ موافَق عليها" if sk.owner_approved(s) and s.status == sk.TESTED else (
                    "⏳ بتستنى موافقتك" if s.status == sk.TESTED else sk.status_label(s.status))
                lines.append(f"{s.id}: {ok}")
            return "\n".join(lines)
        on = self.learner.switch.on()
        open_ = len(self.learner.gaps.list(status="open"))
        return (f"التعلّم الذاتي: {'شغّال' if on else 'طافي'}.\nفجوات مفتوحة: {open_}.\n"
                f"اليوم: {self.learner.gaps.count('gaps')} من {self.learner.daily_gaps} فجوات، "
                f"{self.learner.gaps.count('calls')} من {self.learner.daily_calls} طلب للنموذج.")

    def _journal_text(self) -> str:
        if self.reflector is None:
            return "يوميات التأمل مش مفعّلة هون."
        from .journal import format_entry
        items = self.reflector.store.list(limit=1)
        return format_entry(items[0]) if items else "لسا ما كتبت ولا تأمل. اكتب /reflect_now لأتأمل هلأ."

    def _reflect_now(self) -> str:
        if self.reflector is None:
            return "يوميات التأمل مش مفعّلة هون."
        from .journal import format_entry
        r = self.reflector.reflect("manual")
        if r.get("did") == "daily_limit":
            return "خلص حد التأمل لليوم (3 مرات). بكرا بتأمل من جديد."
        return format_entry(r["entry"])

    def _plan_cmd(self, goal: str) -> str:
        if self.strategist is None:
            return "بناء الخطط مش مفعّل هون."
        if not goal.strip():
            items = self.strategist.store.list(limit=5)
            if not items:
                return "اكتب الهدف بعد /plan، مثلاً: /plan أطلق قناة يوتيوب عن بناء الوكلاء خلال 3 شهور"
            return "آخر خططك:\n" + "\n".join(f"{p['id']}: {p['title']} (نسخة {p['version']})" for p in items)
        from .strategy import StrategyError, format_plan
        from .notes import NoteError
        try:
            return format_plan(self.strategist.build(goal))
        except (StrategyError, NoteError) as e:
            return f"ما قدرت أبني الخطة: {e}"
        except Exception as e:
            log.warning("plan failed (%s)", type(e).__name__)
            return "ما قدرت أبني الخطة هلأ (النموذج مشغول). جرّب كمان شوي."

    def _correct(self, cid: int, text: str) -> str:
        if self.learner is None:
            return "التعلّم الذاتي مش مفعّل هون."
        if not text.strip():
            return "اكتب التصحيح بعد /correct، مثلاً: /correct الجواب الصح إنه..."
        hist = list(self.history.get(cid) or [])
        last = next((m["content"] for m in reversed(hist) if m.get("role") == "assistant"), "")
        g = self.learner.note_correction(last, text)
        return "شكراً، سجّلت تصحيحك وبتعلّم منه" + (f" (فجوة #{g.id})." if g else ".")

    def _gaps_text(self) -> str:
        if self.learner is None:
            return "التعلّم الذاتي مش مفعّل هون."
        names = {"open": "مفتوحة", "learned": "اتعلّمتها ومستنية تدريب", "needs_task": "بدها مهمة تدريب بالبنك",
                 "no_source": "ما في مصدر عندي", "tested": "مختبرة", "waiting": "فشلت، بعيد بكرا", "failed": "فشلت"}
        src = {"idk": "ما بعرف", "academy": "الأكاديمية", "correction": "تصحيحك", "mizan": "ميزان",
               "radar": "الرادار"}
        items = self.learner.gaps.list(limit=500)[-12:]
        if not items:
            return "ما في فجوات مسجّلة لسا."
        lines = ["آخر الفجوات:"]
        for g in items:
            lines.append(f"#{g.id} {src.get(g.source, g.source)}: {wording.shorten(g.text, 70)}")
            lines.append(f"الحالة: {names.get(g.status, g.status)}")
        return "\n".join(lines)

    def _resume(self, lang: str) -> str:
        worker = getattr(self, "worker", None)
        if worker is None:
            return "ما في عمّال هون."
        worker.resume()
        return "تمام، العمّال رجعوا يشتغلوا على المهام اللي بالدور."

    def _voice_prefs_path(self) -> Path:
        return Path(self.offsets.path).parent / "voice_prefs.json"

    def _load_voice_prefs(self) -> dict:
        try:
            data = json.loads(self._voice_prefs_path().read_text(encoding="utf-8"))
            return {int(k): v for k, v in data.items() if v in LEVANTINE_VOICES.values()}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    def _save_voice_pref(self, cid: int, full: str) -> None:
        try:
            p = self._voice_prefs_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            data = {str(k): v for k, v in self.voice_name.items()}
            data[str(cid)] = full
            p.write_text(json.dumps(data), encoding="utf-8")
        except OSError as e:
            log.warning("voice choice not saved: %s", type(e).__name__)

    def _voice_samples(self, cid: int, lang: str) -> None:
        """/voice_name: a short sample of every Levantine voice, then one button per voice to choose."""
        from .voice import VOICE_NAMES_AR, VOICE_SAMPLE_AR
        self.api.send_message(cid, "هاي عيّنة قصيرة من كل صوت شامي. اسمعهم واختار من الأزرار تحت.")
        failed = 0
        for key, full in LEVANTINE_VOICES.items():
            name = VOICE_NAMES_AR.get(key, key)
            try:
                self.api.send_recording(cid)
                with tempfile.TemporaryDirectory(prefix="othman-vs-") as d:
                    dest = Path(d) / f"{key}.ogg"
                    synthesize(VOICE_SAMPLE_AR.format(name=name), dest, lang="ar", voice=full)
                    self.api.send_voice(cid, dest, caption=f"{name} ({key})")
            except Exception as e:                       # no network / no ffmpeg: still offer the buttons
                log.info("voice sample %s failed (%s)", key, type(e).__name__)
                failed += 1
        cur = pick_voice("ar", self.voice_name.get(cid))
        rows, row = [], []
        for key, full in LEVANTINE_VOICES.items():
            row.append((("✓ " if full == cur else "") + VOICE_NAMES_AR.get(key, key), f"n|{key}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        cur_key = next((k for k, v in LEVANTINE_VOICES.items() if v == cur), "")
        note = ("ما قدرت أعمل العيّنات هلأ لأن خدمة الصوت مش متاحة، بس بتقدر تختار من الأزرار.\n"
                if failed == len(LEVANTINE_VOICES) else "")
        self.api.send_message(cid, f"{note}صوتي الحالي: {VOICE_NAMES_AR.get(cur_key, cur)}. اختار صوت:",
                              reply_markup=ui.inline(rows))

    def _choose_voice(self, cid: int, key: str, lang: str) -> None:
        from .voice import VOICE_NAMES_AR
        full = resolve_voice_name(key)
        if full is None:
            self.api.send_message(cid, "ما بعرف هالصوت.")
            return
        self.voice_name[cid] = full
        self._save_voice_pref(cid, full)
        self.api.send_message(cid, f"تمام، صوتي صار {VOICE_NAMES_AR.get(key, key)}، ورح أضل عليه حتى بعد ما أرجع أشتغل.")

    def _set_voice_name(self, cid: int, args: list[str], lang: str) -> str:
        names = ", ".join(LEVANTINE_VOICES)
        cur = pick_voice("ar", self.voice_name.get(cid))
        if not args:
            return (f"صوتي الحالي: {cur}\nالأصوات: {names}\nمثال: /voice_name laith" if lang == "ar"
                    else f"Current Arabic voice: {cur}\nVoices: {names}\nExample: /voice_name laith")
        full = resolve_voice_name(args[0])
        if full is None:
            return (f"ما بعرف هالصوت. الأصوات: {names}" if lang == "ar" else f"Unknown voice. Voices: {names}")
        self.voice_name[cid] = full
        self._save_voice_pref(cid, full)
        return (f"تمام، صوتي صار {full}." if lang == "ar" else f"Okay, my Arabic voice is now {full}.")

    def _speak_reply(self, cid: int, reply: str, lang: str) -> None:
        # Arabic question -> Arabic voice and a short colloquial spoken version, never English TTS
        spoken = spoken_version(getattr(self.assistant, "model", None), reply, lang)
        if not spoken:
            return
        try:
            self.api.send_recording(cid)
            with tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "reply.ogg"
                synthesize(spoken, dest, lang=lang, voice=pick_voice(lang, self.voice_name.get(cid)))
                self.api.send_voice(cid, dest)
        except VoiceError as e:
            log.warning("speak failed: %s", e)
            try:
                self.api.send_message(cid, TEXT[lang]["voice_say_fail"])
            except TelegramError:
                pass
        except TelegramError as e:
            log.warning("sendVoice failed: %s", type(e).__name__)
            try:
                self.api.send_message(cid, TEXT[lang]["voice_say_fail"])
            except TelegramError:
                pass

    def _ingest_document(self, cid: int, msg: dict, lang: str) -> None:
        t = TEXT[lang]
        doc = msg.get("document") or {}
        if not doc.get("file_id"):
            self.api.send_message(cid, t["non_text"])
            return
        size = int(doc.get("file_size") or 0)
        name = doc.get("file_name") or "book.bin"
        if size > TELEGRAM_MAX_BYTES:
            self.api.send_message(cid, t["book_too_big"])
            return
        if self.library is None:
            self.api.send_message(cid, t["book_fail"])
            return
        self.api.send_typing(cid)
        try:
            info = self.api.get_file(doc["file_id"])
            path = info.get("file_path") or ""
            if not path:
                raise TelegramError("getFile", None, "no path")
            with tempfile.TemporaryDirectory() as td:
                dest = Path(td) / _safe_download_name(name)
                self.api.download_file(path, dest, max_bytes=TELEGRAM_MAX_BYTES)
                title = (msg.get("caption") or "").strip() or Path(name).stem
                meta = self.library.add(dest, name, title=title, origin="telegram", added_by="telegram", source_kind="file")
            self._sync_call("source_put", meta)
            self.api.send_message(cid, t["book_ok"].format(title=meta.title, kind=meta.kind, chunks=meta.chunks, id=meta.id))
        except BookError as e:
            key = self.BOOK_ERR.get(str(e), "book_bad")
            msg_t = t[key]
            self.api.send_message(cid, msg_t.format(why=str(e), id="", title="") if "{" in msg_t else msg_t)
        except TelegramError as e:
            log.warning("document download failed: %s", type(e).__name__)
            self.api.send_message(cid, t["book_fail"])

    # ---- background tasks
    def _create_task(self, cid: int, body: str, lang: str, *, raw: str | None = None) -> None:
        t_ = taskmod.T[lang]
        self.api.send_typing(cid)
        plan = taskmod.plan_task(getattr(self.assistant, "model", None), raw or body)
        if plan["kind"] == "refuse":
            self.api.send_message(cid, t_["refuse"])
            return
        params = {k: plan.get(k) for k in ("topic", "source", "url") if plan.get(k)}
        try:
            task = self.tasks.add(plan["kind"], body, params=params, lang=lang, created_by="telegram",
                                  schedule=plan.get("schedule"), voice=self._voice_turn or self.voice_on.get(cid, False),
                                  notify=True, chat_id=cid)
        except taskmod.TaskError as e:
            self.api.send_message(cid, t_["cap"] if str(e) == "daily_cap" else t_["bad"].format(why=str(e)))
            return
        self._sync_call("task_put", task)
        if self.audit:
            self.audit.append("task_add", origin="telegram", task=task.id, kind=task.kind,
                              scheduled=bool(task.schedule))
        when = (t_["ack_sched"].format(when=taskmod.describe_schedule(task.schedule, lang)) if task.schedule
                else t_["ack_now"])
        self.api.send_message(cid, t_["ack"].format(id=task.id, kind=taskmod.kind_label(task.kind, lang), when=when),
                              reply_markup=ui.task_cancel_markup(task.id))

    def _queue_thinking(self, cid: int, mode: str, question: str, lang: str) -> None:
        """Deep thinking and تأمل run in the background worker; the owner gets an ack now and the answer later."""
        kind = "think" if mode == "deep" else "reflect"
        try:
            task = self.tasks.add(kind, question, params={"topic": question}, lang=lang, created_by="telegram",
                                  voice=self._voice_turn or self.voice_on.get(cid, False), notify=True, chat_id=cid)
        except taskmod.TaskError as e:
            self.api.send_message(cid, taskmod.T[lang]["cap"] if str(e) == "daily_cap"
                                  else taskmod.T[lang]["bad"].format(why=str(e)))
            return
        self._sync_call("task_put", task)
        if self.audit:
            self.audit.append("task_add", origin="telegram", task=task.id, kind=kind, scheduled=False)
        self.api.send_message(cid, THINK_TEXT[lang]["ack_" + mode].format(id=task.id),
                              reply_markup=ui.task_cancel_markup(task.id))

    # ---------------------------------------------------------------- token-free exam and /status

    def _exam(self, cid: int, args: list[str], lang: str) -> None:
        """/فحص or /exam: the single-round Mizan gauntlet. No LLM, nothing sent to Mizan; only public history is read."""
        from . import exam as exammod
        ar = lang == "ar"
        if args and args[0].lower() in ("last", "آخر", "اخر", "اخير"):
            last = exammod.last_summary()
            self.api.send_message(cid, last or ("ما في فحص محفوظ لهلأ. اكتب /فحص." if ar else "No saved exam yet. Send /exam."))
            return
        if not self._exam_lock.acquire(blocking=False):
            self.api.send_message(cid, "الفحص شغّال هلأ، لحظات وبرجعلك." if ar else "The exam is already running.")
            return
        self.api.send_message(cid, ("🧪 بلّشت فحص ميزان محلي: بدون أي توكن وبدون ما أبعت إشي لميزان. بياخد دقيقة تقريباً (أول مرة بنزّل تاريخ عام)."
                                    if ar else "🧪 Starting the local Mizan exam: no tokens, nothing sent to Mizan. About a minute the first time."))

        def work() -> None:
            try:
                rep = exammod.run_exam()
                exammod.save_report(rep, exammod.exam_dir())
                text = exammod.summary_ar(rep)
                if self.audit:
                    self.audit.append("exam", origin="telegram", passed=rep["overall_pass"], sha=rep["report_sha256"][:12], tokens=0)
            except Exception as e:  # noqa: BLE001 - never let the exam kill the bot
                log.warning("exam failed: %s", type(e).__name__)
                text = (f"الفحص ما خلص ({type(e).__name__}). جرّب كمان شوي." if ar else f"The exam failed ({type(e).__name__}).")
            finally:
                self._exam_lock.release()
            try:
                self.api.send_message(cid, text)
            except Exception as e:  # noqa: BLE001
                log.warning("exam reply failed: %s", type(e).__name__)
        if self.threaded:
            threading.Thread(target=work, name="othman-exam", daemon=True).start()
        else:
            work()

    def _status_text(self, lang: str) -> str:
        """Which machine is answering, whether it leads, and which model chain it uses. Never any secret."""
        import platform
        dev = (self.sync.device if self.sync is not None else os.environ.get("OTHMAN_SYNC_DEVICE") or "local")
        model = getattr(self.assistant, "model", None)
        chain = getattr(model, "chain", None)
        mname = getattr(model, "name", "?")
        host = mname.split(":")[0] if ":" in mname else mname
        if self.lease is None:
            role, holder, pref = "single (no lease)", dev, False
        else:
            role = "leader" if self.lease.is_leader() else "standby"
            holder, pref = self.lease.holder or "?", self.lease.prefer
        up = int(time.time() - self._started)
        osname = {"Windows": "Windows PC", "Linux": "Linux box"}.get(platform.system(), platform.system())
        rows = [("device", dev), ("os", osname), ("role", role), ("lease holder", holder), ("preferred host", "yes" if pref else "no"),
                ("llm host", host), ("model chain", " > ".join(chain) if chain else mname),
                ("grok bot tokens", "none (Groq only)" if "groq" in host.lower() else "check"), ("uptime", f"{up // 3600}h {up % 3600 // 60}m")]
        head = "📟 حالة عثمان" if lang == "ar" else "📟 Othman status"
        return head + "\n" + "\n".join(f"{k}: {v}" for k, v in rows)

    def _details(self, args: list[str], lang: str) -> str:
        t = None
        if self.tasks is not None:
            if args:
                t = self.tasks.get(args[0])
            else:
                t = next((x for x in self.tasks.list(limit=50)
                          if x.kind in ("think", "reflect", "inspire") and x.status == "done"
                          and (x.result_data or {}).get("details")), None)
        if t is None or not (t.result_data or {}).get("details"):
            return THINK_TEXT[lang]["no_details"]
        return t.result_data["details"]

    # ---- easy buttons
    # ---------------------------------------------------------------- facts about the owner (stage 1)
    def _remember_fact(self, text: str, lang: str) -> str:
        """`/remember fact` stores a new fact. `/remember topic: value` keeps one current value per topic: a
        changed value replaces it and the old value is kept in the history with the date it changed."""
        ar = lang == "ar"
        if self.notes is None:
            return "الذاكرة الدائمة مش مفعّلة هون." if ar else "Persistent memory is not enabled here."
        if not text:
            return ("اكتب: /remember الحقيقة، أو /remember الموضوع: القيمة" if ar else
                    "Usage: /remember fact, or /remember topic: value")
        kind = policy.secret_kind(text)
        if kind:                                         # refused before it touches the database or the logs
            return "🚫 " + policy.reason(kind, lang)
        topic, sep, value = text.partition(":")
        topic = topic.strip() if sep and 0 < len(topic.strip()) <= 40 and value.strip() else ""
        fact = text
        try:
            existing = next((n for n in self.notes.list(topic=topic, limit=1)), None) if topic else None
            if existing is not None:
                if existing.fact.strip() == fact.strip():
                    return (f"هاد محفوظ عندي أصلاً (#{existing.id})." if ar else f"Already remembered (#{existing.id}).")
                old = existing.fact
                note = self.notes.update(existing.id, fact=fact, by="telegram")
                self._sync_call("note_put", note)
                return (f"✅ حدّثت «{topic}». القيمة القديمة محفوظة بالتاريخ: {old[:120]}" if ar else
                        f"✅ Updated «{topic}». The old value is kept with its date: {old[:120]}")
            note = self.notes.add(fact, topic=topic, origin="telegram")
            self._sync_call("note_put", note)
        except NoteError as e:
            if e.kind:
                return "🚫 " + policy.reason(e.kind, lang)
            return f"ما قدرت أحفظها: {e}" if ar else f"Could not save it: {e}"
        return (f"✅ حفظتها (#{note.id})، بتاريخ اليوم ومصدرها أنت." if ar else
                f"✅ Saved (#{note.id}), dated today, source: you.")

    def _forget_fact(self, note_id: str, lang: str) -> str:
        ar = lang == "ar"
        if self.notes is None:
            return "الذاكرة الدائمة مش مفعّلة هون." if ar else "Persistent memory is not enabled here."
        if not note_id:
            return "اكتب: /forget الرقم (بتلاقيه بـ /memory)" if ar else "Usage: /forget ID (see /memory)"
        try:
            note = self.notes.forget(note_id.lstrip("#"))
        except NoteError:
            return "ما لقيت حقيقة بهالرقم. /memory للقائمة." if ar else "No fact with that id. /memory lists them."
        self._sync_call("note_del", note.id)
        return (f"🗑️ نسيت: {note.fact[:120]} (وتاريخها كمان)." if ar else f"🗑️ Forgotten: {note.fact[:120]} (and its history).")

    def _facts_text(self, query: str, lang: str) -> str:
        ar = lang == "ar"
        if self.notes is None:
            return "الذاكرة الدائمة مش مفعّلة هون." if ar else "Persistent memory is not enabled here."
        items = self.notes.search(query, k=10) if query else self.notes.list(limit=15)
        if not items:
            return ((f"ما لقيت شي عن «{query}»." if query else "ما في حقائق محفوظة لسا. /remember لتضيف.")
                    if ar else (f"Nothing about «{query}»." if query else "No facts yet. Use /remember."))
        head = (f"🧠 بحثت عن «{query}»:" if query else "🧠 شو بعرف عنك وعن شغلك:") if ar else \
            (f"🧠 Search «{query}»:" if query else "🧠 What I know about you and your work:")
        lines = [head]
        for n in items:
            src = {"telegram": "أنت" if ar else "you", "claude": "Claude"}.get(n.origin, n.origin)
            hist = self.notes.history(n.id)
            extra = (f" · تغيّرت {len(hist)} مرة" if ar else f" · changed {len(hist)}×") if hist else ""
            lines.append(f"#{n.id} · {n.updated_at[:10]} · {src}{extra}\n  {n.fact[:200]}")
        lines.append("\n/forget الرقم لتمسح · /calibration لذاكرة المعايرة" if ar else
                     "\n/forget ID to delete · /calibration for the calibration memory")
        return "\n".join(lines)

    def _remember(self, question: str, answer: str, lang: str) -> str:
        self._ctx_n += 1
        key = f"m{self._ctx_n}"
        self._ctx[key] = {"q": question, "a": answer, "lang": lang}
        for old in list(self._ctx)[:-100]:
            self._ctx.pop(old, None)
        return key

    def _send_answer(self, cid: int, text: str, lang: str, question: str) -> None:
        """A normal answer, with «فكّر أعمق» and «اسمعها بالصوت» under it."""
        text = dedupe_lines(text)                     # never send the same line twice
        key = self._remember(question, text, lang)
        self._out_lang = friend.text_lang(text, self._allowed_names())
        self.api.send_message(cid, text, reply_markup=ui.answer_markup(key=key))

    def _button(self, cid: int, mode: str, lang: str) -> None:
        self.pending.pop(cid, None)
        self.lang_pref[cid] = lang = "ar"          # the buttons are Arabic
        if mode == "talk":
            self.api.send_message(cid, ui.FOLLOW_UP["talk"], reply_markup=MAIN_KEYBOARD)
        elif mode == "remind":
            self.pending[cid] = ("remind", self.clock())
            self.api.send_message(cid, ui.FOLLOW_UP["remind"])
        elif mode == "tasks":
            self._command(cid, "/tasks", [], lang)
        elif mode == "books":
            self._command(cid, "/books", [], lang)
        elif mode == "tools":
            self._tools_panel(cid, lang)
        elif mode == "voice":
            on = not self.voice_on.get(cid, False)
            self.voice_on[cid] = on
            self.api.send_message(cid, TEXT[lang]["voice_on" if on else "voice_off"])
        else:
            self.api.send_message(cid, TEXT[lang]["help"], reply_markup=MAIN_KEYBOARD)

    def _tools_panel(self, cid: int, lang: str) -> None:
        self.api.send_message(cid, ui.TOOLS_INTRO if lang == "ar" else ui.TOOLS_INTRO_EN,
                              reply_markup=ui.tools_markup(lang))

    def _tool(self, cid: int, tool: str, lang: str) -> None:
        """One tap from the 🧰 panel. Tools that need a question ask for it; the next message is the input."""
        self.pending.pop(cid, None)
        if tool in ui.TOOL_INPUT:
            self.pending[cid] = (tool, self.clock())
            self.api.send_message(cid, (ui.FOLLOW_UP if lang == "ar" else ui.FOLLOW_UP_EN)[tool])
        elif tool in ("skills", "academy"):
            self._extra_command(cid, "/" + tool, [], lang)
        elif tool in ("books", "pool", "commands", "memory", "mizan_news", "radar"):
            self._command(cid, "/" + tool, [], lang)

    def _pending_input(self, cid: int, mode: str, text: str, lang: str, lang_hint: str | None) -> None:
        if mode in ui.TOOL_INPUT:
            self._command(cid, "/" + mode, text.split(), lang)
            return
        if mode == "remind":
            if self.tasks is None:
                self.api.send_message(cid, taskmod.T[lang]["none"])
                return
            raw = text if _TASK_PHRASE.search(text) else "ذكّرني " + text
            self._create_task(cid, raw, reply_lang(text, hint=lang_hint or lang), raw=raw)

    def _cancel_task(self, cid: int, task_id: str, lang: str) -> None:
        try:
            t = self.tasks.request_cancel(task_id) if self.tasks is not None else None
        except taskmod.TaskError:
            t = None
        if t is None:
            self.api.send_message(cid, taskmod.T[lang]["unknown"])
            return
        self._sync_call("task_put", t)
        if self.audit:
            self.audit.append("task_cancel_request", origin="telegram", task=t.id)
        msg_t = ("تمام، طلبت إلغاء المهمة #{id}. إذا كانت شغّالة بتوقف عند الخطوة الجاية." if lang == "ar"
                 else "Okay, cancel requested for task #{id}. If it's running it stops at the next step.")
        self.api.send_message(cid, msg_t.format(id=t.id))

    def _handle_callback(self, cq: dict) -> None:
        user, msg = cq.get("from") or {}, cq.get("message") or {}
        chat = msg.get("chat") or {}
        owner = self.owners.load()
        if owner is None or user.get("id") != owner["user_id"] or chat.get("type") != "private":
            return
        cid = chat["id"]
        try:
            self.api.answer_callback(str(cq.get("id") or ""))
        except TelegramError:
            pass
        parsed = ui.parse_callback(cq.get("data") or "")
        if not parsed or not self.rate.allow():
            return
        lang = self.lang_pref.get(cid, "ar")
        try:
            self._callback_action(cid, parsed[0], parsed[1], lang)
        except Exception as e:
            busy = isinstance(e, RetryableError) or isinstance(e.__cause__, RetryableError)
            log.error("callback error: %s", type(e).__name__, exc_info=not busy)
            try:
                self.api.send_message(cid, TEXT[lang]["busy" if busy else "error"])
            except TelegramError:
                pass

    def _callback_action(self, cid: int, act: str, key: str, lang: str) -> None:
        gone = "الزر هاد انتهت صلاحيته. ابعتلي سؤالك من جديد 🙏" if lang == "ar" else "That button expired. Send your question again 🙏"
        if act == "c":
            self._cancel_task(cid, key, lang)
            return
        if act == "t":
            self._tool(cid, key, lang)
            return
        if act == "n":                                   # a voice chosen from the /voice_name buttons
            self._choose_voice(cid, key, lang)
            return
        if act in ("a", "r"):                            # «وافق / ارفض» on a command (owner-only: checked above)
            self._cmd_decision(cid, key, act == "a", lang)
            return
        question = answer = ""
        if key.startswith("m"):
            c = self._ctx.get(key)
            if c is None:
                self.api.send_message(cid, gone)
                return
            question, answer, lang = c["q"], c["a"], c["lang"]
        else:
            t = self.tasks.get(key) if self.tasks is not None else None
            if t is None:
                self.api.send_message(cid, gone)
                return
            question, answer, lang = (t.params.get("topic") or t.request), t.result, t.lang
        if act in ("k", "d"):                               # «أكتر»
            self._more(cid, key, question, answer, lang)
        elif act == "v":
            if not answer:
                self.api.send_message(cid, gone)
                return
            self._speak_reply(cid, answer, lang)

    def _more(self, cid: int, key: str, question: str, answer: str, lang: str) -> None:
        """«أكتر»: a fuller version of the same answer, still plain and friendly."""
        if not key.startswith("m"):
            t = self.tasks.get(key) if self.tasks is not None else None
            details = (t.result_data or {}).get("details") if t is not None else None
            if details:
                self.api.send_message(cid, details)
                return
        ask = ("وسّعلي أكتر بنفس الأسلوب (لحد 8 أسطر قصيرة)، بدون عناوين." if lang == "ar"
               else "Tell me more, same friendly style (up to 8 short lines), no headings.")
        msgs = [{"role": "user", "content": _clip(question, 600)}, {"role": "assistant", "content": _clip(answer, 1200)},
                {"role": "user", "content": ask}]
        self.api.send_typing(cid)
        reply = self._arabic(self.assistant.chat(msgs, lang), lang)
        self._send_answer(cid, reply, lang, question)

    def _announce_keyboard(self) -> None:
        """Once: show the simple 4-button keyboard (a keyboard only appears with a message) and set the Arabic menu."""
        owner = self.owners.load()
        if owner is None or not self.announce:
            return
        marker = Path(self.offsets.path).parent / "keyboard_v3"
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.api.set_commands(ui.COMMANDS_AR)
            self.api.set_commands(ui.COMMANDS_EN, "en")
        except TelegramError as e:
            log.warning("setMyCommands failed: %s", e)
        if marker.exists() or (self.lease is not None and self.lease.extra.get("kb3")):
            return
        try:
            self.api.send_message(owner["user_id"], "حدّثت الأزرار 🙂 احكي معي عادي، ولما بدك شي محدد اضغط 🧰 الأدوات: "
                                  "كل قدراتي بضغطة وحدة، بدون ما تحفظ أوامر.", reply_markup=MAIN_KEYBOARD)
            marker.write_text("1")
            if self.lease is not None:
                self.lease.set_extra("kb3", 1)
            log.info("simple keyboard announced to the owner (once)")
        except TelegramError as e:
            log.warning("keyboard announce failed: %s", e)

    def push_task_message(self, task, text: str, voice: bool) -> None:
        """Called from the worker thread: only ever to the owner's own chat."""
        owner = self.owners.load()
        if owner is None:
            return
        cid = owner["user_id"]   # private chat id == user id; tasks never message anyone else
        markup = None
        if task.status == "done" and task.kind != "reminder" and task.result and task.result[:40] in text:
            markup = ui.answer_markup(key=task.id)
        if task.kind != "reminder":
            text = self._arabic(text, task.lang or "ar")
        try:
            self.api.send_message(cid, text, reply_markup=markup)
            if voice or self.voice_on.get(cid):
                self._speak_reply(cid, text, task.lang)
        except TelegramError as e:
            log.warning("task push failed: %s", type(e).__name__)

    def drain(self) -> int | None:
        """Skip everything waiting at Telegram (used before pairing so an old /start cannot pair anyone)."""
        ups = self.api.get_updates(-1, timeout=0)
        if ups:
            off = ups[-1]["update_id"] + 1
            self.offsets.save(off)
            return off
        return self.offsets.load()

    def run(self, stop: Callable[[], bool] = lambda: False) -> None:
        me = self.api.get_me()
        log.info("connected as @%s (%s)", me.get("username"), DISPLAY_NAME)
        if self.lease is not None:
            self.lease.start()
        offset = self.drain() if self.owners.load() is None else self.offsets.load()
        if self.worker is not None:
            self.worker.start()
        if self.lease is None:
            self._announce_keyboard()
        log.info("polling (owner paired: %s)%s", bool(self.owners.load()), ", threaded handler" if self.threaded else "")
        if self.threaded:
            self._handler = threading.Thread(target=self._handler_loop, name="othman-handler", daemon=True)
            self._handler.start()
        backoff = 1.0
        last_ok = self.clock()
        last_wall = time.time()
        while not stop():
            now = self.clock()
            wall = time.time()
            if wall - last_wall > 90:   # the whole box was paused (idle VM), not a bug of ours
                log.warning("box pause detected: %.0fs of wall-clock time passed between two polls", wall - last_wall)
                if getattr(self.api, "rebuild", None):
                    self.api.rebuild()
                last_ok = now
            last_wall = wall
            self._check_handler()
            if self.lease is not None:
                if not self.lease.is_leader():
                    if self._was_leader:
                        log.info("standby: another host is answering now (%s)", self.lease.holder)
                    self._was_leader = False
                    last_ok = self.clock()          # standing by is not a stall
                    self.sleep(3.0)
                    continue
                if not self._was_leader:
                    self._was_leader = True
                    offset = max(self.offsets.load() or 0, self.lease.shared_offset()) or offset
                    log.info("leader: polling from offset %s", offset)
                    self._announce_keyboard()
            if now - last_ok > WATCHDOG_STUCK:
                log.error("watchdog: no successful getUpdates for %.0fs; exiting so the supervisor can restart",
                          now - last_ok)
                raise SystemExit(2)
            if now - last_ok > WATCHDOG_STALE and getattr(self.api, "rebuild", None):
                if now - getattr(self, "_rebuilt_at", -1e18) >= WATCHDOG_STALE:
                    log.warning("watchdog: getUpdates silent for %.0fs; rebuilding the HTTP client", now - last_ok)
                    self.api.rebuild()
                    self._rebuilt_at = now
            try:
                updates = self.api.get_updates(offset)
                last_ok = self.clock()
                backoff = 1.0
            except TelegramError as e:
                wait = e.retry_after or (5.0 if e.status == 409 else backoff)
                log.warning("getUpdates failed: %s (retry in %.0fs)", e, wait)
                self.sleep(wait)
                backoff = min(backoff * 2, 60.0)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                if self.threaded:
                    self._inbox.put(u)      # the handler thread saves the offset once the update is handled
                    continue
                if not self._lease_allows(u):
                    continue
                try:
                    self.handle_update(u)
                except TelegramError as e:
                    log.warning("update %s: %s", u.get("update_id"), e)
                self.offsets.save(offset)
                if self.lease is not None:
                    self.lease.set_offset(offset)


# ---------------------------------------------------------------- process entry point

def _warm_semantic(library, notes, skills) -> None:
    """With OTHMAN_SEMANTIC=1, build / refresh the vector index in the background so the first question is not slow."""
    from . import semantic
    idx = semantic.shared_index()
    if idx is None:
        return

    def work():
        try:
            semantic.ensure_synced(idx, library=library, notes=notes, skills=skills)
            log.info("semantic index ready (%d items, %s)", idx.count(), "sqlite-vec" if idx.vec else "numpy")
        except Exception as e:
            log.warning("semantic index not built (%s); keyword search only", type(e).__name__)
    threading.Thread(target=work, name="semantic-warmup", daemon=True).start()


def _lock_exclusive(f) -> bool:
    """One bot process per state dir (Linux flock; Windows msvcrt)."""
    try:
        import fcntl
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    except ImportError:
        import msvcrt
        try:
            f.write(" ")
            f.flush()
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False


def build_lease(env, sync, owner_id: int | None):
    """A leader lease when sync is on (so a second host can stand by); None = this host is always the leader."""
    if sync is None or str(env.get("OTHMAN_LEASE", "1")).lower() in ("0", "off", "false", "no"):
        return None
    from .lease import DirLeaseStore, GitHubLeaseStore, Lease
    mode = str(env.get("OTHMAN_SYNC", "")).strip().lower()
    try:
        if mode == "github":
            store = GitHubLeaseStore(env.get("OTHMAN_SYNC_REPO", ""), env.get("OTHMAN_SYNC_TOKEN", ""),
                                     base_branch=env.get("OTHMAN_SYNC_BRANCH") or "main")
        elif mode == "dir":
            store = DirLeaseStore(Path(env["OTHMAN_SYNC_DIR"]).expanduser() / "_lease")
        else:
            return None
    except Exception as e:
        log.warning("lease disabled (%s): this host will always answer", type(e).__name__)
        return None
    return Lease(store, sync.device, ttl=float(env.get("OTHMAN_LEASE_TTL") or 60),
                 renew=float(env.get("OTHMAN_LEASE_RENEW") or 20), owner_id=owner_id,
                 prefer=str(env.get("OTHMAN_LEASE_PREFER", "")).strip().lower() in ("1", "true", "yes", "on"))


def run_bot(cfg, *, env: dict | None = None, state_dir: Path | None = None, owner_file: Path | None = None) -> int:
    """`calibrated-assistant telegram`: run the bot until SIGTERM/SIGINT. One instance at a time (file lock)."""
    import signal

    from .mcp_client import McpClient
    from .memory import Memory
    from .models import build_model

    env = os.environ if env is None else env
    token = extract_token(env.get(TOKEN_ENV))
    state = Path(state_dir or STATE_DIR)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(state / "telegram_bot.lock", "w")
    if not _lock_exclusive(lock):
        raise RuntimeError("another telegram bot process is already running")
    install_log_redaction()
    model = build_model(cfg.model, max_tokens=cfg.model_max_tokens, retries=cfg.model_retries, backoff=cfg.backoff)
    memory = Memory(cfg.memory_path) if cfg.use_memory else None
    assistant = Assistant(cfg, model, memory, mcp_factory=lambda: McpClient(
        cfg.mcp_url, timeout=cfg.mcp_timeout, retries=cfg.mcp_retries, backoff=cfg.backoff))
    api = TelegramApi(token)
    library = Library(Path(env["OTHMAN_BOOKS"]) if env.get("OTHMAN_BOOKS") else BOOKS_ROOT)
    from .notes import Notes
    from .paths import notes_path
    from .sync import build_sync
    notes = Notes(notes_path(env))
    from .notes import AuditLog
    from .paths import audit_path, tasks_path
    from .taskrun import TaskWorker
    tasks = taskmod.TaskStore(tasks_path(env))
    audit = AuditLog(audit_path(env))
    sync = build_sync(env, library=library, notes=notes, state_dir=state / "sync", tasks=tasks)   # None unless OTHMAN_SYNC is set
    owners = OwnerStore(owner_file or OWNER_FILE)
    if env.get("OTHMAN_OWNER_ID", "").strip().isdigit():
        owners.adopt_id(int(env["OTHMAN_OWNER_ID"]))      # a second host learns the owner without /start
    lease = build_lease(env, sync, (owners.load() or {}).get("user_id"))
    bot = TelegramBot(api, owners, assistant, OffsetStore(state / "telegram_offset.json"),
                      library=library, notes=notes, sync=sync, tasks=tasks, audit=audit, threaded=True, announce=True,
                      lease=lease)
    if str(env.get("OTHMAN_TASK_EXECUTOR", "1")).lower() not in ("0", "off", "false", "no"):
        bot.worker = TaskWorker(
            tasks, model=model, library=library, notes=notes, sync=sync, audit=audit, send=bot.push_task_message,
            executor=(sync.device if sync is not None else "box"), threshold=cfg.idk_threshold, cap=cfg.risky_cap,
            workers=int(env.get("OTHMAN_TASK_WORKERS") or 1),
            gate=(lease.is_leader if lease is not None else None),
            daily_cap=int(env.get("OTHMAN_TASK_DAILY_CAP") or taskmod.DAILY_CAP),
            skills=bot._skills())

    # AI radar (continuous-learning addendum): one arXiv request a day on the task worker; shares the self-learning
    # switch and daily call budget, so /learning off stops it too
    try:
        from . import ai_radar
        from .paths import app_data_dir
        gpath, spath = learnmod.default_paths(env)
        bot.radar = ai_radar.Radar(ai_radar.RadarStore(ai_radar.default_path(env)), switch=learnmod.Switch(spath),
                                   gaps=learnmod.GapStore(gpath), skills=bot._skills(), library=library, model=model,
                                   data_dir=app_data_dir(env))
        if bot.worker is not None:
            bot.worker.radar_fn = bot.radar.run_task
            ai_radar.ensure_daily_task(tasks)
    except Exception as e:
        log.info("AI radar not available here (%s)", type(e).__name__)

    # self-learning, reflection and strategy (one runner: the leader lease AND the host-wide autonomy lock, so the bot
    # and the A.A.O web app never both run the loops on the same data); off until /learning on
    def _to_owner(text: str) -> None:
        owner = owners.load()
        if owner is not None:
            api.send_message(owner["user_id"], text)
    try:
        from . import autonomy, journal, strategy
        gpath, spath = learnmod.default_paths(env)
        gaps = learnmod.GapStore(gpath)
        switch = learnmod.Switch(spath)
        bot.strategist = strategy.Strategist(strategy.StrategyStore(strategy.default_path(env)), model=model,
                                             library=library, notes=notes)
        bot.reflector = journal.Reflector(journal.JournalStore(journal.default_path(env)), switch=switch, gaps=gaps,
                                          model=model, tasks=tasks, skills=bot._skills(),
                                          radar_store=getattr(bot.radar, "store", None))
        from . import academy as acmod
        acad = acmod.default_academy(env)
        if acad.runner is not None:
            bot.learner = learnmod.Learner(gaps, switch, academy=acad, skills=bot._skills(), model=model,
                                           library=library, notes=notes, memory=memory, send=_to_owner)
            autonomy.start(bot.learner, send=_to_owner, gate=autonomy.make_gate(autonomy.default_lock(env), lease),
                           extra=(bot.reflector.maybe_daily,), env=env)
    except Exception as e:
        log.info("self-learning not available here (%s)", type(e).__name__)

    def _term(signum, frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, _term)
    if lease is not None and bot.worker is not None:
        lease.on_acquire = bot.worker.adopt
    if lease is not None:
        lease.can_yield = bot.idle
    _warm_semantic(library, notes, bot._skills())
    log.info("starting Othman on Telegram: model=%s, read-only, one owner%s", model.name,
             f", leader lease via {type(lease.store).__name__}" if lease is not None else "")
    try:
        bot.run()
    except KeyboardInterrupt:
        pass
    finally:
        if lease is not None:
            lease.stop()
        api.close()
        if memory:
            memory.close()
        log.info("stopped")
    return 0
