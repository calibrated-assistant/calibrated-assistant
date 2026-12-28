"""Command line interface.

  calibrated-assistant tools                      list the server's tools (read-only)
  calibrated-assistant run [--dry-run]            one practice calibration (stores ONE practice run unless --dry-run)
  calibrated-assistant eval [--experiment]        offline evaluation on local probes (no network to the server)
  calibrated-assistant memory                     show what long-term memory has learned
  calibrated-assistant ingest RUN_DIR             reflect: write a saved, scored run into long-term memory
  calibrated-assistant report RUN_DIR             render a markdown report from a saved run
  calibrated-assistant ui                         local web UI on 127.0.0.1 (no ledger buttons)
  calibrated-assistant academy ACTION ...          QANTS Agent Academy (docs/ACADEMY_SPEC.md): curriculum, status,
                                                  study, skill-test, exam, analyze, reverify, promote, verify-ledger
  calibrated-assistant telegram                   Telegram chat bot (read-only; token from OTHMAN_TELEGRAM_BOT_TOKEN; scripts/telegram_bot.sh)
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import replace
from pathlib import Path

from . import AGENT_NAME, DISPLAY_NAME, DISPLAY_NAME_AR, __version__
from .config import ConfigError, load_config
from .evaluate import learning_experiment, run_items
from .graph import build_graph
from .mcp_client import McpClient, McpError
from .memory import Memory
from .models import build_model
from .probe_data import PROBES
from .report import eval_report, practice_report

log = logging.getLogger("calibrated_assistant")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs URLs only; keep logs quiet


def _brain_kw(cfg) -> dict:
    return dict(critique=cfg.critique, risky_cap=cfg.risky_cap, idk_threshold=cfg.idk_threshold,
                min_n=cfg.min_n, recall_exact=cfg.recall_exact)


def _model(cfg):
    return build_model(cfg.model, max_tokens=cfg.model_max_tokens, retries=cfg.model_retries, backoff=cfg.backoff)


def _outdir(cfg, kind: str) -> Path:
    d = Path(cfg.out_dir) / f"{time.strftime('%Y%m%d-%H%M%S')}-{kind}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _dump(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def cmd_tools(cfg, a) -> int:
    mcp = McpClient(cfg.mcp_url, timeout=cfg.mcp_timeout, retries=cfg.mcp_retries, backoff=cfg.backoff)
    try:
        mcp.initialize()
        for t in mcp.list_tools():
            ro = (t.get("annotations") or {}).get("readOnlyHint")
            print(f"{t['name']:<22} readOnly={ro}")
    finally:
        mcp.close()
    return 0


def cmd_run(cfg, a) -> int:
    model = _model(cfg)
    mcp = McpClient(cfg.mcp_url, timeout=cfg.mcp_timeout, retries=cfg.mcp_retries, backoff=cfg.backoff)
    memory = Memory(cfg.memory_path) if cfg.use_memory else None
    out = _outdir(cfg, f"{'dryrun' if a.dry_run else 'practice'}-{'stub' if model.is_stub else 'llm'}")
    state, error = {}, None
    try:
        state = build_graph(mcp, model, memory, clamp=(cfg.clamp_lo, cfg.clamp_hi), **_brain_kw(cfg)).invoke(
            {"dry_run": a.dry_run})
    except Exception as e:  # a crash is a result too: save it, then exit non-zero
        error = f"{type(e).__name__}: {e}"
        log.error("run failed: %s", error)
    finally:
        mcp.close()
        if memory:
            memory.close()
    record = {"agent": AGENT_NAME, "display_name": DISPLAY_NAME, "display_name_ar": DISPLAY_NAME_AR,
              "agent_version": __version__, "model": model.name,
              "model_is_stub": model.is_stub, "dry_run": a.dry_run, "mcp_url": cfg.mcp_url,
              "config": cfg.__dict__, "error": error, **state}
    _dump(out / "run.json", record)
    _dump(out / "mcp_transcript.json", mcp.transcript)
    (out / "REPORT.md").write_text(practice_report(record))
    print(f"artifacts: {out}")
    if error:
        return 1
    for qid, t in state["thoughts"].items():
        print(f"{qid} {t['final']['answer']:>3} conf={t['final']['confidence']:.2f} "
              f"p(true)={state['probs'][qid]:.2f} [{t['first_source']}] {t['statement']}")
    if state.get("failures"):
        print("failures:", *state["failures"], sep="\n  ")
    if state.get("result"):
        s = state["result"]["score"]
        print(f"brier={s['brier']} accuracy={s['accuracy']} mean_confidence={s['mean_confidence']}")
        print("result page:", state["result"].get("result_url"))
    return 0


def cmd_eval(cfg, a) -> int:
    model = _model(cfg)
    out = _outdir(cfg, f"eval-{'stub' if model.is_stub else 'llm'}")
    if a.experiment:
        exp = learning_experiment(model, tmp_dir=str(out), clamp=(cfg.clamp_lo, cfg.clamp_hi), **_brain_kw(cfg))
        _dump(out / "experiment.json", {"model": model.name, "agent_version": __version__, **exp})
        (out / "EVAL_REPORT.md").write_text(eval_report(exp))
        for k, r in exp.items():
            print(f"{k:<14} n={r['n']} brier={r['brier']:.4f} acc={r['accuracy']:.3f} ece={r['ece']:.3f} idk={r['abstained']} failures={len(r['failures'])}")
    else:
        memory = Memory(cfg.memory_path) if cfg.use_memory else None
        r = run_items(model, PROBES, memory, label="P", learn=a.learn, clamp=(cfg.clamp_lo, cfg.clamp_hi), **_brain_kw(cfg))
        _dump(out / "probe_run.json", {"model": model.name, **r})
        print(f"n={r['n']} brier={r['brier']:.4f} acc={r['accuracy']:.3f} ece={r['ece']:.3f} idk={r['abstained']} failures={len(r['failures'])}")
    print(f"artifacts: {out}")
    return 0


def cmd_memory(cfg, a) -> int:
    m = Memory(cfg.memory_path)
    stats = m.all_category_stats()
    if not stats:
        print("memory is empty (no resolved answers yet)")
    for st in stats:
        print(f"{st.category:<14} n={st.n:<3} hit={st.hit_rate:.2f} conf={st.mean_confidence:.2f} "
              f"brier={st.mean_brier:.4f}  {m.calibration_for(st.category, cfg.min_n).basis}")
    m.close()
    return 0


def cmd_ingest(cfg, a) -> int:
    """Reflection on a saved run whose outcome is known (e.g. resolved later): write it into memory."""
    from .reflect import reflect
    run = json.loads((Path(a.run_dir) / "run.json").read_text())
    res = run.get("result")
    if not res:
        print("this run has no scored result (dry run?), nothing to learn from", file=sys.stderr)
        return 2
    m = Memory(cfg.memory_path)
    truths = {r["id"]: bool(r["truth"]) for r in res["review"]}
    out = reflect(m, run["thoughts"], truths, run["probs"], source=f"mizan_try:{res.get('run_id')}")
    m.close()
    print(f"recorded {out['recorded']} outcomes into {cfg.memory_path}")
    return 0


def cmd_ui(cfg, a) -> int:
    from .web import run_ui
    run_ui(host=a.host, port=a.port, cfg=cfg)
    return 0


def cmd_telegram(cfg, a) -> int:
    from .telegram_bot import TokenError, run_bot
    try:
        return run_bot(cfg)
    except TokenError as e:
        raise RuntimeError(str(e)) from None


def cmd_report(cfg, a) -> int:
    print(practice_report(json.loads((Path(a.run_dir) / "run.json").read_text())))
    return 0


def cmd_academy(cfg, a) -> int:
    """The academy never submits anything to Mizan; see docs/ACADEMY_SPEC.md."""
    from . import academy as ac, certify
    act = a.action
    if act == "curriculum":
        for lv in ac.CURRICULUM:
            print(f"{lv.n}. {lv.title_en} / {lv.title_ar}  (phase {lv.phase}; needs {', '.join(lv.needs)})")
            print(f"   topics: {', '.join(lv.objectives)}")
            if lv.exam:
                print(f"   exam: {lv.exam.tasks} practical tasks, hidden tests, {lv.exam.max_attempts} attempts each, "
                      f"pass ratio {lv.exam.min_pass_ratio}, Brier <= {lv.exam.max_brier}")
            if lv.projects:
                print(f"   projects: {', '.join(lv.projects)}")
        return 0
    if act == "host":
        print(f"this machine's id: {certify.machine_id()}")
        print("on the owner's PC only: set OTHMAN_ACADEMY_OWNER_HOST to this value in settings.json")
        return 0
    acad = ac.default_academy()
    if act == "verify-ledger":
        ok, bad = acad.ledger.verify()
        print(f"ledger {'OK' if ok else f'BROKEN at record {bad}'}: {acad.ledger.path} ({len(acad.ledger.records())} records)")
        return 0 if ok else 1
    if act == "status":
        st = acad.status()
        print(f"current level: {st['current_level']}  (derived from evidence)  ledger: "
              f"{'OK' if st['ledger_ok'] else 'BROKEN'}")
        for lv in st["levels"]:
            mark = "PASSED" if lv["passed"] else ("open" if lv["available"] else f"phase {lv['phase']}")
            last = lv["last"]
            print(f"{lv['n']}. {lv['title_en']}: {mark}; exams {lv['exams']}"
                  + (f", last {last['tasks_passed']}/{last['tasks']} tasks in {last['attempts_used']} attempts, "
                     f"Brier {last['brier']}" if last else ""))
            if not lv["passed"] and lv["available"]:
                for r in lv["reasons"]:
                    print(f"     - {r}")
        return 0
    if act == "study":
        print(acad.record_study(int(a.args[0]), " ".join(a.args[1:]), a.source or [])["id"])
        return 0
    if act == "skill-test":
        s, r = acad.skill_test(" ".join(a.args))
        from . import sandbox, skills as skmod
        print(skmod.status_label(s.status, "en"))
        print(sandbox.format_result(r, "en"))
        return 0 if s.tested else 1
    if act == "exam":
        model = _model(cfg)
        ex = acad.take_exam(int(a.args[0]), ac.model_solver(model), model_name=ac.model_name(model), seed=a.seed,
                            host=certify.machine_id())
        r = ex["result"]
        print(f"{ex['id']}: {'PASSED' if r['passed'] else 'FAILED'}  tasks {r['tasks_passed']}/{r['tasks']}  "
              f"attempts {r['attempts_used']}  first-try {r['first_try_passes']}  Brier {r['brier']}")
        for t in ex["evidence"]["tasks"]:
            print(f"  {'PASS' if t['passed'] else 'FAIL'} {t['task']}: {t['final_tests']} hidden tests, "
                  f"{t['attempts']} attempt(s)")
        if not r["passed"]:
            print(f"next: calibrated-assistant academy analyze {ex['id']}")
        return 0 if r["passed"] else 1
    if act == "analyze":
        r = acad.analyze(a.args[0])
        print(json.dumps(r["result"], ensure_ascii=False, indent=1))
        print(json.dumps(r["evidence"], ensure_ascii=False, indent=1))
        return 0
    if act == "reverify":
        r = acad.reverify(a.args[0])
        print(json.dumps(r["result"], ensure_ascii=False))
        return 0 if r["result"]["match"] else 1
    if act == "promote":
        r = acad.promote(int(a.args[0]))
        print(f"{r['id']}: level {a.args[0]} passed; evidence {', '.join(r['refs'])}")
        return 0
    if act == "certify":
        model = _model(cfg)
        n, host, name = int(a.args[0]), certify.owner_host(), ac.model_name(model)
        problems, _ = certify.check(acad, n, expected_model=name, host=host)
        if problems:                                    # show what is missing before asking for any approval
            raise certify.CertError("cannot certify:\n- " + "\n- ".join(problems))
        approval = certify.confirm_on_terminal(n, host)   # the owner types the phrase at this machine's keyboard
        cert = certify.issue(acad, n, expected_model=name, host=host, approval=approval,
                             out_dir=acad.ledger.path.parent / "certificates")
        print(json.dumps(cert, ensure_ascii=False, indent=1))
        return 0
    if act == "verify-cert":
        cert = json.loads(Path(a.args[0]).read_text(encoding="utf-8"))
        res = certify.verify(cert, acad)
        print("certificate OK" if res["ok"] else "certificate NOT valid:\n- " + "\n- ".join(res["problems"]))
        return 0 if res["ok"] else 1
    raise ac.AcademyError(f"unknown academy action {act!r}")


def cmd_rechunk(cfg, a) -> int:
    from .books import Library
    done = Library().rechunk(a.book_id)
    for bid, n in done.items():
        print(f"{bid}: {n} chunks")
    print(f"re-chunked {len(done)} source(s)")
    return 0


def cmd_commerce(cfg, a) -> int:
    """Toolkit batch 2 on local files (merchant data never leaves the machine)."""
    from pathlib import Path
    from .commerce import runner
    target = Path(a.path).expanduser()
    fn = {"leak": runner.leak_folder, "margin": runner.margin_folder, "reorder": runner.reorder_folder}.get(a.tool)
    if a.tool == "invoice":
        text, out = runner.invoice_file(target, lang=a.lang)
    elif not target.is_dir():
        print(f"error: not a folder: {target}", file=sys.stderr)
        return 2
    else:
        text, out = fn(target, currency=a.currency, lang=a.lang)
    print(text)
    if out:
        print(f"\nreport: {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="calibrated-assistant", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="path to config.toml (default: ./config.toml if present)")
    p.add_argument("--model", help="override model spec: stub | groq[:model] | gemini[:model]")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tools").set_defaults(fn=cmd_tools)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="answer the questions but do NOT submit")
    r.set_defaults(fn=cmd_run)
    e = sub.add_parser("eval")
    e.add_argument("--experiment", action="store_true", help="run the A/B learning experiment (isolated memories)")
    e.add_argument("--learn", action="store_true", help="write outcomes into the main long-term memory")
    e.set_defaults(fn=cmd_eval)
    sub.add_parser("memory").set_defaults(fn=cmd_memory)
    ig = sub.add_parser("ingest", help="learn from a saved run whose truth is known")
    ig.add_argument("run_dir")
    ig.set_defaults(fn=cmd_ingest)
    rp = sub.add_parser("report")
    rp.add_argument("run_dir")
    rp.set_defaults(fn=cmd_report)
    ui = sub.add_parser("ui", help="local web UI (localhost only; no ledger submission)")
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--port", type=int, default=8765)
    ui.set_defaults(fn=cmd_ui)
    ac_p = sub.add_parser("academy", help="QANTS Agent Academy (never submits to Mizan)")
    ac_p.add_argument("action", choices=("curriculum", "host", "status", "study", "skill-test", "exam", "analyze",
                                         "reverify", "promote", "certify", "verify-cert", "verify-ledger"))
    ac_p.add_argument("args", nargs="*")
    ac_p.add_argument("--seed", type=int)
    ac_p.add_argument("--source", action="append", help="study: a source id (repeatable)")
    ac_p.set_defaults(fn=cmd_academy)
    rc = sub.add_parser("rechunk", help="re-cut local library sources at headings and list items (local only)")
    rc.add_argument("book_id", nargs="?")
    rc.set_defaults(fn=cmd_rechunk)
    cm = sub.add_parser("commerce", help="cash leak, margin guard, reorder list, invoice lines (local files only)")
    cm.add_argument("tool", choices=("leak", "margin", "reorder", "invoice"))
    cm.add_argument("path", help="a folder of CSV/Excel files (an invoice PDF for 'invoice')")
    cm.add_argument("--currency", default="")
    cm.add_argument("--lang", default="ar", choices=("ar", "en"))
    cm.set_defaults(fn=cmd_commerce)
    sub.add_parser("telegram", help="Othman as a Telegram bot (long polling, read-only, one paired owner)").set_defaults(fn=cmd_telegram)
    a = p.parse_args(argv)
    _setup_logging(a.verbose)
    try:
        cfg = load_config(a.config)
        if a.model:
            cfg = replace(cfg, model=a.model).validate()
        return a.fn(cfg, a)
    except (ConfigError, McpError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
