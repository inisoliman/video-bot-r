# جرد الكود الميت/القديم — مراجعة ساكنة وتنفيذ مقيَّد

- **تحديث التنفيذ (2026-11-29):** حُذف فقط ما ثبتت إحالته صفرًا في المستودع المتعقَّب الحالي: الاستيرادات `group_handlers.telebot/types`، `callback_handlers.InlineKeyboardButton/States`، `helpers.html_escape/quote`، `thumbnails.db_manager` (بقيت الأسماء المستوردة المستخدَمة)، و`update_metadata.telebot`؛ وكذلك الدوال الخاصّة `helpers._int_id`، `comment_handlers._reply_markup`، `admin_flows._cancel`. تحقّق أخير من قائمة إعادة التصدير الديناميكي في `handlers/admin_handlers.py:51-59` أكّد أن `_cancel` غير مذكورة فيها. لم تُحذف مسارات مملوكة أو رموز غير مؤكدة، ولم يُنظَّف المشروع كلّه.
- **المؤجَّل/غير المؤكَّد:** بقية بنود الجرد أدناه (بما فيها `history_cleaner.py` و`scripts/heal_archive.py` ومسارات CLI/legacy/scratch/stream_utils) لم تُنفَّذ في هذا النطاق؛ تُعامل كمرشَّحات أو قرارات منفصلة لا ككود ميت مؤكد.
- **نتائج التحقّق بعد الحذف:** نجح `compileall` للنطاق بلا مخرجات، ونجح `git diff --check` مع تحذيرات CRLF السابقة في `README.md` و`handlers/user_handlers.py` و`webhook_bot.py`. نجحت `test_group_menu_buttons.py` (8)، `test_command_menu.py` (14)، `test_comment_handlers.py` (21)، و`test_telegram_phase8.py` (60). فشل `test_admin_panel_flows.py` في اختبار واحد غير مرتبط بالحذف (`test_move_requires_existing_ids_and_target`: خطأ `OperationalError` أثناء قراءة قاعدة البيانات بدل رسالة الاختبار). فشل全套suite بـ 806 اختبارًا مع 3 failures و4 errors في `test_group_cleanup.py`/`test_schema_migration.py` بسبب واجهات anchors غير متزامنة في الملفات المملوكة/المتغيّرة أثناء التنفيذ؛ لم تُعدَّل تلك الملفات هنا.
- الطريِقة: تحليل ساكن بـ `ast.parse` على المنتَج فقط + بحث نصّي (`git ls-files` + `Select-String`). لا استيراد/تنفيذ لوحدات المستودع، لا مسّ لـ PostgreSQL/Telegram/Render، لا تثبيتات، لا نشر git.
- النطاق: وحدات Python المنتجة المتعقَّبة في git وإعدادات البناء/التشغيل. مُستثناة من مرشَّحات الحذف (وهي مستهلِكة لا مرشَّحات): `.agents/worktrees/**`، `tests/**`، `.brain/**`، `__pycache__/**`.
- الحالة: جرد فقط. لم أحذف/أعدّل أي كود؛ كل تنفيذ قرار مستقل يفصله القائد بعد تحقّقه.

## لقطة العمل والملفات المملوكة (تحفّظ إلزامي)
- التنفيذ المتزامن يملك ولا أعدّل: `group_cleanup.py`، `db_manager.py`، `handlers/user_handlers.py`، `webhook_bot.py`، `handlers/admin_handlers.py`، ومختبرات/توثيق التنظيف. وهي وسائر الملفات الوُسوم `مملوك` أدناه خارج أي نطاق حذف أقترحه.
- وسوم `git status` عند بدء الجرد: README.md، db_manager.py، group_cleanup.py، handlers/admin_handlers.py، handlers/group_settings.py، handlers/inline_handlers.py، state_manager.py، webhook_bot.py + 5 مختبرات؛ وأصبح `handlers/user_handlers.py` متغيّرًا أثناء الجرد.
- إثبات حيّ لتحرّك الأرض: في لقطة الاستيراد الأولى كان `webhook_bot.py:131` يستورد `set_anchor_sender` و`:136` يستورد `resend_group_welcome`؛ وعند إعادة الفحص بعد دقائق اختفى الاسمان من `webhook_bot.py` (صفر إحالة الآن). أي استنتاج داخل ملف مملوك هو لقطة زمنيّة لا حقيقة ثابتة.
- لا أعتمد نتائج `docs/audit/database-review.md` السابقة: تنبّؤ «معيار `_POOL` الوهميّ لـ psycopg2» لا يطابق الكود الفعلي (`db_pool.py:18` هو `_connection_pool`، و`:46-51` يستخدم `psycopg2.pool.ThreadedConnectionPool`)، وتقييم دوال النصّ في تلك المِسوَّدة يحتاج تحقّقًا حيًّا خارج نطاق هذه المِسوَّدة.

## الصنف (أ) — استيراد غير مستخدَم مُثبَت: حذف جِرّاحي آمن
مِقياس الإثبات: الاسم يظهر مرّة واحدة في الملف كلّه = سطر استيراده نفسه (فحص `Select-String \b<name>\b`)، ولا إحالة صفتيّة/`mock.patch` إليه من أي ملف متعقَّب (فحص نمط `<module>\.<name>` = صفر).
- `handlers/group_handlers.py:3` `import telebot` — الملف يستخدم `bot.message_handler` فقط؛ والاسمان `telebot`/`types` لا يظهران في المتن (و`getattr` في `:30,:79` على `bot_info` لا عليهما).
- `handlers/group_handlers.py:4` `from telebot import types` — إحالة واحدة (سطرها).
- `handlers/callback_handlers.py:4` `InlineKeyboardButton` — الإحالة الوحيدة في سطر الاستيراد (تُبقى `InlineKeyboardMarkup`).
- `handlers/callback_handlers.py:35` `from state_manager import States` — صفر إحالة داخل الملف.
- `handlers/helpers.py:9` `from html import escape as html_escape` — صفر إحالة.
- `handlers/helpers.py:26` `from urllib.parse import quote` — صفر إحالة (لا `helpers.quote` في أي ملف).
- `handlers/thumbnails.py:14` `import db_manager` — مكرّر مع `:15` (`from db_manager import …`).
- `update_metadata.py:10` `import telebot` — صفر إحالة (الموديول يستعمل `utils.extract_video_metadata` فقط).
- `history_cleaner.py:11` `import json`؛ `:12` `timedelta` (تُبقى `datetime`)؛ `:13` `get_db_connection` (تُبقى `execute_query`) — صفر إحالة لكل منها. [مَسار تنظيف-مجاور: أُخرّجه من النطاقات أدناه]
- `scripts/heal_archive.py:5` `import threading` — صفر إحالة.
- `scripts/heal_archive.py:6` `update_video_thumbnail` — صفر إحالة إنتاجيّة، لكن `tests/test_telegram_phase8.py:434-439` يحقن `update_video_thumbnail=lambda …` عبر `_install` ⇒ مرجع مختبَري مصطنع. حذفه مشروط بتشغيل تلك المختبرة أولًا (نطاق منفصل 3).
- مملوك (تسجيل فقط، لا اقتراح حذف): `db_manager.py:14` `lru_cache`، `:17` `get_connection_pool`؛ `handlers/admin_handlers.py:3,:7,:8,:9,:30,:32,:62` (`telebot`, `os`, `re`, `ApiTelegramException`, ثلاثيّ `state_manager`, `admin_broadcast`, ثلاثيّ `helpers`)؛ `handlers/user_handlers.py:15` `quote`؛ `webhook_bot.py:13` `timedelta`، `:18` `telebot`.

## الصنف (أ-) — دوال خاصّة (`_`) صفر إحالة: حذف مرهون بإعادة فحص
- `handlers/helpers.py:157` `_int_id` — الإحالة الوحيدة هي تعريفها (قُرئت `:115-169`).
- `handlers/comment_handlers.py:208` `_reply_markup` — صفر إحالة؛ بديلة مبنيّة في `:224` `_thread_actions_markup` (قُرئت `:203-224`).
- `handlers/admin_flows.py:205` `_cancel` — صفر إحالة (قُرئت `:198-217`). بوّابة: ليس في قائمة إعادة التصدير الديناميكي `handlers/admin_handlers.py:51-58`، لكن ذلك الملف مملوك/متغيّر ⇒ أُعيد التحقّق منه لحظة التنفيذ حتمًا.
- مملوك (تسجيل فقط): `handlers/admin_handlers.py:133` `_set_miniapp_hourly_limit`، `:279` `_open_library_for_ip`.

## الصنف (ب) — أسطح عامّة بلا مُنادٍ داخلي: لا تُحذف (قرار قائد)
- `handlers/helpers.py:121` `removable_reply_keyboard` — صفر إحالة؛ لوح تنظيف الجروبات ⇒ مملوك للعمل الجاري، لا يُمسّ.
- `handlers/comment_handlers.py:1190` `fetch_video_title_source`؛ `:1852` `handle_title_video_id_input` (وصفها: «متوافقة للخلف» تفوّض إلى `process_title_video_id`)؛ `:1337` `parse_title_name_command` مرجوع من `tests/test_title_rename.py:268` فقط ⇒ خطّاف مختبَري، يُبقى.
- `handlers/user_handlers.py:86` `miniapp_webapp_url`، `:198` `resend_group_welcome` — صفر إحالة بعد حذف مستورِديهما من `webhook_bot.py` أثناء الجرد. مملوك.
- `history_cleaner.py:357` `stop_history_cleanup`، `:361` `manual_cleanup`، `:365` `get_cleanup_status`، `:369` `update_cleanup_settings` — عامّة صفر إحالة؛ الموديول حيّ عبر `webhook_bot.py:28`. مسار تنظيف ⇒ مملوك/مؤجَّل.
- `miniapp.py:1385` `reset_open_video_guards`، `:1391` `_open_video_guard_size` — مختبَريّة فقط (`tests/test_miniapp_open_video.py:194,:612`) ⇒ خطّافات مراقبة، تُبقى.
- `handlers/button_styles.py:90` `web_app_keyboard_button` — مختبَري فقط (`tests/test_miniapp_menu_button.py:163`) ⇒ واجهة عامّة مقصودة.
- `config.py:76` `validate_config` — صفر نادٍ؛ التحقّق الفعلي عند الإقلاع مكتوب داخل `webhook_bot.py:118-125` ⇒ واجهة مكرّرة: الإصلاح ربطها بالإقلاع أو حذفها، لا حذف صامت.
- `utils.py:185` `get_video_info` — صفر إحالة، بديلة `extract_video_metadata` في الملف نفسه (يستخدمها `handlers/user_handlers.py:32`، `update_metadata.py:13`)؛ `utils.py:89` `normalized_search_patterns` مذكورة في `docs/modernization-plan.md:69` فقط.
- قواميس حالة في-عمليّة قديمة تكرّر `state_manager`: `handlers/helpers.py:31` `admin_steps` (الإحالة الوحيدة هي تعريفها) و`db_manager.py:28-29` `admin_steps`/`user_last_search` (مملوك، الإحالة الوحيدة تعريفهما). باقي الإحالات تعليقات توثّق زوالها: `handlers/admin_flows.py:3`، `handlers/admin_handlers.py:49`، `handlers/thumbnails.py:3`. الانتباه: `handlers/helpers.py:32` `user_last_search` حيّ فعلًا (يكتبه `handlers/user_handlers.py:560,:587` ويقرأه `handlers/callback_handlers.py:291,:331,:360,:392`) ⇒ ليس ميتًا.
- مملوك — أمثلة من `db_manager.py` بلا نادٍ إنتاجي (تسجيل فقط): `:626` `get_video_by_message_id`، `:818` `move_video_to_category`، `:1232` `mark_comment_read`، `:1266` `get_video_comments_count`، `:1394` `get_thread_message_count`، `:1829` `get_default_thumbnail`، `:1213` `reply_to_comment` (توثيق فقط)، `:1500` `bulk_set_display_title` و`:1935` `replace_group_anchor` (مختبَري/عامل التنظيف).
- `state_manager.py` (مملوك، متغيّر): `:178` `get_user_state` («لقب خلفي» يكرّر `:174` `get_state`)، `:319` `is_user_waiting` و`:323` `current_state` صفر إحالة ⇒ واجهات ظلّ تُوحَّد لا تُحذف.

## الصنف (جـ) — سكربتات مستقلّة/قديمة/أدوات عامل: تُحفَظ ما لم يُثبَت بديل صراحةًا
لا أحد يستوردها (فحص استيراد شامل) لكنّها ليست كود ميت: سكربتات تشغيل بحارس `__main__` أو أدوار مرجعيّة موثَّقة.
- أدوار عامل بحارس `__main__`: `check_file_ids.py`، `db_audit.py`، `extract_channel_thumbnails.py`، `fetch_history.py`، `fix_database_file_ids.py`، `fix_videos_professional.py`، `migrate_database.py`، `reset_file_ids.py`، `update_thumbnails.py`. ملاحظة تخلّص: مسارات الأدمن في `webhook_bot.py` (مثل `:743` `/admin/fix_videos_professional`، `:1294` تحديث المصغّرات) طبّق نسق SQL مشابهًا داخلًا، وليست استيرادًا لهذه الملفات ⇒ قرينة «بديل» لا تكفي وحدها للحذف.
- `bot_manager.py` (100 سطر): حرّاس PID عبر `psutil` (`:7`)، بلا حارس `__main__` ولا مستورِد ⇒ أداة تشغيل؛ وحده مصدر استخدام `psutil` في `requirements.txt:12`.
- `legacy/bot.py` (16 سطر) و`legacy/keep_alive.py` (13 سطر): معلَّان ذاتيًا «محفوظان للمرجع» مع `print` تحذيري (`:16` و`:13`) ⇒ أرشيف متعمَّد، لا يُحذف لمجرّد عدم الاستيراد.
- `scratch/check_counts.py` (21 سطر): استعلام عدّ مباشر ⇒ قطعة عمل؛ لا يُحذف دون تأكيد العامل.
- `scripts/pg_backup.py` موثَّق في `README.md:191`؛ `scripts/pytba_probe.py` موثَّق في `docs/pytba-upgrade-audit.md:14,:92` و`docs/telegram-modernization.md:117` ⇒ أدوار مشروعة تُحفَظ.
- `stream_utils.py` (101 سطر): لا مستورِد له إطلاقًا؛ الإحالة النصّيّة الوحيدة تعليق في `config.py:44`. دواله الستّ العامّة صفر إحالة (`:39,:46,:79,:83,:90,:97` + `:72` يُنادى داخليًا من `:80`)، وروابط `/stream|/watch|/download` التي يبنيها لا يقابلها أي مسار في `webhook_bot.py` (فحص صفر) ولا في `miniapp.py` (مساراته `:1769,:1774,:1825,:1841,:1874,:1905,:1986` تحت `/app` و`/thumb` فقط). القرار لقائد النشر: قد يستورده سكربت خارجي غير متعقَّب.
- حيّة ولا تُصنَّف (مُناداة إنتاجيًا): `db_optimizer.py` عبر `webhook_bot.py:874,:911`؛ `update_metadata.py` عبر `handlers/callback_handlers.py:34`؛ `history_cleaner.py` عبر `webhook_bot.py:28`؛ `scripts/heal_archive.py` و`scripts/convert_docs_to_video.py` عبر `handlers/callback_handlers.py:632,:680`.

## الصنف (د) — كود حيّ يبدو ميتًا أو يُصلَح ولا يُحذف (قواطع أمان)
- أصناف `gunicorn_config.py`: `:78` `on_starting`، `:82` `on_reload`، `:86` `when_ready`، `:90` `worker_int`، `:94` `pre_fork`، `:98` `post_fork`، `:118` `worker_abort` — صفر نادٍ نصّي لأن gunicorn يناديها بالاسم؛ و`post_fork` يستورد `webhook_bot` (`:107`) ويستدعي `init_bot()` (`:109`) ⇒ حذفها يُسجّل صفر معالج. لا تُلمس.
- `handlers/__init__.py:7` `from . import helpers` — غير مستخدَم داخل `__init__.py` لكنّه إعادة تصدير عامّة يستهلكها `miniapp.py:1544` وعشرات المختبرات ⇒ ليس حذفًا آمنًا. و`register_all_handlers` (`:9-20`) نقطة التسجيل التي يستدعيها `webhook_bot.py:24`.
- التوجيه الديناميكي: `handlers/admin_handlers.py:59` `globals()[_name] = getattr(admin_flows, _name)` مع قائمة 22 اسما في `:51-58` ⇒ أي حذف من `handlers/admin_flows.py` يرفع `AttributeError` عند الاستيراد إن كان في القائمة؛ و`:39-48` استيرادات توافق بـ `# noqa: F401` متعمَّدة.
- المعالجات المزخرفة: كل دالة تحت `@bot.message_handler`/`@app.route`/`@state_handler` (مثال التوزيع `handlers/comment_handlers.py:1860` `dispatch_title_action`) تُنادى من الإطار لا نصّيًا ⇒ لا تُعدّ ميتة بعدّ الاستدعاءات.
- `requirements.txt:14` `python-dotenv==1.2.1` — صفر موقع استيراد (`import dotenv`/`load_dotenv`) في كل المنتَج ⇒ إمّا ربطه بالإقلاع أو إسقاطه (قرار، لا حذف تلقائي). وكذلك `requirements.txt:12` `psutil` يستهلكه فقط `bot_manager.py:7` غير الموصول.
- `config.py:45` `PUBLIC_STREAM_PAGE_URL` يقرؤه فقط `stream_utils.py:73` غير المستخدَم ⇒ سطح إعداد معطَّل (يُصحَّح مع قرار `stream_utils`).
- تكرار واجهات (يُوحَّد، لا يُحذف): تحليل `ADMIN_IDS` ثلاث مرّات — `config.py:35-36`، `webhook_bot.py:121`، `handlers/helpers.py:38-47`؛ وواجهة حالة الظلّ في `state_manager` المذكورة في الصنف (ب).

## نطاقات تنظيف مقترحة متقاطعة (لا تداخل مع المملوك)
1. استيرادات يتيمة (ملفات غير مملوكة، غير معدَّلة حاليًا): `handlers/group_handlers.py` (`3-4`)، `handlers/callback_handlers.py` (`4` جزئيًا، `35`)، `handlers/helpers.py` (`9`، `26`)، `handlers/thumbnails.py` (`14`)، `update_metadata.py` (`10`).
2. دوال خاصّة صفر إحالة: `handlers/comment_handlers.py` (`208-217`)، `handlers/admin_flows.py` (`205-210`)؛ و`_int_id` في `handlers/helpers.py:157-162` يُنفَّذ في نطاق 1 (تفاديًا للتداخل على الملف).
3. معزول لاحتياجه مختبَرًا: `scripts/heal_archive.py` (`5`، و`6` جزئيًا) — يتطلّب `python -m unittest tests.test_telegram_phase8 -v` قبل الحذف وبعده.
- مُستثناة من كل النطاقات (مملوكة/مسارات تنظيف): `db_manager.py`، `group_cleanup.py`، `handlers/user_handlers.py`، `webhook_bot.py`، `handlers/admin_handlers.py`، `state_manager.py`، `handlers/group_settings.py`، `handlers/inline_handlers.py`، `README.md`، `tests/**`، إضافةً إلى `history_cleaner.py` و`handlers/helpers.py:121` (مسارات تنظيف يملكها العمل الجاري).
- الفحص الإلزامي لكل نطاق: `git diff --check` (خرج صفر/تحذيرات CRLF فقط)، ثم التشغيل المركز خارج الإنترنت للمختبرات الملامِسة للملف: نطاق 1 → `tests/test_group_menu_buttons.py`, `tests/test_command_menu.py`, `tests/test_telegram_phase1.py`, `tests/test_admin_panel.py`; نطاق 2 → `tests/test_comment_handlers.py`, `tests/test_title_rename.py`, `tests/test_admin_panel_flows.py`; نطاق 3 → `tests/test_telegram_phase8.py`. تُشغَّل بعد استقرار التنفيذ المتزامن، ولا تُشغَّلكاملّ الآن.

## ما قُرئ فعليًا وما لم يُنفَّذ
- مساحات مقروءة كاملة أو جزئيًا قبل كل ادّعاء: `handlers/__init__.py:1-20`، `build.sh:1-9`، `requirements.txt:1-14`، `handlers/group_handlers.py:1-30`، `handlers/helpers.py:1-50,115-169`، `handlers/thumbnails.py:14-17` (عبر الفحص)، `handlers/callback_handlers.py:3-35` (فحص), `:614-680`, `handlers/comment_handlers.py:203-224,1840-1909`, `handlers/admin_flows.py:198-217`, `handlers/admin_handlers.py:36-63` (لقطة، مملوك), `history_cleaner.py:1-32`, `scripts/heal_archive.py:1-24`, `state_manager.py:1-326`, `config.py:1-92`, `gunicorn_config.py:1-119`, `stream_utils.py:1-101`, `bot_manager.py:1-100`, `legacy/bot.py:1-16`, `legacy/keep_alive.py:1-13`, `scratch/check_counts.py:1-21`, `utils.py:84-113,180-201`, `update_metadata.py:1-20`, `webhook_bot.py:118-157` (+فحص أسطر محدَّدة), `db_manager.py:18-35`, `tests/test_telegram_phase8.py:105-134,425-469`.
- ما شُغِّل فعلًا: `git ls-files`، `git status --porcelain=v1`، فحص AST ساكن (نصفي في `%TEMP%`؛ تحقّق سلامة الكاشف بإصابة صناعيّة 3/3)، وأبحاث `Select-String` المرجعيّة، و`git diff --check` (نتيجته تُذكر في تقرير الإنجاز).
- ما لم يُشغَّل (بقيود المهمة): أيّ مجموعة مختبرات، أي سكربت تشغيلي، أي اتصال قاعدة بيان/API/Render، أي تثبيت، أي commit/push. لذلك: عدم وصول الفروع = صفر إصابات ساكنًا (لا يعني براهينًا)، واستنتاجات الملفات المملوكة لقطة زمن قابلة للتغيّر.
