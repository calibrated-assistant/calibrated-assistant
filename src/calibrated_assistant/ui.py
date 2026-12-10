"""Easy Telegram buttons: the big Arabic keyboard, the inline buttons under answers, and the short friendly menu."""
from __future__ import annotations

BTN_TALK = "💬 احكي"
BTN_REMIND = "⏰ ذكّرني"
BTN_TASKS = "📋 مهامي"
BTN_VOICE = "🔊 الصوت"
BTN_TOOLS = "🧰 الأدوات"
# older keyboards may still be on the phone: their buttons keep working
BTN_THINK = "🧠 فكّر بعمق"
BTN_REFLECT = "✨ تأمل"
BTN_BOOKS = "📚 مصادري"
BTN_HELP = "❓ مساعدة"
BTN_VOICE_OLD = "🔊 الصوت تشغيل/إطفاء"

BUTTON_MODES = {BTN_TALK: "talk", BTN_REMIND: "remind", BTN_TASKS: "tasks", BTN_VOICE: "voice", BTN_TOOLS: "tools",
                BTN_THINK: "talk", BTN_REFLECT: "talk", BTN_BOOKS: "books", BTN_HELP: "help",
                BTN_VOICE_OLD: "voice"}

MAIN_KEYBOARD = {
    "keyboard": [[{"text": BTN_TALK}, {"text": BTN_TOOLS}],
                 [{"text": BTN_REMIND}, {"text": BTN_TASKS}, {"text": BTN_VOICE}]],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "احكي معي عادي...",
}

# the follow-up asked after a button (the next message is taken as the input)
FOLLOW_UP = {
    "talk": "احكي، أنا سامعك 🙂",
    "think": "🧠 شو السؤال اللي بدك أفكّر فيه بعمق؟ (بفكّر بالخلفية وبرجعلك بالجواب والثقة)",
    "analyze": "🔎 ابعتلي الموضوع أو النص اللي بدك أحلّله لنقاط، كل نقطة بثقتها ومصدرها.",
    "inspire": "💡 عن شو بدك أفكار؟ (أفكار مش حقائق)",
    "reflect": "✨ شو الموضوع اللي بدك أتأمل فيه؟",
    "remind": "شو بدك أذكّرك فيه، ومتى؟ مثلاً: «بعد ساعة أشرب مي» أو «كل يوم الساعة 9 أراجع الأخبار» ⏰",
}
FOLLOW_UP_EN = {
    "talk": "Go ahead, I'm listening 🙂",
    "think": "🧠 What should I think about deeply?",
    "analyze": "🔎 Send the topic or text to break into points.",
    "inspire": "💡 Ideas about what?",
    "reflect": "✨ What should I reflect on?",
    "remind": "What should I remind you of, and when? e.g. “in an hour drink water” or “every day at 9 check the news” ⏰",
}

MENU_AR = ("أهلين، أنا عثمان 👋\n"
           "احكي معي عادي، اسألني أي شي أو احكيلي شو في بالك.\n"
           "وإذا بدك شي محدد، اضغط 🧰 الأدوات: تفكير عميق، تحليل، أفكار، مصادرك، مهاراتي، والأكاديمية.")
MENU_EN = ("Hi, I'm Othman 👋\n"
           "Just talk to me like a friend. Ask me anything.\n"
           "For something specific, tap 🧰 Tools: deep thinking, analysis, ideas, your sources, skills, the academy.")

# 🧰 the tools panel: one tap instead of a typed command. Tools that need a question ask for it next.
TOOLS = [("think", "🧠 فكّر بعمق"), ("analyze", "🔎 حلّل"), ("inspire", "💡 أفكار"), ("reflect", "✨ تأمل"),
         ("books", "📚 مصادري"), ("memory", "📝 ذاكرتي"), ("skills", "🧩 مهاراتي"), ("academy", "🎓 الأكاديمية"),
         ("pool", "⚖️ أسئلة ميزان اليوم (تجربة)"), ("mizan_news", "📰 أخبار ميزان"),
         ("radar", "📡 رادار الذكاء الاصطناعي"), ("commands", "📖 كل الأوامر")]
TOOLS_EN = {"think": "🧠 Think deeply", "analyze": "🔎 Analyze", "inspire": "💡 Ideas", "reflect": "✨ Reflect",
            "books": "📚 My sources", "memory": "📝 My memory", "skills": "🧩 Skills", "academy": "🎓 Academy", "pool": "⚖️ Today's Mizan questions (dry run)",
            "mizan_news": "📰 Mizan news", "radar": "📡 AI radar",
            "commands": "📖 All commands"}
TOOL_INPUT = ("think", "analyze", "inspire", "reflect")        # these ask for a question first
TOOLS_INTRO = "شو بدك نعمل؟ اختار 👇"
TOOLS_INTRO_EN = "What shall we do? Pick one 👇"

# the bot menu (setMyCommands). Telegram wants latin command names; the descriptions are Arabic.
COMMANDS_AR = [
    ("tools", "🧰 الأدوات"),
    ("remind", "⏰ ذكّرني بشي"),
    ("tasks", "📋 مهامي"),
    ("think", "🧠 فكّر بعمق"),
    ("academy", "🎓 الأكاديمية"),
    ("voice", "🔊 الصوت تشغيل أو إطفاء"),
    ("help", "❓ مساعدة"),
    ("start", "القائمة"),
]


def inline(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def tools_markup(lang: str = "ar") -> dict:
    """Two tools per row; the last (all commands) on its own row."""
    names = [(TOOLS_EN.get(k, label) if lang == "en" else label, f"t|{k}") for k, label in TOOLS]
    body = names[:-1]
    rows = [body[i:i + 2] for i in range(0, len(body), 2)] + [[names[-1]]]
    return inline(rows)


def task_cancel_markup(task_id: str) -> dict:
    return inline([[("ألغِ ✖️", f"c|{task_id}")]])


def answer_markup(*, key: str, details: bool = False, deeper: bool = True) -> dict:
    """Under an answer: just «أكتر» and «اسمعها». `key` is a task id or an in-memory chat key (m…)."""
    return inline([[("أكتر", f"k|{key}"), ("اسمعها 🔊", f"v|{key}")]])


def parse_callback(data: str) -> tuple[str, str] | None:
    act, _, key = (data or "").partition("|")
    if act == "t" and key not in {k for k, _ in TOOLS}:
        return None
    if act in ("d", "k", "v", "c", "t", "n", "a", "r") and key and len(key) <= 40:
        return act, key
    return None


COMMANDS_EN = [
    ("tools", "🧰 Tools"),
    ("remind", "⏰ Remind me"),
    ("tasks", "📋 My tasks"),
    ("think", "🧠 Think deeply"),
    ("academy", "🎓 Academy"),
    ("voice", "🔊 Voice on/off"),
    ("help", "❓ Help"),
    ("start", "Menu"),
]
