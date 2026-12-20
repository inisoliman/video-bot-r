"""Durable season requests and receipts; Telegram work never runs in a transaction."""

from contextlib import contextmanager

from psycopg2.extras import RealDictCursor

from db_pool import get_db_connection


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS season_delivery_jobs (
        id SERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        progress_message_id BIGINT NOT NULL,
        title TEXT NOT NULL,
        quality TEXT NOT NULL,
        total INTEGER NOT NULL CHECK (total > 0),
        missing INTEGER NOT NULL DEFAULT 0,
        pace DOUBLE PRECISION NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued','running','completed','cancelled','failed','uncertain')),
        stop_requested BOOLEAN NOT NULL DEFAULT FALSE,
        next_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS season_delivery_active_chat_uq
        ON season_delivery_jobs (chat_id) WHERE status IN ('queued','running')""",
    """ALTER TABLE season_delivery_jobs ADD COLUMN IF NOT EXISTS dedupe_key TEXT""",
    """CREATE UNIQUE INDEX IF NOT EXISTS season_delivery_dedupe_uq
        ON season_delivery_jobs (dedupe_key) WHERE dedupe_key IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS season_delivery_items (
        job_id INTEGER NOT NULL REFERENCES season_delivery_jobs(id),
        position INTEGER NOT NULL,
        video_id INTEGER NOT NULL,
        source_chat_id BIGINT NOT NULL,
        source_message_id BIGINT NOT NULL,
        episode_number INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending','sending','sent','failed','uncertain')),
        telegram_message_id BIGINT,
        confirmed_at TIMESTAMPTZ,
        stats_recorded BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (job_id, position),
        UNIQUE (job_id, episode_number)
    )""",
    """CREATE INDEX IF NOT EXISTS season_delivery_due_idx
        ON season_delivery_jobs (next_at, id) WHERE status IN ('queued','running')""",
    """CREATE INDEX IF NOT EXISTS season_delivery_stats_idx
        ON season_delivery_items (job_id, position) WHERE status = 'sent' AND NOT stats_recorded""",
)

# A separate two-integer advisory namespace, unrelated to group cleanup locks.
LOCK_NAMESPACE = 1936023923


def _query(conn, statement, params=(), fetch='one'):
    with conn.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(statement, params)
        if cursor.description is None:
            return None
        return cursor.fetchall() if fetch == 'all' else cursor.fetchone()


class QueueStore:
    """Strict PostgreSQL operations, with no automatic write/commit replay."""

    def __init__(self, connect=get_db_connection):
        self.connect = connect

    def enqueue(self, request, episodes):
        """Atomically snapshot a quality selection; a duplicate chat returns None."""
        with self.connect() as conn:
            job = _query(conn, """
                INSERT INTO season_delivery_jobs
                    (chat_id,user_id,progress_message_id,title,quality,total,missing,pace,dedupe_key)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING
                RETURNING *
            """, (request['chat_id'], request['user_id'], request['progress_message_id'],
                  request['title'], request['quality'], len(episodes), request['missing'], request['pace'],
                  request.get('dedupe_key')))
            if job:
                for position, episode in enumerate(episodes):
                    _query(conn, """INSERT INTO season_delivery_items
                        (job_id,position,video_id,source_chat_id,source_message_id,episode_number)
                        VALUES (%s,%s,%s,%s,%s,%s)""",
                        (job['id'], position, episode['id'], episode['chat_id'],
                         episode['message_id'], int(episode['metadata']['episode_number'])))
            conn.commit()
            return job

    def get(self, job_id):
        """Read durable progress, including confirmed copies only."""
        with self.connect() as conn:
            job = _query(conn, """SELECT j.*,
                (SELECT video_id FROM season_delivery_items i
                 WHERE i.job_id=j.id ORDER BY position LIMIT 1) AS seed_video_id,
                (SELECT COUNT(*) FROM season_delivery_items i
                 WHERE i.job_id=j.id AND i.status='sent') AS sent_count
                FROM season_delivery_jobs j WHERE j.id=%s""", (job_id,))
            conn.rollback()
            return job

    def active_for(self, owner):
        """Recover controls after a lost enqueue/notification response, without a new job."""
        with self.connect() as conn:
            job = _query(conn, """SELECT id FROM season_delivery_jobs
                WHERE user_id=%s AND chat_id=%s AND status IN ('queued','running')""",
                (owner['user_id'], owner['chat_id']))
            conn.rollback()
        return self.get(job['id']) if job else None

    def cancel(self, job_id, owner):
        """Authorize and stop pending work; an already started HTTP call may finish."""
        with self.connect() as conn:
            job = _query(conn, """SELECT * FROM season_delivery_jobs
                WHERE id=%s AND user_id=%s AND chat_id=%s FOR UPDATE""",
                (job_id, owner['user_id'], owner['chat_id']))
            if job and job['status'] in ('queued', 'running'):
                _query(conn, """UPDATE season_delivery_jobs j SET stop_requested=TRUE,
                    status=CASE WHEN EXISTS (SELECT 1 FROM season_delivery_items i
                        WHERE i.job_id=j.id AND i.status='sending') THEN 'running' ELSE 'cancelled' END
                    WHERE id=%s""", (job_id,))
            conn.commit()
            return job is not None

    def due_jobs(self):
        """Bounded scan; the session lock and prepare recheck decide ownership."""
        with self.connect() as conn:
            jobs = _query(conn, """SELECT id FROM season_delivery_jobs
                WHERE status IN ('queued','running') AND next_at<=CURRENT_TIMESTAMP
                ORDER BY next_at,id LIMIT 20""", fetch='all')
            conn.rollback()
            return [job['id'] for job in jobs]

    def next_due_at(self):
        """Earliest persisted deadline for an unfinished delivery job."""
        with self.connect() as conn:
            row = _query(conn, """SELECT MIN(next_at) AS next_at FROM season_delivery_jobs
                WHERE status IN ('queued','running')""")
            conn.rollback()
            return row['next_at'] if row else None

    @contextmanager
    def lock_job(self, job_id):
        """Hold a session lock across commits/HTTP, released only after this step."""
        with self.connect() as conn:
            locked = False
            ownership_known = False
            try:
                locked = _query(conn, 'SELECT pg_try_advisory_lock(%s,%s) AS locked',
                                (LOCK_NAMESPACE, job_id))['locked']
                ownership_known = True
                conn.commit()
                yield JobSession(conn, job_id) if locked else None
            finally:
                # A pooled session must never retain a lock after success OR error.
                # If unlock cannot be confirmed, close rather than return it reusable.
                try:
                    if not ownership_known:
                        conn.close()
                    else:
                        conn.rollback()
                        if locked:
                            _query(conn, 'SELECT pg_advisory_unlock(%s,%s)', (LOCK_NAMESPACE, job_id))
                            conn.commit()
                except Exception:
                    conn.close()
                    raise

    def record_statistics(self):
        """Reconcile one durable receipt atomically, independently of media delivery."""
        with self.connect() as conn:
            receipt = _query(conn, """SELECT i.*,j.user_id FROM season_delivery_items i
                JOIN season_delivery_jobs j ON j.id=i.job_id
                WHERE i.status='sent' AND NOT i.stats_recorded
                ORDER BY i.job_id,i.position FOR UPDATE OF i SKIP LOCKED LIMIT 1""")
            if receipt:
                _query(conn, """UPDATE video_archive SET view_count=COALESCE(view_count,0)+1
                    WHERE id=%s""", (receipt['video_id'],))
                _query(conn, """INSERT INTO user_history (user_id,video_id,last_watched,confirmed_sent_at)
                    SELECT %s,id,%s,%s FROM video_archive WHERE id=%s
                    ON CONFLICT (user_id,video_id) DO UPDATE SET last_watched=
                        GREATEST(user_history.last_watched,EXCLUDED.last_watched),
                        confirmed_sent_at=GREATEST(user_history.confirmed_sent_at,EXCLUDED.confirmed_sent_at)""",
                    (receipt['user_id'], receipt['confirmed_at'], receipt['confirmed_at'], receipt['video_id']))
                _query(conn, """UPDATE season_delivery_items SET stats_recorded=TRUE
                    WHERE job_id=%s AND position=%s""", (receipt['job_id'], receipt['position']))
            conn.commit()
            return receipt is not None


class JobSession:
    """One locked request. An orphan 'sending' marker is terminal, never replayed."""

    def __init__(self, conn, job_id):
        self.conn = conn
        self.job_id = job_id

    def _job(self):
        return _query(self.conn, """SELECT *,next_at<=CURRENT_TIMESTAMP AS due
            FROM season_delivery_jobs WHERE id=%s FOR UPDATE""", (self.job_id,))

    def _status(self, status):
        _query(self.conn, 'UPDATE season_delivery_jobs SET status=%s WHERE id=%s',
               (status, self.job_id))

    def prepare(self):
        """Commit intent before HTTP; abandoned intent halts the entire request."""
        job = self._job()
        episode = None
        if job['status'] in ('queued', 'running') and job['due']:
            episode = _query(self.conn, """SELECT * FROM season_delivery_items
                WHERE job_id=%s AND status IN ('pending','sending') ORDER BY position LIMIT 1""",
                (self.job_id,))
            if episode and episode['status'] == 'sending':
                self._finish_item(episode, 'uncertain')
                episode = None
            elif job['stop_requested']:
                self._status('cancelled')
                episode = None
            elif episode is None:
                self._status('completed')
            else:
                _query(self.conn, """UPDATE season_delivery_items SET status='sending'
                    WHERE job_id=%s AND position=%s""", (self.job_id, episode['position']))
                self._status('running')
                episode = dict(episode, chat_id=job['chat_id'], pace=job['pace'])
        self.conn.commit()
        return episode

    def may_send(self, episode):
        """Check stop once more immediately before the HTTP call."""
        job = self._job()
        allowed = job['status'] == 'running' and not job['stop_requested']
        if not allowed:
            _query(self.conn, """UPDATE season_delivery_items SET status='pending'
                WHERE job_id=%s AND position=%s AND status='sending'""",
                (self.job_id, episode['position']))
            self._status('cancelled')
        self.conn.commit()
        return allowed

    def _finish_item(self, episode, status):
        _query(self.conn, """UPDATE season_delivery_items SET status=%s
            WHERE job_id=%s AND position=%s AND status='sending'""",
            (status, self.job_id, episode['position']))
        self._status(status)

    def rejected(self, episode, delay):
        """Only an explicit 429 rejection is safe to retry, at its durable deadline."""
        job = self._job()
        _query(self.conn, """UPDATE season_delivery_items SET status='pending'
            WHERE job_id=%s AND position=%s AND status='sending'""",
            (self.job_id, episode['position']))
        _query(self.conn, """UPDATE season_delivery_jobs SET status=%s,
            next_at=CURRENT_TIMESTAMP+(%s * INTERVAL '1 second') WHERE id=%s""",
            ('cancelled' if job['stop_requested'] else 'queued', max(delay, job['pace']), self.job_id))
        self.conn.commit()

    def failed(self, episode, status):
        """Store a definitive rejection or uncertain transport result, never retry it."""
        self._job()
        self._finish_item(episode, status)
        self.conn.commit()

    def confirmed(self, episode, message_id):
        """Persist receipt before any metrics; a metrics failure cannot replay HTTP."""
        job = self._job()
        _query(self.conn, """UPDATE season_delivery_items SET status='sent',
            telegram_message_id=%s,confirmed_at=CURRENT_TIMESTAMP
            WHERE job_id=%s AND position=%s AND status='sending'""",
            (message_id, self.job_id, episode['position']))
        pending = _query(self.conn, """SELECT 1 FROM season_delivery_items
            WHERE job_id=%s AND status='pending' LIMIT 1""", (self.job_id,))
        status = 'cancelled' if job['stop_requested'] else 'queued' if pending else 'completed'
        _query(self.conn, """UPDATE season_delivery_jobs SET status=%s,
            next_at=CURRENT_TIMESTAMP+(%s * INTERVAL '1 second') WHERE id=%s""",
            (status, job['pace'], self.job_id))
        self.conn.commit()
