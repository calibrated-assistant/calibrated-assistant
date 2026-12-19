"""Structure-aware chunking: cut at Markdown headings (#, ##, ...) and between list items, never inside a list item.

The 19 Dec check found the list of VOID reasons in the lesson «كود موقع ميزان (2)» split across two chunks by the old
fixed-size cutter, so an answer saw only half the reasons. Now:

* a heading starts a new chunk, and every chunk of that section starts with its heading (context for the model);
* paragraphs and whole lists are packed together up to `size` characters;
* a list that does not fit is split BETWEEN items, never inside one;
* neighbouring chunks of the same section overlap: the next chunk repeats the last block (a paragraph or list item)
  of the previous one when it is at most `overlap` characters, otherwise its last `overlap` characters.

Text with no headings and no lists is chunked exactly as before (books.chunk_pages' fixed-size path), so PDFs of
plain prose and old tests behave the same.
"""
from __future__ import annotations

import re

HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+\S")
LIST_ITEM = re.compile(r"^\s*(?:[-*+•·▪●]|\d{1,3}[.)\-]|[a-zA-Z][.)]|[\u0660-\u0669]{1,3}[.)\-])\s+\S")
_SPACES = re.compile(r"[ \t\f\v\u00a0]+")


def is_structured(text: str) -> bool:
    lines = (text or "").splitlines()
    return any(HEADING.match(l) for l in lines) or sum(1 for l in lines if LIST_ITEM.match(l)) >= 2


def _blocks(text: str) -> list[tuple[str, str]]:
    """[(kind, text)] with kind in heading / para / item. A list item keeps its indented continuation lines."""
    out: list[tuple[str, str]] = []
    para: list[str] = []

    def flush_para():
        if para:
            out.append(("para", " ".join(para)))
            para.clear()

    for raw in (text or "").splitlines():
        line = _SPACES.sub(" ", raw).rstrip()
        if not line.strip():
            flush_para()
            continue
        if HEADING.match(line):
            flush_para()
            out.append(("heading", line.strip()))
        elif LIST_ITEM.match(line):
            flush_para()
            out.append(("item", line.strip()))
        elif out and out[-1][0] == "item" and not para and raw[:1] in (" ", "\t"):
            out[-1] = ("item", out[-1][1] + " " + line.strip())      # continuation of the item above
        else:
            para.append(line.strip())
    flush_para()
    return out


def _units(blocks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Consecutive list items become one ("list", "item1\nitem2...") unit."""
    out: list[tuple[str, str]] = []
    for kind, t in blocks:
        if kind == "item" and out and out[-1][0] == "list":
            out[-1] = ("list", out[-1][1] + "\n" + t)
        else:
            out.append(("list" if kind == "item" else kind, t))
    return out


def _split_long(text: str, size: int, overlap: int) -> list[str]:
    """A single block longer than `size`: cut on spaces, with overlap (the old fixed-size way)."""
    out, i = [], 0
    while i < len(text):
        piece = text[i: i + size]
        if i + size < len(text):
            cut = piece.rfind(" ")
            if cut > size // 2:
                piece = piece[:cut]
        out.append(piece.strip())
        if i + len(piece) >= len(text):
            break
        i += max(1, len(piece) - overlap)
    return out


def _tail(block: str, overlap: int) -> str:
    block = block.split("\n")[-1]          # of a whole list, only its last item
    if len(block) <= overlap:
        return block
    t = block[-overlap:]
    sp = t.find(" ")
    return t[sp + 1:] if 0 <= sp < overlap // 2 else t


def structural_chunks(text: str, *, size: int, overlap: int) -> list[str]:
    chunks: list[str] = []
    heading = ""
    body: list[str] = []          # blocks of the chunk being built (without the heading)

    def head_len() -> int:
        return len(heading) + 1 if heading else 0

    def emit():
        if body:
            chunks.append("\n".join(([heading] if heading else []) + body))

    def room() -> int:
        return size - head_len() - sum(len(b) + 1 for b in body)

    for kind, text_ in _units(_blocks(text)):
        if kind == "heading":
            emit()
            body = []
            heading = text_ if len(text_) < size // 3 else text_[: size // 3]
            continue
        if kind == "list":
            items = text_.split("\n")
            # a whole list that fits in one chunk is never cut: it moves to the next chunk in one piece
            pieces = [text_] if len(text_) <= size - head_len() else [
                p for it in items for p in ([it] if len(it) <= size - head_len()
                                            else _split_long(it, size - head_len(), overlap))]
        else:
            pieces = [text_] if len(text_) <= size - head_len() else _split_long(text_, size - head_len(), overlap)
        for piece in pieces:
            if len(piece) + 1 <= room():
                body.append(piece)
                continue
            emit()
            prev = body[-1] if body else ""
            body = []
            carry = _tail(prev, overlap) if prev else ""
            if carry and len(carry) + 1 + len(piece) + 1 <= size - head_len():
                body.append(carry)
            body.append(piece)
    emit()
    return [c for c in chunks if c.strip()]
