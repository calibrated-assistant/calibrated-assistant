"""Answer templates by request kind, injected into the system prompt.

A list question got a two-line paragraph and a "how do I" question got prose. Now the system prompt carries one
template, chosen by request_kind(): a list (سرد), a fact (حقيقة), steps (خطوات) or an analysis (تحليل). The template
only shapes the answer; grounding rules (excerpts only, «ما بعرف» when missing) are unchanged.
"""
from __future__ import annotations

from .request_kind import ANALYSIS, FACT, LIST, STEPS, request_kind

TEMPLATES = {
    LIST: ("ANSWER TEMPLATE (list / recount): one short intro line, then a numbered list with EVERY item the sources "
           "give, one item per line, in the sources' order. Do not stop early, do not merge two items into one, do not "
           "add items the sources do not give. If the sources may contain more items than you were shown, say so in "
           "one last line."),
    FACT: ("ANSWER TEMPLATE (fact): the direct answer first, in one or two sentences. Then at most one sentence of "
           "supporting detail. No list, no headings."),
    STEPS: ("ANSWER TEMPLATE (steps): if the sources give a prerequisite, one line for it first. Then numbered steps "
            "in order, one action per step, each starting with a verb. Do not skip a step the sources give."),
    ANALYSIS: ("ANSWER TEMPLATE (analysis): four short labelled parts: 1) the main point, 2) the evidence for it, "
               "3) the strongest point against it or its limit, 4) a one-line conclusion. Keep each part to 1-2 lines."),
}

# list and steps answers need more room than one paragraph (characters in the answer field)
ANSWER_CHARS = {LIST: 1200, STEPS: 1200, ANALYSIS: 1000, FACT: 700}


def template_for(text: str) -> tuple[str, str]:
    """(kind, template text) for a request."""
    kind = request_kind(text)
    return kind, TEMPLATES[kind]


def system_with_template(system: str, text: str) -> str:
    _, tpl = template_for(text)
    return f"{system.rstrip()}\n\n{tpl}"
