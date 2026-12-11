"""تدقيق التكامل النهائي: أربع بوابات كانت تفشل بصمت + تنظيف اتصالات الإدارة.

النطاق المختبَر (منتج حقيقي، بلا شبكة ولا قاعدة بيانات):
- ``webhook_bot.webhook``: بوابة جهوزية **قبل** فحص السر و**قبل** قراءة الجسم؛
  حالة غير ``ready`` => 503 بلا قراءة حالة وبلا أي استدعاء تيليجرام.
- ``gunicorn_config.post_fork``: فشل ``init_bot`` (قيمة False أو استثناء) قاتل
  للعامل: يُرفع الاستثناء ويُسجَّل نوعه فقط، ولا سجل نجاح ولا ``ready``، مع
  fail-fast واضح لـ ``WEB_CONCURRENCY`` غير الصالح/غير الموجب.
- ``webhook_bot``: كل نطاق من الخمسة التي تفتح اتصالاً خاماً يُغلق المؤشر
  والاتصال في ``finally`` حتى عند الاستثناء (عقد مصدري + مسارات فعلية)، وأجسام
  500 للإدارة صارت عامة ``server_error`` بلا نص استثناء.
- القراءة الصارمة للحالة: ``get_user_state_strict``/``read_state_row_strict``
  ترفع عند خطأ القاعدة، وحارس التدفق المعلّق يفشل مغلقاً ولا يكتب حالة، مع
  إبقاء القارئ المتساهل والمسار العادي كما هما.
- ``miniapp._subscription_ok``: ``(False, [])`` = تعذّر التحقق =>
  ``subscription_check_failed`` 403 بلا إرسال فيديو، و``(False, [قناة])`` =
  ``subscription_required``، والمسار العادي (المفضلة) لا يستشير الاشتراك.

لا يُنفَّذ أي اتصال حقيقي: ``tests/support.py`` يحجب ``psycopg2`` وشبكة
تيليجرام، والبوت/القاعدة/الخيوط بدائل مسجّلة. لا توكينات ولا معرّفات في أي رد
أو سجل مفحوص.
"""

import ast
import hashlib
import hmac
import importlib
import importlib.util
import json
import os
import sys
import threading
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:  # package mode
    from . import support
except ImportError:  # top-level mode
    import support

from flask import Flask

import db_manager
import miniapp
from handlers import admin_flows, helpers
from state_manager import read_state_row, read_state_row_strict

BOT_TOKEN = "123456:FINAL-INTEGRATION-TOKEN"
APP_URL = "https://integration.example.com"
ADMIN_TOKEN = "final-integration-management-token"
# وقت ثابت: initData صالح فقط داخل نافذة INIT_DATA_MAX_AGE (24 ساعة) وحارس الإرسال
# يعتمد على ``miniapp._now`` أيضًا، فنثبّت الساعة بدل الاعتماد على ساعة التشغيل.
NOW = 1_700_000_000
ADMINS = [support.ADMIN_ID]
WEBHOOK_BASE_ENV = {
    "BOT_TOKEN": BOT_TOKEN,
    "DATABASE_URL": "postgresql://user:pass@localhost:5432/db",
    "CHANNEL_ID": "-1001234567890",
    "ADMIN_IDS": str(support.ADMIN_ID),
    "APP_URL": APP_URL,
}
# مفاتيح لا يعزلها ``support.env`` (خارج ENV_KEYS) فنحجبها صراحةً كما في test_webhook
EXTRA_ENV_KEYS = (
    "WEBHOOK_MANAGEMENT_TOKEN", "WEBHOOK_SECRET", "WEBHOOK_DROP_PENDING",
    "MINIAPP_BOT_TOKEN",
)


# ---------------------------------------------------------------------------
# أدوات مشتركة
# ---------------------------------------------------------------------------

def fresh_webhook(**env_values):
    """استيراد ``webhook_bot`` في بيئة معزولة (كما تفعل الاختبارات القائمة)."""
    values = dict(WEBHOOK_BASE_ENV)
    values.update(env_values)
    saved = {key: os.environ.get(key) for key in EXTRA_ENV_KEYS}
    for key in EXTRA_ENV_KEYS:
        os.environ.pop(key, None)
    sys.modules.pop("webhook_bot", None)
    try:
        with support.env(**values):
            return importlib.import_module("webhook_bot")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def message_update(update_id=1, text="/start", user_id=support.MEMBER_ID):
    return {
        "update_id": update_id,
        "message": {
            "message_id": 10,
            "date": 1700000000,
            "text": text,
            "from": {"id": user_id, "is_bot": False, "first_name": "M"},
            "chat": {"id": user_id, "type": "private"},
        },
    }


def operation_error(message="db down"):
    """خطأ من نوع psycopg2 (الاتصال محجوب، النوع نفسه متاح)."""
    import psycopg2
    return psycopg2.OperationalError(message)


class LogRecorder:
    """بديل ``server.log`` يسجّل كل مستوى كنص (بلا سجلات حقيقية)."""

    def __init__(self):
        self.lines = []

    def _record(self, level, message):
        self.lines.append(f"{level} {message}")

    def info(self, message):
        self._record("INFO", message)

    def warning(self, message):
        self._record("WARNING", message)

    def critical(self, message):
        self._record("CRITICAL", message)

    def error(self, message):
        self._record("ERROR", message)

    def text(self):
        return "\n".join(self.lines)


# ---------------------------------------------------------------------------
# 1) بوابة الجهوزية في webhook
# ---------------------------------------------------------------------------

class WebhookReadinessGateTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.module = fresh_webhook()
        self.bot = support.FakeBot()
        self.module.bot = self.bot
        self.module.app.config["TESTING"] = True
        self.client = self.module.app.test_client()
        self.state_calls = []
        # مسار الإنتاج يستدعي state_manager.handle_message على الكائن العام. نضعه
        # في ``__dict__`` الصريح ونمسحه بالكامل عند الاستعادة: استعادة getattr
        # العادية كانت تترك سمة مثيل دائمة تحجب أي تعديل لاحق على الصنف
        # (patch على StateManager.handle_message) فتسجّل الاختبارات التالية صفراً.
        instance = self.module.state_manager
        had_attr = "handle_message" in instance.__dict__
        if had_attr:
            self.addCleanup(setattr, instance, "handle_message",
                            instance.__dict__["handle_message"])
        else:
            self.addCleanup(lambda: instance.__dict__.pop("handle_message", None))
        instance.handle_message = (
            lambda message, bot: self.state_calls.append(message) or False)
        self.webhook_path = f"/bot{BOT_TOKEN}"

    def tearDown(self):
        sys.modules.pop("webhook_bot", None)
        super().tearDown()

    def post(self, payload, **kwargs):
        return self.client.post(self.webhook_path, data=json.dumps(payload),
                                content_type="application/json", **kwargs)

    def assert_no_processing(self):
        self.assertEqual(self.bot.calls, [])
        self.assertEqual(self.state_calls, [])

    def test_uninitialized_worker_answers_503_without_processing(self):
        response = self.post(message_update())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["status"], "not_ready")
        self.assertEqual(response.get_json()["state"], "initializing")
        self.assert_no_processing()

    def test_failed_boot_states_are_503(self):
        for state in ("db_error", "handlers_error", "initializing"):
            with self.subTest(state=state):
                self.module.app.config["READY_STATE"] = state
                response = self.post(message_update())
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.get_json()["state"], state)
        self.assert_no_processing()

    def test_gate_runs_before_authentication_and_body_parsing(self):
        # سر ويبهوك مضبوط: لو فُحصت المصادقة أولاً لكان الرد 403، ولو قُرئ الجسم
        # أولاً لكان 400. البوابة تُعيد 503 قبل الاثنين.
        module = fresh_webhook(WEBHOOK_SECRET="explicit-webhook-secret")
        client = module.app.test_client()
        path = f"/bot{BOT_TOKEN}"
        no_secret = client.post(path, data="not json", content_type="text/plain")
        self.assertEqual(no_secret.status_code, 503)
        wrong_secret = client.post(
            path, data="not json", content_type="text/plain",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
        self.assertEqual(wrong_secret.status_code, 503)
        self.assertEqual(no_secret.get_json()["status"], "not_ready")

    def test_ready_worker_processes_through_the_normal_path(self):
        self.module.app.config["READY_STATE"] = "ready"
        response = self.post(message_update())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"ok": True})
        self.assertEqual(len(self.bot.calls_of("process_new_messages")), 1)
        self.assertEqual(len(self.state_calls), 1)

    def test_ready_worker_keeps_http_exception_statuses(self):
        self.module.app.config["READY_STATE"] = "ready"
        self.assertEqual(
            self.client.post(self.webhook_path, data="not json",
                             content_type="text/plain").status_code, 400)
        self.assertEqual(
            self.client.post(self.webhook_path, data="{broken",
                             content_type="application/json").status_code, 400)
        self.assertEqual(
            self.client.post(self.webhook_path, data="{}",
                             content_type="application/json").status_code, 400)
        self.assert_no_processing()

    def test_ready_state_transition_unblocks_delivery(self):
        # نفس العامل: 503 ثم ready => 200 (البوابة تقرأ العلم لكل طلب لا مرة واحدة)
        self.assertEqual(self.post(message_update()).status_code, 503)
        self.module.app.config["READY_STATE"] = "ready"
        self.assertEqual(self.post(message_update()).status_code, 200)


# ---------------------------------------------------------------------------
# 2) Gunicorn: فشل التهيئة قاتل + WEB_CONCURRENCY fail-fast
# ---------------------------------------------------------------------------

class FakeWorker:
    def __init__(self, pid=4242):
        self.pid = pid


class FakeServer:
    def __init__(self):
        self.log = LogRecorder()


class FakeWebhookModule:
    """بديل وحدة ``webhook_bot`` لفحص الـ hook بلا استيراد المنتج."""

    def __init__(self, init_result=True, init_error=None, ready_detail=None):
        self.calls = 0
        self._result = init_result
        self._error = init_error
        self.app = SimpleNamespace(config={})
        if ready_detail:
            self.app.config["READY_DETAIL"] = ready_detail

    def init_bot(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


def load_gunicorn_config(name):
    """تحميل ملف إعداد Gunicorn باسم فريد لكل حالة (ليُقرأ env من جديد)."""
    path = os.path.join(_ROOT, "gunicorn_config.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GunicornBootTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        clean = {key: value for key, value in os.environ.items()
                 if key != "WEB_CONCURRENCY"}
        with mock.patch.dict(os.environ, clean, clear=True):
            self.config = load_gunicorn_config("gunicorn_config_boot_test")
        self.server = FakeServer()
        self.worker = FakeWorker()

    def install_fake_module(self, fake):
        previous = sys.modules.get("webhook_bot")
        sys.modules["webhook_bot"] = fake
        self.addCleanup(self._restore_module, previous)

    def _restore_module(self, previous):
        if previous is None:
            sys.modules.pop("webhook_bot", None)
        else:
            sys.modules["webhook_bot"] = previous

    def test_successful_init_logs_ready_and_returns(self):
        fake = FakeWebhookModule(init_result=True)
        self.install_fake_module(fake)
        self.assertIsNone(self.config.post_fork(self.server, self.worker))
        self.assertEqual(fake.calls, 1)
        self.assertIn("initialized and ready", self.server.log.text())

    def test_false_init_result_aborts_the_worker_without_success_log(self):
        fake = FakeWebhookModule(init_result=False,
                                 ready_detail="database schema check failed")
        self.install_fake_module(fake)
        with self.assertRaises(RuntimeError) as caught:
            self.config.post_fork(self.server, self.worker)
        self.assertIn("database schema check failed", str(caught.exception))
        logs = self.server.log.text()
        self.assertIn("CRITICAL", logs)
        self.assertNotIn("initialized and ready", logs)

    def test_init_exception_is_fatal_and_logs_type_only(self):
        fake = FakeWebhookModule(init_error=RuntimeError("password=super-secret"))
        self.install_fake_module(fake)
        with self.assertRaises(RuntimeError):
            self.config.post_fork(self.server, self.worker)
        logs = self.server.log.text()
        self.assertIn("RuntimeError", logs)
        self.assertNotIn("super-secret", logs)
        self.assertNotIn("initialized and ready", logs)

    def test_import_failure_aborts_the_worker(self):
        previous = sys.modules.get("webhook_bot")
        sys.modules["webhook_bot"] = None  # import => ImportError
        self.addCleanup(self._restore_module, previous)
        with self.assertRaises(ImportError):
            self.config.post_fork(self.server, self.worker)
        logs = self.server.log.text()
        self.assertIn("CRITICAL", logs)
        self.assertNotIn("initialized and ready", logs)

    def test_workers_default_is_bounded_and_two_or_less(self):
        env = {key: value for key, value in os.environ.items()
               if key != "WEB_CONCURRENCY"}
        with mock.patch.dict(os.environ, env, clear=True):
            module = load_gunicorn_config("gunicorn_config_default_test")
        self.assertEqual(module.workers, min(2, module._cpu_count()))
        self.assertLessEqual(module.workers, 2)

    def test_valid_worker_override_is_honored(self):
        for raw, expected in (("1", 1), ("2", 2), ("3", 3), (" 4 ", 4), ("8", 8)):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"WEB_CONCURRENCY": raw}):
                    module = load_gunicorn_config(f"gunicorn_workers_{expected}")
                self.assertEqual(module.workers, expected)

    def test_empty_workers_env_uses_the_default(self):
        with mock.patch.dict(os.environ, {"WEB_CONCURRENCY": ""}):
            module = load_gunicorn_config("gunicorn_workers_empty")
        self.assertEqual(module.workers, min(2, module._cpu_count()))

    def test_invalid_workers_fail_fast_with_clear_message(self):
        # لا أسماء وحدات مشتقة من القيمة نفسها (اسم يحوي "." أو "-" لا يصلح للاستيراد)
        for index, raw in enumerate(("abc", "0", "-1", "9", "2.5")):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"WEB_CONCURRENCY": raw}):
                    with self.assertRaises(ValueError) as caught:
                        load_gunicorn_config(f"gunicorn_workers_invalid_{index}")
                self.assertIn("WEB_CONCURRENCY", str(caught.exception))


# ---------------------------------------------------------------------------
# 3) اتصالات الإدارة الخام: عقد مصدري + مسارات فعلية تغلق دائماً
# ---------------------------------------------------------------------------

class FakeDirectCursor:
    def __init__(self, on_execute=None):
        self.closed = 0
        self.on_execute = on_execute

    def execute(self, sql, params=None):
        if self.on_execute is not None:
            return self.on_execute(sql, params)
        return None

    def fetchone(self):
        return (0,)

    def fetchall(self):
        return []

    def close(self):
        self.closed += 1


class FakeDirectConn:
    def __init__(self, cursor=None, cursor_error=None, close_error=None):
        self.cursor_instance = cursor
        self.cursor_error = cursor_error
        self.close_error = close_error
        self.closed = 0
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, cursor_factory=None):
        if self.cursor_error is not None:
            raise self.cursor_error
        return self.cursor_instance

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed += 1
        if self.close_error is not None:
            raise self.close_error


class DirectDbCleanupTest(support.OfflineTestCase):
    EXPECTED_SCOPES = {"admin_db_stats", "admin_test_search", "admin_debug_search",
                       "fix_task", "refresh_background"}

    def setUp(self):
        super().setUp()
        self.module = fresh_webhook(WEBHOOK_MANAGEMENT_TOKEN=ADMIN_TOKEN)
        self.bot = support.FakeBot()
        self.module.bot = self.bot
        self.module.app.config["TESTING"] = True
        self.client = self.module.app.test_client()
        self.headers = {"X-Admin-Token": ADMIN_TOKEN}

    def tearDown(self):
        sys.modules.pop("webhook_bot", None)
        super().tearDown()

    # --- العقد المصدري ---------------------------------------------------
    @staticmethod
    def _call_name(node):
        if not isinstance(node, ast.Call):
            return None
        func = node.func
        return getattr(func, "id", None) or getattr(func, "attr", None)

    def test_every_direct_connection_scope_closes_in_finally(self):
        with open(os.path.join(_ROOT, "webhook_bot.py"), encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)

        scopes = {}

        def visit(node, enclosing):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                enclosing = node.name
            if self._call_name(node) == "_open_direct_db":
                scopes[enclosing] = scopes.get(enclosing, 0) + 1
            for child in ast.iter_child_nodes(node):
                visit(child, enclosing)

        visit(tree, None)
        self.assertEqual(set(scopes), self.EXPECTED_SCOPES)
        self.assertEqual(sorted(scopes.values()), [1, 1, 1, 1, 1])

        def closes_in(statements):
            for statement in statements:
                for node in ast.walk(statement):
                    if self._call_name(node) == "_close_direct_db":
                        return True
            return False

        functions = {node.name: node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name in self.EXPECTED_SCOPES:
            with self.subTest(scope=name):
                finally_blocks = []
                for node in ast.walk(functions[name]):
                    if isinstance(node, ast.Try):
                        finally_blocks.extend(node.finalbody)
                self.assertTrue(finally_blocks, f"{name} has no finally block")
                self.assertTrue(closes_in(finally_blocks),
                                f"{name} does not close the connection in finally")

    # --- مسارات فعلية ----------------------------------------------------
    def call(self, path):
        return self.client.get(f"{path}?admin_id={support.ADMIN_ID}", headers=self.headers)

    def test_db_stats_closes_connection_when_cursor_creation_fails(self):
        conn = FakeDirectConn(cursor_error=RuntimeError("password=hidden-db-detail"))
        with mock.patch.object(self.module, "_open_direct_db", lambda **kw: conn):
            response = self.call("/admin/db_stats")
        self.assertEqual(response.status_code, 500)
        body = response.get_data(as_text=True)
        self.assertIn("server_error", body)
        self.assertNotIn("hidden-db-detail", body)
        self.assertEqual(conn.closed, 1)
        self.assertEqual(conn.commits, 0)

    def test_db_stats_closes_cursor_and_connection_on_query_error(self):
        def boom(sql, params=None):
            raise RuntimeError("connection string leaked here")

        cursor = FakeDirectCursor(on_execute=boom)
        conn = FakeDirectConn(cursor=cursor)
        with mock.patch.object(self.module, "_open_direct_db", lambda **kw: conn):
            response = self.call("/admin/db_stats")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("leaked", response.get_data(as_text=True))
        self.assertEqual((cursor.closed, conn.closed), (1, 1))

    def test_test_search_closes_both_on_query_error(self):
        def boom(sql, params=None):
            raise RuntimeError("db host=secret-host")

        cursor = FakeDirectCursor(on_execute=boom)
        conn = FakeDirectConn(cursor=cursor)
        with mock.patch.object(self.module, "_open_direct_db", lambda **kw: conn):
            response = self.client.get(
                f"/admin/test_search?admin_id={support.ADMIN_ID}&q=x",
                headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret-host", response.get_data(as_text=True))
        self.assertEqual((cursor.closed, conn.closed), (1, 1))

    def test_debug_search_closes_both_on_query_error(self):
        def boom(sql, params=None):
            raise RuntimeError("db user=secret-user")

        cursor = FakeDirectCursor(on_execute=boom)
        conn = FakeDirectConn(cursor=cursor)
        with mock.patch.object(self.module, "_open_direct_db", lambda **kw: conn):
            response = self.client.get(
                f"/admin/debug_search?admin_id={support.ADMIN_ID}&q=x",
                headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret-user", response.get_data(as_text=True))
        self.assertEqual((cursor.closed, conn.closed), (1, 1))

    def _patch_sync_threads(self):
        """تشغيل هدف الخلفية داخل الطلب نفسه (بلا خيط حقيقي ولا نوم)."""
        real_thread = threading.Thread

        class SyncThread(real_thread):
            def __init__(self, target=None, args=(), kwargs=None, daemon=None):
                # Timer calls threading.Thread.__init__ too while this patch is active.
                real_thread.__init__(self, target=target, args=args, kwargs=kwargs or {}, daemon=daemon)

            def start(self):
                self._target(*self._args, **self._kwargs)

        # المسار يستورد threading محلياً، فالتصحيح على وحدة threading القياسية
        patcher = mock.patch("threading.Thread", SyncThread)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_fix_content_types_background_closes_on_cursor_error(self):
        conn = FakeDirectConn(cursor_error=RuntimeError("fix task secret"))
        self._patch_sync_threads()
        with mock.patch.object(self.module, "_open_direct_db", lambda **kw: conn):
            response = self.client.get(
                f"/admin/fix_content_types?admin_id={support.ADMIN_ID}&limit=1",
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(conn.closed, 1)
        self.assertEqual(self.bot.calls_of("send_video"), [])
        self.assertNotIn("fix task secret", " ".join(self.bot.sent_texts()))

    def test_force_refresh_background_closes_on_query_error(self):
        def boom(sql, params=None):
            raise RuntimeError("refresh secret")

        cursor = FakeDirectCursor(on_execute=boom)
        conn = FakeDirectConn(cursor=cursor)
        self._patch_sync_threads()
        with mock.patch.object(self.module, "_open_direct_db", lambda **kw: conn):
            response = self.client.get(
                f"/admin/force_refresh_all_file_ids?admin_id={support.ADMIN_ID}",
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual((cursor.closed, conn.closed), (1, 1))

    def test_close_helper_never_propagates_and_never_commits(self):
        conn = FakeDirectConn(close_error=RuntimeError("close failed"))
        cursor = FakeDirectCursor()
        cursor.close = mock.Mock(side_effect=RuntimeError("cursor close failed"))
        self.module._close_direct_db(cursor, conn)
        self.assertEqual(cursor.close.call_count, 1)
        self.assertEqual(conn.closed, 1)
        self.assertEqual((conn.commits, conn.rollbacks), (0, 0))
        # حالة الفشل قبل إنشاء الاتصال لا ترفع
        self.module._close_direct_db(None, None)

    def test_close_helper_skips_resources_that_report_closed(self):
        # نفس الحارس يعيد القيمة في finally حتى لو أُغلق المورد مبكراً: لا إغلاق مزدوج
        conn = FakeDirectConn()
        conn.closed = True
        cursor = FakeDirectCursor()
        cursor.closed = True
        self.module._close_direct_db(cursor, conn)
        self.assertEqual(conn.closed, True)


# ---------------------------------------------------------------------------
# 4) القراءة الصارمة للحالة + حارس التدفق المعلّق
# ---------------------------------------------------------------------------

class StrictStateReadTest(support.OfflineTestCase):
    def patch_execute(self, *, lenient=None, strict=None):
        if lenient is not None:
            patcher = mock.patch.object(db_manager, "execute_query", lenient)
            patcher.start()
            self.addCleanup(patcher.stop)
        if strict is not None:
            patcher = mock.patch.object(db_manager, "execute_query_strict", strict)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_strict_reader_raises_while_lenient_reader_swallows(self):
        error = operation_error()

        def fail(*args, **kwargs):
            raise error

        self.patch_execute(lenient=fail, strict=fail)
        self.assertIsNone(read_state_row(support.ADMIN_ID))
        with self.assertRaises(type(error)):
            read_state_row_strict(support.ADMIN_ID)

    def test_strict_reader_returns_none_only_when_no_row_exists(self):
        self.patch_execute(strict=lambda *a, **k: None)
        self.assertIsNone(read_state_row_strict(support.ADMIN_ID))

    def test_strict_reader_parses_state_and_json_string_context(self):
        self.patch_execute(strict=lambda *a, **k: {
            "state": "waiting_category_name",
            "context": '{"admin_id": 900}',
        })
        row = read_state_row_strict(support.ADMIN_ID)
        self.assertEqual(row["state"], "waiting_category_name")
        self.assertEqual(row["context"], {"admin_id": support.ADMIN_ID})

    def test_strict_reader_tolerates_malformed_context_like_the_lenient_one(self):
        self.patch_execute(strict=lambda *a, **k: {
            "state": "waiting_category_name", "context": "{not json",
        })
        self.assertEqual(read_state_row_strict(support.ADMIN_ID)["context"], {})

    def test_db_helper_uses_the_strict_query_path(self):
        calls = []

        def strict(query, params=None, fetch=None, commit=False):
            calls.append((" ".join(str(query).split()), params, fetch, commit))
            return None

        self.patch_execute(strict=strict)
        self.assertIsNone(db_manager.get_user_state_strict(support.ADMIN_ID))
        self.assertEqual(len(calls), 1)
        self.assertIn("FROM user_states", calls[0][0])
        self.assertEqual(calls[0][1], (support.ADMIN_ID,))
        self.assertEqual(calls[0][2], "one")


class PendingFlowGuardTest(support.OfflineTestCase):
    """الحارس يستخدم الدالة الصارمة الحقيقية (لا مساعد مفقود) ويفشل مغلقاً."""

    def setUp(self):
        super().setUp()
        self.bot = support.FakeBot()
        self.writes = []

        def writer(uid, state, ctx=None):
            self.writes.append((uid, state))
            return True

        self._patch(admin_flows, "set_user_state", writer)

    def _patch(self, owner, name, value):
        original = getattr(owner, name)
        setattr(owner, name, value)
        self.addCleanup(setattr, owner, name, original)

    def patch_strict(self, behaviour):
        self._patch(db_manager, "execute_query_strict", behaviour)

    def test_guard_is_wired_to_the_real_strict_reader(self):
        self.assertIs(admin_flows.read_state_row_strict, read_state_row_strict)
        self.assertEqual(admin_flows.read_state_row_strict.__module__, "state_manager")

    def test_unreadable_state_refuses_without_writing(self):
        def fail(*args, **kwargs):
            raise operation_error()

        self.patch_strict(fail)
        self.assertTrue(admin_flows.refuse_pending_flow(
            self.bot, support.ADMIN_ID, admin_flows.ST_CATEGORY))
        self.assertIn("تعذّرت قراءة حالتك", self.bot.last_text())
        self.assertEqual(self.writes, [])

    def test_begin_refuses_when_state_cannot_be_read(self):
        def fail(*args, **kwargs):
            raise operation_error()

        self.patch_strict(fail)
        self.assertFalse(admin_flows.begin_category(self.bot, support.ADMIN_ID, ADMINS))
        self.assertEqual(self.writes, [])

    def test_no_pending_state_still_starts_the_flow(self):
        self.patch_strict(lambda *a, **k: None)
        self.assertTrue(admin_flows.begin_category(self.bot, support.ADMIN_ID, ADMINS))
        self.assertTrue(self.writes)
        self.assertEqual({state for _uid, state in self.writes},
                         {admin_flows.ST_CATEGORY})
        self.assertEqual({uid for uid, _state in self.writes}, {support.ADMIN_ID})

    def test_same_state_restart_is_still_allowed(self):
        self.patch_strict(lambda *a, **k: {
            "state": admin_flows.ST_CATEGORY, "context": {},
        })
        self.assertTrue(admin_flows.begin_category(self.bot, support.ADMIN_ID, ADMINS))
        self.assertTrue(self.writes)
        self.assertEqual({state for _uid, state in self.writes},
                         {admin_flows.ST_CATEGORY})

    def test_foreign_pending_flow_is_refused_with_its_own_text(self):
        self.patch_strict(lambda *a, **k: {
            "state": admin_flows.ST_MOVE_IDS, "context": {},
        })
        self.assertFalse(admin_flows.begin_category(self.bot, support.ADMIN_ID, ADMINS))
        self.assertIn("عملية أخرى قائمة", self.bot.last_text())
        self.assertEqual(self.writes, [])


# ---------------------------------------------------------------------------
# 5) Mini App: اشتراك «غير معروف» لا يُرسل فيديو ولا يسدّ المفضلة
# ---------------------------------------------------------------------------

def make_init_data(bot_token=BOT_TOKEN, user_id=support.MEMBER_ID, auth_date=1_700_000_000):
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "عضو"}, ensure_ascii=False),
    }
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return "&".join([f"{key}={quote(fields[key], safe='')}" for key in sorted(fields)]
                    + [f"hash={digest}"])


def video_row(video_id=3, file_id="FILE-ID-MUST-NOT-LEAK", chat_id="-100999"):
    return {
        "id": video_id, "message_id": 777, "chat_id": chat_id, "file_id": file_id,
        "file_name": "video.mp4", "caption": "عنوان", "display_title": None,
        "metadata": {}, "view_count": 1, "thumbnail_file_id": None,
        "content_type": "VIDEO", "category_id": 1,
    }


class SubscriptionBot(support.FakeBot):
    """بوت بلا شبكة: ``get_chat_member`` يُحاكى بحالة عضو محددة."""

    def __init__(self, member_status="member", member_error=None):
        super().__init__()
        self.member_status = member_status
        self.member_error = member_error

    def get_chat_member(self, chat_id, user_id):
        self.calls.append(("get_chat_member", chat_id, user_id))
        if self.member_error is not None:
            raise self.member_error
        return SimpleNamespace(status=self.member_status, is_member=None)


class MiniAppSubscriptionTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"BOT_TOKEN": BOT_TOKEN,
                                               "MINIAPP_BOT_TOKEN": BOT_TOKEN})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot = SubscriptionBot()
        self.video = video_row()
        self.writes = []
        self.patch(db_manager, "get_video_by_id", lambda video_id: dict(self.video))
        self.patch(db_manager, "increment_video_view_count",
                   lambda video_id: (self.writes.append(("view", video_id)), True)[1])
        self.patch(db_manager, "add_to_history",
                   lambda user_id, video_id: (self.writes.append(("history", user_id)), True)[1])
        self.patch(db_manager, "add_to_favorites",
                   lambda user_id, video_id: (self.writes.append(("favorite", user_id, video_id)),
                                              True)[1])
        # قائمة الأدمن من البيئة قد تتلوّث: نثبّت أنها فارغة لهذا العضو
        self.patch(helpers, "get_admin_ids", lambda: set())
        # ساعة ثابتة: تحقّق auth_date في initData وحارس الإرسال كلاهما يقرأ _now
        self.patch(miniapp, "_now", lambda: NOW)
        miniapp.reset_open_video_guards()
        self.addCleanup(miniapp.reset_open_video_guards)
        self.app = Flask("final-integration-miniapp")
        self.app.config["TESTING"] = True
        self.assertTrue(miniapp.register_miniapp(self.app, self.bot))
        self.client = self.app.test_client()

    def patch(self, owner, name, value):
        original = getattr(owner, name)
        setattr(owner, name, value)
        self.addCleanup(setattr, owner, name, original)

    def post_open_video(self):
        return self.client.post("/app/api/open-video",
                                json={"video_id": 3, "initData": make_init_data()})

    def assert_no_delivery(self):
        self.assertEqual(self.bot.calls_of("copy_message"), [])
        self.assertEqual(self.bot.calls_of("send_video"), [])
        self.assertEqual(self.bot.calls_of("send_document"), [])

    # --- الدالة نفسها ----------------------------------------------------
    def call_helper(self):
        with self.app.app_context():
            return miniapp._subscription_ok(self.bot, support.MEMBER_ID)

    def test_helper_true_maps_to_allowed(self):
        self.patch(helpers, "check_subscription", lambda bot, uid: (True, []))
        ok, failure = self.call_helper()
        self.assertTrue(ok)
        self.assertIsNone(failure)

    def test_helper_unknown_verification_is_check_failed(self):
        self.patch(helpers, "check_subscription", lambda bot, uid: (False, []))
        ok, failure = self.call_helper()
        self.assertFalse(ok)
        self.assertEqual(failure.status_code, 403)
        self.assertIn("subscription_check_failed", failure.get_data(as_text=True))

    def test_helper_confirmed_missing_channel_is_subscription_required(self):
        self.patch(helpers, "check_subscription",
                   lambda bot, uid: (False, [{"channel_id": -1001, "channel_name": "قناة"}]))
        ok, failure = self.call_helper()
        self.assertFalse(ok)
        self.assertEqual(failure.status_code, 403)
        body = failure.get_data(as_text=True)
        self.assertIn("subscription_required", body)
        self.assertNotIn("قناة", body)

    def test_helper_exception_is_check_failed(self):
        def boom(bot, uid):
            raise RuntimeError("db down token=secret")

        self.patch(helpers, "check_subscription", boom)
        ok, failure = self.call_helper()
        self.assertFalse(ok)
        self.assertIn("subscription_check_failed", failure.get_data(as_text=True))

    # --- المسار الفعلي ---------------------------------------------------
    def test_unknown_channel_read_sends_no_video(self):
        def boom():
            raise RuntimeError("required channels unavailable")

        self.patch(helpers, "fetch_admin_required_channels", boom)
        response = self.post_open_video()
        self.assertEqual(response.status_code, 403)
        self.assertIn("subscription_check_failed", response.get_data(as_text=True))
        self.assert_no_delivery()
        self.assertEqual(self.writes, [])

    def test_unknown_telegram_membership_sends_no_video(self):
        self.patch(helpers, "fetch_admin_required_channels",
                   lambda: [{"channel_id": -1001, "channel_name": "قناة"}])
        self.bot.member_error = RuntimeError("telegram down")
        response = self.post_open_video()
        self.assertEqual(response.status_code, 403)
        self.assertIn("subscription_check_failed", response.get_data(as_text=True))
        self.assert_no_delivery()
        self.assertEqual(self.writes, [])

    def test_confirmed_non_subscriber_is_subscription_required(self):
        self.patch(helpers, "fetch_admin_required_channels",
                   lambda: [{"channel_id": -1001, "channel_name": "قناة"}])
        self.bot.member_status = "left"
        response = self.post_open_video()
        self.assertEqual(response.status_code, 403)
        self.assertIn("subscription_required", response.get_data(as_text=True))
        self.assert_no_delivery()

    def test_favorites_do_not_consult_subscription(self):
        def forbidden(bot, uid):
            raise AssertionError("favorites must not check subscription")

        def forbidden_channels():
            raise AssertionError("favorites must not read required channels")

        self.patch(helpers, "check_subscription", forbidden)
        self.patch(helpers, "fetch_admin_required_channels", forbidden_channels)
        response = self.client.post(
            "/app/api/favorite",
            json={"video_id": 3, "action": "add", "initData": make_init_data()})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])
        self.assertEqual(self.writes, [("favorite", support.MEMBER_ID, 3)])


if __name__ == "__main__":
    import unittest
    unittest.main()
