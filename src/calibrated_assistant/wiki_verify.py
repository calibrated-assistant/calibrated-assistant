"""Keyless encyclopedia evidence for claim verification: Arabic + English Wikipedia and Wikidata."""
from __future__ import annotations

import html
import logging
import re
from urllib.parse import quote, urlencode

from . import fact_check
from .fact_check import Source
from .language_tools import _AR_DIGITS, _norm_ar, has_arabic

log = logging.getLogger(__name__)

_DROP = {_norm_ar(w) for w in """
أن إن ان انه أنها إنها بان بأن بأنّ صحة معلومة هل ما ماذا متى من أين أين كم هو هي هم كان كانت يكون تكون
في من على إلى عن مع هذا هذه التي الذي بعد قبل حتى عند كل أو ثم بين منذ خلال
سنة عام سنه يوم تاريخ تقريبا تقريباً حوالي نحو قرابة أكثر أقل
شركة مؤسسة
تأسست تأسس تأسيس أسست أسس أنشئت أنشئ إنشاء إنشائها
ولد ولدت ولادة توفي توفيت وفاة مات
نشر نشرت صدر صدرت
عدد سكان سكانها سكنه نسمة مواطن مواطنين مقيمين يبلغ بلغ تبلغ بلغت يقدر قدر
مليون ملايين مليار مليارات ألف آلاف الف بالمئة بالمية
the and for with that this from was were are has have had per about into its it's
is a an of in on by to as at did does do founded established establish foundation born died death
published released launched company corporation inc ltd corp population residents inhabitants citizens
year years approximately roughly nearly around million millions billion thousand people percent
verify whether
""".split()}

def norm(text: str) -> str:
    return _norm_ar((text or "").translate(_AR_DIGITS).replace("ة", "ه"))


_DROP_N = {norm(w) for w in _DROP}


def _dropped(word: str) -> bool:
    n = norm(word)
    if n in _DROP_N:
        return True
    if n.startswith("و") and (n[1:] in _DROP_N):
        return True
    stripped = re.sub(r"^ال(?=[؀-ۿ]{3,})", "", n)
    return stripped in _DROP_N


def lookup_parts(clause: str) -> list[str]:
    """Separate joined numeric claims for lookup only, e.g. «آبل تأسست 1976 وعدد سكان فلسطين 5 مليون»."""
    parts = re.split(
        r"(?<=[0-9٠-٩])(?:\s*(?:مليون|ملايين|مليار|مليارات|ألف|الف|نسمة|million|billion|%))?\s+(?=و[\u0600-\u06ff])"
        r"|(?<=[0-9٠-٩])\s+and\s+"
        r"|(?<=مليون)\s+(?=و[\u0600-\u06ff])|(?<=مليار)\s+(?=و[\u0600-\u06ff])",
        clause or "",
    )
    return [p.strip() for p in parts if p and p.strip()] or [clause]


def entity_segments(text: str) -> list[list[str]]:
    """Entity-name candidates in the user's word order. Only short keyword groups are sent outside."""
    text = (text or "").translate(_AR_DIGITS)
    segments: list[list[str]] = []
    cur: list[str] = []

    def flush():
        nonlocal cur
        if cur:
            segments.append(cur)
            cur = []

    for tok in re.findall(r"[A-Za-z؀-ۿ][A-Za-z؀-ۿ\-ً-ْ]*|\d+(?:[.,]\d+)*|[^\sA-Za-z0-9؀-ۿ]", text):
        if re.search(r"\d", tok):
            flush()
            continue
        if not re.search(r"[A-Za-z؀-ۿ]", tok):
            flush()
            continue
        if cur and norm(tok) in {"inc", "ltd", "corp"}:
            cur.append(tok)
            continue
        if len(tok) < 2 or _dropped(tok):
            flush()
            continue
        cur.append(tok)
    flush()
    return segments


def entity_candidates(text: str, limit: int = 2) -> list[str]:
    out: list[str] = []
    for seg in entity_segments(text):
        # A very long phrase is not sent as-is: keep it to a few words.
        if len(seg) <= 4:
            cand = " ".join(seg)
        else:
            cand = " ".join(seg[:3])
        if norm(cand) not in {norm(x) for x in out}:
            out.append(cand)
    return out[:limit]


class CachedFetcher:
    """Reuse identical public reads within one verification or one numbers report."""

    def __init__(self, fetcher):
        self.fetcher = fetcher
        self.cache: dict = {}

    def get_json(self, url: str):
        if url not in self.cache:
            try:
                self.cache[url] = self.fetcher.get_json(url)
            except Exception as e:
                self.cache[url] = e
        v = self.cache[url]
        if isinstance(v, Exception):
            raise v
        return v

    def __getattr__(self, name):
        return getattr(self.fetcher, name)


def _clean(text: str, limit: int = 6000) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()[:limit]


def _wiki_search(fetcher, query: str, lang: str, k: int = 3) -> list[dict]:
    if not query:
        return []
    other = "en" if lang == "ar" else "ar"
    url = f"https://{lang}.wikipedia.org/w/api.php?" + urlencode({
        "action": "query", "generator": "search", "gsrsearch": query, "gsrlimit": k,
        "prop": "extracts|info|pageprops|langlinks", "exintro": 1, "explaintext": 1, "exlimit": "max",
        "inprop": "url", "ppprop": "wikibase_item|disambiguation", "lllang": other, "lllimit": "max",
        "redirects": 1, "format": "json", "utf8": 1,
    })
    data = fetcher.get_json(url) or {}
    pages = list((data.get("query", {}).get("pages") or {}).values())
    pages.sort(key=lambda p: p.get("index", 999))
    return [p for p in pages if "disambiguation" not in (p.get("pageprops") or {})]


def _qid(page: dict) -> str:
    q = str((page.get("pageprops") or {}).get("wikibase_item") or "")
    return q if re.fullmatch(r"Q\d+", q) else ""


def _linked_title(page: dict, lang: str) -> str:
    for ll in page.get("langlinks") or []:
        if ll.get("lang") == lang:
            return ll.get("*") or ll.get("title") or ""
    return ""


def _words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[A-Za-z؀-ۿ][A-Za-z؀-ۿ\-]+|[A-Za-z]", norm(text)):
        w = re.sub(r"^ال(?=[؀-ۿ]{3,})", "", w)
        if w not in _DROP_N:
            out.add(w)
    return out


def _name_matches(candidate: str, names: list[str]) -> bool:
    c = norm(candidate)
    for n in names:
        if not n:
            continue
        nn = norm(n)
        if c == nn:
            return True
        cw, nw = _words(candidate), _words(n)
        if cw and cw <= nw:
            return True
    return False


def _label(e: dict, field: str, lang: str) -> str:
    return _clean(((e.get(field) or {}).get(lang) or {}).get("value", ""), 200)


def _preferred(claims: list[dict]) -> list[dict]:
    valid = [c for c in claims if c.get("rank") != "deprecated"
             and (c.get("mainsnak") or {}).get("datavalue") is not None]
    preferred = [c for c in valid if c.get("rank") == "preferred"]
    return preferred or valid


def _year(value) -> str:
    t = str((value or {}).get("time") or "") if isinstance(value, dict) else ""
    m = re.match(r"([+-])(\d+)-", t)
    if not m:
        return ""
    y = str(int(m.group(2)))
    return f"-{y}" if m.group(1) == "-" else y


def _point_in_time(c: dict) -> str:
    qs = (c.get("qualifiers") or {}).get("P585") or []
    for q in qs:
        v = (q.get("datavalue") or {}).get("value")
        if isinstance(v, dict) and v.get("time"):
            return str(v["time"])
    return ""


_TIME_PROPS = [
    ("P571", "تأسست سنة", "founded in"),
    ("P569", "ولد سنة", "born in"),
    ("P570", "توفي سنة", "died in"),
    ("P577", "نشر سنة", "published in"),
]


def wikidata_text(e: dict) -> str:
    ar, en = _label(e, "labels", "ar"), _label(e, "labels", "en")
    names = [n for n in dict.fromkeys([ar, en]) if n]
    who = " / ".join(names).replace(" / ", " — ")
    # Avoid sentence splitting on a name such as "Apple Inc." by putting the names first and the fact after.
    desc = _label(e, "descriptions", "ar") or _label(e, "descriptions", "en")
    claims = e.get("claims") or {}
    lines: list[str] = []
    for prop, ar_p, en_p in _TIME_PROPS:
        years = []
        for c in _preferred(claims.get(prop) or []):
            v = c["mainsnak"]["datavalue"].get("value")
            y = _year(v)
            if y and not y.startswith("-") and y not in years:
                years.append(y)
        for y in years[:2]:
            lines.append(f"{who} ({prop}): {ar_p} {y}, {en_p} {y}.")
    pop = _preferred(claims.get("P1082") or [])
    if pop:
        c = max(pop, key=_point_in_time)
        v = c["mainsnak"]["datavalue"].get("value") or {}
        try:
            amount = int(round(float(v.get("amount"))))
            if amount >= 0:
                asof = ""
                m = re.match(r"\+(\d+)-", _point_in_time(c))
                if m:
                    asof = f" (as of {int(m.group(1))})"
                lines.append(f"{who} (P1082): عدد السكان {amount}; population {amount}{asof}.")
        except (TypeError, ValueError):
            pass
    head = f"{who}: {desc}." if desc else (f"{who}." if who else "")
    return _clean(" ".join(([head] if head else []) + lines), 1500)


def _strip_ids(text: str) -> str:
    """Remove property identifiers from rendered evidence so they are never read as numbers."""
    return re.sub(r" \(P\d+\)", "", text)


def _concept_bridge(sentence: str) -> tuple[str, str]:
    n = _norm_ar(sentence)
    pairs = [
        (r"تاسست|تاسس|تاسيس|انشئت|انشئ|founded|established|inception", "تاسس founded"),
        (r"(?:^|\W)(?:ولد|ولدت|ولاده|ولادة|born|birth)(?:$|\W)", "ولد born"),
        (r"توفي|توفيت|وفاه|وفاة|died|death", "توفي died"),
        (r"سكان|نسمه|نسمة|population|residents|inhabitants|citizens", "سكان population"),
        (r"نشر|نشرت|صدرت|اطلق|أُطلق|published|released|launched", "نشر published"),
    ]
    ar, en = [], []
    for pat, bridge in pairs:
        if re.search(pat, n):
            a, b = bridge.split(" ", 1)
            ar.append(a)
            en.append(b)
    return " ".join(ar), " ".join(en)


def _safe(fn, default):
    try:
        return fn()
    except Exception as e:
        log.info("encyclopedia lookup failed: %s", type(e).__name__)
        return default


def _wd_search(fetcher, candidate: str, lang: str) -> list[dict]:
    data = fetcher.get_json("https://www.wikidata.org/w/api.php?" + urlencode({
        "action": "wbsearchentities", "search": candidate, "language": lang, "uselang": lang,
        "limit": 4, "format": "json"})) or {}
    return [e for e in (data.get("search") or []) if re.fullmatch(r"Q\d+", str(e.get("id", "")))]


def _wd_entities(fetcher, ids: list[str]) -> dict:
    ids = [i for i in dict.fromkeys(ids) if re.fullmatch(r"Q\d+", i)]
    if not ids:
        return {}
    data = fetcher.get_json("https://www.wikidata.org/w/api.php?" + urlencode({
        "action": "wbgetentities", "ids": "|".join(ids), "props": "labels|descriptions|claims|sitelinks|aliases",
        "languages": "ar|en", "sitefilter": "arwiki|enwiki", "format": "json"})) or {}
    return data.get("entities") or {}


def relevant_excerpt(text: str, claim: str, limit: int = 1500) -> str:
    """Keep the sentences that bear on the claim, in original order, with the article's first sentence excluded
    only when space runs out. Quotes remain verbatim."""
    sents = fact_check._sentences(_clean(text))
    if not sents:
        return ""
    claim_quantities = {q.value for q in fact_check.extract_quantities(claim)}
    claim_ar, claim_en = _concept_bridge(claim)
    ck = fact_check.keywords(claim)

    def score(i: int, s: str) -> int:
        n = 0
        vals = {q.value for q in fact_check.extract_quantities(s)}
        if vals & claim_quantities:
            n += 4
        sa, se = _concept_bridge(s)
        if (claim_ar and sa and set(claim_ar.split()) & set(sa.split())) or (
            claim_en and se and set(claim_en.split()) & set(se.split())):
            n += 5
        n += min(3, len(ck & fact_check.keywords(s)))
        if i == 0:
            n += 1
        return n

    ranked = sorted(range(len(sents)), key=lambda i: (-score(i, sents[i]), i))
    chosen: set[int] = set()
    size = 0
    for i in ranked:
        s = sents[i]
        if size + len(s) + 1 > limit:
            continue
        chosen.add(i)
        size += len(s) + 1
    if not chosen:
        return sents[0][:limit]
    return " ".join(sents[i] for i in sorted(chosen))


def _page_names(p: dict, lang: str) -> list[str]:
    return [str(p.get("title") or ""), _linked_title(p, "en" if lang == "ar" else "ar")]


def _entity_names(e: dict) -> list[str]:
    names = [_label(e, "labels", "ar"), _label(e, "labels", "en")]
    for s in (e.get("sitelinks") or {}).values():
        names.append(str(s.get("title") or ""))
    for lang in ("ar", "en"):
        for a in (e.get("aliases") or {}).get(lang) or []:
            names.append(str(a.get("value") or ""))
    return [n for n in names if n]


_TYPE_WORDS = (
    (r"(?:^|\W)(?:شركة|شركه|company|corporation|inc|ltd|corp|بيزنس)(?:$|\W)",
     r"company|corporation|business|manufacturer|enterprise|brand|شركة|شركه|مؤسسة|موسسه|علامة تجارية"),
    (r"(?:^|\W)(?:مدينة|مدينه|city of)(?:$|\W)", r"city|town|capital|municipal|مدينة|مدينه|عاصمة"),
    (r"(?:^|\W)(?:فيلم|movie|film)(?:$|\W)", r"film|movie|فيلم"),
)


def _type_pattern(claim: str):
    n = norm(claim)
    for cue, desc in _TYPE_WORDS:
        if re.search(cue, n):
            return re.compile(desc, re.I)
    return None


def _lookup_entity(candidate: str, claim: str, fetcher, lang: str) -> list[Source]:
    primary = "ar" if has_arabic(candidate) else ("en" if re.search(r"[A-Za-z]", candidate) else
                                                   ("ar" if lang == "ar" else "en"))
    secondary = "en" if primary == "ar" else "ar"

    first = _safe(lambda: _wiki_search(fetcher, candidate, primary), [])
    matches = _safe(lambda: _wd_search(fetcher, candidate, primary), [])

    # Retry with individual words when a phrase names no entity (e.g. «باريس عاصمة فرنسا»).
    if not matches and not first and len(candidate.split()) > 1:
        for word in candidate.split()[:2]:
            sub_first = _safe(lambda word=word: _wiki_search(fetcher, word, primary), [])
            sub_matches = _safe(lambda word=word: _wd_search(fetcher, word, primary), [])
            if sub_first or sub_matches:
                first, matches, candidate = sub_first, sub_matches, word
                break

    page_ids = [_qid(p) for p in first if _qid(p) and _name_matches(candidate, _page_names(p, primary))]
    wd_ids = [m["id"] for m in matches]
    exact_wd = [m["id"] for m in matches if norm(str(m.get("label") or "")) == norm(candidate)
                or norm(str((m.get("match") or {}).get("text") or "")) == norm(candidate)]

    # When the user names the kind of entity («شركة آبل», "Apple Inc."), prefer that kind.
    typ = _type_pattern(claim)
    preferred_typed: list[str] = []
    if typ:
        for m in matches:
            if (m["id"] in exact_wd or _name_matches(candidate, [str(m.get("label") or "")])) and typ.search(
                norm(str(m.get("description") or ""))
            ):
                preferred_typed.append(m["id"])
        if not preferred_typed:
            for pg in first:
                first_sentence = " ".join(fact_check._sentences(_clean(pg.get("extract", "")))[:1])
                if _qid(pg) and _qid(pg) in page_ids and typ.search(norm(first_sentence)):
                    preferred_typed.append(_qid(pg))

    # Link Wikipedia and Wikidata to the same entity. Prefer a Wikipedia title match that Wikidata also returned.
    chosen = preferred_typed[0] if preferred_typed else ""
    for q in ([] if chosen else page_ids):
        if q in wd_ids:
            chosen = q
            break
    if not chosen:
        for q in page_ids[:1]:
            chosen = q
    if not chosen and exact_wd:
        chosen = exact_wd[0]
    if not chosen and wd_ids:
        chosen = wd_ids[0]
    if not chosen and first:
        chosen = _qid(first[0])

    want_population = bool(re.search(r"سكان|نسمة|population|residents|inhabitants", norm(claim)))
    alternatives = [m["id"] for m in matches if want_population and m["id"] != chosen and m["id"] in exact_wd][:2]
    entities = _safe(lambda: _wd_entities(fetcher, [chosen] + alternatives), {}) if chosen else {}
    entity = entities.get(chosen) or {}
    if want_population and entity and not (entity.get("claims") or {}).get("P1082"):
        for alt in alternatives:
            other = entities.get(alt) or {}
            if (other.get("claims") or {}).get("P1082"):
                chosen, entity = alt, other
                break

    second_query = ""
    if entity:
        second_query = _label(entity, "labels", secondary) or str(
            ((entity.get("sitelinks") or {}).get(f"{secondary}wiki") or {}).get("title") or "")
    if not second_query:
        for p in first:
            if not chosen or _qid(p) == chosen:
                second_query = _linked_title(p, secondary)
                if second_query:
                    break
    if not second_query:
        second_query = candidate
    second = _safe(lambda: _wiki_search(fetcher, second_query, secondary), [])

    # If the primary Wikipedia was down, the second one can still identify the entity for Wikidata.
    if not entity and second:
        for p in second:
            q = _qid(p)
            if q and q != chosen:
                entity = (_safe(lambda q=q: _wd_entities(fetcher, [q]), {}) or {}).get(q) or {}
                if entity:
                    chosen = q
                break

    names = [candidate] + (_entity_names(entity) if entity else [])
    alias_names: list[str] = []
    for n in names[:3] + [_strip_suffix(x) for x in names[:3]]:
        if n and n not in alias_names:
            alias_names.append(n)

    out: list[Source] = []
    ordered = [(primary, first), (secondary, second)]
    ordered.sort(key=lambda x: 0 if x[0] == lang else 1)
    for wl, pages in ordered:
        selected = []
        if chosen:
            selected = [p for p in pages if _qid(p) == chosen]
        if not selected:
            # Legacy responses or pages without a Wikidata item: use pages whose title names the entity.
            selected = [p for p in pages if not _qid(p) and any(_name_matches(n, [str(p.get("title") or "")])
                                                                for n in alias_names)]
        if not selected and not chosen:
            selected = pages[:1]
        for p in selected[:1]:
            raw = _clean(p.get("extract", ""))
            if not raw:
                continue
            title = str(p.get("title") or "")
            url = p.get("fullurl") or f"https://{wl}.wikipedia.org/wiki/{quote(title)}"
            out.append(Source(f"Wikipedia ({wl}): {title}", "url", relevant_excerpt(raw, claim), "", url,
                              aliases=tuple(alias_names)))

    if entity:
        text = _strip_ids(wikidata_text(entity))
        if text:
            out.append(Source(f"Wikidata: {chosen}", "url", text, "",
                              f"https://www.wikidata.org/wiki/{chosen}", aliases=tuple(alias_names)))
    elif chosen:
        for m in matches:
            if m.get("id") == chosen:
                text = _clean(f"{m.get('label', '')}: {m.get('description', '')}", 1000)
                if text.strip(": "):
                    out.append(Source(f"Wikidata: {chosen}", "url", text, "",
                                      f"https://www.wikidata.org/wiki/{chosen}", aliases=tuple(alias_names)))
    return out


def _strip_suffix(name: str) -> str:
    return re.sub(r"\s+(?:Inc\.?|Ltd\.?|Corp\.?|Corporation)$", "", name or "", flags=re.I).strip()


def encyclopedia(claim: str, fetcher, *, lang: str = "ar") -> list[Source]:
    """Fetch Arabic Wikipedia, English Wikipedia and Wikidata evidence for the entities in a claim."""
    if fetcher is None:
        return []
    out: list[Source] = []
    seen: set[str] = set()
    for part in lookup_parts(claim)[:3]:
        cands = entity_candidates(part, limit=3)
        if not cands:
            continue
        # Prefer the first segment (usually the subject); try the next only if the first finds nothing.
        found: list[Source] = []
        for cand in cands[:2]:
            found = _lookup_entity(cand, part, fetcher, lang)
            if found:
                break
        for s in found:
            if s.url not in seen:
                seen.add(s.url)
                out.append(s)
    return out
