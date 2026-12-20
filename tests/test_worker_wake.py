"""Offline scheduling checks for shared worker wake and fallback timing."""
import support  # noqa: F401

import threading
import time
import unittest
from unittest import mock

from handlers.season_worker import SeasonWorker
from worker_wake import _EVENTS, idle_interval_seconds, wait_timeout, wake_season_worker


class WorkerWakeTest(unittest.TestCase):
    def test_fallback_is_hourly_aligned_and_clamped(self):
        with mock.patch.dict('os.environ', {'WORKER_IDLE_INTERVAL_SECONDS': '20'}):
            self.assertEqual(idle_interval_seconds(), 900)
        with mock.patch.dict('os.environ', {'WORKER_IDLE_INTERVAL_SECONDS': '3600'}):
            self.assertEqual(wait_timeout(now=7201), 3599)

    def test_future_deadline_sleeps_until_due_or_aligned_fallback(self):
        with mock.patch.dict('os.environ', {'WORKER_IDLE_INTERVAL_SECONDS': '900'}):
            self.assertEqual(wait_timeout(7250, now=7201), 49)
            self.assertEqual(wait_timeout(9000, now=7201), 899)

    def test_wake_interrupts_wait_immediately(self):
        _EVENTS['season'].clear()
        thread = threading.Thread(target=lambda: (time.sleep(0.02), wake_season_worker()))
        thread.start()
        started = time.monotonic()
        try:
            self.assertTrue(_EVENTS['season'].wait(0.5))
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            thread.join()
            _EVENTS['season'].clear()

    def test_idle_worker_wait_does_not_touch_store_again_until_woken(self):
        store = mock.Mock()
        worker = SeasonWorker(mock.Mock(), store)
        wake = mock.Mock()
        wake.wait.side_effect = RuntimeError('stop fake worker')
        _EVENTS['season'].clear()
        with mock.patch('handlers.season_worker._EVENTS', {'season': wake}), \
                mock.patch.object(worker, 'run_once', return_value=(False, None)):
            with self.assertRaisesRegex(RuntimeError, 'stop fake worker'):
                worker.run()
        self.assertEqual(wake.wait.call_count, 1)
        timeout = wake.wait.call_args.args[0]
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, idle_interval_seconds())
        store.due_jobs.assert_not_called()
        store.record_statistics.assert_not_called()


if __name__ == '__main__':
    unittest.main()
