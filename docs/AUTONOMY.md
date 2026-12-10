# Othman's autonomy: self-learning, reflection, strategy, radar (staged 10 Dec 2026)

Built on PR #7 (self-learning) and PR #8 (AI radar). This adds the hardening from the T-27 review and two new
abilities the owner asked for («يتعلم لحالو ويبني خطط ويعمل استراتيجية ويفكر ويتأمل»). Calibration stays 0.55 / 0.95 and
__version__ stays 1.1.

## One switch, one runner, one budget
* /learning on|off (and the A.A.O switch) turns self-learning, the daily reflection and the radar on or off at once.
  Off by default.
* One runner (autonomy.py): the loop works only while its process holds the host-wide lock <data>/autonomy.lock
  (an OS file lock, released when the process dies) AND, when several hosts run Othman, the leader lease. The bot
  and the A.A.O web app can share one data folder and never both run the loops. Web-only mode
  (OTHMAN_BOT_DISABLED=1): the web app is the runner. A standby host never takes the lock.
* Budget: learning, radar and reflection share 20 routine-model calls a day; at most 3 gaps a day; plans 6 a day
  (each up to 2 calls); reflections 3 a day; the radar makes one arXiv request a day. The loop wakes every
  OTHMAN_AUTONOMY_INTERVAL seconds (default 900, minimum 120). No paid model, no Mizan, no academy exam, no ledger.

## Hardening (T-27 review)
* Sandbox gate: practice code runs only through the marked sandbox runner (sandbox.runner); any other runner is
  refused and the step stops. Code Othman writes while learning is checked first (sandbox.static_check: processes,
  network, ctypes, eval/exec, file writes...) and never reaches the sandbox when it matches.
* Academy credit isolation: self-learned skills carry practice:<task> (not academy:<task>), and exam credit skips
  every skill tagged learned / radar / reflection. A self-learned skill cannot be marked TESTED by running its own
  code (skills.test_skill refuses it); only a practice task with hidden tests can.
* Owner visibility: a self-learned skill that passes its practice task is announced to the owner and is NOT used in
  answers until he approves it (/learning approve <id>, or the A.A.O button). The approval is tied to the exact code
  hash; any edit voids it. skills.context_for shows only skills.usable() ones.
* Correction heuristic: a reply counts as a correction only when it is short, not a question, and STARTS with a clear
  marker («غلط، ...», «مش صح ...», «wrong: ...»). Ordinary replies (e.g. «actually can you also...») are answered
  normally and never become learning gaps. /correct stays the explicit way.
* Calibration framing: background task results get a one-line calibration footer (confidence, or «draft/hypothesis»);
  reflections are capped at 0.70 and labelled hypotheses; plans are capped at 0.70 (the pre-mortem can only lower it),
  below 0.55 they open with «ما بعرف بشكل أكيد»; radar preprints stay capped at 0.70.
* PR #9 follow-ups (commands.py): core.hooksPath points to the null device (never a folder inside the work folder);
  git --git-dir / --work-tree / --namespace are refused; file commands never touch a .git folder or .othman-* files;
  _quote() now round-trips every word through split_words().

## Reflection journal (journal.py) - /journal, /reflect_now, A.A.O «🪞 تأمل الآن»
Reads the last day's tasks, learning gaps, radar papers, skills by status and (in A.A.O) a few redacted lines of
recent conversation; writes one entry: summary, went well / wrong, lessons (each a hypothesis, <= 70%), insights,
questions for the owner, next focus, and at most two draft skills (no code, never used in answers). Automatic once a
day from 22:00 Jerusalem time while the switch is on. Without a model or budget it writes an honest count-only entry.

## Strategic plans (strategy.py) - /plan <goal>, A.A.O «🧭 ابني خطة استراتيجية»
Draft (assumptions with confidence, 2-5 phases with milestones, risks with likelihood / impact / mitigation, next
actions with owner, KPIs, open questions, cited sources from the owner's library) + a pre-mortem in deep mode. Plans
are stored with versions; «عدّل الخطة» refines with the owner's feedback; status draft / active / archived.
