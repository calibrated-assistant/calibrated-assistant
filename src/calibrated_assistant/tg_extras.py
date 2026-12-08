"""Telegram commands for the brief's items 1, 3, 4, 6, 7: /mode, /skills, /skill, /skill_save, /skill_test,
/run, /sites, /models. Kept apart from telegram_bot.py so the chat core stays unchanged."""
from __future__ import annotations

import re
import time

from . import roles, routing, sandbox, skills as skillmod, webtool

EXTRA_COMMANDS = ("/mode", "/modes", "/skills", "/skill", "/skill_save", "/skill_test", "/run", "/sites", "/models",
                  "/academy", "/الأكاديمية", "/اكاديمية")
LAST_RUN_TTL = 3600.0

HELP_AR = ("\n\nأوامر جديدة:\n"
           "/mode: الأوضاع الثلاثة (معايرة، خبير، إلهام) وأي أمر بيستخدم أي وضع\n"
           "/skills: مكتبة المهارات (الوصفات) · /skill الاسم: وصفة وحدة\n"
           "/skill_save الاسم | المشكلة: احفظ آخر حل كوصفة (مجرَّبة بس إذا آخر كود اشتغل بالصندوق ونجح)\n"
           "/skill_test الاسم: شغّل كود الوصفة بالصندوق المعزول\n"
           "/run الكود: شغّل كود Python بالصندوق المعزول (مطفي إلا إذا OTHMAN_SANDBOX=1)\n"
           "/sites: المواقع المسموح أقرأ منها · /models: توجيه النماذج\n"
           "/academy: الأكاديمية: مستواي وشو ناقصني للمستوى الجاي (قراءة فقط)")


def _code_from(text: str) -> str:
    m = re.search(r"```(?:python|py)?\s*\n?(.*?)```", text or "", re.S)
    return (m.group(1) if m else text or "").strip()


def mode_text(lang: str) -> str:
    if lang == "ar":
        return ("عندي 3 أوضاع منفصلة:\n"
                "1) معايرة: أسئلة صح/خطأ و othman_ask وبركة ميزان. نعم/لا/ما بعرف مع ثقة، العتبة 55% والسقف 95%. "
                "الدور ما بيأثر عليها أبداً.\n"
                "2) خبير: /analyze و /think ومهام البحث. بستخدم دور «خبير وكلاء الذكاء الاصطناعي» وبدوّر بمكتبة المهارات قبل ما أبلّش.\n"
                f"3) إلهام: /inspire و /تأمل. نفس الدور، وكل النتائج موسومة «{roles.IDEAS_TAG}».\n"
                "الوضع بيتحدد من الأمر نفسه، مش من المحادثة.")
    return ("Three separate modes:\n1) Calibration: true/false claims, othman_ask and the Mizan pool. yes/no/idk with "
            "a confidence, threshold 55%, cap 95%. The role never touches it.\n2) Expert: /analyze, /think and research "
            "tasks use the «AI agents expert» role and search the skills library first.\n3) Inspiration: /inspire and "
            f"/reflect use the role; every output is tagged «{roles.IDEAS_TAG}».")


def sites_text(lang: str) -> str:
    base = sorted(webtool.ALLOWED_HOSTS)
    extra = webtool.extra_hosts()
    bad = webtool.rejected_extra_hosts()
    if lang == "ar":
        out = ["المواقع اللي أداة البيانات العامة بتقرأ منها (قراءة بس، https، بدون مفاتيح):"]
        out += [f"• {h}" for h in base]
        out.append("مواقع إضافية سمّيتها أنت: " + (", ".join(extra) if extra else "ولا وحدة"))
        if bad:
            out.append("انرفضت (مش اسم موقع صالح أو ممنوع): " + ", ".join(bad))
        out.append("بس أنت بتضيف مواقع: سطر OTHMAN_EXTRA_SITES بملف settings.json.")
        out.append("ملاحظة: مهمة «جلب رابط» اللي بتطلبها أنت بتقدر تجيب أي صفحة عامة؛ هالقائمة لأداة البيانات تبعت الأسئلة.")
        return "\n".join(out)
    out = ["Hosts the public-data tool may read (GET only, https, no keys):"] + [f"• {h}" for h in base]
    out.append("Extra hosts you named: " + (", ".join(extra) if extra else "none"))
    if bad:
        out.append("Refused entries: " + ", ".join(bad))
    out.append("Only you add hosts: OTHMAN_EXTRA_SITES in settings.json.")
    return "\n".join(out)


def models_text(model, lang: str) -> str:
    st = routing.StrongPolicy().status()
    name = getattr(model, "name", "?")
    if lang == "ar":
        strong = st["strong_model"] or "ولا واحد (صفر إنفاق)"
        state = "شغّال" if st["active"] else f"مش شغّال: {st['reason']}"
        return (f"النموذج الحالي للروتين والمعايرة: {name}\n"
                f"نموذج أقوى لـ think/inspire/reflect بس: {strong} ({state})\n"
                f"استهلاك اليوم: {st['used_today_tokens']} من {st['daily_cap_tokens']} توكن تقريباً.\n"
                "إذا النموذج الأقوى علّق أو خلص حدّه، النموذج الحالي بيجاوب.")
    return (f"Routine and calibration model: {name}\nStronger model for think/inspire/reflect only: "
            f"{st['strong_model'] or 'none (zero spend)'} ({'active' if st['active'] else st['reason']})\n"
            f"Used today: ~{st['used_today_tokens']} of {st['daily_cap_tokens']} tokens.")


def academy_text(lang: str, *, academy=None, skills=None) -> str:
    """Read-only academy card: the level (derived from evidence), what the next level still needs. Never runs exams."""
    from . import academy as ac
    ar = lang == "ar"
    try:
        acad = academy or ac.default_academy(runner=None)
        if skills is not None and academy is None:
            acad.skills = skills
        st = acad.status()
    except Exception as e:
        return (f"🎓 الأكاديمية مش جاهزة على هالجهاز ({type(e).__name__}). البنك لازم يكون بـ ~/QANTS-Academy/bank"
                if ar else f"🎓 The academy is not set up on this machine ({type(e).__name__}).")
    cur = st["current_level"]
    lines = [f"🎓 أكاديمية QANTS: المستوى الحالي {cur} من 8" if ar else f"🎓 QANTS Academy: level {cur} of 8"]
    if not st["ledger_ok"]:
        lines.append("⚠️ سجل الأدلة مكسور، وما بنعتمد أي نتيجة لحد ما ينصلح." if ar else "⚠️ The evidence ledger is broken.")
    for lv in st["levels"]:
        title = lv["title_ar"] if ar else lv["title_en"]
        if lv["passed"]:
            mark = "✅"
        elif lv["n"] == cur + 1 and lv["available"]:
            mark = "📖"
        else:
            mark = "🔒"
        extra = ""
        if lv["attempts"]:
            extra = (f" · محاولات {lv['attempts']}، آخر علامة {round(100 * (lv['last_score'] or 0))}%" if ar else
                     f" · {lv['attempts']} attempts, last {round(100 * (lv['last_score'] or 0))}%")
        lines.append(f"{mark} {lv['n']}. {title}{extra}")
    nxt = next((lv for lv in st["levels"] if lv["n"] == cur + 1), None)
    if nxt and nxt["available"]:
        lv = ac.level(nxt["n"])
        lines.append("\nللمستوى الجاي ناقصني:" if ar else "\nStill needed for the next level:")
        store = acad.skills
        for name in lv.skills:
            s = store.get(name)
            lines.append(f"• {name}: " + (skillmod.status_label(s.status, lang) if s else
                                          ("ما انبنت لسا" if ar else "not built yet")))
        passed_exam = not any("exam" in r for r in nxt["reasons"])
        lines.append(("• الامتحان: " + ("✅ ناجح" if passed_exam else "لسا ما نجحت فيه")) if ar else
                     ("• Exam: " + ("✅ passed" if passed_exam else "not passed yet")))
    elif nxt:
        lines.append(f"\nالمستوى {nxt['n']} بيفتح بالمرحلة {nxt['phase']}." if ar else
                     f"\nLevel {nxt['n']} opens in phase {nxt['phase']}.")
    lines.append("\nالمستوى بينحسب من الأدلة بس، مش من كلامي. الامتحانات بتنعمل من الكمبيوتر." if ar else
                 "\nThe level comes from evidence only. Exams run on the PC.")
    return "\n".join(lines)


class ExtrasMixin:
    """Mixed into TelegramBot. Needs self.api, self.history, self.assistant."""

    skills_store = None

    def _skills(self):
        if self.skills_store is None:
            self.skills_store = skillmod.default_store()
        return self.skills_store

    def _extra_command(self, cid: int, cmd: str, args: list[str], lang: str, raw: str = "") -> bool:
        if cmd not in EXTRA_COMMANDS:
            return False
        ar = lang == "ar"
        say = lambda s: self.api.send_message(cid, s)
        rest = raw.split(None, 1)[1] if raw and len(raw.split(None, 1)) > 1 else " ".join(args)
        if cmd in ("/mode", "/modes"):
            say(mode_text(lang))
        elif cmd == "/sites":
            say(sites_text(lang))
        elif cmd == "/models":
            say(models_text(getattr(self.assistant, "model", None), lang))
        elif cmd == "/skills":
            items = self._skills().list()
            if not items:
                say("مكتبة المهارات فاضية." if ar else "The skills library is empty.")
            else:
                lines = [("مكتبة المهارات:" if ar else "Skills library:")]
                for s in items[:40]:
                    mark = {"TESTED": "✅", "FAILED": "❌", "LEARNED": "📘"}.get(s.status, "🧪")
                    lines.append(f"{mark} {s.name} [{s.status}]: {s.problem[:80]}")
                lines.append("✅ مجرَّبة بالصندوق · ❌ فشلت · 🧪 مش مجرَّبة · 📘 معرفة بلا كود. /skill الاسم للتفاصيل."
                             if ar else "✅ tested in the sandbox · ❌ failed · 🧪 not tested · 📘 knowledge, no code. "
                             "/skill name for details.")
                say("\n".join(lines))
        elif cmd == "/skill":
            s = self._skills().get(rest.strip()) if rest.strip() else None
            say(s.render(lang) if s else ("ما في وصفة بهالاسم. /skills للقائمة." if ar else "No such recipe. /skills lists them."))
        elif cmd == "/skill_save":
            say(self._skill_save(cid, rest, lang))
        elif cmd == "/skill_test":
            say(self._skill_test(rest.strip(), lang))
        elif cmd == "/run":
            say(self._run_code(cid, _code_from(rest), lang))
        elif cmd in ("/academy", "/الأكاديمية", "/اكاديمية"):
            say(academy_text(lang, skills=self._skills()))
        return True

    def _run_code(self, cid: int, code: str, lang: str) -> str:
        ar = lang == "ar"
        if not sandbox.enabled():
            return ("الصندوق المعزول مطفي. ما بشغّل كود إلا لما تشغّله أنت (OTHMAN_SANDBOX=1 بملف settings.json)."
                    if ar else "The sandbox is off. Set OTHMAN_SANDBOX=1 in settings.json to turn it on.")
        if not code:
            return "ابعت الكود بعد /run." if ar else "Send the code after /run."
        self.api.send_typing(cid)
        r = sandbox.run_python(code)
        if not hasattr(self, "_last_run"):
            self._last_run = {}
        self._last_run[cid] = (code, r, time.monotonic())
        tail = ("\nإذا بدك تحفظه كوصفة مجرَّبة: /skill_save الاسم | شو المشكلة اللي بيحلها" if (ar and r.ok) else
                "\nSave it as a tested recipe: /skill_save name | problem" if r.ok else "")
        return sandbox.format_result(r, lang) + tail

    def _skill_save(self, cid: int, rest: str, lang: str) -> str:
        ar = lang == "ar"
        name, _, problem = (rest or "").partition("|")
        name, problem = name.strip(), problem.strip()
        if not name:
            return ("اكتب: /skill_save الاسم | المشكلة" if ar else "Usage: /skill_save name | problem")
        last = getattr(self, "_last_run", {}).get(cid)
        hist = list(self.history.get(cid) or [])
        last_answer = next((m["content"] for m in reversed(hist) if m.get("role") == "assistant"), "")
        store = self._skills()
        try:
            if last and last[1].ok and time.monotonic() - last[2] < LAST_RUN_TTL:
                sk = skillmod.Skill(name=name, problem=problem or name, steps=["run the code below"], code=last[0],
                                    origin="owner")
                sk = skillmod.save_tested(store, sk, last[1])
                self._last_run.pop(cid, None)
                return (f"✅ انحفظت الوصفة «{sk.name}» ومعلّمة مجرَّبة (اشتغلت بالصندوق ونجحت)." if ar else
                        f"✅ Saved «{sk.name}», marked tested (it ran in the sandbox and succeeded).")
            if not last_answer:
                return ("ما في حل أحفظه لسا. اسألني أو شغّل كود بـ /run أول." if ar else
                        "Nothing to save yet. Ask me something or /run code first.")
            steps = [ln.strip(" -•\t") for ln in last_answer.splitlines() if ln.strip()][:8]
            sk = skillmod.Skill(name=name, problem=problem or name, steps=steps, code=_code_from(last_answer)
                                if "```" in last_answer else "", origin="owner",
                                worked_when=time.strftime("%Y-%m-%d") + " (saved by the owner)")
            sk = store.save(sk)
            return (f"🧪 انحفظت الوصفة «{sk.name}» بس مش مجرَّبة. بتصير مجرَّبة لما كودها يشتغل بالصندوق: /skill_test {sk.name}"
                    if ar else f"🧪 Saved «{sk.name}» (not tested). /skill_test {sk.name} runs it in the sandbox.")
        except skillmod.SkillError as e:
            return str(e)

    def _skill_test(self, name: str, lang: str) -> str:
        ar = lang == "ar"
        if not sandbox.enabled():
            return ("الصندوق المعزول مطفي، فما بقدر أجرّب الوصفة." if ar else "The sandbox is off.")
        try:
            s, r = skillmod.test_skill(self._skills(), name)
        except skillmod.SkillError as e:
            return str(e)
        head = (f"✅ الوصفة «{s.name}» صارت مجرَّبة (TESTED)." if s.tested else
                f"❌ الوصفة «{s.name}» فشلت بالصندوق (FAILED). صلّح الكود وجرّب مرة ثانية.") if ar \
            else (f"✅ «{s.name}» is now TESTED." if s.tested else f"❌ «{s.name}» FAILED in the sandbox.")
        return head + "\n" + sandbox.format_result(r, lang)
