"""The one security policy (policy.py): what it catches, and proof that no path around it exists."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from calibrated_assistant import __version__, policy

SRC = Path(policy.__file__).parent

SECRETS = {
    "password": ["password: hunter22", "my password is Tr0ub4dor", "pwd=abc123", "كلمة السر: سمسم123",
                 "كلمة المرور هي qwerty99", "الباسورد تبعي 12345678"],
    "card_number": ["4111 1111 1111 1111", "5500-0000-0000-0004", "card 378282246310005", "4222222222222"],
    "bearer_token": ["Bearer AbCdEf0123456789XyZ_secret"],
    "secret_value": ["api_key=super_secret_value_998877", "token: my_live_token_123456"],
    "api_key": ["sk-proj-abcdefghijklmnopqrstuvwx", "AKIAIOSFODNN7EXAMPLE"],
    "groq_key": ["gsk_abcdefghijklmnopqrstuvwxyz12"],
    "github_token": ["ghp_abcdefghijklmnopqrstuvwxyz123456"],
    "telegram_bot_token": ["123456789:AAEhBP0av28fakefakefakefakefakefake12"],
    "private_key": ["-----BEGIN OPENSSH PRIVATE KEY-----"],
}
SAFE = ["I trade QQQ and IWM", "broker: Interactive Brokers", "my order 1234567890123 shipped",
        "change my password tomorrow", "account ends with 4417", "timestamp 1733700000000", "4111 1111 1111 1112"]


@pytest.mark.parametrize("kind,text", [(k, t) for k, ts in SECRETS.items() for t in ts])
def test_every_secret_kind_is_caught_refused_and_redacted(kind, text):
    assert policy.secret_kind(text) == kind
    with pytest.raises(policy.SecretRefused):
        policy.refuse(text)
    assert "redacted" in policy.redact(f"x {text} y")
    assert policy.reason(kind) and policy.reason(kind, "en")


@pytest.mark.parametrize("text", SAFE)
def test_ordinary_facts_pass(text):
    assert policy.secret_kind(text) is None and policy.refuse(text) == text


def test_send_publish_delete_spend_need_the_owners_own_click():
    for action in ("send", "publish", "delete", "spend", "format_disk", "anything_new"):     # unknown = denied
        assert policy.needs_owner_click(action)
        with pytest.raises(policy.ApprovalRequired):
            policy.check_action(action)
        for actor in ("othman", "scheduler", "model", "claude"):
            with pytest.raises(policy.ApprovalRequired):
                policy.check_action(action, owner_clicked=True, by=actor)      # nobody stands in for the owner
        policy.check_action(action, owner_clicked=True, by="owner_telegram_click")
    for action in ("read", "search", "draft"):
        policy.check_action(action)


# ------------------------------------------------------------------ no path around it

def test_every_place_that_stores_logs_or_sends_text_uses_the_policy(tmp_path):
    from calibrated_assistant import sync, telegram_bot
    from calibrated_assistant.notes import NoteError, Notes, refuse_secrets
    bad = SECRETS["card_number"][0]
    n = Notes(tmp_path / "n.sqlite3")
    with pytest.raises(NoteError) as e:
        n.add(bad)
    assert e.value.kind == "card_number"
    ok = n.add("broker: IBKR", topic="broker")
    for call in (lambda: n.update(ok.id, fact=bad), lambda: n.update(ok.id, topic=SECRETS["password"][0]),
                 lambda: refuse_secrets(SECRETS["api_key"][0])):
        with pytest.raises(NoteError):
            call()
    from calibrated_assistant.notes import Note
    with pytest.raises(NoteError):
        n.upsert(Note("x-1", bad, "", "sync", "t", "t"))                  # facts arriving from another device
    assert "[redacted" in telegram_bot.scrub(bad) and "[redacted" in sync._scrub(SECRETS["groq_key"][0])
    assert telegram_bot._SECRET_SHAPES is policy.TOKEN_RE


def test_no_module_keeps_its_own_copy_of_the_secret_rules():
    shapes = ("gsk_", "ghp_", "gh[pousr]_", "mzk_", "AKIA", "PRIVATE KEY", "sk-")
    # pool.py is the Mizan submission path, frozen by the owner's rule (no changes without his approval); its own
    # mzk_ mask is a duplicate of policy.py's, kept on purpose. Every other module must use policy.py.
    for f in SRC.glob("*.py"):
        if f.name in ("policy.py", "pool.py"):
            continue
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("compile", "search", "sub", "match") \
                    and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                assert not any(s in node.args[0].value for s in shapes), f"{f.name} has its own secret pattern"


def test_telegram_refuses_a_secret_before_it_reaches_the_database(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from calibrated_assistant.notes import Notes
    from test_telegram import OWNER, make_bot, upd
    bot, api, _ = make_bot(tmp_path)
    bot.notes = Notes(tmp_path / "notes.sqlite3")
    bot.handle_update(upd(1, OWNER, "/remember password: hunter22"))
    assert "🚫" in api.texts()[-1] and "كلمات سر" in api.texts()[-1] and bot.notes.count() == 0
    bot.handle_update(upd(2, OWNER, "/remember بطاقتي 4111 1111 1111 1111"))
    assert "بطاقات" in api.texts()[-1] and bot.notes.count() == 0
    assert all("4111" not in t for t in api.texts())


def test_new_capabilities_never_touch_mizan_or_the_version():
    assert __version__ == policy.VERSION_LOCK
    for name in ("policy.py", "notes.py", "tasks.py"):
        tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {x.name.rsplit(".", 1)[-1] for x in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods |= {(node.module or "").rsplit(".", 1)[-1]} | {x.name for x in node.names}
        assert not mods & policy.MIZAN_MODULES, (name, mods)
    assert not re.search(r"__version__\s*=", (SRC / "policy.py").read_text())
