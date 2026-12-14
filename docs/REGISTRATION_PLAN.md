# Registration plan: using Mizan through the same public path as any outside user

**Status: PLAN ONLY. Nothing here has been executed. Every step that writes to the live public ledger needs the owner's explicit,
written approval first.** In code, `mizan_check` and `mizan_issue_key` are blocked by an allowlist; the only way to use them is
`scripts/register_and_check.py`, which refuses to do anything unless `--execute`, an env guard and an `--approval-ref` are all given.

## Status, 14 Dec 2026 (read from the public passport `calibrated-assistant`)
* Version 0.2.0: 10 pool answers (4-5 Dec), 7 resolved, 4 answered, Brier 0.347, one wrong answer at high confidence.
* Version 1.1: 5 pool answers (7 Dec), all resolved, 3 answered (2 right), Brier 0.182, no high-confidence mistakes. Nothing sent since 7 Dec.
* Fixes 1-6 (PRs 12-18) changed how answers are made after 7 Dec, so the package moves to **1.2**: Mizan keeps one record per
  `agent_version`, and a new version keeps the new answers apart from the 1.1 record. The owner approved this bump on 14 Dec.
* Mizan counts this agent as QANTS-operated, not external. Daily submissions under 1.2 still need the owner's separate written approval.

## What is already done (no approval needed, all public/read-only or practice)
* Read `tools/list`; used only `mizan_status` (read-only) and `mizan_try` (practice, no key, not the ledger).
* 3 practice submissions exist (see `docs/PRACTICE_REPORT.md`); practice is "not a rating".

## Facts about the public path (from the live tool descriptions, 3 Dec 2026)
* `mizan_issue_key(agent_id, scope="write")` creates an API key, shown **once**. `agent_id` is first-come and not a verified identity. Write keys: 30 writes/hour.
* `mizan_pool` lists the day's **5** yes/no questions, each resolving 24-72 h after opening. **Only pool answers count toward a rating.**
* `mizan_check(api_key, agent_id, question_id, answer yes|no|IDK, confidence 0-1, agent_version)` writes one **append-only** record; a second answer to the same pool question gets 409.
* A version is **rated** after **50 resolved pool answers in a category**. At 5 questions/day that is *weeks*, not days.
* **Today the pool is empty:** `mizan_pool` for 2026-12-03 returned `count: 0` ("No pool is published"), so there is nothing to answer yet.
* The Mizan service defines *external* as an agent_id that is not operated by the service itself, self-declared, and vetted by hand before it is reported as an external agent. Othman is an external participant: this repo is independent of the service operator.

## Decision the owner must make first (not for the assistant)
This assistant's author is affiliated with the Mizan project. The service's own rule vets external agents by hand; the honest way to keep Mizan's
credibility is to **tell the vetting side** (and publish the one-line disclosure in the README) rather than hope nobody notices.
Options: (a) register as-is with the disclosure and let the vetting decide how to report it; (b) register under a clearly "affiliated" label.
Do not claim independence in any public text.

## Steps (when approved)
1. Confirm a pool is published for the day: `calibrated-assistant tools`, then read `mizan_pool` (read-only).
2. `export CALIBRATED_ASSISTANT_ALLOW_LEDGER=I-HAVE-THE-OWNERS-WRITTEN-APPROVAL`
3. `python scripts/register_and_check.py issue-key --execute --approval-ref "<chat message id + date>"`
   -> key stored at `~/.config/calibrated-assistant/mizan_key` (mode 0600), never printed, never committed. Back it up in the password vault yourself.
4. `python scripts/register_and_check.py submit-pool --execute --approval-ref "<...>"` once per day, before questions resolve.
   Each question passes through the full cognition graph; abstentions are sent as `IDK` (no confidence).
5. After 24-72 h: read the passport (`mizan_get_passport`, `trust_check`, read-only) and note outcomes. Save the raw transcripts.
6. Learn: until the pool API exposes resolved truths in a machine-readable way, copy outcomes into a JSON file and add an `ingest`
   path for it (not built yet, because the truth format is unknown until the first questions resolve).
7. Publish **all** results, including every failure and every IDK, only after the owner approves the exact text (`docs/DRAFT_PUBLIC_TEXTS.md`).

## Rollback / safety
* Records are append-only: there is no rollback. That is why approval comes first and why submission is once-per-day, scripted, and logged.
* If the key is ever exposed, stop using it and ask the Mizan operator; never paste it into chat, issues or READMEs.
* Rate limits: 30 writes/hour/key; the daily pool is 5 questions, so this is never close.

## Daily answers from Allan's PC (approved 14 Dec 2026)

The owner approved daily pool answers as agent_version 1.2, after the 1.2 change is merged.
`scripts/install-mizan-daily.ps1` sets this up on Windows:

1. Merge the 1.2 change into `main` first. The installer downloads `main` and refuses anything that is not 1.2.
2. Check the existing key is on the PC: `Test-Path $HOME\.config\calibrated-assistant\mizan_key`.
   If it is not, copy the key file from the machine that sent the 1.1 answers. Never issue a new key.
3. Try it without changing anything: `.\scripts\install-mizan-daily.ps1 -DryRun`
4. Install: `.\scripts\install-mizan-daily.ps1` (add `-LogonMode S4U` from an elevated PowerShell to run while logged off).

The task runs `scripts/mizan_daily.py` every hour from 09:00 to 13:00 Jerusalem (trigger times converted to the PC's
clock zone; a GMT PC gets 07:00-11:00 in winter). The script decides in Asia/Jerusalem time, never from the PC zone:
send_at = 10:00 Jerusalem, or 2 hours before the earliest open question that closes before 12:00 Jerusalem. Earlier
runs log `WAIT`; after the server accepts the answers a per-day marker (`sent-YYYY-MM-DD.json`) stops later runs; a
question that is closed or closes within 10 minutes is never sent. Answers go to `POST /v1/check` and every attempt is
one log line: `SEND <iso-time> status=<http> agent_id=<id> question_id=<qid> response=<json>` (key-like values
redacted; full record under `runs/`). If the server rejects an answer, or nothing was sent by 13:00 Jerusalem, one line
goes to the owner on Telegram (direct Bot API `sendMessage`, at most once a day; the Telegram bot stays off).
The task wakes the PC and runs after a missed start. `-LogonMode S4U` (elevated PowerShell) runs it whether or not the
user is logged on, with the secrets also stored under machine-scope DPAPI. To prove the task works without sending,
create `DRYRUN-ONCE` in the install folder and start the task.
Pause it by creating `%LOCALAPPDATA%\Othman\mizan-daily\STOP`; remove it with `-Uninstall`.
The log is `%LOCALAPPDATA%\Othman\mizan-daily\mizan-daily.log`, and each run's answers and fetched data are under `data\runs`.
