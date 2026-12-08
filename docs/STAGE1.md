# Stage 1: memory, task list, security policy (owner's spec "full assistant")

Everything runs on the owner's PC. The model stays Groq. No server, no paid service, no Mizan access, and `__version__` stays at 1.1.

## 1. Persistent memory (`notes.py`, Telegram)

* **Storage.** Facts live in the existing local SQLite notebook (`notes.sqlite3` in Othman's data folder). Each fact has a creation date, an update date, and a source (`origin`: `telegram` = the owner, `claude` = taught through MCP), plus an optional `cites` link to a library source.
* **History.** A changed fact keeps its old value. `note_history` stores the old fact and topic, when it changed, and who changed it. Re-saving the same value adds no history line. `/forget` deletes the fact **and** its history: forgotten means gone.
* **Telegram commands.**
  * `/remember fact` stores a new fact.
  * `/remember topic: value` keeps one current value per topic. A new value replaces the old one, and the old value goes to the history.
  * `/memory` lists the facts; `/memory word` searches them.
  * `/forget ID` deletes a fact.
  * `/calibration` shows the scored yes/no memory, which is what `/memory` used to show.
  * A new 📝 «ذاكرتي» tool button in the 🧰 panel opens the memory.
* **Secrets are refused, with the reason.** Passwords, card numbers (15 or 16 digits that pass the Luhn check), API keys, tokens and private keys are rejected through `policy.py`, both before the database and in every write path: Telegram, MCP, sync and update.
* **Location.** The data stays in the **existing** data folder (`%LOCALAPPDATA%\calibrated-assistant`), not the new `%LOCALAPPDATA%\Othman`, because moving it would orphan the memory Othman already has. To use another folder, set `OTHMAN_DATA_DIR` in `settings.json`.

## 2. A task list that survives restarts (`tasks.py`)

* **Statuses** follow the spec: `queued`, `in_progress` (stored as `running`, so synced devices and old records keep working), `waiting_on_owner` (new), `done` and `canceled`. `failed` is kept for honest reporting.
* **`resume_note`** carries enough to continue: why the task waits, or which step it was at when the PC restarted.
* **After a restart.** `recover()` moves `in_progress` tasks back to `queued` with a resume note, or to `failed` after too many restarts. `waiting_on_owner` tasks are never claimed or resumed. `release()` puts a waiting task back in the queue with the owner's answer, and `open_tasks()` lists everything that isn't finished.
* **`/tasks`** shows them all, with a cancel button for open and waiting tasks.

## 3. One security policy (`policy.py`)

* **Secrets.** `secret_kind`, `refuse`, `redact` and `reason` are used by `notes.py`, `telegram_bot.py` (logs and outgoing text), `sync.py` and `web.py`.
* **Actions.** `send`, `publish`, `delete` and `spend` need the owner's own Telegram click (`check_action(..., by="owner_telegram_click", owner_clicked=True)`). Unknown actions are denied by default, and no other actor (scheduler, model, Othman) can stand in for the owner.
* **Proof there is no bypass** (`tests/test_policy.py`):
  * every write path refuses secrets;
  * Telegram refuses before the database is touched;
  * the log and outgoing scrubbers are the policy's own functions;
  * **no other module may define its own secret pattern** (AST check).
  
  The one exception is `pool.py`, the Mizan submission path, which is frozen by the owner's rule.

## 4. Capability skills (UNTESTED until the academy)

There are three new seed skills: `persistent-memory-with-history`, `resumable-task-queue` and `security-policy-gate`. Each is tagged `academy:<task>`.

* `/skill_test` **refuses** them, because their own code passing proves nothing.
* They become TESTED only when Othman's **real** model passes the matching academy task's hidden tests (`l2-fact-history`, `l2-task-resume`, `l2-action-gate`). A `skill_test` record that points to the passing attempt is written at the same time.
* Editing a recipe voids the mark, as for every skill.

## 5. Academy tasks (outside the repo)

`level-2.py` is a generator with four tasks: memory with history, task list after a restart, action gate, and secret guard. Each exam gets new values and new stated conditions. It was checked on 12 seeds: the reference solution passed all 48 tasks, and a solution that ignores the stated condition was caught in 48 of 48.

## Rollback

Revert this branch's merge commit. The changes are additive:

* the new `note_history` table and `resume_note` field are ignored by older code;
* `/forget` for books is still available as `/book_delete`;
* calibration memory is still available as `/calibration`.
