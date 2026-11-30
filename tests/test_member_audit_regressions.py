"""انحدارات تدقيق الأعضاء/الوسائط (M1–M4) وعقود القراءة الصارمة في طبقة القاعدة.

M1: صدى استعلام البحث يُهرَّب للعرض فقط والاستعلام الخام يبقى مخزّناً/مُستخدَماً.
M2: فيديو الاقتراح العشوائي: العدّادات/السجل بعد تأكيد الإرسال فقط، وفشل القياس
    المعزول لا يدّعي فشل إرسال ولا يعيد إرسال الوسائط.
M3: تنظيف اسم المسلسل: أعلام re.sub صريحة وحدود محافظة لمؤشرات S/E.
M4: الاشتراك يُقرأ بمسار صارم؛ أي تعذّر تحقق = رفض بلا ادّعاء قنوات ناقصة.
كما تُثبَّت عقود db_manager الصارمة (delete_* / get_latest_thread_message /
المفضلة) التي يعتمدها مسار التعليقات.

أوفلاين بالكامل: ``support`` يحجب telebot HTTP وpsycopg2، والمعالجات المسجّلة
فعلياً في handlers/user_handlers تُستدعى ببوت وهمي يسجّل الإرسال فقط. كل تبعية
خارجية تُستبدل بالاسم وتُستعاد عبر addCleanup. لا تُشغَّل هنا: الدفعة تمنع
التشغيل أثناء التنفيذ؛ التشغيل النهائي للقيادة.
"""

import unittest

import support

import db_manager
import utils
import handlers.user_handlers as user_handlers
from handlers import helpers
from state_manager import States
from telebot import apihelper, types
from types import SimpleNamespace

BOT_USERNAME = "probe_bot"
GROUP_CHAT_ID = -1009876543210
CHANNEL = {"channel_id": -1001111111111, "channel_name": "قناة الاختبار"}
BASE_ENV = {
    "BOT_TOKEN": "123456:TEST-TOKEN-NOT-REAL",
    "ADMIN_IDS": str(support.ADMIN_ID),
}

# استعلام خام يحوي كل محارف HTML: العرض يجب أن يهرّبه، والتخزين/البحث يبقيانه
RAW_QUERY = '<b>أكشن</b> & "فراغ"'


def api_error(description, code=400):
    """ApiTelegramException حقيقي بنفس هيئة نتيجة تيليجرام."""
    return apihelper.ApiTelegramException(
        "getChatMember", {}, {"error_code": code, "description": description})


def inline_buttons(markup):
    return [button for row in markup.keyboard for button in row]


def sent_texts(bot):
    return [call[2] for call in bot.calls if call[0] == "send_message"]


class RecordingBot:
    """بوت وهمي: يسجّل كل نداء ويحتفظ بالمعالجات المسجّلة فعلياً بترتيبها."""

    def __init__(self):
        self.registered = []
        self.calls = []
        self.next_id = 100
        self.copy_result = "auto"          # "auto" | None | استثناء
        self.member_status = "member"
        self.member_is_member = None       # يُستخدم لحالة restricted
        self.member_error = None

    # --- واجهة التسجيل نفسها ---
    def message_handler(self, *args, **kwargs):
        def decorator(handler):
            self.registered.append((handler, kwargs))
            return handler
        return decorator

    def handler(self, name):
        for handler, _kwargs in self.registered:
            if handler.__name__ == name:
                return handler
        raise AssertionError(f"handler {name!r} was not registered")

    # --- نداءات API المستخدمة في المسارات ---
    def get_me(self):
        return types.User.de_json({"id": 1, "is_bot": True, "first_name": "b",
                                   "username": BOT_USERNAME})

    def reply_to(self, message, text, **kwargs):
        return self.send_message(message.chat.id, text, **kwargs)

    def send_message(self, chat_id, text, **kwargs):
        self.next_id += 1
        self.calls.append(("send_message", chat_id, text, kwargs))
        return types.Message.de_json({
            "message_id": self.next_id, "date": 1, "text": text or "x",
            "chat": {"id": chat_id, "type": "private"}})

    def copy_message(self, chat_id, from_chat_id, message_id):
        self.calls.append(("copy_message", chat_id, from_chat_id, message_id))
        if isinstance(self.copy_result, Exception):
            raise self.copy_result
        if self.copy_result is None:
            return None
        self.next_id += 1
        return types.Message.de_json({
            "message_id": self.next_id, "date": 1, "text": "copied",
            "chat": {"id": chat_id, "type": "private"}})

    def get_chat_member(self, channel_id, user_id):
        self.calls.append(("get_chat_member", channel_id, user_id))
        if self.member_error is not None:
            raise self.member_error
        # نفس السمات التي يعرضها ChatMember في تيليجرام: الحالة وحدها، وis_member
        # لحالة restricted فقط (لا سمات مصطنعة لبقية الحالات).
        if self.member_status == "restricted":
            return SimpleNamespace(status="restricted",
                                   is_member=bool(self.member_is_member))
        return SimpleNamespace(status=self.member_status)

    def send_chat_action(self, *args, **kwargs):
        self.calls.append(("send_chat_action",) + args)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def recorder(*args, **kwargs):
            self.calls.append((name,) + args)
            return None

        return recorder


class MemberAuditBase(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.bot = RecordingBot()
        helpers.user_last_search.clear()
        self.addCleanup(helpers.user_last_search.clear)
        with support.env(**BASE_ENV):
            user_handlers.register(self.bot, "-1001234567890", [support.ADMIN_ID])

    def patch(self, module, **values):
        """استبدال بالاسم مع استعادة مؤكدة في addCleanup (لا آثار تالفة)."""
        for name, value in values.items():
            original = getattr(module, name)
            setattr(module, name, value)
            self.addCleanup(setattr, module, name, original)


# ---------------------------------------------------------------------------
# M1: عرض استعلام البحث
# ---------------------------------------------------------------------------

class SearchEchoEscapeTest(MemberAuditBase):
    def test_private_search_echo_escapes_html_and_keeps_raw_query(self):
        self.patch(user_handlers, get_user_state=lambda user_id: None)
        message = support.make_message(text=RAW_QUERY, user_id=support.MEMBER_ID,
                                       chat_type="private")
        with support.env(**BASE_ENV):
            self.bot.handler("handle_comment_text_states")(message)

        text = sent_texts(self.bot)[-1]
        self.assertNotIn("<b>", text)
        self.assertIn("&lt;b&gt;", text)
        self.assertIn("&amp;", text)
        self.assertEqual(helpers.user_last_search[support.MEMBER_ID], {"query": RAW_QUERY})

    def test_group_search_echo_escapes_html_and_keeps_raw_query(self):
        searched = []
        self.patch(user_handlers,
                   search_videos=lambda query, page=0: (
                       searched.append(query) or ([], 0)))
        message = support.make_message(text=f"/search {RAW_QUERY}",
                                       user_id=support.MEMBER_ID,
                                       chat_type="group", chat_id=GROUP_CHAT_ID)
        with support.env(**BASE_ENV):
            self.bot.handler("handle_search_command")(message)

        text = sent_texts(self.bot)[-1]
        self.assertNotIn("<b>", text)
        self.assertIn("&lt;b&gt;", text)
        self.assertEqual(searched, [RAW_QUERY])
        self.assertEqual(helpers.user_last_search[GROUP_CHAT_ID], {"query": RAW_QUERY})


# ---------------------------------------------------------------------------
# M2: لمحة عشوائية — القياسات بعد تأكيد الإرسال فقط
# ---------------------------------------------------------------------------

class RandomVideoAccountingTest(MemberAuditBase):
    def setUp(self):
        super().setUp()
        self.views = []
        self.history = []
        self.patch(user_handlers,
                   get_random_video=lambda: {"id": 7, "chat_id": -100999,
                                             "message_id": 55},
                   increment_video_view_count=lambda video_id: self.views.append(video_id),
                   add_to_history=lambda user_id, video_id: self.history.append(
                       (user_id, video_id)),
                   create_video_action_keyboard=lambda video_id, user_id: None)

    def run_random(self):
        message = support.make_message(text="🍿 اقترح لي فيلم 🟣",
                                       user_id=support.MEMBER_ID, chat_type="private")
        with support.env(**BASE_ENV):
            self.bot.handler("handle_random_suggestion")(message)
        return sent_texts(self.bot)

    def copies(self):
        return [call for call in self.bot.calls if call[0] == "copy_message"]

    def test_copy_failure_records_no_metrics(self):
        self.bot.copy_result = api_error("Bad Request: message to copy not found")
        texts = self.run_random()
        self.assertEqual(self.views, [])
        self.assertEqual(self.history, [])
        self.assertEqual(len(self.copies()), 1)
        self.assertTrue(any("عذراً" in (text or "") for text in texts))

    def test_unconfirmed_copy_records_no_metrics(self):
        self.bot.copy_result = None
        texts = self.run_random()
        self.assertEqual(self.views, [])
        self.assertEqual(self.history, [])
        self.assertEqual(len(self.copies()), 1)
        self.assertTrue(any("عذراً" in (text or "") for text in texts))

    def test_confirmed_copy_records_one_view_and_one_history(self):
        texts = self.run_random()
        self.assertEqual(self.views, [7])
        self.assertEqual(self.history, [(support.MEMBER_ID, 7)])
        self.assertEqual(len(self.copies()), 1)
        self.assertTrue(any("تقييمه" in (text or "") for text in texts))

    def test_metric_failure_after_success_does_not_retry_media_or_claim_failure(self):
        def boom(*args, **kwargs):
            raise RuntimeError("metrics unavailable")

        self.patch(user_handlers, increment_video_view_count=boom, add_to_history=boom)
        texts = self.run_random()
        self.assertEqual(len(self.copies()), 1)  # لا إعادة إرسال للوسائط
        self.assertFalse(any("عذراً" in (text or "") for text in texts))
        self.assertTrue(any("تقييمه" in (text or "") for text in texts))


# ---------------------------------------------------------------------------
# M3: تنظيف اسم المسلسل (أعلام re.sub وحدود S/E)
# ---------------------------------------------------------------------------

class SeriesTitleCleanupTest(unittest.TestCase):
    def series_name(self, caption):
        return utils.extract_video_metadata(caption).get("series_name")

    def test_mixed_case_more_than_two_tokens_are_all_removed(self):
        # العطل القديم: count=أعلام → أول استبدالين فقط وبحساسية حالة للأحرف
        self.assertEqual(
            self.series_name("مسلسل Breaking Bad season 2 الحلقة 5 الموسم 3 1080p مترجم"),
            "Breaking Bad")

    def test_capitalized_episode_is_removed_with_its_number(self):
        self.assertEqual(
            self.series_name("مسلسل The Office Episode 2 الحلقة 3"),
            "The Office")

    def test_uppercase_season_episode_markers_are_removed(self):
        self.assertEqual(self.series_name("فيلم Inception S02E05 1080p"),
                         "Inception")

    def test_normal_arabic_title_is_preserved(self):
        self.assertEqual(self.series_name("مسلسل الهروب من السجن الحلقة 5 HD"),
                         "الهروب من السجن")

    def test_leading_s_and_e_words_are_not_truncated(self):
        # حدود محافظة: Squid Game ليس مؤشر موسم
        self.assertEqual(self.series_name("مسلسل Squid Game الموسم 2"),
                         "Squid Game")
        self.assertEqual(self.series_name("مسلسل Escape Room الحلقة 1"),
                         "Escape Room")


# ---------------------------------------------------------------------------
# M4: بوابة الاشتراك — قراءة صارمة، رفض عند أي تعبّر
# ---------------------------------------------------------------------------

class SubscriptionGateTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.bot = RecordingBot()

    def patch(self, **values):
        for name, value in values.items():
            original = getattr(helpers, name)
            setattr(helpers, name, value)
            self.addCleanup(setattr, helpers, name, original)

    def check(self, user_id=support.MEMBER_ID):
        with support.env(**BASE_ENV):
            return helpers.check_subscription(self.bot, user_id)

    def test_required_channels_lookup_error_fails_closed(self):
        def boom():
            raise RuntimeError("db down")

        self.patch(fetch_admin_required_channels=boom)
        self.assertEqual(self.check(), (False, []))
        self.assertEqual([c for c in self.bot.calls if c[0] == "get_chat_member"], [])

    def test_confirmed_empty_channel_list_allows(self):
        self.patch(fetch_admin_required_channels=lambda: [])
        self.assertEqual(self.check(), (True, []))

    def test_successful_valid_statuses_allow(self):
        self.patch(fetch_admin_required_channels=lambda: [dict(CHANNEL)])
        for status in ("member", "administrator", "creator"):
            with self.subTest(status=status):
                self.bot.member_status = status
                self.assertEqual(self.check(), (True, []))

    def test_restricted_with_is_member_allows_and_plain_restricted_denies(self):
        self.patch(fetch_admin_required_channels=lambda: [dict(CHANNEL)])
        self.bot.member_status = "restricted"
        self.bot.member_is_member = True
        self.assertEqual(self.check(), (True, []))
        self.bot.member_is_member = False
        self.assertEqual(self.check(), (False, [CHANNEL]))

    def test_ambiguous_400_is_not_granted_and_claims_no_missing_channel(self):
        self.patch(fetch_admin_required_channels=lambda: [dict(CHANNEL)])
        self.bot.member_error = api_error("Bad Request: bad request")
        self.assertEqual(self.check(), (False, []))

    def test_known_left_status_is_denied_with_the_channel_listed(self):
        self.patch(fetch_admin_required_channels=lambda: [dict(CHANNEL)])
        self.bot.member_status = "left"
        self.assertEqual(self.check(), (False, [CHANNEL]))

    def test_unexpected_api_failure_is_not_granted(self):
        self.patch(fetch_admin_required_channels=lambda: [dict(CHANNEL)])
        self.bot.member_error = RuntimeError("network down")
        self.assertEqual(self.check(), (False, []))

    def test_documented_admin_bypass_still_allows(self):
        def boom():
            raise RuntimeError("db down")

        self.patch(fetch_admin_required_channels=boom)
        self.assertEqual(self.check(user_id=support.ADMIN_ID), (True, []))


class StartGateBehaviourTest(MemberAuditBase):
    def setUp(self):
        super().setUp()
        self.patch(user_handlers, add_bot_user=lambda *args, **kwargs: True)

    def start_replies(self):
        message = support.make_message(text="/start", user_id=support.MEMBER_ID,
                                       chat_type="private")
        with support.env(**BASE_ENV):
            self.bot.handler("start")(message)
        return [call for call in self.bot.calls if call[0] == "send_message"]

    def assert_retry_ui(self, calls):
        self.assertEqual(len(calls), 1)
        _name, _chat_id, text, kwargs = calls[0]
        self.assertIn("تعذّر التحقق", text)
        self.assertNotIn("يجب عليك الاشتراك", text)
        buttons = inline_buttons(kwargs["reply_markup"])
        self.assertEqual([b.callback_data for b in buttons], ["check_subscription"])

    def test_check_exception_fails_closed_with_retry(self):
        def boom(bot, user_id):
            raise RuntimeError("getChatMember down")

        self.patch(user_handlers, check_subscription=boom)
        self.assert_retry_ui(self.start_replies())

    def test_unknown_result_false_empty_shows_retry_not_channel_list(self):
        self.patch(user_handlers, check_subscription=lambda bot, user_id: (False, []))
        self.assert_retry_ui(self.start_replies())

    def test_confirmed_missing_channels_lists_them(self):
        channel = dict(CHANNEL, channel_id="-1001111111111")
        self.patch(user_handlers, check_subscription=lambda bot, user_id: (False, [channel]))
        calls = self.start_replies()
        self.assertEqual(len(calls), 1)
        _name, _chat_id, text, kwargs = calls[0]
        self.assertIn("يجب عليك الاشتراك", text)
        buttons = inline_buttons(kwargs["reply_markup"])
        self.assertEqual(buttons[0].url, "https://t.me/c/1111111111")
        self.assertEqual(buttons[-1].callback_data, "check_subscription")

    def test_subscribed_user_gets_the_welcome(self):
        self.patch(user_handlers, check_subscription=lambda bot, user_id: (True, []))
        calls = self.start_replies()
        self.assertEqual(len(calls), 2)  # الترحيب + تلميح البحث الداخلي
        self.assertIn("أهلاً", calls[0][2])
        self.assertIsInstance(calls[0][3]["reply_markup"], types.ReplyKeyboardMarkup)


# ---------------------------------------------------------------------------
# حالة البحث: زر الجروب لا يزرع حالة انتظار خاصة
# ---------------------------------------------------------------------------

class SearchButtonStateTest(MemberAuditBase):
    def press(self, chat_type, chat_id=None):
        waiting = []
        self.patch(user_handlers,
                   set_user_waiting_for_input=lambda user_id, state, context=None: (
                       waiting.append((user_id, state)) or True))
        # قراءة الحالة العامة لا تصل لقاعدة البيانات في هذا الاختبار (support يحجبها)
        self.patch(user_handlers, get_user_state=lambda user_id: None)
        message = support.make_message(text="🔍 بحث 🟠", user_id=support.MEMBER_ID,
                                       chat_type=chat_type,
                                       chat_id=chat_id)
        with support.env(**BASE_ENV):
            self.bot.handler("handle_search_button")(message)
        return waiting, sent_texts(self.bot)

    def test_group_search_button_does_not_plant_private_state(self):
        waiting, texts = self.press("group", chat_id=GROUP_CHAT_ID)
        self.assertEqual(waiting, [])
        self.assertIn("/search", texts[-1])

    def test_private_search_button_still_waits(self):
        waiting, texts = self.press("private")
        self.assertEqual(waiting, [(support.MEMBER_ID, States.WAITING_SEARCH_QUERY)])
        self.assertIn("أرسل الآن الكلمة", texts[-1])


# ---------------------------------------------------------------------------
# عقود db_manager الصارمة (لمسار التعليقات/المفضلة)
# ---------------------------------------------------------------------------

class StrictReaderScript:
    """يسكربت execute_query_strict فقط؛ المسار المتساهل يُفشل الاختبار صراحةً."""

    def __init__(self):
        self.calls = []
        self.rows = []
        self.error = None

    def __call__(self, query, params=None, fetch=None, commit=False):
        self.calls.append((" ".join(str(query).split()), params, fetch, bool(commit)))
        if self.error is not None:
            raise self.error
        rows = list(self.rows)
        if fetch == "one":
            return rows[0] if rows else None
        if fetch == "all":
            return rows
        return True if commit else None

    def install(self, test):
        original_strict = db_manager.execute_query_strict
        original_lenient = db_manager.execute_query

        def forbidden_lenient(*args, **kwargs):
            raise AssertionError("lenient execute_query must not be used by strict helpers")

        db_manager.execute_query_strict = self
        db_manager.execute_query = forbidden_lenient
        test.addCleanup(setattr, db_manager, "execute_query_strict", original_strict)
        test.addCleanup(setattr, db_manager, "execute_query", original_lenient)


class StrictDbContractsTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.strict = StrictReaderScript()
        self.strict.install(self)

    def test_delete_helpers_return_int_counts_from_strict_fetch_all_commit(self):
        self.strict.rows = [{"id": 1}, {"id": 2}]
        self.assertEqual(db_manager.delete_all_comments(), 2)
        query, _params, fetch, commit = self.strict.calls[-1]
        self.assertIn("DELETE FROM video_comments", query)
        self.assertEqual(fetch, "all")
        self.assertTrue(commit)

        self.strict.rows = [{"id": 3}, {"id": 4}, {"id": 5}]
        self.assertEqual(db_manager.delete_user_comments(support.MEMBER_ID), 3)
        query, params, fetch, commit = self.strict.calls[-1]
        self.assertEqual(params, (support.MEMBER_ID,))
        self.assertEqual(fetch, "all")
        self.assertTrue(commit)

        self.strict.rows = []
        self.assertEqual(db_manager.delete_old_comments(days=7), 0)
        query, params, fetch, commit = self.strict.calls[-1]
        self.assertIn("make_interval", query)
        self.assertEqual(params, (7,))
        self.assertTrue(commit)

    def test_delete_helpers_propagate_db_errors_instead_of_returning_zero(self):
        self.strict.error = RuntimeError("commit unknown")
        for call in (db_manager.delete_all_comments,
                     lambda: db_manager.delete_user_comments(support.MEMBER_ID),
                     lambda: db_manager.delete_old_comments(30)):
            with self.subTest(call=getattr(call, "__name__", "call")):
                with self.assertRaises(RuntimeError):
                    call()

    def test_latest_thread_message_distinguishes_missing_from_db_error(self):
        self.strict.rows = []
        self.assertIsNone(db_manager.get_latest_thread_message(4))
        self.assertEqual(self.strict.calls[-1][2], "one")

        self.strict.rows = [{"id": 9}]
        self.assertEqual(db_manager.get_latest_thread_message(4), {"id": 9})
        self.assertEqual(self.strict.calls[-1][2], "one")

        self.strict.error = RuntimeError("db down")
        with self.assertRaises(RuntimeError):
            db_manager.get_latest_thread_message(4)

    def test_favorites_add_and_remove_return_true_or_raise(self):
        self.assertIs(db_manager.add_to_favorites(support.MEMBER_ID, 3), True)
        self.assertIn("INSERT INTO user_favorites", self.strict.calls[-1][0])
        self.assertTrue(self.strict.calls[-1][3])

        self.assertIs(db_manager.remove_from_favorites(support.MEMBER_ID, 3), True)
        self.assertIn("DELETE FROM user_favorites", self.strict.calls[-1][0])
        self.assertTrue(self.strict.calls[-1][3])

        self.strict.error = RuntimeError("commit unknown")
        with self.assertRaises(RuntimeError):
            db_manager.add_to_favorites(support.MEMBER_ID, 3)
        with self.assertRaises(RuntimeError):
            db_manager.remove_from_favorites(support.MEMBER_ID, 3)


if __name__ == "__main__":
    unittest.main()