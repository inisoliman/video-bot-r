"""Read-only series grouping for the Mini App, using existing delivery identities."""

import db_manager as db
from handlers import season_delivery as seasons


def _group_query(category_id):
    # Text normalization avoids integer casts on untrusted JSON metadata.
    category_filter = 'AND category_id = %s' if category_id is not None else ''
    return """WITH valid AS (
        SELECT *, LOWER(BTRIM(metadata->>'series_name')) AS series_key,
            COALESCE(LTRIM(metadata->>'season_number', '0'), '') AS season_key,
            LTRIM(metadata->>'episode_number', '0') AS episode_key
        FROM video_archive
        WHERE BTRIM(COALESCE(metadata->>'series_name', '')) <> ''
          AND metadata->>'episode_number' ~ '^[0-9]+$'
          AND metadata->>'episode_number' ~ '[1-9]'
          AND (metadata->>'season_number' IS NULL OR (
              metadata->>'season_number' ~ '^[0-9]+$'
              AND metadata->>'season_number' ~ '[1-9]'))
        """ + category_filter + """
    ), grouped AS (
        SELECT MAX(id) AS id, COUNT(DISTINCT (season_key, episode_key)) AS episode_count,
            COUNT(DISTINCT season_key) AS season_count,
            COUNT(DISTINCT REPLACE(UPPER(BTRIM(COALESCE(
                metadata->>'quality_resolution', ''))), 'P', 'p')) AS quality_count
        FROM valid
        GROUP BY series_key, category_id, COALESCE(metadata->>'status', '')
        HAVING BOOL_OR(COALESCE(caption, '') ILIKE %s OR COALESCE(file_name, '') ILIKE %s
            OR COALESCE(display_title, '') ILIKE %s OR metadata->>'series_name' ILIKE %s)
    ) """


def list_series(query='', page=0, category_id=None):
    """Return a page of entire series groups, not groups from one video page."""
    common = _group_query(category_id)
    search = f'%{query}%'
    params = ((category_id,) if category_id is not None else ()) + (search,) * 4
    rows = db.execute_query_strict(common + """
        SELECT v.*, g.episode_count, g.season_count, g.quality_count, c.name AS category_name
        FROM grouped g JOIN video_archive v ON v.id = g.id
        LEFT JOIN categories c ON c.id = v.category_id
        ORDER BY v.id DESC LIMIT %s OFFSET %s
    """, params + (db.VIDEOS_PER_PAGE, page * db.VIDEOS_PER_PAGE), fetch='all')
    total = db.execute_query_strict(common + 'SELECT COUNT(*) AS count FROM grouped',
                                   params, fetch='one')
    return rows, int(total['count'])


def _series_scope(identity):
    return identity[0], identity[2], identity[3]


def _valid_rows(video_id):
    rows = db.get_series_videos(video_id)
    seed = next((row for row in rows if row['id'] == video_id), None)
    identity = seasons.season_identity(seed) if seed else None
    if identity is None:
        return []
    return [row for row in rows if (candidate := seasons.season_identity(row))
            and _series_scope(candidate) == _series_scope(identity)]


def _season_summary(number, rows):
    episode_count = len({int(row['metadata']['episode_number']) for row in rows})
    qualities = []
    for quality in sorted({seasons._quality(row) for row in rows}):
        count = len(seasons._ordered_episodes(rows, quality))
        qualities.append(dict(name=quality, episode_count=count,
                              missing_count=episode_count - count))
    return dict(number=number, episode_count=episode_count, qualities=qualities)


def series_detail(video_id, selection):
    """Return season/quality summaries and one ordered episode page, or None."""
    rows = _valid_rows(video_id)
    if not rows:
        return None
    grouped = {}
    for row in rows:
        number = seasons.season_identity(row)[1] or 0
        grouped.setdefault(number, []).append(row)
    summaries = [_season_summary(number, grouped[number]) for number in sorted(grouped)]
    number = selection.get('season', summaries[0]['number'])
    summary = next((summary for summary in summaries if summary['number'] == number), None)
    if summary is None:
        raise ValueError('invalid_selection')
    quality = selection.get('quality', summary['qualities'][0]['name'])
    if quality not in {entry['name'] for entry in summary['qualities']}:
        raise ValueError('invalid_selection')
    episodes = seasons._ordered_episodes(grouped[number], quality)
    page = selection.get('page', 0)
    start = page * db.VIDEOS_PER_PAGE
    return dict(id=video_id, title=str(rows[0]['metadata']['series_name']).strip()[:120],
                edition=str(rows[0]['metadata'].get('status') or '')[:80], seasons=summaries,
                selected_season=number, selected_quality=quality, total=len(episodes), page=page,
                page_size=db.VIDEOS_PER_PAGE, has_more=start + db.VIDEOS_PER_PAGE < len(episodes),
                episodes=episodes[start:start + db.VIDEOS_PER_PAGE])
