# Stage 2: commands with approval, background workers, honest capabilities

Everything runs on the owner's PC. Nothing touches Mizan, and `__version__` stays 1.1.

## 1. Commands on the PC (`commands.py`, `/cmd`)

* **Off by default.** Set `OTHMAN_COMMANDS=1` to turn it on. The work folder is `OTHMAN_WORK_DIR` (default `~/Desktop/Othman/work`).
* **No shell.** A command is split into words and run directly. `| & ; < > $ \`` are refused outright.
* **Paths.** Every argument that looks like a path must resolve inside the work folder. Absolute paths, `..`, `~` and other drives are **refused**, and a refusal cannot be approved.
* **Read-only commands run at once.** `ls`/`dir`, `cat`/`type`, `head`, `tail`, `wc`, `grep`/`findstr`, `tree` and `pwd` are implemented in Python. A few read-only subcommands also run at once: `git status|log|diff|show|branch|rev-parse|ls-files`, `pip list|show` and version checks.
* **Everything else waits for the owner.** The owner gets «✅ وافق / ❌ ارفض» buttons in Telegram with the full command and the work folder.
  * Only the owner's click runs it (`policy.check_action(..., by="owner_telegram_click")`); a scheduler, the model or Othman are denied.
  * An approval expires after 10 minutes and runs exactly the stored words.
* **Limits.** Each command has a 30-second limit and a 6,000-character output cap. Output passes `policy.redact`, and the child process gets no API keys or tokens.
* **Log.** `<data dir>/commands.log.jsonl` records the request, who asked, the decision (auto_read_only / waiting_for_owner / approved / rejected / expired / denied_not_owner / refused) and the result.

## 2. Background workers and `/stop`

* **Workers.** The task worker already ran tasks on worker threads separate from the chat loop: at most 2, each claiming one task from the list, so Othman keeps replying.
* **`/stop`** marks every running task canceled **at once**, kills every running command, pauses the workers (nothing new starts) and lists what stopped. A stopped task's late result is thrown away, and the owner gets no second message.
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
