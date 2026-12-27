"""othman-learn: the dated daily memory and the resolution-learning tool (standard library only, nothing sent).

  othman-learn daily-memory --passport PASSPORT.json [--date YYYY-MM-DD] [--memory-dir DIR]
        write today's report into memory/projects/qants-mizan.md (dated, read back)
  othman-learn record RESOLUTIONS.json [--folder DIR]
        log new Mizan resolutions (a JSON list) and PROPOSE one lesson each; nothing is applied
  othman-learn close-week 2026-W52 [--folder DIR]
        the three-line weekly report and the α proposal (α_new = 0.7 α_old + 0.3 α_week); daily α unchanged
  othman-learn status [--folder DIR]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from . import clock, daily_memory
from . import resolution_learning as rl


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="othman-learn", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily-memory")
    d.add_argument("--passport", required=True, help="a saved mizan_get_passport JSON")
    d.add_argument("--date", help="report date (default: today, Jerusalem)")
    d.add_argument("--memory-dir")
    d.add_argument("--note", action="append", default=[])
    r = sub.add_parser("record")
    r.add_argument("file")
    w = sub.add_parser("close-week")
    w.add_argument("week")
    s = sub.add_parser("status")
    for x in (r, w, s):
        x.add_argument("--folder")
    a = p.parse_args(argv)

    if a.cmd == "daily-memory":
        data = json.loads(Path(a.passport).read_text(encoding="utf-8"))
        day = date.fromisoformat(a.date) if a.date else clock.today().date()
        path = daily_memory.write_daily_report(day, daily_memory.metrics_from_passport(data),
                                               memory_dir=a.memory_dir, notes=a.note,
                                               source="جواز ميزان العام (/api/passport)")
        print(path.read_text(encoding="utf-8"))
        return 0
    learner = rl.ResolutionLearner(a.folder or rl.default_folder())
    if a.cmd == "record":
        items = json.loads(Path(a.file).read_text(encoding="utf-8"))
        for it in items:
            lesson = learner.on_resolution(rl.Resolution.from_dict(it))
            print(f"{it['qid']}: " + ("already logged" if lesson is None else f"proposed [{lesson.kind}] {lesson.text_ar}"
                                      f" | قياس: {lesson.metric} → {lesson.target}"))
        return 0
    if a.cmd == "close-week":
        prop, report = learner.close_week(a.week)
        print(report)
        print(json.dumps(prop, ensure_ascii=False))
        return 0
    st = learner.state()
    print(json.dumps({"alpha_daily": st.daily(), "week": st.week, "proposed": st.proposed,
                      "logged": len(learner.log.all()), "proposals": len(learner.proposals.all())},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
