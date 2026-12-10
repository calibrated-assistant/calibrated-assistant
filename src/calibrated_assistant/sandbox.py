"""Isolated Python runs (the owner's brief, item 4). OFF by default.

Turn it on only by setting OTHMAN_SANDBOX=1 (on the PC: add "OTHMAN_SANDBOX": "1" to settings.json and restart).

Each run:
  * a fresh temporary working folder, deleted right after the run (also on timeout or error);
  * a separate `python -I -S` process: isolated mode, no user site-packages, no PYTHON* variables;
  * an EMPTY environment: no API keys, no tokens, no settings (only what Windows itself needs to start a process);
  * a wall-clock time limit (default 60 s) and a memory limit (default 512 MB):
      Linux: RLIMIT_AS / RLIMIT_CPU / RLIMIT_FSIZE / RLIMIT_NOFILE, and no network namespace when `unshare -rn`
      is available;  Windows: a Job Object (memory cap, one process only, killed when Othman closes it);
  * an audit hook installed before the code starts that refuses: sockets and DNS (no network), opening any file
    outside the temp folder (reading the Python standard library is allowed), subprocess / os.system / exec /
    spawn / fork, ctypes, loading native modules from outside Python, and changing the hook itself.

Honest limits: this is a guard for code the owner asked Othman to run, not a VM. Python audit hooks are strong
but not a security boundary against deliberately hostile code, so keep it owner-only (the Telegram bot is paired
to one user) and off unless needed. The output is capped (20,000 characters).
"""
from __future__ import annotations

import os
import shutil
import re
import subprocess
import sys
import sysconfig
import hashlib
import tempfile
import time
from dataclasses import dataclass, field

DEFAULT_TIMEOUT = 60.0
DEFAULT_MEMORY_MB = 512
MAX_CODE_CHARS = 20_000
MAX_OUTPUT_CHARS = 20_000


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_SANDBOX", "")).strip().lower() in ("1", "true", "yes", "on")


class SandboxDisabled(RuntimeError):
    pass


SANDBOX_MARK = "_othman_sandbox_runner"


def runner(env=None, **kw):
    """A code runner that goes ONLY through run_python (the isolated sandbox). It carries a mark that
    is_sandbox_runner() checks, so self-learning can refuse any other runner (bare exec / subprocess)."""
    def run(code: str):
        return run_python(code, env=env, **kw)
    setattr(run, SANDBOX_MARK, True)
    return run


def is_sandbox_runner(fn) -> bool:
    return bool(fn is not None and getattr(fn, SANDBOX_MARK, False) is True)


# Self-learned code is checked BEFORE it goes to the sandbox (defence in depth: the audit hook blocks these at run
# time too). Anything matching is never run; self-learning counts the attempt as failed.
_UNSAFE_CODE = re.compile(
    r"\b(?:subprocess|os\.system|os\.popen|os\.exec\w*|os\.spawn\w*|os\.fork|pty|ctypes|socket|urllib|"
    r"http\.client|requests|httpx|shutil\.rmtree|importlib|__import__|builtins|sys\.modules|eval|exec|compile|"
    r"globals|__subclasses__|__globals__|__code__)\b|\bopen\s*\([^)]*['\"][wax+]")


def static_check(code: str) -> str:
    """The first unsafe construct in the code, or "" when none is found."""
    m = _UNSAFE_CODE.search(code or "")
    return m.group(0) if m else ""


@dataclass
class RunResult:
    ok: bool
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    seconds: float = 0.0
    limits: dict = field(default_factory=dict)
    error: str = ""
    code_sha: str = ""          # SHA-256 of exactly the code that ran (skills / academy evidence)
    profile: str = "stdlib"     # stdlib (this sandbox) | agent (phase 2, docs/ACADEMY_SPEC.md 7.2)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "exit_code": self.exit_code, "stdout": self.stdout, "stderr": self.stderr,
                "timed_out": self.timed_out, "seconds": round(self.seconds, 2), "limits": self.limits,
                "error": self.error, "code_sha": self.code_sha, "profile": self.profile}


# The guard runs inside the child before the user's code. Paths are passed as argv, never via the environment.
_GUARD = r'''
import sys, os
_TMP = os.path.realpath(sys.argv[1])
_READ = tuple(os.path.realpath(p) for p in sys.argv[2:] if p)
del sys.argv[1:]
def _inside(p, roots):
    try:
        p = os.path.realpath(os.fsdecode(p))
    except Exception:
        return False
    return any(p == r or p.startswith(r + os.sep) for r in roots)
_BLOCK_PREFIX = ("socket.", "subprocess.", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "os.forkpty",
                 "ctypes.", "winreg.", "_winapi.", "msvcrt.")
_BLOCK = {"os.system", "os.startfile", "os.kill", "os.putenv", "os.unsetenv", "pty.spawn", "sys.addaudithook",
          "sys.setprofile", "sys.settrace", "webbrowser.open", "urllib.Request", "http.client.connect",
          "ftplib.connect", "smtplib.connect", "imaplib.open", "poplib.connect", "nntplib.connect",
          "telnetlib.Telnet.open", "sqlite3.enable_load_extension", "sqlite3.load_extension"}
def _hook(event, args):
    if event in _BLOCK or event.startswith(_BLOCK_PREFIX):
        raise PermissionError("sandbox: " + event + " is not allowed")
    if event == "import" and args and str(args[0]).split(".")[0] in ("ctypes", "_ctypes", "socket", "_socket", "ssl", "_ssl", "subprocess", "_posixsubprocess", "multiprocessing", "winreg", "_winapi"):
        raise PermissionError("sandbox: import " + str(args[0]) + " is not allowed")
    if event == "open" and args:
        path, mode = args[0], (args[1] if len(args) > 1 else "r")
        if isinstance(path, int):
            return
        write = isinstance(mode, str) and any(c in mode for c in "wax+")
        if isinstance(mode, int):
            write = bool(mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))
        if _inside(path, (_TMP,)):
            return
        if not write and _inside(path, _READ):
            return
        raise PermissionError("sandbox: file access outside the sandbox folder is not allowed")
    if event in ("os.listdir", "os.scandir") and args and _inside(args[0], _READ):
        return
    if event in ("os.listdir", "os.scandir", "os.chdir", "os.remove", "os.rename", "os.rmdir", "os.mkdir",
                 "shutil.rmtree", "shutil.copyfile", "shutil.move", "os.chmod", "os.symlink", "os.link", "os.truncate",
                 "os.utime", "glob.glob") and args:
        if not all(_inside(a, (_TMP,)) for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))):
            raise PermissionError("sandbox: " + event + " outside the sandbox folder is not allowed")
os.chdir(_TMP)
for _k in list(os.environ):
    del os.environ[_k]
sys.addaudithook(_hook)
del _hook
_code = open("snippet.py", encoding="utf-8").read()
exec(compile(_code, "snippet.py", "exec"), {"__name__": "__main__", "__builtins__": __builtins__})
'''


def _stdlib_roots() -> list[str]:
    roots = set()
    for key in ("stdlib", "platstdlib"):
        p = sysconfig.get_paths().get(key)
        if p:
            roots.add(p)
    for p in (sys.base_prefix, sys.prefix):
        if sys.platform == "win32":
            roots.add(os.path.join(p, "DLLs"))
            roots.add(os.path.join(p, "Lib"))
    return sorted(r for r in roots if r and os.path.isdir(r))


def _child_env() -> dict:
    """Nothing from Othman's environment, except what Windows needs to start Python at all."""
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    if sys.platform == "win32":
        for k in ("SYSTEMROOT", "SystemRoot", "WINDIR"):
            if os.environ.get(k):
                env[k] = os.environ[k]
    return env


def _posix_limits(memory_mb: int, cpu_s: int):
    def apply():
        import resource
        mem = memory_mb * 1024 * 1024
        for res, val in ((resource.RLIMIT_AS, mem), (resource.RLIMIT_CPU, cpu_s),
                         (resource.RLIMIT_FSIZE, 50 * 1024 * 1024), (resource.RLIMIT_NOFILE, 64),
                         (getattr(resource, "RLIMIT_CORE", None), 0)):
            if res is None:
                continue
            try:
                resource.setrlimit(res, (val, val))
            except (ValueError, OSError):
                pass
        os.setsid()
    return apply


_UNSHARE_OK: bool | None = None


def _unshare_prefix() -> list[str]:
    """['unshare', '-rn'] when a private network namespace works here (no network at all), else []."""
    global _UNSHARE_OK
    if sys.platform != "linux":
        return []
    exe = shutil.which("unshare")
    if not exe:
        return []
    if _UNSHARE_OK is None:
        try:
            _UNSHARE_OK = subprocess.run([exe, "-rn", "true"], capture_output=True, timeout=5).returncode == 0
        except Exception:
            _UNSHARE_OK = False
    return [exe, "-rn"] if _UNSHARE_OK else []


class _WinJob:
    """A Windows Job Object: memory cap per process, at most one process, everything killed on close."""

    def __init__(self, memory_mb: int):
        import ctypes
        from ctypes import wintypes
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.CreateJobObjectW.restype = wintypes.HANDLE
        self.handle = self.k.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError("CreateJobObject failed")

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        info = EXT()
        # PROCESS_MEMORY 0x100 | JOB_MEMORY 0x200 | ACTIVE_PROCESS 0x8 | KILL_ON_JOB_CLOSE 0x2000 | DIE_ON_UNHANDLED 0x400
        info.Basic.LimitFlags = 0x100 | 0x200 | 0x8 | 0x2000 | 0x400
        info.Basic.ActiveProcessLimit = 1
        info.ProcessMemoryLimit = info.JobMemoryLimit = memory_mb * 1024 * 1024
        if not self.k.SetInformationJobObject(wintypes.HANDLE(self.handle), 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise OSError("SetInformationJobObject failed")

    def assign(self, proc: subprocess.Popen) -> None:
        import ctypes
        from ctypes import wintypes
        if not self.k.AssignProcessToJobObject(wintypes.HANDLE(self.handle), wintypes.HANDLE(int(proc._handle))):
            raise OSError("AssignProcessToJobObject failed")

    def close(self) -> None:
        if self.handle:
            self.k.CloseHandle(self.handle)
            self.handle = None


def run_python(code: str, *, timeout: float = DEFAULT_TIMEOUT, memory_mb: int = DEFAULT_MEMORY_MB,
               env=None, python: str | None = None, force: bool = False) -> RunResult:
    """Run `code` in the sandbox. Raises SandboxDisabled unless OTHMAN_SANDBOX=1 (or force=True in tests)."""
    if not force and not enabled(env):
        raise SandboxDisabled("the sandbox is off (set OTHMAN_SANDBOX=1 to turn it on)")
    code = code or ""
    sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
    if len(code) > MAX_CODE_CHARS:
        return RunResult(False, None, "", "", error=f"code longer than {MAX_CODE_CHARS} characters", code_sha=sha)
    limits = {"timeout_s": timeout, "memory_mb": memory_mb, "network": "blocked", "env": "empty",
              "files": "temp folder only"}
    work = tempfile.mkdtemp(prefix="othman-sbx-")
    t0 = time.monotonic()
    job = None
    try:
        with open(os.path.join(work, "snippet.py"), "w", encoding="utf-8") as f:
            f.write(code)
        with open(os.path.join(work, "_guard.py"), "w", encoding="utf-8") as f:
            f.write(_GUARD)
        # on Windows a venv python.exe is a launcher that starts a second process; the job allows one, so use the base
        exe = python or (getattr(sys, "_base_executable", "") if sys.platform == "win32" else "") or sys.executable
        cmd = _unshare_prefix() + [exe, "-I", "-S", "-B", os.path.join(work, "_guard.py"), work] + _stdlib_roots()
        limits["netns"] = bool(cmd and cmd[0].endswith("unshare"))
        kw: dict = dict(cwd=work, env=_child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE)
        if sys.platform == "win32":
            kw["creationflags"] = 0x08000000 | 0x00000004      # CREATE_NO_WINDOW | CREATE_SUSPENDED
        else:
            kw["preexec_fn"] = _posix_limits(memory_mb, int(timeout) + 1)
        if sys.platform == "win32":
            job = _WinJob(memory_mb)                          # fail closed: no job object, no run
        proc = subprocess.Popen(cmd, **kw)
        if job is not None:
            try:
                job.assign(proc)
            except OSError:
                proc.kill()
                raise
            _resume(proc)
        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            out, err = proc.communicate()
        dec = lambda b: (b or b"").decode("utf-8", errors="replace")[:MAX_OUTPUT_CHARS]
        rc = proc.returncode
        return RunResult(ok=(rc == 0 and not timed_out), exit_code=rc, stdout=dec(out), stderr=_tidy(dec(err), work),
                         timed_out=timed_out, seconds=time.monotonic() - t0, limits=limits, code_sha=sha)
    except OSError as e:
        return RunResult(False, None, "", "", seconds=time.monotonic() - t0, limits=limits,
                         error=f"sandbox could not start ({type(e).__name__})", code_sha=sha)
    finally:
        if job is not None:
            job.close()
        shutil.rmtree(work, ignore_errors=True)


def _resume(proc: subprocess.Popen) -> None:
    """Resume the main thread of a process created suspended (Windows), after it joined the job."""
    import ctypes
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess(ctypes.c_void_p(int(proc._handle)))


def _tidy(err: str, work: str) -> str:
    """Hide the guard's frames and the temp path from tracebacks."""
    lines = [ln for ln in err.splitlines() if "_guard.py" not in ln]
    return "\n".join(lines).replace(work, "<sandbox>")


def format_result(r: RunResult, lang: str = "ar") -> str:
    head = ("✅ اشتغل الكود بالصندوق المعزول" if r.ok else "❌ الكود ما نجح بالصندوق المعزول") if lang == "ar" else \
        ("✅ Ran in the sandbox" if r.ok else "❌ Failed in the sandbox")
    bits = [f"{head} ({r.seconds:.1f}s)"]
    if r.timed_out:
        bits.append("انتهى الوقت المسموح." if lang == "ar" else "Time limit reached.")
    if r.error:
        bits.append(r.error)
    if r.stdout.strip():
        bits.append("stdout:\n" + r.stdout.strip()[:3000])
    if r.stderr.strip():
        bits.append("stderr:\n" + r.stderr.strip()[-2000:])
    return "\n".join(bits)
