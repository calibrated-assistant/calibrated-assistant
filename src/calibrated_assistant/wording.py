"""How Othman writes to the owner: Palestinian Arabic, whole sentences, one item per line, clear answers.

* `shorten`: never cuts a sentence with «…»; keeps whole sentences, and if even the first one is too long it ends it
  cleanly at a word boundary with a full stop.
* `verdict`: «آه، متأكد 82%» / «لأ، متأكد 82%» / «ما بعرف: ثقتي تحت 55%».
* `pool_question_ar`: Mizan pool questions are English; they are said in one short Arabic sentence. The original
  English is shown only by `/pool N`. Deterministic templates, no model and no paid service.
"""
from __future__ import annotations

import re
from datetime import date

MONTHS_AR = ["كانون الثاني", "شباط", "آذار", "نيسان", "أيار", "حزيران", "تموز", "آب", "أيلول", "تشرين الأول",
             "تشرين الثاني", "كانون الأول"]

_SENT_END = re.compile(r"(?<=[.!؟?])\s+|\n+")


def shorten(text: str, n: int) -> str:
    """At most n characters, whole sentences only, never «…»."""
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    out = ""
    for part in _SENT_END.split(s):
        part = part.strip()
        if not part:
            continue
        cand = (out + " " + part).strip()
        if len(cand) > n:
            break
        out = cand
    if out:
        return out
    cut = s[:n]
    sp = cut.rfind(" ")
    cut = (cut[:sp] if sp > n // 2 else cut).rstrip(" ،,;:-")
    return cut + ("" if cut.endswith((".", "؟", "?", "!")) else ".")


def date_ar(iso: str, *, today: date | None = None) -> str:
    """'2026-12-10' -> '10 كانون الأول' (the year only when it is not this year)."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(iso or ""))
    if not m:
        return str(iso or "")
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not 1 <= mo <= 12:
        return str(iso)
    year = (today or date.today()).year
    return f"{d} {MONTHS_AR[mo - 1]}" + ("" if y == year else f" {y}")


def pct(x: float) -> str:
    return f"{round(100 * float(x))}"


def verdict(answer: str, confidence: float | None, threshold: float, *, lang: str = "ar") -> str:
    a = (answer or "idk").lower()
    if a not in ("yes", "no") or confidence is None:
        return (f"ما بعرف: ثقتي تحت {pct(threshold)}%" if lang == "ar"
                else f"I don't know: my confidence is below {pct(threshold)}%")
    if lang == "ar":
        return f"{'آه' if a == 'yes' else 'لأ'}، متأكد {pct(confidence)}%"
    return f"{'Yes' if a == 'yes' else 'No'}, {pct(confidence)}% sure"


# ---------------------------------------------------------------- Mizan questions in one Arabic sentence

_OP = r"(?P<op>at least|no less than|more than|above|over|at most|no more than|less than|fewer than|below)"
_NUM = r"(?P<k>[\d,]+(?:\.\d+)?)"


def _num(k: str) -> str:
    k = k.replace(",", "")
    try:
        v = float(k)
    except ValueError:
        return k
    return f"{int(v):,}" if v == int(v) else f"{v:g}"


def _op(op: str, k: str, unit: str = "") -> str:
    k = _num(k) + (f" {unit}" if unit else "")
    op = op.lower()
    if op in ("at least", "no less than"):
        return f"{k} أو أكتر"
    if op in ("more than", "above", "over"):
        return f"أكتر من {k}"
    if op in ("at most", "no more than"):
        return f"{k} أو أقل"
    return f"أقل من {k}"


def _d(s: str) -> str:
    return date_ar(s)


NAMES_AR = {"mumbai": "مومباي", "delhi": "دلهي", "london": "لندن", "paris": "باريس", "tokyo": "طوكيو",
            "cairo": "القاهرة", "dubai": "دبي", "new york": "نيويورك", "jerusalem": "القدس", "singapore": "سنغافورة",
            "sydney": "سيدني", "berlin": "برلين", "moscow": "موسكو", "istanbul": "إسطنبول", "riyadh": "الرياض",
            "bitcoin": "بيتكوين", "ethereum": "إيثيريوم", "solana": "سولانا", "dogecoin": "دوج كوين",
            "usd": "الدولار الأمريكي", "gbp": "الجنيه الإسترليني", "jpy": "الين الياباني", "chf": "الفرنك السويسري",
            "cny": "اليوان الصيني", "try": "الليرة التركية"}


def _name(s: str) -> str:
    return NAMES_AR.get(s.strip().lower(), s.strip())


_TEMPLATES = [
    (re.compile(r"English Wikipedia article \"?(?P<t>.+?)\"? (?:have|receive|get|gets) " + _OP + r" " + _NUM +
                r" .*?pageviews on (?P<d>\d{4}-\d\d-\d\d)", re.I),
     lambda m: f"هل صفحة «{m['t']}» على ويكيبيديا الإنجليزية رح تنزار {_op(m['op'], m['k'], 'مرة')} يوم {_d(m['d'])}؟"),
    (re.compile(r"GitHub commits API list " + _OP + r" " + _NUM + r" default-branch commits on (?P<r>[\w.-]+/[\w.-]+)"
                r" .*?\[(?P<d>\d{4}-\d\d-\d\d)", re.I),
     lambda m: f"هل مشروع {m['r']} على GitHub رح ينضافله {_op(m['op'], m['k'], 'تعديل')} يوم {_d(m['d'])}؟"),
    (re.compile(r"USGS catalog count " + _OP + r" " + _NUM + r" earthquakes of magnitude (?P<mag>[\d.]+) or more"
                r" .*?\[(?P<d>\d{4}-\d\d-\d\d)", re.I),
     lambda m: f"هل رح يصير {_op(m['op'], m['k'], 'زلزال')} بقوة {m['mag']} أو أكتر بالعالم يوم {_d(m['d'])}؟"),
    (re.compile(r"daily maximum 2-metre temperature at .*?\((?P<city>[^,]+), [^)]*?date (?P<d>\d{4}-\d\d-\d\d)\) be "
                + _OP + r" " + _NUM + r" degrees Celsius", re.I),
     lambda m: f"هل أعلى حرارة بـ{_name(m['city'])} يوم {_d(m['d'])} رح تكون {_op(m['op'], m['k'], 'درجة')}؟"),
    (re.compile(r"Bitcoin mainnet chain add " + _OP + r" " + _NUM + r" blocks between (?P<d>\d{4}-\d\d-\d\d)", re.I),
     lambda m: f"هل شبكة بيتكوين رح تضيف {_op(m['op'], m['k'], 'بلوك')} يوم {_d(m['d'])}؟"),
    (re.compile(r"CoinGecko USD price of (?P<c>[\w .-]+?) (?:will )?be " + _OP + r" " + _NUM +
                r" at (?P<d>\d{4}-\d\d-\d\d) (?P<h>\d\d:\d\d)", re.I),
     lambda m: f"هل سعر {_name(m['c'])} بالدولار رح يكون {_op(m['op'], m['k'])} يوم {_d(m['d'])} الساعة {m['h']}؟"),
    (re.compile(r"ECB euro foreign exchange reference rate for (?P<c>[A-Z]{3}) on (?P<d>\d{4}-\d\d-\d\d) (?:will )?be "
                + _OP + r" " + _NUM, re.I),
     lambda m: f"هل سعر صرف اليورو مقابل {_name(m['c'])} يوم {_d(m['d'])} رح يكون {_op(m['op'], m['k'])}؟"),
    (re.compile(r"npm package (?P<p>[@\w./-]+) (?:have|gets?) " + _OP + r" " + _NUM + r" downloads on "
                r"(?P<d>\d{4}-\d\d-\d\d)", re.I),
     lambda m: f"هل حزمة {m['p']} رح تنزّل {_op(m['op'], m['k'], 'مرة')} يوم {_d(m['d'])}؟"),
]


def pool_question_ar(question: str) -> str:
    """One short Arabic sentence for a Mizan pool question. Unknown shapes get an honest short Arabic line."""
    q = " ".join(str(question or "").split())
    for rx, fmt in _TEMPLATES:
        m = rx.search(q)
        if m:
            return fmt(m)
    return "سؤال بصيغة جديدة ما بعرف أترجمها لسا."


def dedupe_lines(text: str) -> str:
    """Drop a line that repeats an earlier one (same words, ignoring spaces, punctuation and diacritics).

    19 Dec 2026: «حالات الإلغاء: القبول الكامل…» came out twice in one answer. Blank lines are kept once."""
    import re as _re
    seen, out = set(), []
    for line in (text or "").splitlines():
        key = _re.sub(r"[\W_]+", "", _re.sub(r"[\u064b-\u065f\u0670\u0640]", "", line)).casefold()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        elif out and not out[-1].strip():
            continue
        out.append(line)
    return "\n".join(out).strip()
