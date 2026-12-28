"""Scheduled publishing, gated (toolkit batch 4, 28 Dec 2026).

Othman never posts by himself. This module keeps a queue of posts for Allan's APPROVED channels only, each tied to its
verified account. A post becomes «ready» only after Allan approves that exact text and media for that channel and
time; any edit after approval sends it back to «needs approval». Posting itself is done by Allan, or by a connector he
approves later: there is no network call here.

channels.json (in the data folder), written by Allan:
    {"x": {"account": "@QANTS_Options", "verified": true}, "whop": {"account": "qants", "verified": true}}
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

DRAFT, NEEDS_APPROVAL, READY = "draft", "needs_approval", "ready"


class PublishError(ValueError):
    pass


def load_channels(path: Path) -> dict:
    p = Path(path)
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return {k.lower(): v for k, v in data.items() if isinstance(v, dict) and v.get("verified") is True and v.get("account")}


@dataclass
class Post:
    id: str
    channel: str
    account: str
    text: str
    media: list[str] = field(default_factory=list)
    when: str = ""                     # ISO time, Allan's time zone
    status: str = DRAFT
    approved_hash: str = ""
    approved_at: str = ""

    def digest(self) -> str:
        return hashlib.sha256(json.dumps([self.channel, self.account, self.text, self.media, self.when],
                                         ensure_ascii=False).encode()).hexdigest()[:16]


class Queue:
    def __init__(self, path: Path, channels: dict):
        self.path, self.channels = Path(path), channels
        self.posts: list[Post] = []
        if self.path.is_file():
            self.posts = [Post(**d) for d in json.loads(self.path.read_text(encoding="utf-8"))]

    def _save(self) -> None:
        self.path.write_text(json.dumps([asdict(p) for p in self.posts], ensure_ascii=False, indent=1), encoding="utf-8")

    def add(self, channel: str, text: str, *, account: str, when: str = "", media: list[str] | None = None) -> Post:
        ch = self.channels.get(channel.lower())
        if ch is None:
            raise PublishError(f"channel not approved: {channel}")
        if account != ch["account"]:
            raise PublishError(f"account {account} is not the verified account for {channel}")
        if when:
            datetime.fromisoformat(when)
        p = Post(f"p{len(self.posts) + 1}", channel.lower(), account, text, media or [], when, NEEDS_APPROVAL)
        self.posts.append(p)
        self._save()
        return p

    def edit(self, post_id: str, text: str) -> Post:
        p = self.get(post_id)
        p.text, p.status, p.approved_hash = text, NEEDS_APPROVAL, ""
        self._save()
        return p

    def approve(self, post_id: str, *, by_allan: bool) -> Post:
        """Only Allan's own approval of this exact post (his click in the app) may call this with by_allan=True."""
        if not by_allan:
            raise PublishError("only Allan approves a post")
        p = self.get(post_id)
        p.status, p.approved_hash, p.approved_at = READY, p.digest(), datetime.now().isoformat(timespec="seconds")
        self._save()
        return p

    def get(self, post_id: str) -> Post:
        for p in self.posts:
            if p.id == post_id:
                return p
        raise PublishError(f"no post {post_id}")

    def ready(self) -> list[Post]:
        """Posts whose approved text, media, channel and time are unchanged since Allan approved them."""
        return [p for p in self.posts if p.status == READY and p.approved_hash == p.digest()
                and p.channel in self.channels and self.channels[p.channel]["account"] == p.account]
