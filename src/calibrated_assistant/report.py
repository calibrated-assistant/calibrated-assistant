"""Render honest markdown reports from saved run artifacts (pure functions, easy to test)."""
from __future__ import annotations

import json
from pathlib import Path


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def practice_report(run: dict) -> str:
    res = run.get("result") or {}
    L = [f"# Practice run report", "",
         f"- agent: `{run['agent']}` v{run['agent_version']}",
         f"- model: `{run['model']}` (stub: {run['model_is_stub']})",
         f"- dry run: {run['dry_run']} | error: {run.get('error')}",
         f"- failures recorded: {len(run.get('failures', []))}", ""]
    if res:
        s = res["score"]
        L += [f"**Brier {s['brier']}** | accuracy {s['accuracy']} | mean confidence {s['mean_confidence']} | "
              f"calibration: {res['calibration']['label']} (n=10, indicative only)",
              f"Result page: {res.get('result_url')}", "",
              f"Comparison (from the service): {res['comparison'].get('message')}", ""]
    L += ["| id | statement | path | answer | conf | p(true) | truth | sq.err |", "|---|---|---|---|---|---|---|---|"]
    review = {r["id"]: r for r in res.get("review", [])}
    for qid, t in run.get("thoughts", {}).items():
        r = review.get(qid, {})
        L.append(f"| {qid} | {t['statement'][:70]} | {t.get('first_source')} | {t['final']['answer']} | "
                 f"{t['final']['confidence']:.2f} | {run['probs'][qid]:.2f} | {r.get('truth', '-')} | "
                 f"{r.get('squared_error', '-')} |")
    L += ["", "## How each answer was reached (metacognition trace)", ""]
    for qid, t in run.get("thoughts", {}).items():
        L += [f"**{qid}** - category `{t['percept']['category']}`, flags {t['percept']['risk_flags']}, "
              f"plan `{t['plan']['action']}` ({t['plan']['why']})"]
        L += [f"  - {step}" for step in t["final"]["trace"]]
    sb, sa = run.get("status_before") or {}, run.get("status_after") or {}
    if sb and sa:
        keys = [k for k in sa if k.startswith("external") and isinstance(sa[k], int)]
        L += ["", "## Service counters before/after (external agents)", "",
              *(f"- {k}: {sb.get(k)} -> {sa[k]}" for k in keys)]
    if run.get("failures"):
        L += ["", "## Failures", "", *(f"- {f}" for f in run["failures"])]
    else:
        L += ["", "## Failures", "", "None recorded in this run."]
    if run.get("reflection"):
        L += ["", "## Reflection (what memory learned)", ""]
        for x in run["reflection"]["lessons"]:
            L.append(f"- {x['category']}: n={x['n']} hit={x['hit_rate']} conf={x['mean_confidence']} "
                     f"brier={x['mean_brier']} -> {x['calibration']}")
    L += ["", "## Honest caveats", "",
          "- The practice set is 10 fixed, public, evergreen items; a well-known model can know them already.",
          "- 10 items cannot establish calibration; a perfect score here is mostly a ceiling effect.",
          "- Practice results are not a Mizan rating (rating needs 50 resolved pool answers in a category).", ""]
    return "\n".join(L)


def pool_report(rec: dict) -> str:
    """Markdown for a pool run (dry run or submitted), including every public fetch that fed an answer."""
    L = ["# Daily pool run", "",
         f"- agent: `{rec['agent']}` v{rec['agent_version']}",
         f"- pool day: {rec.get('day')} (day_sha256 {str(rec.get('day_sha256'))[:12]}...)",
         f"- mode: {'SUBMITTED to the public ledger' if rec['submitted'] else 'DRY RUN - nothing was sent'}",
         f"- run at: {rec['at']}", "",
         "| question | answer | confidence | P(yes) | source | note |", "|---|---|---|---|---|---|"]
    for r in rec["answers"]:
        if r.get("skipped"):
            L.append(f"| {r['question_id']} | - | - | - | - | {r['skipped']} |")
            continue
        p = r.get("p_yes")
        L.append(f"| {r['question_id']} | {r['answer']} | {r['confidence'] if r['confidence'] is not None else '-'} | "
                 f"{'-' if p is None else format(p, '.3f')} | {r.get('first_source')} | {r.get('error') or ('receipt ' + str((r.get('receipt') or {}).get('prediction_id')) if rec['submitted'] else '')} |")
    for r in rec["answers"]:
        if r.get("skipped"):
            continue
        L += ["", f"## {r['question_id']}", "", f"> {r.get('question')}", "", f"- evidence: {r.get('evidence')}"]
        L += [f"- {step}" for step in (r.get("trace") or [])]
        if r.get("failures"):
            L += [f"- failure: {x}" for x in r["failures"]]
        L += ["", "Public fetches (GET only):"]
        L += [f"- {e.get('t')} `{e.get('url')}` -> {e.get('status', 'refused')} {e.get('bytes', '')}B {e.get('error', '')}".rstrip()
              for e in r.get("fetch_log", [])] or ["- none"]
    return "\n".join(L) + "\n"


def eval_report(exp: dict) -> str:
    L = ["# Offline probe evaluation + learning experiment", "",
         f"{exp['A']['n'] + exp['B_baseline']['n']} local statements with known answers (see `probe_data.py`): split A ({exp['A']['n']}, even rows) and B ({exp['B_baseline']['n']}, odd rows).",
         "Not independent, mostly easy - a pipeline/learning test, not a benchmark.", "",
         "| run | n | Brier | accuracy | ECE | IDK | failures |", "|---|---|---|---|---|---|---|"]
    names = {"A": "A (empty memory, then learns)", "B_with_memory": "B with memory learned from A",
             "B_baseline": "B baseline (empty memory)"}
    for k in ("A", "B_with_memory", "B_baseline"):
        r = exp[k]
        L.append(f"| {names[k]} | {r['n']} | {r['brier']:.4f} | {_pct(r['accuracy'])} | {r['ece']:.3f} | "
                 f"{r['abstained']} | {len(r['failures'])} |")
    d = exp["B_baseline"]["brier"] - exp["B_with_memory"]["brier"]
    L += ["", f"Brier difference on B (baseline minus with-memory): **{d:+.4f}** "
              f"({'memory helped' if d > 1e-4 else 'memory hurt' if d < -1e-4 else 'no measurable effect'}). "
              "With 24 items this is within noise either way.", ""]
    L += ["## Every item that was wrong or abstained", "", "| run | statement | truth | answer | conf | path |", "|---|---|---|---|---|---|"]
    for k in ("A", "B_with_memory", "B_baseline"):
        r = exp[k]
        for qid, t in r["thoughts"].items():
            truth = r["truths"][qid]
            f = t["final"]
            wrong = f["answer"] == "idk" or (f["answer"] == "yes") != truth
            if wrong:
                L.append(f"| {k} | {t['statement'][:70]} | {truth} | {f['answer']} | {f['confidence']:.2f} | {t.get('first_source')} |")
    L += ["", "## Reliability bins (run A)", "", "| confidence range | n | mean confidence | hit rate |", "|---|---|---|---|"]
    L += [f"| {b['lo']:.1f}-{b['hi']:.1f} | {b['n']} | {b['mean_confidence']:.2f} | {b['hit_rate']:.2f} |" for b in exp["A"]["bins"]]
    for k in ("A", "B_with_memory", "B_baseline"):
        if exp[k]["failures"]:
            L += ["", f"## Failures in {k}", "", *(f"- {f}" for f in exp[k]["failures"])]
    return "\n".join(L) + "\n"


def render_dir(path: str | Path) -> str:
    p = Path(path)
    return practice_report(json.loads((p / "run.json").read_text()))
