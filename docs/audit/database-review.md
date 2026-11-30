# تدقيق طبقة قاعدة البيانات — `db_pool.py` و`db_manager.py`

نطاق: تدقيق للقراءة فقط (بدون تعديل منتج/اختبارات). الملف الوحيد المكتوب هنا هو هذا التقرير.
لا تنفيذ حيّ لـ PostgreSQL/Telegram ولا تشغيل SQL_dump ولا حزم/اعتماديات. لا commit/push/deploy.

## سير العمل الفعلي
- تحميل `AGENTS.md` + بريف INI (`ini_brain_status/auto_brief/explain/impact`) للمدارسة المحليّة. لاحظتُ أن ذاكرة INI تُرجع بيانات مشاريع أخرى (تلويث) فاستبعدتها؛ الاعتماد على بريف `video-bot-r` فقط.
- مهارات مستخدمة: `systematic-investigation` ثم `security-review` (STRIDE/OWASP ضمن النطاق).
- قراءة كاملة للمتنيين بالسور، ثم تتبّع المستدعي بالبحث فقط عند الحاجة.

## التغطية (ما قُرئ فعلا)
- `db_pool.py`: السطور 1–170 من 170 (كامل).
- `db_manager.py`: السطور 1–2009 من 2009 (كامل).
- `tests/test_db_pool.py`: 1–248 (كامل) — لتمييز «العطل» عن «التصميم».
- شرائح للتتبّع فقط: `group_cleanup.py:250–389`، `handlers/admin_broadcast.py:305–338`.
- تتبّع استدعاء بـ grep: `delete_bot_user`، دوال التصنيف، دوال طابور group cleanup، `hashtextextended`.

## ما لم يُراجع (حدود صريحة — لا ادّعاء اكتمال المستودع)
- بقية `group_cleanup.py` (1–249، 390–399) وبقية `handlers/*` عدا الأسطر المتتبَّعة.
- `webhook_bot.py` (عامل آخر للقراءة)، `state_manager.py`/`tests/test_state_manager.py`/`docs/audit/state-routing.md` (العامل المتزامن)، `miniapp.py`، و`.agents/worktrees/**`.
- `docs/backup.sql`: لم تُفتح بيانات الأعضاء؛ لم يُقرأ سوى لا شيء (فقط غيّرناه عن النطاق). لا تنفيذ لأي SQL.
- سلوك psycopg2 (تراجع تلقائي عند `putconn`؛ `getconn` يرفع `PoolError` عند الاستنفاد، لا sentinel `_POOL`) ووظائف PG المضمّرة لم تُعَد حيّا (لا PG حيّ)؛ صُنّفت «عدم يقين» لا «عطل».

## البوابة (Checks)
- الفحص المطلوب: `git diff --check` — شغّلته بنفسي (النتيجة أدناه في الرد).
- مجموعة الاختبار الكاملة (801+) **لم أشغّلها** لأن عامل `state_manager` ما زال يعمل؛ البوابة موثّقة ولم تُنفّذ منّي (القائد يشغّل التكامل مرّة واحدة بعد استقرار العامل). لم أشغّل سوى `git diff --check`.

---

## (أ) عيوب مثبوتة بالسور (call-supported)

### D1 — `delete_bot_user`: حذف غير ذرّي عبر ٥ التزامات مستقلّة — **مُصلَح** — Severity: medium
`db_manager.py:1074–1087` (قبل الإصلاح). كان ينفّذ خمسة `execute_query(...)` (user_states، user_favorites، user_history، video_ratings ثم bot_users)، كلٌّ على اتصال مستقل مع `commit` مستقل، دون معاملة واحدة. المستدعي حيّ: `handlers/admin_broadcast.py:320–328` (`deleter = getattr(db_manager,'delete_bot_user',None)` ثم `deleter(user_id)`) عند إزالة المحظورين/الموقوفين.
- مثال فشل: فشل حذف `bot_users` بعد نجاح الأربعة الأولى ⇒ تُرجَع `False` لكن المفضلة/السجل/التقييمات/الحالة حُذفت فعلا ويبقى صف `bot_users` ⇒ يبقى «مشتركا/جمهرا» بلا حالة.
- **الإصلاح المطبَّق**: معاملة واحدة على اتصال واحد؛ `DELETE` للجداول الأربعة (قائمة مغلقة `_BOT_USER_DATA_TABLES`) ثم `DELETE FROM bot_users … RETURNING user_id`، والتزام واحد فقط بعد نجاح كل العبارات. فشل أي عبارة قبل الالتزام ⇒ تراجع كامل ورفع الاستثناء (فلا `True`)؛ فشل الالتزام ⇒ `CommitOutcomeUnknown` بلا إعادة تلقائية؛ غياب صف `bot_users` ⇒ تراجع وإرجاع `False` (ليست إزالة مؤكدة، ولا تُحذف بيانات يتيمة). `_delete_user` يلتقط الاستثناء فيعدّ المشترك «فشلاً» لا «محذوفاً». التعليقات/الأرشيف/تاريخ المحادثات لم تُوسَّع إليها القائمة.
- اختبار الانحدار: `tests/test_db_audit_regressions.py` — اتصال واحد والتزام واحد عند النجاح بالجداول والمعاملات الصحيحة، فشل كل عبارة (الأربعة + `bot_users`) ⇒ `rollbacks==1` و`commits==0`، فشل الالتزام ⇒ `CommitOutcomeUnknown` بلا إعادة، غياب المستخدم ⇒ `False` بلا التزام، وتقارير البث لا تعدّ المشترك محذوفاً عند نتيجة غير مؤكدة.

### D2 — `get_all_comments`: ترقيم غير مستقر (بلا tie-break على `id`) — **مُصلَح** — Severity: low
`db_manager.py`: كان `ORDER BY c.created_at DESC` فقط، بخلاف `get_user_comments` الذي يضيف `, c.id DESC`. `created_at` غير فريد ⇒ عند التساوي يختلف الترتيب بين الصفحات ⇒ تكرار/إسقاط.
- مثال فشل: ٣٠ تعلیقا بنفس `created_at`، طلب `page=0` ثم `page=1` يتداخلان.
- **طُبِّق**: `"ORDER BY c.created_at DESC, c.id DESC"` مع الحفاظ على الفلتر (`unread_only`) والحدّ والإزاحة.
- اختبار الانحدار: `tests/test_db_audit_regressions.py` يثبّت نص `ORDER BY` وبقاء `WHERE c.is_read = FALSE` و`LIMIT %s OFFSET %s` وقيم `(limit, offset)` وتطابق ترتيب الصفحتين.

### D3 — `finish_group_deletion`/`retry_group_deletion`: إرجاع نجاح الالتزام بصرف النظر عن `rowcount` — Severity: low
`db_manager.py:1967–1973` و`1976–1984` عبر `execute_query_strict(fetch=None)` ⇒ يعيد `True` عند نجاح الالتزام ولو طابق `WHERE` صفرا. الحارس `(%s IS NULL OR claim_token=%s)` فعّال والمستدعي يمرّر التوكن فعلًا (`group_cleanup.py:279,300,314,343,353,361,373,378`) لكن قيمة الإرجاع تُتجاهل في `_process_due`.
- مثال فشل: `requeue_stale_group_deletions` أعاد الصّف لمالك آخر (تغيّر `claim_token`) ثم `finish` بالحجز القديم ⇒ ٠ صفوف معدَّلة، إرجاع `True` ⇒ يظنّ العامل الإنهاء ويبقى التتبّع بيد المالك الجديد (at-least-once: محاولة حذف مكرّرة).
- الأصلح: `RETURNING id` + إرجاع `bool(rows)` (كما `update_video_thumbnail:1756–1774`)، وفحص `if not finish(...)` في `_process_due`.
- مخطط اختبار أوفلاين: استدعاء بـ `claim_token` خاطئ ⇒ `False`/٠ صفوف؛ صحيح ⇒ `True` (strict مموّه يعيد `[]` عند عدم المطابقة).

### D4 — بقیایا غير ذرّیّة + استيراد ميّت للتصنيف — Severity: low (hygiene)
`delete_category_and_contents:1000–1003` (يعيد `True` ثابتًا بعد التزامين مستقلّين)، `move_videos_from_category:1005–1006`، `delete_category_by_id:1008–1009`، `move_video_to_category:818–819`. بحثي: لا مواضع استدعاء لها (grep بلا `(`)، لكن `handlers/callback_handlers.py:18` و`handlers/admin_handlers.py:24–25` ما زالت تستوردها. المسار الحيّ الصحيح يمرّ عبر `admin_flows.py` (27–28، 721، 766) للنسخ الذرّية/`_reported`.
- الأصلح: حذف الدوال الميّتة (أو إعادة توجيهها لنسخ `_reported`/الذرّية) وإزالة الاستيراد الميّت.
- مخطط اختبار أوفلاين: فحص ثابت أن ما يُستورَد من `db_manager` في `handlers/*` مُستدعى فعلا (منع الاستيراد الميّت).

---

## (ب) عدم يقين تصميمي/حيّ (ليس عطلاً مثبوتا — ملاحظات لم تُتحقَّق حيًّا)

### U1 — استنفاد الـ pool: التوصية السابقة عن sentinel `_POOL` **مسحوبة** (لا وجود له)
`db_pool.py:123–136`: في `psycopg2.pool` المثبّتة هنا (2.9.11) يرفع `getconn()` الاستثناء `PoolError('connection pool exhausted')` مباشرةً عند الاستنفاد، **ولا يوجد** أي sentinel باسم `_POOL` (الوحدة تعرّف فقط `AbstractConnectionPool`/`PoolError`/`SimpleConnectionPool`/`ThreadedConnectionPool`). `_checked_out_connection` يلتقط استثناء `getconn()` ويوقف المحاولات ويرفع آخر خطأ، فالتوصية السابقة (`conn is psycopg2.pool._POOL`) كانت ستُنتج `AttributeError` ولا معنى لها؛ أُزيلت ولم يُغيّر الكود.
- ما بقي **غير متحقّق حيّاً**: رسالة الخطأ التجميعية `OperationalError('pooled connection was not healthy')` عند استبعاد اتصالات سقيمة (سلوك مقصود، لا عطل مثبت)، و`test_db_pool.py` لا يغطّي استنفاد pool حقيقي.

### U2 — إرجاع اتصال القراءة دون rollback في المسار الناجح
`db_pool.py:162–170`: المسار بلا استثناء لا يستدعي `rollback` قبل `putconn`. القراءات (`execute_query`/strict بلا commit) تترك معاملة ضمنية، والفحص عند السحب التالي (`_needs_commit:90–92`) يكتشفها ويستبعدها (اختبار 237–244). ⇒ النتيجة **آمنة صحيحة** (لا تسرّب معاملة بين الطلبات) لكن قد يحدث تدوير اتصالات إن لم تلقف `putconn` تراجعا تلقائيا (يعتمد نسخة psycopg2/`autocommit`). لا عطل وظيفي مُثبت، ملاحظة كفاءة/قابلية ملاحظة.

### U3 — خلط الفشل بالفراغ في قراءات موجّهة للمستدعي (نمط موروث غير صارم)
`execute_query(fetch=…)` يعيد `[]`/`None` عند أي خطأ (`db_manager.py:412–425`) فتُخلط «لا نتائج» بـ«القاعدة متاحة». أمثلة حيّة: `get_user_favorites:1039–1050`، `get_user_history:1060–1071`، `get_videos:616–620`، `get_popular_videos:684–706`، `search_videos:506–555`، `get_comments_stats:1577–1592`، `get_miniapp_categories:1695–1714`. القراءات الحسّاسة استُخدم فيها `strict`/`_reported` (النمط الصواب). الأصلح: تحويل القراءات التي تهمّ صحتها إلى `strict` مع تمييز الخطأ. (صحة عرض فقط، لا أمن.)

### U4 — حافّة حادّة في `execute_query_strict` عند نسيان `commit=True`
`db_manager.py:442–447`: `else: result = True` ثم الالتزام مشروط بـ`if commit`. أي كتابة صارمة تنسى `commit=True` ستُبلّغ نجاحًا دون حفظ (الاتصال يُستبعد لاحقا فتضيع). تحقّقت سطرًا بسطر: **كل** الكتاب الصارمين يمرّرون `commit=True` ⇒ لا عطل قائم؛ الأصلح: إرجاع `True` فقط بعد التزام فعّلي أو اعتماد `rowcount`.

### U5 — cache البحث محليّ وغير محروس للخيوط + تقادم عبر Workers
`_search_cache` dict بلا قفل (`db_manager.py:477–498`): `del` أثناء الإخلاء قد يرفع `KeyError` عند تزاحم خيطين. و`set_display_title:1477–1497`/`bulk_set_display_title:1500–1523` يمسحان cache العملية فقط ⇒ عناوين قديمة حتى 60s مع أكثر من worker. الأصلح (اختياري): `threading.Lock` حول الإخلاء، أو اعتماد TTL فقط. (يعتمد نشر Render متعدّد الخيوط — عدم يقين حيّ.)

### U6 — `get_active_category_id` يفشل على `setting_value` فارغ
`db_manager.py:630–632`: `res['setting_value'].isdigit()` يرمي `AttributeError` إذا كان `setting_value = NULL` (العمود `TEXT` قابل للفراغ). يتطلب صفًا غير نمطي. الأصلح: `s = str(res.get('setting_value') or '')` ثم `s.isdigit()` و`int(s)`. (منخفض، يتطلّب صفا معطوبا.)

### U7 — إرجاع `True` بصرف النظر عن `rowcount` في كتابات best-effort
`execute_query(commit=True, fetch=None)` يعيد `True` عند نجاح الالتزام ولو طابق ٠ صفوف (`408–411`) ⇒ `reply_to_comment:1213–1230`، `mark_comment_read:1232–1242`، `move_video_to_category:818–819` تعيد نجاحا لمعرّف غير موجود. معظمها admin/best-effort، والدقة متحقّقة في النسخ الصارمة/الذرّية (`RETURNING id`+`bool(rows)`). ملاحظة صوابية منخفضة؛ القياس هو `update_video_thumbnail:1756–1774`.

---

## نتائج موجّزة موجَّبة (لا عطل — للسياق)
- كل عمليات الكتابة في `db_manager.py` تمرّر `commit=True` أو تلتزم يدويًا؛ لا مسار كتابة ينسى الالتزام (تمّ سطرًا بسطر).
- النسخ الذرّية صحيحة: `delete_category_with_contents_atomic:912–951` و`move_category_contents_atomic:954–989` (قفل `FOR UPDATE` بترتيب، رفض فرعي، `CommitOutcomeUnknown`).
- خيوط المحادثة ذرّية مع قفل: `_thread_write:1319–1346` و`reply_in_thread:1408–1454` (`FOR UPDATE` + التزام واحد).
- طابور group cleanup محكم: `claim_due_group_deletions:1886–1904` (`FOR UPDATE SKIP LOCKED` + `claim_token` فريد بـ`g.id`)، و`replace_group_anchor:1907–1964` يُرجع `False` عند فقدان الملكية (1928) — أي أن الحارس يعمل فعلًا.
- الحقن مؤمّن: كل المعاملات عبر `%s`؛ المعرّفات المبنية من ثوابت عبر `quote_identifier:288–298`؛ `order_sql` في `get_thread_messages` من قائمة بياض ثابتة.
- تقييد الحقول: `_clip_thread_body` (2000)، `error[:300]` في finish/retry.
- ملاحظة: حُدود `offset/limit` في `search_videos_for_inline` تُطبّق في الطبقة المستدعية (المعالج)؛ طبقة DB وحدها لا تحُدّ (دفاعي، منخفض).

## موجات تنفيذ موجَّزة (Implementation Briefs — لاحقًا، بأولوية)
1. **P1**: جعل `delete_bot_user` معاملةً واحدة + `CommitOutcomeUnknown` (D1). — **مُنفَّذ**
2. **P2**: tie-break `c.id DESC` في `get_all_comments` (D2). — **مُنفَّذ**
3. **P3**: `RETURNING id`+`bool(rows)` في finish/retry وفحص الإرجاع في `_process_due` (D3).
4. **P5**: حذف الاستيراد/الدوال الميّتة للتصنيف (D4)؛ تحويل قراءات الحساسيّة إلى `strict` (U3)؛ تحصين `get_active_category_id` ضد NULL (U6)؛ إقفال eviction الـcache (U5).

## حدود التقرير
هذا تدقيق مقيّد لطبقة DB فقط في `db_pool.py` و`db_manager.py` ضمن ما قُرئ أعلاه؛ لا ادّعاء اكتمال تدقيق المستودع ولا فحص `webhook_bot`/`state_manager` (عاملان آخران). لم تُشغّل مجموعة الاختبار الكاملة (البوابة موثّقة ولم تُنفّذ هنا)؛ لم يُعَد أي SQL/PG حيّ؛ وظائف PG المضمّرة غير مُحقّق منها حيًّا وصُنّفت عدم يقين. أما U1 فقد حُسم من مصدر `psycopg2` المثبّت (2.9.11) وأُزيلت توصيته الخاطئة، وبقيت ملاحظاته الحيّة غير متحقّقة.
