"""Private follow consent and notification worker behavior, fully offline."""

import support  # noqa: F401: blocks Telegram and PostgreSQL
import contextlib
import unittest
from types import SimpleNamespace
from unittest import mock

import telebot
from telebot import apihelper
import db_manager as db
from series_follow import logical_episodes, series_identity
from handlers import callback_handlers, follow_notifications as follows, helpers
from test_season_delivery import episode


def api_error(code, parameters=None):
    return apihelper.ApiTelegramException('sendMessage', None,
        dict(error_code=code, description='offline rejection', parameters=parameters or {}))


class FollowConsentTest(unittest.TestCase):
    def setUp(self):
        self.bot = support.FakeBot()
        self.call = support.make_call('follow_series::1', user_id=500, chat_id=500)
        self.store = self.enterContext(mock.patch.object(follows, 'FollowStore')).return_value
        self.store.enable.return_value = 9
        self.video = self.enterContext(mock.patch.object(db, 'get_video_by_id', return_value=episode(1, 1)))

    def test_follow_button_explicitly_offers_private_notifications(self):
        from handlers.season_delivery import add_season_buttons
        keyboard = telebot.types.InlineKeyboardMarkup()
        add_season_buttons(keyboard, [episode(1, 1)])
        buttons = [button for row in keyboard.to_dict()['inline_keyboard'] for button in row]
        button = next(button for button in buttons if button['callback_data'] == 'follow_series::1')
        self.assertIn('تنبيه خاص', button['text'])

    def test_private_consent_uses_actor_and_returns_cancel_button(self):
        follows.dispatch(self.bot, self.call, 'follow_series', '1')
        self.store.enable.assert_called_once_with(500, self.video.return_value)
        self.assertIn('follow_stop::9', support.button_callbacks(self.bot.markup_for()[-1]))
        self.assertIn('لا تُرسل الفيديوهات تلقائياً', self.bot.last_text())

    def test_group_foreign_private_or_inline_context_cannot_mutate_consent(self):
        for chat in (SimpleNamespace(id=-100, type='supergroup'),
                     SimpleNamespace(id=501, type='private'), None):
            self.call.message = SimpleNamespace(chat=chat)
            follows.dispatch(self.bot, self.call, 'follow_series', '1')
        self.store.enable.assert_not_called()

    def test_invalid_selection_does_not_query_or_save(self):
        for selection in ('', '-1', '0', '1::500', '١', '2147483648'):
            follows.dispatch(self.bot, self.call, 'follow_series', selection)
        self.video.assert_not_called()
        self.store.enable.assert_not_called()

    def test_missing_metadata_and_db_failure_never_claim_success(self):
        self.video.return_value = None
        follows.dispatch(self.bot, self.call, 'follow_series', '1')
        self.store.enable.assert_not_called()
        self.video.return_value = episode(1, 1)
        self.store.enable.side_effect = RuntimeError('private details')
        follows.dispatch(self.bot, self.call, 'follow_series', '1')
        self.assertFalse(self.bot.calls_of('send_message'))
        self.assertNotIn('private details', str(self.bot.calls))

    def test_real_callback_cancellation_bypasses_subscription_outage(self):
        bot = telebot.TeleBot('123456:OFFLINE', threaded=False)
        callback_handlers.register(bot, [])
        callback = next(item['function'] for item in bot.callback_query_handlers
                        if item['function'].__name__ == 'callback_query')
        self.call.data = 'follow_stop::9'
        with mock.patch.object(helpers, 'check_subscription', side_effect=AssertionError('must bypass')), \
                mock.patch.object(bot, 'answer_callback_query'):
            callback(self.call)
        self.store.disable.assert_called_once_with(500, 9)

    def test_logical_identity_keeps_edition_and_category_but_crosses_seasons(self):
        first, second = episode(1, 1), episode(2, 1)
        second['metadata']['season_number'] = 2
        self.assertEqual(series_identity(first), series_identity(second))
        second['category_id'] = 999
        self.assertNotEqual(series_identity(first), series_identity(second))
        second = episode(2, 1)
        second['metadata']['status'] = 'مدبلج'
        self.assertNotEqual(series_identity(first), series_identity(second))
        messy = episode(4, 2, name='مسلسل الاختبار / E02.mp4')
        self.assertEqual(series_identity(first), series_identity(messy))
        self.assertEqual(logical_episodes([first, episode(3, 1, '1080p')]), {(1, 1): 3})


class FollowWorkerTest(unittest.TestCase):
    def setUp(self):
        self.notice = dict(follow_id=9, user_id=500, series_name='<series>', edition='<edition>',
                           season=1, episode=2, video_id=2)
        self.session = mock.Mock()
        self.session.prepare.return_value = self.notice
        self.session.begin_send.return_value = True
        self.store = mock.Mock()
        self.store.poll_session.side_effect = lambda: contextlib.nullcontext(self.session)
        self.bot = mock.Mock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=123)
        self.worker = follows.FollowWorker(self.bot, self.store)
        self.subscription = self.enterContext(mock.patch.object(helpers, 'check_subscription', return_value=(True, [])))
        self.enterContext(mock.patch.object(apihelper, 'RETRY_ON_ERROR', False))

    def test_confirmed_notification_is_private_escaped_and_does_not_send_video(self):
        self.worker.run_once()
        self.assertEqual(self.bot.send_message.call_args.args[0], 500)
        self.assertIn('&lt;series&gt;', self.bot.send_message.call_args.args[1])
        self.assertIn('follow_stop::9', support.button_callbacks(self.bot.send_message.call_args.kwargs['reply_markup']))
        self.session.finish.assert_called_once_with(self.notice, 'sent', 123)
        self.bot.copy_message.assert_not_called()

    def test_missing_consent_membership_lock_or_notice_never_sends(self):
        self.subscription.return_value = (False, [])
        self.worker.run_once()
        self.session.begin_send.assert_not_called()
        self.subscription.return_value = (True, [])
        self.session.begin_send.return_value = False
        self.worker.run_once()
        self.session.prepare.return_value = None
        self.worker.run_once()
        self.store.poll_session.side_effect = lambda: contextlib.nullcontext(None)
        self.worker.run_once()
        self.bot.send_message.assert_not_called()

    def test_429_records_deadline_and_no_immediate_retry(self):
        self.bot.send_message.side_effect = api_error(429, {'retry_after': 120})
        self.worker.run_once()
        self.session.retry.assert_called_once_with(self.notice, 120)
        self.session.finish.assert_not_called()
        self.assertEqual(self.bot.send_message.call_count, 1)

    def test_403_disables_consent_and_unknown_transport_is_terminal(self):
        for error, status in ((api_error(403), 'failed'), (TimeoutError('private details'), 'uncertain'),
                              (api_error(500), 'uncertain')):
            with self.subTest(status=status):
                self.session.finish.reset_mock()
                self.bot.send_message.side_effect = error
                self.worker.run_once()
                self.session.finish.assert_called_once_with(self.notice, status)
        self.store.disable.assert_called_once_with(500, 9)

    def test_invalid_ack_or_receipt_commit_failure_never_replays(self):
        for ack in (None, True, SimpleNamespace(message_id=True), SimpleNamespace(message_id=0)):
            self.bot.send_message.return_value = ack
            self.worker.run_once()
            self.session.finish.assert_called_with(self.notice, 'uncertain', None)
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=123)
        self.session.finish.side_effect = RuntimeError('commit unconfirmed')
        with self.assertRaises(RuntimeError):
            self.worker.run_once()
        self.bot.send_message.assert_called_once()

    def test_transport_retry_setting_fails_closed(self):
        with mock.patch.object(apihelper, 'RETRY_ON_ERROR', True):
            self.worker.run_once()
        self.session.begin_send.assert_not_called()
        self.bot.send_message.assert_not_called()

    def test_worker_pass_reports_active_pacing(self):
        worked, next_due = self.worker.run_once()
        self.assertTrue(worked)
        self.assertIsNone(next_due)


class FollowIdleDeadlineTest(unittest.TestCase):
    def setUp(self):
        self.bot = mock.Mock()

    def test_no_new_episode_defers_to_idle_cadence_instead_of_thirty_seconds(self):
        import series_follow
        from datetime import datetime, timezone
        follow = {'id': 4, 'user_id': 500, 'active': True}
        conn = mock.Mock()
        next_due = datetime.now(timezone.utc)
        with mock.patch.object(series_follow, '_query', side_effect=(
                follow, None, [], None, {'next_at': next_due})) as query, \
                mock.patch.object(series_follow.FollowStore, '_remember', return_value={}):
            session = series_follow.FollowSession(conn, series_follow.FollowStore())
            self.assertIsNone(session.prepare())
        defer_call = next(call for call in query.call_args_list
                          if "INTERVAL '1 second'" in call.args[1])
        self.assertGreaterEqual(defer_call.args[2][0], 900)

    def test_worker_start_is_idempotent_and_restarts_a_dead_thread(self):
        with mock.patch.object(follows, '_THREAD', None), \
                mock.patch.object(follows.threading, 'Thread') as thread:
            thread.return_value.is_alive.return_value = True
            follows.start_follow_worker(self.bot)
            follows.start_follow_worker(self.bot)
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()
            thread.return_value.is_alive.return_value = False
            follows.start_follow_worker(self.bot)
            self.assertEqual(thread.call_count, 2)


if __name__ == '__main__':
    unittest.main()
