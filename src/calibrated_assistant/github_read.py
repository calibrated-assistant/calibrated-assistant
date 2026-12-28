"""Read-only GitHub for Othman (toolkit batch 3, Allan's request 28 Dec 2026).

Repositories, issues, pull requests and their CI checks, through the REST API with GET only. There is no function
here that merges, comments, approves, pushes, re-runs or deletes: those are Allan's gates, and a test enforces that
this module never builds a non-GET request. A token is optional (OTHMAN_GITHUB_TOKEN, a fine-grained READ-ONLY token);
it is sent only to api.github.com and never logged or returned.

Standard library only (urllib), so it runs on the PC and the server with nothing installed.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass

API = "https://api.github.com"
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")


class GithubError(RuntimeError):
    pass


def _check(owner: str, repo: str) -> None:
    if not (_NAME.match(owner or "") and _NAME.match(repo or "")):
        raise GithubError("bad owner/repo name")


def urllib_get(url: str, token: str | None = None, timeout: float = 20.0):
    """GET only. Returns parsed JSON."""
    if not url.startswith(API + "/"):
        raise GithubError("only api.github.com is read")
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/vnd.github+json",
                                                             "User-Agent": "othman-readonly"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310 (fixed https host)
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise GithubError(f"http:{e.code}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise GithubError(f"network:{type(e).__name__}") from None


@dataclass
class PrSummary:
    number: int
    title: str
    state: str           # open | draft | merged | closed
    head_sha: str
    url: str
    checks: dict         # {"success": n, "failure": n, "pending": n, "names_failed": [...]}


class GithubReader:
    def __init__(self, get=None, token: str | None = None):
        self._token = token if token is not None else os.environ.get("OTHMAN_GITHUB_TOKEN") or None
        self._get = get or (lambda url: urllib_get(url, self._token))

    def _g(self, path: str):
        return self._get(API + path)

    def repo(self, owner: str, repo: str) -> dict:
        _check(owner, repo)
        d = self._g(f"/repos/{owner}/{repo}")
        return {k: d.get(k) for k in ("full_name", "private", "default_branch", "open_issues_count", "pushed_at",
                                      "html_url")}

    def issues(self, owner: str, repo: str, state: str = "open", limit: int = 20) -> list[dict]:
        _check(owner, repo)
        rows = self._g(f"/repos/{owner}/{repo}/issues?state={state}&per_page={min(limit, 100)}")
        return [{"number": i["number"], "title": i["title"], "state": i["state"], "url": i["html_url"],
                 "updated": i.get("updated_at", "")} for i in rows if "pull_request" not in i][:limit]

    def checks(self, owner: str, repo: str, sha: str) -> dict:
        _check(owner, repo)
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha or ""):
            raise GithubError("bad sha")
        runs = self._g(f"/repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100").get("check_runs") or []
        out = {"success": 0, "failure": 0, "pending": 0, "names_failed": []}
        for r in runs:
            if r.get("status") != "completed":
                out["pending"] += 1
            elif r.get("conclusion") in ("success", "neutral", "skipped"):
                out["success"] += 1
            else:
                out["failure"] += 1
                out["names_failed"].append(r.get("name", "?"))
        return out

    def pulls(self, owner: str, repo: str, state: str = "open", limit: int = 20) -> list[PrSummary]:
        _check(owner, repo)
        rows = self._g(f"/repos/{owner}/{repo}/pulls?state={state}&per_page={min(limit, 100)}")
        out = []
        for p in rows[:limit]:
            st = "merged" if p.get("merged_at") else ("draft" if p.get("draft") else p.get("state", "?"))
            sha = (p.get("head") or {}).get("sha", "")
            try:
                ck = self.checks(owner, repo, sha) if sha else {}
            except GithubError:
                ck = {}
            out.append(PrSummary(p["number"], p["title"], st, sha[:7], p["html_url"], ck))
        return out


def render_pulls(prs: list[PrSummary], lang: str = "ar") -> str:
    if not prs:
        return "ما في PRs مفتوحة." if lang == "ar" else "No open pull requests."
    lab = {"open": "مفتوح", "draft": "مسودة", "merged": "اندمج", "closed": "مسكّر"}
    out = []
    for p in prs:
        c = p.checks or {}
        ci = ("بلا فحوصات" if not c or not any(c.get(k) for k in ("success", "failure", "pending")) else
              f"الفحوصات: {c['success']} ناجح، {c['failure']} فاشل، {c['pending']} شغّال")
        if c.get("names_failed"):
            ci += " (" + "، ".join(c["names_failed"][:3]) + ")"
        out.append(f"- #{p.number} {p.title} — {lab.get(p.state, p.state)} — {ci}")
    out.append("")
    out.append("الدمج والنشر بإيد علان بس؛ أنا بقرا وبس." if lang == "ar" else "Merging and deploying stay with Allan.")
    return "\n".join(out)
