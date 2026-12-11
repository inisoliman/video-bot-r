"""Explicit integration check against a disposable LOCAL PostgreSQL (fake Telegram).

Run separately, never via unittest discover:
    python tests/season_queue_postgres_check.py --port <disposable-container-port>
Creates and drops only its own random schema. Never reads DATABASE_URL or backup data.
"""
import argparse
import contextlib
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from telebot import apihelper

import db_manager as db
from season_queue import QueueStore
from handlers.season_worker import SeasonWorker


def episode(video_id, number):
    return dict(id=video_id, chat_id=-100555, message_id=100+video_id,
                metadata=dict(episode_number=number))


class PostgresQueueTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = 'season_check_' + uuid.uuid4().hex
        cls.dsn = dict(host='127.0.0.1', port=PORT, user='postgres', dbname='postgres', connect_timeout=5)
        with psycopg2.connect(**cls.dsn) as conn:
            with conn.cursor() as cursor:
                cursor.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(cls.schema)))
        cls.addClassCleanup(cls.drop_schema)
        with mock.patch.object(db, 'get_db_connection', cls.connect):
            db.verify_and_repair_schema()
            db.verify_and_repair_schema()  # idempotent migration, same transaction path as boot

    @classmethod
    def drop_schema(cls):
        with psycopg2.connect(**cls.dsn) as conn:
            with conn.cursor() as cursor:
                cursor.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(cls.schema)))

    @classmethod
    @contextlib.contextmanager
    def connect(cls):
        conn = psycopg2.connect(**cls.dsn)
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(cls.schema)))
            conn.commit()
            yield conn
        finally:
            conn.close()

    def query(self, statement, params=()):
        with self.connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(statement, params)
                rows = cursor.fetchall() if cursor.description else []
            conn.commit()
            return rows

    def setUp(self):
        self.query('TRUNCATE season_delivery_items,season_delivery_jobs,user_history,video_archive RESTART IDENTITY CASCADE')
        for video_id in (1, 2, 3):
            self.query('INSERT INTO video_archive (id,message_id,chat_id,view_count) VALUES (%s,%s,%s,0)',
                       (video_id, 100+video_id, -100555))
        self.store = QueueStore(self.connect)
        self.bot = mock.Mock()
        self.bot.copy_message.side_effect = lambda *a, **kw: SimpleNamespace(message_id=900+a[2])
        self.request = dict(chat_id=500, user_id=500, progress_message_id=20,
                            title='series', quality='720p', missing=1, pace=1.1)
        self.owner = dict(chat_id=500, user_id=500)
        # HTTP can never leave the process, even if the fake bot is accidentally removed.
        self.enterContext(mock.patch.object(apihelper, '_make_request', side_effect=AssertionError('Telegram blocked')))

    def enqueue(self, episodes=None):
        return self.store.enqueue(self.request, episodes or [episode(1, 1), episode(3, 2), episode(2, 10)])['id']

    def worker(self):
        return SeasonWorker(self.bot, QueueStore(self.connect))

    def make_due(self, job_id):
        self.query("UPDATE season_delivery_jobs SET next_at=NOW()-INTERVAL '1 second' WHERE id=%s", (job_id,))

    def drain(self, job_id):
        for _ in range(5):
            self.make_due(job_id)
            self.worker().run_once()

    def test_restart_resumes_pending_in_order_and_stats_match_confirmed_receipts(self):
        job_id = self.enqueue()
        self.worker().run_once()
        self.assertEqual(self.store.get(job_id)['sent_count'], 1)
        self.drain(job_id)  # a new worker/store each tick, same persisted DB
        self.assertEqual([call.args[2] for call in self.bot.copy_message.call_args_list], [101, 103, 102])
        self.assertEqual(self.store.get(job_id)['status'], 'completed')
        self.assertEqual(self.query('SELECT SUM(view_count) AS n FROM video_archive')[0]['n'], 3)
        self.assertEqual(len(self.query('SELECT * FROM user_history')), 3)

    def test_no_second_worker_sends_while_first_is_in_telegram(self):
        job_id = self.enqueue()
        entered, release = threading.Event(), threading.Event()
        errors = []
        def blocked_copy(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise AssertionError('test barrier timeout')
            return SimpleNamespace(message_id=900)
        self.bot.copy_message.side_effect = blocked_copy
        def first():
            try:
                self.worker().run_once()
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=first)
        thread.start()
        try:
            self.assertTrue(entered.wait(8))
            self.worker().run_once()
            self.assertEqual(self.bot.copy_message.call_count, 1)
            self.assertEqual(self.store.get(job_id)['status'], 'running')
        finally:
            release.set()
            thread.join(8)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.store.get(job_id)['sent_count'], 1)

    def test_two_simultaneous_enqueues_create_one_snapshot(self):
        barrier = threading.Barrier(2)
        outcomes, errors = [], []
        def enqueue():
            try:
                barrier.wait(8)
                outcomes.append(self.store.enqueue(self.request, [episode(1, 1)]))
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=enqueue) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(8)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sum(job is not None for job in outcomes), 1)
        self.assertEqual(len(self.query('SELECT * FROM season_delivery_items')), 1)

    def test_stop_before_claim_is_durable(self):
        job_id = self.enqueue()
        self.assertTrue(self.store.cancel(job_id, self.owner))
        self.drain(job_id)
        self.bot.copy_message.assert_not_called()
        self.assertEqual(self.store.get(job_id)['status'], 'cancelled')

    def test_stop_after_intent_but_before_http_sends_nothing(self):
        job_id = self.enqueue()
        with self.store.lock_job(job_id) as session:
            pending = session.prepare()
            self.store.cancel(job_id, self.owner)
            self.assertFalse(session.may_send(pending))
        self.drain(job_id)
        self.bot.copy_message.assert_not_called()

    def test_stop_during_http_counts_ack_but_never_sends_next_episode(self):
        job_id = self.enqueue()
        def copy_and_stop(*args, **kwargs):
            self.store.cancel(job_id, self.owner)
            self.assertIsNone(self.store.enqueue(self.request, [episode(1, 1)]))
            return SimpleNamespace(message_id=900)
        self.bot.copy_message.side_effect = copy_and_stop
        self.drain(job_id)
        self.bot.copy_message.assert_called_once()
        self.assertEqual((self.store.get(job_id)['sent_count'], self.store.get(job_id)['status']), (1, 'cancelled'))
        self.assertEqual(len(self.query('SELECT * FROM user_history')), 1)

    def test_429_deadline_survives_restart_and_stop_cancels_wait(self):
        job_id = self.enqueue()
        self.bot.copy_message.side_effect = apihelper.ApiTelegramException('copyMessage', {},
            dict(error_code=429, description='rate limit', parameters=dict(retry_after=3600)))
        self.worker().run_once()
        self.assertEqual(self.query('SELECT status FROM season_delivery_items ORDER BY position')[0]['status'], 'pending')
        self.assertGreater(self.query('SELECT EXTRACT(EPOCH FROM next_at-NOW()) AS delay FROM season_delivery_jobs')[0]['delay'], 3590)
        self.worker().run_once()
        self.bot.copy_message.assert_called_once()
        self.store.cancel(job_id, self.owner)
        self.drain(job_id)
        self.bot.copy_message.assert_called_once()
        self.assertEqual(self.store.get(job_id)['sent_count'], 0)

    def test_429_retries_same_episode_only_after_persisted_deadline(self):
        job_id = self.enqueue()
        error = apihelper.ApiTelegramException('copyMessage', {},
            dict(error_code=429, description='rate limit', parameters=dict(retry_after=3600)))
        self.bot.copy_message.side_effect = [error, SimpleNamespace(message_id=90),
                                             SimpleNamespace(message_id=91), SimpleNamespace(message_id=92)]
        self.worker().run_once()
        self.drain(job_id)
        self.assertEqual([call.args[2] for call in self.bot.copy_message.call_args_list], [101, 101, 103, 102])
        self.assertEqual(self.store.get(job_id)['sent_count'], 3)

    def test_transport_unknown_stops_without_automatic_replay_or_stats(self):
        job_id = self.enqueue()
        self.bot.copy_message.side_effect = TimeoutError('response lost')
        self.drain(job_id)
        self.bot.copy_message.assert_called_once()
        self.assertEqual((self.store.get(job_id)['sent_count'], self.store.get(job_id)['status']), (0, 'uncertain'))
        self.assertEqual(self.query('SELECT SUM(view_count) AS n FROM video_archive')[0]['n'], 0)

    def test_restart_after_intent_never_replays_even_when_http_may_not_have_started(self):
        job_id = self.enqueue()
        with self.store.lock_job(job_id) as session:
            session.prepare()
        self.drain(job_id)
        self.bot.copy_message.assert_not_called()
        self.assertEqual(self.store.get(job_id)['status'], 'uncertain')

    def test_actual_process_death_releases_lock_but_keeps_sending_intent(self):
        job_id = self.enqueue()
        child_code = """
import contextlib,sys,psycopg2
from season_queue import QueueStore
@contextlib.contextmanager
def connect():
    c=psycopg2.connect(host='127.0.0.1',port=int(sys.argv[1]),user='postgres',dbname='postgres')
    with c.cursor() as x: x.execute('SET search_path TO '+sys.argv[2])
    c.commit()
    try: yield c
    finally: c.close()
with QueueStore(connect).lock_job(int(sys.argv[3])) as s:
    s.prepare()
    print('prepared',flush=True)
    sys.stdin.read()
"""
        child = subprocess.Popen([sys.executable, '-u', '-c', child_code, str(PORT), self.schema, str(job_id)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        prepared, output = threading.Event(), []
        def read_prepared():
            output.append(child.stdout.readline().strip())
            prepared.set()
        reader = threading.Thread(target=read_prepared, daemon=True)
        reader.start()
        try:
            self.assertTrue(prepared.wait(8), 'child never committed its intent')
            self.assertEqual(output, ['prepared'])
            self.worker().run_once()  # the real second process still owns the lock
            self.bot.copy_message.assert_not_called()
        finally:
            child.kill()
            child.communicate(timeout=8)
            reader.join(1)
        self.drain(job_id)
        self.bot.copy_message.assert_not_called()
        self.assertEqual(self.store.get(job_id)['status'], 'uncertain')

    def test_receipt_saved_but_commit_response_lost_does_not_resend(self):
        from season_queue import JobSession
        job_id = self.enqueue()
        original = JobSession.confirmed
        def confirmed_then_lost(session, episode, message_id):
            original(session, episode, message_id)
            raise psycopg2.OperationalError('commit ack lost')
        with mock.patch.object(JobSession, 'confirmed', confirmed_then_lost):
            self.worker().run_once()
        self.drain(job_id)
        self.assertEqual([call.args[2] for call in self.bot.copy_message.call_args_list], [101, 103, 102])
        self.assertEqual(self.store.get(job_id)['sent_count'], 3)

    def test_receipt_not_saved_after_confirmed_http_is_never_replayed(self):
        from season_queue import JobSession
        job_id = self.enqueue()
        with mock.patch.object(JobSession, 'confirmed', side_effect=psycopg2.OperationalError('DB down')):
            self.worker().run_once()
        self.drain(job_id)
        self.bot.copy_message.assert_called_once()
        self.assertEqual(self.store.get(job_id)['status'], 'uncertain')

    def test_stats_failure_then_restart_reconciles_once_without_media_replay(self):
        job_id = self.enqueue()
        # A real SQL failure rolls back view increment as well as history/receipt flag.
        self.query('ALTER TABLE user_history RENAME TO history_temporarily_unavailable')
        try:
            self.drain(job_id)
            self.assertEqual(self.bot.copy_message.call_count, 3)
            self.assertEqual(self.query('SELECT SUM(view_count) AS n FROM video_archive')[0]['n'], 0)
        finally:
            self.query('ALTER TABLE history_temporarily_unavailable RENAME TO user_history')
        self.drain(job_id)
        self.assertEqual(self.bot.copy_message.call_count, 3)
        self.assertEqual(self.query('SELECT SUM(view_count) AS n FROM video_archive')[0]['n'], 3)
        self.assertEqual(len(self.query('SELECT * FROM user_history')), 3)

    def test_stats_commit_ack_loss_does_not_double_count(self):
        job_id = self.enqueue([episode(1, 1)])
        with mock.patch.object(QueueStore, 'record_statistics', return_value=False):
            self.worker().run_once()
        class LostAck:
            def __init__(self, conn):
                self.conn = conn
            def __getattr__(self, name):
                return getattr(self.conn, name)
            def commit(self):
                self.conn.commit()
                raise psycopg2.OperationalError('commit ack lost')
        @contextlib.contextmanager
        def connect():
            with self.connect() as conn:
                yield LostAck(conn)
        with self.assertRaises(psycopg2.OperationalError):
            QueueStore(connect).record_statistics()
        self.assertFalse(QueueStore(self.connect).record_statistics())
        self.assertEqual(self.query('SELECT view_count FROM video_archive WHERE id=1')[0]['view_count'], 1)
        self.assertEqual(self.store.get(job_id)['status'], 'completed')

    def test_enqueue_failure_rolls_back_whole_snapshot(self):
        with self.assertRaises(psycopg2.IntegrityError):
            self.store.enqueue(self.request, [episode(1, 1), episode(2, 1)])
        self.assertEqual(self.query('SELECT * FROM season_delivery_jobs'), [])
        self.assertEqual(self.query('SELECT * FROM season_delivery_items'), [])

    def test_wrong_owner_or_chat_does_not_cancel(self):
        job_id = self.enqueue()
        for owner in (dict(user_id=501, chat_id=500), dict(user_id=500, chat_id=-100)):
            self.assertFalse(self.store.cancel(job_id, owner))
        self.assertFalse(self.store.get(job_id)['stop_requested'])

    def test_stop_while_rejected_http_returns_cancels_retry(self):
        job_id = self.enqueue()
        def reject_and_stop(*args, **kwargs):
            self.store.cancel(job_id, self.owner)
            raise apihelper.ApiTelegramException('copyMessage', {},
                dict(error_code=429, description='rate limit', parameters=dict(retry_after=3600)))
        self.bot.copy_message.side_effect = reject_and_stop
        self.drain(job_id)
        self.bot.copy_message.assert_called_once()
        self.assertEqual(self.store.get(job_id)['status'], 'cancelled')

    def test_lock_is_released_before_a_pooled_connection_can_be_reused(self):
        job_id = self.enqueue()
        with self.connect() as retained_connection:
            pooled = QueueStore(lambda: contextlib.nullcontext(retained_connection))
            with self.assertRaises(RuntimeError):
                with pooled.lock_job(job_id) as session:
                    session.prepare()
                    raise RuntimeError('worker failed after intent')
            with self.store.lock_job(job_id) as session:
                self.assertIsNotNone(session)

            with pooled.lock_job(job_id) as session:
                self.assertIsNotNone(session)
            with self.store.lock_job(job_id) as session:
                self.assertIsNotNone(session)

    def test_unknown_lock_acquisition_discards_session_instead_of_leaking_lock(self):
        import season_queue
        job_id = self.enqueue()
        original = season_queue._query
        def query_then_lose_response(conn, statement, params=(), fetch='one'):
            reply = original(conn, statement, params, fetch)
            if 'pg_try_advisory_lock' in statement:
                raise RuntimeError('acquisition response lost')
            return reply
        with self.connect() as retained_connection:
            pooled = QueueStore(lambda: contextlib.nullcontext(retained_connection))
            with mock.patch.object(season_queue, '_query', query_then_lose_response):
                with self.assertRaises(RuntimeError):
                    with pooled.lock_job(job_id):
                        self.fail('unconfirmed acquisition must not yield a session')
            self.assertTrue(retained_connection.closed, 'uncertain lock ownership leaked to the pool')
            with self.store.lock_job(job_id) as session:
                self.assertIsNotNone(session)

    def test_statistics_workers_do_not_double_count_receipts(self):
        job_id = self.enqueue()
        with mock.patch.object(QueueStore, 'record_statistics', return_value=False):
            self.drain(job_id)
        barrier = threading.Barrier(2)
        errors = []
        def record():
            try:
                barrier.wait(8)
                for _ in range(4):
                    self.store.record_statistics()
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=record) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(8)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.query('SELECT SUM(view_count) AS n FROM video_archive')[0]['n'], 3)

    def test_snapshot_is_not_changed_by_archive_edits_after_enqueue(self):
        job_id = self.enqueue()
        self.query('UPDATE video_archive SET message_id=message_id+1000,chat_id=-200')
        self.drain(job_id)
        self.assertEqual([call.args[1:3] for call in self.bot.copy_message.call_args_list],
                         [(-100555,101), (-100555,103), (-100555,102)])

    def test_progress_edit_failure_cannot_replay_media(self):
        job_id = self.enqueue()
        self.bot.edit_message_text.side_effect = TimeoutError('edit lost')
        self.drain(job_id)
        self.assertEqual(self.bot.copy_message.call_count, 3)
        self.assertEqual(self.store.get(job_id)['sent_count'], 3)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', required=True, type=int)
    PORT = parser.parse_args().port
    unittest.main(argv=[sys.argv[0]], verbosity=2)
