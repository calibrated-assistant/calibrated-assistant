# Dated daily memory and learning from Mizan resolutions (27 Dec 2026)

Allan's spec, in short. Nothing here runs by itself, sends anything, or changes Othman's rules.

## 1. Daily memory with a date
- `othman-learn daily-memory --passport PASSPORT.json` writes the day's report into
  `memory/projects/qants-mizan.md`: the «آخر تحديث» line and one «## تقرير عثمان اليومي — DD/MM/YYYY» section.
  The previous day's report becomes one dated line under «## أرقام أقدم». The file is read back after writing.
- Memory rule 5 (in the injected memory prompt): name the date of every number's source; never call an earlier
  day's numbers «today's».
- `daily_memory.enforce_source_date` is the deterministic guard on library and chat answers that use memory:
  «أرقام اليوم» becomes «أرقام 26/12/2026» when the source is older than today, and an undated answer with figures
  gets a «📅 مصدر الأرقام» line.

## 2. Learning from each resolution (proposes only)
- `othman-learn record RESOLUTIONS.json` logs question, answer, confidence and outcome once per question id, and
  proposes ONE measurable lesson each (statement, metric, target, window) with status `proposed`.
- α (p' = 0.5 + α (p − 0.5)) stays at its daily value (0.672) during the corrector week.
  `othman-learn close-week 2026-W52` computes α_week (Brier-optimal least squares over that week's answered
  resolutions; fewer than 5 answered keeps α_old) and the proposal α_new = 0.7 α_old + 0.3 α_week.
  Only `AlphaState.approve(approved_by="Allan")` changes the daily α.
- The weekly report is three lines, checked against: confidence gap ≤ 7 points, ECE ≤ 0.12, coverage ≥ 40%,
  zero wrong answers above 90% without a source.
- Self-learning and the radar stay off as automatic actions until Allan decides.

## 3. Strategy: decompose from zero
- Every strategic plan first breaks the problem into its basic parts, each marked fact (only with a source),
  assumption or unknown, and the plan shows them under «التفكيك من الصفر». A «fact» without a source is shown
  as an assumption. (The rest of Allan's section 3 was cut off in his message and is not implemented yet.)

## 4. Final spec additions (27 Dec 2026, later the same night)
- Strategy: decompose from zero, list assumptions, EXACTLY 3 strategies (cost, risk, numeric criterion, decision
  date) and one recommendation with a reason. Missing pieces trigger one repair call, and what is still missing is
  shown with ⚠️, never hidden. A chat message about a strategy («استراتيجية») is routed to this planner.
- Solution paths (`explore.solution_paths`): 3 really different paths, exactly one unconventional, each with what
  breaks it and when to drop it. Examples are kept only with a source id that was actually given; sentences with a
  number and no source are removed.
- Live rules (`answer_rules`): decision buttons («◉» lines) stay only with a written source and reason above them;
  «ما في معلومات» about a figure that is in memory is rebuilt from the memory file with its date, «no live source
  checked» and confidence ≤ 70%; a conflict reply is capped at 70% and says whether a live source was checked.
- «شو مستني موافقتي؟» lists every item with its source file, date and reason, and ends with numbered decision
  buttons.
- Allan's gates (`policy.ALLAN_GATES`): send outside templates, merge, publish/deploy, delete, spend, prices,
  partnerships. Fixed constants pinned by tests: α 0.672, conflict cap 0.70, hard cap 0.95.
- «درس من آخر حسم» in chat returns the newest logged resolution's proposed lesson (never applied).
