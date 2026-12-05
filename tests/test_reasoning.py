"""Deep thinking and تأمل: pipeline order, calibration caps enforced in code, disagreement, routing, surfaces."""
import json

import pytest

from calibrated_assistant import reasoning as R
from calibrated_assistant import tasks as tm
from calibrated_assistant.books import Library
from calibrated_assistant.notes import AuditLog, Notes
from calibrated_assistant.taskrun import TaskWorker
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd
from tests.test_tasks import lib_with_papers


class ThinkLlm:
    """Canned replies per pipeline stage; records stages, temperatures and reasoning effort."""
    is_stub = False
    name = "think-llm"

    def __init__(self, confs=(0.9, 0.9), agreement=1.0, evidence=("E1",), prob=0.9, support=True):
        self.confs, self.agreement, self.evidence = list(confs), agreement, list(evidence)
        self.prob, self.support = prob, support
        self.calls, self.users, self.pass_n = [], [], 0

    def complete_json(self, system, user, max_tokens=800, temperature=0, reasoning_effort=None):
        stage = next(k for k, v in STAGES.items() if system.startswith(v))
        self.calls.append((stage, temperature, reasoning_effort))
        self.users.append((stage, user))
        if stage == "frame":
            return json.dumps({"restated": "which design learns from mistakes", "success_criteria": ["works"],
                               "sub_questions": [{"q": "What is ReAct?", "keywords": "ReAct reasoning acting"},
                                                 {"q": "What is Toolformer?", "keywords": "Toolformer tools API"}],
                               "first_principles": "feedback loops", "base_rate": "most agents do not",
                               "fermi": "", "hypotheses": ["memory", "reflection", "fine-tuning"]})
        if stage == "evidence":
            return json.dumps({"subs": [{"q": "What is ReAct?", "claims": [
                {"text": "ReAct interleaves reasoning and actions", "type": "fact", "evidence": ["E1"]},
                {"text": "made-up id", "type": "fact", "evidence": ["E99"]}], "gap": ""}]})
        if stage == "reason":
            c = self.confs[min(self.pass_n, len(self.confs) - 1)]
            self.pass_n += 1
            return json.dumps({"draft": "d", "steelman": "the other side", "premortem": "if data is thin",
                               "critique": "c", "answer": "Use reflection memory.", "core": "reflection",
                               "key_points": [{"text": "ReAct interleaves", "type": "fact", "evidence": self.evidence},
                                              {"text": "Toolformer calls APIs", "type": "fact",
                                               "evidence": self.evidence}],
                               "confidence": c, "change_mind": "a benchmark", "next_step": "try it"})
        if stage == "reconcile":
            return json.dumps({"agreement": self.agreement, "disagreement": "" if self.agreement > 0.8 else "differ",
                               "answer": "Merged: use reflection memory."})
        if stage == "observe":
            return json.dumps({"observation": "quiet look", "angles": ["a", "b"],
                               "analogies": [{"field": "biology", "link": "immune memory"}],
                               "inversion": "how to get dumber", "constraint": "one change a day"})
        if stage == "incubate":
            return json.dumps({"ideas": [{"idea": "keep a mistakes diary", "analogy": "jazz"}]})
        if stage == "synth":
            return json.dumps({"insight": "Mistakes are seeds.", "ideas": [
                {"idea": "mistakes diary", "analogy": "immune memory"}, {"idea": "nightly review", "analogy": "sleep"},
                {"idea": "one change a day", "analogy": "gardening"}],
                "strongest": "mistakes diary", "experiment": "log 5 wrong answers this week", "signal": "fewer repeats"})
        if stage == "critic":
            return json.dumps({"weakness": "may overfit", "risk": "noise",
                               "support": [{"text": "ReAct traces", "evidence": ["E1"]}] if self.support else [],
                               "probability": self.prob})
        raise AssertionError(stage)


STAGES = {"frame": "You are Othman thinking carefully", "evidence": "You are Othman reading evidence",
          "reason": "You are Othman, reasoning to a final answer", "reconcile": "Two independent reasoning passes",
          "observe": "You are Othman in تأمل", "incubate": "You are a different mind",
          "synth": "You are Othman finishing a contemplation", "critic": "Now switch to the analytic mind"}


def _think(tmp_path, model, **kw):
    lib = lib_with_papers(tmp_path)
    return R.think(model, "قارن بين ReAct و Toolformer", library=lib, notes=None, lang="ar", **kw)


def test_deep_pipeline_order_effort_and_sourced_comparison(tmp_path):
    m = ThinkLlm()
    th = _think(tmp_path, m)
    stages = [c[0] for c in m.calls]
    assert stages == ["frame", "evidence", "reason", "reason", "reconcile"]
    assert all(c[2] == "high" for c in m.calls if c[0] in ("frame", "reason"))
    assert len({c[1] for c in m.calls if c[0] == "reason"}) == 2          # two different temperatures
    ev_user = dict(m.users)["evidence"]
    assert "ReAct (2210.03629)" in ev_user and "Toolformer (2302.04761)" in ev_user   # both sides have evidence
    assert "[inference] made-up id" in th.details          # an invented excerpt id is not evidence
    assert th.confidence is not None and th.confidence <= R.GLOBAL_CAP
    assert "كيف فكّرت" in th.text and "شو بيغيّر رأيي" in th.text and "الخطوة الجاية" in th.text
    assert "ثقتي:" in th.text and "المصادر:" in th.text
    assert "Pass 2" in th.details and "pre-mortem" in th.details


def test_confidence_never_exceeds_the_global_cap(tmp_path):
    th = _think(tmp_path, ThinkLlm(confs=(1.0, 1.0)))
    assert th.confidence <= 0.95


def test_unsourced_answer_is_capped_at_inference_cap_and_labelled(tmp_path):
    th = _think(tmp_path, ThinkLlm(confs=(0.99, 0.99), evidence=()))
    assert th.confidence <= 0.70
    assert "(استنتاج)" in th.text
    th2 = _think(tmp_path / "b", ThinkLlm(confs=(0.99, 0.99), evidence=("E77",)))   # invented ids do not count
    assert th2.confidence <= 0.70


def test_disagreement_between_passes_lowers_confidence(tmp_path):
    agree = _think(tmp_path / "a", ThinkLlm(confs=(0.9, 0.9), agreement=1.0)).confidence
    split = _think(tmp_path / "b", ThinkLlm(confs=(0.9, 0.9), agreement=0.3))
    spread = _think(tmp_path / "c", ThinkLlm(confs=(0.95, 0.6), agreement=1.0)).confidence
    assert split.confidence is None or split.confidence < agree
    assert spread < agree


def test_weak_evidence_says_i_dont_know(tmp_path):
    th = _think(tmp_path, ThinkLlm(confs=(0.6, 0.55), agreement=0.2))
    assert th.confidence is None
    assert th.text.startswith("ما بعرف بشكل أكيد")


def test_calibrate_rules_directly():
    from calibrated_assistant.books import Hit
    h_file = Hit("b", "Paper", "§1", "x", 1.0, 0, "file")
    h_note = Hit("n", "note", "note", "x", 1.0, 0, "claude")
    pts = [{"text": "t", "type": "fact", "evidence": ["E1"]}]
    assert R.calibrate([0.99], pts, {"E1": h_file}, agreement=1.0)[0] <= 0.95
    assert R.calibrate([0.99], pts, {"E1": h_note}, agreement=1.0)[0] <= 0.70      # model-written basis
    assert R.calibrate([0.9], pts, {"E1": h_file}, agreement=None)[0] < R.calibrate([0.9], pts, {"E1": h_file},
                                                                                    agreement=1.0)[0]


def test_time_budget_skips_the_second_pass(tmp_path):
    t = [0.0]

    def clock():
        t[0] += 100.0
        return t[0]
    m = ThinkLlm()
    th = _think(tmp_path, m, budget_s=150, clock=clock)
    assert [c[0] for c in m.calls].count("reason") == 1
    assert "only one reasoning pass" in th.details


def test_routing_and_forcing():
    assert R.route("شو هو MemGPT؟") == "fast"
    assert R.route("شو أحسن طريقة أبني فيها وكيل ذكاء اصطناعي بيتعلم من أخطائه؟") == "deep"
    assert R.route("قارن بين ReAct و Toolformer بالتفصيل") == "deep"
    assert R.route("تأمل: كيف ممكن عثمان يصير أذكى كل يوم؟") == "reflect"
    assert R.route("what is the meaning of a good mistake for an agent") == "reflect"
    assert R.force_mode("/think ليش السما زرقا")[0] == "deep"
    assert R.force_mode("بسرعة: قارن بين ReAct و Toolformer")[0] == "fast"
    assert R.force_mode("فكرة حلوة")[0] is None


def test_contemplation_labels_ideas_and_caps_probability(tmp_path):
    m = ThinkLlm(prob=0.99)
    th = R.contemplate(m, "كيف ممكن عثمان يصير أذكى كل يوم؟", library=lib_with_papers(tmp_path), lang="ar")
    assert [c[0] for c in m.calls] == ["observe", "incubate", "synth", "critic"]
    temps = {c[0]: c[1] for c in m.calls}
    assert temps["incubate"] > temps["synth"] > temps["critic"]          # hot divergence, cool critique
    assert "إلهام/فرضية" in th.text and "تشبيه" in th.text and "أول تجربة صغيرة" in th.text
    assert th.data["probability"] <= 0.70
    assert "Incubation" in th.details and "Distant analogies" in th.details
    m2 = ThinkLlm(prob=0.99, support=False)
    th2 = R.contemplate(m2, "كيف ممكن عثمان يصير أذكى كل يوم؟", library=None, lang="ar")
    assert th2.data["probability"] <= 0.65


# ------------------------------------------------------------------ surfaces

def _worker(tmp_path, model):
    store = tm.TaskStore(tmp_path / "tasks.sqlite3")
    sent = []
    w = TaskWorker(store, model=model, library=lib_with_papers(tmp_path), notes=Notes(tmp_path / "n.sqlite3"),
                   audit=AuditLog(tmp_path / "a.jsonl"), send=lambda t, x, v: sent.append(x), executor="box")
    return w, store, sent


def test_think_and_reflect_tasks_run_the_pipelines_and_keep_details(tmp_path):
    w, store, sent = _worker(tmp_path, ThinkLlm())
    t1 = store.add("think", "قارن بين ReAct و Toolformer", params={"topic": "قارن بين ReAct و Toolformer"}, lang="ar")
    t2 = store.add("inspire", "كيف ممكن عثمان يصير أذكى كل يوم؟", lang="ar")
    while w.tick():
        pass
    d1, d2 = store.get(t1.id), store.get(t2.id)
    assert d1.status == "done" and "Pass 1" in d1.result_data["details"] and f"/details {t1.id}" in d1.result
    assert d2.status == "done" and "إلهام/فرضية" in d2.result and "Incubation" in d2.result_data["details"]
    assert d1.confidence is None or d1.confidence <= 0.95


def test_telegram_think_reflect_details_and_auto_route(tmp_path):
    bot, api, _ = make_bot(tmp_path, model=FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}))
    bot.tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    bot.handle_update(upd(1, OWNER, "/think قارن بين ReAct و Toolformer"))
    assert "بفكر فيها بعمق" in api.texts()[-1] and "#" not in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/تأمل كيف ممكن عثمان يصير أذكى كل يوم؟"))
    assert "رح أتأمل" in api.texts()[-1]
    bot.handle_update(upd(3, OWNER, "شو أحسن طريقة أبني فيها وكيل ذكاء اصطناعي بيتعلم من أخطائه؟"))
    assert "بفكر فيها" not in api.texts()[-1]                 # normal chat is never turned into a background task
    bot.handle_update(upd(4, OWNER, "/inspire أفكار لعثمان"))
    kinds = [t.kind for t in bot.tasks.list()]
    assert sorted(kinds) == ["reflect", "reflect", "think"]
    bot.handle_update(upd(5, OWNER, "/details"))
    assert "ما عندي تفاصيل" in api.texts()[-1]
    t = next(x for x in bot.tasks.list() if x.kind == "think")
    t.status, t.result_data = "done", {"details": "# chain\nPass 1: ..."}
    bot.tasks.save(t)
    bot.handle_update(upd(6, OWNER, "/details"))
    assert "Pass 1" in api.texts()[-1]
