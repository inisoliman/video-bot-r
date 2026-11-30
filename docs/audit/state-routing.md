# مراجعة محدودة لتوجيه الحالة: حدود المحادثة و/cancel

**النطاق:** `state_manager.py` و`tests/test_state_manager.py` فقط، مع قراءة نقطة الاستدعاء والمعالجات المجاورة. لم يُلمس أي ملف إنتاج آخر، ولم تُجرَ مكالمات Telegram/PostgreSQL حية ولا commit/push/deploy. **ليست مراجعة كاملة للبوت.**

## ما قُرئ فعلاً (بعد آخر تعديل)

- `state_manager.py`: الملف كاملاً قبل التعديل (252 سطراً) وكاملاً بعده (326 سطراً)؛ المساعدات `_chat_is_private` (84)، `_clean_username` (89)، `_bot_username` (95-110)، `_cancel_target` (113-123)، و`handle_message` (195-272)، والسجل المسمّى بـ``type`` في 108 و131 و165 و187 و271.
- `tests/test_state_manager.py`: كاملاً قبل التعديل (92 سطراً) وكاملاً بعده (447 سطراً)، وفيه الآن: `GroupCancelIntegrationTest` و`ColdIdentityTest` (مسار `process_update` الحقيقي) و`SearchQueryChatBoundaryTest` و`StateManagerRoutingTest`.
- `webhook_bot.py`: 36-135 (المتغيرات والتحقق من البيئة) و320-379 (`process_update` في 336-361) و2105-2164 (`init_bot`/`register_all_handlers` في 2118) و2165-2187.
- `handlers/__init__.py`: 1-20 (ترتيب التسجيل). `handlers/admin_handlers.py`: 1-40 و300-370 (`cancel_step` و`admin_state_input`). `handlers/user_handlers.py`: 115-214 و255-334 و520-679 (معالج حالة البحث، `/search`، `/cancel`، معالج النص الخاص)، وملاحظة الاستيراد في 18-22 و663-664. `handlers/group_handlers.py`: grep على `register`/`get_me`.
- `tests/support.py`: 1-387. `tests/test_webhook.py`: 1-150 (`fresh_module`). `tests/test_broadcast_routing.py` و`tests/test_member_message_routing.py` كاملان. `group_cleanup.py`: 118-197.
- TeleBot المثبّت 4.37.1: `telebot/util.py` 227-283 (`is_command`/`extract_command`) و739+ (`validate_token`)، و`telebot/__init__.py` 175-214 (البناء و`self._user = None` و`bot_id`)، 295-324 (خاصية `user` المخزَّنة)، 11499-11589 (ترتيب تمرير المعالجات: بترتيب الإضافة، وتوقف عند أول نتيجة ليست `ContinueHandling`)، 11639-11660 (التعامل مع استثناءات المعالج).

## المسار الفعلي

1. `webhook_bot.process_update` (336-361): لكل `update.message` فيه `from_user` يُستدعى `state_manager.handle_message` **قبل** أي إرسال إلى TeleBot. عند `True` ينتهي التحديث، وعند `False` يُستدعى `bot.process_new_messages`.
2. `handlers/__init__.py`:16-19 يسجّل `admin_handlers` ثم `user_handlers` ثم callback/inline/group.
3. الترتيب العملي في TeleBot: **المدير المركزي `handle_message` ← `admin_state_input` (خاص فقط عبر مرشّح `chat.type == "private"`) ← `user_handlers`**.
4. الحالة مخزّنة بمفتاح `user_id` وحده؛ لا يوجد تخزين لكل محادثة، ولم يُغيَّر المخطط أو الواجهة.
5. في الإنتاج كل `update.message` يمرّ بـ`process_update` (Flask webhook → `process_update` عند 325، و`init_bot` يسجّل المعالجات عند 2118)، فلا مسار إنتاجي يتجاوز المدير المركزي. تشغيل Flask لا يستدعي TeleBot مباشرة؛ وحتى `init_bot` يعمل فقط داخل `__main__`.

## العيوب المؤكدة (أدلة حمراء)

1. **رسالة مجموعة تستهلك حالة بحث خاصة.** `waiting_search_query` مسجَّلة فعلياً في `user_handlers` (291-305)، و`handle_message` كانت توجّه `self.handlers[state]` لأي نوع محادثة. الاختباران `test_group_text_does_not_consume_private_search_state` و`test_supergroup_mention_does_not_consume_private_search_state` فشلا قبل الإصلاح.
2. **`/cancel` من مجموعة يمسح حالة الخاص.** الشرط `text == "/cancel" or text.startswith("/cancel ")` بلا فحص نوع المحادثة. أثبت اختبار التكامل (`test_group_cancel_neither_clears_private_state_nor_runs_legacy_cancel`) أن معالج `/cancel` في `user_handlers` (660-665) لا يفحص نوع المحادثة ويمسح مرّتين بمفتاح المستخدم إن بقي الأمر في السياق.
3. **`/cancel@اسم` غير معروف مركزياً.** TeleBot يحذف لاحقة `@` (`extract_command`)، فكان الأمر يمرّ إلى معالج الإلغاء القديم بدل المدير المركزي.
4. **تسريب نص استثناء إلى السجل.** كان سجل فشل معالج الحالة يضمّ `str(e)`؛ اختبار `test_handler_error_log_does_not_include_exception_text` أثبته. صار يُسجَّل نوع الاستثناء فقط.
5. **هوية البرودة مع get_me.** خاصية `bot.user` تستدعي `get_me` عند البرودة؛ القراءة منها في مسار الرسائل تخالف «لا شبكة في المسار الساخن».

## الإصلاحات

- **حدّ المحادثة قبل المسح/التوجيه:** إن لم تكن المحادثة `private` وكانت الحالة ضمن `TEXT_INPUT_STATES` (تشمل حالات البحث/التعليقات/العناوين/الأدمن) تُقرأ الحالة **للتصنيف فقط**، ثم تُعاد `False` بلا `clear_state` وبلا استدعاء معالج، وتستمر إلى المعالجات العادية. حالات `DELEGATED_STATES`/`ADMIN_PROMPT_STATES` تبقى كما هي: `False` إلى معالجها الخاص القائم بلا أي منح صلاحية. الحالات المخصصة غير المدرجة المسجَّرة عبر `register_handler` تحافظ على سلوكها السابق حتى في المجموعات، والنص العادي في مجموعة يعود `False` كما كان.
- **`/cancel` مستهلَك خارج الخاص (إصلاح إضافي مقصود):** الأمر (أو `@اسم`/وسائط) يُستهلك بـ`True` بلا قراءة حالة ولا مسح ولا رد، كي لا يصله معالج `/cancel` القديم فيمسح بمفتاح `user_id`. لا يتغيّر أي سلوك آخر في المجموعات.
- **`/cancel` دقيق داخل الخاص:** يُفحص أول رمز فقط؛ يُقبل `/cancel` أو `/cancel@اسم-هذا-البوت` (غير حساس لحالة الأحرف) مع مسافات/وسائط، ولا يُقبل `/cancelled`. الأمر الموجّه إلى بوت آخر يُستهلك بلا أي قراءة حالة ولا إلغاء ولا رد (TeleBot يحذف لاحقة `@`، فتمريره يلتقطه المعالج القديم).
- **هوية بلا شبكة:** الاسم من سمة معلنة أولاً، ثم من حقل الكاش الفعلي `bot._user` (يُضبط فقط بعد get_me ناجح). لا تقييم لخاصية `bot.user` على مسار الرسائل. عند البرودة أو غياب الاسم لا يُعامل `/cancel@اسم` كأمرنا، ويُستهلك بأمان؛ `/cancel` المجرّد يعمل دائماً. (`bot.username` في TeleBot 4.37.1 ليست سمة إعداد، لا تؤخذ من الرمز.)
- **صدق `/cancel` محفوظ:** لا يُعلن النجاح إلا عند `clear_state is True`، مع تمييز «لا توجد عملية قائمة» عن فشل القاعدة.
- **الاستثناءات:** سجل فشل معالج الحالة يذكر `type(exc).__name__` فقط.

## التحقق (أوامر فعلية بعد آخر نموذج من الكود)

- `python -m unittest discover -s tests -p test_state_manager.py` → 24 اختباراً OK، exit 0. على الكود الأصلي في HEAD مع الاختبارات الجديدة فقط: 24 تشغيلاً، FAILED (11 فشلاً)، exit 1 — تشمل كل اختبارات التكامل والهوية الجديدة.
- `python -m unittest discover -s tests -p test_member_message_routing.py` → 5 OK، exit 0.
- `python -m unittest discover -s tests -p test_broadcast_routing.py` → 4 OK، exit 0.
- `python -m unittest discover -s tests` → 809 OK، exit 0 (الأساس 792 + 17 اختباراً جديداً في هذا الملف).
- `git diff --check` → exit 0 (تحذيرات CRLF قديمة في `README.md` و`webhook_bot.py` فقط).

## حدود حية

- الحالة ما زالت بمفتاح `user_id` فقط؛ لا عزل لكل محادثة ولا تغيير مخطط.
- اختبار التكامل يستخدم `webhook_bot.process_update` الحقيقي و`register_all_handlers` الحقيقي على بوت TeleBot حقيقي بلا شبكة (support يحجب HTTP). مهارة «معالج الإلغاء القديم مسح عند نداء مباشر» اختبار خطر صريح (ليس مسار الإنتاج) يوضّح سبب الاستهلاك المركزي.
- عند البرودة لا يُحلّ `/cancel@اسم` بلا get_me؛ هذا سلوك آمن موثّق وليس تقصيراً. الاختبارات لا تلمس الشبكة ولا تطلب get_me في أي حالة.
- لم تُجرَ تحققات Telegram/PostgreSQL/Render حية، ولا تُثبت هذه الوثيقة أي مراجعة لبقية البوت.
