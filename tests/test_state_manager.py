import os
import sys

import support  # noqa: F401 - يحجب telebot HTTP و psycopg2 قبل استيراد الإنتاج

SRC_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SRC_ROOT not in sys.path:
    sys.path.insert(0, SRC_ROOT)

import importlib  # noqa: E402
import unittest  # noqa: E402
from telebot import types as telebot_types  # noqa: E402

ADMINS = [support.ADMIN_ID]
CHANNEL_ID = "-1001234567890"
BOT_TOKEN = "123456:TEST-TOKEN-NOT-REAL"


def fresh_webhook_bot():
    """وحدة webhook_bot ببيئة اختبار معزولة (support يحجب HTTP قبل الاستيراد)."""
    sys.modules.pop("webhook_bot", None)
    with support.env(
        BOT_TOKEN=BOT_TOKEN,
        DATABASE_URL="postgresql://user:pass@localhost:5432/db",
        CHANNEL_ID=CHANNEL_ID,
        ADMIN_IDS=str(support.ADMIN_ID),
        APP_URL="https://example.onrender.com",
    ):
        return importlib.import_module("webhook_bot")


class _RealBot:
    """TeleBot حقيقي تُسجَّل عليه المعالجات فعلياً، مع جسر صريح للبوت الداخلي.

    ``_inner`` هو بوت TeleBot نفسه الذي يستقبل ``process_new_messages`` من
    ``webhook_bot.process_update``، وطبقة الجسر تسجّل الإرسال بلا شبكة.
    """

    def __init__(self):
        import telebot
        self.__dict__['sent'] = []
        self.__dict__['identity_calls'] = []
        self.__dict__['_inner'] = telebot.TeleBot(
            BOT_TOKEN, threaded=False, validate_token=False, parse_mode='HTML')

    def send_message(self, chat_id, text=None, **kwargs):
        self.sent.append((chat_id, text))
        return telebot_types.Message.de_json({
            'message_id': 9000 + len(self.sent), 'date': 1,
            'chat': {'id': chat_id, 'type': 'private'},
            'from': {'id': 1, 'is_bot': True, 'first_name': 'bot'}, 'text': text or 'x'})

    def reply_to(self, message, text=None, **kwargs):
        return self.send_message(message.chat.id, text, **kwargs)

    def get_me(self):
        """يُسجَّل أي استدعاء: مسار الرسائل يجب ألا يطلبه إطلاقاً."""
        self.identity_calls.append(True)
        return telebot_types.User.de_json({'id': 1, 'is_bot': True,
                                           'first_name': 'b', 'username': 'unrelated_bot'})

    def __getattr__(self, name):
        return getattr(self.__dict__['_inner'], name)

    def texts(self):
        return [text for _chat_id, text in self.__dict__['sent']]


class _NamedBot(support.FakeBot):
    """بوت صريح الهوية: FakeBot.__getattr__ يختلق أي سمة، فلا يصلح لتحديد الاسم."""

    def __init__(self, username):
        super().__init__()
        self.username = username


def _install_central_and_handlers(case, server_bot):
    """central + register_all_handlers الحقيقي + webhook_bot.process_update الحقيقي."""
    import state_manager
    import handlers as handlers_package
    from handlers import admin_handlers
    from handlers import user_handlers

    def patch(module, name, value):
        original = getattr(module, name)
        setattr(module, name, value)
        case.addCleanup(setattr, module, name, original)

    original_handle = state_manager.StateManager.handle_message

    def recording_handle(manager, message, bot):
        result = original_handle(manager, message, bot)
        case.central_results.append(result)
        return result

    # الاستدعاء المركزي الحقيقي في webhook_bot يمرّ على الكائن العام
    # ``state_manager.state_manager``. نثبّت الغلاف على الصنف *وعلى سمة مثيل
    # الكائن العام صراحةً*: بمجرد أن يحمل كائن ما سمة مثيل handle_message تحجب
    # هذه السمة أي تعديل لاحق على الصنف، فتصل التحديثات إلى الدالة الحقيقية
    # بلا تسجيل. (سبب الفشل السابق: اختبار تدقيق سابق ترك سمة مثيل على الكائن
    # العام.) كلا التصحيحين يُستعادان في addCleanup.
    patch(state_manager, "get_user_state", case.read_state)
    patch(state_manager, "set_user_state", case.store_state)
    patch(state_manager, "clear_user_state", case.clear_state)
    patch(state_manager.StateManager, "handle_message", recording_handle)
    instance = state_manager.state_manager
    had_attr = "handle_message" in instance.__dict__
    if had_attr:
        case.addCleanup(setattr, instance, "handle_message",
                        instance.__dict__["handle_message"])
    else:
        case.addCleanup(lambda: instance.__dict__.pop("handle_message", None))
    instance.handle_message = (
        lambda message, bot: recording_handle(instance, message, bot))
    # المعالجات التي يُسمح لها بالوصول إلى الحالة (نصوص التعليقات/العناوين، الأدمن)
    patch(admin_handlers, "clear_user_waiting_state", case.clear_state)
    patch(user_handlers, "get_user_state", case.read_state)
    patch(user_handlers, "clear_user_state", case.clear_state)
    patch(user_handlers, "clear_user_waiting_state", case.clear_state)
    handlers_package.register_all_handlers(server_bot, CHANNEL_ID, ADMINS)
    case.webhook = fresh_webhook_bot()
    case.webhook.bot = server_bot


def _update_for(text, chat_type, chat_id, user_id=support.MEMBER_ID):
    return telebot_types.Update.de_json({
        'update_id': 500,
        'message': {
            'message_id': 91, 'date': 1700000000, 'text': text,
            'from': {'id': user_id, 'is_bot': False, 'first_name': 'A'},
            'chat': {'id': chat_id, 'type': chat_type},
        },
    })


class _ConversationCase(support.OfflineTestCase):
    """أدوات مشتركة: حالة مخزّنة واحدة بمفتاح المستخدم، وتحديث عبر process_update."""

    TITLE_STATE = {"state": "editing_display_title", "context": {"video_id": 3}}

    def setUp(self):
        super().setUp()
        self.state = dict(self.TITLE_STATE)
        self.reads = []
        self.stores = []
        self.clears = []
        self.central_results = []
        self.bot = _RealBot()
        self.webhook = None

    def tearDown(self):
        sys.modules.pop("webhook_bot", None)
        super().tearDown()

    def read_state(self, user_id):
        self.reads.append(user_id)
        return self.state

    def store_state(self, user_id, state, context=None):
        self.stores.append((user_id, state))
        self.state = {"state": state, "context": context or {}}
        return True

    def clear_state(self, user_id):
        self.clears.append(user_id)
        self.state = None
        return True

    def run_update(self, text, chat_type, chat_id):
        self.webhook.process_update(_update_for(text, chat_type, chat_id))


class GroupCancelIntegrationTest(_ConversationCase):
    """إلغاء مجموعتي لا يمسّ الحالة الخاصة ولا يشغّل معالج الإلغاء القديم.

    مسار التكامل الحقيقي: webhook_bot.process_update (central) ثم بوت TeleBot حقيقي
    سُجّلت عليه المعالجات كلها فعلياً. الغرض من الاستهلاك المركزي أن معالج /cancel
    في user_handlers (لا يفحص نوع المحادثة) لا يمسح الحالة إن بقي الأمر في السياق.
    """

    def setUp(self):
        super().setUp()
        _install_central_and_handlers(self, self.bot)

    def test_group_cancel_neither_clears_private_state_nor_runs_legacy_cancel(self):
        self.run_update("/cancel", "group", -100900)
        self.assertEqual(self.central_results, [True])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.clears, [])
        self.assertEqual(self.stores, [])
        self.assertEqual(self.state, self.TITLE_STATE)
        self.assertEqual(self.bot.texts(), [])

    def test_group_cancel_addressed_to_this_bot_is_also_consumed(self):
        self.run_update("/cancel@PROBE_BOT", "supergroup", -100901)
        self.assertEqual(self.central_results, [True])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.clears, [])
        self.assertEqual(self.state, self.TITLE_STATE)
        self.assertEqual(self.bot.texts(), [])

    def test_private_cancel_clears_exactly_once_and_says_so(self):
        self.run_update("/cancel", "private", support.MEMBER_ID)
        self.assertEqual(self.central_results, [True])
        self.assertEqual(self.clears, [support.MEMBER_ID])
        self.assertIsNone(self.state)
        self.assertEqual(sum("تم إلغاء" in (text or "") for text in self.bot.texts()), 1)
        self.assertFalse(any("لا توجد عملية" in (text or "") for text in self.bot.texts()))

    def test_direct_legacy_cancel_entry_would_clear_so_central_must_consume(self):
        """المعالج القديم نفسه خطِر بلا فحص محادثة؛ الاستهلاك المركزي هو ما يمنعه.

        هذا اختبار خطر صريح (ليس مسار الإنتاج): المسار الإنتاجي يمرّ دائماً بـ
        process_update فتُستهلك أوامر /cancel قبل أي معالج TeleBot.
        """
        legacy = [handler['function'] for handler in self.bot.message_handlers
                  if handler['function'].__name__ == 'handle_cancel_command']
        self.assertEqual(len(legacy), 1)
        legacy[0](_update_for("/cancel", "group", -100904).message)
        self.assertEqual(self.clears, [support.MEMBER_ID, support.MEMBER_ID])
        self.assertTrue(any("تم إلغاء العملية" in (text or "")
                            for text in self.bot.texts()))


class ColdIdentityTest(_ConversationCase):
    """هوية البرودة: لا get_me على مسار الرسائل، وذكرى غيرنا لا تقرأ الحالة."""

    def setUp(self):
        super().setUp()
        _install_central_and_handlers(self, self.bot)

    def test_cold_identity_without_get_me_consumes_own_mention_safely(self):
        self.run_update("/cancel@probe_bot", "private", support.MEMBER_ID)
        self.assertEqual(self.central_results, [True])
        self.assertEqual(self.clears, [])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.bot.identity_calls, [])
        inner = self.bot.__dict__['_inner']
        self.assertIsNone(inner.__dict__['_user'])
        self.assertEqual(self.bot.texts(), [])

    def test_cached_user_name_resolves_own_mention_without_network(self):
        self.bot.__dict__['_inner'].__dict__['_user'] = telebot_types.User.de_json(
            {'id': 1, 'is_bot': True, 'first_name': 'b', 'username': 'probe_bot'})
        self.run_update("/cancel@probe_bot", "private", support.MEMBER_ID)
        self.assertEqual(self.central_results, [True])
        self.assertEqual(self.clears, [support.MEMBER_ID])
        self.assertEqual(self.bot.identity_calls, [])
        self.assertEqual(sum("تم إلغاء" in (text or "") for text in self.bot.texts()), 1)

    def test_other_bot_command_is_consumed_without_any_state_access(self):
        self.run_update("/cancel@other_bot", "private", support.MEMBER_ID)
        self.assertEqual(self.central_results, [True])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.clears, [])
        self.assertEqual(self.bot.identity_calls, [])
        self.assertEqual(self.bot.texts(), [])


class StateManagerRoutingTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        import state_manager
        self.module = state_manager
        self.state = {"state": "editing_display_title", "context": {"video_id": 3}}
        self.cleared = []
        self.handled = []
        self.original_get = state_manager.get_user_state
        self.original_clear = state_manager.clear_user_state

        def fake_get(user_id):
            return self.state

        def fake_clear(user_id):
            self.cleared.append(user_id)
            return True  # تأكيد القاعدة (الفشل يُعاد كقيمة False)

        state_manager.get_user_state = fake_get
        state_manager.clear_user_state = fake_clear
        self.manager = state_manager.StateManager()

    def tearDown(self):
        self.module.get_user_state = self.original_get
        self.module.clear_user_state = self.original_clear

    def test_cancel_clears_state_before_dispatch(self):
        message = support.make_message("/cancel")
        bot = support.FakeBot()
        self.assertTrue(self.manager.handle_message(message, bot))
        self.assertEqual(self.cleared, [support.ADMIN_ID])
        self.assertIn("تم إلغاء", bot.last_text())

    def test_editing_title_state_is_not_cleared_before_user_handler(self):
        message = support.make_message("New movie title")
        bot = support.FakeBot()
        self.assertFalse(self.manager.handle_message(message, bot))
        self.assertEqual(self.cleared, [])

    def test_command_inside_text_state_does_not_become_title(self):
        message = support.make_message("/my_comments")
        bot = support.FakeBot()
        self.assertFalse(self.manager.handle_message(message, bot))
        self.assertEqual(self.cleared, [])

    def test_replying_state_delegated_too(self):
        self.state = {"state": "replying_comment", "context": {"comment_id": 7}}
        self.assertFalse(self.manager.handle_message(support.make_message("reply text"), support.FakeBot()))

    def test_handler_exception_reports_cleanup_failure_when_clear_not_confirmed(self):
        self.state = {"state": "custom_state", "context": {}}

        def boom(message, bot, context):
            raise RuntimeError("handler failed")

        self.module.clear_user_state = lambda user_id: False
        self.manager.register_handler("custom_state", boom)
        bot = support.FakeBot()
        self.assertTrue(self.manager.handle_message(support.make_message("x"), bot))
        self.assertIn("تعذّر تنظيف الحالة", bot.last_text())
        self.assertNotIn("تم إلغاء", bot.last_text())

    def test_handler_exception_claims_cancel_only_when_clear_confirmed(self):
        self.state = {"state": "custom_state", "context": {}}

        def boom(message, bot, context):
            raise RuntimeError("handler failed")

        self.module.clear_user_state = lambda user_id: True
        self.manager.register_handler("custom_state", boom)
        bot = support.FakeBot()
        self.assertTrue(self.manager.handle_message(support.make_message("x"), bot))
        self.assertIn("تم إلغاء", bot.last_text())
    def test_registered_state_handler_runs(self):
        self.state = {"state": "custom_state", "context": {}}
        called = []

        def handler(message, bot, context):
            called.append(context)

        self.manager.register_handler("custom_state", handler)
        self.assertTrue(self.manager.handle_message(support.make_message("x"), support.FakeBot()))
        self.assertEqual(called, [{}])

    def test_handler_error_log_does_not_include_exception_text(self):
        self.state = {"state": "custom_state", "context": {}}
        secret = "user-private-value-4111"
        self.module.clear_user_state = lambda user_id: True

        def boom(message, bot, context):
            raise RuntimeError(secret)

        self.manager.register_handler("custom_state", boom)
        with self.assertLogs(self.module.__name__, level="ERROR") as captured:
            self.assertTrue(self.manager.handle_message(
                support.make_message("x"), support.FakeBot()))
        logged = "\n".join(captured.output)
        self.assertNotIn(secret, logged)
        self.assertIn("RuntimeError", logged)


class SearchQueryChatBoundaryTest(support.OfflineTestCase):
    """حالة البحث النصية الخاصة لا تستهلكها رسائل المجموعة، و/cancel دقيق الاسم."""

    BOT_USERNAME = "voltage_demo_bot"

    def setUp(self):
        super().setUp()
        import state_manager
        self.module = state_manager
        self.state = {"state": state_manager.States.WAITING_SEARCH_QUERY, "context": {}}
        self.reads = []
        self.cleared = []
        self.dispatched = []
        self.manager = state_manager.StateManager()
        self.manager.register_handler(
            state_manager.States.WAITING_SEARCH_QUERY, self.record_search)
        self.patch(state_manager, "get_user_state", self.read_state)
        self.patch(state_manager, "clear_user_state", self.clear_confirmed)
        self.bot = _NamedBot(self.BOT_USERNAME)

    def patch(self, module, name, value):
        original = getattr(module, name)
        setattr(module, name, value)
        self.addCleanup(setattr, module, name, original)

    def record_search(self, message, bot, context):
        self.dispatched.append((message.chat.type, message.text, context))

    def read_state(self, user_id):
        self.reads.append(user_id)
        return self.state

    def clear_confirmed(self, user_id):
        self.cleared.append(user_id)
        return True

    def dispatch(self, text, chat_type="private", chat_id=None):
        message = support.make_message(text, chat_type=chat_type, chat_id=chat_id)
        return self.manager.handle_message(message, self.bot)

    # --- حدّ المحادثة -----------------------------------------------------
    def test_group_text_does_not_consume_private_search_state(self):
        self.assertFalse(self.dispatch("كلمة بحث", chat_type="group", chat_id=-100900))
        self.assertEqual(self.reads, [support.ADMIN_ID])  # قراءة للتصنيف فقط
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.cleared, [])
        self.assertEqual(self.bot.calls, [])

    def test_supergroup_mention_does_not_consume_private_search_state(self):
        self.assertFalse(self.dispatch("@voltage_demo_bot فيلم", chat_type="supergroup",
                                      chat_id=-100901))
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.cleared, [])

    def test_private_text_still_runs_registered_search_handler(self):
        self.assertTrue(self.dispatch("فيلم عربي"))
        self.assertEqual(self.dispatched, [("private", "فيلم عربي", {})])
        self.assertEqual(self.cleared, [])

    # --- /cancel دقيق ------------------------------------------------
    def test_cancel_after_username_is_recognized_for_this_bot(self):
        self.assertTrue(self.dispatch(f"/cancel@{self.BOT_USERNAME.upper()} now"))
        self.assertEqual(self.cleared, [support.ADMIN_ID])
        self.assertEqual(self.dispatched, [])
        self.assertIn("تم إلغاء", self.bot.last_text())

    def test_cancel_addressed_to_another_bot_is_not_acted_on(self):
        self.assertTrue(self.dispatch("/cancel@other_bot"))
        self.assertEqual(self.cleared, [])
        self.assertEqual(self.reads, [])  # لا قراءة حالة قبل الرفض
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.bot.calls, [])

    def test_similar_command_is_not_cancel(self):
        self.assertFalse(self.dispatch("/cancelled"))
        self.assertEqual(self.cleared, [])
        self.assertEqual(self.dispatched, [])

    def test_group_cancel_is_consumed_without_touching_private_state(self):
        self.assertTrue(self.dispatch("/cancel", chat_type="group", chat_id=-100902))
        self.assertEqual(self.cleared, [])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.bot.calls, [])

    def test_group_admin_prompt_state_passes_without_dispatch_or_clear(self):
        self.state = {"state": "waiting_broadcast_message", "context": {}}
        self.assertFalse(self.dispatch("نص بث", chat_type="group", chat_id=-100903))
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.cleared, [])

    def test_custom_registered_state_keeps_group_extension_semantics(self):
        self.state = {"state": "custom_group_state", "context": {"k": "v"}}
        self.manager.register_handler("custom_group_state", self.record_search)
        self.assertTrue(self.dispatch("نص", chat_type="group", chat_id=-100904))
        self.assertEqual(self.dispatched, [("group", "نص", {"k": "v"})])
        self.assertEqual(self.cleared, [])


if __name__ == "__main__":
    unittest.main()