"""Group-only command cleanup and three-hour media retention; no network."""
try:
    from . import support
except ImportError:
    import support

from types import SimpleNamespace
from unittest import mock

import db_manager
import group_cleanup
import telebot
from group_cleanup import GroupCleanup, GroupCleanupBot


class CleanupPolicyTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.bot = GroupCleanupBot('123456:TEST-TOKEN')
        self.bot.cleanup = GroupCleanup(self.bot)
        self.addCleanup(group_cleanup.set_enabled_checker, None)
        group_cleanup.set_enabled_checker(lambda: True)
        self.request = support.make_message(
            text='/start@TestBot', chat_type='supergroup', chat_id=-100123,
            message_id=10)
        self.response = support.make_message(
            text='result', chat_type='supergroup', chat_id=-100123,
            message_id=11)
        self.bot._user = SimpleNamespace(username='TestBot')

    def test_command_deleted_only_after_response_without_quoting_it(self):
        events = []
        def send(*args, **kwargs):
            events.append('sent')
            self.assertNotIn('reply_parameters', kwargs)
            return self.response
        with mock.patch.object(telebot.TeleBot, 'send_message', side_effect=send), \
             mock.patch.object(self.bot, 'delete_message', side_effect=lambda *a: events.append('deleted') or True), \
             mock.patch.object(db_manager, 'enqueue_group_message_deletion'):
            self.bot.reply_to(self.request, 'result')
        self.assertEqual(events, ['sent', 'deleted'])

    def test_failed_response_keeps_command(self):
        with mock.patch.object(telebot.TeleBot, 'send_message', side_effect=RuntimeError), \
             mock.patch.object(self.bot, 'delete_message') as delete:
            with self.assertRaises(RuntimeError):
                self.bot.reply_to(self.request, 'result')
        delete.assert_not_called()

    def test_unconfirmed_response_keeps_command(self):
        with mock.patch.object(telebot.TeleBot, 'send_message', return_value=None), \
             mock.patch.object(self.bot, 'delete_message') as delete:
            self.bot.reply_to(self.request, 'result')
        delete.assert_not_called()

    def test_deletion_and_queue_failure_do_not_hide_delivered_response(self):
        with mock.patch.object(telebot.TeleBot, 'send_message', return_value=self.response), \
             mock.patch.object(self.bot, 'delete_message', side_effect=RuntimeError), \
             mock.patch.object(db_manager, 'enqueue_group_message_deletion', side_effect=RuntimeError):
            self.assertIs(self.bot.reply_to(self.request, 'result'), self.response)

    def test_private_channel_ordinary_text_other_bot_and_disabled_are_untouched(self):
        for chat_type, text, enabled in [
            ('private', '/start', True), ('channel', '/start', True),
            ('group', 'ordinary discussion', True),
            ('group', '/start@OtherBot', True), ('group', '/start', False),
            ('group', '/start', None),
        ]:
            with self.subTest(chat_type=chat_type, text=text, enabled=enabled):
                group_cleanup.set_enabled_checker(lambda: enabled)
                request = support.make_message(text=text, chat_type=chat_type,
                                               chat_id=-100123, message_id=10)
                with mock.patch.object(telebot.TeleBot, 'send_message', return_value=self.response), \
                     mock.patch.object(self.bot, 'delete_message') as delete, \
                     mock.patch.object(db_manager, 'enqueue_group_message_deletion'):
                    self.bot.reply_to(request, 'result')
                delete.assert_not_called()

    def test_keyboard_command_deleted_once_for_multiple_responses(self):
        self.request.text = '🎬 عرض كل الفيديوهات 🟢'
        with mock.patch.object(telebot.TeleBot, 'send_message', return_value=self.response), \
             mock.patch.object(self.bot, 'delete_message', return_value=True) as delete, \
             mock.patch.object(db_manager, 'enqueue_group_message_deletion'):
            self.bot.reply_to(self.request, 'first')
            self.bot.reply_to(self.request, 'second')
        delete.assert_called_once_with(-100123, 10)

    def test_real_group_start_delivers_both_responses_after_command_disappears(self):
        from handlers import user_handlers
        user_handlers.register(self.bot, -100456, [support.ADMIN_ID])
        start = next(handler['function'] for handler in self.bot.message_handlers
                     if handler['filters'].get('commands') == ['start'])
        with mock.patch.object(self.bot, 'get_me', return_value=self.bot._user), \
             mock.patch.object(telebot.TeleBot, 'send_message', return_value=self.response) as send, \
             mock.patch.object(self.bot, 'delete_message', return_value=True) as delete, \
             mock.patch.object(db_manager, 'enqueue_group_message_deletion'), \
             mock.patch.object(user_handlers, 'group_menu_autodelete_enabled', return_value=True):
            start(self.request)
        self.assertEqual(send.call_count, 2)
        self.assertTrue(all('reply_parameters' not in call.kwargs for call in send.call_args_list))
        delete.assert_called_once_with(-100123, 10)

    def test_429_command_delete_is_queued_for_official_retry(self):
        error = telebot.apihelper.ApiTelegramException('deleteMessage', {}, {
            'error_code': 429, 'description': 'Too Many Requests',
            'parameters': {'retry_after': 17}})
        with mock.patch.object(telebot.TeleBot, 'send_message', return_value=self.response), \
             mock.patch.object(self.bot, 'delete_message', side_effect=error), \
             mock.patch.object(db_manager, 'enqueue_group_message_deletion') as enqueue:
            self.assertIs(self.bot.reply_to(self.request, 'result'), self.response)
        self.assertIn(mock.call(-100123, 10, 17), enqueue.call_args_list)

    def test_media_gets_three_hours_while_text_keeps_normal_ttl(self):
        for content_type in ('video', 'document', 'text'):
            self.response.content_type = content_type
            with self.subTest(content_type=content_type), \
                 mock.patch.object(db_manager, 'enqueue_group_message_deletion') as enqueue:
                self.bot.cleanup.record_sent(self.response)
                expected = 10800 if content_type != 'text' else self.bot.cleanup.ttl_seconds
                enqueue.assert_called_once_with(-100123, 11, expected)

    def test_private_media_is_never_queued(self):
        self.response.chat.type = 'private'
        self.response.content_type = 'video'
        with mock.patch.object(db_manager, 'enqueue_group_message_deletion') as enqueue:
            self.bot.cleanup.record_sent(self.response)
        enqueue.assert_not_called()

    def test_copied_archive_media_gets_three_hours(self):
        with mock.patch.object(telebot.TeleBot, 'copy_message', return_value=telebot.types.MessageID(11)), \
             mock.patch.object(self.bot, 'get_chat', return_value=self.response.chat), \
             mock.patch.object(db_manager, 'enqueue_group_message_deletion') as enqueue:
            self.bot.copy_message(-100123, -100456, 12)
        enqueue.assert_called_once_with(-100123, 11, 10800)

    def test_welcome_is_queued_normally_instead_of_protected(self):
        with mock.patch.object(db_manager, 'enqueue_group_message_deletion') as enqueue, \
             mock.patch.object(db_manager, 'mark_group_message_anchor') as protect:
            self.bot.cleanup.mark_anchor(-100123, 11)
        protect.assert_not_called()
        enqueue.assert_called_once_with(-100123, 11, self.bot.cleanup.ttl_seconds)

    def test_video_survives_until_three_hours_across_worker_restart(self):
        clock = [0]
        rows = []
        def enqueue(chat_id, message_id, delay):
            rows.append(dict(id=1, chat_id=chat_id, message_id=message_id,
                             kind='message', delete_at=clock[0] + delay))
        def claim(limit):
            return [row for row in rows if row['delete_at'] <= clock[0]]
        self.response.content_type = 'video'
        with mock.patch.object(db_manager, 'enqueue_group_message_deletion', side_effect=enqueue), \
             mock.patch.object(db_manager, 'claim_due_group_deletions', side_effect=claim), \
             mock.patch.object(db_manager, 'retire_group_message_anchors'), \
             mock.patch.object(db_manager, 'requeue_stale_group_deletions'), \
             mock.patch.object(db_manager, 'purge_finished_group_deletions'), \
             mock.patch.object(db_manager, 'finish_group_deletion'), \
             mock.patch.object(self.bot, 'delete_message', return_value=True) as delete:
            self.bot.cleanup.record_sent(self.response)
            clock[0] = 3600
            group_cleanup.GroupCleanupWorker(self.bot.cleanup)._run_once()
            clock[0] = 10799
            restarted = group_cleanup.GroupCleanupWorker(GroupCleanup(self.bot))
            restarted._run_once()
            delete.assert_not_called()
            clock[0] = 10800
            restarted._run_once()
        delete.assert_called_once_with(-100123, 11)

    def test_legacy_welcome_retirement_preserves_deadline_and_terminal_rows(self):
        with mock.patch.object(db_manager, 'execute_query_strict') as execute:
            db_manager.retire_group_message_anchors()
        sql = ' '.join(execute.call_args.args[0].split())
        self.assertIn("SET kind = 'message', status = 'pending'", sql)
        self.assertIn("status IN ('pending', 'deleting', 'protected')", sql)
        self.assertIn('chat_id < 0', sql)
        self.assertNotIn('delete_at =', sql)
        self.assertTrue(execute.call_args.kwargs['commit'])
