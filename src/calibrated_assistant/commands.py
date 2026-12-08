"""Running commands on the owner's PC, inside ONE work folder, with his approval (owner's spec, stage 2, item 1).

Off unless OTHMAN_COMMANDS=1. The work folder is OTHMAN_WORK_DIR, by default ~/Desktop/Othman/work.

* No shell, ever: a command is split into words and run directly, so |, >, &, ; and $( ) mean nothing and are
  refused outright, instead of being passed along.
* Paths: every argument that looks like a path must resolve inside the work folder. Anything outside it (an absolute
  path elsewhere, .., ~, another drive) is REFUSED. It cannot be approved either.
* Read-only commands run at once. They are implemented here in Python (ls/dir, cat/type, head, tail, wc,
  grep/findstr, tree), plus a few read-only subcommands of git and version checks.
* Everything else (anything that writes, deletes, installs, or reaches the network, or that this file does not know)
  waits for the owner's «وافق / ارفض» button in Telegram, which shows the full command. Only the owner's click runs
  it (policy.check_action), it expires after 10 minutes, and it runs exactly the stored words.
* Every command has a time limit and an output cap, and its output passes policy.redact before the owner sees it.
  Every request is logged (JSONL): who asked, the decision, the result.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import policy

DEFAULT_TIMEOUT = 30.0
MAX_OUTPUT = 6000
APPROVAL_TTL = 600.0
MAX_CMD_CHARS = 500
_SHELL_META = re.compile(r"[|&;<>`$]|\$\(")
READ_BUILTINS = {"ls", "dir", "cat", "type", "head", "tail", "wc", "grep", "findstr", "tree", "pwd"}
READ_EXTERNAL = {  # program -> allowed first arguments (read-only); [] = only these exact version flags
    "git": {"status", "log", "diff", "show", "branch", "rev-parse", "ls-files"},
    "python": {"--version", "-V"},
    "py": {"--version", "-V"},
    "node": {"--version", "-v"},
    "pip": {"list", "show", "--version"},
}
_ENV_KEEP = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "HOME", "USERPROFILE",
             "LANG", "LC_ALL")


class CommandError(RuntimeError):
    pass


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_COMMANDS", "")).strip().lower() in ("1", "true", "yes", "on")


def work_dir(env=None) -> Path:
    env = os.environ if env is None else env
    d = Path(env.get("OTHMAN_WORK_DIR") or (Path.home() / "Desktop" / "Othman" / "work")).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d.resolve()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ parsing and classification

@dataclass
class Plan:
    argv: list
    kind: str                 # "read" | "approval" | "refused"
    reason: str = ""
    text: str = ""


def _looks_like_path(arg: str) -> bool:
    return bool(arg) and not arg.startswith("-") and (
        "/" in arg or "\\" in arg or arg.startswith(("~", ".")) or re.match(r"^[A-Za-z]:", arg) is not None
        or "." in arg)


def inside(work: Path, arg: str) -> bool:
    if arg.startswith("~") or re.match(r"^[A-Za-z]:", arg) or arg.startswith(("/", "\\")):
        return False
    try:
        (work / arg).resolve().relative_to(work)
        return True
    except ValueError:
        return False


def plan(command: str, work: Path) -> Plan:
    """Decide, without running anything: read (run now), approval (ask the owner) or refused (never)."""
    text = (command or "").strip()
    if not text:
        return Plan([], "refused", "empty command", text)
    if len(text) > MAX_CMD_CHARS:
        return Plan([], "refused", "command too long", text)
    if _SHELL_META.search(text):
        return Plan([], "refused", "shell operators (| > < & ; $ `) are not allowed: there is no shell", text)
    try:
        argv = shlex.split(text, posix=True)
    except ValueError:
        return Plan([], "refused", "could not read the command (quotes)", text)
    if policy.secret_kind(text):
        return Plan([], "refused", "the command contains a secret", text)
    for a in argv[1:]:
        if _looks_like_path(a) and not inside(work, a):
            return Plan(argv, "refused", f"path outside the work folder: {a}", text)
    prog = argv[0].lower()
    if prog.endswith(".exe"):
        prog = prog[:-4]
    if prog in READ_BUILTINS:
        return Plan(argv, "read", "read-only", text)
    allowed = READ_EXTERNAL.get(prog)
    if allowed is not None and len(argv) >= 2 and argv[1] in allowed:
        if prog == "git" and any(a in ("--output", "-o") or a.startswith("--output=") for a in argv):
            return Plan(argv, "approval", "writes a file", text)
        return Plan(argv, "read", "read-only", text)
    return Plan(argv, "approval", "may write, delete, install or use the network", text)


# ------------------------------------------------------------------ read-only builtins (no shell, no process)

def _files(work: Path, args: list) -> list[Path]:
    out = []
    for a in args:
        if a.startswith("-"):
            continue
        p = (work / a).resolve()
        if p.is_file():
            out.append(p)
        else:
            out += sorted(q for q in p.parent.glob(p.name) if q.is_file()) if any(c in a for c in "*?") else []
    return out


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def run_builtin(argv: list, work: Path) -> tuple[int, str]:
    prog, args = argv[0].lower().removesuffix(".exe"), argv[1:]
    paths = [a for a in args if not a.startswith("-")]
    if prog == "pwd":
        return 0, "."
    if prog in ("ls", "dir"):
        target = (work / (paths[0] if paths else ".")).resolve()
        if not target.is_dir():
            return 1, "not a folder"
        rows = [f"{'<dir> ' if p.is_dir() else ''}{p.name}" + ("" if p.is_dir() else f"  {p.stat().st_size} B")
                for p in sorted(target.iterdir())]
        return 0, "\n".join(rows) or "(empty)"
    if prog == "tree":
        base = (work / (paths[0] if paths else ".")).resolve()
        rows = []
        for p in sorted(base.rglob("*"))[:300]:
            rows.append("  " * (len(p.relative_to(base).parts) - 1) + p.name + ("/" if p.is_dir() else ""))
        return 0, "\n".join(rows) or "(empty)"
    files = _files(work, paths if prog not in ("grep", "findstr") else paths[1:])
    if prog in ("cat", "type"):
        return (0, "\n".join(_read(f) for f in files)) if files else (1, "no such file")
    if prog in ("head", "tail"):
        n = 10
        for i, a in enumerate(args):
            if a == "-n" and i + 1 < len(args) and args[i + 1].isdigit():
                n = int(args[i + 1])
                files = [f for f in files if f.name != args[i + 1]]
        out = []
        for f in files:
            lines = _read(f).splitlines()
            out += lines[:n] if prog == "head" else lines[-n:]
        return (0, "\n".join(out)) if files else (1, "no such file")
    if prog == "wc":
        out = [f"{len(_read(f).splitlines())} lines  {len(_read(f).split())} words  {f.name}" for f in files]
        return (0, "\n".join(out)) if files else (1, "no such file")
    if prog in ("grep", "findstr"):
        if not paths:
            return 1, "usage: grep TEXT FILE"
        needle, hits = paths[0].lower(), []
        targets = files or [p for p in work.rglob("*") if p.is_file()][:500]
        for f in targets:
            for i, line in enumerate(_read(f).splitlines(), 1):
                if needle in line.lower():
                    hits.append(f"{f.relative_to(work)}:{i}: {line.strip()}")
        return 0, "\n".join(hits[:200]) or "(no match)"
    return 1, "unknown command"


# ------------------------------------------------------------------ running, approvals, log

@dataclass
class Pending:
    id: str
    argv: list
    text: str
    requested_by: str
    created: float
    reason: str = ""


@dataclass
class Result:
    ok: bool
    exit_code: int | None
    output: str
    seconds: float
    truncated: bool = False
    timed_out: bool = False
    killed: bool = False


def _child_env() -> dict:
    """Only what a program needs to start: no API keys, no tokens, nothing secret-shaped."""
    env = {k: v for k, v in os.environ.items() if k in _ENV_KEEP}
    return {k: v for k, v in env.items() if not policy.secret_kind(v)}


class Runner:
    def __init__(self, work: Path, log_path: Path, *, timeout: float = DEFAULT_TIMEOUT, clock=time.monotonic):
        self.work, self.log_path, self.timeout, self.clock = Path(work), Path(log_path), timeout, clock
        self.pending: dict[str, Pending] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def _log(self, **rec) -> None:
        rec = {"ts": _now(), **rec}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def request(self, command: str, *, requested_by: str) -> tuple[Plan, Pending | None, Result | None]:
        """Plan a command. Read-only: run now. Otherwise: park it for the owner's button. Refused: log and stop."""
        p = plan(command, self.work)
        if p.kind == "refused":
            self._log(request=p.text[:300], requested_by=requested_by, decision="refused", reason=p.reason)
            return p, None, None
        if p.kind == "read":
            res = self._execute(p.argv, "r-" + secrets.token_hex(3))
            self._log(request=p.text[:300], requested_by=requested_by, decision="auto_read_only",
                      exit_code=res.exit_code, seconds=round(res.seconds, 2), truncated=res.truncated,
                      timed_out=res.timed_out)
            return p, None, res
        pid = secrets.token_hex(4)
        pend = Pending(pid, p.argv, p.text, requested_by, self.clock(), p.reason)
        with self._lock:
            self.pending[pid] = pend
        self._log(request=p.text[:300], requested_by=requested_by, decision="waiting_for_owner", id=pid, reason=p.reason)
        return p, pend, None

    def decide(self, pid: str, *, approve: bool, by: str, owner_clicked: bool) -> tuple[Pending | None, Result | None, str]:
        """The owner's button. Returns (pending, result, status) with status approved/rejected/expired/unknown/denied."""
        with self._lock:
            pend = self.pending.pop(pid, None)
        if pend is None:
            return None, None, "unknown"
        if self.clock() - pend.created > APPROVAL_TTL:
            self._log(id=pid, request=pend.text[:300], decision="expired")
            return pend, None, "expired"
        if not approve:
            self._log(id=pid, request=pend.text[:300], requested_by=pend.requested_by, decision="rejected", by=by)
            return pend, None, "rejected"
        try:
            policy.check_action("run_command", owner_clicked=owner_clicked, by=by)
        except policy.ApprovalRequired:
            self._log(id=pid, request=pend.text[:300], decision="denied_not_owner", by=by)
            return pend, None, "denied"
        res = self._execute(pend.argv, pid)
        self._log(id=pid, request=pend.text[:300], requested_by=pend.requested_by, decision="approved", by=by,
                  exit_code=res.exit_code, seconds=round(res.seconds, 2), truncated=res.truncated,
                  timed_out=res.timed_out, killed=res.killed)
        return pend, res, "approved"

    def _execute(self, argv: list, rid: str) -> Result:
        t0 = self.clock()
        prog = argv[0].lower().removesuffix(".exe")
        if prog in READ_BUILTINS:
            try:
                code, out = run_builtin(argv, self.work)
            except (OSError, ValueError) as e:
                code, out = 1, f"error: {type(e).__name__}"
            return self._result(code, out, t0)
        exe = shutil.which(argv[0])
        if exe is None:
            return self._result(127, f"program not found: {argv[0]}", t0)
        kw = {"creationflags": 0x00000200} if sys.platform == "win32" else {"start_new_session": True}
        try:
            proc = subprocess.Popen([exe] + argv[1:], cwd=self.work, env=_child_env(), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
        except OSError as e:
            return self._result(126, f"could not start: {type(e).__name__}", t0)
        with self._lock:
            self._procs[rid] = proc
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            out, _ = proc.communicate()
        finally:
            with self._lock:
                self._procs.pop(rid, None)
        killed = proc.returncode is not None and proc.returncode < 0 and not timed_out
        r = self._result(proc.returncode, (out or b"").decode("utf-8", errors="replace"), t0)
        r.timed_out, r.killed = timed_out, killed
        return r

    def _result(self, code, out: str, t0: float) -> Result:
        out = policy.redact(out)
        trunc = len(out) > MAX_OUTPUT
        return Result(code == 0, code, out[:MAX_OUTPUT], self.clock() - t0, truncated=trunc)

    def kill_all(self) -> list[str]:
        """/stop: kill every running command at once. Returns their ids."""
        with self._lock:
            procs = dict(self._procs)
        for proc in procs.values():
            try:
                proc.kill()
            except OSError:
                pass
        return list(procs)

    def running(self) -> int:
        with self._lock:
            return len(self._procs)


def default_runner(env=None) -> Runner:
    from .paths import app_data_dir
    return Runner(work_dir(env), app_data_dir(env) / "commands.log.jsonl")
