"""Easy Telegram buttons: the big Arabic keyboard, the inline buttons under answers, and the short friendly menu."""
from __future__ import annotations

BTN_THINK = "🧠 فكّر بعمق"
BTN_REFLECT = "✨ تأمل"
BTN_TASKS = "📋 مهامي"
BTN_REMIND = "⏰ ذكّرني"
BTN_BOOKS = "📚 مصادري"
BTN_VOICE = "🔊 الصوت تشغيل/إطفاء"
BTN_HELP = "❓ مساعدة"

BUTTON_MODES = {BTN_THINK: "think", BTN_REFLECT: "reflect", BTN_TASKS: "tasks", BTN_REMIND: "remind",
                BTN_BOOKS: "books", BTN_VOICE: "voice", BTN_HELP: "help"}

MAIN_KEYBOARD = {
    "keyboard": [[{"text": BTN_THINK}, {"text": BTN_REFLECT}],
                 [{"text": BTN_TASKS}, {"text": BTN_REMIND}],
                 [{"text": BTN_BOOKS}, {"text": BTN_VOICE}],
                 [{"text": BTN_HELP}]],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "اكتب سؤالك، أو اختار زر",
}

# the follow-up asked after a button (the next message is taken as the input)
FOLLOW_UP = {
    "think": "شو بدك أفكر فيه؟ اكتب سؤالك وأنا بفكّر فيه بعمق 🧠",
    "reflect": "شو بدك أتأمل فيه؟ اكتب الموضوع أو السؤال ✨",
    "remind": "شو بدك أذكّرك فيه، ومتى؟ مثلاً: «بعد ساعة أشرب مي» أو «كل يوم الساعة 9 أراجع الأخبار» ⏰",
}
FOLLOW_UP_EN = {
    "think": "What should I think about? Write your question and I'll think it through 🧠",
    "reflect": "What should I contemplate? Write the topic or question ✨",
    "remind": "What should I remind you of, and when? e.g. “in an hour drink water” or “every day at 9 check the news” ⏰",
}

MENU_AR = ("أهلين، أنا عثمان 👋\n"
           "اسألني أي شي، أو اختار زر من تحت:\n"
           "🧠 فكّر بعمق: سؤال بدو تفكير ودليل\n"
           "✨ تأمل: أفكار وإلهام\n"
           "📋 مهامي · ⏰ ذكّرني · 📚 مصادري\n"
           "🔊 الصوت: تشغيل أو إطفاء\n\n"
           "للمتقدمين (لسا شغّالة): /analyze /inspire /book /task /details /voice_name /pool /passport /memory")
MENU_EN = ("Hi, I'm Othman 👋\n"
           "Ask me anything, or pick a button below:\n"
           "🧠 Think deeply · ✨ Contemplate · 📋 My tasks · ⏰ Remind me · 📚 My sources · 🔊 Voice on/off\n\n"
           "Advanced (still work): /analyze /inspire /book /task /details /voice_name /pool /passport /memory")

# the bot menu (setMyCommands). Telegram wants latin command names; the descriptions are Arabic.
COMMANDS_AR = [
    ("think", "🧠 فكّر بعمق في سؤال"),
    ("reflect", "✨ تأمل وإلهام"),
    ("tasks", "📋 مهامي"),
    ("remind", "⏰ ذكّرني بشي"),
    ("books", "📚 مصادري"),
    ("voice", "🔊 الصوت تشغيل أو إطفاء"),
    ("details", "كيف فكّرت؟ التفاصيل"),
    ("help", "❓ مساعدة"),
    ("start", "القائمة"),
]


def inline(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def task_cancel_markup(task_id: str) -> dict:
    return inline([[("ألغِ ✖️", f"c|{task_id}")]])


def answer_markup(*, key: str, details: bool = False, deeper: bool = True) -> dict:
    """Under an answer. `key` is a task id or an in-memory chat key (m…)."""
    row: list[tuple[str, str]] = []
    if details:
        row.append(("التفاصيل", f"d|{key}"))
    if deeper:
        row.append(("فكّر أعمق", f"k|{key}"))
    row.append(("اسمعها بالصوت 🔊", f"v|{key}"))
    return inline([row])


def parse_callback(data: str) -> tuple[str, str] | None:
    act, _, key = (data or "").partition("|")
    if act in ("d", "k", "v", "c") and key and len(key) <= 40:
        return act, key
    return None
