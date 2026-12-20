"""Offline worker boundary tests: real worker/control code, fake DB and transport."""
import support  # noqa: F401

import contextlib
import unittest
from types import SimpleNamespace
from unittest import mock

from telebot.apihelper import ApiTelegramException
from handlers import season_delivery as seasons, season_worker as workers


def telegram_error(code, delay=None):
    payload = dict(error_code=code, description='offline rejection')
    if delay is not None:
        payload['parameters'] = dict(retry_after=delay)
    return ApiTelegramException('copyMessage', {}, payload)


class WorkerBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.bot = mock.Mock()
        self.bot.copy_message.return_value = SimpleNamespace(message_id=77)
        self.store = mock.Mock()
        self.store.due_jobs.return_value = [1]
        self.store.get.return_value = None
        self.session = mock.Mock()
        self.episode = dict(chat_id=500, source_chat_id=-100555, source_message_id=101, pace=1.1)
        self.session.prepare.return_value = self.episode
        self.session.may_send.return_value = True
        self.store.lock_job.side_effect = lambda job_id: contextlib.nullcontext(self.session)
        self.worker = workers.SeasonWorker(self.bot, self.store)

    def test_durable_intent_and_stop_check_precede_transport_and_receipt_follows_it(self):
        timeline = mock.Mock()
        timeline.attach_mock(self.session, 'session')
        timeline.attach_mock(self.bot, 'bot')
        self.worker.run_once()
        self.assertEqual([call[0] for call in timeline.mock_calls],
                         ['session.prepare', 'session.may_send', 'bot.copy_message', 'session.confirmed'])
        self.session.confirmed.assert_called_once_with(self.episode, 77)

    def test_stop_before_http_sends_nothing(self):
        self.session.may_send.return_value = False
        self.worker.run_once()
        self.bot.copy_message.assert_not_called()

    def test_another_worker_owns_session_sends_nothing(self):
        self.store.lock_job.side_effect = lambda job_id: contextlib.nullcontext(None)
        self.worker.run_once()
        self.bot.copy_message.assert_not_called()

    def test_recovery_without_safe_pending_episode_sends_nothing(self):
        self.session.prepare.return_value = None
        self.worker.run_once()
        self.bot.copy_message.assert_not_called()

    def test_intent_commit_failure_never_reaches_http(self):
        self.session.prepare.side_effect = RuntimeError('commit lost')
        self.worker.run_once()
        self.bot.copy_message.assert_not_called()

    def test_stop_read_failure_never_reaches_http(self):
        self.session.may_send.side_effect = RuntimeError('read lost')
        self.worker.run_once()
        self.bot.copy_message.assert_not_called()

    def test_receipt_write_failure_does_not_replay_transport(self):
        self.session.confirmed.side_effect = RuntimeError('receipt commit lost')
        self.worker.run_once()
        self.bot.copy_message.assert_called_once()
        self.session.failed.assert_not_called()

    def test_statistics_failure_does_not_stop_media_or_repeat_it(self):
        self.store.record_statistics.side_effect = RuntimeError('stats down')
        self.worker.run_once()
        self.bot.copy_message.assert_called_once()
        self.session.confirmed.assert_called_once()

    def test_429_persists_deadline_and_does_not_sleep_or_retry_inside_tick(self):
        self.bot.copy_message.side_effect = telegram_error(429, 37)
        self.worker.run_once()
        self.session.rejected.assert_called_once_with(self.episode, 37.0)
        self.bot.copy_message.assert_called_once()
        self.session.confirmed.assert_not_called()

    def test_transport_error_unknown_result_and_server_error_are_uncertain(self):
        for error in (TimeoutError(), telegram_error(500), telegram_error(429)):
            with self.subTest(error=type(error).__name__):
                self.session.reset_mock()
                self.bot.copy_message.side_effect = error
                self.worker.run_once()
                self.session.failed.assert_called_once_with(self.episode, 'uncertain')

    def test_unconfirmed_message_is_uncertain(self):
        for delivered in (None, SimpleNamespace(message_id=None), SimpleNamespace(message_id=True)):
            with self.subTest(delivered=delivered):
                self.session.reset_mock()
                self.bot.copy_message.return_value = delivered
                self.worker.run_once()
                self.session.failed.assert_called_once_with(self.episode, 'uncertain')

    def test_definitive_rejection_is_failed_not_retried(self):
        self.bot.copy_message.side_effect = telegram_error(403)
        self.worker.run_once()
        self.session.failed.assert_called_once_with(self.episode, 'failed')

    def test_library_transport_retry_setting_fails_closed(self):
        with mock.patch.object(workers.apihelper, 'RETRY_ON_ERROR', True):
            self.worker.run_once()
        self.bot.copy_message.assert_not_called()
        self.session.failed.assert_called_once_with(self.episode, 'failed')

    def test_idle_pass_skips_statistics_and_reports_no_deadline(self):
        self.store.due_jobs.return_value = []
        self.store.next_due_at.return_value = None
        self.assertEqual(self.worker.run_once(), (False, None))
        self.store.record_statistics.assert_not_called()

    def test_working_pass_keeps_fast_cadence_and_statistics(self):
        worked, next_due = self.worker.run_once()
        self.assertTrue(worked)
        self.assertIsNone(next_due)
        self.assertGreaterEqual(self.store.record_statistics.call_count, 2)


class QueueControlsTest(unittest.TestCase):
    def setUp(self):
        self.bot = support.FakeBot()
        self.call = support.make_call('season_stop::1', user_id=support.MEMBER_ID)
        self.store = self.enterContext(mock.patch.object(seasons, 'QueueStore')).return_value
        self.job = dict(id=1, chat_id=self.call.message.chat.id, user_id=support.MEMBER_ID,
                        progress_message_id=20, title='<series>', quality='720p',
                        missing=1, sent_count=2, total=3, status='queued', stop_requested=False)
        self.store.get.return_value = self.job

    def test_owner_can_stop_and_read_durable_progress(self):
        seasons.dispatch(self.bot, self.call, 'season_stop', '1')
        self.store.cancel.assert_called_once_with(1, dict(user_id=support.MEMBER_ID,
                                                         chat_id=self.call.message.chat.id))
        self.assertIn('2/3', self.bot.last_text())
        self.assertIn('&lt;series&gt;', self.bot.last_text())

    def test_other_user_or_chat_cannot_stop_or_read_progress(self):
        for field in ('user_id', 'chat_id'):
            with self.subTest(field=field):
                self.store.get.return_value = dict(self.job, **{field: 99})
                seasons.dispatch(self.bot, self.call, 'season_stop', '1')
                self.assertIn('ليس لك', self.bot.answers()[-1][0])
        self.store.cancel.assert_not_called()
        self.assertEqual(self.bot.calls_of('edit_message_text'), [])

    def test_oversized_or_malformed_queue_ids_do_not_read_db(self):
        for job_id in ('2147483648', '0', '-1', '١', '1::2'):
            seasons.dispatch(self.bot, self.call, 'season_stop', job_id)
        self.store.get.assert_not_called()

    def test_cancelled_or_uncertain_request_does_not_offer_automatic_resume(self):
        for status in ('cancelled', 'uncertain', 'completed', 'failed'):
            seasons.update_progress(self.bot, dict(self.job, status=status))
            callbacks = support.button_callbacks(self.bot.markup_for('edit_message_text')[-1])
            self.assertEqual(callbacks, ['season_status::1'])

    def test_notice_failure_does_not_mutate_database(self):
        with mock.patch.object(self.bot, 'edit_message_text', side_effect=RuntimeError('edit failed')):
            seasons.update_progress(self.bot, self.job)
        self.store.assert_not_called()

    def test_real_callback_stop_does_not_depend_on_subscription_service(self):
        import telebot
        from handlers import callback_handlers, helpers
        bot = telebot.TeleBot('123456:OFFLINE', threaded=False)
        callback_handlers.register(bot, [])
        with mock.patch.object(helpers, 'check_subscription', side_effect=RuntimeError('unavailable')) as check:
            with mock.patch.object(bot, 'answer_callback_query'), mock.patch.object(bot, 'edit_message_text'):
                bot.callback_query_handlers[0]['function'](self.call)
        check.assert_not_called()
        self.store.cancel.assert_called_once()


class WorkerStartupTest(unittest.TestCase):
    def test_worker_is_idempotent_and_restarts_dead_thread(self):
        bot = mock.Mock()
        with mock.patch.object(workers, '_THREAD', None), \
                mock.patch.object(workers.threading, 'Thread') as thread:
            thread.return_value.is_alive.return_value = True
            workers.start_season_worker(bot)
            workers.start_season_worker(bot)
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()
            thread.return_value.is_alive.return_value = False
            workers.start_season_worker(bot)
            self.assertEqual(thread.call_count, 2)
