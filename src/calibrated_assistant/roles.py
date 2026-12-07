"""Role layer and mode router (the owner's brief, item 1).

Three separate modes:

  * calibration  - othman_ask / yes-no claims / the Mizan pool. EXACTLY as before: the role is never added,
                   the threshold (0.55) and the cap (0.95) are untouched. `for_mode(model, "calibration")`
                   returns the model object itself, unchanged.
  * expert       - othman_analyze, research and think tasks. The «AI agents expert» role text is the system
                   layer in front of the task prompt; saved skills that match the topic are listed after it.
  * inspiration  - othman_inspire and reflect (تأمل). Same role; every output is tagged «أفكار لا حقائق».

The role text ships with the package (prompts/role_expert.md, copied from the library note
«دور عثمان: خبير وكلاء الذكاء الاصطناعي»). A file named role_expert.md in Othman's data folder
overrides it, so the owner can edit the role without a release.

The role is appended after the task prompt. It is guidance on expertise and method only: the task prompt still decides the output
format (JSON) and every confidence cap, and code wins over both (caps are enforced after the model answers).
"""
from __future__ import annotations

import logging
from importlib import resources
from pathlib import Path

log = logging.getLogger(__name__)

MODES = ("calibration", "expert", "inspiration")
IDEAS_TAG = "أفكار لا حقائق"
SANDBOX_LINE = "لا تستطيع تشغيل الكود إلا داخل الصندوق المعزول؛ لا تدّعِ أنك جرّبت كوداً لم يُشغَّل."

# which mode every tool / task kind / chat command belongs to
MODE_OF = {
    "othman_ask": "calibration", "claim": "calibration", "judge": "calibration", "pool": "calibration",
    "exam": "calibration",
    "othman_analyze": "expert", "analyze": "expert", "research": "expert", "think": "expert", "deep": "expert",
    "othman_inspire": "inspiration", "inspire": "inspiration", "reflect": "inspiration",
}

_ROLE_WRAP = (
    "\n\nROLE LAYER (the owner's instructions for your expertise and working method):\n{role}\n"
    "END OF ROLE LAYER. The task instructions above decide the output format (for example ONLY JSON) and "
    "the confidence rules; when they conflict with the role, the task instructions win. Calibration rules always "
    "hold: tie every confidence to one exact claim, say «ما بعرف» / I don't know when no source supports a point, "
    "never invent a source, and do not accept a correction that contradicts your sources just because the user "
    "insists.")
_IDEAS_WRAP = ("\nINSPIRATION MODE: everything you write here is ideas and hypotheses, not facts (" + IDEAS_TAG + "). "
               "Never present an idea as a verified result.")


def mode_of(name: str) -> str:
    """The mode for a tool, task kind or command; unknown names default to calibration (the safe, unchanged path)."""
    return MODE_OF.get((name or "").strip().lstrip("/").lower(), "calibration")


def role_text(data_dir: Path | None = None) -> str:
    """The expert role: data-folder override if present, else the packaged copy. Always contains the sandbox line."""
    text = ""
    try:
        if data_dir is None:
            from .paths import app_data_dir
            data_dir = app_data_dir()
        p = Path(data_dir) / "role_expert.md"
        if p.is_file():
            text = p.read_text(encoding="utf-8").strip()
    except OSError as e:
        log.info("role override unreadable (%s); using the packaged role", type(e).__name__)
    if not text:
        text = resources.files(__package__).joinpath("prompts/role_expert.md").read_text(encoding="utf-8").strip()
    if SANDBOX_LINE not in text:
        text += "\n" + SANDBOX_LINE
    return text


def system_layer(mode: str, *, skills_context: str = "", data_dir: Path | None = None) -> str:
    if mode == "calibration":
        return ""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    out = _ROLE_WRAP.format(role=role_text(data_dir))
    if skills_context:
        out += "\n" + skills_context.rstrip()
    if mode == "inspiration":
        out += _IDEAS_WRAP
    return out


class RoleModel:
    """Wraps a model so every JSON / chat call carries the role layer (after the task prompt, so the task's own
    first line and output format stay first). Everything else is passed through."""

    def __init__(self, inner, mode: str, layer: str):
        self._inner, self.mode, self.layer = inner, mode, layer

    def __getattr__(self, name):
        return getattr(self._inner, name)

    @property
    def inner(self):
        return self._inner

    def complete_json(self, system: str, user: str, **kw) -> str:
        return self._inner.complete_json(system + self.layer, user, **kw)

    def converse(self, system: str, messages, **kw) -> str:
        return self._inner.converse(system + self.layer, messages, **kw)


def unwrap(model):
    while isinstance(model, RoleModel):
        model = model.inner
    return model


def for_mode(model, mode: str, *, topic: str = "", kind: str = "", skills=None, data_dir: Path | None = None):
    """The model to use in `mode`. Calibration: the very same object (no role, no routing).
    Expert / inspiration: the routed model (item 7) behind the role layer, with matching skills for expert."""
    if model is None or mode == "calibration":
        return model
    if isinstance(model, RoleModel):
        return model                       # already wrapped by an outer entry point: do not stack the role twice
    from . import routing
    base = routing.for_task(model, kind or mode)
    ctx = ""
    if mode == "expert" and topic:
        try:
            from . import skills as skills_mod
            store = skills if skills is not None else skills_mod.default_store()
            ctx = skills_mod.context_for(store, topic)
        except Exception as e:          # skills must never block an expert answer
            log.info("skills search skipped (%s)", type(e).__name__)
    try:
        layer = system_layer(mode, skills_context=ctx, data_dir=data_dir)
    except Exception as e:
        log.warning("role layer unavailable (%s); answering without it", type(e).__name__)
        return base
    return RoleModel(base, mode, layer)


def tag_ideas(text: str) -> str:
    """Put the «أفكار لا حقائق» tag on top of an inspiration output (once)."""
    text = text or ""
    return text if text.lstrip().startswith("💡 " + IDEAS_TAG) else f"💡 {IDEAS_TAG}\n{text}"
