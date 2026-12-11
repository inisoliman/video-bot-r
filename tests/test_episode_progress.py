"""Offline continuation behavior: real callbacks/SQL boundaries, no Telegram or DB."""

import support  # noqa: F401: blocks Telegram HTTP and PostgreSQL before production imports
import unittest
from types import SimpleNamespace
from unittest import mock

import telebot
import db_manager as db
import miniapp
from handlers import callback_handlers, episode_progress as progress, helpers
from test_season_delivery import episode


class ProgressStorageTest(unittest.TestCase):
    def test_miniapp_does_not_treat_truthy_values_without_message_id_as_confirmation(self):
        for unconfirmed in (True, SimpleNamespace(message_id=True), SimpleNamespace(message_id=0)):
            bot = SimpleNamespace(copy_message=mock.Mock(return_value=unconfirmed),
                                  send_video=mock.Mock(return_value=unconfirmed))
            video = dict(chat_id=-100555, message_id=101, file_id='offline-file', content_type='VIDEO')
            self.assertFalse(miniapp._deliver(bot, 500, video, 'caption'))

    def test_history_write_marks_only_new_confirmed_delivery_not_legacy_rows(self):
        self.assertEqual(db.EXPECTED_SCHEMA['user_history']['confirmed_sent_at'], 'TIMESTAMPTZ')
        with mock.patch.object(db, 'execute_query', return_value=True) as query:
            self.assertTrue(db.add_to_history(500, 9))
        statement, params = query.call_args.args
        self.assertEqual(params, (500, 9))
        self.assertIn('confirmed_sent_at', statement)
        self.assertIn('clock_timestamp()', statement)
        self.assertTrue(query.call_args.kwargs['commit'])

    def test_progress_reads_owned_receipts_even_before_statistics_reconciliation(self):
        with mock.patch.object(db, 'execute_query_strict', return_value=None) as query:
            self.assertIsNone(db.get_last_confirmed_episode(500, [1, 2]))
        statement, params = query.call_args.args
        self.assertEqual(params, (500, [1, 2], 500, [1, 2]))
        self.assertIn('confirmed_sent_at IS NOT NULL', statement)
        self.assertIn("i.status = 'sent'", statement)
        self.assertIn('UNION ALL', statement)
        self.assertNotIn('stats_recorded', statement)

    def test_preference_is_explicit_strict_and_can_be_cleared(self):
        with mock.patch.object(db, 'execute_query_strict', return_value=True) as query:
            self.assertTrue(db.set_delivery_quality(500, '720p'))
            self.assertEqual(query.call_args.args[1], (500, '720p'))
            self.assertTrue(db.set_delivery_quality(500, None))
            self.assertIn('DELETE', query.call_args.args[0])
        with mock.patch.object(db, 'execute_query_strict', side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                db.get_delivery_quality(500)
        self.assertIn('user_delivery_preferences', db._BOT_USER_DATA_TABLES)


class EpisodeProgressTest(unittest.TestCase):
    def setUp(self):
        self.bot = support.FakeBot()
        self.call = support.make_call('episode_progress::1', user_id=500, chat_id=500)
        self.rows = [episode(1, 1), episode(2, 2), episode(3, 2, '1080p'), episode(4, 3)]
        self.enterContext(mock.patch.object(db, 'get_series_videos', return_value=self.rows))
        self.last = self.enterContext(mock.patch.object(db, 'get_last_confirmed_episode',
            return_value=dict(video_id=1, confirmed_sent_at='2026-12-11T10:00Z')))
        self.quality = self.enterContext(mock.patch.object(db, 'get_delivery_quality', return_value=None))
        self.save = self.enterContext(mock.patch.object(db, 'set_delivery_quality', return_value=True))
        self.history = self.enterContext(mock.patch.object(db, 'add_to_history'))
        self.store = self.enterContext(mock.patch.object(progress, 'QueueStore')).return_value
        self.store.enqueue.return_value = dict(id=7)
        self.store.get.return_value = None
        self.store.active_for.return_value = None

    def dispatch(self, action='episode_progress', video_id='1'):
        self.call.data = f'{action}::{video_id}'
        progress.dispatch(self.bot, self.call, action, video_id)

    def callbacks(self):
        return support.button_callbacks(self.bot.markup_for()[-1])

    def test_shows_last_and_next_with_quality_without_sending_or_saving_preference(self):
        self.dispatch()
        self.assertIn('آخر حلقة أرسلتها: 1', self.bot.last_text())
        self.assertIn('episode_next::2', self.callbacks())
        self.assertIn('episode_last::1', self.callbacks())
        self.assertTrue(all(len(callback.encode()) <= 64 for callback in self.callbacks()))
        self.store.enqueue.assert_not_called()
        self.save.assert_not_called()

    def test_no_confirmed_history_does_not_guess_a_start_or_offer_next(self):
        self.last.return_value = None
        self.dispatch()
        self.assertIn('لا توجد حلقة مؤكدة', self.bot.last_text())
        self.assertFalse(any('episode_next' in item for item in self.callbacks()))

    def test_preferred_quality_selects_exact_next_episode_without_silent_fallback(self):
        self.quality.return_value = '1080p'
        self.dispatch()
        self.assertIn('episode_next::3', self.callbacks())
        self.quality.return_value = '480p'
        self.dispatch()
        self.assertIn('غير متاحة', self.bot.last_text())
        self.assertFalse(any('episode_next' in item for item in self.callbacks()))

    def test_gap_and_season_end_do_not_skip_episode_or_enter_other_season(self):
        self.rows[1]['metadata']['episode_number'] = 10
        self.rows[2]['metadata']['season_number'] = 2
        self.dispatch()
        self.assertFalse(any('episode_next' in item for item in self.callbacks()))

    def test_next_enqueues_one_episode_using_existing_durable_worker_without_advancing_history(self):
        self.dispatch('episode_next', '2')
        request, episodes = self.store.enqueue.call_args.args
        self.assertEqual([row['id'] for row in episodes], [2])
        self.assertEqual((request['chat_id'], request['user_id'], request['quality']), (500, 500, '720p'))
        self.assertEqual(len(request['dedupe_key']), 64)
        self.history.assert_not_called()
        self.assertEqual(self.bot.calls_of('copy_message'), [])

    def test_stale_next_button_cannot_send_a_different_episode_after_progress_changes(self):
        self.last.return_value['video_id'] = 2
        self.dispatch('episode_next', '2')
        self.store.enqueue.assert_not_called()
        self.assertIn('قديم', self.bot.answers()[-1][0])

    def test_duplicate_click_has_same_durable_key_and_does_not_retry_lost_commit(self):
        self.dispatch('episode_next', '2')
        first_key = self.store.enqueue.call_args.args[0]['dedupe_key']
        self.store.enqueue.side_effect = RuntimeError('commit lost')
        self.dispatch('episode_next', '2')
        self.assertEqual(self.store.enqueue.call_count, 2)
        self.assertEqual(first_key, self.store.enqueue.call_args.args[0]['dedupe_key'])
        self.assertIn('لم يتأكد', self.bot.answers()[-1][0])

    def test_resend_last_uses_original_quality_and_only_an_explicit_action(self):
        self.quality.return_value = '1080p'
        self.dispatch('episode_last', '1')
        request, episodes = self.store.enqueue.call_args.args
        self.assertEqual([row['id'] for row in episodes], [1])
        self.assertEqual(request['quality'], '720p')

    def test_preference_is_saved_for_actor_only_and_reset_does_not_send(self):
        self.dispatch('episode_quality', '3')
        self.save.assert_called_once_with(500, '1080p')
        self.dispatch('episode_reset')
        self.assertEqual(self.save.call_args.args, (500, None))
        self.store.enqueue.assert_not_called()

    def test_group_forwarded_or_malformed_callbacks_cannot_read_private_progress(self):
        for chat_type, chat_id in [('supergroup', -1001), ('private', 501)]:
            self.call.message.chat.type, self.call.message.chat.id = chat_type, chat_id
            self.dispatch()
        self.call.message.chat.type, self.call.message.chat.id = 'private', 500
        for invalid in ('', '0', '-1', '١', '2147483648', '1::2'):
            self.dispatch(video_id=invalid)
        self.last.assert_not_called()
        self.store.enqueue.assert_not_called()

    def test_inline_callback_without_message_cannot_read_progress(self):
        self.call.message = None
        self.dispatch()
        self.last.assert_not_called()
        self.store.enqueue.assert_not_called()

    def test_db_outage_or_unconfirmed_preference_is_not_success_and_does_not_send(self):
        self.last.side_effect = RuntimeError('SECRET details')
        self.dispatch()
        self.assertNotIn('SECRET', self.bot.last_text())
        self.store.enqueue.assert_not_called()
        self.last.side_effect = None
        self.save.return_value = False
        self.dispatch('episode_quality')
        self.assertIn('لم يتأكد', self.bot.answers()[-1][0])

    def test_series_title_is_escaped(self):
        for row in self.rows:
            row['metadata']['series_name'] = '<series> &'
        self.dispatch()
        self.assertIn('&lt;series&gt; &amp;', self.bot.last_text())


class RealCallbackTest(unittest.TestCase):
    def setUp(self):
        self.bot = telebot.TeleBot('123456:OFFLINE', threaded=False)
        callback_handlers.register(self.bot, [])
        self.handler = self.bot.callback_query_handlers[0]['function']

    def test_subscription_gate_precedes_continuation_dispatch(self):
        call = support.make_call('episode_progress::7', user_id=500, chat_id=500)
        with mock.patch.object(helpers, 'check_subscription', return_value=(True, [])), \
                mock.patch.object(progress, 'dispatch') as dispatch:
            self.handler(call)
        dispatch.assert_called_once_with(self.bot, call, 'episode_progress', '7')
        with mock.patch.object(helpers, 'check_subscription', return_value=(False, [])), \
                mock.patch.object(self.bot, 'edit_message_text'), mock.patch.object(progress, 'dispatch') as dispatch:
            self.handler(call)
        dispatch.assert_not_called()

    def test_regular_video_records_history_only_after_confirmed_transport(self):
        call = support.make_call('video::1::101::-100555', user_id=500, chat_id=500)
        with mock.patch.object(helpers, 'check_subscription', return_value=(True, [])), \
                mock.patch.object(callback_handlers, 'get_video_by_id', return_value=episode(1, 1)), \
                mock.patch.object(helpers, 'create_video_action_keyboard', return_value=None), \
                mock.patch.object(callback_handlers, 'increment_video_view_count') as count, \
                mock.patch.object(callback_handlers, 'add_to_history') as history, \
                mock.patch.object(self.bot, 'copy_message') as copy, \
                mock.patch.object(self.bot, 'send_message'), mock.patch.object(self.bot, 'answer_callback_query'):
            for unconfirmed in (None, False, SimpleNamespace(message_id=True)):
                copy.return_value = unconfirmed
                self.handler(call)
            history.assert_not_called()
            count.assert_not_called()
            def confirmed(*args):
                history.assert_not_called()
                return SimpleNamespace(message_id=8)
            copy.side_effect = confirmed
            self.handler(call)
            history.assert_called_once_with(500, 1)
            count.assert_called_once_with(1)

    def test_metric_failure_after_confirmed_video_never_replays_transport(self):
        call = support.make_call('video::1::101::-100555', user_id=500, chat_id=500)
        with mock.patch.object(helpers, 'check_subscription', return_value=(True, [])), \
                mock.patch.object(callback_handlers, 'get_video_by_id', return_value=episode(1, 1)), \
                mock.patch.object(helpers, 'create_video_action_keyboard', return_value=None), \
                mock.patch.object(callback_handlers, 'increment_video_view_count', side_effect=RuntimeError('DB')), \
                mock.patch.object(callback_handlers, 'add_to_history') as history, \
                mock.patch.object(self.bot, 'copy_message', return_value=SimpleNamespace(message_id=8)) as copy, \
                mock.patch.object(self.bot, 'send_message'):
            self.handler(call)
        copy.assert_called_once()
        history.assert_called_once_with(500, 1)


if __name__ == '__main__':
    unittest.main()
