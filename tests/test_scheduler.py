import datetime as dt
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from x_radar.server import scheduler


class SchedulerNotifyRetryTests(unittest.TestCase):
    def test_due_retries_notify_without_repeating_scan(self):
        now = dt.datetime(2026, 10, 22, 16, 30, tzinfo=scheduler.TZ)
        day = {"scan_done": True, "notify_attempts": 1,
               "last": (now - scheduler.RETRY_AFTER).isoformat()}
        self.assertTrue(scheduler.due(now, {now.date().isoformat(): day}))
        day["notify_attempts"] = scheduler.MAX_NOTIFY_ATTEMPTS
        self.assertFalse(scheduler.due(now, {now.date().isoformat(): day}))

    def test_failed_notify_retries_only_notify(self):
        now = dt.datetime(2026, 10, 22, 16, 30, tzinfo=scheduler.TZ)
        with tempfile.TemporaryDirectory() as tmp:
            old_state, old_log = scheduler.STATE, scheduler.LOG
            scheduler.STATE = os.path.join(tmp, "state.json")
            scheduler.LOG = os.path.join(tmp, "scheduler.log")
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                return SimpleNamespace(returncode=0 if len(calls) == 1 else 1 if len(calls) == 2 else 0)

            try:
                with patch.object(scheduler.subprocess, "run", side_effect=fake_run):
                    state = {}
                    scheduler.run_once(now, state)
                    self.assertTrue(state[now.date().isoformat()]["scan_done"])
                    self.assertFalse(state[now.date().isoformat()]["ok"])
                    scheduler.run_once(now + scheduler.RETRY_AFTER, state)
            finally:
                scheduler.STATE, scheduler.LOG = old_state, old_log

        self.assertEqual([command[3:] for command in calls], [
            ["scan", "--niches", "--no-trends"], ["notify"], ["notify"]])
        day = state[now.date().isoformat()]
        self.assertEqual(day["attempts"], 1)
        self.assertEqual(day["notify_attempts"], 2)
        self.assertTrue(day["ok"])


if __name__ == "__main__":
    unittest.main()
