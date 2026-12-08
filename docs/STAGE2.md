# Stage 2: commands with approval, background workers, honest capabilities

Everything runs on the owner's PC. Nothing touches Mizan, and `__version__` stays 1.1.

## 1. Commands on the PC (`commands.py`, `/cmd`)

* **Off by default.** Set `OTHMAN_COMMANDS=1` to turn it on. The work folder is `OTHMAN_WORK_DIR` (default `~/Desktop/Othman/work`).
* **Allowlist.** A program that is not on the list is refused outright, even with approval. The list lives in `commands.py` only, so adding to it is a reviewed code change, never a Telegram action. Today it contains:
  * the Python read-only builtins `ls`/`dir`, `cat`/`type`, `head`, `tail`, `wc`, `grep`/`findstr`, `tree` and `pwd`;
  * `git` read-only subcommands: `status`, `log`, `diff`, `show`, `branch`, `rev-parse`, `ls-files`;
  * `pip list` and `pip show`.
* **`APPROVAL_PROGRAMS` is empty.** No program runs after a click today. The approval machinery (buttons, owner-only, 10-minute expiry, exact words) stays in place and is tested with a test-only list.
* **Package installers** (`pip install`, `npm`, `npx`, `uv`, `uvx`, `pipx`, `winget`, `choco` and others) are refused outright.
* **The real file is checked, not just the typed name.**
  * `shutil.which()` searches a PATH without `.`, the current folder, the bot's own folder or the work folder.
  * The real file, with symlinks resolved, must have the allowed name (`git`/`git.exe`, `pip`/`pip.exe`).
  * It must not be a script (`.bat`, `.cmd`, `.ps1` and similar).
  * It must not live in the work folder or the bot's folder.
* **No shell.** `split_words` keeps backslashes. `| & ; < > $ \`` are refused.
* **Paths.** The program path, path arguments, `--opt=VALUE` and `-oVALUE`, and the word after `--git-dir`, `--work-tree`, `-C`, `--output`, `-o`, `--file`, `-f` or `--directory` must resolve inside the work folder. Otherwise the command is refused.
* **git**
  * `GIT_CEILING_DIRECTORIES` is set to the work folder's **parent**.
  * `GIT_CONFIG_GLOBAL` points to an empty file, `GIT_CONFIG_NOSYSTEM` is on, and hooks and fsmonitor are off.
  * Commands run with `--no-pager`; `diff`, `show` and `log` also get `--no-ext-diff --no-textconv`.
  * A repository in the work folder whose `.git/config` sets `diff.external`, `textconv`, `core.pager`, an alias, an include, fsmonitor, `hooksPath`, `sshCommand`, an editor or askpass is refused. So is a `.git` file that points elsewhere.
* **Process trees.**
  * **Windows:** every started program goes into a **Job Object** with kill-on-close. It is started suspended, assigned to the job, then resumed. Closing the job at the end, on timeout or on `/stop` kills every process in it, including a grandchild whose parent already exited.
  * **Elsewhere:** the process group is killed at the end, on timeout and on `/stop`.
* **Limits.** Each command has a 30-second limit and a 6,000-character output cap. Output is redacted, and the child process gets no keys or tokens.
* **Log.** Every request is logged with who asked, the decision and the result.

## 2. Background workers and `/stop`

* **Workers.** The task worker already ran tasks on worker threads separate from the chat loop: at most 2, each claiming one task from the list, so Othman keeps replying.
* **`/stop`** marks every running task canceled **at once**, kills every running command with its whole process tree, pauses the workers (nothing new starts) and lists what stopped. A stopped task's late result is thrown away, and the owner gets no second message.
* **`/resume`** lets the workers claim tasks again.

## 3. Capabilities from what is actually on (`capabilities.py`)

* **`detect(bot)`** checks the live features: the model, the memory store, the task list, worker threads, the command runner (with `OTHMAN_COMMANDS`), the sandbox, voice tools, the library, and the academy bank.
* **The same list feeds two places:**
  * the chat instructions (`prompt_block`), where the model may claim only what is ON;
  * the answer to «شو بتقدر تعمل؟» and `/قدراتي` (`describe`), which uses no model.
* **Things the policy forbids** (messaging others, publishing, spending, sending to Mizan) are stated as never available.
* **The library summary** («ماذا تعرف») no longer claims fixed abilities; it points to `/قدراتي`.

## Capability skills and academy tasks

There are three new UNTESTED seed skills: `approved-command-runner`, `background-workers-stop` and `honest-capabilities`. Each becomes TESTED only when its academy task passes: `l2-command-gate`, `l2-worker-stop` and `l2-capability-list`. All three were added to the external `level-2.py` generator, which was checked on 12 seeds: the reference solution passed all 84 tasks, and a solution that ignores the stated condition was caught in 84 of 84.

Generated banks are now zlib-compressed inside the sandbox, so a larger bank fits the sandbox output limit.

## Rollback

Revert the merge commit. With `OTHMAN_COMMANDS` unset, the command feature is off.
