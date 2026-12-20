"""In-process wake events shared by durable background workers."""

import os
import threading
import time

_EVENTS = {name: threading.Event() for name in ('season', 'follow', 'group')}
DEFAULT_IDLE_SECONDS = 3600
MIN_IDLE_SECONDS = 900


def wake_worker(name):
    """Wake a worker in this process; other processes recover on the fallback."""
    event = _EVENTS.get(name)
    if event is not None:
        event.set()


def wake_season_worker():
    wake_worker('season')


def wake_follow_worker():
    wake_worker('follow')


def wake_group_cleanup_worker():
    wake_worker('group')


def idle_interval_seconds():
    try:
        configured = int(os.getenv('WORKER_IDLE_INTERVAL_SECONDS', DEFAULT_IDLE_SECONDS))
    except (TypeError, ValueError):
        configured = DEFAULT_IDLE_SECONDS
    return max(MIN_IDLE_SECONDS, configured)


def wait_timeout(next_due_at=None, now=None):
    """Seconds until the earlier durable deadline or shared idle boundary."""
    now = time.time() if now is None else now
    interval = idle_interval_seconds()
    fallback = ((int(now) // interval) + 1) * interval - now
    if next_due_at is None:
        return max(0.0, fallback)
    if hasattr(next_due_at, 'timestamp'):
        due = next_due_at.timestamp()
    else:
        due = float(next_due_at)
    return max(0.0, min(fallback, due - now))
