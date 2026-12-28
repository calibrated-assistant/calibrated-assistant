"""Toolkit batch 3 (28 Dec 2026): code, GitHub (read only), live site guard, files without deleting.
Acceptance: a known bug fixed and tested, without breaking the live site (the guard rolls back a breaking change)."""
import ast
import zipfile
from pathlib import Path

import pytest

from calibrated_assistant import answer_rules, file_tools as ft, github_read as gh, site_guard as sg
from calibrated_assistant import persistent_memory as pm

SRC = Path(__file__).resolve().parents[1] / "src" / "calibrated_assistant"

# ---------------------------------------------------------------- acceptance: the known bug (live reply, 28 Dec)

LIVE = ("أرقام ميزان حسب آخر تقرير يوم 27/12/2026:\n1. عدد الأسئلة التي تم حسمها (resolved) = 50.\n"
        "2. نسبة التغطية (coverage) = 36 %.\n"
        "المصدر: تقرير عثمان اليومي 27/12/2026 (نسخة 1.2) مع فحص حي لجواز ميزان الساعة 23:16 بتوقيت القدس.\n"
        "تعارض غير محسوم من مصدر حي: الذاكرة (memory/projects/qants-mizan.md، بتاريخ 27/12/2026): انبعت 60، انحسم 50 "
        "مقابل المكتبة: انبعت 50، انحسم 39. لم يُفحص مصدر حي، فتم ترجيح ملف الذاكرة الأحدث على درس المكتبة.\n"
        "(ثقة 70٪)")


def test_known_bug_a_memory_check_is_not_called_live():
    out, _ = answer_rules.apply_all("شو أرقام ميزان: كم توقع انحسم وكم التغطية؟", LIVE, "", lang="ar")
    assert "فحص حي" not in out
    assert "مع فحص مسجّل بالذاكرة لجواز ميزان الساعة 23:16" in out
    assert "لم يُفحص مصدر حي" in out                          # the honest line stays
    assert "50" in out and "36" in out and "70٪" in out       # figures, conflict and cap untouched


def test_negated_live_phrases_are_untouched():
    t = "ما فحصت مصدر حي بهالرد، ولم يتم فحص حي للجواز."
    assert pm.sanitize_false_live_source_claims("ما فحصت مصدر حي بهالرد.") == "ما فحصت مصدر حي بهالرد."
    assert "لم يتم فحص حي" in pm.sanitize_false_live_source_claims(t)


def test_buttons_with_their_own_reason_and_source_are_kept():
    reply = ("PR #11 جاهز للمراجعة.\n\n◉ ادمج | السبب: الفحوصات ناجحة | المصدر: GitHub 27/12/2026\n"
             "◉ استنى | السبب: لسا ما راجعت | المصدر: PR #11\n\n⚖️ ثقة 66٪")
    assert answer_rules.require_sourced_options(reply) == reply
    bare = "PR #11 جاهز.\n\n◉ ادمج\n◉ استنى\n\n⚖️ ثقة 66٪"
    assert "شلت أزرار القرار" in answer_rules.require_sourced_options(bare)


# ---------------------------------------------------------------- acceptance: without breaking the live site

class FakeSite:
    def __init__(self):
        self.version, self.pages = "v1", {"https://qants.fyi/": "QANTS Mizan", "https://qants.fyi/diwan": "Diwan"}

    def fetch(self, url):
        if self.version == "broken" and url.endswith("/diwan"):
            return 500, b""
        return 200, (self.pages[url] + " " + self.version).encode()


def test_guard_rolls_back_a_change_that_breaks_a_page():
    site, calls = FakeSite(), []
    res = sg.guarded_change(
        {u: t for u, t in site.pages.items()}, fetcher=site.fetch, approved=True,
        backup=lambda: calls.append("backup") or "backup-v1",
        apply=lambda: setattr(site, "version", "broken"),
        rollback=lambda b: calls.append(f"rollback {b}") or setattr(site, "version", "v1"))
    assert res.applied and res.rolled_back and res.broken == ["https://qants.fyi/diwan: was 200, now 500"]
    assert calls == ["backup", "rollback backup-v1"] and site.version == "v1"
    assert all(s.up for s in sg.check_site(site.pages, site.fetch))


def test_guard_keeps_a_good_change_and_needs_approval():
    site = FakeSite()
    res = sg.guarded_change(site.pages, fetcher=site.fetch, approved=True, backup=lambda: "b",
                            apply=lambda: setattr(site, "version", "v2"), rollback=lambda b: None)
    assert res.ok and not res.rolled_back
    site.version = "v1"
    res = sg.guarded_change(site.pages, fetcher=site.fetch, approved=False, backup=lambda: "b",
                            apply=lambda: setattr(site, "version", "x"), rollback=lambda b: None)
    assert not res.applied and site.version == "v1"


def test_guard_never_applies_without_a_backup():
    site = FakeSite()
    res = sg.guarded_change(site.pages, fetcher=site.fetch, approved=True, backup=lambda: "",
                            apply=lambda: setattr(site, "version", "x"), rollback=lambda b: None)
    assert not res.applied and site.version == "v1"


def test_missing_required_text_counts_as_broken():
    before = [sg.PageState("u", 200, 1, 10, "a", True)]
    after = [sg.PageState("u", 200, 1, 10, "b", False)]
    assert sg.broken(before, after) == ["u: required text missing"]


# ---------------------------------------------------------------- GitHub, read only

def test_github_reader_is_get_only_and_summarises_ci():
    seen = []

    def get(url):
        seen.append(url)
        if url.endswith("/pulls?state=open&per_page=20"):
            return [{"number": 50, "title": "Toolkit", "draft": True, "state": "open", "merged_at": None,
                     "head": {"sha": "f70bf4f50e400cfc"}, "html_url": "https://github.com/x/y/pull/50"}]
        if "/check-runs" in url:
            return {"check_runs": [{"name": "tests", "status": "completed", "conclusion": "success"},
                                   {"name": "lint", "status": "completed", "conclusion": "failure"},
                                   {"name": "build", "status": "in_progress"}]}
        raise AssertionError(url)
    r = gh.GithubReader(get=get, token="")
    prs = r.pulls("calibrated-assistant", "calibrated-assistant")
    assert prs[0].state == "draft" and prs[0].checks == {"success": 1, "failure": 1, "pending": 1,
                                                         "names_failed": ["lint"]}
    out = gh.render_pulls(prs)
    assert "1 فاشل" in out and "lint" in out and "بإيد علان" in out
    with pytest.raises(gh.GithubError):
        r.pulls("bad/owner", "x")


def test_github_module_has_no_write_call():
    tree = ast.parse((SRC / "github_read.py").read_text(encoding="utf-8"))
    methods = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and n.value.upper() in ("POST", "PUT", "PATCH", "DELETE")}
    assert methods == set()
    with pytest.raises(gh.GithubError):
        gh.urllib_get("https://evil.example/repos/x/y")


# ---------------------------------------------------------------- files, never deleting

def test_organise_plan_apply_and_undo(tmp_path):
    for n in ("Report Final.PDF", "sales dec.csv", "photo.jpg", "notes.md", "x.unknown"):
        (tmp_path / n).write_text(n, encoding="utf-8")
    plan = ft.plan_organise(tmp_path)
    assert ("Report Final.PDF", "documents/Report-Final.pdf") in plan and ("sales dec.csv", "sheets/sales-dec.csv") in plan
    with pytest.raises(ft.FileToolError):
        ft.apply_plan(tmp_path, plan, approved=False)
    man = ft.apply_plan(tmp_path, plan, approved=True)
    assert (tmp_path / "images" / "photo.jpg").is_file() and not (tmp_path / "photo.jpg").exists()
    assert ft.undo(tmp_path, man) == 5 and (tmp_path / "photo.jpg").is_file()
    with pytest.raises(ft.FileToolError):
        ft.apply_plan(tmp_path, [("notes.md", "../escape.md")], approved=True)


def test_backup_compress_and_convert_never_overwrite(tmp_path):
    d = tmp_path / "shop"
    d.mkdir()
    (d / "orders.csv").write_text("order_id,total\nA1,200\n", encoding="utf-8")
    (d / "legacy.txt").write_bytes("مرحبا".encode("cp1256"))
    z = ft.backup(d)
    assert z.parent.name == "backups" and zipfile.ZipFile(z).namelist() == ["legacy.txt", "orders.csv"]
    x = ft.convert(d / "orders.csv", "xlsx")
    assert x.suffix == ".xlsx" and (d / "orders.csv").is_file()
    with pytest.raises(ft.FileToolError):
        ft.convert(d / "orders.csv", "xlsx")
    u = ft.convert(d / "legacy.txt", "utf8")
    assert u.read_text(encoding="utf-8") == "مرحبا"
    c = ft.compress([d / "orders.csv"], tmp_path / "o.zip")
    with pytest.raises(ft.FileToolError):
        ft.compress([d / "orders.csv"], c)


def test_no_function_in_file_tools_deletes():
    src = (SRC / "file_tools.py").read_text(encoding="utf-8")
    for bad in ("unlink(", "rmtree", "os.remove", "rmdir(", ".write_bytes(b\"\")"):
        assert bad not in src
