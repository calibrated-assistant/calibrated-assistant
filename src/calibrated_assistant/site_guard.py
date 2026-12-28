"""Live site check, backup before any change, instant rollback when it breaks (toolkit batch 3, 28 Dec 2026).

`check_site` reads pages (GET only) and records status, time, size and whether each page still shows a text that must
be there. `guarded_change` is the one way a change runs:

    before = check  ->  backup  ->  change  ->  after = check  ->  broken?  ->  rollback  ->  check again

A page counts as broken when it was up before and is not up after, or when a required text disappears. The steps are
passed in (backup / apply / rollback are functions Allan's approved deploy script provides, e.g. vps/safe-update.sh);
this module itself never changes a site, never deploys and never touches DNS. Standard library only.
"""
from __future__ import annotations

import hashlib
import time
import urllib.request
from dataclasses import dataclass, field


@dataclass
class PageState:
    url: str
    status: int
    ms: int
    size: int
    digest: str
    has_required: bool
    error: str = ""

    @property
    def up(self) -> bool:
        return 200 <= self.status < 400 and not self.error


def fetch(url: str, timeout: float = 20.0) -> tuple[int, bytes]:
    if not url.startswith("https://"):
        raise ValueError("https only")
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "othman-site-check"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:      # noqa: S310 (https only)
            return r.status, r.read(2_000_000)
    except urllib.error.HTTPError as e:
        return e.code, b""


def check_site(pages: dict[str, str], fetcher=fetch, clock=time.monotonic) -> list[PageState]:
    """pages: {url: text that must appear ("" for none)}."""
    out = []
    for url, must in pages.items():
        t0 = clock()
        try:
            status, body = fetcher(url)
            err = ""
        except Exception as e:                       # network trouble is a finding, not a crash
            status, body, err = 0, b"", type(e).__name__
        text = body.decode("utf-8", errors="replace")
        out.append(PageState(url, status, int((clock() - t0) * 1000), len(body), hashlib.sha256(body).hexdigest()[:12],
                             (must in text) if must else True, err))
    return out


def broken(before: list[PageState], after: list[PageState]) -> list[str]:
    prev = {p.url: p for p in before}
    bad = []
    for a in after:
        b = prev.get(a.url)
        if b is None:
            continue
        if b.up and not a.up:
            bad.append(f"{a.url}: was {b.status}, now {a.status or a.error}")
        elif b.has_required and not a.has_required:
            bad.append(f"{a.url}: required text missing")
    return bad


@dataclass
class ChangeResult:
    applied: bool
    rolled_back: bool
    broken: list[str] = field(default_factory=list)
    backup: str = ""
    log: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.applied and not self.broken


def guarded_change(pages: dict[str, str], *, backup, apply, rollback, fetcher=fetch, approved: bool) -> ChangeResult:
    """Run one change under the guard. `approved` must be Allan's explicit yes for THIS change: without it nothing runs."""
    res = ChangeResult(False, False)
    if not approved:
        res.log.append("not approved: nothing ran")
        return res
    before = check_site(pages, fetcher)
    res.log.append("before: " + ", ".join(f"{p.url} {p.status}" for p in before))
    res.backup = str(backup())
    if not res.backup:
        res.log.append("backup failed: change not applied")
        return res
    res.log.append(f"backup: {res.backup}")
    try:
        apply()
        res.applied = True
    except Exception as e:
        res.log.append(f"apply failed: {type(e).__name__}")
    after = check_site(pages, fetcher)
    res.broken = broken(before, after) if res.applied else ["apply failed"]
    if res.broken:
        rollback(res.backup)
        res.rolled_back = True
        again = check_site(pages, fetcher)
        res.log.append("after rollback: " + ", ".join(f"{p.url} {p.status}" for p in again))
    return res


def render(states: list[PageState], lang: str = "ar") -> str:
    out = []
    for s in states:
        mark = "✅" if s.up and s.has_required else "⚠️"
        req = "" if s.has_required else (" — النص المطلوب مش موجود" if lang == "ar" else " — required text missing")
        out.append(f"{mark} {s.url} — {s.status or s.error} — {s.ms}ms — {s.size} بايت{req}")
    return "\n".join(out)
