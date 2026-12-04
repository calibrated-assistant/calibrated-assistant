"""Local notebook + append-only audit log."""
from pathlib import Path

import pytest

from calibrated_assistant.notes import AuditLog, NoteError, Notes


def test_add_list_update_forget_and_search(tmp_path):
    n = Notes(tmp_path / "notes.sqlite3")
    a = n.add("Arboria's capital is Oakhaven.", topic="geography", origin="claude")
    assert a.origin == "claude" and a.created_at and a.id
    b = n.add("The golden rule is written in chapter one.", topic="book")
    assert n.count() == 2
    hits = n.search("What is the capital of Arboria?")
    assert hits and hits[0].id == a.id
    updated = n.update(a.id, fact="Arboria's capital is Oakhaven, in the highlands.")
    assert "highlands" in updated.fact and updated.updated_at >= a.created_at
    gone = n.forget(a.id)
    assert gone.id == a.id and n.get(a.id) is None and n.count() == 1
    with pytest.raises(NoteError, match="unknown"):
        n.forget(a.id)
    n.close()


def test_refuses_secret_shaped_strings(tmp_path):
    n = Notes(tmp_path / "notes.sqlite3")
    fake_key = "gsk_" + "A" * 24
    with pytest.raises(NoteError, match="secret"):
        n.add(f"my key is {fake_key}", topic="secrets")
    assert n.count() == 0
    with pytest.raises(NoteError, match="secret"):
        n.add("a normal looking fact here", topic="gsk_" + "B" * 24)


def test_audit_log_is_append_only_and_scrubs(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.append("remember", origin="claude", id="note-1", topic="geo")
    log.append("forget", origin="claude", id="note-1")
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2 and '"action": "remember"' in lines[0] and '"origin": "claude"' in lines[0]
    fake = "gsk_" + "C" * 24
    rec = log.append("remember", origin="claude", fact=f"leaked {fake}")
    raw = path.read_text(encoding="utf-8")
    assert fake not in raw and "[redacted]" in raw
    # cannot truncate through the API; a third line was appended
    assert len(raw.strip().splitlines()) == 3
    assert rec["origin"] == "claude"
