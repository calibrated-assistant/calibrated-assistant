# QANTS Agent Academy — وثيقة التنفيذ الهندسية الملزمة (Othman 2.0)

| البند | القيمة |
|---|---|
| الإصدار | 1.0 — 8 ديسمبر 2026 |
| يبني على | المستودع عند `d7e1c90` (الإصدار 1.1، تحديث 7 ديسمبر) |
| الحالة | **ملزمة**. كل «يجب» شرط قبول، وكل «يُمنع» سبب رفض للدمج |
| المرحلة المنفَّذة الآن | المرحلة الأولى فقط (Othman Expert). المرحلتان 2 و3 تصميم واجهات فقط |

---

## 0. قواعد قراءة هذه الوثيقة

* **يجب** = شرط قبول. أي دمج لا يحققه يُرفض.
* **يُمنع** = سبب رفض فوري، حتى لو نجحت الاختبارات.
* كل شرط في القسم 3 مربوط بمكان تطبيقه في الكود وباختبار باسمه. الشرط الذي ليس له اختبار يُعتبر غير منفَّذ.
* الكود يغلب الوصف: إذا اختلف سلوك الكود عن هذه الوثيقة فهذا خطأ يُصلَّح في أحدهما بقرار موثّق، ولا يُترك.

## 1. الهدف وتعريف النجاح

**الهدف:** تحويل Othman إلى وكيل متخصص في هندسة وتطوير وكلاء الذكاء الاصطناعي، وأول خريج من QANTS Agent Academy.

**تعريف النجاح:** ليس أن «يعرف» عثمان، بل أن يثبت بأدلة يعيد طرف ثالث التحقق منها أنه:

1. تعلّم (سجل دراسة مرتبط بمصادر).
2. بنى (كود مهارة).
3. اختبر (تشغيل في الصندوق المعزول مع assert).
4. اكتشف أخطاءه (تحليل أخطاء محفوظ بعد كل رسوب).
5. أصلحها (إعادة اختبار المهارة بكود جديد).
6. أثبت كفاءته (امتحان مخفي يصحّحه كود حتمي).

**ما لا يُعتبر نجاحاً أبداً:** نص يكتبه النموذج يقول «نجحت» أو «اختبرت» أو «فهمت». الأكاديمية لا تقرأ ادعاءات النموذج كدليل في أي مسار.

## 2. نتيجة التدقيق: المحركات العشرة مقابل الملفات الفعلية

| المحرك | الحالة | الملفات | القرار |
|---|---|---|---|
| Othman Core | موجود | `brain.py`, `planner.py`, `reasoning.py`, `graph.py` | لا يُعدَّل في المرحلة 1 |
| Knowledge Engine | موجود | `books.py`, `retrieve.py`, `semantic.py`, `notes.py` | يُستخدم كما هو لمصادر الدراسة (`othman_add_source`) |
| Learning Engine | **ناقص** | — | **جديد: `academy.py`** |
| Skills Engine | موجود، ناقص الحالات | `skills.py` | **يُطوَّر:** 4 حالات + تسجيل الاختبار في السجل |
| Coding Engine | موجود | `sandbox.py` | **يُطوَّر:** `code_sha` و`profile` في `RunResult` (إضافة فقط) |
| Agent Builder | **ناقص** | — | المرحلة 2: `builder.py` (واجهة في القسم 8) |
| Testing Engine | موجود | `exam.py`, `evaluate.py`, `scoring.py` | يُعاد استخدام `scoring.brier` وفكرة commit-reveal من `exam.py` |
| Security Engine | موجود | `lease.py`, حماية الكتابة في `mcp_server.py`, حارس `sandbox.py` | لا يُعدَّل؛ يُضاف عزل بنك الامتحانات |
| Mizan Reflex | موجود باسم آخر | `metacog.py`, `reflect.py`, `scoring.py` | لا يُعدَّل. الاسم «Mizan Reflex» يشير إلى هذه الملفات |
| Certification Engine | **ناقص** | — | المرحلة 3: `certify.py` (واجهة في القسم 8) |

**وحدة مساندة جديدة واحدة: `evidence.py`** (سجل الأدلة). مبرر عدم إعادة استخدام سجل التدقيق الموجود في `mcp_server.py`: ذلك السجل يسجّل عمليات الكتابة عبر MCP ولا يحمل الحقول الستة الإلزامية ولا سلسلة تجزئة. الأكاديمية والبنّاء والشهادة تحتاج كلها سجلاً واحداً بهذه المواصفات، لذلك يُبنى مرة واحدة ويُشارك.

**ما لا يُلمس في المرحلة 1:** مسار سجلات Mizan (`pool.py`, `scripts/register_and_check.py`)، امتحان Express (`exam.py`)، `othman_ask` (العتبة 0.55، السقف 0.95)، وضع المعايرة في `roles.py`.

## 3. الشروط الإلزامية ومكان تطبيقها

### 3.1 الشروط الخمسة

| # | الشرط | مكان التطبيق | الاختبار |
|---|---|---|---|
| ش1 | لا انتقال بين المستويات دون أدلة قابلة للتحقق | `Academy.gate()` و`Academy.current_level()`: المستوى **مشتق** من السجل في كل مرة، ولا يُخزَّن كرقم يمكن تعديله. `take_exam(n)` يرفض إذا لم تجتز بوابة n−1 | `test_no_level_without_evidence`, `test_level_is_derived_not_stored` |
| ش2 | كل مهارة لها حالة: LEARNED / UNTESTED / TESTED / FAILED | `Skill.status` في `skills.py` (جدول 4.1) | `test_skill_four_states` |
| ش3 | كل اختبار يسجّل: المدخلات، إصدار النموذج، إصدار الكود، النتيجة، الدليل، القيود | `Ledger.append()` يرفض أي سجل ينقصه أحد الحقول الستة | `test_ledger_requires_six_fields` |
| ش4 | أي تعديل في كود مهارة مختبرة يلغي صلاحية اختبارها | الحالة مشتقة من SHA-256 للكود الحالي مقابل البصمة المسجّلة؛ والبوابة تشترط سجل `skill_test` بالبصمة نفسها | `test_edit_invalidates_test`, `test_gate_rejects_edited_skill` |
| ش5 | لا شهادة دون امتحان عملي مستقل قابل لإعادة التحقق | `Academy.reverify()` في المرحلة 1؛ `certify.py` في المرحلة 3 يشترط `exam_attempt` ناجحاً و`reverify` مطابقاً | `test_reverify_reproduces_score` |

### 3.2 القيود الثمانية (من تعليمات المالك)

| القيد | التطبيق |
|---|---|
| لا حذف لميزة تعمل | كل التغييرات إضافية. كل الاختبارات الحالية (482) يجب أن تبقى ناجحة |
| لا محرك جديد إذا الموجود يكفي | القسم 2. الجديد فقط: `academy.py`, `evidence.py` |
| لا تعديل لسجلات Mizan دون موافقة | `academy.py` و`evidence.py` لا يستوردان `mcp_client` ولا `pool` ولا أي أداة Mizan. الاختبار: `test_academy_never_touches_mizan` |
| لا صلاحيات تنفيذ مفتوحة | كل تنفيذ عبر `sandbox.run_python` فقط، وهو مطفأ افتراضياً (`OTHMAN_SANDBOX`) |
| إجابة النموذج ليست دليلاً | التصحيح في كود حتمي على جهاز المضيف؛ مخرجات النموذج مدخلات للتصحيح فقط |
| لا شهادة دون اختبار مستقل | ش5 |
| إمكانية الرجوع | القسم 11 |
| كل تطوير = اختبار + دليل + نتيجة | قسم «معايير القبول» (10.3) |

## 4. نموذج البيانات

### 4.1 حالات المهارة (`skills.py`) — مشتقة، لا تُكتب يدوياً

| الحالة | الشرط (يُحسب بهذا الترتيب) | المعنى |
|---|---|---|
| `LEARNED` | لا يوجد كود قابل للتشغيل | معرفة مكتوبة فقط (خطوات). **لا تُحتسب دليلاً على كفاءة عملية** |
| `TESTED` | `sha256(code) == tested_code_sha` | آخر تشغيل لهذا الكود بعينه نجح في الصندوق |
| `FAILED` | `sha256(code) == failed_code_sha` | آخر تشغيل لهذا الكود بعينه فشل |
| `UNTESTED` | غير ذلك | كود لم يُشغَّل، أو تغيّر بعد آخر تشغيل |

قواعد:

* الحقلان الجديدان `failed_code_sha` و`failed_at` اختياريان، فتبقى الملفات القديمة صالحة (تُقرأ `UNTESTED` أو `TESTED` كما كانت).
* `Skill.tested` يبقى كما هو (`status == TESTED`) حتى لا ينكسر أي مستدعٍ.
* النجاح يمحو `failed_code_sha`، والفشل يمحو `tested_code_sha`. لا تكون المهارة في حالتين.
* `SkillStore.save()` دون `keep_test` يمحو البصمتين معاً (السلوك الحالي، موسَّع).
* تغيير مقصود وموثّق في الواجهة: `/skills` في Telegram يعرض الحالة بين قوسين، والمهارة بلا كود تظهر بـ 📘 بدل 🧪. الاختبار المعدّل: `test_run_then_skill_save_marks_the_recipe_tested`.
* **شرط الأكاديمية الإضافي:** المهارة المطلوبة لبوابة مستوى تُحتسب فقط إذا كانت `TESTED` **و** كودها يحتوي `assert` واحداً على الأقل **و** لها سجل `skill_test` في السجل بالبصمة نفسها. السبب: كود ينتهي بـ exit 0 دون أي فحص لا يثبت شيئاً.

### 4.2 سجل الأدلة (`evidence.py`)

ملف JSONL للإضافة فقط في `<data dir>/academy/ledger.jsonl`. كل سطر سجل واحد:

```json
{
  "id": "ev-20261208T210501Z-3f9a1c",
  "ts": "2026-12-08T21:05:01Z",
  "kind": "exam_attempt",
  "subject": "level-1",
  "inputs":   { "...": "ما الذي اختُبر وبأي مدخلات" },
  "model":    "api.groq.com:openai/gpt-oss-120b | none",
  "code_version": { "othman": "1.1", "academy": "academy-1.0", "modules_sha": "…", "git": "…|null" },
  "result":   { "passed": true, "score": 0.85 },
  "evidence": { "...": "ما يعيد التحقق: إجابات، مخرجات، بصمات" },
  "limits":   { "...": "حدود الصندوق، حجم النموذج، ما لا يغطيه الاختبار" },
  "refs": ["ev-…"],
  "prev": "<hash السجل السابق>",
  "hash": "sha256(canonical(record بدون hash))"
}
```

* الحقول الستة `inputs, model, code_version, result, evidence, limits` **إلزامية**. `None` أو غيابها = `LedgerError`. القيمة `"none"` في `model` مسموحة وتعني «لم يُستخدم نموذج لغة» (مثل تشغيل مهارة في الصندوق).
* `code_version.modules_sha` = SHA-256 لمصادر `academy.py, evidence.py, skills.py, sandbox.py, scoring.py` معاً. يعمل دون git على جهاز المالك.
* `Ledger.verify()` يعيد حساب كل `hash` ويتحقق من `prev`. أي تعديل يدوي في أي سطر يكسر السلسلة، **والبوابات ترفض العمل على سجل مكسور**.
* القيد الصادق: سلسلة التجزئة تكشف تعديل سطر، لكنها لا تمنع من يملك الجهاز من إعادة كتابة السجل كاملاً. الحل في المرحلة 3: تثبيت `head()` خارجياً (Mizan أو توقيع المالك) عند إصدار الشهادة.

أنواع السجلات:

| `kind` | المرحلة | يُكتب عند |
|---|---|---|
| `study` | 1 | تسجيل دراسة موضوع من مصادر محددة |
| `skill_test` | 1 | تشغيل كود مهارة في الصندوق (نجاح أو فشل) |
| `exam_commit` | 1 | تثبيت بصمة الإجابات **قبل** التصحيح |
| `exam_attempt` | 1 | نتيجة محاولة امتحان |
| `error_analysis` | 1 | تحليل أخطاء محاولة راسبة |
| `reverify` | 1 | إعادة تصحيح محاولة سابقة |
| `level_passed` | 1 | اجتياز بوابة مستوى (مع مراجع الأدلة) |
| `build_run`, `build_report` | 2 (محجوز) | البنّاء |
| `cert_issued`, `mizan_submission` | 3 (محجوز) | الشهادة |

## 5. `academy.py` — محرك التعلم

### 5.1 المنهج: ثمانية مستويات

| # | المستوى | المرحلة | يحتاج | المهارات المطلوبة (TESTED + assert + سجل) |
|---|---|---|---|---|
| 1 | AI Foundations | 1 | stdlib sandbox | `cosine-similarity`, `text-chunking`, `top-k-retrieval` |
| 2 | Agent Architecture | 1 | stdlib sandbox | `agent-loop-state-machine`, `tool-call-validator`, `memory-buffer` |
| 3 | Agent Engineering | 2 | Agent Sandbox + builder | وكيل عملي 1 (LangGraph + أدوات) |
| 4 | Multi-Agent Engineering | 2 | Agent Sandbox + builder | وكيلان عمليان إضافيان + نظام Multi-Agent |
| 5 | Agent Evaluation | 2 | stdlib sandbox | `brier-ece-report`, `latency-cost-report` |
| 6 | Agent Security | 2 | Agent Sandbox | `tool-permission-policy`, `secret-scrubber`, اجتياز اختبارات حقن |
| 7 | Agent Learning | 2 | stdlib sandbox | `error-clustering`, `version-ab-compare` |
| 8 | Professional Agent Architect | 3 | builder + certify | مشروع تخرج + دفاع أمام لجنة آلية |

* المستوى غير المتاح (`needs` غير متوفر) يُعرض في الحالة لكنه **يرفض** الامتحان برسالة واضحة.
* المستويات متسلسلة. لا يُفتح امتحان المستوى n قبل اجتياز بوابة n−1.

### 5.2 البوابة (`gate(n)`)

تنجح البوابة فقط إذا تحققت كل الشروط، وتعيد قائمة الأسباب عند الفشل:

1. `ledger.verify()` سليم.
2. بوابة n−1 ناجحة (تكرارياً حتى المستوى 1).
3. يوجد `exam_attempt` للمستوى n بنتيجة `passed=true`، وبصمة البنك المسجّلة فيه تطابق ملف البنك الحالي.
4. كل مهارة مطلوبة: `TESTED` + `assert` + سجل `skill_test` ناجح ببصمة الكود الحالية.

`current_level()` = أعلى n تنجح بوابته وكل ما قبلها. **يُحسب في كل استدعاء ولا يُخزَّن.**

### 5.3 دورة التعلم (ما يمنع أكاديمية الحفظ)

```
study ─► build skill code ─► skill_test (sandbox) ─► FAILED? ─► fix ─► skill_test
                                    │ TESTED
                                    ▼
                         take_exam (hidden bank) ─► passed? ─► promote ─► level n+1
                                    │ failed
                                    ▼
                         analyze (error_analysis) ─► fix skills / study topics ─► retry
```

قواعد إلزامية:

* **لا إعادة امتحان دون تحليل:** بعد محاولة راسبة يرفض `take_exam` أي محاولة جديدة للمستوى نفسه حتى يوجد `error_analysis` لاحق لها.
* **تحليل الأخطاء لا يكشف المفتاح:** يعطي الموضوع ونوع السؤال وفئة الخطأ (`wrong`, `format`, `crash`, `timeout`, `no_answer`)، ولا يعطي الإجابة الصحيحة ولا مدخلات الحالات المخفية. هدفه توجيه الدراسة، لا حفظ الأسئلة.
* **تدوير النماذج:** كل محاولة تأخذ عينة من البنك بـ seed مسجَّل، وتفضّل الأسئلة التي لم تظهر في المحاولة السابقة.
* **الإجابات لا تدخل الذاكرة:** نص الامتحان وإجابات النموذج لا تُحفظ في `notes`, `books`, `skills` ولا في ذاكرة المعايرة. تُحفظ فقط في السجل.

### 5.4 الامتحان (`take_exam`)

1. فحص التوفر، والبوابة السابقة، وقاعدة التحليل قبل الإعادة.
2. سحب نموذج امتحان (form) من البنك بـ seed.
3. لكل سؤال: يُعطى المجيب **`public_item()` فقط** (المعرّف، النوع، الموضوع، النص، الخيارات، اسم الدالة وتوقيعها). المفتاح والحالات المخفية لا تغادر الذاكرة المحلية للمصحّح.
4. **commit:** تُحسب بصمة كل الإجابات وتُكتب `exam_commit` في السجل قبل أي تصحيح.
5. التصحيح الحتمي (القسم 6.3).
6. `exam_attempt` بالحقول الستة، مع مرجع إلى سجل الـ commit.

* إذا فشل المجيب (النموذج) في أكثر من نصف الأسئلة بخطأ تقني، **يُلغى الامتحان ولا يُسجَّل شيء**، لأن انقطاع الخدمة ليس نتيجة كفاءة. أما الفشل في سؤال واحد فيُحتسب إجابة خاطئة.
* النموذج الوهمي (`stub`) يُرفض قبل البدء.

قاعدة النجاح للمستوى 1: `score ≥ 0.80` **و** `brier ≤ 0.20` على أسئلة tf **و** `code_score ≥ 0.80`.

## 6. بنك الامتحانات المستقل والمخفي

### 6.1 الموقع والعزل

* المجلد: `OTHMAN_ACADEMY_BANK`، والافتراضي `~/QANTS-Academy/bank`.
* **يُمنع** أن يكون داخل مجلد بيانات عثمان أو مجلد المصادر أو مجلد الكتب. `bank_dir()` يتحقق ويرفض (`AcademyError`). الاختبار: `test_bank_must_be_outside_othman_folders`.
* **يُمنع** وضع البنك الحقيقي في هذا المستودع (المستودع عام). يوجد في المستودع نموذج صيغة للاختبارات فقط.
* لا توجد أداة MCP ولا أمر Telegram يقرأ البنك. الوحدة الوحيدة التي تقرأه هي `academy.ExamBank`.
* كاتب البنك جهة مستقلة عن النموذج الممتحَن. الإصدار الأول كتبه Claude، والنموذج الممتحَن هو `gpt-oss-120b`.

### 6.2 الصيغة: `level-<n>.json`

```json
{ "bank_id": "qants-l1", "level": 1, "version": "2026-12-08",
  "items": [
    {"id": "l1-001", "type": "mcq", "topic": "tokens", "prompt": "…", "choices": {"A": "…", "B": "…"}, "answer": "B"},
    {"id": "l1-010", "type": "numeric", "topic": "context", "prompt": "…", "answer": 3000, "tol": 0},
    {"id": "l1-020", "type": "tf", "topic": "rag", "prompt": "…", "answer": true},
    {"id": "l1-030", "type": "code_io", "topic": "embeddings", "prompt": "…",
     "function": "cosine", "signature": "cosine(a: list[float], b: list[float]) -> float",
     "cases": [{"args": [[1,0],[0,1]], "expect": 0.0}], "tol": 1e-6}
  ] }
```

### 6.3 التصحيح الحتمي

| النوع | ما يرسله المجيب | التصحيح (على المضيف) |
|---|---|---|
| `mcq` | `{"choice": "B"}` | مطابقة الحرف |
| `numeric` | `{"value": 3000}` | `abs(v − answer) ≤ tol` |
| `tf` | `{"p_true": 0.8}` | صحيح إذا `(p > 0.5) == answer`. `p = 0.5` = خطأ. يدخل في Brier عبر `scoring.brier` |
| `code_io` | `{"code": "def cosine(...): ..."}` | الكود يعمل في الصندوق مع مدخلات الحالات فقط، ويطبع المخرجات. **المقارنة بالقيم المتوقعة تتم خارج الصندوق**، فالكود الممتحَن لا يرى المفتاح ولا يستطيع تزوير النتيجة |

* لا يوجد في المرحلة 1 أي تصحيح بنموذج لغة. الأسئلة المفتوحة (تصميم، دفاع) تُضاف في المرحلة 3 بلجنة آلية بقواعد معلنة، وتُوسَم «شبه حتمية».
* `reverify(attempt_id)`: يعيد تصحيح الإجابات المحفوظة في السجل مقابل البنك (ويشترط تطابق البصمة)، ويجب أن يعطي النتيجة نفسها. يُكتب سجل `reverify`.

## 7. بيئتا التشغيل

### 7.1 Sandbox أساسي (موجود، `profile="stdlib"`)

كما في `sandbox.py`: مجلد مؤقت يُحذف، `python -I -S`، بيئة فارغة، 60 ث، 512MB، لا شبكة (audit hook + network namespace)، لا ملفات خارج المجلد، لا subprocess/ctypes. **التغيير الوحيد:** `RunResult` يحمل `code_sha` و`profile`.

### 7.2 Agent Sandbox (تصميم؛ يُبنى في المرحلة 2، `profile="agent"`)

| البند | المواصفة الملزمة |
|---|---|
| المكتبات | ملف قفل `agent-sandbox.lock` في المستودع: أسماء، إصدارات مثبتة، وبصمات `--hash`. القائمة المقترحة تنتظر موافقة المالك: `langgraph`, `langchain-core`, `pydantic`, `jsonschema`, `mcp` |
| التثبيت | سكربت يشغّله **المالك فقط** مرة واحدة: `pip install --require-hashes --no-deps -r agent-sandbox.lock` داخل venv منفصل في `<data dir>/agent-sandbox/venv` |
| أثناء التشغيل | **يُمنع** التثبيت. الحارس يمنع `pip` و`ensurepip` و`subprocess`. مجلد site-packages للقراءة فقط (يُضاف لجذور القراءة، والكتابة في المجلد المؤقت فقط) |
| الشبكة | ممنوعة كما في 7.1. أي نموذج لغة داخل الوكيل المختبَر هو نموذج وهمي بردود مسجلة يوفرها الـ harness، فلا مفاتيح ولا شبكة |
| الحدود | 120 ث، 1024MB، عملية واحدة، 50MB حد الكتابة |
| السلامة | قبل التشغيل يتحقق من بصمات الحزم المثبتة مقابل القفل. أي اختلاف = رفض التشغيل |
| التفعيل | `OTHMAN_AGENT_SANDBOX=1` منفصل عن `OTHMAN_SANDBOX`. مطفأ افتراضياً |

الواجهة: `sandbox.run_python(code, profile="agent", files={...})`، وتعيد `RunResult` نفسه. لا واجهة ثانية.

## 8. واجهات المرحلتين 2 و3 (عقد ثابت من الآن)

### 8.1 `builder.py` (المرحلة 2)

```python
@dataclass
class AgentSpec:        # ناتج تحليل الطلب
    name: str; goal: str; inputs: list[str]; outputs: list[str]
    tools: list[ToolSpec]      # اسم، صلاحيات، نمط الفشل
    memory: str; workflow: str # react | plan_execute | router | multi_agent
    model: str; eval_cases: list[dict]; approval_points: list[str]

def plan(request: str, model) -> AgentSpec                       # النموذج يقترح، والكود يتحقق من الحقول
def generate(spec: AgentSpec, model) -> dict[str, str]           # ملفات الكود
def run_cases(files, spec, *, runner) -> list[CaseResult]        # Agent Sandbox فقط
def build(request, model, *, ledger, runner, max_fix_rounds=3) -> BuildReport
```

* كل تشغيل يكتب `build_run` بالحقول الستة، والتقرير النهائي `build_report`.
* **التسليم يحتاج موافقة المالك** (`approve(report_id)`): لا نشر ولا تشغيل خارج الصندوق دونها.
* المستويان 3 و4 يقبلان فقط `build_report` بحالات تقييم مخفية من البنك، لا من الحالات التي كتبها عثمان.

### 8.2 `certify.py` (المرحلة 3)

```python
def issue(agent_id, *, ledger, academy, owner_approval: str) -> Certificate
def verify(certificate, *, ledger, bank) -> VerifyResult   # يعيد التصحيح بالكامل
```

الشهادة تحتوي: `agent_id` (هوية Mizan / ERC-8004)، إصدار عثمان، النموذج، المهارات (الاسم + بصمة الكود + مرجع `skill_test`)، مراجع `level_passed` لكل المستويات، مرجع الامتحان العملي النهائي، بصمات البنوك، `ledger.head()`، التاريخ، والجهة المصدرة. **لا إصدار** دون: بوابة المستوى 8، و`reverify` مطابق، وموافقة المالك. الإرسال إلى Mizan (`mizan_submission`) خطوة منفصلة بموافقة صريحة لكل إرسال.

## 9. Mizan

* Mizan جهة تقييم مستقلة عن الأكاديمية. الأكاديمية لا تكتب في Mizan في المرحلتين 1 و2.
* **يُمنع** على `academy.py` و`evidence.py` و`builder.py` استيراد عميل Mizan.
* المرحلة 3: `certify.py` يرسل فقط بعد موافقة صريحة، ويسجّل `mizan_submission`. لا تعديل لأي سجل رسمي قائم.

## 10. المرحلة الأولى: نطاق التسليم

### 10.1 الملفات

| الملف | التغيير |
|---|---|
| `evidence.py` | جديد |
| `academy.py` | جديد |
| `skills.py` | إضافة الحالات الأربع، `failed_code_sha/failed_at`، معامل `ledger=` في `test_skill` |
| `sandbox.py` | إضافة `code_sha` و`profile` إلى `RunResult` |
| `tg_extras.py` | `/skills` و`/skill` يعرضان الحالة؛ ❌ لـ FAILED |
| `cli.py` | أمر `academy` |
| `tests/test_academy.py` | جديد |
| `tests/fixtures/academy_bank_sample/level-1.json` | بنك عيّنة للاختبارات فقط |
| `__init__.py`, `pyproject.toml` | **لا تغيير.** `__version__` يُرسل إلى Mizan مع كل إجابة في `pool.py`، فرفعه يغيّر سجلات Mizan. للأكاديمية رقم مستقل: `evidence.ACADEMY_VERSION = "academy-1.0"`. رفع `__version__` قرار للمالك وحده |

### 10.2 أوامر CLI

```
calibrated-assistant academy curriculum
calibrated-assistant academy status
calibrated-assistant academy study LEVEL TOPIC [--source ID ...]
calibrated-assistant academy skill-test NAME          # يحتاج OTHMAN_SANDBOX=1
calibrated-assistant academy exam LEVEL [--seed N]    # يحتاج OTHMAN_SANDBOX=1 ونموذجاً
calibrated-assistant academy analyze ATTEMPT_ID
calibrated-assistant academy reverify ATTEMPT_ID
calibrated-assistant academy promote LEVEL
calibrated-assistant academy verify-ledger
```

### 10.3 معايير القبول

1. كل الاختبارات الحالية ناجحة. الاستثناء الوحيد اختبارا `test_voice` اللذان يعتمدان على خدمة صوت خارجية، وكانا يفشلان قبل التغيير في بيئة بلا تلك الخدمة.
2. كل اختبارات القسم 3 موجودة وناجحة.
3. مسار كامل مع مجيب وهمي: رسوب ← منع الإعادة ← تحليل ← إعادة ← نجاح ← `reverify` مطابق ← `promote` ← `current_level() == 1`.
4. تعديل سطر واحد في السجل ← `verify()` يفشل ← البوابات ترفض.
5. تعديل كود مهارة مطلوبة ← البوابة تسقط.

## 11. خطة التراجع

* قبل الدمج: وسم `v1.1-pre-academy` على `d7e1c90`.
* كل التغييرات إضافية. الإصدار 1.1 يقرأ ملفات المهارات الجديدة دون خطأ، لأن `Skill.from_dict` يتجاهل الحقول غير المعروفة.
* بيانات الأكاديمية في مجلد منفصل `<data dir>/academy/` يمكن حذفه أو أرشفته دون أثر على باقي عثمان.
* التراجع: `git checkout v1.1-pre-academy` ثم إعادة التثبيت. لا هجرة بيانات في أي اتجاه.

## 12. قيود صادقة

* الصندوق المعزول حارس قوي للكود الذي يطلبه المالك، وليس آلة افتراضية. لذلك تبقى الأكاديمية أداة للمالك وحده.
* البنك محمي بالعزل والإجراءات، لا بالتشفير. من يملك الجهاز يستطيع قراءته. الاستقلال المطلوب هو استقلال **عثمان** عن البنك، وهذا تحققه الحدود في 6.1.
* اجتياز بنك ثابت قد يتحول إلى حفظ مع كثرة المحاولات. العلاج: تدوير النماذج، وعدم كشف المفاتيح في التحليل، وتوسيع البنك وتحديث إصداره، مع تسجيل الإصدار في كل محاولة.
* المرحلة 1 لا تثبت أن عثمان يبني وكلاء. هذا يبدأ في المرحلة 2 مع Agent Sandbox و`builder.py`.
