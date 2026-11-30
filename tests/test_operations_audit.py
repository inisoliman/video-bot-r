"""Operations/maintenance audit regressions (fully offline).

Scope under test (real functions, fake cursors/transport only; no Telegram, no
PostgreSQL, no Render, no network):

- ``scripts/pg_backup.py``: COPY **text** writer (TAB-delimited fields, no tuple
  wrapper, no blank line before ``\\.``, one block per batch, ``\\N``/escapes,
  quoted catalog identifiers, empty table, data-only contract, read-only snapshot).
- ``fix_database_file_ids.py`` / ``fix_videos_professional.py``: explicit
  ``commit=True``, success counted only on a confirmed matching row, temporary
  Telegram messages cleaned up in ``finally``, no resend when the DB outcome is
  uncertain, no import-time client/``exit``.
- ``scripts/heal_archive.py`` / ``scripts/convert_docs_to_video.py``: truthful
  fixed/success counters (a lenient ``False``/``None`` write is a failure) and
  temporary-message cleanup.
- ``migrate_database.py``: copy-only migration; source tables/sequences are never
  dropped (failed, skipped, conflicting or "successful" with typed confirm), failed
  copies roll back, manual cleanup is emitted for review, import has no
  ``exit``/connect.
- ``stream_utils.py``: fail closed without a configured secret (encode raises,
  decode returns ``None``); the configured-secret API still round-trips.
- ``scratch/check_counts.py``, ``fetch_history.py``, ``check_file_ids.py``,
  ``update_thumbnails.py``, ``extract_channel_thumbnails.py``: import has no
  connect/``exit``.
"""

try:  # package mode (`python -m unittest discover` with tests/__init__.py)
    from . import support
except ImportError:  # top-level mode (`python -m unittest discover -s tests`)
    import support

import contextlib
import importlib
import importlib.util
import inspect
import io
import os
import re
import unittest
from datetime import datetime
from types import SimpleNamespace

import config
import db_manager
import migrate_database
import stream_utils
from handlers import maintenance_progress
from scripts import convert_docs_to_video
from scripts import heal_archive
from scripts import pg_backup

import check_file_ids
import extract_channel_thumbnails
import fetch_history
import fix_database_file_ids
import fix_videos_professional
import update_thumbnails


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAT_ID = support.ADMIN_ID
MESSAGE_ID = 4242
CHANNEL = -1001234567890


def _table_of(statement):
    """Extract (and unquote) the first ``FROM "<name>"`` identifier."""
    match = re.search(r'FROM "((?:[^"]|"")*)"', statement)
    if not match:
        raise AssertionError(f'no quoted FROM in {statement!r}')
    return match.group(1).replace('""', '"')


class FakeClock:
    def __init__(self):
        self.sleeps = []
        self._now = 0.0

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self._now += seconds

    def time(self):
        return self._now


# ---------------------------------------------------------------------------
# 1) pg_backup: real COPY text writer against a fake cursor
# ---------------------------------------------------------------------------

class DumpCursor:
    """Minimal cursor for ``pg_backup.dump_database`` (no connection)."""

    def __init__(self, tables, columns, rows, started=None):
        self.tables = list(tables)
        self.columns = dict(columns)
        self.rows = dict(rows)
        self.started = started or datetime(2024, 1, 2, 3, 4, 5, 123456)
        self.statements = []
        self._result = []
        self._pending_rows = []

    def execute(self, query, params=None):
        text = " ".join(str(query).split())
        self.statements.append((text, params))
        if text.startswith('SELECT version()'):
            self._result = [('PostgreSQL 99 test', 'testdb', self.started)]
        elif 'information_schema.tables' in text:
            self._result = [(name,) for name in self.tables]
        elif 'information_schema.columns' in text:
            self._result = [(name,) for name in self.columns.get(params[0], [])]
        elif text.startswith('SELECT count(*)'):
            self._result = [(len(self.rows.get(_table_of(text), [])),)]
        elif text.startswith('SELECT '):
            self._pending_rows = list(self.rows.get(_table_of(text), []))
            self._result = []
        else:
            self._result = []

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)

    def fetchmany(self, size):
        batch, self._pending_rows = self._pending_rows[:size], self._pending_rows[size:]
        return batch


def _render_dump(tables, columns, rows, batch=100, data_only=False):
    out = io.StringIO()
    cursor = DumpCursor(tables, columns, rows)
    original_batch = pg_backup.BATCH
    pg_backup.BATCH = batch
    try:
        pg_backup.dump_database(cursor, out, data_only=data_only)
    finally:
        pg_backup.BATCH = original_batch
    return out.getvalue(), cursor


def _copy_blocks(text):
    """Return ``[(header_line, [data_line, ...])]`` for every COPY block."""
    lines = text.split('\n')
    blocks = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith('COPY '):
            header = line
            data = []
            index += 1
            while index < len(lines) and lines[index] != '\\.':
                data.append(lines[index])
                index += 1
            blocks.append((header, data))
        index += 1
    return blocks


def _parse_copy_field(raw):
    """Tiny COPY-text scalar parser for the escapes this writer emits."""
    if raw == '\\N':
        return None
    out = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == '\\' and index + 1 < len(raw):
            escaped = raw[index + 1]
            mapping = {'t': '\t', 'n': '\n', 'r': '\r', '\\': '\\'}
            if escaped in mapping:
                out.append(mapping[escaped])
                index += 2
                continue
        out.append(char)
        index += 1
    return ''.join(out)


def _expected_literal(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=' ', timespec='microseconds')
    if isinstance(value, bool):
        return 't' if value else 'f'
    return str(value)


class PgBackupCopyFormatTest(support.OfflineTestCase):
    TABLE = 'video_ratings'
    COLUMNS = ['id', 'video_id', 'user_id', 'rating']
    ROWS = [
        (1, 10, 100, 5),
        (2, 11, 101, 4),
        (3, 12, 102, 3),
    ]

    def _dump(self, **kwargs):
        return _render_dump(
            [self.TABLE], {self.TABLE: self.COLUMNS}, {self.TABLE: self.ROWS}, **kwargs)

    def test_rows_are_tab_delimited_with_one_statement_per_batch(self):
        text, _cursor = self._dump(batch=2)
        blocks = _copy_blocks(text)
        self.assertEqual(len(blocks), 2)                       # 3 rows / BATCH=2
        self.assertEqual([len(data) for _header, data in blocks], [2, 1])
        for header, data in blocks:
            self.assertIn('"id"', header)
            self.assertIn('FROM stdin;', header)
            for line in data:
                fields = line.split('\t')
                self.assertEqual(len(fields), len(self.COLUMNS), line)
        # The historical defect: TAB + "(" + ", "-joined tuple + a blank line.
        self.assertNotIn('\t(', text)
        self.assertNotIn('\n\n\\.\n', text)

    def test_last_row_is_directly_followed_by_terminator(self):
        text, _cursor = self._dump(batch=2)
        lines = text.split('\n')
        terminators = 0
        for index, line in enumerate(lines):
            if line == '\\.':
                terminators += 1
                self.assertNotEqual(lines[index - 1], '', 'blank line before terminator')
                self.assertEqual(len(lines[index - 1].split('\t')), len(self.COLUMNS))
        self.assertEqual(terminators, 2)

    def test_escapes_roundtrip_through_tiny_parser(self):
        table = 'weird'
        columns = ['id', 'na"me', 'note']
        rows = [
            (1, None, 'tab\there'),
            (2, 'back\\slash', 'line1\nline2'),
            (3, 'unicode ✓ عربي', 'cr\rhere'),
        ]
        text, _cursor = _render_dump([table], {table: columns}, {table: rows}, batch=2)
        parsed = []
        for _header, data in _copy_blocks(text):
            for line in data:
                parsed.append([_parse_copy_field(field) for field in line.split('\t')])
        self.assertEqual(parsed, [[_expected_literal(value) for value in row] for row in rows])
        self.assertIsNone(parsed[0][1])                        # NULL round-trips
        self.assertEqual(parsed[1][1], 'back\\slash')
        self.assertEqual(parsed[2][2], 'cr\rhere')

    def test_special_identifiers_are_quoted_not_interpolated(self):
        table = 'evil"; DROP TABLE x; --'
        columns = ['id', 'na"me']
        text, cursor = _render_dump(
            [table], {table: columns}, {table: [(1, 'v')]}, data_only=True)
        quoted = '"evil""; DROP TABLE x; --"'
        self.assertIn(f'COPY {quoted} ("id", "na""me") FROM stdin;', text)
        self.assertNotIn('DROP TABLE x; -- ;', text)          # no unquoted statement
        executed = [statement for statement, _params in cursor.statements
                    if 'DROP TABLE x' in statement]
        self.assertTrue(executed)
        for statement in executed:
            self.assertIn(quoted, statement)                  # every use is quoted

    def test_quote_identifier_rejects_empty_and_nul(self):
        self.assertEqual(pg_backup._quote_identifier('a"b'), '"a""b"')
        with self.assertRaises(ValueError):
            pg_backup._quote_identifier('')
        with self.assertRaises(ValueError):
            pg_backup._quote_identifier('a\x00b')

    def test_empty_table_emits_no_copy_block(self):
        table = 'bot_settings'
        text, _cursor = _render_dump(
            [table], {table: ['setting_key', 'setting_value']}, {table: []})
        self.assertIn('-- bot_settings: 0 rows', text)
        self.assertNotIn('COPY "bot_settings"', text)
        self.assertNotIn('\\.', text)

    def test_missing_columns_are_skipped_not_emitted_invalid(self):
        table = 'gone'
        text, _cursor = _render_dump([table], {table: []}, {table: [(1, 2)]})
        self.assertIn('SKIPPED', text)
        self.assertNotIn('COPY "gone"', text)

    def test_data_only_writes_no_truncate_but_full_dump_does(self):
        full, _cursor = self._dump()
        data_only, _cursor2 = self._dump(data_only=True)
        self.assertIn('TRUNCATE TABLE "video_ratings" RESTART IDENTITY;', full)
        # رأس التنبيه يذكر كلمة TRUNCATE نصاً بلا تنفيذ: نؤكد غياب أي تعليمة
        # TRUNCATE قابلة للتنفيذ (سطر فعلي لا تعليق) مع إبقاء التنبيه.
        self.assertFalse([line for line in data_only.splitlines()
                          if 'TRUNCATE' in line and not line.lstrip().startswith('--')],
                         'data-only dump must not contain executable TRUNCATE')
        self.assertIn('RESTORE WARNING', data_only)
        self.assertIn('COPY "video_ratings"', data_only)
        self.assertIn('BEGIN;', data_only)                     # snapshot envelope stays
        self.assertIn('COMMIT;', data_only)

    def test_data_select_is_plain_columns_without_order_by_first(self):
        """``ORDER BY 1`` fails on json/bytea and is unnecessary for a data load."""
        _text, cursor = self._dump()
        selects = [text for text, _params in cursor.statements
                   if text.startswith('SELECT "id"')]
        self.assertEqual(len(selects), 1)
        self.assertEqual(
            selects[0], 'SELECT "id", "video_id", "user_id", "rating" FROM "video_ratings"')
        for statement, _params in cursor.statements:
            self.assertNotIn('ORDER BY 1', statement)
        counts = [text for text, _params in cursor.statements
                  if text.startswith('SELECT count(*)')]
        self.assertEqual(counts, ['SELECT count(*) FROM "video_ratings"'])


# ---------------------------------------------------------------------------
# 2) fix_* scripts: commit=True + confirmed row + temp-message cleanup
# ---------------------------------------------------------------------------

class RecordedExecute:
    """Fake ``db_manager.execute_query`` for the fix scripts."""

    def __init__(self, videos, update_rows):
        self.videos = list(videos)
        self.update_rows = list(update_rows)
        self.calls = []

    def __call__(self, query, params=None, fetch=None, commit=False):
        text = " ".join(str(query).split())
        self.calls.append((text, params, fetch, commit))
        if text.startswith('SELECT'):
            return list(self.videos)
        return list(self.update_rows)

    def updates(self):
        return [call for call in self.calls if call[0].startswith('UPDATE')]


class FixBot:
    def __init__(self, video=True):
        self.video = video
        self.forwards = 0
        self.copies = 0
        self.deleted = []
        self.sent = []

    def forward_message(self, chat_id, from_chat_id, message_id):
        self.forwards += 1
        video = (SimpleNamespace(file_id='new-file-id',
                                 thumb=SimpleNamespace(file_id='new-thumb'))
                 if self.video else None)
        return SimpleNamespace(message_id=700 + self.forwards, video=video, document=None)

    def copy_message(self, chat_id, from_chat_id, message_id):
        self.copies += 1
        return SimpleNamespace(message_id=900 + self.copies)

    def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)
        return True

    def edit_message_text(self, text, chat_id=None, message_id=None, **kwargs):
        return True

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        return True


class FixScriptsCommitTest(support.OfflineTestCase):
    VIDEO = {'id': 5, 'message_id': 60, 'chat_id': CHANNEL,
             'file_id': None, 'thumbnail_file_id': None}

    def _install(self, module, runner):
        clock = FakeClock()
        original_execute = db_manager.execute_query
        original_strict = db_manager.execute_query_strict
        original_time = module.time
        self.addCleanup(setattr, db_manager, 'execute_query', original_execute)
        self.addCleanup(setattr, db_manager, 'execute_query_strict', original_strict)
        self.addCleanup(setattr, module, 'time', original_time)
        # القراءة عبر execute_query، والكتابة الصارمة عبر execute_query_strict.
        db_manager.execute_query = runner
        db_manager.execute_query_strict = runner
        module.time = clock
        return clock

    def test_fix_database_file_ids_counts_only_confirmed_rows(self):
        runner = RecordedExecute([self.VIDEO], [])
        self._install(fix_database_file_ids, runner)

        result = fix_database_file_ids.fix_database_file_ids(FixBot(), support.ADMIN_ID)

        self.assertEqual(result, 0)                            # no confirmed row = no success
        updates = runner.updates()
        self.assertEqual(len(updates), 1)
        text, params, fetch, commit = updates[0]
        self.assertTrue(commit)                                # commit=True is explicit
        self.assertEqual(fetch, 'all')
        self.assertIn('RETURNING id', text)
        self.assertEqual(params, ('new-file-id', 'new-thumb', 5))

    def test_fix_database_file_ids_counts_matching_row(self):
        runner = RecordedExecute([self.VIDEO], [{'id': 5}])
        self._install(fix_database_file_ids, runner)

        result = fix_database_file_ids.fix_database_file_ids(FixBot(), support.ADMIN_ID)

        self.assertEqual(result, 1)

    def test_fix_database_file_ids_import_path_has_no_client_or_exit(self):
        with support.env():
            importlib.reload(fix_database_file_ids)
        self.assertIsNone(fix_database_file_ids.bot)
        self.assertTrue(callable(fix_database_file_ids.fix_database_file_ids))
        self.assertNotIn('TeleBot(BOT_TOKEN)', inspect.getsource(fix_database_file_ids))

    def test_fix_videos_professional_counts_only_confirmed_and_cleans_up(self):
        runner = RecordedExecute([self.VIDEO], [])
        self._install(fix_videos_professional, runner)
        bot = FixBot()

        result = fix_videos_professional.fix_videos_from_channel(bot, support.ADMIN_ID)

        self.assertEqual(result, 0)
        updates = runner.updates()
        self.assertEqual(len(updates), 1)
        text, _params, _fetch, commit = updates[0]
        self.assertTrue(commit)
        self.assertIn('RETURNING id', text)
        self.assertEqual(bot.forwards, 1)                      # no resend on uncertain DB
        self.assertEqual(bot.copies, 1)
        self.assertEqual(sorted(bot.deleted), [701, 901])      # temp messages cleaned

    def test_fix_videos_professional_counts_matching_row(self):
        runner = RecordedExecute([self.VIDEO], [{'id': 5}])
        self._install(fix_videos_professional, runner)
        bot = FixBot()

        result = fix_videos_professional.fix_videos_from_channel(bot, support.ADMIN_ID)

        self.assertEqual(result, 1)
        self.assertEqual(sorted(bot.deleted), [701, 901])

    def test_fix_videos_professional_import_path_has_no_client_or_exit(self):
        with support.env():
            importlib.reload(fix_videos_professional)
        self.assertIsNone(fix_videos_professional.bot)
        self.assertNotIn('\nadmin_id = int(ADMIN_IDS[0])',
                         inspect.getsource(fix_videos_professional))


# ---------------------------------------------------------------------------
# 3) heal_archive / convert_docs: truthful counters, no phantom success
# ---------------------------------------------------------------------------

class NullProgress:
    def update(self, _text):
        return True


class HealBot:
    def __init__(self):
        self.sent = []
        self.forwards = 0
        self.deleted = []

    def edit_message_text(self, text, chat_id=None, message_id=None, **kwargs):
        return True

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        return True

    def forward_message(self, chat_id, from_chat_id, message_id):
        self.forwards += 1
        return SimpleNamespace(
            message_id=800 + self.forwards, document=None,
            video=SimpleNamespace(file_id='v', thumb=None))

    def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)
        return True


class HealConvertTruthfulTest(support.OfflineTestCase):
    VIDEOS = [
        {'id': 11, 'message_id': 501, 'chat_id': CHANNEL},
        {'id': 12, 'message_id': 502, 'chat_id': CHANNEL},
    ]
    DOC = {'id': 21, 'message_id': 601, 'chat_id': CHANNEL, 'file_id': 'f1',
           'caption': 'cap1', 'file_name': 'a.mp4', 'content_type': 'DOCUMENT',
           'thumbnail_file_id': None}

    def setUp(self):
        super().setUp()
        original_create = maintenance_progress.create
        self.addCleanup(setattr, maintenance_progress, 'create', original_create)
        maintenance_progress.create = lambda *args, **kwargs: NullProgress()
        original_admins = config.ADMIN_IDS
        original_channel = config.CHANNEL_ID
        self.addCleanup(setattr, config, 'ADMIN_IDS', original_admins)
        self.addCleanup(setattr, config, 'CHANNEL_ID', original_channel)
        config.ADMIN_IDS = [support.ADMIN_ID]
        config.CHANNEL_ID = CHANNEL

    def _install_heal(self, update_result):
        clock = FakeClock()
        original_execute = heal_archive.execute_query
        original_time = heal_archive.time
        self.addCleanup(setattr, heal_archive, 'execute_query', original_execute)
        self.addCleanup(setattr, heal_archive, 'time', original_time)

        def execute_query(sql, params=None, fetch=None, commit=False):
            if fetch == 'all':
                return list(self.VIDEOS)
            return update_result

        heal_archive.execute_query = execute_query
        heal_archive.time = clock
        return clock

    def test_heal_lenient_false_write_counts_failure_and_cleans_up(self):
        clock = self._install_heal(False)
        bot = HealBot()

        heal_archive.run_heal_archive(bot, CHAT_ID, MESSAGE_ID)

        final = bot.sent[-1]
        self.assertIn('• نجاح: 0', final)
        self.assertIn('• فشل: 2', final)
        self.assertEqual(bot.forwards, 2)                      # no resend on uncertain DB
        self.assertEqual(len(bot.deleted), 2)                  # temp forwards cleaned up
        self.assertEqual(clock.sleeps, [1.0, 1.0])

    def test_heal_none_write_counts_failure(self):
        self._install_heal(None)
        bot = HealBot()

        heal_archive.run_heal_archive(bot, CHAT_ID, MESSAGE_ID)

        self.assertIn('• نجاح: 0', bot.sent[-1])
        self.assertIn('• فشل: 2', bot.sent[-1])

    def test_heal_confirmed_write_counts_success(self):
        clock = self._install_heal(True)
        bot = HealBot()

        heal_archive.run_heal_archive(bot, CHAT_ID, MESSAGE_ID)

        self.assertIn('• نجاح: 2', bot.sent[-1])
        self.assertIn('• فشل: 0', bot.sent[-1])
        self.assertEqual(len(bot.deleted), 2)
        self.assertEqual(clock.sleeps, [1.0, 1.0])

    def _install_convert(self, update_result):
        clock = FakeClock()
        original_execute = convert_docs_to_video.execute_query
        original_time = convert_docs_to_video.time
        self.addCleanup(setattr, convert_docs_to_video, 'execute_query', original_execute)
        self.addCleanup(setattr, convert_docs_to_video, 'time', original_time)

        def execute_query(sql, params=None, fetch=None, commit=False):
            if fetch == 'all':
                return [dict(self.DOC)]
            return update_result

        convert_docs_to_video.execute_query = execute_query
        convert_docs_to_video.time = clock
        return clock

    @staticmethod
    def _convert_bot(message_id=555):
        bot = FixBot()
        bot.get_file = lambda file_id: SimpleNamespace(file_path='p', file_size=10)
        bot.download_file = lambda path: b'bytes'
        bot.send_video = lambda chat_id, video, **kwargs: SimpleNamespace(
            message_id=message_id,
            video=SimpleNamespace(file_id='new',
                                  thumb=SimpleNamespace(file_id='thumb')))
        return bot

    def test_convert_unconfirmed_write_is_error_and_cleans_temp(self):
        clock = self._install_convert(None)
        bot = self._convert_bot(555)

        result = convert_docs_to_video.convert_single_video(
            bot, self.DOC, support.ADMIN_ID, CHANNEL)

        self.assertEqual(result, 'error')                      # phantom success removed
        self.assertEqual(bot.deleted, [555])                   # temp message cleaned in finally
        self.assertEqual(clock.sleeps, [])

    def test_convert_confirmed_write_is_success(self):
        self._install_convert(True)
        bot = self._convert_bot(556)

        result = convert_docs_to_video.convert_single_video(
            bot, self.DOC, support.ADMIN_ID, CHANNEL)

        self.assertEqual(result, 'success')
        self.assertEqual(bot.deleted, [556])

    def test_convert_run_reports_db_failure_as_error_not_success(self):
        self._install_convert(None)
        bot = self._convert_bot(557)

        convert_docs_to_video.run_convert_all_docs(bot, CHAT_ID, MESSAGE_ID)

        self.assertIn('• ❌ فشل: 1', bot.sent[-1])
        self.assertIn('• ✅ تم تحويله لفيديو: 0', bot.sent[-1])


# ---------------------------------------------------------------------------
# 4) migrate_database: copy-only, rollback on failure, never DROP
# ---------------------------------------------------------------------------

class MigrateCursor:
    def __init__(self, conn):
        self.conn = conn
        self.closed = False
        self.rowcount = 0
        self._result = []

    def execute(self, query, params=None):
        text = " ".join(str(query).split())
        self.conn.executed.append((text, params))
        if 'information_schema.tables' in text:
            self._result = [(self.conn.tables.get(params[0], False),)]
        elif 'information_schema.columns' in text:
            self._result = [(name,) for name in self.conn.columns.get(params[0], [])]
        elif text.startswith('SELECT COUNT(*)'):
            self._result = [(self.conn.counts.get(_table_of(text), 0),)]
        elif text.startswith('INSERT INTO'):
            if self.conn.fail_insert:
                raise RuntimeError('forced migration failure')
            self.rowcount = self.conn.inserted
            self._result = []
        else:
            self._result = []

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)

    def close(self):
        self.closed = True


class MigrateConnection:
    def __init__(self, tables, columns, counts, inserted=2, fail_insert=False):
        self.tables = dict(tables)
        self.columns = dict(columns)
        self.counts = dict(counts)
        self.inserted = inserted
        self.fail_insert = fail_insert
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self, cursor_factory=None):
        return MigrateCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    def dropped(self):
        return [text for text, _params in self.executed
                if text.upper().startswith('DROP')]


OLD_COLUMNS = ['messageid', 'chatid', 'filename', 'fileid', 'categoryid',
               'viewcount', 'uploaddate', 'groupingkey', 'id', 'caption', 'metadata']
NEW_COLUMNS = ['id', 'message_id', 'chat_id', 'file_name', 'file_id',
               'category_id', 'view_count', 'upload_date', 'grouping_key',
               'caption', 'metadata']


class MigrateRetentionTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, migrate_database, 'DB_CONFIG', None)
        migrate_database.DB_CONFIG = None
        self.output = []

    def _connection(self, **kwargs):
        tables = kwargs.pop('tables', {'videoarchive': True, 'video_archive': True})
        columns = kwargs.pop('columns', {'videoarchive': list(OLD_COLUMNS),
                                        'video_archive': list(NEW_COLUMNS)})
        counts = kwargs.pop('counts', {'videoarchive': 2, 'video_archive': 0,
                                      'bot_users': 0, 'categories': 0})
        return MigrateConnection(tables, columns, counts, **kwargs)

    def _run(self, connection, answer='yes'):
        with support.env(DATABASE_URL='postgresql://user:pass@localhost:5432/testdb'):
            with contextlib.redirect_stdout(io.StringIO()):
                return migrate_database.main(
                    connection=connection,
                    ask=lambda _prompt: answer,
                    out=self.output.append)

    def test_failed_migration_rolls_back_and_retains_originals(self):
        conn = self._connection(fail_insert=True)
        code = self._run(conn)

        self.assertEqual(code, 1)
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(conn.commits, 0)
        self.assertTrue(conn.closed)
        self.assertEqual(conn.dropped(), [])                   # never DROP ... CASCADE
        joined = '\n'.join(self.output)
        self.assertIn('❌ فشل النسخ', joined)
        self.assertIn('لم يُحذف أي جدول', joined)

    def test_incompatible_column_mapping_skips_and_retains_originals(self):
        conn = self._connection(columns={'videoarchive': ['unrelated_column'],
                                        'video_archive': list(NEW_COLUMNS)})
        code = self._run(conn)

        self.assertEqual(code, 1)
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(conn.dropped(), [])
        self.assertFalse(any(text.startswith('INSERT') for text, _p in conn.executed))

    def test_successful_nonempty_copy_still_never_drops_on_confirm_yes(self):
        conn = self._connection(inserted=2)
        code = self._run(conn, answer='نعم')

        self.assertEqual(code, 0)
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.rollbacks, 0)
        self.assertEqual(conn.dropped(), [])                   # no DROP TABLE/SEQUENCE at all
        joined = '\n'.join(self.output)
        self.assertIn('تنظيف يدوي مطلوب', joined)               # reviewed cleanup notice
        self.assertIn('DROP TABLE IF EXISTS "videoarchive";', joined)   # plan printed only
        self.assertIn('يلزم تنظيف يدوي مُراجَع', joined)
        self.assertIn('لم يتم التحقق من تكافؤ البيانات', joined)

    def test_copy_conflict_is_reported_not_claimed_as_full_success(self):
        conn = self._connection(inserted=1)
        code = self._run(conn)

        self.assertEqual(code, 0)
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.dropped(), [])
        joined = '\n'.join(self.output)
        self.assertIn('نُسخ 1 من 2', joined)
        self.assertIn('لم يتم التحقق من تكافؤ البيانات', joined)

    def test_cancel_changes_nothing(self):
        conn = self._connection()
        code = self._run(conn, answer='no')

        self.assertEqual(code, 0)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(conn.rollbacks, 0)
        self.assertFalse(any(text.startswith('INSERT') for text, _p in conn.executed))

    def test_import_has_no_exit_or_connect(self):
        with support.env():
            importlib.reload(migrate_database)
        self.assertIsNone(migrate_database.DB_CONFIG)
        with support.env():
            with self.assertRaises(SystemExit):
                migrate_database._db_config()

    def test_no_drop_execution_path_in_source(self):
        source = inspect.getsource(migrate_database)
        self.assertNotIn('DROP TABLE IF EXISTS {table} CASCADE', source)
        self.assertNotIn('cursor.execute(f"DROP', source)
        for statement in migrate_database.manual_cleanup_plan(['videoarchive']):
            self.assertIsInstance(statement, str)


# ---------------------------------------------------------------------------
# 5) stream_utils: fail closed without a configured secret
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def signing_secret(value):
    saved = os.environ.get('LINK_SIGNING_SECRET')
    try:
        if value is None:
            os.environ.pop('LINK_SIGNING_SECRET', None)
        else:
            os.environ['LINK_SIGNING_SECRET'] = value
        yield
    finally:
        if saved is None:
            os.environ.pop('LINK_SIGNING_SECRET', None)
        else:
            os.environ['LINK_SIGNING_SECRET'] = saved


class StreamSecretTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        original = config.BOT_TOKEN
        self.addCleanup(setattr, config, 'BOT_TOKEN', original)
        config.BOT_TOKEN = None

    def test_missing_secret_fails_closed(self):
        with signing_secret(None):
            with self.assertRaises(stream_utils.StreamTokenConfigError):
                stream_utils.encode_stream_token(3)
            self.assertIsNone(stream_utils.decode_stream_token('abc.def'))

    def test_configured_secret_roundtrip_and_bad_signature(self):
        with signing_secret('configured-secret'):
            token = stream_utils.encode_stream_token(42)
            self.assertEqual(stream_utils.decode_stream_token(token), {'video_id': 42})
            payload, _signature = token.split('.')
            with self.assertRaises(ValueError):
                stream_utils.decode_stream_token(payload + '.tampered')

    def test_bot_token_fallback_is_preserved_as_configured_secret(self):
        with signing_secret(None):
            config.BOT_TOKEN = '123456:bot-token'
            token = stream_utils.encode_stream_token(7)
            self.assertEqual(stream_utils.decode_stream_token(token), {'video_id': 7})

    def test_public_default_secret_is_gone(self):
        self.assertNotIn('default-link-secret', inspect.getsource(stream_utils))


# ---------------------------------------------------------------------------
# 6) Import safety for operator/scratch modules
# ---------------------------------------------------------------------------

class ImportSafetyTest(support.OfflineTestCase):
    def test_scratch_check_counts_does_not_connect_at_import(self):
        path = os.path.join(ROOT, 'scratch', 'check_counts.py')
        spec = importlib.util.spec_from_file_location('scratch_check_counts', path)
        module = importlib.util.module_from_spec(spec)
        with support.env():
            spec.loader.exec_module(module)          # would raise if it connected
        self.assertTrue(callable(module.main))
        with support.env():
            self.assertEqual(module.main(), 1)       # no DATABASE_URL: clear error, no connect

    def test_fetch_history_is_retired_before_network(self):
        with support.env():
            importlib.reload(fetch_history)
        self.assertFalse(getattr(fetch_history, 'bot', None))   # no import-time client
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            self.assertEqual(fetch_history.main(), 2)
        self.assertIn('معطّل', captured.getvalue())

    def test_check_file_ids_has_no_client_or_exit(self):
        with support.env():
            importlib.reload(check_file_ids)
        self.assertFalse(hasattr(check_file_ids, 'bot'))
        self.assertTrue(callable(check_file_ids.check_file_ids))

    def test_thumbnail_clis_have_no_import_time_client(self):
        for module in (update_thumbnails, extract_channel_thumbnails):
            with self.subTest(module=module.__name__):
                with support.env():
                    importlib.reload(module)
                self.assertIsNone(module.bot)


if __name__ == '__main__':
    unittest.main()