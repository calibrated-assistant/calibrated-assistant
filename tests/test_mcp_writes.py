"""MCP write tools, HTTP write gate, and source-grounded othman_ask."""
import json
from pathlib import Path

import pytest

from calibrated_assistant.books import Library
from calibrated_assistant.notes import AuditLog, Notes
from tests.test_mcp_server import LlmFake, WRITE_NAMES, call, make, rpc


class GroundedFake(LlmFake):
    """Answers both the calibrated yes/no path and the grounded-source path."""

    def __init__(self, first=("yes", 0.9), rationale="because reasons", *, grounded=None):
        super().__init__(first, rationale)
        self.grounded = grounded or {
            "answer": "The capital of Arboria is Oakhaven.",
            "confidence": 0.93,
            "enough": True,
            "citations": [],
        }
        self.last_user = ""

    def complete_json(self, system, user, max_tokens=700):
        self.last_user = user
        payload = dict(self.grounded)
        # fill a citation from the excerpt header if the test did not pin one
        if not payload.get("citations"):
            for line in user.splitlines():
                if line.startswith("[") and "id=" in line:
                    # [title | locator | id=...]
                    try:
                        body = line.strip()[1:-1]
                        title, locator, idpart = [p.strip() for p in body.split("|")]
                        payload["citations"] = [{"book_id": idpart.split("=", 1)[1], "locator": locator}]
                    except Exception:
                        pass
                    break
        return json.dumps(payload)


def _wired(tmp_path, model=None, **kw):
    lib = Library(tmp_path / "books")
    notes = Notes(tmp_path / "notes.sqlite3")
    audit = AuditLog(tmp_path / "audit.jsonl")
    src = tmp_path / "Othman" / "sources"
    src.mkdir(parents=True, exist_ok=True)
    d, svc = make(model or GroundedFake(), library=lib, notes=notes, audit=audit, sources_root=src, **kw)
    return d, svc, src


def test_add_list_remove_inline_source_and_audit(tmp_path):
    d, svc, _ = _wired(tmp_path)
    text = ("Arboria is a small highland kingdom. Its capital city is Oakhaven, founded in the year 412. "
            "The river Lynne runs through the market district.")
    err, out, _ = call(d, "othman_add_source", {"title": "The Arboria Gazetteer", "text": text})
    assert not err and out["ok"] and out["origin"] == "claude" and out["chunks"] >= 1
    sid = out["id"]
    err, listing, _ = call(d, "othman_list_sources")
    assert not err and listing["count"] == 1 and listing["sources"][0]["id"] == sid
    assert "Othman" in listing["sources_folder"] or listing["sources_folder"]
    log = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "add_source" in log and "claude" in log and sid in log
    err, gone, _ = call(d, "othman_remove_source", {"id": sid})
    assert not err and gone["removed"] == sid
    assert call(d, "othman_list_sources")[1]["count"] == 0
    assert "remove_source" in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")


def test_add_source_from_file_inside_folder_and_rejects_escape(tmp_path):
    d, svc, src = _wired(tmp_path)
    f = src / "arboria.md"
    f.write_text("Arboria's capital is Oakhaven. " * 8, encoding="utf-8")
    err, out, _ = call(d, "othman_add_source", {"path": "arboria.md", "title": "Arboria notes"})
    assert not err and out["ok"] and out["kind"] in ("md", "txt")
    # absolute path inside the folder also works
    f2 = src / "more.txt"
    f2.write_text("The river Lynne is the longest in Arboria. " * 5, encoding="utf-8")
    err, out2, _ = call(d, "othman_add_source", {"path": str(f2)})
    assert not err and out2["ok"]
    # escape
    outside = tmp_path / "secret.md"
    outside.write_text("do not ingest " * 10, encoding="utf-8")
    err, out, _ = call(d, "othman_add_source", {"path": str(outside)})
    assert err and "outside" in out["error"]
    err, out, _ = call(d, "othman_add_source", {"path": "../secret.md"})
    assert err and "outside" in out["error"]
    # both text and path
    err, out, _ = call(d, "othman_add_source", {"title": "x", "text": "y" * 30, "path": "arboria.md"})
    assert err and "either" in out["error"]
    # missing title on text
    err, out, _ = call(d, "othman_add_source", {"text": "y" * 30})
    assert err and "title" in out["error"]


def test_add_source_refuses_secrets_and_does_not_store_them(tmp_path):
    d, _, _ = _wired(tmp_path)
    fake = "gsk_" + "D" * 24
    err, out, _ = call(d, "othman_add_source", {"title": "keys", "text": f"the key is {fake} and it is long enough."})
    assert err and "secret" in out["error"]
    assert call(d, "othman_list_sources")[1]["count"] == 0
    # nothing in the audit that still contains the raw key
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8") if (tmp_path / "audit.jsonl").exists() else ""
    assert fake not in raw


def test_remember_update_forget_and_memory_lists_facts(tmp_path):
    d, _, _ = _wired(tmp_path)
    err, out, _ = call(d, "othman_remember", {"fact": "Allan prefers Levantine Arabic.", "topic": "prefs"})
    assert not err and out["ok"] and out["origin"] == "claude" and out["id"]
    nid = out["id"]
    err, mem, _ = call(d, "othman_memory")
    assert not err and mem["facts_count"] == 1 and mem["facts"][0]["id"] == nid
    err, upd, _ = call(d, "othman_update_memory", {"id": nid, "fact": "Allan prefers Palestinian Levantine Arabic."})
    assert not err and "Palestinian" in upd["fact"]
    err, gone, _ = call(d, "othman_forget", {"id": nid})
    assert not err and gone["forgotten"] == nid
    assert call(d, "othman_memory")[1]["facts_count"] == 0
    fake = "gsk_" + "E" * 24
    err, out, _ = call(d, "othman_remember", {"fact": f"token {fake} stored"})
    assert err and "secret" in out["error"]


def test_http_disables_write_tools_unless_flag(tmp_path):
    d, _, _ = _wired(tmp_path, allow_write=False)
    names = {t["name"] for t in rpc(d, "tools/list")["result"]["tools"]}
    assert names.isdisjoint(WRITE_NAMES)
    # tools/call on an unknown name is -32602 (not isError)
    r = rpc(d, "tools/call", {"name": "othman_remember", "arguments": {"fact": "this must be refused"}})
    assert r["error"]["code"] == -32602
    # even if somehow called, the dispatcher would refuse
    d2, _, _ = _wired(tmp_path, allow_write=True)
    d2.allow_write = False
    # still in tool_names; the inner gate should fire
    d2.tool_names.add("othman_remember")
    err, out, _ = call(d2, "othman_remember", {"fact": "should hit the disable gate if listed"})
    assert err and "disabled" in out["error"]


def test_ask_answers_from_local_source_with_citation(tmp_path):
    model = GroundedFake()
    d, _, _ = _wired(tmp_path, model=model)
    text = ("Arboria is a small highland kingdom. Its capital city is Oakhaven, founded in the year 412. "
            "The river Lynne runs through the market district of Oakhaven.")
    assert not call(d, "othman_add_source", {"title": "The Arboria Gazetteer", "text": text, "source_kind": "url",
                                             "source_url": "https://example.org/arboria"})[0]
    err, out, _ = call(d, "othman_ask", {"statement": "What is the capital of Arboria?"})
    assert not err and out["mode"] == "source" and out["answer"] == "source"
    assert out["confidence"] == 0.93 and out["confidence"] <= 0.95
    assert out["citations"] and "Oakhaven" in out["text"]
    assert "Arboria" in model.last_user and "Oakhaven" in model.last_user


def test_ask_idk_when_source_is_not_enough(tmp_path):
    model = GroundedFake(grounded={"answer": "I don't know", "confidence": 0.5, "enough": False, "citations": []})
    d, _, _ = _wired(tmp_path, model=model)
    text = ("Arboria is a small highland kingdom. Its capital city is Oakhaven, founded in the year 412. "
            "The river Lynne runs through the market district.")
    assert not call(d, "othman_add_source", {"title": "The Arboria Gazetteer", "text": text})[0]
    err, out, _ = call(d, "othman_ask", {"statement": "What is the population of Tokyo in 2020?"})
    # Tokyo may not hit BM25 >= 2.0 against an Arboria text, in which case we fall through
    # so also ask a question that shares words but is not in the book.
    if out.get("mode") != "source":
        err, out, _ = call(d, "othman_ask", {"statement": "What is the population of Oakhaven in Arboria?"})
    assert not err and out["mode"] == "source" and out["answer"] == "idk" and out["confidence"] is None and out["idk"] is True


def test_ask_falls_back_to_calibrated_yes_no_when_sources_do_not_match(tmp_path):
    d, _, _ = _wired(tmp_path, model=GroundedFake(first=("yes", 0.9)))
    text = ("A baking recipe: mix two cups of flour with one cup of water and a pinch of salt, then knead. " * 3)
    assert not call(d, "othman_add_source", {"title": "Bread notes", "text": text})[0]
    err, out, _ = call(d, "othman_ask", {"statement": "Venus is hotter than Mercury."})
    assert not err
    assert out.get("mode") != "source"
    assert out["answer"] == "yes" and out["confidence"] > 0.5


def test_about_reports_write_flag_and_how_to_teach(tmp_path):
    d, _, src = _wired(tmp_path, allow_write=True)
    err, out, _ = call(d, "othman_about")
    assert not err and out["writes_enabled"] is True and out["read_only"] is False
    assert "othman_add_source" in out["tools"] and "othman_add_source" in out["how_to_teach"]
    assert str(src) == out["sources_folder"]
    d2, _, _ = _wired(tmp_path, allow_write=False)
    err, out, _ = call(d2, "othman_about")
    assert out["writes_enabled"] is False and "othman_add_source" not in out["tools"]


def test_writes_enabled_helper():
    from calibrated_assistant.mcp_server import writes_enabled, WRITE_ENV
    assert writes_enabled({}) is False
    assert writes_enabled({WRITE_ENV: "1"}) is True
    assert writes_enabled({WRITE_ENV: "true"}) is True
    assert writes_enabled({WRITE_ENV: "0"}) is False


def test_no_ledger_submission_tool_exists():
    from calibrated_assistant import mcp_server as ms
    names = {t["name"] for t in ms.TOOLS} | {t["name"] for t in ms.WRITE_TOOLS}
    assert "mizan_check" not in names
    blob = json.dumps(ms.TOOLS + ms.WRITE_TOOLS).lower()
    assert "submit_answer" not in blob and "mizan_check" not in blob
