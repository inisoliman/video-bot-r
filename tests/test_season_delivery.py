"""Offline checks of real season buttons, callback routing and ordered delivery."""
import support  # noqa: F401 - blocks Telegram and PostgreSQL before production imports

import unittest
from unittest import mock

import telebot

import db_manager as db
from handlers import callback_handlers, helpers, season_delivery as seasons


def episode(video_id, number, quality='720p', season=1, name='مسلسل الاختبار', **fields):
    return dict(id=video_id, message_id=100 + video_id, chat_id=-100555,
                category_id=3, metadata=dict(series_name=name, season_number=season,
                                             episode_number=number, quality_resolution=quality),
                **fields)


class SeasonSelectionTest(unittest.TestCase):
    def setUp(self):
        self.bot = support.FakeBot()
        self.call = support.make_call('season::1', user_id=support.MEMBER_ID)

    def test_search_and_category_buttons_deduplicate_each_season_and_exclude_movies(self):
        rows = [episode(1, 1), episode(2, 2, '1080p'), episode(3, 1, season=2),
                episode(4, None, name='فيلم')]
        with mock.patch.object(helpers, 'get_videos_ratings_bulk', return_value={}), \
                mock.patch.object(helpers, 'get_category_by_id', return_value=None):
            keyboards = [helpers.create_paginated_keyboard(rows, 4, 0, 'search_all', 'all'),
                         helpers.create_combined_keyboard([], rows, 4, 0, 3)]
        for keyboard in keyboards:
            callbacks = support.button_callbacks(keyboard)
            self.assertEqual([item for item in callbacks if item.startswith('season::')],
                             ['season::1', 'season::3'])
            self.assertTrue(all(len(item.encode()) <= 64 for item in callbacks))

    def test_unknown_season_has_all_episodes_button(self):
        from telebot.types import InlineKeyboardMarkup
        keyboard = InlineKeyboardMarkup()
        seasons.add_season_buttons(keyboard, [episode(1, 1, season=None)])
        self.assertIn('جميع الحلقات', keyboard.keyboard[0][0].text)

    def test_episode_suffixes_and_media_extensions_share_one_season_button(self):
        rows = [episode(1, 1, name='The Chosen / E01.mp4'),
                episode(2, 2, name='The Chosen / E02'),
                episode(3, 3, name='The Chosen / E03.mkv')]
        from telebot.types import InlineKeyboardMarkup
        keyboard = InlineKeyboardMarkup()
        seasons.add_season_buttons(keyboard, rows)
        buttons = [button for row in keyboard.keyboard for button in row]
        self.assertEqual(len(buttons), 3)
        self.assertEqual(sum(button.text.endswith('الموسم 1 كامل') for button in buttons), 1)
        self.assertIn('The Chosen', buttons[0].text)
        self.assertNotIn('E01', buttons[0].text)

    def test_quality_counts_are_unique_episodes_and_media_is_not_sent_yet(self):
        rows = [episode(1, 1), episode(2, 2), episode(3, 1, '1080p'), episode(4, 1)]
        with mock.patch.object(db, 'get_series_videos', return_value=rows):
            seasons.show_quality_choices(self.bot, self.call, 1)
        buttons = self.bot.markup_for()[0].keyboard
        self.assertEqual(sorted(button.text for row in buttons for button in row),
                         ['📺 1080p · 1 حلقة', '📺 720p · 2 حلقة'])
        self.assertEqual(self.bot.calls_of('copy_message'), [])

    def test_season_rows_keep_category_language_and_season_separate(self):
        seed = episode(1, 1)
        dubbed = episode(5, 2)
        dubbed['metadata']['status'] = 'مدبلج'
        wrong_category = episode(6, 2)
        wrong_category['category_id'] = 90
        rows = [seed, episode(2, '02'), episode(3, 3, season=2),
                episode(4, 'unknown'), dubbed, wrong_category, episode(7, 4, name='آخر')]
        with mock.patch.object(db, 'get_series_videos', return_value=rows):
            selected = seasons._season_rows(1)
        self.assertEqual([row['id'] for row in selected], [1, 2])

    def test_orders_numerically_filters_quality_and_picks_newest_duplicate(self):
        rows = [episode(1, 10), episode(2, 2), episode(3, 1),
                episode(4, 3, '1080p'), episode(5, 2)]
        self.assertEqual([row['id'] for row in seasons._ordered_episodes(rows, '720p')],
                         [3, 5, 1])

    def test_missing_seed_does_not_send_other_series(self):
        with mock.patch.object(db, 'get_series_videos', return_value=[episode(2, 1)]):
            seasons.start_season_delivery(self.bot, self.call, 1)
        self.assertTrue(self.bot.answers()[-1][1])
        self.assertEqual(self.bot.calls_of('copy_message'), [])

    def test_unknown_quality_is_a_separate_explicit_choice(self):
        with mock.patch.object(db, 'get_series_videos', return_value=[episode(1, 1, None)]):
            seasons.show_quality_choices(self.bot, self.call, 1)
        self.assertIn('جودة غير محددة', self.bot.markup_for()[0].keyboard[0][0].text)

    def test_callback_dispatch_rejects_malformed_ids_without_db(self):
        with mock.patch.object(db, 'get_series_videos') as query:
            for bad in ('', '-1', '1::2', 'abc', '0', '١', '1.0'):
                seasons.dispatch(self.bot, self.call, 'season', bad)
        query.assert_not_called()

    def test_quality_title_escapes_html(self):
        with mock.patch.object(db, 'get_series_videos', return_value=[episode(1, 1, name='<ب> &')]):
            seasons.show_quality_choices(self.bot, self.call, 1)
        self.assertIn('&lt;ب&gt; &amp;', self.bot.last_text())


class SeasonDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.bot = support.FakeBot()
        self.call = support.make_call('season_send::1', user_id=support.MEMBER_ID)
        self.rows = [episode(1, 1), episode(2, 10), episode(3, 2), episode(4, 3, '1080p')]
        self.enterContext(mock.patch.object(db, 'get_series_videos', return_value=self.rows))
        self.store = self.enterContext(mock.patch.object(seasons, 'QueueStore')).return_value
        self.store.enqueue.return_value = dict(id=10)
        self.store.get.return_value = None
        self.store.active_for.return_value = None

    def test_snapshots_only_selected_quality_in_numeric_order_without_immediate_media(self):
        seasons.start_season_delivery(self.bot, self.call, 1)
        request, episodes = self.store.enqueue.call_args.args
        self.assertEqual([item['id'] for item in episodes], [1, 3, 2])
        self.assertEqual(request['quality'], '720p')
        self.assertEqual(request['missing'], 1)
        self.assertEqual(request['user_id'], support.MEMBER_ID)
        self.assertEqual(request['progress_message_id'], self.call.message.message_id)
        self.assertEqual(self.bot.calls_of('copy_message'), [])

    def test_duplicate_click_recovers_controls_without_starting_worker_or_sending(self):
        self.store.enqueue.return_value = None
        seasons.start_season_delivery(self.bot, self.call, 1)
        self.assertIn('بالفعل', self.bot.answers()[0][0])
        self.store.active_for.assert_called_once()
        self.assertEqual(self.bot.calls_of('copy_message'), [])

    def test_unknown_enqueue_commit_is_not_replayed(self):
        self.store.enqueue.side_effect = RuntimeError('commit response lost')
        seasons.start_season_delivery(self.bot, self.call, 1)
        self.store.enqueue.assert_called_once()
        self.store.active_for.assert_called_once()
        self.assertIn('لم يتأكد', self.bot.answers()[0][0])

    def test_group_pacing_is_saved_in_request(self):
        self.call = support.make_call('season_send::1', chat_type='supergroup', chat_id=-100123)
        seasons.start_season_delivery(self.bot, self.call, 1)
        self.assertEqual(self.store.enqueue.call_args.args[0]['pace'], 3.1)


class SeasonIntegrationTest(unittest.TestCase):
    def test_real_callback_handler_checks_subscription_before_season_dispatch(self):
        bot = telebot.TeleBot('123456:OFFLINE', threaded=False)
        callback_handlers.register(bot, [])
        handler = bot.callback_query_handlers[0]['function']
        call = support.make_call('season::7', user_id=support.MEMBER_ID)
        with mock.patch.object(helpers, 'check_subscription', return_value=(True, [])), \
                mock.patch.object(seasons, 'dispatch') as dispatch:
            handler(call)
        dispatch.assert_called_once_with(bot, call, 'season', '7')
        with mock.patch.object(helpers, 'check_subscription', return_value=(False, [])), \
                mock.patch.object(bot, 'edit_message_text'), \
                mock.patch.object(seasons, 'dispatch') as dispatch:
            handler(call)
        dispatch.assert_not_called()

    def test_real_db_helper_uses_strict_parameterized_unpaginated_query(self):
        rows = [episode(1, 1)]
        with mock.patch.object(db, 'execute_query_strict', return_value=rows) as query:
            self.assertEqual(db.get_series_videos(1), rows)
        sql, params = query.call_args.args
        self.assertEqual(params, (1,))
        self.assertIn('seed.id = %s', sql)
        self.assertIn('IS NOT DISTINCT FROM', sql)
        self.assertIn('REGEXP_REPLACE', sql)
        self.assertNotIn('LIMIT', sql)
        with mock.patch.object(db, 'execute_query_strict', side_effect=RuntimeError('db offline')):
            with self.assertRaises(RuntimeError):
                db.get_series_videos(1)


if __name__ == '__main__':
    unittest.main()
