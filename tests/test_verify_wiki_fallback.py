'''Verification when DuckDuckGo challenges or returns nothing. All HTTP is mocked.'''
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from calibrated_assistant import fact_check, web_eyes
from calibrated_assistant.webtool import PublicFetcher

AR_EXTRACT = (
    "شركة أبل (الإنجليزية: Apple Inc.) هي شركة تقنية أمريكية متعددة الجنسيات متخصصة في الإلكترونيات الاستهلاكية، "
    "البرامج والخدمات عبر الإنترنت ومقرها في كوبرتينو، كاليفورنيا، الولايات المتحدة. "
    "تعد أبل أكبر شركة لتكنولوجيا المعلومات من حيث الإيرادات، وإحدى أكبر شركات التكنولوجيا في العالم. "
    "عملت على تطوير الهواتف والحواسيب والساعات والخدمات الرقمية لملايين المستخدمين حول العالم. "
    "تأسست شركة أبل باسم آبل كومبيوتر كومباني في 1 أبريل 1976 على يد ستيف جوبز وستيف وزنياك. "
    "تم طرح شركة أبل للاكتتاب العام في عام 1980."
)
EN_EXTRACT = (
    "Apple Inc. is an American multinational technology company headquartered in Cupertino, California. "
    "Founded in 1976 as Apple Computer Company by Steve Jobs and Steve Wozniak, it later became a public company."
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def fail(*a, **kw):
        raise AssertionError("unexpected real network access")
    monkeypatch.setattr(web_eyes.sr, "default_fetch", fail)


def wiki(down=(), wrong_wikidata=False):
    calls = []

    def handler(req):
        host = req.url.host
        q = {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()}
        calls.append((host, q))
        if host in down:
            return httpx.Response(404, json={})
        if host in ("ar.wikipedia.org", "en.wikipedia.org"):
            ar = host.startswith("ar.")
            return httpx.Response(200, json={"query": {"pages": {"1": {
                "index": 1,
                "title": "أبل" if ar else "Apple Inc.",
                "fullurl": "https://ar.wikipedia.org/wiki/Apple" if ar else "https://en.wikipedia.org/wiki/Apple_Inc.",
                "extract": AR_EXTRACT if ar else EN_EXTRACT,
                "pageprops": {"wikibase_item": "Q312"},
                "langlinks": [{"lang": "en" if ar else "ar", "*": "Apple Inc." if ar else "أبل"}],
            }}}})
        if host == "www.wikidata.org":
            if q.get("action") == "wbsearchentities":
                return httpx.Response(200, json={"search": [
                    {"id": "Q312", "label": "أبل", "description": "شركة تكنولوجيا أمريكية"}]})
            if q.get("action") == "wbgetentities":
                year = "1977" if wrong_wikidata else "1976"
                return httpx.Response(200, json={"entities": {"Q312": {
                    "labels": {"ar": {"value": "أبل"}, "en": {"value": "Apple Inc."}},
                    "descriptions": {"ar": {"value": "شركة تكنولوجيا أمريكية"}},
                    "sitelinks": {"arwiki": {"title": "أبل"}, "enwiki": {"title": "Apple Inc."}},
                    "claims": {"P571": [{"rank": "normal", "mainsnak": {"datavalue": {
                        "value": {"time": f"+{year}-04-01T00:00:00Z", "precision": 11}}}}]},
                }}})
        raise AssertionError(f"unexpected request {req.url}")

    f = PublicFetcher(transport=httpx.MockTransport(handler), sleep=lambda _: None)
    return f, calls


def ddg(status, body):
    calls = []

    def fetch(url, method="GET", timeout=10.0):
        calls.append(url)
        if "duckduckgo.com" in url:
            return status, "text/html", body
        return 404, "text/plain", ""

    fetch.calls = calls
    return fetch


@pytest.mark.parametrize("status,body,expected", [
    (202, "<html>challenge</html>", "challenge"),
    (200, "<html><div id='anomaly-modal'>Unfortunately, bots use DuckDuckGo too.</div></html>", "challenge"),
    (200, "", "empty"),
    (200, "<html><body>No results found.</body></html>", "empty"),
    (429, "", "blocked"),
    (403, "", "blocked"),
])
def test_ddg_challenge_and_empty_responses_are_detected(status, body, expected):
    assert web_eyes.ddg_response_status(status, body) == (expected, [])
    f = wiki()[0]
    try:
        res = web_eyes.verify_claim("أن آبل تأسست سنة 1976", lang="ar", fetcher=ddg(status, body), wiki_fetcher=f)
        assert res.claims[0].status == fact_check.PROVEN
        text = web_eyes.render_verification(res, lang="ar")
        assert "DuckDuckGo" in text and "كبديل" in text
    finally:
        f.close()


def test_arabic_apple_claim_is_proven_by_wikipedia_and_wikidata_with_relevant_quotes():
    f, calls = wiki()
    try:
        res = web_eyes.verify_claim("أن آبل تأسست سنة 1976", lang="ar", fetcher=ddg(202, "challenge"), wiki_fetcher=f)
    finally:
        f.close()
    cv = res.claims[0]
    assert cv.status == fact_check.PROVEN
    assert cv.independent_support == 2       # ar + en Wikipedia are one source; Wikidata is the second
    assert {c.domain for c in cv.citations} == {"wikipedia.org", "wikidata.org"}
    assert all("1976" in c.snippet for c in cv.citations)
    hosts = [h for h, _ in calls]
    assert "ar.wikipedia.org" in hosts and "en.wikipedia.org" in hosts and "www.wikidata.org" in hosts
    en_queries = [q.get("gsrsearch") for h, q in calls if h == "en.wikipedia.org"]
    assert en_queries == ["Apple Inc."]
    assert "الحكم: مثبت" in web_eyes.render_verification(res)


def test_english_company_name_keeps_its_suffix():
    from calibrated_assistant.wiki_verify import entity_candidates
    assert entity_candidates("Apple Inc. was founded in 1976") == ["Apple Inc"]
    assert entity_candidates("تأسست شركة آبل سنة ١٩٧٦") == ["آبل"]


def test_html_challenge_falls_through_to_lite_and_parses_alternate_markup():
    def fetch(url, method="GET", timeout=10.0):
        if "html.duckduckgo.com" in url:
            return 202, "text/html", "challenge"
        return 200, "text/html", (
            "<table><tr><td><a href='https://www.britannica.com/apple' class='result-link'>Apple</a></td></tr>"
            "<tr><td class='result-snippet'>Apple was <b>founded</b> in 1976.</td></tr></table>"
        )
    hits = web_eyes.ddg_search("Apple", fetcher=fetch)
    assert len(hits) == 1
    assert hits[0].url == "https://www.britannica.com/apple"
    assert hits[0].snippet == "Apple was founded in 1976."


def test_wrong_year_is_a_conflict_and_ipo_year_is_not_support():
    f, _ = wiki()
    try:
        res = web_eyes.verify_claim("آبل تأسست سنة 1980", lang="ar", fetcher=ddg(202, ""), wiki_fetcher=f)
    finally:
        f.close()
    assert res.claims[0].status == fact_check.CONFLICT
    assert res.claims[0].independent_support == 0


def test_wikidata_disagreement_is_reported():
    f, _ = wiki(wrong_wikidata=True)
    try:
        res = web_eyes.verify_claim("آبل تأسست سنة 1976", lang="ar", fetcher=ddg(202, ""), wiki_fetcher=f)
    finally:
        f.close()
    assert res.claims[0].status == fact_check.CONFLICT


def test_only_wikipedia_reachable_is_not_proven():
    f, _ = wiki(down=("www.wikidata.org",))
    try:
        res = web_eyes.verify_claim("أن آبل تأسست سنة 1976", lang="ar", fetcher=ddg(202, ""), wiki_fetcher=f)
    finally:
        f.close()
    cv = res.claims[0]
    assert res.reachable_sources == 1
    assert cv.status == fact_check.NONE
    text = web_eyes.render_verification(res, lang="ar")
    assert "وصلت لمصدر واحد بس (wikipedia.org)" in text
    assert "الحكم: مثبت" not in text


def test_only_wikidata_reachable_english_message():
    f, _ = wiki(down=("ar.wikipedia.org", "en.wikipedia.org"))
    try:
        res = web_eyes.verify_claim("Apple Inc. was founded in 1976", lang="en", fetcher=ddg(200, ""), wiki_fetcher=f)
    finally:
        f.close()
    assert res.claims[0].status == fact_check.NONE
    assert "Only one source was reachable (wikidata.org)" in web_eyes.render_verification(res, lang="en")


def test_wikipedia_other_language_still_works_when_one_is_down():
    f, _ = wiki(down=("ar.wikipedia.org",))
    try:
        res = web_eyes.verify_claim("آبل تأسست سنة 1976", lang="ar", fetcher=ddg(202, ""), wiki_fetcher=f)
    finally:
        f.close()
    assert res.claims[0].status == fact_check.PROVEN
    assert any("en.wikipedia.org" in c.url for c in res.claims[0].citations)


def test_sources_for_numbers_check_uses_both_wikipedias_and_wikidata():
    f, calls = wiki()
    d = ddg(202, "challenge")
    try:
        report = "آبل تأسست 1976 وعدد سكان آبل 5 مليون"
        src = web_eyes.sources_for([report], f, lang="ar", env={"OTHMAN_WEB_EYES": "1"}, web_fetcher=d)
        second = web_eyes.sources_for(["آبل تأسست 1976\nآبل تأسست 1980"], f, lang="ar",
                                      env={"OTHMAN_WEB_EYES": "1"}, web_fetcher=d)
        result = fact_check.check_report(report, src)
    finally:
        f.close()
    assert {urlsplit(s.url).hostname for s in src} == {"ar.wikipedia.org", "en.wikipedia.org", "www.wikidata.org"}
    assert result[0].numbers[0].status == fact_check.PROVEN
    assert second
    assert len(d.calls) == 4     # two reports, each stopped querying DuckDuckGo after the first challenge pair


def test_general_search_falls_back_to_encyclopedias():
    f, calls = wiki()
    try:
        hits = web_eyes.search_web("آبل تأسست 1976", lang="ar", fetcher=ddg(202, ""), wiki_fetcher=f)
    finally:
        f.close()
    assert {h.engine for h in hits} == {"wikipedia", "wikidata"}
    assert any(h.url == "https://en.wikipedia.org/wiki/Apple_Inc." for h in hits)


def test_default_verification_uses_public_wiki_fetcher(monkeypatch):
    f, calls = wiki()
    monkeypatch.setattr(web_eyes, "_default_wiki_fetcher", lambda: f)
    monkeypatch.setattr(web_eyes.sr, "default_fetch", lambda url, method="GET", timeout=10.0: (202, "text/html", b""))
    res = web_eyes.verify_claim("آبل تأسست سنة 1976")
    assert res.claims[0].status == fact_check.PROVEN
    assert calls
