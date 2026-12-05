"""Easy Telegram buttons: the big Arabic keyboard, the inline buttons under answers, and the short friendly menu."""
from __future__ import annotations

BTN_TALK = "💬 احكي"
BTN_REMIND = "⏰ ذكّرني"
BTN_TASKS = "📋 مهامي"
BTN_VOICE = "🔊 الصوت"
# older keyboards may still be on the phone: their buttons keep working
BTN_THINK = "🧠 فكّر بعمق"
BTN_REFLECT = "✨ تأمل"
BTN_BOOKS = "📚 مصادري"
BTN_HELP = "❓ مساعدة"
BTN_VOICE_OLD = "🔊 الصوت تشغيل/إطفاء"

BUTTON_MODES = {BTN_TALK: "talk", BTN_REMIND: "remind", BTN_TASKS: "tasks", BTN_VOICE: "voice",
                BTN_THINK: "talk", BTN_REFLECT: "talk", BTN_BOOKS: "books", BTN_HELP: "help",
                BTN_VOICE_OLD: "voice"}

MAIN_KEYBOARD = {
    "keyboard": [[{"text": BTN_TALK}, {"text": BTN_REMIND}],
                 [{"text": BTN_TASKS}, {"text": BTN_VOICE}]],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "احكي معي عادي...",
}

# the follow-up asked after a button (the next message is taken as the input)
FOLLOW_UP = {
    "talk": "احكي، أنا سامعك 🙂",
    "remind": "شو بدك أذكّرك فيه، ومتى؟ مثلاً: «بعد ساعة أشرب مي» أو «كل يوم الساعة 9 أراجع الأخبار» ⏰",
}
FOLLOW_UP_EN = {
    "talk": "Go ahead, I'm listening 🙂",
    "remind": "What should I remind you of, and when? e.g. “in an hour drink water” or “every day at 9 check the news” ⏰",
}

MENU_AR = ("أهلين، أنا عثمان 👋\n"
           "احكي معي عادي، اسألني أي شي أو احكيلي شو في بالك.\n"
           "تحت 4 أزرار بس إذا بدك: 💬 احكي · ⏰ ذكّرني · 📋 مهامي · 🔊 الصوت")
MENU_EN = ("Hi, I'm Othman 👋\n"
           "Just talk to me like a friend. Ask me anything.\n"
           "Four buttons below if you want them: 💬 Talk · ⏰ Remind me · 📋 My tasks · 🔊 Voice")

# the bot menu (setMyCommands). Telegram wants latin command names; the descriptions are Arabic.
COMMANDS_AR = [
    ("remind", "⏰ ذكّرني بشي"),
    ("tasks", "📋 مهامي"),
    ("voice", "🔊 الصوت تشغيل أو إطفاء"),
    ("help", "❓ مساعدة"),
    ("start", "القائمة"),
]


def inline(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def task_cancel_markup(task_id: str) -> dict:
    return inline([[("ألغِ ✖️", f"c|{task_id}")]])


def answer_markup(*, key: str, details: bool = False, deeper: bool = True) -> dict:
    """Under an answer: just «أكتر» and «اسمعها». `key` is a task id or an in-memory chat key (m…)."""
    return inline([[("أكتر", f"k|{key}"), ("اسمعها 🔊", f"v|{key}")]])


def parse_callback(data: str) -> tuple[str, str] | None:
    act, _, key = (data or "").partition("|")
    if act in ("d", "k", "v", "c") and key and len(key) <= 40:
        return act, key
    return None


COMMANDS_EN = [
    ("remind", "⏰ Remind me"),
    ("tasks", "📋 My tasks"),
    ("voice", "🔊 Voice on/off"),
    ("help", "❓ Help"),
    ("start", "Menu"),
]
