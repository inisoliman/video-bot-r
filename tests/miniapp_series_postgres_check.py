"""Phase 6 queries on disposable LOCAL PostgreSQL, never an environment DSN."""

import argparse
import json
import sys
import unittest
from unittest import mock

import season_queue_postgres_check as fixture
import miniapp_series as catalog

db = fixture.db


class MiniappSeriesPostgresTest(unittest.TestCase):
    setUpClass = classmethod(fixture.PostgresQueueTest.setUpClass.__func__)
    drop_schema = classmethod(fixture.PostgresQueueTest.drop_schema.__func__)
    connect = classmethod(fixture.PostgresQueueTest.connect.__func__)
    query = fixture.PostgresQueueTest.query

    def setUp(self):
        fixture.PostgresQueueTest.setUp(self)
        self.enterContext(mock.patch.object(db, 'get_db_connection', self.connect))
        self.query("INSERT INTO categories(id,name,full_path) VALUES(1,'مسلسلات','مسلسلات'),"
                   "(2,'آخر','آخر') ON CONFLICT DO NOTHING")

    def video(self, video_id, episode=1, **overrides):
        metadata = dict(series_name='Series', season_number=1, episode_number=episode,
                        quality_resolution='720p', status='subtitled')
        category = overrides.pop('category', 1)
        metadata.update(overrides)
        self.query('''INSERT INTO video_archive(id,message_id,chat_id,category_id,metadata,caption)
            VALUES(%s,%s,-100555,%s,%s::jsonb,%s) ON CONFLICT(id) DO UPDATE SET
            category_id=EXCLUDED.category_id,metadata=EXCLUDED.metadata,caption=EXCLUDED.caption''',
            (video_id, 100+video_id, category, json.dumps(metadata), f'episode {episode}'))

    def test_grouping_spans_seasons_and_qualities_but_separates_category_edition(self):
        self.video(1)
        self.video(2, quality_resolution='1080p')
        self.video(3, 2)
        self.video(4, season_number=2)
        self.video(5, category=2)
        self.video(6, status='dubbed')
        cards, total = catalog.list_series()
        self.assertEqual(total, 3)
        self.assertEqual([row['id'] for row in cards], [6, 5, 4])
        self.assertEqual((cards[2]['episode_count'], cards[2]['season_count'], cards[2]['quality_count']),
                         (3, 2, 2))
        detail = catalog.series_detail(4, dict(season=1, quality='720p'))
        self.assertEqual([row['id'] for row in detail['episodes']], [1, 3])

    def test_search_filters_whole_groups_before_pagination_and_keeps_all_counts(self):
        self.video(1)
        self.video(2, 2)
        self.video(3, 10)
        for video_id in range(4, 27):
            self.video(video_id, series_name=f'Other {video_id}')
        cards, total = catalog.list_series('episode 2', category_id=1)
        self.assertEqual(total, 1)
        self.assertEqual(cards[0]['episode_count'], 3)
        self.assertEqual(catalog.list_series('Series', category_id=2)[1], 0)
        pages = [catalog.list_series(page=page) for page in range(3)]
        self.assertEqual([len(rows) for rows, _ in pages], [10, 10, 4])
        self.assertEqual(len({row['id'] for rows, _ in pages for row in rows}), 24)
        self.assertEqual(catalog.list_series(page=9), ([], 24))

    def test_malformed_metadata_is_not_cast_or_inferred_as_a_series(self):
        for video_id, episode in enumerate((0, -1, 'bad', '1.5', True, None), start=4):
            self.video(video_id, episode)
        self.video(10, season_number='bad')
        self.video(11, series_name=' ')
        self.assertEqual(catalog.list_series(), ([], 0))
        self.video(12, episode='0002', season_number=None, quality_resolution='')
        self.video(13, episode='2', season_number=None, quality_resolution=None)
        cards, total = catalog.list_series()
        self.assertEqual(total, 1)
        self.assertEqual((cards[0]['episode_count'], cards[0]['season_count'], cards[0]['quality_count']),
                         (1, 1, 1))

    def test_query_text_remains_a_parameter_and_does_not_escape_scope(self):
        self.video(1, series_name="O'Reilly")
        self.assertEqual(catalog.list_series("O'Reilly")[1], 1)
        self.assertEqual(catalog.list_series("' OR TRUE --")[1], 0)
        self.assertEqual(catalog.list_series()[1], 1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', required=True, type=int)
    fixture.PORT = parser.parse_args().port
    unittest.main(argv=[sys.argv[0]], verbosity=2)
