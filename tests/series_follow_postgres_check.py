"""Phase 5 on disposable LOCAL PostgreSQL. Telegram blocked, no environment DSNs.

Run explicitly: python tests/series_follow_postgres_check.py --port <local-port>
The fixture creates a random schema, runs real bootstrap twice, and drops it finally.
"""

import argparse
import json
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import season_queue_postgres_check as fixture
from series_follow import FollowStore, FollowSession
from handlers import follow_notifications as follows, helpers
from telebot import apihelper

db = fixture.db


class SeriesFollowPostgresTest(unittest.TestCase):
    setUpClass = classmethod(fixture.PostgresQueueTest.setUpClass.__func__)
    drop_schema = classmethod(fixture.PostgresQueueTest.drop_schema.__func__)
    connect = classmethod(fixture.PostgresQueueTest.connect.__func__)
    query = fixture.PostgresQueueTest.query

    def setUp(self):
        fixture.PostgresQueueTest.setUp(self)
        self.query('TRUNCATE series_follows RESTART IDENTITY CASCADE')
        self.store = FollowStore(self.connect)
        self.enterContext(mock.patch.object(helpers, 'check_subscription', return_value=(True, [])))
        self.enterContext(mock.patch.object(db, 'get_db_connection', self.connect))
        self.enterContext(mock.patch.object(apihelper, 'RETRY_ON_ERROR', False))
        self.bot.send_message.return_value = SimpleNamespace(message_id=999)
        self.video(1, 1)

    def video(self, video_id, episode, season=1, **overrides):
        metadata = dict(series_name='Series', season_number=season, episode_number=episode,
                        quality_resolution='720p', status='subtitled')
        metadata.update(overrides)
        self.query('''INSERT INTO video_archive(id,message_id,chat_id,metadata)
            VALUES (%s,%s,-100555,%s::jsonb) ON CONFLICT(id) DO UPDATE SET metadata=EXCLUDED.metadata''',
            (video_id, 100+video_id, json.dumps(metadata)))
        return self.query('SELECT * FROM video_archive WHERE id=%s', (video_id,))[0]

    def follow(self, user_id=500):
        return self.store.enable(user_id, self.query('SELECT * FROM video_archive WHERE id=1')[0])

    def poll(self):
        follows.FollowWorker(self.bot, FollowStore(self.connect)).run_once()

    def due(self):
        self.query("UPDATE series_follows SET next_at=NOW()-INTERVAL '1 second'")

    def statuses(self):
        return [(row['season'], row['episode'], row['status']) for row in
                self.query('SELECT * FROM series_notifications ORDER BY season,episode')]

    def test_baseline_quality_duplicates_reindex_and_new_season(self):
        self.follow()
        self.poll()
        self.bot.send_message.assert_not_called()
        self.video(4, 1, quality_resolution='1080p')
        self.due()
        self.poll()
        self.bot.send_message.assert_not_called()
        self.video(5, 1, season=2)
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.statuses(), [(1, 1, 'baseline'), (2, 1, 'sent')])
        self.query('DELETE FROM video_archive WHERE id=5')
        self.video(6, 1, season=2)
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)

    def test_category_edition_and_unrelated_series_do_not_notify(self):
        self.follow()
        self.video(4, 2, status='dubbed')
        self.video(5, 3, series_name='unrelated')
        self.video(6, 4)
        self.query("INSERT INTO categories(id,name,full_path) VALUES (9,'other','other') ON CONFLICT DO NOTHING")
        self.query('UPDATE video_archive SET category_id=9 WHERE id=6')
        self.poll()
        self.bot.send_message.assert_not_called()

    def test_cancel_before_http_and_reenable_baselines_inactive_backlog(self):
        follow_id = self.follow()
        self.video(4, 2)
        with self.store.poll_session() as session:
            notice = session.prepare()
            self.assertFalse(self.store.disable(501, follow_id))
            self.assertTrue(self.store.disable(500, follow_id))
            self.assertFalse(session.begin_send(notice))
        self.video(5, 3)
        self.assertEqual(self.follow(), follow_id)
        self.poll()
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.statuses(), [(1, 1, 'baseline'), (1, 2, 'cancelled'), (1, 3, 'baseline')])

    def test_cancel_during_http_and_second_worker_cannot_duplicate(self):
        follow_id = self.follow()
        self.video(4, 2)
        self.video(5, 3)
        def in_flight(*args, **kwargs):
            self.assertTrue(self.store.disable(500, follow_id))  # another real connection; no row lock during HTTP
            self.poll()  # another session cannot claim global sender lock
            return SimpleNamespace(message_id=999)
        self.bot.send_message.side_effect = in_flight
        self.poll()
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.statuses(), [(1, 1, 'baseline'), (1, 2, 'sent'), (1, 3, 'cancelled')])

    def test_cancel_and_reenable_during_429_does_not_revive_old_intent(self):
        follow_id = self.follow()
        self.video(4, 2)
        def reject(*args, **kwargs):
            self.store.disable(500, follow_id)
            self.follow()
            raise apihelper.ApiTelegramException('sendMessage', None,
                dict(error_code=429, description='offline', parameters={'retry_after': 120}))
        self.bot.send_message.side_effect = reject
        self.poll()
        self.bot.send_message.side_effect = None
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.statuses()[-1], (1, 2, 'cancelled'))

    def test_429_deadline_is_durable_across_worker_restart(self):
        self.follow()
        self.video(4, 2)
        self.bot.send_message.side_effect = apihelper.ApiTelegramException('sendMessage', None,
            dict(error_code=429, description='offline', parameters={'retry_after': 120}))
        self.poll()
        self.assertEqual(self.query('SELECT next_at>NOW()+INTERVAL \'110 seconds\' AS delayed FROM series_follows')[0]['delayed'], True)
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.bot.send_message.side_effect = None
        self.due()
        self.poll()
        self.assertEqual(self.statuses()[-1], (1, 2, 'sent'))

    def test_crash_after_intent_and_timeout_are_not_replayed(self):
        self.follow()
        self.video(4, 2)
        with self.store.poll_session() as session:
            notice = session.prepare()
            self.assertTrue(session.begin_send(notice))
        self.due()
        self.poll()
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.statuses()[-1], (1, 2, 'uncertain'))
        self.video(5, 3)
        self.bot.send_message.side_effect = TimeoutError('offline')
        self.due()
        self.poll()
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.statuses()[-1], (1, 3, 'uncertain'))

    def test_receipt_failure_and_schema_unlock_never_replay_http(self):
        self.follow()
        self.video(4, 2)
        original = FollowSession.finish
        def fail_receipt(session, notice, status, message_id=None):
            if status == 'sent':
                raise RuntimeError('lost database acknowledgement')
            original(session, notice, status, message_id)
        with mock.patch.object(FollowSession, 'finish', fail_receipt):
            with self.assertRaises(RuntimeError):
                self.poll()
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.statuses()[-1], (1, 2, 'uncertain'))

    def test_reindex_pending_episode_and_metadata_change_before_http(self):
        self.follow()
        self.video(4, 2)
        with self.store.poll_session() as session:
            notice = session.prepare()
            self.video(4, 2, status='dubbed')
            self.assertFalse(session.begin_send(notice))
        self.bot.send_message.assert_not_called()
        self.video(5, 3)
        with mock.patch.object(helpers, 'check_subscription', return_value=(False, [])):
            self.due()
            self.poll()
        self.query('DELETE FROM video_archive WHERE id=5')
        self.video(6, 3)
        self.due()
        self.poll()
        self.assertIn('season::6', str(self.bot.send_message.call_args.kwargs['reply_markup'].to_dict()))

    def test_two_concurrent_opt_ins_create_one_follow_and_one_baseline(self):
        barrier = threading.Barrier(2)
        outcomes, errors = [], []
        def enable():
            try:
                barrier.wait(8)
                outcomes.append(self.follow())
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=enable) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(8)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(len(self.query('SELECT * FROM series_follows')), 1)
        self.assertEqual(self.statuses(), [(1, 1, 'baseline')])

    def test_account_cleanup_cascades_notification_data(self):
        self.follow()
        self.query('INSERT INTO bot_users(user_id) VALUES (500) ON CONFLICT DO NOTHING')
        self.assertTrue(db.delete_bot_user(500))
        self.assertEqual(self.query('SELECT * FROM series_follows'), [])
        self.assertEqual(self.query('SELECT * FROM series_notifications'), [])

    def test_403_disables_future_alerts(self):
        self.follow()
        self.video(4, 2)
        self.bot.send_message.side_effect = apihelper.ApiTelegramException('sendMessage', None,
            dict(error_code=403, description='offline'))
        self.poll()
        self.video(5, 3)
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertFalse(self.query('SELECT active FROM series_follows')[0]['active'])

    def test_private_callback_through_worker_then_cancel_has_no_video_or_statistics(self):
        call = SimpleNamespace(id='consent', from_user=SimpleNamespace(id=500),
            message=SimpleNamespace(chat=SimpleNamespace(id=500, type='private')))
        with mock.patch.object(follows, 'FollowStore', return_value=self.store):
            follows.dispatch(self.bot, call, 'follow_series', '1')
        self.assertEqual(len(self.query('SELECT * FROM series_follows WHERE active')), 1)
        self.bot.send_message.reset_mock()
        self.video(4, 2)
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertEqual(self.query('SELECT * FROM user_history'), [])
        self.bot.copy_message.assert_not_called()
        follow_id = self.query('SELECT id FROM series_follows')[0]['id']
        with mock.patch.object(follows, 'FollowStore', return_value=self.store):
            follows.dispatch(self.bot, call, 'follow_stop', str(follow_id))
        self.video(5, 3)
        self.due()
        self.poll()
        self.assertEqual(self.bot.send_message.call_count, 1)

    def test_failed_retry_deadline_transaction_never_restores_unsafe_pending(self):
        self.follow()
        self.video(4, 2)
        self.bot.send_message.side_effect = apihelper.ApiTelegramException('sendMessage', None,
            dict(error_code=429, description='offline', parameters={'retry_after': 120}))
        class FailedCommit:
            def __init__(self, conn):
                self.conn = conn
            def __getattr__(self, name):
                return getattr(self.conn, name)
            def commit(self):
                raise RuntimeError('retry deadline commit failed')
        original = FollowSession.retry
        def fail_commit(session, notice, seconds):
            with mock.patch.object(session, 'conn', FailedCommit(session.conn)):
                original(session, notice, seconds)
        with mock.patch.object(FollowSession, 'retry', fail_commit):
            with self.assertRaises(RuntimeError):
                self.poll()
        self.assertEqual(self.statuses()[-1], (1, 2, 'sending'))
        self.due()
        self.poll()
        self.assertEqual(self.statuses()[-1], (1, 2, 'uncertain'))
        self.assertEqual(self.bot.send_message.call_count, 1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', required=True, type=int)
    fixture.PORT = parser.parse_args().port
    unittest.main(argv=[sys.argv[0]], verbosity=2)
