# رادار الذكاء الاصطناعي (ai_radar)

جزء من ملحق التعلّم المستمر، ومبني فوق قاعدة التعلّم الذاتي (`docs/SELF_LEARNING.md`). هو مصدر الملحق اليومي.

## المصدر

- الموقع الوحيد: `export.arxiv.org`، واجهة `/api/query` بس.
- روابط `arxiv.org/abs` للاستشهاد بس، والرادار ما بيفتحها أبداً.
- قائمة المواقع المسموحة لباقي عثمان (`webtool.py`) ما تغيّرت.

## الأمان

- GET و https بس، على المنفذ الافتراضي.
- بدون مفاتيح، وبدون كوكيز: كل طلب بعميل جديد.
- مهلة 20 ثانية، وحد 2MB للرد.
- أي تحويل (3xx) بينرفض، حتى لو لنفس الموقع.
- XML فيه DOCTYPE أو ENTITY بينرفض قبل التحليل، وdefusedxml بينستعمل إذا منزّل.
- طلب واحد باليوم بالكتير، و3 ثواني بين أي طلبين. العدّاد على القرص، فإعادة التشغيل ما بتتخطّاه.

## التقييم

- المطابقة بحدود الكلمات (`\b`)، فـ rag جوا average ما بتنحسب.
- كل كلمة بتنعدّ مرة وحدة، وبتتضاعف إذا بالعنوان.
- مواضيعنا وزنها 3: calibration، abstention، uncertainty، brier، forecasting، agents، tool use، memory.
- الباقي وزنه 1: rag، cot، moe، vector، reasoning، hallucination، evaluation، planning.
- النافذة: آخر دفعة نشر من arXiv، حسب موعد الإغلاق الساعة 14:00 بتوقيت نيويورك من الاثنين للجمعة.
- دفعة الجمعة بتغطّي نهاية الأسبوع، فالسبت والأحد ما بيطلعوا فاضيين.
- التكرار بينشال حسب رقم arXiv بدون النسخة، وأعلى نسخة بتربح.

## المعرفة والمعايرة

- كل بحث بالدفعة بتنحفظ بياناته JSON بـ `<data>/radar/papers/<id>.json`، و`<data>` هو مجلد بيانات عثمان الحقيقي.
- أعلى 3 باليوم بينحفظوا كمان كمصدر بالمكتبة، `source_kind="preprint"`.
- مصادر الرادار بالمكتبة بالكتير 12، والأقدم بينشال، عشان المكتبة (حدها 40) ما تتعبّى.
- الجواب من preprint ثقته القصوى 0.70، وبيبلّش بـ «حسب بحث أولي لسا ما انراجع» مع الرابط.
- نفس الإشي بالتحليل: النقطة من preprint بتنكتب جنبها نفس العبارة والرابط.
- المعايرة (0.55 / 0.95) ما تغيّرت.

## التعلّم

- أعلى 3 أبحاث باليوم بس، بطلب واحد للنموذج لكلهم.
- لكل بحث ملخّص عربي قصير: الفكرة، ليش بتهمّنا، وشو ممكن نختبر.
- كل بحث بيصير مهارة `radar-<id>`، حالتها LEARNED، ومربوطة بالبحث بـ `arxiv:<id>`.
- ما بتنستعمل بأي جواب قبل ما تصير TESTED من البنك الخارجي.
- إذا البحث بيتعارض مع مهارة TESTED، بتنعمل فجوة `learning_gap` من مصدر `radar`، وما بتنعمل مهارة ولا بيتغيّر إشي.
- المراجعة المتباعدة: بعد 3 أيام، وبعد أسبوع، وبعد شهر. بتطلع بالموجز اليومي.

## تيليغرام

- `/radar`: أعلى 5 من آخر دفعة، بالنقاط والرابط. قراءة بس: ما في طلب لـ arXiv ولا للنموذج.
- زر «📡 رادار الذكاء الاصطناعي» بلوحة 🧰 الأدوات.
- موجز يومي واحد، مش رسالة لكل بحث.
- `/learning off` بيوقف الرادار كمان، لأنه بيقرأ نفس المفتاح.

## التشغيل

- مهمة مجدولة على عامل المهام، رقمها `radar-daily`، نوعها `radar`.
- عثمان بيعملها لحاله أول ما يشتغل، ورقمها ثابت عشان الجهازين ما يعملوا نسختين.
- كل يوم الساعة 03:30 بتوقيت القدس، بعد نشر arXiv (حوالي 01:00 UTC).
- نوع `radar` للنظام بس: لا أنت ولا Claude بتقدروا تعملوا مهمة منه.
- إذا لغيتها بـ `/task_cancel radar-daily` بتضل ملغاة.
- النموذج الروتيني بس (Groq الحالي)، وضمن حد التعلّم الذاتي اليومي (20 طلب).
- إذا التعلّم طافي، أو الرادار اشتغل اليوم، المهمة بتخلص بدون أي رسالة.

## الاختبارات

`tests/test_ai_radar.py`، بدون شبكة: ملف ثابت `tests/fixtures/arxiv_batch.xml` و`httpx.MockTransport`.

## الرجوع للإصدار السابق

- اعمل revert لهالدمج.
- `radar.sqlite3` ومجلد `<data>/radar` ممكن تمسحهم بدون ما يتأثّر إشي تاني.
- مهارات `radar-*` ملفات عادية بمخزن المهارات، ومصادرها بالمكتبة بتنشال من 📚 مصادري.

## arXiv lookup by id (`/verify`, `/addarxiv`)

`arxiv_lookup.py` checks a citation by its arXiv id, on the same single site and with the same safety as the radar.
It reads, it never calls a model, and it has its own budget: 20 requests a day, up to 10 ids each, apart from the
radar's one request.

* `/verify 1706.04599 | On Calibration of Modern Neural Networks | 2017` (several with `;`): for each id,
  `✅ متحقق`, `✅ موجود` (no title given), `⚠️ مش مطابق` (the id belongs to another paper or another year; the real
  title is shown), `❌ مش موجود على arXiv` or `❌ مش رقم arXiv`.
* `/addarxiv 1706.04599 2305.14975`: the same check, then each found or verified paper is added to the library as
  `source_kind="preprint"` (capped at 0.70), `added_by="lookup"`. A mismatch is never added; a paper already there is
  not added twice; the radar's rotation never removes these. The library limit (40 sources) still applies.
* Owner commands only. Nothing is looked up or added on its own.
