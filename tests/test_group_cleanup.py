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


class StatefulCleanupQueue:
    """طابور حالة حتمي يحاكي انتقالات الطابور والمعاملة الفعلية."""

    def __init__(self, rows):
        self.rows = {row['id']: dict(row) for row in rows}
        self.next_id = max(self.rows, default=0) + 1
        self.sent = []
        self.cycle = 0
        self.fail_finish = False
        self.fail_retry = False

    def claim_due_group_deletions(self, limit=25):
        due = []
        for row in sorted(self.rows.values(), key=lambda item: item['id']):
            if (row['status'] == 'pending' and row.get('kind') != 'anchor'
                    and row.get('delete_at', 0) <= 0 and len(due) < limit):
                row['status'] = 'deleting'
                row['claim_token'] = f"token-{row['id']}-{self.cycle}"
                due.append(dict(row))
        self.cycle += 1
        return due

    def requeue_stale_group_deletions(self, lease_seconds=300):
        for row in self.rows.values():
            if row['status'] == 'deleting' and row.get('expired'):
                row['status'] = 'pending'
                row['claim_token'] = None
                row['expired'] = False

    def retry_group_deletion(self, row_id, delay, error, claim_token=None):
        if self.fail_retry:
            raise RuntimeError("retry write failed")
        row = self.rows[row_id]
        if claim_token is not None and row.get('claim_token') != claim_token:
            return False
        row['status'] = 'pending'
        row['claim_token'] = None
        row['attempts'] = int(row.get('attempts', 0)) + 1
        row['delete_at'] = 0
        row['last_error'] = error
        return True

    def finish_group_deletion(self, row_id, status, error=None, claim_token=None):
        if self.fail_finish:
            raise RuntimeError("finish write failed")
        row = self.rows[row_id]
        if claim_token is not None and row.get('claim_token') != claim_token:
            return False
        row['status'] = status
        row['claim_token'] = None
        row['last_error'] = error
        return True

    def enqueue_group_message_deletion(self, chat_id, message_id, delay, kind='message'):
        for row in self.rows.values():
            if row['chat_id'] == chat_id and row['message_id'] == message_id:
                return row['id']
        row = {'id': self.next_id, 'chat_id': chat_id, 'message_id': message_id,
               'kind': kind, 'status': 'pending', 'attempts': 0,
               'delete_at': 0, 'claim_token': None}
        self.next_id += 1
        self.rows[row['id']] = row
        return row['id']

    def normalize_group_anchors(self):
        active = [row for row in self.rows.values()
                  if row.get('kind') == 'anchor'
                  and row.get('status') in ('pending', 'deleting', 'protected')]
        by_chat = {}
        for row in active:
            by_chat.setdefault(row['chat_id'], []).append(row)
        for chat_rows in by_chat.values():
            latest = max(chat_rows, key=lambda item: (item['message_id'], item['id']))
            for row in chat_rows:
                if row is latest:
                    row['kind'] = 'anchor'
                    row['status'] = 'protected'
                    row['claim_token'] = None
                else:
                    row['kind'] = 'message'
                    row['status'] = 'pending'
                    row['delete_at'] = 0
                    row['claim_token'] = None
        return True

    def retire_group_message_anchors(self):
        for row in self.rows.values():
            if (row['chat_id'] < 0 and row['kind'] == 'anchor'
                    and row['status'] in ('pending', 'deleting', 'protected')):
                row.update(kind='message', status='pending', claim_token=None)
        return True

    def mark_group_message_anchor(self, chat_id, message_id, delay_seconds):
        for row in self.rows.values():
            if row['chat_id'] == chat_id and row['message_id'] == message_id:
                if row.get('kind') == 'anchor' and row.get('status') == 'protected':
                    return True
                if row.get('status') in ('cancelled', 'done', 'skipped'):
                    return True
                if row.get('kind') != 'anchor':
                    if row.get('status') != 'pending':
                        return True
        active = [row for row in self.rows.values()
                  if row['chat_id'] == chat_id and row.get('kind') == 'anchor'
                  and row.get('status') in ('pending', 'deleting', 'protected')]
        current = max(active, key=lambda item: (item['message_id'], item['id'])) if active else None
        if current and current['message_id'] > message_id:
            return True
        for row in active:
            row['kind'] = 'message'
            row['status'] = 'pending'
            row['delete_at'] = 0
            row['claim_token'] = None
        row = next((item for item in self.rows.values()
                    if item['chat_id'] == chat_id and item['message_id'] == message_id), None)
        if row is None:
            row = {'id': self.next_id, 'chat_id': chat_id, 'message_id': message_id,
                   'kind': 'anchor', 'status': 'protected', 'attempts': 0,
                   'delete_at': delay_seconds, 'claim_token': None}
            self.next_id += 1
            self.rows[row['id']] = row
        else:
            row['kind'] = 'anchor'
            row['status'] = 'protected'
            row['claim_token'] = None
        return True


class StatefulCleanupDb:
    """Small stateful SQL fake for the production enqueue/mark functions."""

    def __init__(self, rows=None):
        self.rows = [dict(row) for row in (rows or [])]
        self.next_id = max((row['id'] for row in self.rows), default=0) + 1
        self.connection = self._Connection(self)

    class _Cursor:
        def __init__(self, connection):
            self.connection = connection
            self.rows = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            self.connection.calls.append((text, params))
            if "ON CONFLICT (chat_id, message_id) DO UPDATE SET" in text:
                chat_id, message_id = params[0], params[1]
                row = next((item for item in self.connection.db.rows
                            if item['chat_id'] == chat_id and item['message_id'] == message_id), None)
                if row is None:
                    row = {'id': self.connection.db.next_id, 'chat_id': chat_id,
                           'message_id': message_id, 'attempts': 0}
                    self.connection.db.next_id += 1
                    self.connection.db.rows.append(row)
                row.update(kind='anchor', status='protected', delete_at=0,
                           claimed_at=None, claim_token=None, last_error=None)
                self.rows = []
                return
            if "INSERT INTO group_message_cleanup" in text:
                chat_id, message_id, kind = params[0], params[1], params[2]
                if not any(row['chat_id'] == chat_id and row['message_id'] == message_id
                           for row in self.connection.db.rows):
                    row = {'id': self.connection.db.next_id, 'chat_id': chat_id,
                           'message_id': message_id, 'kind': kind,
                           'status': 'pending', 'attempts': 0,
                           'delete_at': 0, 'claimed_at': None, 'claim_token': None}
                    self.connection.db.next_id += 1
                    self.connection.db.rows.append(row)
                self.rows = [dict(row) for row in self.connection.db.rows
                             if row['chat_id'] == chat_id and row['message_id'] == message_id]
                return
            if "SELECT id FROM group_message_cleanup" in text:
                chat_id, message_id = params
                self.rows = [dict(row) for row in self.connection.db.rows
                             if row['chat_id'] == chat_id and row['message_id'] == message_id]
                return
            if "SELECT id, message_id, kind, status" in text:
                chat_id, message_id = params
                self.rows = [dict(row) for row in self.connection.db.rows
                             if row['chat_id'] == chat_id and row['message_id'] == message_id]
                return
            if "SELECT id, message_id FROM group_message_cleanup" in text:
                chat_id = params[0]
                active = [row for row in self.connection.db.rows
                          if row['chat_id'] == chat_id and row['kind'] == 'anchor'
                          and row['status'] in ('pending', 'deleting', 'protected')]
                active.sort(key=lambda row: (row['message_id'], row['id']), reverse=True)
                self.rows = [dict(active[0])] if active else []
                return
            if "ON CONFLICT (chat_id, message_id) DO UPDATE SET" in text:
                chat_id, message_id = params[0], params[1]
                row = next((item for item in self.connection.db.rows
                            if item['chat_id'] == chat_id and item['message_id'] == message_id), None)
                if row is None:
                    row = {'id': self.connection.db.next_id, 'chat_id': chat_id,
                           'message_id': message_id, 'attempts': 0}
                    self.connection.db.next_id += 1
                    self.connection.db.rows.append(row)
                row.update(kind='anchor', status='protected', delete_at=0,
                           claimed_at=None, claim_token=None, last_error=None)
                self.rows = []
                return
            if "SET kind = 'message', status = 'pending'" in text:
                chat_id = params[0]
                if "message_id = %s AND id <> %s" in text:
                    message_id, excluded = params[1], params[2]
                    targets = [row for row in self.connection.db.rows
                               if row['chat_id'] == chat_id and row['message_id'] == message_id
                               and row['id'] != excluded]
                else:
                    excluded = None
                    targets = [row for row in self.connection.db.rows
                               if row['chat_id'] == chat_id and row['kind'] == 'anchor'
                               and row['status'] in ('pending', 'deleting', 'protected')
                               and row['id'] != excluded]
                for row in targets:
                    row.update(kind='message', status='pending', delete_at=0,
                               claimed_at=None, claim_token=None, last_error=None)
                self.rows = []
                return
            self.rows = []

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return list(self.rows)

    class _Connection:
        def __init__(self, db):
            self.db = db
            self.calls = []
            self.committed = 0

        def cursor(self, cursor_factory=None):
            return StatefulCleanupDb._Cursor(self)

        def commit(self):
            self.committed += 1

        def rollback(self):
            pass

    def claim_due_group_deletions(self, limit=25):
        due = []
        for row in sorted(self.rows, key=lambda item: item['id']):
            if (row['status'] == 'pending' and row['kind'] != 'anchor'
                    and len(due) < limit):
                row['status'] = 'deleting'
                row['claim_token'] = f"token-{row['id']}"
                due.append(dict(row))
        return due

    def finish_group_deletion(self, row_id, status, error=None, claim_token=None):
        row = next(item for item in self.rows if item['id'] == row_id)
        if claim_token is not None and row.get('claim_token') != claim_token:
            return False
        row['status'] = status
        row['claim_token'] = None
        return True

    def normalize_group_anchors(self):
        active_anchors = [row for row in self.rows
                          if row['kind'] == 'anchor'
                          and row['status'] in ('pending', 'deleting', 'protected')]
        active_anchors.sort(key=lambda row: (row['chat_id'], row['message_id'], row['id']))
        latest_by_chat = {}
        for row in active_anchors:
            latest_by_chat[row['chat_id']] = row
        for row in active_anchors:
            if latest_by_chat[row['chat_id']] is row:
                row.update(kind='anchor', status='protected', claimed_at=None,
                           claim_token=None, last_error=None)
            else:
                row.update(kind='message', status='pending', delete_at=0,
                           claimed_at=None, claim_token=None, last_error=None)
        return True

    def retire_group_message_anchors(self):
        for row in self.rows:
            if (row['chat_id'] < 0 and row['kind'] == 'anchor'
                    and row['status'] in ('pending', 'deleting', 'protected')):
                row.update(kind='message', status='pending', claim_token=None)
        return True

    def requeue_stale_group_deletions(self, lease_seconds=300):
        return True

    def purge_finished_group_deletions(self, days=7):
        return True

    def connect(self):
        return _ConnectionContext(self.connection)


class _ConnectionContext:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *_args):
        return False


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

    def test_real_welcome_enqueue_then_mark_keeps_normal_cleanup(self):
        bot = self._bot(True)
        fake = SimpleNamespace(message_id=7,
                               chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        db = StatefulCleanupDb()
        original = db_manager.get_db_connection
        db_manager.get_db_connection = db.connect
        try:
            with mock.patch.object(telebot.TeleBot, "send_message", return_value=fake):
                bot.send_message(GROUP_CHAT_ID, "مرحباً")
            row = db.rows[0]
            self.assertEqual((row['kind'], row['status']), ('message', 'pending'))
            bot.cleanup.mark_anchor(GROUP_CHAT_ID, fake.message_id)
            row = db.rows[0]
            self.assertEqual((row['kind'], row['status']), ('message', 'pending'))
        finally:
            db_manager.get_db_connection = original

    def test_real_welcome_and_legacy_anchor_are_deleted_without_resending(self):
        bot = self._bot(True)
        newer = SimpleNamespace(message_id=8,
                                chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        older = SimpleNamespace(message_id=7,
                                chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        db = StatefulCleanupDb([
            {'id': 1, 'chat_id': GROUP_CHAT_ID, 'message_id': older.message_id,
             'kind': 'anchor', 'status': 'protected', 'attempts': 0,
             'delete_at': 0, 'claimed_at': None, 'claim_token': None},
        ])
        original = db_manager.get_db_connection
        db_manager.get_db_connection = db.connect
        try:
            with mock.patch.object(telebot.TeleBot, "send_message", return_value=newer):
                bot.send_message(GROUP_CHAT_ID, "مرحباً")
            bot.cleanup.mark_anchor(GROUP_CHAT_ID, newer.message_id)
            rows = {row['message_id']: row for row in db.rows}
            self.assertEqual((rows[8]['kind'], rows[8]['status']), ('message', 'pending'))
            self.assertEqual((rows[7]['kind'], rows[7]['status']), ('anchor', 'protected'))

            cleanup = _cleanup(True)
            cleanup.bot = RecordBot()
            worker = GroupCleanupWorker(cleanup)
            with mock.patch.multiple(
                    db_manager,
                    retire_group_message_anchors=db.retire_group_message_anchors,
                    requeue_stale_group_deletions=db.requeue_stale_group_deletions,
                    claim_due_group_deletions=db.claim_due_group_deletions,
                    finish_group_deletion=db.finish_group_deletion,
                    purge_finished_group_deletions=db.purge_finished_group_deletions):
                worker._run_once()
                worker._run_once()
            self.assertEqual(cleanup.bot.deletes, [(GROUP_CHAT_ID, older.message_id),
                                                 (GROUP_CHAT_ID, newer.message_id)])
            self.assertEqual(cleanup.bot.sent, [])
            rows = {row['message_id']: row for row in db.rows}
            self.assertEqual((rows[8]['kind'], rows[8]['status']), ('message', 'done'))
        finally:
            db_manager.get_db_connection = original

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

    def test_real_reply_to_records_once_through_send_message(self):
        bot = self._bot(True)
        fake = SimpleNamespace(message_id=8,
                               chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        fake_msg = SimpleNamespace(
            message_id=7, chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        with mock.patch.object(telebot.TeleBot, "send_message",
                               return_value=fake) as send, \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            result = bot.reply_to(fake_msg, "مرحباً")
            self.assertIs(result, fake)
            send.assert_called_once()
            q.assert_called_once()
            args, _kwargs = q.call_args
            self.assertEqual(args[0], GROUP_CHAT_ID)
            self.assertEqual(args[1], 8)

    def test_copy_message_uses_get_chat_for_real_message_id(self):
        bot = self._bot(True)
        copied = telebot.types.MessageID(9)
        chat = SimpleNamespace(type="group", id=GROUP_CHAT_ID)
        with mock.patch.object(telebot.TeleBot, "copy_message",
                               return_value=copied), \
             mock.patch.object(bot, "get_chat", return_value=chat) as get_chat, \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            result = bot.copy_message(GROUP_CHAT_ID, 12, 34)
            self.assertIs(result, copied)
            get_chat.assert_called_once_with(GROUP_CHAT_ID)
            q.assert_called_once()
            args, _kwargs = q.call_args
            self.assertEqual(args[0], GROUP_CHAT_ID)
            self.assertEqual(args[1], 9)

    def test_copy_message_to_private_chat_is_not_recorded(self):
        bot = self._bot(True)
        copied = telebot.types.MessageID(9)
        chat = SimpleNamespace(type="private", id=500)
        with mock.patch.object(telebot.TeleBot, "copy_message",
                               return_value=copied), \
             mock.patch.object(bot, "get_chat", return_value=chat), \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            bot.copy_message(500, 12, 34)
            q.assert_not_called()

    def test_unknown_feature_state_prevents_cleanup_recording(self):
        bot = self._bot(True)
        group_cleanup.set_enabled_checker(lambda: None)
        fake = SimpleNamespace(message_id=7,
                               chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        with mock.patch.object(telebot.TeleBot, "send_message", return_value=fake), \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            bot.send_message(GROUP_CHAT_ID, "مرحباً")
            q.assert_not_called()

    def test_unavailable_feature_state_prevents_cleanup_recording(self):
        bot = self._bot(True)

        def unavailable():
            raise RuntimeError("db down")

        group_cleanup.set_enabled_checker(unavailable)
        fake = SimpleNamespace(message_id=7,
                               chat=SimpleNamespace(type="group", id=GROUP_CHAT_ID))
        with mock.patch.object(telebot.TeleBot, "send_message", return_value=fake), \
             mock.patch.object(db_manager, "enqueue_group_message_deletion") as q:
            bot.send_message(GROUP_CHAT_ID, "مرحباً")
            q.assert_not_called()

    def test_anchor_marking_now_uses_ordinary_message_cleanup(self):
        cleanup = _cleanup(True)
        with mock.patch.object(db_manager, "enqueue_group_message_deletion",
                               return_value=True) as mark:
            cleanup.mark_anchor(GROUP_CHAT_ID, 9001)
        mark.assert_called_once_with(GROUP_CHAT_ID, 9001, TTL)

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


class AnchorProtectionTest(support.OfflineTestCase):
    """المرساة محمية: العامل لا يحذفها ولا يرسل ترحيباً تلقائياً."""

    def test_unexpected_anchor_is_retired_before_normal_claim_without_sending(self):
        bot = RecordBot()
        cleanup = _cleanup(True)
        cleanup.bot = bot
        worker = GroupCleanupWorker(cleanup)
        with mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[_due_row(42, "anchor")]), \
             mock.patch.object(db_manager, "retire_group_message_anchors") as normalize, \
             mock.patch.object(db_manager, "finish_group_deletion") as finish:
            worker._process_due()
        normalize.assert_called_once_with()
        self.assertEqual(bot.deletes, [])
        finish.assert_not_called()

    def test_ordinary_bot_message_is_still_deleted(self):
        bot = RecordBot()
        cleanup = _cleanup(True)
        cleanup.bot = bot
        worker = GroupCleanupWorker(cleanup)
        with mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[_due_row(42, "message")]), \
             mock.patch.object(db_manager, "finish_group_deletion") as finish:
            worker._process_due()
        self.assertEqual(bot.deletes, [(GROUP_CHAT_ID, 42)])
        finish.assert_called_once_with(1, "done", claim_token=None)

class StatefulQueueTest(support.OfflineTestCase):
    """دورات حتمية تثبت عدم وجود إرسال دوري مع بقاء تنظيف الرسائل."""

    def _worker(self, queue, bot):
        cleanup = _cleanup(True)
        cleanup.bot = bot
        return GroupCleanupWorker(cleanup)

    def _patch_queue(self, queue):
        return mock.patch.multiple(
            db_manager,
            claim_due_group_deletions=queue.claim_due_group_deletions,
            requeue_stale_group_deletions=queue.requeue_stale_group_deletions,
            retry_group_deletion=queue.retry_group_deletion,
            finish_group_deletion=queue.finish_group_deletion,
            enqueue_group_message_deletion=queue.enqueue_group_message_deletion,
            earliest_group_deletion_at=lambda: None,
            retire_group_message_anchors=queue.retire_group_message_anchors,
            mark_group_message_anchor=queue.mark_group_message_anchor,
        )

    def test_three_cycles_and_restart_delete_all_legacy_anchors_once(self):
        queue = StatefulCleanupQueue([
            {'id': 1, 'chat_id': GROUP_CHAT_ID, 'message_id': 41,
             'kind': 'anchor', 'status': 'pending', 'attempts': 0,
             'delete_at': 0, 'claim_token': None},
            {'id': 2, 'chat_id': GROUP_CHAT_ID, 'message_id': 42,
             'kind': 'anchor', 'status': 'deleting', 'attempts': 0,
             'delete_at': 0, 'claim_token': 'legacy'},
        ])
        bot = RecordBot()
        worker = self._worker(queue, bot)
        with self._patch_queue(queue):
            worker._run_once()
            worker._run_once()
            worker._run_once()
            restarted = self._worker(queue, bot)
            restarted._run_once()
        self.assertEqual(bot.deletes, [(GROUP_CHAT_ID, 41), (GROUP_CHAT_ID, 42)])
        self.assertEqual(queue.rows[1]['status'], 'done')
        self.assertEqual(queue.rows[1]['kind'], 'message')
        self.assertEqual(queue.rows[2]['status'], 'done')
        self.assertEqual(queue.rows[2]['kind'], 'message')

    def test_retirement_failure_recovers_next_cycle_without_resending(self):
        queue = StatefulCleanupQueue([
            {'id': 1, 'chat_id': GROUP_CHAT_ID, 'message_id': 41,
             'kind': 'anchor', 'status': 'pending', 'attempts': 0,
             'delete_at': 0, 'claim_token': None},
            {'id': 2, 'chat_id': GROUP_CHAT_ID, 'message_id': 42,
             'kind': 'anchor', 'status': 'deleting', 'attempts': 0,
             'delete_at': 0, 'claim_token': 'legacy'},
        ])
        bot = RecordBot()
        worker = self._worker(queue, bot)
        original_normalize = queue.retire_group_message_anchors
        calls = []

        def normalize_with_one_failure():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('db down')
            return original_normalize()

        with mock.patch.object(queue, 'retire_group_message_anchors',
                               side_effect=normalize_with_one_failure), \
             self._patch_queue(queue):
            worker._run_once()
            self.assertEqual(bot.deletes, [])
            worker._run_once()
        self.assertEqual(bot.deletes, [(GROUP_CHAT_ID, 41), (GROUP_CHAT_ID, 42)])
        self.assertEqual(queue.rows[2]['status'], 'done')

    def test_disabled_then_enabled_keeps_cancelled_ordinary_rows_cancelled(self):
        queue = StatefulCleanupQueue([
            {'id': 1, 'chat_id': GROUP_CHAT_ID, 'message_id': 41,
             'kind': 'message', 'status': 'cancelled', 'attempts': 0,
             'delete_at': 0, 'claim_token': None},
        ])
        bot = RecordBot()
        worker = self._worker(queue, bot)
        with self._patch_queue(queue):
            worker._run_once()
            worker._run_once()
        self.assertEqual(queue.rows[1]['status'], 'cancelled')
        self.assertEqual(bot.deletes, [])

    def test_delayed_older_start_does_not_demote_newest_anchor(self):
        queue = StatefulCleanupQueue([
            {'id': 1, 'chat_id': GROUP_CHAT_ID, 'message_id': 42,
             'kind': 'anchor', 'status': 'protected', 'attempts': 0,
             'delete_at': 0, 'claim_token': None},
        ])
        queue.mark_group_message_anchor(GROUP_CHAT_ID, 41, TTL)
        self.assertEqual(queue.rows[1]['status'], 'protected')
        self.assertEqual(queue.rows[1]['message_id'], 42)

    def test_repeated_same_mark_is_idempotent(self):
        queue = StatefulCleanupQueue([
            {'id': 1, 'chat_id': GROUP_CHAT_ID, 'message_id': 42,
             'kind': 'anchor', 'status': 'protected', 'attempts': 0,
             'delete_at': 0, 'claim_token': None},
        ])
        queue.mark_group_message_anchor(GROUP_CHAT_ID, 42, TTL)
        queue.mark_group_message_anchor(GROUP_CHAT_ID, 42, TTL)
        self.assertEqual(queue.rows[1]['status'], 'protected')
        self.assertEqual(len(queue.rows), 1)

    def test_ordinary_message_retry_then_success_still_deletes(self):
        queue = StatefulCleanupQueue([
            {'id': 1, 'chat_id': GROUP_CHAT_ID, 'message_id': 42,
             'kind': 'message', 'status': 'pending', 'attempts': 0,
             'delete_at': 0, 'claim_token': None},
        ])
        bot = RecordBot()
        worker = self._worker(queue, bot)
        attempts = []

        def delete_message(chat_id, message_id):
            attempts.append((chat_id, message_id))
            if len(attempts) == 1:
                raise RuntimeError("temporary delete failure")

        bot.delete_message = delete_message
        with self._patch_queue(queue):
            worker._run_once()
            self.assertEqual(queue.rows[1]['status'], 'pending')
            worker._run_once()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(queue.rows[1]['status'], 'done')

class DeletionErrorsTest(support.OfflineTestCase):
    """الحواف: 429 → إعادة محاولة، رسالة غير موجودة → تخطٍّ، خطأ عام → إعادة."""

    def test_429_retries_without_finish(self):
        exc = ApiTelegramException(
            "deleteMessage", {},
            {"error_code": 429, "description": "Too Many Requests: retry after 8",
             "parameters": {"retry_after": 8}})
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
        retry.assert_called_once_with(1, 8, "429", claim_token=None)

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
        with mock.patch.object(db_manager, "retire_group_message_anchors"), \
             mock.patch.object(db_manager, "requeue_stale_group_deletions") as requeue:
            try:
                worker.start()
            finally:
                worker.stop()
        requeue.assert_called_once_with(lease_seconds=300)

    def test_claim_uses_lease_so_another_worker_cannot_repeat_a_claim(self):
        """حجز الصف له مدة؛ عامل آخر لا يلتقط الصف نفسه فوراً."""
        worker = GroupCleanupWorker(_cleanup(True))
        with mock.patch.object(db_manager, "claim_due_group_deletions",
                               return_value=[]) as claim:
            worker._process_due()
        claim.assert_called_once_with(limit=25)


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
            worker._run_once()
            claim.assert_not_called()
            pd.assert_not_called()

    def test_disabling_feature_cancels_pending_cleanup_rows(self):
        """إيقاف الميزة يلغي الطابور المعلّق حتى لا يُحذف عند إعادة التشغيل."""
        from handlers import admin_handlers
        call = SimpleNamespace(id="42", message=SimpleNamespace(
            chat=SimpleNamespace(id=support.ADMIN_ID),
            message_id=99))
        with mock.patch.object(admin_handlers, "group_menu_autodelete_enabled",
                               return_value=True), \
             mock.patch.object(admin_handlers, "set_group_menu_autodelete",
                               return_value=True), \
             mock.patch.object(db_manager, "cancel_pending_group_deletions") as cancel:
            self.assertTrue(admin_handlers.toggle_group_menu_autodelete(
                SimpleNamespace(answer_callback_query=lambda *a, **k: None,
                                edit_message_reply_markup=lambda *a, **k: None),
                call))
        cancel.assert_called_once()
