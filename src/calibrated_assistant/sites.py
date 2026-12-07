"""The owner's extra read-only sites for the public-data fetch tool (the owner's brief, item 6).

Nothing is added by default: the built-in list is webtool.ALLOWED_HOSTS. Only hosts the owner names count.
This module reads one setting, OTHMAN_EXTRA_SITES, and the file <data dir>/sites.json; it never reads a secret.
"""
from __future__ import annotations

import json
import os
import re

# Extra hosts the OWNER named (brief item 6). Nothing is added by default. Two places, merged:
#   * env OTHMAN_EXTRA_SITES="host1,host2"   (on the PC: a line in settings.json)
#   * <data dir>/sites.json  {"extra": ["host1", "host2"]}
# Each entry must be a plain public hostname (exact match, no wildcards, no IPs, no ports, no localhost),
# and Mizan / QANTS hosts are refused (stranger rule: this tool never reads the referee).
_HOST_RX = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_FORBIDDEN_HOST_PARTS = ("qants", "localhost", "local", "internal", "intranet")


def valid_extra_host(host: str) -> str | None:
    """The normalised host if it may be added, else None."""
    h = (host or "").strip().lower().rstrip(".")
    if not _HOST_RX.match(h):
        return None
    labels = h.split(".")
    if "qants" in h or any(lab in _FORBIDDEN_HOST_PARTS for lab in labels):
        return None
    if all(x.isdigit() for x in labels):
        return None
    return h


def _sites_file(env=None):
    from .paths import app_data_dir
    return app_data_dir(env) / "sites.json"


def extra_hosts(env=None) -> list[str]:
    env = os.environ if env is None else env
    raw = [x for x in (env.get("OTHMAN_EXTRA_SITES") or "").replace(";", ",").split(",") if x.strip()]
    try:
        p = _sites_file(env)
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            raw += [str(x) for x in (data.get("extra") or [])]
    except (OSError, ValueError, AttributeError):
        pass
    out = []
    for h in raw:
        v = valid_extra_host(h)
        if v and v not in _builtin() and v not in out:
            out.append(v)
    return out


def allowed_hosts(env=None) -> frozenset:
    """The built-in list plus the owner's extra hosts."""
    return _builtin() | frozenset(extra_hosts(env))


def rejected_extra_hosts(env=None) -> list[str]:
    """Entries the owner wrote that were refused (shown by /sites so a typo is visible)."""
    env = os.environ if env is None else env
    raw = [x.strip() for x in (env.get("OTHMAN_EXTRA_SITES") or "").replace(";", ",").split(",") if x.strip()]
    try:
        p = _sites_file(env)
        if p.is_file():
            raw += [str(x) for x in (json.loads(p.read_text(encoding="utf-8")).get("extra") or [])]
    except (OSError, ValueError, AttributeError):
        pass
    return [h for h in raw if not valid_extra_host(h)]




def _builtin() -> frozenset:
    from .webtool import ALLOWED_HOSTS
    return ALLOWED_HOSTS
