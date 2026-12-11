"""انحدارات تدقيق قاعدة البيانات: حذف مشترك ذرّي + ترقيم تعليقات مستقر.

أوفلاين بالكامل: لا PostgreSQL ولا Telegram. الاختبارات تُنفّذ الدوال الحقيقية من
ملف المصدر على اتصال/مؤشر وهميين يسجّلان كل عبارة وكل التزام/تراجع، فلا يكفي أن
يُستدعى مساعد وهمي (اختبارات أخرى تترك ``execute_query`` مُستبدلاً فيبقى الربط
الصريح ضرورياً هنا).
"""

import support  # noqa: F401  (يحجب telebot HTTP وpsycopg2 قبل استيراد الإنتاج)

import contextlib
import importlib.util
import re
import unittest

import psycopg2
from telebot.apihelper import ApiTelegramException

import db_manager
from handlers import admin_broadcast


USER_ID = 424242

# جداول بيانات المستخدم المحذوفة مع حسابه، وقائمة مغلقة عمداً: أي توسّع للحذف
# (تعليقات/أرشيف/تاريخ محادثات) يجب أن يظهر هنا صراحةً.
EXPECTED_DELETED_TABLES = ('user_states', 'user_favorites', 'user_history',
                           'video_ratings', 'user_delivery_preferences', 'series_follows', 'bot_users')


def forbidden_error(description='Forbidden: bot was blocked by the user'):
    return ApiTelegramException('copyMessage', {'ok': False},
                                {'error_code': 403, 'description': description})


def table_of(statement):
    """اسم الجدول في عبارة DELETE مؤلّفة بمُعرّف مهرَّب، للتحقق من القائمة المسموحة."""
    match = re.search(r'DELETE FROM\s+"?([A-Za-z_]+)"?', statement, re.IGNORECASE)
    return match.group(1).lower() if match else None


class RecordingCursor:
    """مؤشر وهمي: يسجّل (العبارة، المعاملات) ويلتزم بنتيجة الحذف المبرمجة."""

    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, query, params=None):
        statement = ' '.join(str(query).split())
        self.conn.statements.append((statement, params))
        if self.conn.fail_statement is not None and self.conn.fail_statement(statement):
            raise psycopg2.OperationalError('forced statement failure')
        normalized = statement.upper()
        if normalized.startswith('DELETE') and 'BOT_USERS' in normalized:
            self._rows = [{'user_id': params[0]}] if self.conn.bot_user_present else []
            self.rowcount = len(self._rows)
        else:
            self.rowcount = 1
        return None

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConnection:
    """اتصال وهمي واحد يسجّل العبارات ويعطّل الالتزام/العبارة عند الطلب."""

    def __init__(self, bot_user_present=True, fail_statement=None, fail_commit=False):
        self.bot_user_present = bot_user_present
        self.fail_statement = fail_statement
        self.fail_commit = fail_commit
        self.statements = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, cursor_factory=None):
        return RecordingCursor(self)

    def commit(self):
        self.commits += 1
        if self.fail_commit:
            raise psycopg2.OperationalError('commit outcome unknown')

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def deleted_tables(self):
        return [table_of(statement) for statement, _params in self.statements
                if statement.upper().startswith('DELETE')]


class FakeConnectionFactory:
    """سياق اتصال وهمي يعدّ السحبات: معاملة واحدة تعني سحباً واحداً فقط."""

    def __init__(self, **conn_options):
        self.connection = FakeConnection(**conn_options)
        self.checkouts = 0

    @contextlib.contextmanager
    def connect(self):
        self.checkouts += 1
        yield self.connection


class DbAuditTestCase(support.OfflineTestCase):
    """يحمّل نسخة حقيقية من ``db_manager`` من الملف ويعزل التزامن الوهمي."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('db_manager_audit_real', db_manager.__file__)
        cls.real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.real)

    def install(self, factory):
        """يستبدل ``get_db_connection`` في النسخة الحقيقية فقط، ويستعيده بعد الاختبار."""
        original = self.real.get_db_connection
        self.real.get_db_connection = factory.connect
        self.addCleanup(setattr, self.real, 'get_db_connection', original)
        return factory

    def bind_real_delete_in_db_manager(self, factory):
        """يربط الدالة الحقيقية في الوحدة الحقيقية ثم يضعها في ``db_manager``.

        هذا ما يقرؤه ``admin_broadcast._delete_user`` عبر ``getattr(db_manager, …)``،
        فلا يُختبر مساعد وهمي بل دالة القاعدة الفعلية.
        """
        self.install(factory)
        saved = db_manager.delete_bot_user
        db_manager.delete_bot_user = self.real.delete_bot_user
        self.addCleanup(setattr, db_manager, 'delete_bot_user', saved)


class DeleteBotUserAtomicityTest(DbAuditTestCase):
    def test_success_is_one_connection_one_commit_and_allowlisted_deletes(self):
        factory = self.install(FakeConnectionFactory())
        self.assertIs(self.real.delete_bot_user(USER_ID), True)
        self.assertEqual(factory.checkouts, 1)
        self.assertEqual(factory.connection.commits, 1)
        self.assertEqual(factory.connection.rollbacks, 0)
        self.assertEqual(factory.connection.deleted_tables(), list(EXPECTED_DELETED_TABLES))

    def test_every_delete_is_parameterized_with_the_user_id(self):
        factory = self.install(FakeConnectionFactory())
        self.real.delete_bot_user(USER_ID)
        deletes = [(statement, params) for statement, params in factory.connection.statements
                   if statement.upper().startswith('DELETE')]
        self.assertEqual([params for _statement, params in deletes],
                         [(USER_ID,)] * len(EXPECTED_DELETED_TABLES))
        self.assertFalse([statement for statement, _params in deletes if str(USER_ID) in statement],
                         'معرّف المستخدم يجب أن يمرّ كمعامل %s لا كنص في العبارة')

    def test_statement_failure_at_each_step_rolls_back_without_commit(self):
        for table in EXPECTED_DELETED_TABLES:
            with self.subTest(table=table):
                factory = self.install(FakeConnectionFactory(
                    fail_statement=lambda statement, target=table: table_of(statement) == target))
                with self.assertRaises(psycopg2.OperationalError):
                    self.real.delete_bot_user(USER_ID)
                self.assertEqual(factory.connection.commits, 0)
                self.assertEqual(factory.connection.rollbacks, 1)
                self.assertEqual(factory.checkouts, 1)

    def test_commit_failure_is_unknown_and_not_replayed(self):
        factory = self.install(FakeConnectionFactory(fail_commit=True))
        with self.assertRaises(self.real.CommitOutcomeUnknown):
            self.real.delete_bot_user(USER_ID)
        self.assertEqual(factory.connection.commits, 1)
        self.assertEqual(factory.connection.rollbacks, 0)
        self.assertEqual(factory.checkouts, 1)
        # لا إعادة تلقائية: كل عبارة حذف نُفّذت مرة واحدة بالضبط.
        self.assertEqual(factory.connection.deleted_tables(), list(EXPECTED_DELETED_TABLES))

    def test_already_absent_user_changes_nothing_and_is_not_reported_true(self):
        factory = self.install(FakeConnectionFactory(bot_user_present=False))
        self.assertIs(self.real.delete_bot_user(USER_ID), False)
        # كل العبارات داخل المعاملة تُلغى: لا التزام، وتراجع واحد.
        self.assertEqual(factory.connection.commits, 0)
        self.assertEqual(factory.connection.rollbacks, 1)
        self.assertEqual(factory.connection.deleted_tables(),
                         list(EXPECTED_DELETED_TABLES))
        # تكرار النداء يبقى بلا التزام (idempotent) وبلا ادّعاء حذف.
        self.assertIs(self.real.delete_bot_user(USER_ID), False)
        self.assertEqual(factory.connection.commits, 0)

    def test_historical_records_are_not_deleted(self):
        factory = self.install(FakeConnectionFactory())
        self.real.delete_bot_user(USER_ID)
        touched = ' '.join(statement for statement, _params in factory.connection.statements).lower()
        for preserved in ('video_comments', 'video_archive', 'video_comment_messages'):
            self.assertNotIn(preserved, touched)


class BroadcastRemovalTruthTest(DbAuditTestCase):
    """``_delete_user`` يقرأ الدالة الحقيقية: النتيجة غير المؤكدة ليست «محذوفاً»."""

    class BlockedBot(support.FakeBot):
        def __init__(self, blocked_ids):
            super().__init__(raise_on=('send_rich_message',))
            self.blocked_ids = set(blocked_ids)
            self.copied = []

        def copy_message(self, chat_id, from_chat_id=None, message_id=None, **kwargs):
            if chat_id in self.blocked_ids:
                raise forbidden_error()
            self.copied.append(chat_id)
            return self._record('copy_message', chat_id, from_chat_id, message_id, **kwargs)

    def broadcast(self, factory):
        self.bind_real_delete_in_db_manager(factory)
        bot = self.BlockedBot({8})
        admin_broadcast.run_broadcast(bot, support.ADMIN_ID, 900, 91, [7, 8],
                                      sleeper=lambda _seconds: None)
        return bot

    def test_confirmed_cleanup_is_counted_as_removed(self):
        factory = FakeConnectionFactory()
        bot = self.broadcast(factory)
        self.assertEqual(factory.connection.commits, 1)
        report = bot.last_text() or ''
        self.assertIn('حُذفوا (حظر/حساب معطّل): 1', report)
        self.assertIn('فشل: 0', report)

    def test_unknown_commit_outcome_is_reported_as_failure(self):
        factory = FakeConnectionFactory(fail_commit=True)
        bot = self.broadcast(factory)
        report = bot.last_text() or ''
        self.assertIn('حُذفوا (حظر/حساب معطّل): 0', report)
        self.assertIn('فشل: 1', report)

    def test_statement_failure_is_reported_as_failure(self):
        factory = FakeConnectionFactory(
            fail_statement=lambda statement: table_of(statement) == 'user_favorites')
        bot = self.broadcast(factory)
        report = bot.last_text() or ''
        self.assertIn('حُذفوا (حظر/حساب معطّل): 0', report)
        self.assertIn('فشل: 1', report)


class CommentPaginationContractTest(DbAuditTestCase):
    """تثبيت عقد SQL: ترتيب حتمي مع الحفاظ على الفلتر والحدّ والإزاحة."""

    def run_query(self, **kwargs):
        factory = self.install(FakeConnectionFactory())
        result = self.real.get_all_comments(**kwargs)
        return factory, result

    def test_order_by_created_at_then_id_tiebreak(self):
        factory, result = self.run_query()
        select_sql, select_params = factory.connection.statements[0]
        self.assertIn('ORDER BY c.created_at DESC, c.id DESC', select_sql)
        self.assertIn('LIMIT %s OFFSET %s', select_sql)
        self.assertNotIn('WHERE', select_sql)
        self.assertEqual(select_params,
                         (db_manager.COMMENTS_PER_PAGE, 0))
        self.assertEqual(len(factory.connection.statements), 2)  # صفحة + عدّاد
        self.assertIsInstance(result, tuple)

    def test_unread_filter_and_page_offset_are_preserved(self):
        factory, _result = self.run_query(page=2, unread_only=True)
        select_sql, select_params = factory.connection.statements[0]
        self.assertIn('WHERE c.is_read = FALSE', select_sql)
        self.assertIn('ORDER BY c.created_at DESC, c.id DESC', select_sql)
        self.assertEqual(select_params,
                         (db_manager.COMMENTS_PER_PAGE, 2 * db_manager.COMMENTS_PER_PAGE))
        count_sql, count_params = factory.connection.statements[1]
        self.assertIn('WHERE c.is_read = FALSE', count_sql)
        self.assertIsNone(count_params)

    def test_both_pages_share_the_same_ordering_clause(self):
        first = self.install(FakeConnectionFactory())
        self.real.get_all_comments(page=0)
        second = self.install(FakeConnectionFactory())
        self.real.get_all_comments(page=1)
        order = lambda factory: re.search(
            r'ORDER BY.*?(?=LIMIT)', factory.connection.statements[0][0]).group(0).strip()
        self.assertEqual(order(first), order(second))


if __name__ == '__main__':
    unittest.main()
