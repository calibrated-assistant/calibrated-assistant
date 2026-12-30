"""Web eyes (30 Dec 2026): Wikipedia / Wikidata over the GET allowlist, Tavily only with a key, results as Sources."""
from urllib.parse import parse_qs, urlsplit

from calibrated_assistant import fact_check, web_eyes
from calibrated_assistant.webtool import check_url


class FakeFetcher:
    def __init__(self):
        self.urls = []

    def get_json(self, url):
        check_url(url)                       # every outside read must pass the real allowlist
        self.urls.append(url)
        q = parse_qs(urlsplit(url).query)
        if "wikidata" in url:
            return {"search": [{"id": "Q90", "label": "Paris", "description": "capital of France"}]}
        if q.get("list") == ["search"]:
            return {"query": {"search": [{"title": "Paris"}]}}
        return {"query": {"pages": {"1": {"title": "Paris", "fullurl": "https://en.wikipedia.org/wiki/Paris",
                                          "extract": "Paris has a population of 2,102,650 <b>residents</b>."}}}}


def test_off_by_default_and_nothing_leaves_the_machine():
    f = FakeFetcher()
    assert web_eyes.sources_for(["Paris has 2,102,650 residents"], f, env={}) == [] and f.urls == []


def test_only_keywords_leave_never_the_whole_line():
    line = "Our secret client Acme paid 4,500 for the Paris office on 12 Dec, keep this private"
    q = web_eyes.query_for(line)
    assert len(q.split()) <= 8 and q != line


def test_wikipedia_and_wikidata_become_url_sources_and_feed_the_checker():
    f = FakeFetcher()
    src = web_eyes.sources_for(["Paris has 2,102,650 residents"], f, env={"OTHMAN_WEB_EYES": "1"})
    kinds = {(s.kind, s.url) for s in src}
    assert ("url", "https://en.wikipedia.org/wiki/Paris") in kinds and ("url", "https://www.wikidata.org/wiki/Q90") in kinds
    assert all("<b>" not in s.text for s in src)
    res = fact_check.check_report("Paris has 2,102,650 residents.", src)
    assert fact_check.summary(res)["counts"][fact_check.PROVEN] >= 1


def test_tavily_needs_a_key_and_its_results_are_claims():
    calls = []

    def post(url, body, headers):
        calls.append((url, body, headers))
        return {"results": [{"title": "Some blog", "url": "https://blog.example/x", "content": "Paris has 3 million.",
                             "published_date": "2026-12-01"}]}
    assert web_eyes.tavily("paris population", post=post, key="") == [] and calls == []
    out = web_eyes.tavily("paris population", post=post, key="tvly-test")
    assert out[0].kind == "claim" and out[0].date == "2026-12-01"
    assert calls[0][0] == web_eyes.TAVILY_URL and calls[0][2]["Authorization"] == "Bearer tvly-test"
    assert calls[0][1]["query"] == "paris population"


def test_a_failing_lookup_never_breaks_the_check():
    class Broken:
        def get_json(self, url):
            raise RuntimeError("down")
    assert web_eyes.sources_for(["Paris 2,102,650"], Broken(), env={"OTHMAN_WEB_EYES": "1"}) == []


def test_text_is_capped():
    assert len(web_eyes._clean("x " * 5000)) <= web_eyes.MAX_TEXT
