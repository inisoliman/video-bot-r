"""انحدارات دفعة تدقيق الأدمن/التعليقات (أوفلاين بالكامل).

لا شبكة ولا قاعدة بيانات: ``support`` يحجب telebot HTTP و psycopg2 قبل الاستيراد.
تُستخدم الوحدات الحقيقية (admin_handlers/callback_handlers/comment_handlers/
admin_flows/thumbnails/admin_broadcast) وتُبدَّل حدودها الفعلية فقط بأسماء موجودة.

تغطي هذه الوحدة الأخطاء المؤكدة من المصدر:
- قارئا الأدمن ``fetch_admin_categories``/``fetch_document_videos_for_admin``
  كانا غائبين عن ``admin_handlers`` فتفشل فرعا callback_handlers دائماً.
- الحذف الجماعي للتعليقات كان يعلن نجاحاً بلا تمييز نتيجة القاعدة.
- فشل قراءة بصمة المحادثة كان يُصنَّف «رسالة جديدة» فيمسح مسودة الرد.
- ``send_message`` العائد None كان يُعلن تسليماً/نجاحاً.
- المفضلة كانت تعلن النجاح بلا فحص القيمة المرجعة.
- بدء تدفق أدمن كان يطمس تدفقاً آخر معلّقاً بصمت.
"""

import support  # noqa: F401  (يحجب telebot HTTP/psycopg2 قبل استيراد الإنتاج)

import unittest
from types import SimpleNamespace

import db_manager
from handlers import admin_flows
from handlers import admin_handlers
from handlers import admin_broadcast
from handlers import callback_handlers
from handlers import comment_handlers
from handlers import helpers
from handlers import rich_reports
from handlers import thumbnails

ADMINS = [support.ADMIN_ID, support.OTHER_ADMIN_ID]
PROMPT_MESSAGE_ID = 5000


class _CallbackBot(support.FakeBot):
    """بوت وهمي يسجّل معالج callback كما يفعل TeleBot (لا شبكة)."""

    def __init__(self):
        super().__init__()
        self._handler = None

    def callback_query_handler(self, *args, **kwargs):
        def decorator(func):
            self._handler = func
            return func
        return decorator

    def callback_handler(self):
        return self._handler


class _NoneSendBot:
    """بوت بلا مسار Rich و``send_message`` يعيد None (نتيجة غير مؤكدة)."""

    def __init__(self):
        self.calls = []

    def send_message(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return None


class _PatchMixin:
    def patch_attr(self, module, name, value):
        original = getattr(module, name)
        setattr(module, name, value)
        self.addCleanup(setattr, module, name, original)

    def patch_raise(self, module, name, exc):
        def raiser(*args, **kwargs):
            raise exc
        self.patch_attr(module, name, raiser)


class AdminReaderAttributesTest(_PatchMixin, support.OfflineTestCase):
    """فرعا callback_handlers يستخدمان قارئي أدمن موجودين فعلاً (لا AttributeError)."""

    def setUp(self):
        super().setUp()
        original = helpers.check_subscription
        helpers.check_subscription = lambda bot, user_id: (True, [])
        self.addCleanup(setattr, helpers, 'check_subscription', original)

    def _bot(self):
        bot = _CallbackBot()
        callback_handlers.register(bot, ADMINS)
        return bot

    def _fake_strict(self, categories=None, documents=None):
        def fake(query, params=None, fetch=None, commit=False):
            text = " ".join(str(query).split())
            if "FROM categories" in text:
                return list(categories or [])
            if "video_archive" in text:
                return list(documents or [])
            raise AssertionError("unexpected strict query: %s" % text)
        self.patch_attr(db_manager, 'execute_query_strict', fake)

    def test_admin_handlers_really_exposes_the_readers_callbacks_use(self):
        # الخاصيتان موجودتان فعلاً وتذهبان إلى المسار الصارم في db_manager (لا AttributeError)
        self._fake_strict(categories=[{'id': 5, 'name': 'أفلام', 'parent_id': None}],
                         documents=[{'id': 11, 'caption': 'ملف', 'file_name': 'a.pdf'}])
        for name in ("fetch_admin_categories", "fetch_document_videos_for_admin"):
            with self.subTest(name=name):
                reader = getattr(admin_handlers, name, None)
                self.assertIsNotNone(reader, "%s missing on admin_handlers" % name)
                self.assertTrue(callable(reader))
                self.assertTrue(reader())
        self.patch_raise(db_manager, 'execute_query_strict', RuntimeError('db down'))
        with self.assertRaises(RuntimeError):
            admin_handlers.fetch_admin_categories()

    def test_delete_cat_move_videos_offers_real_destinations(self):
        self._fake_strict(categories=[
            {'id': 5, 'name': 'أفلام', 'parent_id': None},
            {'id': 6, 'name': 'مسلسلات', 'parent_id': None},
        ])
        bot = self._bot()
        bot.callback_handler()(support.make_call(
            'admin::delete_cat_move_videos_select_dest::5'))
        answers = [text or '' for text, _alert in bot.answers()]
        self.assertFalse(any('تعذّرت قراءة التصنيفات' in text for text in answers), answers)
        markups = bot.markup_for('edit_message_text')
        self.assertTrue(markups)
        callbacks = support.button_callbacks(markups[-1])
        self.assertIn('admin::delete_cat_move_videos_confirm::5::6', callbacks)
        self.assertNotIn('admin::delete_cat_move_videos_confirm::5::5', callbacks)

    def test_list_documents_uses_real_reader(self):
        self._fake_strict(documents=[{'id': 11, 'caption': 'ملف', 'file_name': 'a.pdf'}])
        bot = self._bot()
        bot.callback_handler()(support.make_call('admin::list_documents'))
        texts = [str(t) for t in bot.sent_texts() if isinstance(t, str)]
        self.assertTrue(any('مستندات' in text for text in texts), texts)
        answers = [text or '' for text, _alert in bot.answers()]
        self.assertFalse(any('تعذّر جلب المستندات' in text for text in answers), answers)

    def test_list_documents_db_failure_is_reported_as_failure(self):
        self.patch_raise(db_manager, 'execute_query_strict', RuntimeError('db down'))
        bot = self._bot()
        bot.callback_handler()(support.make_call('admin::list_documents'))
        answers = [text or '' for text, _alert in bot.answers()]
        self.assertTrue(any('تعذّر جلب المستندات' in text for text in answers), answers)


class BulkDeleteTruthTest(_PatchMixin, support.OfflineTestCase):
    """نتيجة الحذف الجماعي تُعرض كما هي: مؤكدة/لا مطابق/غير مؤكدة."""

    def _run(self, attr, func, callback_data, value):
        if isinstance(value, Exception):
            self.patch_raise(db_manager, attr, value)
        else:
            self.patch_attr(db_manager, attr, lambda *args, **kwargs: value)
        bot = support.FakeBot()
        call = support.make_call(callback_data)
        func(bot, call, ADMINS)
        return bot

    def _answers(self, bot):
        return [text or '' for text, _alert in bot.answers()]

    def _texts(self, bot):
        """نصوص send_message (args[1]) وedit_message_text (args[0]) كما تُمرَّر فعلاً."""
        out = []
        for name, args, _kwargs in bot.calls:
            if not args:
                continue
            if name == 'send_message' and len(args) > 1:
                out.append(str(args[1]))
            elif name == 'edit_message_text':
                out.append(str(args[0]))
        return out

    def test_exception_reports_unconfirmed_and_never_success(self):
        bot = self._run('delete_all_comments', comment_handlers.confirm_delete_all_comments,
                        'confirm_delete_all_comments', RuntimeError('db down'))
        answers = self._answers(bot)
        self.assertTrue(any('غير مؤكدة' in text for text in answers), answers)
        self.assertFalse(any('✅' in text for text in answers), answers)
        self.assertFalse(any('تم حذف' in text for text in self._texts(bot)))

    def test_none_result_is_unconfirmed_not_zero(self):
        bot = self._run('delete_all_comments', comment_handlers.confirm_delete_all_comments,
                        'confirm_delete_all_comments', None)
        answers = self._answers(bot)
        self.assertTrue(any('غير مؤكدة' in text for text in answers), answers)
        self.assertFalse(any('لا توجد محادثات مطابقة' in text for text in answers), answers)

    def test_zero_result_is_no_match_not_success_delete(self):
        bot = self._run('delete_user_comments', comment_handlers.confirm_delete_user_comments,
                        'confirm_delete_user_comments::500', 0)
        answers = self._answers(bot)
        self.assertTrue(any('لا توجد محادثات مطابقة' in text for text in answers), answers)
        self.assertFalse(any('✅' in text for text in answers), answers)
        self.assertFalse(any('تم حذف' in text for text in self._texts(bot)))

    def test_positive_result_reports_real_count(self):
        bot = self._run('delete_old_comments', comment_handlers.confirm_delete_old_comments,
                        'confirm_delete_old_comments::30', 3)
        answers = self._answers(bot)
        self.assertTrue(any('تم حذف 3' in text for text in answers), answers)
        self.assertTrue(any('3' in text for text in self._texts(bot)))


class ReplyBindingReadErrorTest(_PatchMixin, support.OfflineTestCase):
    """فشل قراءة بصمة المحادثة يبقي الحالة (لا يمسح مسودة الرد كأنها stale)."""

    def setUp(self):
        super().setUp()
        self.cleared = []
        self.saved = []
        state = {'state': comment_handlers.STATE_REPLYING_COMMENT,
                 'context': {'comment_id': 7, 'admin_id': support.ADMIN_ID,
                             'updated_before': '5', 'prompt_message_id': 5000}}
        self.patch_attr(db_manager, 'get_user_state', lambda uid: state)
        self.patch_raise(db_manager, 'get_latest_thread_message',
                         RuntimeError('db read down'))
        self.patch_attr(db_manager, 'clear_user_state',
                        lambda uid: (self.cleared.append(uid), True)[1])
        self.patch_attr(db_manager, 'reply_in_thread',
                        lambda *a, **k: (self.saved.append(a), {'status': 'ok'})[1])

    def test_read_failure_preserves_state_and_is_not_reported_as_new_message(self):
        bot = support.FakeBot()
        message = support.make_message(
            'ردي', user_id=support.ADMIN_ID,
            reply_to_message=SimpleNamespace(message_id=PROMPT_MESSAGE_ID))
        self.assertTrue(comment_handlers.process_reply_text(bot, message, ADMINS))
        self.assertEqual(self.cleared, [])       # الحالة محفوظة لمحاولة لاحقة
        self.assertEqual(self.saved, [])         # لم يُحفظ أي رد
        text = bot.last_text() or ''
        self.assertIn('قاعدة البيانات', text)
        self.assertNotIn('رسالة جديدة', text)
        self.assertNotIn('تم حفظ', text)


class UnconfirmedSendTest(_PatchMixin, support.OfflineTestCase):
    """send_message العائد None لا يُعلن تسليماً ولا نجاح تقرير."""

    def test_deliver_reply_returns_unconfirmed_for_none(self):
        bot = _NoneSendBot()
        comment = support.comment_row()
        self.assertEqual(comment_handlers.deliver_reply(bot, comment, 'رد'), 'unconfirmed')

    def test_process_reply_text_does_not_claim_delivery(self):
        state = {'state': comment_handlers.STATE_REPLYING_COMMENT,
                 'context': {'comment_id': 7, 'admin_id': support.ADMIN_ID,
                             'updated_before': '5', 'prompt_message_id': 5000}}
        self.patch_attr(db_manager, 'get_user_state', lambda uid: state)
        self.patch_attr(db_manager, 'get_latest_thread_message',
                        lambda cid: support.thread_row(5, 'member', 'hi'))
        self.patch_attr(db_manager, 'get_comment_by_id', lambda cid: support.comment_row())
        self.patch_attr(db_manager, 'reply_in_thread', lambda *a, **k: {'status': 'ok'})
        self.patch_attr(db_manager, 'clear_user_state', lambda uid: True)
        bot = _NoneSendBot()
        message = support.make_message(
            'ردي', user_id=support.ADMIN_ID,
            reply_to_message=SimpleNamespace(message_id=PROMPT_MESSAGE_ID))
        self.assertTrue(comment_handlers.process_reply_text(bot, message, ADMINS))
        texts = [args[1] for args, _kwargs in bot.calls if len(args) > 1]
        self.assertTrue(any('تم حفظ ردك' in text for text in texts), texts)
        self.assertFalse(any('وتم إشعار العضو' in text for text in texts), texts)
        self.assertTrue(any('لم يتأكد إرسال الإشعار' in text for text in texts), texts)

    def test_plain_rich_fallback_requires_confirmation(self):
        bot = _NoneSendBot()
        with self.assertLogs('handlers.rich_reports', level='WARNING') as logs:
            self.assertFalse(rich_reports.send_rich_or_plain(bot, 1, object(), 'نص'))
        self.assertTrue(any('unconfirmed' in line for line in logs.output), logs.output)


class FavoritesTruthTest(_PatchMixin, support.OfflineTestCase):
    """المفضلة تتحقق من القيمة المرجعة/الاستثناء قبل إعلان النجاح."""

    def setUp(self):
        super().setUp()
        original = helpers.check_subscription
        helpers.check_subscription = lambda bot, user_id: (True, [])
        self.addCleanup(setattr, helpers, 'check_subscription', original)

    def _dispatch(self, data):
        bot = _CallbackBot()
        callback_handlers.register(bot, ADMINS)
        bot.callback_handler()(support.make_call(data))
        return [text or '' for text, _alert in bot.answers()]

    def test_add_false_is_not_success(self):
        self.patch_attr(callback_handlers, 'add_to_favorites', lambda uid, vid: False)
        answers = self._dispatch('fav::add::2')
        self.assertTrue(any('أصلاً' in text for text in answers), answers)
        self.assertFalse(any('بنجاح' in text for text in answers), answers)

    def test_remove_false_is_not_success(self):
        self.patch_attr(callback_handlers, 'remove_from_favorites', lambda uid, vid: False)
        answers = self._dispatch('fav::remove::2')
        self.assertTrue(any('ليس في المفضلة' in text for text in answers), answers)
        self.assertFalse(any('تم إزالة' in text for text in answers), answers)

    def test_exception_is_reported_as_failure(self):
        self.patch_raise(callback_handlers, 'add_to_favorites', RuntimeError('db down'))
        answers = self._dispatch('fav::add::2')
        self.assertTrue(any('تعذّر تحديث المفضلة' in text for text in answers), answers)
        self.assertFalse(any('بنجاح' in text for text in answers), answers)


class FlowOverwriteGuardTest(_PatchMixin, support.OfflineTestCase):
    """بدء تدفق لا يطمس تدفقاً آخر معلّقاً؛ إعادة نفس التدفق تبقى مسموحة."""

    def setUp(self):
        super().setUp()
        self.writes = []
        self.clears = []
        self.state = None
        admin_broadcast._active_jobs.clear()
        admin_broadcast._JOBS.clear()
        self.addCleanup(admin_broadcast._active_jobs.clear)
        self.addCleanup(admin_broadcast._JOBS.clear)
        flows = admin_flows
        self.patch_attr(flows, 'read_state_row', lambda uid: self.state)
        # حارس التدفق المعلّق يقرأ بالقارئ الصارم: البديل نفسه للحالتين
        self.patch_attr(flows, 'read_state_row_strict', lambda uid: self.state)
        self.patch_attr(flows, 'set_user_state',
                        lambda uid, name, context=None: (self.writes.append(name), True)[1])
        self.patch_attr(flows, 'clear_user_waiting_state',
                        lambda uid: (self.clears.append(uid), True)[1])
        self.bot = support.FakeBot()

    def test_foreign_pending_flow_is_refused_without_writing(self):
        self.state = {'state': 'waiting_new_thumb_for_video',
                      'context': {'admin_id': support.ADMIN_ID, 'video_id': 12}}
        self.assertFalse(admin_flows.begin_category(self.bot, support.ADMIN_ID, ADMINS))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.clears, [])
        text = self.bot.last_text() or ''
        self.assertIn('عملية أخرى قائمة', text)
        self.assertIn('/cancel', text)

    def test_same_flow_restart_still_writes(self):
        self.state = {'state': admin_flows.ST_CATEGORY,
                      'context': {'admin_id': support.ADMIN_ID, 'parent_id': None}}
        self.assertTrue(admin_flows.begin_category(self.bot, support.ADMIN_ID, ADMINS))
        self.assertIn(admin_flows.ST_CATEGORY, self.writes)

    def test_unreadable_state_fails_closed(self):
        def boom(uid):
            raise RuntimeError('db down')
        self.patch_attr(admin_flows, 'read_state_row_strict', boom)
        self.assertFalse(admin_flows.begin_category(self.bot, support.ADMIN_ID, ADMINS))
        self.assertEqual(self.writes, [])
        self.assertIn('تعذّرت قراءة حالتك', self.bot.last_text() or '')

    def test_thumbnails_begin_refuses_foreign_flow(self):
        self.state = {'state': admin_flows.ST_CATEGORY,
                      'context': {'admin_id': support.ADMIN_ID}}
        self.patch_attr(thumbnails, 'read_state_row_strict', lambda uid: self.state)
        self.patch_attr(thumbnails, 'set_user_state',
                        lambda uid, name, context=None: (self.writes.append(name), True)[1])
        ok, _shown = thumbnails.begin(self.bot, support.ADMIN_ID, ADMINS, 'set_default_thumb')
        self.assertFalse(ok)
        self.assertEqual(self.writes, [])
        self.assertIn('عملية أخرى قائمة', self.bot.last_text() or '')

    def test_broadcast_prompt_refuses_foreign_flow(self):
        self.state = {'state': admin_flows.ST_CATEGORY,
                      'context': {'admin_id': support.ADMIN_ID}}
        self.patch_attr(admin_broadcast, 'read_state_row_strict', lambda uid: self.state)
        self.patch_attr(admin_broadcast, 'set_user_state',
                        lambda uid, name, context=None: (self.writes.append(name), True)[1])
        self.assertFalse(admin_broadcast.prompt_broadcast(
            self.bot, support.ADMIN_ID, ADMINS))
        self.assertEqual(self.writes, [])
        self.assertIn('عملية أخرى قائمة', self.bot.last_text() or '')

    def test_thumbnails_begin_refuses_unreadable_state_without_writing(self):
        def boom(uid):
            raise RuntimeError('db down')
        self.patch_attr(thumbnails, 'read_state_row_strict', boom)
        self.patch_attr(thumbnails, 'set_user_state',
                        lambda uid, name, context=None: (self.writes.append(name), True)[1])
        ok, _shown = thumbnails.begin(self.bot, support.ADMIN_ID, ADMINS, 'manual_thumb')
        self.assertFalse(ok)
        self.assertEqual(self.writes, [])
        self.assertIn('تعذّرت قراءة حالتك', self.bot.last_text() or '')

    def test_broadcast_prompt_refuses_unreadable_state_without_writing(self):
        def boom(uid):
            raise RuntimeError('db down')
        self.patch_attr(admin_broadcast, 'read_state_row_strict', boom)
        self.patch_attr(admin_broadcast, 'set_user_state',
                        lambda uid, name, context=None: (self.writes.append(name), True)[1])
        self.assertFalse(admin_broadcast.prompt_broadcast(
            self.bot, support.ADMIN_ID, ADMINS))
        self.assertEqual(self.writes, [])
        self.assertIn('تعذّرت قراءة حالتك', self.bot.last_text() or '')


if __name__ == '__main__':
    unittest.main()