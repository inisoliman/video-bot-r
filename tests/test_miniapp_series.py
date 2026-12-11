"""Series model and real Flask routes, entirely offline (no DB or Telegram)."""

try:
    from . import support
except ImportError:
    import support

import os
import unittest
from unittest import mock

from flask import Flask

import db_manager as db
import miniapp
import miniapp_series as catalog
from tests.test_miniapp_share import BOT_TOKEN, NOW, signed_init_data


def video(video_id, episode=1, season=1, quality='720p', **overrides):
    row = dict(id=video_id, caption=f'حلقة {episode}', category_id=1,
               category_name='مسلسلات', file_id='PRIVATE_FILE', chat_id=-100555,
               message_id=100 + video_id, view_count=0, metadata=dict(
                   series_name='مسلسل', episode_number=episode, season_number=season,
                   quality_resolution=quality, status='مترجم'))
    row.update(overrides)
    return row


class SeriesTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.rows = [video(1), video(2, 2), video(3, 10, quality='1080p'),
                     video(4), video(5, season=2), video(6, season=None),
                     video(7, category_id=2), video(8, metadata=dict(
                         series_name='مسلسل', episode_number=3, season_number=1, status='مدبلج')),
                     video(9, metadata=dict(series_name='آخر', episode_number=4)),
                     video(10, episode=0), video(11, season='broken')]
        self.lookup = self.enterContext(mock.patch.object(db, 'get_series_videos',
                                                          return_value=self.rows))
        self.enterContext(mock.patch.dict(os.environ, {'MINIAPP_BOT_TOKEN': BOT_TOKEN}))
        self.enterContext(mock.patch.object(miniapp, '_now', return_value=NOW))
        miniapp._READ_LOCKS.clear()
        self.addCleanup(miniapp.set_hourly_limit_provider, None)
        self.bot = mock.Mock()
        app = Flask('series-tests')
        app.testing = True
        miniapp.register_miniapp(app, bot=self.bot)
        self.client = app.test_client()

    def detail(self, suffix='', **kwargs):
        return self.client.get('/app/api/series/1' + suffix,
                               headers={'X-Telegram-Init-Data': signed_init_data()}, **kwargs)

    def test_unique_episode_counts_separate_seasons_categories_and_editions(self):
        detail = catalog.series_detail(1, {})
        self.assertEqual([(s['number'], s['episode_count']) for s in detail['seasons']],
                         [(0, 1), (1, 3), (2, 1)])
        summary = detail['seasons'][1]
        self.assertEqual(summary['qualities'], [
            dict(name='1080p', episode_count=1, missing_count=2),
            dict(name='720p', episode_count=2, missing_count=1)])

    def test_quality_uses_newest_duplicate_and_numeric_order(self):
        detail = catalog.series_detail(1, dict(season=1, quality='720p'))
        self.assertEqual([row['id'] for row in detail['episodes']], [4, 2])
        detail = catalog.series_detail(1, dict(season=1, quality='1080p'))
        self.assertEqual([row['metadata']['episode_number'] for row in detail['episodes']], [10])

    def test_episode_pages_are_bounded_and_do_not_drop_or_repeat_episodes(self):
        self.lookup.return_value = [video(i, i) for i in reversed(range(1, 26))]
        details = [catalog.series_detail(1, dict(season=1, quality='720p', page=page))
                   for page in range(3)]
        self.assertEqual([row['id'] for detail in details for row in detail['episodes']],
                         list(range(1, 26)))
        self.assertEqual([detail['has_more'] for detail in details], [True, True, False])
        self.assertEqual([len(detail['episodes']) for detail in details], [10, 10, 5])

    def test_missing_seed_or_invalid_seed_does_not_guess_membership(self):
        self.assertIsNone(catalog.series_detail(999, {}))
        self.assertIsNone(catalog.series_detail(10, {}))
        self.assertIsNone(catalog.series_detail(11, {}))

    def test_absent_quality_is_explicit_and_does_not_mix_with_named_quality(self):
        self.lookup.return_value = [video(1, quality=''), video(2, 2)]
        detail = catalog.series_detail(1, dict(quality=''))
        self.assertEqual([row['id'] for row in detail['episodes']], [1])
        self.assertEqual(detail['seasons'][0]['qualities'][0]['missing_count'], 1)

    def test_unsigned_tampered_and_expired_detail_requests_never_read_db(self):
        for signature in ('', 'tampered'):
            response = self.client.get('/app/api/series/1',
                                       headers={'X-Telegram-Init-Data': signature})
            self.assertEqual(response.status_code, 401)
        with mock.patch.object(miniapp, '_now', return_value=NOW + miniapp.INIT_DATA_MAX_AGE + 1):
            self.assertEqual(self.detail().status_code, 401)
        self.lookup.assert_not_called()
        self.assertEqual(self.bot.mock_calls, [])

    def test_authenticated_detail_is_allowlisted_read_only_and_not_cached(self):
        response = self.detail('?season=1&quality=720p')
        self.assertEqual(response.status_code, 200)
        detail = response.get_json()
        self.assertEqual([row['id'] for row in detail['items']], [4, 2])
        self.assertEqual([row['episode_number'] for row in detail['items']], [1, 2])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        for secret in ('PRIVATE_FILE', '-100555', 'message_id', 'file_id', 'metadata', BOT_TOKEN):
            self.assertNotIn(secret, response.get_data(as_text=True))
        self.assertEqual(self.bot.mock_calls, [])

    def test_missing_or_invalid_selections_have_truthful_statuses(self):
        for suffix in ('?season=-1', '?season=bad', '?season=999', '?quality=4K'):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.detail(suffix).status_code, 400)
        self.lookup.return_value = []
        self.assertEqual(self.detail().status_code, 404)

    def test_database_failure_is_a_generic_error_and_can_be_retried(self):
        self.lookup.side_effect = RuntimeError('PRIVATE_FILE network credentials')
        response = self.detail()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json(), {'error': 'server_error'})
        self.lookup.side_effect = None
        self.assertEqual(self.detail().status_code, 200)

    def test_summary_api_has_allowlisted_group_counts_and_pagination(self):
        summary = dict(self.rows[0], episode_count=4, season_count=2, quality_count=2)
        with mock.patch.object(db, 'execute_query_strict', side_effect=[
                [summary], {'count': 12}]) as query:
            response = self.client.get('/app/api/series?query=مسلسل&category_id=1')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['has_more'])
        self.assertEqual(payload['total'], 12)
        self.assertEqual(payload['items'][0]['episode_count'], 4)
        self.assertEqual(payload['items'][0]['kind'], 'series')
        self.assertNotIn('PRIVATE_FILE', response.get_data(as_text=True))
        self.assertEqual(query.call_args_list[0].args[1],
                         (1,) + ('%مسلسل%',) * 4 + (db.VIDEOS_PER_PAGE, 0))

    def test_empty_summary_page_preserves_total(self):
        with mock.patch.object(db, 'execute_query_strict', side_effect=[[], {'count': 12}]):
            payload = self.client.get('/app/api/series?page=5').get_json()
        self.assertEqual(payload['items'], [])
        self.assertEqual(payload['total'], 12)
        self.assertFalse(payload['has_more'])

    def test_summary_rejects_invalid_category_before_db_read(self):
        with mock.patch.object(db, 'execute_query_strict') as query:
            for category in ('bad', '-1', '2147483648'):
                self.assertEqual(self.client.get('/app/api/series?category_id=' + category).status_code, 400)
        query.assert_not_called()

    def test_summary_db_failure_does_not_claim_an_empty_archive(self):
        with mock.patch.object(db, 'execute_query_strict', side_effect=RuntimeError('secret')):
            response = self.client.get('/app/api/series')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json(), {'error': 'server_error'})


if __name__ == '__main__':
    unittest.main()
