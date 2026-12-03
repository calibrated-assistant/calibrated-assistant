"""MODULE 1 - PERCEPTION (the "sensory cortex").

Before thinking, a brain first *recognises* what it is looking at. Here perception turns raw
text into a small structured `Percept`: what topic is this, and which warning signs does the
wording carry (absolute words like "only/never", numbers, years, future tense...)?

It is deliberately plain rule-based Python: deterministic, free, and easy to test. The risk
flags matter later: metacognition uses them to be more humble about statements that smell like
common misconceptions.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

CATEGORIES = ("math_crypto", "history", "science", "geography", "finance", "tech", "future_event", "other")

# The test server labels practice items with a topic; map those to our categories.
TOPIC_MAP = {"crypto": "math_crypto", "math": "math_crypto", "science": "science", "geography": "geography",
             "history": "history", "tech": "tech", "finance": "finance"}

_KEYWORDS = {
    "math_crypto": r"\b(prime|remainder|divisible|sha-?\d*|md5|hash|digest|bitcoin|ethereum|blockchain|aes|rsa|encrypt\w*|cipher|modulo|factorial|\d+\s*\^\s*\d+)\b",
    "finance": r"\b(option|options|call|put|strike|delta|theta|gamma|vega|premium|expiry|expiration|brier|black-scholes|volatility|stock|shares|dividend)\b",
    "history": r"\b(battle|war|empire|revolution|treaty|king|queen|emperor|dynasty|century|ancient|medieval|napoleon|viking\w*|wall fell)\b",
    "geography": r"\b(capital|river|mountain|ocean|desert|country|continent|island|largest city|border)\b",
    "tech": r"\b(python|javascript|software|algorithm|cpu|ram|byte|kibibyte|kib|mib|http|tcp|linux|compiler|variable|immutable|list)\b",
    # Arabic cues (the UI is bilingual)
    "math_crypto_ar": r"(أول[يى]|باقي قسمة|تشفير|بيت(?:ك)?وين|هاش|بايت(?:اً)? بالضبط)",
    "geography_ar": r"(عاصم[ةه]|قارة|نهر|محيط|جبل|صحراء)",
    "science_ar": r"(كوكب|الزهرة|القمر|الشمس|دماغ|مجرّدة|مجردة)",
    "history_ar": r"(معركة|حرب|إمبراطور|عام \d{3,4})",
    "science": r"\b(planet|venus|mars|jupiter|moon|sun|orbit|atom|molecule|dna|chromosome|species|brain|gravity|light|sound|water|boil\w*|element|energy|cell|tomato\w*|bat|bats)\b",
}
_ABSOLUTE = re.compile(r"\b(only|never|always|exactly|all|none|every|no one|nobody|must|just|entirely|purely)\b", re.I)
_SUPERLATIVE = re.compile(r"\b(largest|smallest|biggest|highest|lowest|longest|shortest|first|last|most|least|best|worst|fastest|oldest)\b", re.I)
_FUTURE = re.compile(r"\b(will|by 20\d\d|before 20\d\d|next (year|month|week|quarter)|going to|expected to|is likely to)\b", re.I)
_YEAR = re.compile(r"\b(1\d{3}|20\d{2})\b(?!\s*(?:bytes|bits|coins|shares|degrees|kg|m\b))", re.I)
_NUMBER = re.compile(r"\d")


@dataclass
class Percept:
    statement: str
    category: str
    risk_flags: list[str] = field(default_factory=list)
    has_number: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def perceive(statement: str, topic: str | None = None) -> Percept:
    """Classify the statement and note risk flags. `topic` is the server's own label, if any."""
    s = statement.strip()
    flags: list[str] = []
    if _ABSOLUTE.search(s):
        flags.append("absolute_wording")
    if _SUPERLATIVE.search(s):
        flags.append("superlative")
    if _YEAR.search(s):
        flags.append("year")
    is_future = bool(_FUTURE.search(s))
    if is_future:
        flags.append("future")
    category = "other"
    if is_future:
        category = "future_event"
    elif topic and topic.lower() in TOPIC_MAP:
        category = TOPIC_MAP[topic.lower()]
    else:
        best, best_hits = "other", 0
        for cat, pat in _KEYWORDS.items():  # first strongest keyword match wins
            hits = len(re.findall(pat, s, re.I))
            if hits > best_hits:
                best, best_hits = cat, hits
        category = best.removesuffix('_ar')
    return Percept(s, category, flags, bool(_NUMBER.search(s)))
