"""A remembered fact that cites a real library source counts as evidence; others stay capped."""
import json

import pytest

from calibrated_assistant.books import Library, Hit, grounded_answer
from calibrated_assistant.notes import (
    Notes, arxiv_ids, find_cited_source, is_inference_mark, note_basis, resolve_cites,
)
from tests.test_mcp_server import call
from tests.test_mcp_writes import GroundedFake, _wired


FACT = ("ReAct interleaves reasoning traces with task-specific actions in the same language "
        "(ReAct, arXiv 2210.03629, §3).")


def lib_with_react(tmp_path) -> Library:
    lib = Library(tmp_path / "books")
    lib.add_text("ReAct: Synergizing Reasoning and Acting (arXiv 2210.03629)",
                 "ReAct interleaves reasoning traces with actions in one language model loop. " * 6,
                 origin="claude", source_kind="file", filename="2210.03629-ReAct.txt")
    return lib


def test_arxiv_id_and_inference_mark_parsers():
    assert arxiv_ids(FACT) == ["2210.03629"]
    assert arxiv_ids("see arXiv:2501.10114v3 and 2501.10114 again") == ["2501.10114"]
    assert arxiv_ids("version 1.2.3 of the software") == []          # not an arXiv id
    assert is_inference_mark("هادا استنتاج كلود عن المبيعات")
    assert is_inference_mark("Claude's inference: maybe so")
    assert not is_inference_mark(FACT)


def test_finds_a_paper_by_arxiv_id_source_id_or_title(tmp_path):
    lib = lib_with_react(tmp_path)
    sid = lib.list()[0].id
    assert find_cited_source(FACT, lib) == sid
    assert find_cited_source("taken from this paper", lib, explicit=sid) == sid
    assert find_cited_source("ReAct: Synergizing Reasoning and Acting is the method used here", lib) == sid
    # a paper that is not in the library, even with a well-formed arXiv id, does not link
    assert find_cited_source("Toolformer learns APIs (Toolformer, arXiv 2302.04761, §2)", lib) == ""
    # a mark of the assistant's own inference never links, even when a paper is named
    assert find_cited_source(FACT + " — استنتاج كلود", lib) == ""
    # a model-written source is not evidence, so it does not link
    lib.add_text("A summary of ReAct arXiv 2210.03629", "x" * 40, source_kind="model_written")
    other = Library(tmp_path / "empty")
    other.add_text("A summary of ReAct arXiv 2210.03629", "x" * 40, source_kind="model_written")
    assert find_cited_source(FACT, other) == ""


def test_add_and_backfill_link_existing_facts(tmp_path):
    lib = lib_with_react(tmp_path)
    notes = Notes(tmp_path / "notes.sqlite3")
    n = notes.add(FACT, topic="agents", library=lib)
    assert n.cites == lib.list()[0].id and n.to_dict()["counts_as_evidence"] is True
    # already stored, no library at the time: backfill later
    late = notes.add("MemGPT pages memory in and out (MemGPT, arXiv 2310.08560, §2)")
    assert late.cites == ""
    lib.add_text("MemGPT (arXiv 2310.08560)", "MemGPT pages memory in and out of context. " * 6,
                 source_kind="file", filename="2310.08560.txt")
    report = notes.backfill_cites(lib)
    assert report["linked"] == 1 and notes.get(late.id).cites == lib.list()[1].id
    assert notes.backfill_cites(lib)["linked"] == 0                 # idempotent
    # removing the source drops the link on the next backfill
    lib.delete(lib.list()[1].id)
    notes.backfill_cites(lib)
    assert notes.get(late.id).cites == ""


def test_linked_fact_is_evidence_unlinked_stays_capped(tmp_path):
    lib = lib_with_react(tmp_path)
    notes = Notes(tmp_path / "notes.sqlite3")
    linked = notes.add(FACT, library=lib)
    bare = notes.add("Allan prefers Levantine Arabic.")
    assert note_basis(linked, lib) == "file" and note_basis(bare, lib) == "note"

    class M:
        def complete_json(self, system, user, max_tokens=700):
            return json.dumps({"answer": "yes", "confidence": 0.93, "enough": True,
                               "citations": [{"book_id": "note:" + (linked.id if "ReAct" in user else bare.id),
                                              "locator": "note"}]})
    h_linked = Hit("note:" + linked.id, "agents", "note", linked.fact, 1.0, 0, note_basis(linked, lib))
    h_bare = Hit("note:" + bare.id, "prefs", "note", bare.fact, 1.0, 0, note_basis(bare, lib))
    assert grounded_answer(M(), "Does ReAct interleave reasoning?", [h_linked], lang="en").confidence == 0.93
    assert grounded_answer(M(), "What language does Allan prefer?", [h_bare], lang="en").confidence == 0.70


def test_mcp_remember_and_memory_show_the_link(tmp_path):
    model = GroundedFake(grounded={"answer": "ReAct interleaves reasoning and acting.",
                                    "confidence": 0.93, "enough": True, "citations": []})
    d, svc, src = _wired(tmp_path, model=model)
    (src / "2210.03629-ReAct.txt").write_text(
        "ReAct interleaves reasoning traces with task-specific actions in the same language. " * 8, encoding="utf-8")
    err, paper, _ = call(d, "othman_add_source", {"path": "2210.03629-ReAct.txt",
                                                   "title": "ReAct (arXiv 2210.03629)"})
    assert not err and paper["source_kind"] == "file"
    err, out, _ = call(d, "othman_remember", {"fact": FACT, "topic": "agents"})
    assert not err and out["cites"] == paper["id"] and out["counts_as_evidence"] is True
    err, mem, _ = call(d, "othman_memory")
    assert not err and mem["facts_linked"] == 1 and mem["facts_capped"] == 0
    assert mem["facts"][0]["cited_source"]["id"] == paper["id"]
    assert mem["facts"][0]["cited_source"]["title"].startswith("ReAct")
    # asking from the fact may reach 0.95 (the model's 0.93 is kept)
    err, ans, _ = call(d, "othman_ask", {"statement": "Does ReAct interleave reasoning with actions?"})
    assert not err and ans["mode"] == "source" and ans["confidence"] == 0.93
    # an explicit bad id, or a marked inference, stays capped
    err, bare, _ = call(d, "othman_remember", {"fact": "maybe agents will take over — استنتاج كلود",
                                                "source_id": paper["id"]})
    assert not err and bare["cites"] == "" and bare["counts_as_evidence"] is False
    # update can set or clear the link
    err, upd, _ = call(d, "othman_update_memory", {"id": bare["id"], "cites": paper["id"],
                                                    "fact": "A claim without a paper name."})
    # still no paper in the wording and we passed an id — should link via explicit id
    assert not err and upd["cites"] == paper["id"]
    err, cleared, _ = call(d, "othman_update_memory", {"id": upd["id"], "cites": ""})
    assert not err and cleared["cites"] == ""


def test_sync_preserves_the_link_and_backfills_when_the_source_arrives_later(tmp_path):
    from calibrated_assistant.sync import DirBackend, SyncedStore
    from tests.test_sync import device

    shared = DirBackend(tmp_path / "shared")
    pc, pc_lib, pc_notes = device(tmp_path, "pc", shared)
    pc_lib.add_text("ReAct (arXiv 2210.03629)",
                    "ReAct interleaves reasoning traces with actions. " * 6,
                    source_kind="file", filename="2210.03629.txt")
    # publish the source first so the box has it when the fact arrives
    pc.source_put(pc_lib.list()[0])
    n = pc_notes.add(FACT, library=pc_lib)
    pc.note_put(n)
    box, box_lib, box_notes = device(tmp_path, "box", shared)
    box.pull(force=True)
    got = box_notes.get(n.id)
    assert got is not None and got.cites == n.cites == pc_lib.list()[0].id
    # a fact that arrives before its source is linked once the source is pulled
    late_lib_only_pc = pc_notes.add("MemGPT pages memory (MemGPT, arXiv 2310.08560, §2)", library=None)
    pc.note_put(late_lib_only_pc)
    box.pull(force=True)
    assert box_notes.get(late_lib_only_pc.id).cites == ""
    pc_lib.add_text("MemGPT (arXiv 2310.08560)", "MemGPT pages memory in and out. " * 6,
                    source_kind="file", filename="2310.08560.txt")
    pc.source_put(pc_lib.list()[1])
    box.pull(force=True)
    assert box_notes.get(late_lib_only_pc.id).cites == pc_lib.list()[1].id
