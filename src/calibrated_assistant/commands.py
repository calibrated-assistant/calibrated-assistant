"""Running commands on the owner's PC, inside ONE work folder, with his approval (owner's spec, stage 2, item 1).

Off unless OTHMAN_COMMANDS=1. The work folder is OTHMAN_WORK_DIR, by default ~/Desktop/Othman/work.

* No shell, ever: a command is split into words (backslashes kept, so Windows paths survive) and run directly;
  |, >, &, ; and $( ) mean nothing and are refused outright, instead of being passed along.
* Paths: the program itself, every argument that looks like a path, the value of every --opt=VALUE / -oVALUE, and
  the argument after --git-dir, --work-tree, -C, --output and -o must resolve inside the work folder. Anything
  outside it (an absolute path elsewhere, .., ~, another drive) is REFUSED. It cannot be approved either.
* ALLOWLIST: a program that is not on the list below is refused outright, even with approval. The list is in this
  file only; adding to it is a code change the owner approves in a pull request, never a Telegram action.
  Today: the Python read-only builtins (ls/dir, cat/type, head, tail, wc, grep/findstr, tree, pwd), git for
  read-only subcommands, and pip list/show. Package installers (pip install, npm, uv, uvx, ...) are refused.
  APPROVAL_PROGRAMS (programs that may run after the owner's click) is used ONLY when OTHMAN_CMD_APPROVAL=1
  (off by default; off = exactly the old read-only behaviour). See "Approval commands" below.
* The program that would really run is checked, not just the typed name: shutil.which() on a PATH without the
  current folder, the bot's own folder or the work folder, then the real file (symlinks resolved) must have an
  allowed name, must not be a script (.bat/.cmd/.ps1/...), and must not live in the work folder or the bot's folder.
* git runs with GIT_CEILING_DIRECTORIES set to the work folder's PARENT, so it never uses a repository above the
  work folder (setting it to the work folder itself does not stop git started there; a test proves both), with
  GIT_CONFIG_GLOBAL pointing to an empty file, no system config, hooks and fsmonitor off, --no-pager, and
  --no-ext-diff --no-textconv for diff/show/log. A repository in the work folder whose .git/config sets
  diff.external, textconv, core.pager, an alias, an include, fsmonitor, hooksPath, sshCommand or editor is refused.
* On Windows every started program is put in a Job Object that kills ALL its processes when it is closed, so a
  grandchild dies with it even after its parent has exited; /stop and timeouts close the job.
* Read-only commands run at once. They are implemented here in Python (ls/dir, cat/type, head, tail, wc,
  grep/findstr, tree), plus a few read-only subcommands of git.
* Everything else (anything that writes, deletes, installs, or reaches the network, or that this file does not know)
  waits for the owner's «وافق / ارفض» button in Telegram, which shows the full command. Only the owner's click runs
  it (policy.check_action), it expires after 10 minutes, and it runs exactly the stored words.
* Every command has a time limit and an output cap, and its output passes policy.redact before the owner sees it.
  Every request is logged (JSONL): who asked, the decision, the result.

Approval commands (owner's spec, 9 Dec 2026; only with OTHMAN_CMD_APPROVAL=1):
* Files inside the work folder only, implemented here in Python (no process): mkdir [-p], cp/copy [-r], mv/move,
  rm/del [-r] [-f]. No wildcards for these; nothing may target the work folder itself.
* Local git: add, commit (-m required; no -S signing), checkout, switch, branch (creating/deleting), restore, stash.
  Commits are authored «Othman (approved by owner)». git push/fetch/pull/clone/remote/config/submodule and every
  other network or config subcommand stay refused, even with approval.
* python / py running ONE existing .py script inside the work folder (no -c, no -m, no options before the script),
  started as `python -E -s script.py ...` with the same Job Object, timeout, output cap and clean environment.
  This is NOT the no-network sandbox (/run is): the owner's click is the gate, so read the script first.
* Every approval request has a one-time nonce that expires after 5 minutes and is bound to a hash of the exact argv,
  the work folder and (for python) the script's content. If any of them changed, the click is refused.
* Commands proposed by the model or read from text (a file, a page, a book) never run on their own, not even
  read-only ones: anything not typed by the owner waits for the same click.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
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
APPROVAL_TTL = 300.0                     # 5 minutes
MAX_CMD_CHARS = 500
_SHELL_META = re.compile(r"[|&;<>`$]|\$\(")
READ_BUILTINS = {"ls", "dir", "cat", "type", "head", "tail", "wc", "grep", "findstr", "tree", "pwd"}
READ_EXTERNAL = {  # program -> allowed subcommands (read-only). THE allowlist of real programs.
    "git": {"status", "log", "diff", "show", "branch", "rev-parse", "ls-files"},
    "pip": {"list", "show"},
}
# programs that may run AFTER the owner's click, and only when OTHMAN_CMD_APPROVAL=1. Changing this list is a
# reviewed code change, never a Telegram action.
FILE_OPS = {"mkdir": "mkdir", "cp": "copy", "copy": "copy", "mv": "move", "move": "move", "rm": "delete",
            "del": "delete"}
GIT_APPROVAL = {"add", "commit", "checkout", "switch", "branch", "restore", "stash"}
PYTHON_PROGRAMS = {"python", "python3", "py"}
APPROVAL_PROGRAMS: frozenset = frozenset(set(FILE_OPS) | {"git"} | PYTHON_PROGRAMS)
# refused even with approval (named here so the owner gets a clear reason)
GIT_ALWAYS_REFUSED = {"push", "fetch", "pull", "clone", "remote", "config", "submodule", "ls-remote", "send-email",
                      "request-pull", "daemon", "http-backend", "credential", "archive", "bundle", "svn", "p4",
                      "worktree", "gc", "prune", "reflog", "update-ref", "replace", "notes", "hook"}
GIT_ARG_NEVER = ("--recurse-submodules", "--upload-pack", "--receive-pack", "--exec", "-S", "--gpg-sign")
GIT_BRANCH_LIST = {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--list", "--show-current",
                   "--merged", "--no-merged", "--contains"}
PACKAGE_INSTALLERS = {"pip", "pip3", "npm", "npx", "pnpm", "yarn", "uv", "uvx", "pipx", "conda", "mamba", "poetry",
                      "choco", "winget", "scoop", "apt", "apt-get", "brew", "gem", "cargo", "go", "dotnet", "nuget"}
ALLOWED_EXE_NAMES = {"git": {"git", "git.exe"}, "pip": {"pip", "pip.exe", "pip3", "pip3.exe"}}
_PYTHON_EXE = re.compile(r"^(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?$", re.I)
GIT_RISKY_CONFIG = re.compile(
    r"^\s*(?:\[\s*(?:alias|include|includeif)\b|(?:external|textconv|pager|fsmonitor|hookspath|sshcommand|editor"
    r"|askpass|gitproxy|exec|clean|smudge|process|program|helper|driver)\s*=)", re.I | re.M)
# refused even with the owner's approval: no isolation here, so any of these could reach anywhere on the PC
NEVER_PROGRAMS = {"python", "python3", "pythonw", "py", "pyw", "powershell", "pwsh", "cmd", "command", "bash", "sh",
                  "zsh", "dash", "fish", "wsl", "wslhost", "node", "deno", "bun", "perl", "ruby", "php", "lua",
                  "java", "javaw", "cscript", "wscript", "mshta", "rundll32", "regsvr32", "msiexec", "start",
                  "runas", "schtasks", "at", "reg", "env", "sudo", "su", "xargs", "nohup", "timeout", "busybox"}
NEVER_EXTENSIONS = (".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".lnk",
                    ".scr", ".msi", ".com", ".py", ".pyw", ".sh")
GIT_NEVER = {"-c", "--exec-path", "--config-env", "config", "submodule", "filter-branch", "difftool", "mergetool"}
GIT_REPO_OPTIONS = ("--git-dir", "--work-tree", "--namespace", "--super-prefix", "--attr-source")
PATH_OPTIONS = {"--git-dir", "--work-tree", "-C", "--output", "-o", "--file", "-f", "--directory", "--prefix",
                "--namespace", "--attr-source"}
_ENV_KEEP = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "HOME", "USERPROFILE",
             "LANG", "LC_ALL")


class CommandError(RuntimeError):
    pass


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_COMMANDS", "")).strip().lower() in ("1", "true", "yes", "on")


def approval_enabled(env=None) -> bool:
    """OTHMAN_CMD_APPROVAL=1: the approval list is in force. Off (default): read-only commands only, as before."""
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_CMD_APPROVAL", "")).strip().lower() in ("1", "true", "yes", "on")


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


def split_words(text: str) -> list[str]:
    """Split like a command line WITHOUT treating backslash as an escape (Windows paths keep their \\).
    Quotes group words: "my file.txt" -> my file.txt. An unclosed quote is an error."""
    words, cur, quote, have = [], [], "", False
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
            else:
                cur.append(ch)
        elif ch in "\"'":
            quote, have = ch, True
        elif ch.isspace():
            if cur or have:
                words.append("".join(cur))
            cur, have = [], False
        else:
            cur.append(ch)
    if quote:
        raise ValueError("unclosed quote")
    if cur or have:
        words.append("".join(cur))
    return words


def _looks_like_path(arg: str) -> bool:
    return bool(arg) and not arg.startswith("-") and (
        "/" in arg or "\\" in arg or arg.startswith(("~", ".")) or re.match(r"^[A-Za-z]:", arg) is not None
        or "." in arg)


def inside(work: Path, arg: str) -> bool:
    if arg.startswith("~") or re.match(r"^[A-Za-z]:", arg) or arg.startswith(("/", "\\")):
        return False
    try:
        (work / arg.replace("\\", "/")).resolve().relative_to(work)
        return True
    except ValueError:
        return False


def _option_paths(argv: list) -> list[str]:
    """Every path hidden in an option: --opt=VALUE, -oVALUE, and the word after a known path option."""
    out = []
    for i, a in enumerate(argv[1:], 1):
        if a.startswith("--") and "=" in a:
            out.append(a.split("=", 1)[1])
        elif a.startswith("-") and not a.startswith("--") and len(a) > 2 and not a[1:].isdigit():
            out.append(a[2:])                              # -oFILE, -CDIR
        if a in PATH_OPTIONS and i + 1 < len(argv):
            out.append(argv[i + 1])
    return out


def _subcommand(argv: list) -> str:
    """The first real word after the program, skipping global options and their values (git -C DIR status)."""
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in PATH_OPTIONS:
            i += 2
            continue
        if a.startswith("-") and a not in ("--version",):
            i += 1
            continue
        return a
    return ""


def _program_name(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _git_sub_index(argv: list) -> int:
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in PATH_OPTIONS or a == "-c":
            i += 2
            continue
        if a.startswith("-") and a not in ("--version",):
            i += 1
            continue
        return i
    return len(argv)


def _plan_git(argv: list, text: str, approval_programs: frozenset) -> Plan:
    si = _git_sub_index(argv)
    sub = argv[si] if si < len(argv) else ""
    glob_opts, rest = argv[1:si], argv[si + 1:]
    if any(a == "-c" or a.startswith(("--exec-path", "--config-env")) for a in glob_opts) or \
            any(a.startswith(("--exec-path", "--config-env")) for a in rest):
        return Plan(argv, "refused", "never allowed, even with approval: git -c / --exec-path / config", text)
    if sub in GIT_NEVER or sub in GIT_ALWAYS_REFUSED:
        return Plan(argv, "refused", f"never allowed, even with approval: git {sub} (network, config or history "
                                     "tools)", text)
    if any(a == n or a.startswith(n + "=") for a in rest for n in GIT_ARG_NEVER):
        return Plan(argv, "refused", "never allowed, even with approval: submodules, signing or remote helpers", text)
    if any(a in ("--output", "-o") or a.startswith("--output=") for a in argv):
        return Plan(argv, "refused", "not on the allowed list: git --output", text)
    if any(a in GIT_REPO_OPTIONS or a.startswith(tuple(o + "=" for o in GIT_REPO_OPTIONS)) for a in argv[1:]):
        return Plan(argv, "refused", "never allowed, even with approval: git --git-dir / --work-tree / --namespace "
                                     "(git works only on the repository in the work folder)", text)
    listing = sub != "branch" or all(a in GIT_BRANCH_LIST for a in rest)
    if sub in READ_EXTERNAL["git"] and listing:
        return Plan(argv, "read", "read-only", text)
    if "git" in approval_programs and sub in GIT_APPROVAL:
        if sub == "commit" and not any(a in ("-m", "--message") or a.startswith(("-m", "--message=")) for a in rest):
            return Plan(argv, "refused", "git commit needs -m \"message\" (no editor can open here)", text)
        return Plan(argv, "approval", "local git change: runs only after the owner's click", text)
    allowed = sorted(READ_EXTERNAL["git"])
    return Plan(argv, "refused", f"not on the allowed list: git {sub} (only {', '.join(allowed)})".strip(), text)


def _touches_git_dir(arg: str) -> bool:
    """A path with a .git component (or one of Othman's .othman-* git helper files): file ops never touch those."""
    parts = [p for p in re.split(r"[\\/]+", arg.strip()) if p not in ("", ".")]
    return any(p.lower() in (".git",) or p.lower().startswith(".othman-") for p in parts)


def _plan_file_op(argv: list, work: Path, text: str) -> Plan:
    op = FILE_OPS[_program_name(argv[0])]
    flags = [a for a in argv[1:] if a.startswith("-")]
    paths = [a for a in argv[1:] if not a.startswith("-")]
    ok_flags = {"mkdir": {"-p"}, "copy": {"-r", "-R"}, "move": set(), "delete": {"-r", "-R", "-f", "-rf", "-fr"}}[op]
    if any(f not in ok_flags for f in flags):
        return Plan(argv, "refused", f"not on the allowed list: {argv[0]} {' '.join(flags)}", text)
    if any(c in a for a in paths for c in "*?[]"):
        return Plan(argv, "refused", "wildcards are not allowed for files that change: name each one", text)
    need = {"mkdir": 1, "copy": 2, "move": 2, "delete": 1}[op]
    if len(paths) < need or (op in ("copy", "move") and len(paths) != 2):
        return Plan(argv, "refused", f"usage: {argv[0]} " + ("SRC DST" if op in ("copy", "move") else "PATH"), text)
    for i, a in enumerate(paths):
        if not inside(work, a):
            return Plan(argv, "refused", f"path outside the work folder: {a}", text)
        if _touches_git_dir(a):
            return Plan(argv, "refused", "never allowed, even with approval: changing a .git folder or Othman's own "
                                         "git settings files", text)
        is_dest = op in ("copy", "move") and i == len(paths) - 1
        if (work / a.replace("\\", "/")).resolve() == work and not is_dest:
            return Plan(argv, "refused", "never allowed, even with approval: changing the work folder itself", text)
    return Plan(argv, "approval", f"{op} inside the work folder: runs only after the owner's click", text)


def _plan_python(argv: list, work: Path, text: str) -> Plan:
    if len(argv) < 2 or argv[1].startswith("-"):
        return Plan(argv, "refused", "never allowed, even with approval: python options (-c, -m, ...); only "
                                     "`python script.py` for a script inside the work folder", text)
    script = argv[1]
    if not script.lower().endswith(".py") or not inside(work, script):
        return Plan(argv, "refused", f"path outside the work folder: {script}" if not inside(work, script) else
                    "never allowed, even with approval: python runs only a .py script inside the work folder", text)
    if not (work / script.replace("\\", "/")).resolve().is_file():
        return Plan(argv, "refused", f"no such script in the work folder: {script}", text)
    return Plan(argv, "approval", "a script inside the work folder: runs only after the owner's click", text)


def plan(command: str, work: Path, *, approval_programs=None) -> Plan:
    """Decide, without running anything: read (run now), approval (ask the owner) or refused (never).
    `approval_programs` defaults to EMPTY (OTHMAN_CMD_APPROVAL off); the runner passes APPROVAL_PROGRAMS when on."""
    approval_programs = frozenset() if approval_programs is None else frozenset(approval_programs)
    work = Path(work).resolve()
    text = (command or "").strip()
    if not text:
        return Plan([], "refused", "empty command", text)
    if len(text) > MAX_CMD_CHARS:
        return Plan([], "refused", "command too long", text)
    if _SHELL_META.search(text):
        return Plan([], "refused", "shell operators (| > < & ; $ `) are not allowed: there is no shell", text)
    try:
        argv = split_words(text)
    except ValueError:
        return Plan([], "refused", "could not read the command (quotes)", text)
    if not argv:
        return Plan([], "refused", "empty command", text)
    if policy.secret_kind(text):
        return Plan([], "refused", "the command contains a secret", text)
    first = argv[0]
    if ("/" in first or "\\" in first or re.match(r"^[A-Za-z]:", first)) and not inside(work, first):
        return Plan(argv, "refused", f"program outside the work folder: {first}", text)
    prog = _program_name(first)
    is_python = prog in PYTHON_PROGRAMS and prog in approval_programs and first == argv[0] and \
        not ("/" in first or "\\" in first)
    if (prog in NEVER_PROGRAMS and not is_python) or first.lower().endswith(NEVER_EXTENSIONS):
        return Plan(argv, "refused", f"never allowed, even with approval: {prog} (an interpreter, shell or script "
                                     "could reach outside the work folder)", text)
    for a in [x for x in argv[1:] if _looks_like_path(x)] + _option_paths(argv):
        if a and not inside(work, a):
            return Plan(argv, "refused", f"path outside the work folder: {a}", text)
    if is_python:
        return _plan_python(argv, work, text)
    if prog in READ_BUILTINS:
        return Plan(argv, "read", "read-only", text)
    if prog == "git":
        return _plan_git(argv, text, approval_programs)
    if prog in FILE_OPS and prog in approval_programs:
        return _plan_file_op(argv, work, text)
    sub = _subcommand(argv)
    if prog in PACKAGE_INSTALLERS and not (prog in READ_EXTERNAL and sub in READ_EXTERNAL[prog]):
        return Plan(argv, "refused", f"package installers are never allowed: {prog} {sub}".strip(), text)
    allowed = READ_EXTERNAL.get(prog)
    if allowed is not None:
        if sub in allowed and not any(a in ("--output", "-o") or a.startswith("--output=") for a in argv):
            return Plan(argv, "read", "read-only", text)
        return Plan(argv, "refused", f"not on the allowed list: {prog} {sub} (only {', '.join(sorted(allowed))})", text)
    if prog in approval_programs:
        return Plan(argv, "approval", "on the approval list: runs only after the owner's click", text)
    return Plan(argv, "refused", f"not on the allowed list: {prog}", text)


# ------------------------------------------------------------------ read-only builtins (no shell, no process)

def _files(work: Path, args: list) -> list[Path]:
    out = []
    for a in args:
        if a.startswith("-"):
            continue
        p = (work / a.replace("\\", "/")).resolve()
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
        target = (work / (paths[0].replace("\\", "/") if paths else ".")).resolve()
        if not target.is_dir():
            return 1, "not a folder"
        rows = [f"{'<dir> ' if p.is_dir() else ''}{p.name}" + ("" if p.is_dir() else f"  {p.stat().st_size} B")
                for p in sorted(target.iterdir())]
        return 0, "\n".join(rows) or "(empty)"
    if prog == "tree":
        base = (work / (paths[0].replace("\\", "/") if paths else ".")).resolve()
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


def run_file_op(argv: list, work: Path) -> tuple[int, str]:
    """mkdir / copy / move / delete inside the work folder (re-checked here, at run time)."""
    op = FILE_OPS[_program_name(argv[0])]
    flags = {a for a in argv[1:] if a.startswith("-")}
    rec = bool(flags & {"-r", "-R", "-rf", "-fr"})
    force = bool(flags & {"-f", "-rf", "-fr"})
    paths = []
    for a in (x for x in argv[1:] if not x.startswith("-")):
        if not inside(work, a):
            return 126, f"refused: path outside the work folder: {a}"
        if _touches_git_dir(a):
            return 126, "refused: a .git folder is never changed by a file command"
        paths.append((work / a.replace("\\", "/")).resolve())
    if op == "mkdir":
        for p in paths:
            p.mkdir(parents="-p" in flags, exist_ok="-p" in flags)
        return 0, "made: " + ", ".join(str(p.relative_to(work)) for p in paths)
    if op == "delete":
        out = []
        for p in paths:
            if p == work:
                return 126, "refused: the work folder itself"
            if p.is_symlink() or p.is_file():
                p.unlink()
            elif p.is_dir():
                if not rec:
                    return 1, f"{p.relative_to(work)} is a folder: use -r"
                shutil.rmtree(p)                       # does not follow links out of the folder
            elif not force:
                return 1, f"no such file: {p.relative_to(work)}"
            out.append(str(p.relative_to(work)))
        return 0, "deleted: " + (", ".join(out) or "(nothing)")
    src, dst = paths
    if not src.exists():
        return 1, f"no such file: {src.relative_to(work)}"
    if dst.is_dir():
        dst = dst / src.name
    if dst == work or not dst.resolve().is_relative_to(work):
        return 126, "refused: destination outside the work folder"
    if op == "copy":
        if src.is_dir():
            if not rec:
                return 1, f"{src.relative_to(work)} is a folder: use -r"
            shutil.copytree(src, dst, symlinks=True)   # links are copied as links, never followed out
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
        return 0, f"copied: {src.relative_to(work)} -> {dst.relative_to(work)}"
    shutil.move(str(src), str(dst))
    return 0, f"moved: {src.relative_to(work)} -> {dst.relative_to(work)}"


# ------------------------------------------------------------------ running, approvals, log

@dataclass
class Pending:
    id: str
    argv: list
    text: str
    requested_by: str
    created: float
    reason: str = ""
    binding: str = ""        # sha256 of argv + work folder (+ the script's content for python)


@dataclass
class Result:
    ok: bool
    exit_code: int | None
    output: str
    seconds: float
    truncated: bool = False
    timed_out: bool = False
    killed: bool = False


BOT_DIR = Path(__file__).resolve().parents[2]          # the checkout Othman runs from


def resolve_program(prog: str, work: Path, *, env=None) -> Path:
    """The file that would REALLY run. PATH without the current folder, the bot's folder or the work folder; the
    real file (symlinks resolved) must carry an allowed name, must not be a script, and must not live in the work
    folder or the bot's folder. Raises CommandError otherwise."""
    env = os.environ if env is None else env
    bad_dirs = {Path.cwd().resolve(), Path(work).resolve(), BOT_DIR}
    keep = []
    for d in str(env.get("PATH", "")).split(os.pathsep):
        if not d or d in (".", "./", ".\\"):
            continue
        try:
            rd = Path(d).expanduser().resolve()
        except OSError:
            continue
        if any(rd == b or b in rd.parents for b in bad_dirs):
            continue
        keep.append(str(rd))
    found = shutil.which(prog, path=os.pathsep.join(keep))
    if not found:
        raise CommandError(f"program not found: {prog}")
    real = Path(found).resolve()
    if real.suffix.lower() in NEVER_EXTENSIONS:
        raise CommandError(f"{prog} resolves to a script ({real.name}); refused")
    if any(real == b or b in real.parents for b in bad_dirs):
        raise CommandError(f"{prog} resolves inside the work folder or the bot folder; refused")
    if prog in PYTHON_PROGRAMS:
        if not _PYTHON_EXE.match(real.name):
            raise CommandError(f"{prog} resolves to {real.name}, not a real Python; refused")
        return real
    names = ALLOWED_EXE_NAMES.get(prog)
    if names is not None and real.name.lower() not in names:
        raise CommandError(f"{prog} resolves to {real.name}, not the real {prog}; refused")
    return real


def unsafe_git_config(work: Path) -> str:
    """A reason when a repository in the work folder has config that can run a program, else ""."""
    work = Path(work)
    seen = 0
    for g in work.rglob(".git"):
        seen += 1
        if seen > 50:
            return "too many repositories in the work folder"
        if g.is_file():
            return f"{g.relative_to(work)} points to a repository elsewhere"
        cfg = g / "config"
        try:
            text = cfg.read_text(encoding="utf-8", errors="replace") if cfg.is_file() else ""
        except OSError:
            return f"cannot read {cfg.relative_to(work)}"
        m = GIT_RISKY_CONFIG.search(text)
        if m:
            return f"{cfg.relative_to(work)} sets «{m.group(0).strip()}»"
    return ""


def git_argv(argv: list) -> list:
    """git read commands as actually run: --no-pager first; --no-ext-diff --no-textconv for diff/show/log."""
    sub = _subcommand(argv)
    out = [argv[0], "--no-pager"] + argv[1:]
    if sub in ("diff", "show", "log"):
        i = out.index(sub)
        out = out[:i + 1] + ["--no-ext-diff", "--no-textconv"] + out[i + 1:]
    return out


def _child_env(prog: str = "", work: Path | None = None) -> dict:
    """Only what a program needs to start: no API keys, no tokens, nothing secret-shaped. For git: never a
    repository above the work folder, and no hooks or fsmonitor programs."""
    env = {k: v for k, v in os.environ.items() if k in _ENV_KEEP}
    env = {k: v for k, v in env.items() if not policy.secret_kind(v)}
    if prog == "git" and work is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(Path(work).parent)     # git checks the work folder, never above it
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        empty = Path(work).parent / ".othman-empty-gitconfig"
        try:
            if not empty.is_file() or empty.stat().st_size:
                empty.write_text("", encoding="utf-8")
        except OSError:
            pass
        env["GIT_CONFIG_GLOBAL"] = str(empty)                       # no user config: no aliases, pagers, diffs
        env.update({"GIT_AUTHOR_NAME": "Othman (approved by owner)", "GIT_AUTHOR_EMAIL": "othman@localhost",
                    "GIT_COMMITTER_NAME": "Othman (approved by owner)", "GIT_COMMITTER_EMAIL": "othman@localhost",
                    "GIT_TERMINAL_PROMPT": "0"})
        # hooks point at the null device (never a folder inside the work folder, where an approved file op could
        # plant a hook that the next approved commit would run)
        env.update({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.hooksPath",
                    "GIT_CONFIG_VALUE_0": os.devnull, "GIT_CONFIG_KEY_1": "core.fsmonitor",
                    "GIT_CONFIG_VALUE_1": "false"})
    return env


def _kill_group(pid: int) -> None:
    if sys.platform == "win32":
        return
    try:
        os.killpg(pid, signal.SIGKILL)           # the group id is the pid: started with start_new_session=True
    except (OSError, ProcessLookupError):
        pass


class _KillJob:
    """Windows Job Object with KILL_ON_JOB_CLOSE: closing or terminating it kills EVERY process in it, including
    grandchildren whose parent already exited. (No memory or process-count limits: those are the sandbox's job.)"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.CreateJobObjectW.restype = wintypes.HANDLE
        self.handle = self.k.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError("CreateJobObject failed")

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]
        info = EXT()
        info.Basic.LimitFlags = 0x2000                           # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.k.SetInformationJobObject(wintypes.HANDLE(self.handle), 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise OSError("SetInformationJobObject failed")

    def assign(self, proc: subprocess.Popen) -> None:
        from ctypes import wintypes
        if not self.k.AssignProcessToJobObject(wintypes.HANDLE(self.handle), wintypes.HANDLE(int(proc._handle))):
            raise OSError("AssignProcessToJobObject failed")

    def terminate(self) -> None:
        from ctypes import wintypes
        if self.handle:
            self.k.TerminateJobObject(wintypes.HANDLE(self.handle), 1)

    def close(self) -> None:
        if self.handle:
            self.k.CloseHandle(self.handle)                     # KILL_ON_JOB_CLOSE: everything left in it dies
            self.handle = None


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill a process AND everything it started: taskkill /T /F on Windows, the whole process group elsewhere."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)       # started with start_new_session=True
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


class Runner:
    def __init__(self, work: Path, log_path: Path, *, timeout: float = DEFAULT_TIMEOUT, clock=time.monotonic,
                 approval_programs=None):
        self.work, self.log_path, self.timeout, self.clock = Path(work).resolve(), Path(log_path), timeout, clock
        # None = OTHMAN_CMD_APPROVAL off: read-only, exactly as before. default_runner passes the list when it is on.
        self.approval_programs = frozenset() if approval_programs is None else frozenset(approval_programs)
        self.pending: dict[str, Pending] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._killed: set[str] = set()
        self._jobs: dict[str, "_KillJob"] = {}
        self._lock = threading.Lock()

    def _log(self, **rec) -> None:
        def clean(v):                                            # no secret reaches the audit log, even a refused one
            if isinstance(v, str):
                return policy.redact(v)
            if isinstance(v, list):
                return [clean(x) for x in v]
            return v
        rec = {"ts": _now(), **{k: clean(v) for k, v in rec.items()}}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def approvals_on(self) -> bool:
        return bool(self.approval_programs)

    def binding(self, argv: list) -> str:
        """What a click approves: the exact argv, the work folder and, for python, the script's bytes."""
        script = ""
        if _program_name(argv[0]) in PYTHON_PROGRAMS and len(argv) > 1:
            try:
                script = hashlib.sha256((self.work / argv[1].replace("\\", "/")).resolve().read_bytes()).hexdigest()
            except OSError:
                script = "missing"
        blob = json.dumps({"argv": list(argv), "work": str(self.work), "script": script}, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def request(self, command: str, *, requested_by: str) -> tuple[Plan, Pending | None, Result | None]:
        """Plan a command. Read-only AND typed by the owner: run now. Otherwise: park it for the owner's button.
        Refused: log and stop. A command proposed by the model or read from text never runs on its own."""
        p = plan(command, self.work, approval_programs=self.approval_programs)
        if p.kind == "refused":
            self._log(request=p.text[:300], requested_by=requested_by, decision="refused", reason=p.reason)
            return p, None, None
        if p.kind == "read" and requested_by == "owner_telegram":
            res = self._execute(p.argv, "r-" + secrets.token_hex(3))
            self._log(request=p.text[:300], requested_by=requested_by, decision="auto_read_only",
                      exit_code=res.exit_code, seconds=round(res.seconds, 2), truncated=res.truncated,
                      timed_out=res.timed_out)
            return p, None, res
        pid = secrets.token_hex(8)                               # one-time nonce
        pend = Pending(pid, list(p.argv), p.text, requested_by, self.clock(), p.reason, self.binding(p.argv))
        with self._lock:
            self.pending[pid] = pend
        self._log(request=p.text[:300], argv=p.argv, work=str(self.work), requested_by=requested_by,
                  decision="waiting_for_owner", id=pid, reason=p.reason)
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
        # the click approves exactly what was shown: re-plan and re-hash; anything changed is refused
        again = plan(" ".join(_quote(a) for a in pend.argv), self.work, approval_programs=self.approval_programs)
        if again.kind == "refused" or again.argv != pend.argv or self.binding(pend.argv) != pend.binding:
            self._log(id=pid, request=pend.text[:300], decision="refused_changed", by=by,
                      reason=again.reason if again.kind == "refused" else "the command or script changed")
            return pend, None, "changed"
        res = self._execute(pend.argv, pid)
        self._log(id=pid, request=pend.text[:300], requested_by=pend.requested_by, decision="approved", by=by,
                  exit_code=res.exit_code, seconds=round(res.seconds, 2), truncated=res.truncated,
                  timed_out=res.timed_out, killed=res.killed)
        return pend, res, "approved"

    def _execute(self, argv: list, rid: str) -> Result:
        t0 = self.clock()
        prog = _program_name(argv[0])
        if prog in READ_BUILTINS:
            try:
                code, out = run_builtin(argv, self.work)
            except (OSError, ValueError) as e:
                code, out = 1, f"error: {type(e).__name__}"
            return self._result(code, out, t0)
        if prog in FILE_OPS and prog in self.approval_programs:
            try:
                code, out = run_file_op(argv, self.work)
            except (OSError, ValueError, shutil.Error) as e:
                code, out = 1, f"error: {type(e).__name__}"
            return self._result(code, out, t0)
        if prog in PYTHON_PROGRAMS:
            argv = [argv[0], "-E", "-s"] + argv[1:]            # no PYTHON* variables, no user site-packages
        if prog == "git":
            why = unsafe_git_config(self.work)
            if why:
                return self._result(126, f"refused: {why}", t0)
            argv = git_argv(argv)
        try:
            exe = resolve_program(prog, self.work)
        except CommandError as e:
            return self._result(127, str(e), t0)
        win = sys.platform == "win32"
        # Windows: start suspended, put in a kill-on-close Job Object, then resume (no process escapes the job)
        kw = {"creationflags": 0x00000200 | 0x00000004} if win else {"start_new_session": True}
        job = None
        try:
            if win:
                job = _KillJob()
            proc = subprocess.Popen([str(exe)] + argv[1:], cwd=self.work, env=_child_env(prog, self.work),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
            if job is not None:
                try:
                    job.assign(proc)
                except OSError:
                    proc.kill()
                    raise
                from .sandbox import _resume
                _resume(proc)
        except OSError as e:
            if job is not None:
                job.close()
            return self._result(126, f"could not start: {type(e).__name__}", t0)
        with self._lock:
            self._procs[rid] = proc
            if job is not None:
                self._jobs[rid] = job
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill(rid, proc)
            out, _ = proc.communicate()
        finally:
            with self._lock:
                self._procs.pop(rid, None)
                job = self._jobs.pop(rid, None)
                killed = rid in self._killed and not timed_out
                self._killed.discard(rid)
            if job is not None:
                job.close()                       # kills anything the program left behind, even if it has exited
            elif not win:
                _kill_group(proc.pid)             # same on POSIX: leftovers in its process group
        r = self._result(proc.returncode, (out or b"").decode("utf-8", errors="replace"), t0)
        r.timed_out, r.killed = timed_out, killed
        return r

    def _kill(self, rid: str, proc: subprocess.Popen) -> None:
        with self._lock:
            job = self._jobs.get(rid)
        if job is not None:
            job.terminate()
        kill_tree(proc)

    def _result(self, code, out: str, t0: float) -> Result:
        out = policy.redact(out)
        trunc = len(out) > MAX_OUTPUT
        return Result(code == 0, code, out[:MAX_OUTPUT], self.clock() - t0, truncated=trunc)

    def kill_all(self) -> list[str]:
        """/stop: kill every running command AND its child processes at once. Returns their ids."""
        with self._lock:
            procs = dict(self._procs)
            self._killed.update(procs)
        for rid, proc in procs.items():
            self._kill(rid, proc)
        return list(procs)

    def running(self) -> int:
        with self._lock:
            return len(self._procs)


def _quote(word: str) -> str:
    """One word written so that split_words() reads back exactly that word (adjacent quoted parts join up).
    Double quotes are wrapped in single quotes, everything else in double quotes."""
    if word and not any(c.isspace() or c in "\"'" for c in word):
        return word
    if not word:
        return '""'
    out = []
    for chunk in re.findall(r'"+|[^"]+', word):
        out.append(f"'{chunk}'" if chunk[0] == '"' else f'"{chunk}"')
    return "".join(out)


def default_runner(env=None) -> Runner:
    from .paths import app_data_dir
    return Runner(work_dir(env), app_data_dir(env) / "commands.log.jsonl",
                  approval_programs=APPROVAL_PROGRAMS if approval_enabled(env) else None)
