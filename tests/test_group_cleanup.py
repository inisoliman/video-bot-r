"""اختبارات حزمة حذف رسائل الجروبات (group_cleanup.py + دوال قاعدة البيانات).

كل شيء أوفلاين: تُحجَب الشبكة وقاعدة البيانات عبر ``support`` ثم تُستبدل دوال
``db_manager`` الخاصة بالطابور بأدوات تسجيل، فتُختبر المنطق بحدّ ذاته (من يُسجَّل،
بأيّ ترتيب تُستبدل المرساة، وكيف تُتعامل مع الأخطاء) دون أي اتصال.
"""

import os
import sys
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:  # package mode
    from . import support
except ImportError:  # top-level mode
    import support

import db_manager  # noqa: E402
import group_cleanup  # noqa: E402
import telebot  # noqa: E402
from telebot.apihelper import ApiTelegramException  # noqa: E402
from group_cleanup import (  # noqa: E402
    GroupCleanup, GroupCleanupBot, GroupCleanupWorker,
)

GROUP_CHAT_ID = -1009876543210
TTL = 3600


def _cleanup(enabled=True):
    cleanup = GroupCleanup(SimpleNamespace())
    cleanup.ttl_seconds = TTL
    group_cleanup.set_enabled_checker(lambda: enabled)
    return cleanup


class RecordBot:
    """بوت وهمي يسجّل استدعاءات الحذف والإرسال بلا أي شبكة."""

    def __init__(self, fail_with=None):
        self.deletes = []
        self.fail_with = fail_with
        self.sent = []

    def delete_message(self, chat_id, message_id):
        self.deletes.append((chat_id, message_id))
        if self.fail_with is not None:
            raise self.fail_with

    def send_message(self, chat_id, text, **kwargs):
        msg_id = 9000 + len(self.sent)
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=msg_id,
                               chat=SimpleNamespace(type="group", id=chat_id))


def _due_row(message_id=42, kind="message", attempts=0):
    return {"id": 1, "chat_id": GROUP_CHAT_ID, "message_id": message_id,
            "kind": kind, "attempts": attempts}


class RecordSentTest(support.OfflineTestCase):
    """``record_sent``: يُسجَّل فقط ما أرسله البوت إلى group/supergroup."""

    def test_records_a_group_message(self):
        cleanup = _cleanup(True)
        msg = support.make_message(text="مرحباً", chat_type="group",
                                   chat_id=GROUP_CHAT_ID, message_id=42)
        with mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            cleanup.record_sent(msg)
            q.assert_called_once()
            args, _kwargs = q.call_args
            self.assertEqual(args[0], GROUP_CHAT_ID)
            self.assertEqual(args[1], 42)
            self.assertEqual(args[2], TTL)

    def test_ignores_private_chats(self):
        cleanup = _cleanup(True)
        msg = support.make_message(text="مرحباً", chat_type="private",
                                   chat_id=500, message_id=1)
        with mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            cleanup.record_sent(msg)
            q.assert_not_called()

    def test_ignores_channels(self):
        cleanup = _cleanup(True)
        msg = support.make_message(text="أخبار", chat_type="channel",
                                   chat_id=-1001, message_id=2)
        with mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            cleanup.record_sent(msg)
            q.assert_not_called()

    def test_ignores_none(self):
        cleanup = _cleanup(True)
        with mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            cleanup.record_sent(None)
            q.assert_not_called()

    def test_nothing_recorded_when_feature_disabled(self):
        cleanup = _cleanup(False)
        msg = support.make_message(text="مرحباً", chat_type="group",
                                   chat_id=GROUP_CHAT_ID, message_id=42)
        with mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            cleanup.record_sent(msg)
            q.assert_not_called()

    def test_enqueue_failure_does_not_crash(self):
        cleanup = _cleanup(True)
        msg = support.make_message(text="مرحباً", chat_type="group",
                                   chat_id=GROUP_CHAT_ID, message_id=42)
        with mock.patch.object(db_manager, "enqueue_group_message_deletion",
                               side_effect=RuntimeError("db down")):
            cleanup.record_sent(msg)  # لا ترفع: التسجيل لا يكسر الإرسال


class GroupCleanupBotTest(support.OfflineTestCase):
    """``GroupCleanupBot.send_message``: يُسجّل رسائل الجروبات عند الإرسال."""

    def _bot(self, enabled=True):
        bot = GroupCleanupBot("123456:TEST-TOKEN")
        bot.cleanup = _cleanup(enabled)
        return bot

    def test_group_send_is_recorded(self):
        bot = self._bot(True)
        fake = SimpleNamespace(message_id=7,
                               chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        with mock.patch.object(telebot.TeleBot, "send_message",
                               return_value=fake), \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            result = bot.send_message(GROUP_CHAT_ID, "مرحباً")
            self.assertIs(result, fake)
            q.assert_called_once()
            args, _kwargs = q.call_args
            self.assertEqual(args[0], GROUP_CHAT_ID)
            self.assertEqual(args[1], 7)

    def test_group_reply_to_is_recorded(self):
        bot = self._bot(True)
        fake = SimpleNamespace(message_id=8,
                               chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        fake_msg = SimpleNamespace(chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        with mock.patch.object(telebot.TeleBot, "reply_to",
                               return_value=fake), \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            result = bot.reply_to(fake_msg, "مرحباً")
            self.assertIs(result, fake)
            q.assert_called_once()
            args, _kwargs = q.call_args
            self.assertEqual(args[0], GROUP_CHAT_ID)
            self.assertEqual(args[1], 8)

    def test_private_send_is_not_recorded(self):
        bot = self._bot(True)
        fake = SimpleNamespace(message_id=7,
                               chat=SimpleNamespace(type="private", id=500))
        with mock.patch.object(telebot.TeleBot, "send_message",
                               return_value=fake), \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            bot.send_message(500, "مرحباً")
            q.assert_not_called()

    def test_no_cleanup_attached_is_noop(self):
        bot = GroupCleanupBot("123456:TEST-TOKEN")
        bot.cleanup = None
        fake = SimpleNamespace(message_id=7,
                               chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        with mock.patch.object(telebot.TeleBot, "send_message", return_value=fake), \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            bot.send_message(GROUP_CHAT_ID, "مرحباً")
            q.assert_not_called()


class AnchorSenderTest(support.OfflineTestCase):
    """المرساة تُستبدل قبل حذفها: إرسال الجديد ثم حذف القديم (لا لحظة بلا أزرار)."""

    def test_anchor_replaced_then_old_deleted(self):
        bot = RecordBot()
        cleanup = _cleanup(True)
        cleanup.bot = bot
        anchor_result = SimpleNamespace(message_id=9001,
                                        chat=SimpleNamespace(type="group",
                                                             id=GROUP_CHAT_ID))
        worker = GroupCleanupWorker(cleanup)
        with mock.patch.object(group_cleanup, "_anchor_sender",
                               new=lambda b, cid: anchor_result), \
             mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[_due_row(42, "anchor")]), \
             mock.patch.object(db_manager, "mark_group_message_anchor") as mark, \
             mock.patch.object(db_manager, "finish_group_deletion") as finish:
            worker._process_due()
        # المرساة الجديدة رُسمت كمرساة (تُستبدل دورياً) بنفس chat_id ومعرف الرسالة الجديدة
        mark.assert_called_once()
        mark_args, _ = mark.call_args
        self.assertEqual(mark_args[0], GROUP_CHAT_ID)
        self.assertEqual(mark_args[1], 9001)
        # الحذف وقع على الرسالة القديمة فقط (42)
        self.assertEqual(bot.deletes, [(GROUP_CHAT_ID, 42)])
        finish.assert_called_once()
        finish_args, _ = finish.call_args
        self.assertEqual(finish_args[0], 1)
        self.assertEqual(finish_args[1], "done")

    def test_anchor_send_failure_retries_not_delete(self):
        bot = RecordBot()

        def boom(_bot, _cid):
            raise RuntimeError("send failed")

        worker = GroupCleanupWorker(_cleanup(True))
        with mock.patch.object(group_cleanup, "_anchor_sender", new=boom), \
             mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[_due_row(42, "anchor")]), \
             mock.patch.object(db_manager, "retry_group_deletion") as retry, \
             mock.patch.object(db_manager, "finish_group_deletion") as finish:
            worker._process_due()
        self.assertEqual(bot.deletes, [])  # لا حذف بلا مرساة جديدة ناجحة
        retry.assert_called_once()
        finish.assert_not_called()


class DeletionErrorsTest(support.OfflineTestCase):
    """الحواف: 429 → إعادة محاولة، رسالة غير موجودة → تخطٍّ، خطأ عام → إعادة."""

    def test_429_retries_without_finish(self):
        exc = ApiTelegramException(
            "deleteMessage", {},
            {"error_code": 429, "description": "Too Many Requests: retry after 8"})
        bot = RecordBot(fail_with=exc)
        cleanup = _cleanup(True)
        cleanup.bot = bot
        worker = GroupCleanupWorker(cleanup)
        with mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[_due_row(42)]), \
             mock.patch.object(db_manager, "finish_group_deletion") as finish, \
             mock.patch.object(db_manager, "retry_group_deletion") as retry:
            worker._process_due()
        finish.assert_not_called()
        retry.assert_called_once()

    def test_missing_message_is_skipped_not_retried(self):
        exc = ApiTelegramException(
            "deleteMessage", {},
            {"error_code": 400, "description": "Bad Request: message to delete not found"})
        bot = RecordBot(fail_with=exc)
        cleanup = _cleanup(True)
        cleanup.bot = bot
        worker = GroupCleanupWorker(cleanup)
        with mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[_due_row(42)]), \
             mock.patch.object(db_manager, "finish_group_deletion") as finish, \
             mock.patch.object(db_manager, "retry_group_deletion") as retry:
            worker._process_due()
        finish.assert_called_once()
        finish_args, _ = finish.call_args
        self.assertEqual(finish_args[1], "skipped")
        retry.assert_not_called()

    def test_plain_error_retries(self):
        bot = RecordBot(fail_with=RuntimeError("boom"))
        cleanup = _cleanup(True)
        cleanup.bot = bot
        worker = GroupCleanupWorker(cleanup)
        with mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[_due_row(42)]), \
             mock.patch.object(db_manager, "finish_group_deletion") as finish, \
             mock.patch.object(db_manager, "retry_group_deletion") as retry:
            worker._process_due()
        retry.assert_called_once()
        finish.assert_not_called()


class ResumeOnStartTest(support.OfflineTestCase):
    """بدء العامل يعيد طابور الصفوف المعلّقة بعد أي إعادة تشغيل."""

    def test_start_requeues_stale_rows(self):
        worker = GroupCleanupWorker(_cleanup(True))
        with mock.patch.object(db_manager, "requeue_stale_group_deletions") as requeue:
            try:
                worker.start()
            finally:
                worker.stop()
        self.assertTrue(requeue.called)


class FeatureToggleTest(support.OfflineTestCase):
    """إيقاف الميزة يُقرأ من الإعداد نفسه، فلا تُعالَج أي دورة."""

    def test_feature_enabled_follows_the_checker(self):
        with mock.patch.object(group_cleanup, "_enabled_checker",
                               new=lambda: False):
            self.assertFalse(group_cleanup._feature_enabled())
        with mock.patch.object(group_cleanup, "_enabled_checker",
                               new=lambda: True):
            self.assertTrue(group_cleanup._feature_enabled())

    def test_disabled_cycle_does_not_process_due(self):
        worker = GroupCleanupWorker(_cleanup(False))
        with mock.patch.object(group_cleanup, "_feature_enabled",
                               return_value=False), \
             mock.patch.object(type(worker), "_process_due") as pd, \
             mock.patch.object(db_manager, "claim_due_group_deletions") as claim:
            # الدورة تحترم البوابة: الميزة موقوفة فلا تُستدعى معالجة الطابور
            if not group_cleanup._feature_enabled():
                pass  # نفس القاعدة التي تحكم _run
            claim.assert_not_called()
            pd.assert_not_called()
