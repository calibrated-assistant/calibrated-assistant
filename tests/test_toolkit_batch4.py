"""Toolkit batch 4 (28 Dec 2026): content and communication. Acceptance: one complete reel with exact Arabic
subtitles and a light preview that opens on a phone, shown to Allan before anything is published."""
import json
import shutil
from datetime import date, datetime

import pytest

from calibrated_assistant import comms, publishing as pub, reels

BRIEF = "عثمان صار يترجم عربي وإنجليزي ويحافظ على الأسماء والأرقام، وفحص 7 من 7 أرقام بالاختبار الحي."
GOOD = {"title": "عثمان بيترجم", "scenes": [
    {"text": "عثمان صار يترجم عربي وإنجليزي", "seconds": 3.5},
    {"text": "وبيحافظ على كل اسم وكل رقم", "seconds": 3.5},
    {"text": "بالاختبار الحي: 7 من 7 أرقام مطابقة", "seconds": 4},
    {"text": "جرّبه وقلّي رأيك", "seconds": 3}]}


class M:
    def __init__(self, reply):
        self.reply = reply

    def converse(self, system, messages, **kw):
        return self.reply


def test_script_from_the_model_passes_the_claims_guard():
    sc = reels.write_script(M(json.dumps(GOOD, ensure_ascii=False)), BRIEF)
    assert sc.problems == [] and sc.duration == 14


def test_script_with_a_promise_or_an_invented_number_is_stopped():
    bad = {"title": "x", "scenes": [{"text": "ربح مضمون مع عثمان", "seconds": 3},
                                    {"text": "95% من المستخدمين مبسوطين", "seconds": 3}]}
    sc = reels.write_script(M(json.dumps(bad, ensure_ascii=False)), BRIEF)
    assert any("promises" in p for p in sc.problems) and any("95" in p for p in sc.problems)
    with pytest.raises(reels.ReelError):
        reels.render(sc, "/tmp/never")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_acceptance_reel_with_exact_subtitles_and_phone_preview(tmp_path):
    sc = reels.check_script(reels.parse_script(json.dumps(GOOD, ensure_ascii=False)), BRIEF)
    paths = reels.render(sc, tmp_path / "reel")
    assert reels.verify_reel(paths, sc) == []
    assert paths["thumbnail"].stat().st_size > 0
    assert paths["preview"].stat().st_size < paths["video"].stat().st_size
    with pytest.raises(reels.ReelError):
        reels.render(sc, tmp_path / "reel")                # never renders over an earlier reel


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_verify_catches_subtitles_that_differ_from_the_script(tmp_path):
    sc = reels.check_script(reels.parse_script(json.dumps(GOOD, ensure_ascii=False)), BRIEF)
    paths = reels.render(sc, tmp_path / "reel")
    paths["srt"].write_text(paths["srt"].read_text(encoding="utf-8").replace("7 من 7", "6 من 7"), encoding="utf-8")
    assert "srt text differs from the script" in reels.verify_reel(paths, sc)


# ---------------------------------------------------------------- publishing gate

def _queue(tmp_path):
    ch = tmp_path / "channels.json"
    ch.write_text(json.dumps({"x": {"account": "@QANTS_Options", "verified": True},
                              "tiktok": {"account": "@someone", "verified": False}}), encoding="utf-8")
    return pub.Queue(tmp_path / "queue.json", pub.load_channels(ch))


def test_only_approved_verified_channels_and_accounts(tmp_path):
    q = _queue(tmp_path)
    with pytest.raises(pub.PublishError):
        q.add("tiktok", "x", account="@someone")                 # not verified
    with pytest.raises(pub.PublishError):
        q.add("x", "x", account="@arabia092")                    # not the verified account
    p = q.add("x", "نص المنشور", account="@QANTS_Options", when="2026-12-29T10:00:00")
    assert p.status == pub.NEEDS_APPROVAL and q.ready() == []


def test_a_post_is_ready_only_after_allans_approval_and_an_edit_resets_it(tmp_path):
    q = _queue(tmp_path)
    p = q.add("x", "نص", account="@QANTS_Options")
    with pytest.raises(pub.PublishError):
        q.approve(p.id, by_allan=False)
    q.approve(p.id, by_allan=True)
    assert [x.id for x in q.ready()] == [p.id]
    q.edit(p.id, "نص معدّل")
    assert q.ready() == [] and q.get(p.id).status == pub.NEEDS_APPROVAL
    assert pub.Queue(tmp_path / "queue.json", q.channels).get(p.id).text == "نص معدّل"   # saved


def test_publishing_module_has_no_network_code():
    src = open(pub.__file__, encoding="utf-8").read()
    for bad in ("urllib", "httpx", "requests", "socket", "smtplib"):
        assert bad not in src


# ---------------------------------------------------------------- mail, reports, relationships

@pytest.mark.parametrize("sender,subject,body,kind", [
    ("PayPal <service@paypa1-secure.com>", "Action required", "Your account will be suspended. Verify your account now.",
     comms.SCAM),
    ("بنك <x@bank.example>", "عاجل", "حسابك موقوف، ابعتلي كود التحقق فوراً", comms.SCAM),
    ("Martin <info@bucarr.com>", "Call", "Can you send an invite for Monday?", comms.NEEDS_REPLY),
    ("News <n@letters.io>", "Weekly", "Read more... unsubscribe", comms.NEWSLETTER),
    ("Bot <ci@github.com>", "Build passed", "All checks passed.", comms.FYI),
])
def test_triage(sender, subject, body, kind):
    assert comms.triage(comms.Message(sender, subject, body))[0] == kind


def test_templates_fill_every_slot_and_nothing_else():
    t = {"meeting_confirm": "أهلين {name}، تمام، منلتقي {day} الساعة {time}. علان"}
    assert comms.fill(t, "meeting_confirm", {"name": "مارتن", "day": "الاثنين", "time": "11:00"}) == \
        "أهلين مارتن، تمام، منلتقي الاثنين الساعة 11:00. علان"
    with pytest.raises(comms.TemplateError):
        comms.fill(t, "meeting_confirm", {"name": "مارتن", "day": "", "time": "11:00"})
    with pytest.raises(comms.TemplateError):
        comms.fill(t, "meeting_confirm", {"name": "م", "day": "د", "time": "ت", "price": "500"})
    with pytest.raises(comms.TemplateError, match="draft for Allan"):
        comms.fill(t, "partnership_offer", {})


def test_short_report_and_limiter():
    r = comms.short_report("تقرير عثمان", [f"بند {i}" for i in range(1, 9)])
    assert len(r.splitlines()) == 5 and r.endswith("و5 بنود تانية بالتطبيق")
    lim = comms.ReportLimiter(per_day=2)
    assert lim.may_send(datetime(2026, 12, 28, 23, 0))[0] is False          # quiet hours
    for h in (10, 11):
        ok, _ = lim.may_send(datetime(2026, 12, 28, h, 0))
        assert ok
        lim.record(datetime(2026, 12, 28, h, 0))
    assert lim.may_send(datetime(2026, 12, 28, 12, 0)) == (False, "daily cap 2 reached")


def test_relationship_log():
    cs = [comms.Contact("Martin", next_step="send the agenda", due="2026-12-28"),
          comms.Contact("Malaz", next_step="follow up", due="2027-01-05"),
          comms.Contact("Max")]
    assert [c.name for c in comms.due(cs, date(2026, 12, 28))] == ["Martin"]
    assert comms.no_next_step(cs) == ["Max"]
