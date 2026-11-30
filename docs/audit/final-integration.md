# دمج نهائي: بوابات الجهوزية والحالة والاشتراك + تنظيف اتصالات الإدارة

- **الحالة:** تعديلات كود جاهزة للمراجعة. **لم يُشغَّل أي اختبار ولا فحص نحوي ولا بوابة**؛
  التنفيذ الوحيد المخوَّل للـ lead بعد كل التعديلات: `python -m unittest discover -s tests`
  ثم `git diff --check`. لا اتصال حيّ بـ PostgreSQL/Telegram/Render، ولا استعادة/نشر/تثبيت.
- **الملكية:** عُدِّلت ملفات هذه الجولة فقط: `webhook_bot.py`, `gunicorn_config.py`,
  `state_manager.py`, `db_manager.py`, `miniapp.py`, `handlers/admin_flows.py` (سطر
  استيراد + سطر نداء واحد في `flow_conflict`)، و`handlers/thumbnails.py` و
  `handlers/admin_broadcast.py` (استيراد `read_state_row_strict` + استخدامه في حارس
  البدء وحده)، وملف اختبارات جديد `tests/test_final_integration_audit.py`، ومحاذاة
  اختبارات قائمة (§7)، وهذا التقرير. بقيت تعديلات العمال الآخرين غير المراجَعة كما هي.
- **لا ادّعاء اكتمال:** هذا التقرير يصف ما كُتب، والتحقق النهائي مسؤولية الـ lead.

## 1) بوابة جهوزية الـ webhook (`webhook_bot.py`)

`POST /bot<TOKEN>` كان يرد `{"ok": true}` ويُسقط التحديث بلا تنفيذ حين لم يكمل العامل
`init_bot` (لم تُسجَّل معالجات). الآن **أول** ما يدخل المسار (قبل فحص
`X-Telegram-Bot-Api-Secret-Token` وقبل `request.content_type`/الجسم):

- `app.config["READY_STATE"] != "ready"` => `503 {"status": "not_ready", "state": ...}`
  بلا قراءة حالة وبلا أي استدعاء تيليجرام (المسار يعود قبل `process_update`).
- حالة `ready` => السلوك السابق حرفياً: 400 للجسم/النوع التالف، 403 للسر الخاطئ،
  `HTTPException` يُعاد كما هو، و200 عند المعالجة.
- `_ready_state()` مُستخرَج كمرجع واحد (الافتراضي عند غياب العلم `initializing`).
- المسارات العامة بقيت كما هي: `/` و`/health` و`/live` ترد 200 دائماً، و`/ready` ترد 503
  مع `state` حتى تكتمل التهيئة. مسارات `/admin/*` و`/app/*` **لم** تُقيَّد بالجهوزية
  (إبقاء عقدها القائم؛ التقييد مطلوب لمسار تحديثات تيليجرام وحده).

## 2) Gunicorn: فشل التهيئة قاتل + fail-fast لعدد العمال (`gunicorn_config.py`)

- **السياسة المعتمدة: fatal abort.** `post_fork` لم يعد يبتلع الفشل بتحذير:
  - فشل استيراد `webhook_bot` => `CRITICAL` + إعادة رفع الاستثناء.
  - `init_bot()` رفع استثناءً => `CRITICAL` بنوع الاستثناء فقط (بلا رسالة خام قد تحوي
    إعداداً) + إعادة الرفع.
  - `init_bot()` أعاد `False` => `CRITICAL` مع `READY_DETAIL` + `RuntimeError`.
  - في كل الحالات: **لا** سجل «bot initialized and ready»، و**لا** `READY_STATE="ready"`.
    العامل لا يدخل حلقة الاستقبال، فيفشل الإقلاع صراحةً بدل خدمة ناقصة، ويُصلح المشغّل
    السبب ثم يعيد Gunicorn إنشاء العامل (العامل الجديد بلا حارس `_BOT_INIT_DONE` قديم).
  - لا حاجة لـ«إعادة محاولة داخل العامل نفسه» لأن الفشل قاتل لا قابل للاستمرار.
  - حارس `_BOT_INIT_DONE` في `webhook_bot` يُضبط `True` عند نجاح التهيئة فقط، فإعادة
    الاستدعاء في عملية جديدة (أو بعد فشل غير قاتل في اختبار) تنفّذ التهيئة من جديد؛
    لا حالة «ناجح وهمياً» تُورَّث.
- `WEB_CONCURRENCY`: `_parse_workers()` تُبقي **fail-fast** لكن برسالة واضحة وحدود
  صريحة: `""`/غياب => الافتراضي `min(2, cpu)`؛ غير صحيح/`0`/سالب => `ValueError`
  عند تحميل الإعداد؛ أعلى من `MAX_WORKERS = 8` => `ValueError`. لا تغيير في الافتراضي
  (عاملان كحد أقصى).

## 3) اتصالات الإدارة الخام (`webhook_bot.py`)

النطاقات الخمسة التي تفتح `psycopg2.connect` مباشرة: `admin_db_stats`، `admin_test_search`،
`admin_debug_search`، وخيطا `fix_task` (داخل `admin_fix_content_types`) و`refresh_background`
(داخل `admin_force_refresh_all_file_ids`).

- `_open_direct_db(**connect_kwargs)` نقطة فتح واحدة (بلا وسائط: `DATABASE_URL`؛ ومعها
  إعداد `urlparse` في مسار التحديث الشامل كما كان).
- `_close_direct_db(cursor, conn)` تُغلق المؤشر ثم الاتصال في `finally` لكل نطاق حتى عند
  الاستثناء أو الخروج المبكر، وتتجاهل ما أُغلق بالفعل، ولا تلتزم/تتراجع (لا commit
  تلقائي للاستعلامات القرائية). اختير هذا بدل نقل النطاقات إلى تجمع الاتصالات: التجمع
  يعيد الاتصال ولا يغلقه، وبعض الجلسات هنا طويلة/خلفية، فالتغيير كان سيغيّر دلالة الجلسة.
- أُبقيت الالتزامات الصريحة (`conn.commit()`) كما هي، وأُبقي الإغلاق المبكر بعد نجاح
  العمل (قبل إرسال التقرير) في مسارين.
- أجسام 500 في مسارات الإدارة صارت عامة: `{"status": "error", "message": "server_error"}`،
  والسجل يسجّل **نوع الاستثناء فقط** (بلا `str(e)` الذي قد يكشف مضيف/مستخدم القاعدة).
  غُطّيت مسارات الإدارة كلها ذات الأجسام الخام، ورسائل تيليجرام للأدمن صارت تعرض نوع
  الاستثناء بدل نصه في المسارين الخلفيين. (لم تُغيَّر رسائل التحقق 400/403 ولا عقد
  `/thumbnail` العام ولا مصادقة الإدارة.)

## 4) القراءة الصارمة للحالة وحارس التدفق المعلّق

- `db_manager.get_user_state_strict()`: استعلام واحد (`SELECT state, context ... fetch="one"`)
  عبر `execute_query_strict`، ففشل القاعدة **يُرفع** بدل أن يصير `None`.
- `state_manager.read_state_row_strict()`: نفس تحليل الصف (`_shape_state_row`) المستخدم في
  القارئ المتساهل؛ `None` تعني «لا صف» فقط. `read_state_row` بقيت متساهلة كما هي، وكذلك
  توجيه `StateManager._chat`/`handle_message` (لا تغيير سلوك للمستخدم العادي).
- `handlers/admin_flows.flow_conflict` (حارس «عملية أخرى قائمة») صار يقرأ بالدالة الصارمة،
  فخطأ القاعدة يُرفع ويُلتقط هناك => `known=False` => رفض fail-closed بلا كتابة حالة.
  **التعديل في `handlers/admin_flows.py` سطران فقط:** إضافة `read_state_row_strict` إلى
  استيراد `state_manager`، واستبدال `read_state_row(user_id)` بـ
  `read_state_row_strict(user_id)` داخل `flow_conflict`. باقي قراءات `admin_flows` لم تُمس.
- **حارسا البدء في `handlers/thumbnails.py` و`handlers/admin_broadcast.py`** صارا على نفس
  الوصلة الصارمة (استيراد `read_state_row_strict` + استخدامه داخل حارس البدء فقط):
  - `thumbnails._refuse_pending_flow` (زرّا الصورة الافتراضية/تحديث صورة فيديو): فشل
    القراءة => رفض بلا كتابة، ورسالة صريحة. `_gate` (استقبال الصورة/الرقم بعد البدء)
    بقي متساهلاً كما هو.
  - `admin_broadcast.prompt_broadcast` (زر البث): فشل القراءة => رفض برسالة صريحة بلا
    كتابة حالة؛ `handle_broadcast_message` (استقبال رسالة البث) بقي متساهلاً كما هو.
  - لا مساس بمنطق الإرسال ولا بالتقارير ولا بملكية الحالة؛ التغيير هو القارئ في
    حارس البدء وحده، وإلا كان خطأ القاعدة يُقرأ «لا حالة» فيُكتب فوق عملية قائمة.
- «لا حالة» و«نفس الحالة» ما زالتا تسمحان ببدء التدفق (إعادة تشغيل التدفق نفسه سلوك
  قائم)، والحالة المختلفة تُرفض برسالتها الخاصة. لا ترحيل لمخطط الحالة (المفتاح ما زال
  `user_id`)، ولا تغيير في الحراس المركزية القائمة، ولا API حالة صارم كامل: القارئ
  المتساهل `read_state_row` وقارئات الاستقبال تبقى كما هي.

## 5) Mini App: «تعذّر التحقق» ليس «غير مشترك» (`miniapp.py`)

`_subscription_ok` (سابقاً 1543–1558) كانت تُحوّل `(False, [])` — التي تعني «تعذّر التحقق»
(فشل قراءة القنوات أو فشل استدعاء تيليجرام) — إلى `subscription_required`، أي ادّعاء
عدم اشتراك. الآن:

- `(True, [])` => مسموح.
- `(False, [])` => `subscription_check_failed` 403 (قابلة لإعادة المحاولة، بلا ادّعاء قناة).
- `(False, [قنوات])` => `subscription_required` 403 كما كان.
- استثناء المساعد => `subscription_check_failed` 403 (fail closed كما كان).

لم يُغيَّر مُدقِّق `initData` ولا تنسيقه، ولا واجهة الصفحة، ومسار المفضلة لا يستشير
الاشتراك (مغطّى باختبار).

## 6) الاختبارات الجديدة (كُتبت ولم تُنفَّذ)

`tests/test_final_integration_audit.py` — بلا شبكة/قاعدة (حجب `tests/support.py`)، والبدائل
على حدود النقل فقط:

| المحور | التغطية |
|---|---|
| بوابة webhook | غير جاهز (بلا علم، `db_error`، `handlers_error`) => 503 بلا حالة وبلا بوت؛ البوابة قبل السر/الجسم (503 لا 403/400)؛ `ready` => 200 ومسار عادي؛ `HTTPException` محفوظ (400)؛ الانتقال 503 ثم 200. |
| gunicorn | نجاح => سجل ready؛ `False` => `RuntimeError` بلا سجل نجاح؛ استثناء => رفع + نوع فقط بلا رسالة؛ فشل استيراد => `ImportError`؛ `WEB_CONCURRENCY` افتراضي/صحيح/فارغ/غير صالح. |
| اتصالات الإدارة | عقد AST: خمسة نطاقات فقط، كل واحد فيه `finally` يستدعي `_close_direct_db`؛ ثم مسارات فعلية: فشل إنشاء المؤشر، وفشل استعلام في `db_stats`/`test_search`/`debug_search` تُغلق فيهما المؤشر والاتصال؛ خيطا `fix_content_types` و`force_refresh` (بخيط متزامن بديل)؛ أجسام 500 لا تحوي نص الاستثناء؛ المساعد لا يلتزم/يتراجع ولا يرفع. |
| الحالة | صارم يرفع مقابل متساهل يُرجع `None`؛ `None` فقط عند غياب الصف؛ تحليل السياق النصي/التالف؛ استدعاء `execute_query_strict` بـ`fetch="one"`؛ الحارس مربوط بالدالة الحقيقية؛ فشل القراءة => رفض بلا كتابة؛ «لا حالة» و«نفس الحالة» => بدء طبيعي؛ حالة أخرى => رسالة التعارض. |
| MiniApp | الدالة مباشرة للحالات الأربع؛ المسار الفعلي: فشل قراءة القنوات وفشل عضوية تيليجرام => 403 `subscription_check_failed` بلا أي إرسال وبلا عدّادات؛ غير مشترك مؤكد => `subscription_required`؛ المفضلة تعمل بلا أي استشارة اشتراك. |

أُضيف إلى `tests/test_admin_audit_regressions.py` (`FlowOverwriteGuardTest`) اختبارا رفض
إضافيان لحارسَي البدء الجديدين: فشل قراءة الحالة (`boom`) في `thumbnails.begin` و
`admin_broadcast.prompt_broadcast` => رفض برسالة صريحة **بلا أي كتابة حالة**. الاختباران
يستبدلان `read_state_row_strict` (الوصلة الحقيقية) لا القديمة، والاختبارات القائمة كما هي
مع بديلها الصارم (`setUp`).

## 7) محاذاة الاختبارات القائمة مع الحراس الصارمة (بدون إضعاف)

السلوك تغيّر عمداً، فحُدِّثت مواضع الاختبار التي كانت تعتمد السلوك القديم — **بلا إضعاف
توقّعات ولا حذف حالات صالحة**، وبالاستبدال على الوصلة الحقيقية الجديدة:

1. **حارس التدفق صار صارماً:** المواضع التي كانت تضع بديلاً على `admin_flows.read_state_row`
   ثم تبدأ تدفقاً صار عليها أن تضع البديل نفسه على `admin_flows.read_state_row_strict`
   (تُستعاد بالتنظيف القائم نفسه):
   - `tests/test_admin_audit_regressions.py` (`FlowOverwriteGuardTest`: بديل الحارس في
     `setUp`، و`test_unreadable_state_fails_closed` صار يستبدل القارئ الصارم بـ`boom`
     بدل القارئ القديم، وكذلك بديلا `thumbnails` و`admin_broadcast` في اختبارَي الرفض).
   - `tests/test_admin_db_truth.py` (`StateCompletionTest`: بديل `None` + استعادة في
     `_restore`)، و`tests/test_admin_dispatch.py` (`RealDispatchTestCase`،
     `StateTruthfulnessTest`، `CallbackWiringTest` عبر `_assign_flow_state`، وبديل
     `thumbnail_flows.read_state_row_strict` في اختبار زرّي الصور المصغّرة)،
     و`tests/test_admin_panel.py` (`BroadcastTestCase` و`AdminFlowsTest`)،
     و`tests/test_admin_panel_flows.py` (`FlowTestCase.install_state_readers`).
   - لم يُستبدل الحارس بـ`bypass` ولا حُذف فحص: كل اختبار ما زال يؤكد الرفض بلا كتابة
     (أو السماح عند غياب التعارض) كما كان.
2. **بوابة الـ webhook:** `READY_STATE = "ready"` يُضبط في `setUp` لـ`WebhookRouteTest`
   و`SecretFallbackTest` وحدهما (لا في `WebhookTestBase`)، فاختبار `/ready` = 503 أثناء
   التهيئة واختبارات مسارات الإدارة بقيت كما هي بلا إخفاء.

حارسا `handlers/thumbnails.py` و`handlers/admin_broadcast.py` نُقلا إلى القارئ الصارم في
حارس البدء فقط (انظر البند 4)؛ الاستقبال بعد البدء بقي متساهلاً وتستبدله الاختبارات
بالاسم القديم كما كانت.

## 8) ما لم يُتحقق منه (حدود صريحة)

- لم يُشغَّل أي اختبار جديد أو قديم، ولا `git diff --check`، ولا compile/import تجريبي.
- لم يُختبر Gunicorn حياً (لا `post_fork` حقيقي، ولا سلوك arbiter عند فشل الإقلاع).
- لا اتصال حيّ بـ PostgreSQL أو Telegram؛ لا تحقق من سلوك 429/الويبهوك على Render.
- سلامة `docs/backup.sql` ونسخ القاعدة خارج النطاق تماماً.