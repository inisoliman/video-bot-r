"""Phase 4 checks on disposable LOCAL PostgreSQL; fake Telegram, no env credentials.

Run explicitly: python tests/episode_progress_postgres_check.py --port <local-port>
Uses the season integration fixture's random schema and automatic schema cleanup.
"""

import argparse
import sys
import unittest
from unittest import mock

import season_queue_postgres_check as queue_checks
from season_queue_postgres_check import episode

db = queue_checks.db


class EpisodeProgressPostgresTest(unittest.TestCase):
    setUpClass = classmethod(queue_checks.PostgresQueueTest.setUpClass.__func__)
    drop_schema = classmethod(queue_checks.PostgresQueueTest.drop_schema.__func__)
    connect = classmethod(queue_checks.PostgresQueueTest.connect.__func__)
    query = queue_checks.PostgresQueueTest.query
    enqueue = queue_checks.PostgresQueueTest.enqueue
    worker = queue_checks.PostgresQueueTest.worker
    drain = queue_checks.PostgresQueueTest.drain
    make_due = queue_checks.PostgresQueueTest.make_due

    def setUp(self):
        queue_checks.PostgresQueueTest.setUp(self)
        self.query('TRUNCATE user_delivery_preferences')
        self.enterContext(mock.patch.object(db, 'get_db_connection', self.connect))

    def test_legacy_history_does_not_become_confirmed_and_new_send_does(self):
        self.query('INSERT INTO user_history(user_id,video_id) VALUES (500,1)')
        self.assertIsNone(db.get_last_confirmed_episode(500, [1, 2, 3]))
        self.assertTrue(db.add_to_history(500, 1))
        self.assertEqual(db.get_last_confirmed_episode(500, [1, 2, 3])['video_id'], 1)
        self.assertIsNone(db.get_last_confirmed_episode(501, [1, 2, 3]))

    def test_preference_round_trip_clear_and_account_cleanup(self):
        self.assertIsNone(db.get_delivery_quality(500))
        db.set_delivery_quality(500, '1080p')
        self.assertEqual(db.get_delivery_quality(500), '1080p')
        self.assertIsNone(db.get_delivery_quality(501))
        db.set_delivery_quality(500, None)
        self.assertIsNone(db.get_delivery_quality(500))
        db.set_delivery_quality(500, '720p')
        self.query('INSERT INTO bot_users(user_id) VALUES (500) ON CONFLICT DO NOTHING')
        self.assertTrue(db.delete_bot_user(500))
        self.assertIsNone(db.get_delivery_quality(500))

    def test_confirmed_receipt_is_visible_before_statistics_and_reconciliation_cannot_regress_time(self):
        job_id = self.enqueue([episode(2, 2)])
        self.store.record_statistics = mock.Mock()  # delay reconciliation, not delivery
        from handlers.season_worker import SeasonWorker
        SeasonWorker(self.bot, self.store).run_once()
        self.assertEqual(self.store.get(job_id)['status'], 'completed')
        self.assertEqual(self.query('SELECT COUNT(*) AS n FROM user_history')[0]['n'], 0)
        self.assertEqual(db.get_last_confirmed_episode(500, [1, 2, 3])['video_id'], 2)
        db.add_to_history(500, 2)  # a newer direct send happened before reconciliation
        newer = db.get_last_confirmed_episode(500, [2])['confirmed_sent_at']
        from season_queue import QueueStore
        QueueStore(self.connect).record_statistics()
        self.assertEqual(db.get_last_confirmed_episode(500, [2])['confirmed_sent_at'], newer)
        self.assertEqual(self.query('SELECT SUM(view_count) AS n FROM video_archive')[0]['n'], 1)

    def test_unknown_or_pending_receipts_do_not_advance_and_receipts_remain_scoped(self):
        job_id = self.enqueue([episode(1, 1)])
        self.assertIsNone(db.get_last_confirmed_episode(500, [1, 2, 3]))
        self.bot.copy_message.side_effect = TimeoutError('unconfirmed')
        self.worker().run_once()
        self.assertEqual(self.store.get(job_id)['status'], 'uncertain')
        self.assertIsNone(db.get_last_confirmed_episode(500, [1, 2, 3]))

    def test_duplicate_key_blocks_repeat_even_after_first_request_finishes(self):
        self.request['dedupe_key'] = 'same-explicit-action'
        job_id = self.enqueue([episode(1, 1)])
        self.drain(job_id)
        self.assertIsNone(self.store.enqueue(self.request, [episode(1, 1)]))
        self.assertEqual(self.bot.copy_message.call_count, 1)
        self.request['dedupe_key'] = 'new-confirmed-position'
        self.assertIsNotNone(self.store.enqueue(self.request, [episode(2, 2)]))

    def test_same_key_is_atomic_for_two_concurrent_enqueues(self):
        self.request['dedupe_key'] = 'concurrent-explicit-action'
        # Original integration test runs two real PostgreSQL connections concurrently.
        queue_checks.PostgresQueueTest.test_two_simultaneous_enqueues_create_one_snapshot(self)

    def test_real_private_callback_enqueues_and_worker_advances_only_after_confirmed_send(self):
        import json
        from types import SimpleNamespace
        from handlers import episode_progress as progress
        for video_id in (1, 2, 3):
            metadata = dict(series_name='series', season_number=1, episode_number=video_id,
                            quality_resolution='720p', status='مترجم')
            self.query('UPDATE video_archive SET metadata=%s::jsonb WHERE id=%s',
                       (json.dumps(metadata), video_id))
        db.add_to_history(500, 1)
        call = SimpleNamespace(id='callback', data='episode_next::2', from_user=SimpleNamespace(id=500),
                               message=SimpleNamespace(message_id=20, chat=SimpleNamespace(type='private', id=500)))
        with mock.patch.object(progress, 'QueueStore', return_value=self.store):
            progress.dispatch(self.bot, call, 'episode_next', '2')
        self.bot.copy_message.assert_not_called()
        self.assertEqual(db.get_last_confirmed_episode(500, [1, 2, 3])['video_id'], 1)
        self.worker().run_once()
        self.bot.copy_message.assert_called_once()
        self.assertEqual(db.get_last_confirmed_episode(500, [1, 2, 3])['video_id'], 2)
        with mock.patch.object(progress, 'QueueStore', return_value=self.store):
            progress.dispatch(self.bot, call, 'episode_next', '2')
        self.worker().run_once()
        self.bot.copy_message.assert_called_once()  # stale callback cannot request episode 3


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', required=True, type=int)
    queue_checks.PORT = parser.parse_args().port
    unittest.main(argv=[sys.argv[0]], verbosity=2)
