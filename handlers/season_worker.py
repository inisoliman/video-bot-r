"""Poll persisted requests; each tick sends at most one episode per ready request."""

import logging
import threading

from telebot import apihelper

from season_queue import QueueStore
from worker_wake import _EVENTS, wait_timeout
from .telegram_rate_limit import retry_after_seconds

logger = logging.getLogger(__name__)
_START_LOCK = threading.Lock()
_THREAD = None


class SeasonWorker:
    """Resume safe pending work; ambiguous media results always stop the request."""

    def __init__(self, bot, store=None):
        self.bot = bot
        self.store = store if store is not None else QueueStore()

    def _send(self, session, episode):
        if not session.may_send(episode):
            return
        # pyTelegramBotAPI retries transport errors only when explicitly enabled.
        # Those retries cannot distinguish a lost response from an unsent request.
        if apihelper.RETRY_ON_ERROR:
            session.failed(episode, 'failed')
            return
        try:
            delivered = self.bot.copy_message(episode['chat_id'], episode['source_chat_id'],
                                              episode['source_message_id'], timeout=30)
        except Exception as error:
            delay = retry_after_seconds(error)
            if delay is not None:
                session.rejected(episode, delay)
            else:
                definitive = (isinstance(error, apihelper.ApiTelegramException)
                              and error.error_code in (400, 403, 404))
                session.failed(episode, 'failed' if definitive else 'uncertain')
            return
        message_id = getattr(delivered, 'message_id', None)
        if isinstance(message_id, int) and not isinstance(message_id, bool) and message_id > 0:
            session.confirmed(episode, message_id)
        else:
            session.failed(episode, 'uncertain')

    def _statistics(self):
        try:
            self.store.record_statistics()
        except Exception as error:
            # Durable receipts remain eligible; only accounting is retried.
            logger.warning('Season statistics pending: %s', type(error).__name__)

    def run_once(self, record_statistics=False):
        """A bounded pass; different workers can safely inspect the same requests."""
        jobs = self.store.due_jobs()
        worked = bool(jobs)
        if record_statistics or worked:
            self._statistics()
        for job_id in jobs:
            try:
                with self.store.lock_job(job_id) as session:
                    if session is None:
                        continue
                    episode = session.prepare()
                    if episode is not None:
                        self._send(session, episode)
                    # Keep notification order under the same session lock.
                    from .season_delivery import update_progress
                    update_progress(self.bot, self.store.get(job_id))
            except Exception as error:
                # In particular, never replay HTTP after a DB/commit exception.
                logger.warning('Season step interrupted: %s', type(error).__name__)
            self._statistics()
        next_due = None if worked else getattr(self.store, 'next_due_at', lambda: None)()
        return worked, next_due

    def run(self):
        """Poll deadlines rather than sleeping inside Telegram's retry_after."""
        wake = _EVENTS['season']
        while True:
            wake.clear()
            try:
                worked, next_due = self.run_once(record_statistics=True)
            except Exception as error:
                logger.warning('Season queue unavailable: %s', type(error).__name__)
                worked, next_due = False, None
            wake.wait(1 if worked else wait_timeout(next_due))


def start_season_worker(bot):
    """Start one poller per process after schema bootstrap (safe on repeated init)."""
    global _THREAD
    with _START_LOCK:
        if _THREAD is None or not _THREAD.is_alive():
            worker = SeasonWorker(bot)
            _THREAD = threading.Thread(target=worker.run, name='season-delivery', daemon=True)
            _THREAD.start()
