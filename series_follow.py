"""Explicit series consent and durable logical-episode notification ledger."""

import hashlib
import json
from contextlib import contextmanager

from db_pool import get_db_connection
from season_queue import _query


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS series_follows (
        id SERIAL PRIMARY KEY, user_id BIGINT NOT NULL CHECK (user_id > 0),
        identity_key TEXT NOT NULL, series_name TEXT NOT NULL,
        category_id INTEGER, edition TEXT NOT NULL,
        active BOOLEAN NOT NULL DEFAULT TRUE,
        next_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, identity_key)
    )""",
    """CREATE TABLE IF NOT EXISTS series_notifications (
        follow_id INTEGER NOT NULL REFERENCES series_follows(id) ON DELETE CASCADE,
        season INTEGER NOT NULL, episode INTEGER NOT NULL,
        video_id INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN
            ('baseline','pending','sending','sent','failed','uncertain','cancelled')),
        telegram_message_id BIGINT,
        PRIMARY KEY(follow_id, season, episode)
    )""",
    """CREATE INDEX IF NOT EXISTS series_follows_due_idx
        ON series_follows(next_at,id) WHERE active""",
)

LOCK_NAMESPACE = 1936023924


def series_identity(video):
    """Follow all seasons, keeping category and language edition separate."""
    from handlers.season_delivery import season_identity
    identity = season_identity(video)
    if identity is None:
        return None
    name, _season, category, edition = identity
    key = hashlib.sha256(json.dumps([name, category, edition], ensure_ascii=False).encode()).hexdigest()
    return dict(identity_key=key, series_name=name, category_id=category, edition=edition)


def logical_episodes(rows):
    """One current archive representative per season/episode, independent of quality."""
    from handlers.season_delivery import season_identity
    episodes = {}
    for row in sorted(rows, key=lambda row: row['id'], reverse=True):
        identity = season_identity(row)
        if identity is not None:
            key = (identity[1] or 0, int(row['metadata']['episode_number']))
            if all(0 <= number <= 2147483647 for number in key):
                episodes.setdefault(key, row['id'])
    return episodes


class FollowStore:
    """Strict transactions: consent, baseline and deduplication survive restarts."""

    def __init__(self, connect=get_db_connection):
        self.connect = connect

    def _catalog(self, conn, follow):
        return _query(conn, """SELECT * FROM video_archive
            WHERE LOWER(BTRIM(REGEXP_REPLACE(
                REGEXP_REPLACE(metadata->>'series_name', '[.](mp4|mkv|avi|mov|webm)$', '', 'i'),
                '[[:space:]/|_-]*(e|episode|الحلقة)[[:space:]]*0*[0-9]+$', '', 'i'), ' /|_-'))=%s
              AND category_id IS NOT DISTINCT FROM %s
              AND COALESCE(metadata->>'status','')=%s""",
            (follow['series_name'], follow['category_id'], follow['edition']), fetch='all')

    def _remember(self, conn, follow, status):
        catalog = logical_episodes(self._catalog(conn, follow))
        for (season, episode), video_id in catalog.items():
            _query(conn, """INSERT INTO series_notifications
                (follow_id,season,episode,video_id,status) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT (follow_id,season,episode) DO UPDATE SET video_id=EXCLUDED.video_id
                WHERE series_notifications.status='pending'""",
                (follow['id'], season, episode, video_id, status))
        return catalog

    def enable(self, user_id, video):
        """Snapshot existing episodes atomically with new consent; repeated clicks are inert."""
        identity = series_identity(video)
        if identity is None:
            raise ValueError('incomplete series metadata')
        with self.connect() as conn:
            _query(conn, """INSERT INTO series_follows
                (user_id,identity_key,series_name,category_id,edition,active)
                VALUES (%s,%s,%s,%s,%s,FALSE) ON CONFLICT DO NOTHING RETURNING *""",
                (user_id, identity['identity_key'], identity['series_name'],
                 identity['category_id'], identity['edition']))
            follow = _query(conn, """SELECT * FROM series_follows
                WHERE user_id=%s AND identity_key=%s FOR UPDATE""", (user_id, identity['identity_key']))
            if not follow['active']:
                self._remember(conn, follow, 'baseline')
                _query(conn, "UPDATE series_follows SET active=TRUE,next_at=NOW() WHERE id=%s", (follow['id'],))
            conn.commit()
            from worker_wake import wake_follow_worker
            wake_follow_worker()
            return follow['id']

    def disable(self, user_id, follow_id):
        """Owner-only cancellation; an HTTP request already in flight may finish."""
        with self.connect() as conn:
            follow = _query(conn, """UPDATE series_follows SET active=FALSE
                WHERE id=%s AND user_id=%s RETURNING id""", (follow_id, user_id))
            if follow:
                _query(conn, """UPDATE series_notifications SET status='cancelled'
                    WHERE follow_id=%s AND status IN ('pending','sending')""", (follow_id,))
            conn.commit()
            return follow is not None

    @contextmanager
    def poll_session(self):
        """One cross-process sender; release session locks even after DB/commit errors."""
        with self.connect() as conn:
            locked = None
            try:
                locked = _query(conn, 'SELECT pg_try_advisory_lock(%s,0) AS locked',
                                (LOCK_NAMESPACE,))['locked']
                conn.commit()
                yield FollowSession(conn, self) if locked else None
            finally:
                try:
                    conn.rollback()
                    if locked is None:
                        conn.close()
                    elif locked:
                        _query(conn, 'SELECT pg_advisory_unlock(%s,0)', (LOCK_NAMESPACE,))
                        conn.commit()
                except Exception:
                    conn.close()
                    raise


class FollowSession:
    """Short transactions around network work, without row locks during HTTP."""

    def __init__(self, conn, store):
        self.conn = conn
        self.store = store

    def prepare(self):
        """Choose one due follow fairly; abandoned send intents are never replayed."""
        self.next_due_at = None
        follow = _query(self.conn, """SELECT * FROM series_follows WHERE active
            AND next_at<=NOW() ORDER BY next_at,id FOR UPDATE LIMIT 1""")
        if not follow:
            row = _query(self.conn, "SELECT MIN(next_at) AS next_at FROM series_follows WHERE active")
            self.next_due_at = row['next_at'] if row else None
            self.conn.rollback()
            return None
        _query(self.conn, """UPDATE series_notifications SET status='uncertain'
            WHERE follow_id=%s AND status='sending'""", (follow['id'],))
        catalog = self.store._remember(self.conn, follow, 'pending')
        pending = _query(self.conn, """SELECT * FROM series_notifications
            WHERE follow_id=%s AND status='pending' ORDER BY season,episode""", (follow['id'],), fetch='all')
        notice = next((row for row in pending if (row['season'], row['episode']) in catalog), None)
        if notice:
            self.defer(follow['id'], 1.1)
            return dict(notice, user_id=follow['user_id'], series_name=follow['series_name'],
                        edition=follow['edition'])
        from worker_wake import idle_interval_seconds
        self.defer(follow['id'], idle_interval_seconds())
        row = _query(self.conn, "SELECT MIN(next_at) AS next_at FROM series_follows WHERE active")
        self.next_due_at = row['next_at'] if row else None
        self.conn.rollback()
        return None

    def defer(self, follow_id, seconds):
        """Persist a poll or rate-limit deadline instead of sleeping with a transaction."""
        _query(self.conn, "UPDATE series_follows SET next_at=NOW()+(%s*INTERVAL '1 second') WHERE id=%s",
               (seconds, follow_id))
        self.conn.commit()

    def next_deadline(self):
        row = _query(self.conn, "SELECT MIN(next_at) AS next_at FROM series_follows WHERE active")
        self.conn.rollback()
        return row['next_at'] if row else None

    def retry(self, notice, seconds):
        """Commit a rejected intent and its official retry deadline atomically."""
        _query(self.conn, """UPDATE series_follows SET next_at=GREATEST(next_at,
            NOW()+(%s*INTERVAL '1 second')) WHERE user_id=%s""", (seconds, notice['user_id']))
        _query(self.conn, """UPDATE series_notifications SET status='pending'
            WHERE follow_id=%s AND season=%s AND episode=%s AND status='sending'""",
            (notice['follow_id'], notice['season'], notice['episode']))
        self.conn.commit()

    def begin_send(self, notice):
        """Commit intent, then recheck consent immediately before network work."""
        follow = _query(self.conn, "SELECT * FROM series_follows WHERE id=%s FOR UPDATE",
                        (notice['follow_id'],))
        allowed = follow is not None and follow['active']
        if allowed:
            catalog = logical_episodes(self.store._catalog(self.conn, follow))
            allowed = catalog.get((notice['season'], notice['episode'])) == notice['video_id']
        if allowed:
            _query(self.conn, """UPDATE series_follows SET next_at=GREATEST(next_at,
                NOW()+INTERVAL '1.1 seconds') WHERE user_id=%s""", (notice['user_id'],))
            self.finish(notice, 'sending')
            active = _query(self.conn, """SELECT f.active AND n.status='sending' AS active
                FROM series_follows f JOIN series_notifications n ON n.follow_id=f.id
                WHERE f.id=%s AND n.season=%s AND n.episode=%s""",
                (notice['follow_id'], notice['season'], notice['episode']))
            allowed = active is not None and active['active']
        self.conn.commit()
        if not allowed:
            self.finish(notice, 'cancelled')
        return allowed

    def finish(self, notice, status, message_id=None):
        """Record the observed outcome without ever replaying a network call."""
        _query(self.conn, """UPDATE series_notifications SET status=%s,telegram_message_id=%s
            WHERE follow_id=%s AND season=%s AND episode=%s""",
            (status, message_id, notice['follow_id'], notice['season'], notice['episode']))
        self.conn.commit()
