"""Claim check when DuckDuckGo blocks the server (30 Dec 2026): «تحقق من أن آبل تأسست سنة 1976» came back «بلا مصدر».
Wikipedia alone is one domain, and a Wikidata search for the whole keyword line found nothing; a Wikidata description has
no year anyway. Now Wikidata is searched by the Wikipedia title and its dated properties (P571 ...) become text."""
from urllib.parse import parse_qs, urlsplit

from calibrated_assistant import fact_check, web_eyes

EXTRACT = ("أبل هي شركة تقنية أمريكية مقرها كوبرتينو. تأسست الشركة في 1 أبريل 1976 على يد ستيف جوبز وستيف وزنياك.")


class Wiki:
    def __init__(self, inception="+1976-04-01T00:00:00Z"):
        self.urls, self.inception = [], inception

    def get_json(self, url):
        self.urls.append(url)
        q = parse_qs(urlsplit(url).query)
        if "wikidata" in url and q.get("action") == ["wbsearchentities"]:
            return {"search": [{"id": "Q312", "label": "أبل", "description": "شركة تكنولوجيا أمريكية"}]} \
                if q.get("search") == ["أبل"] else {"search": []}
        if "wikidata" in url and q.get("action") == ["wbgetentities"]:
            return {"entities": {"Q312": {"claims": {"P571": [{"mainsnak": {"datavalue": {"value": {"time": self.inception}}}}]}}}}
        if "ar.wikipedia" in url and q.get("list") == ["search"]:
            return {"query": {"search": [{"title": "أبل"}]}}
        if "ar.wikipedia" in url:
            return {"query": {"pages": {"1": {"title": "أبل", "extract": EXTRACT, "fullurl": "https://ar.wikipedia.org/wiki/x"}}}}
        return {}


def blocked(url, **kw):
    return 202, "text/html", b"<html>please verify you are human</html>"


def test_wikidata_facts_reads_inception():
    f = Wiki()
    assert web_eyes.wikidata_facts(["Q312"], f, lang="ar") == {"Q312": "تأسست سنة 1976 (1976-04-01)"}
    assert web_eyes.wikidata_facts(["not-an-id"], f) == {}


def test_founding_year_is_proven_from_wikipedia_and_wikidata_when_search_is_blocked():
    r = web_eyes.verify_claim("آبل تأسست سنة 1976", lang="ar", fetcher=blocked, wiki_fetcher=Wiki())
    cv = r.claims[0]
    assert cv.status == fact_check.PROVEN, web_eyes.render_verification(r)
    assert {c.domain for c in cv.citations} == {"wikipedia.org", "wikidata.org"}


def test_wrong_year_is_never_proven_and_blocked_search_is_said():
    r = web_eyes.verify_claim("آبل تأسست سنة 1980", lang="ar", fetcher=blocked, wiki_fetcher=Wiki())
    assert r.claims[0].status != fact_check.PROVEN
    r = web_eyes.verify_claim("آبل تأسست سنة 1976", lang="ar", fetcher=blocked, wiki_fetcher=Wiki(inception=""))
    assert r.claims[0].status == fact_check.NONE and "حاجب السيرفر" in r.claims[0].note
