"""Quota waits: the real reset time decides when a provider is used again."""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import action_router  # noqa: E402,F401  (loads the package in its normal import order)
from tgbot.services import quota_wait as qw  # noqa: E402
from tgbot.services import runners  # noqa: E402

NOW = datetime(2026, 5, 12, 13, 0).astimezone()
AGY = "RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 19h54m26s."


def no_windows():
    return []


class ResolveWaitTest(unittest.TestCase):
    def test_agy_message_is_not_capped(self):
        wait = qw.resolve_wait("gemini", AGY, no_windows, NOW)
        self.assertEqual(wait.until, NOW + timedelta(hours=19, minutes=54, seconds=26) + qw.MARGIN)
        self.assertEqual(wait.source, "mesaj")

    def test_long_agy_duration(self):
        wait = qw.resolve_wait("gemini", "quota reached. Resets in 97h1m10s.", no_windows, NOW)
        self.assertEqual(wait.until - NOW, timedelta(hours=97, minutes=2, seconds=10))

    def test_claude_clock_message(self):
        wait = qw.resolve_wait("claude", "You've hit your 5-hour limit · resets 3:20pm", no_windows, NOW)
        self.assertEqual(wait.until, NOW.replace(hour=15, minute=20) + qw.MARGIN)

    def test_claude_clock_that_just_passed_is_not_tomorrow(self):
        wait = qw.resolve_wait("claude", "You've hit your 5-hour limit · resets 12:59pm", no_windows, NOW)
        self.assertEqual(wait.until, NOW + qw.MARGIN)

    def test_usage_gives_the_last_exhausted_window(self):
        soon, late = NOW + timedelta(hours=2), NOW + timedelta(days=3)
        wait = qw.resolve_wait("gemini", "429", lambda: [(0.0, soon), (0.0, late)], NOW)
        self.assertEqual((wait.until, wait.source), (late + qw.MARGIN, "usage"))
        wait = qw.resolve_wait("gemini", "429", lambda: [(0.0, soon), (60.0, late)], NOW)
        self.assertEqual(wait.until, soon + qw.MARGIN)

    def test_short_wait_without_a_known_reset(self):
        for provider, text in (
            ("gemini", "error 429"),
            ("claude", "API Error: Overloaded"),
            ("claude", "You've hit your Opus limit · resets Dec 25, 4pm"),
            ("claude", "quota. Resets in 900h"),
        ):
            wait = qw.resolve_wait(provider, text, no_windows, NOW)
            self.assertEqual(wait.until - NOW, timedelta(minutes=qw.UNKNOWN_RESET_MIN[provider]), text)

    def test_other_errors_do_not_wait(self):
        self.assertIsNone(qw.resolve_wait("gemini", "file not found", no_windows, NOW))
        self.assertIsNone(qw.resolve_wait("gemini", "", no_windows, NOW))


class PauseFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.path = self.state / qw.PAUSE_FILES["gemini"]

    def test_record_then_wait(self):
        wait = qw.record_wait("gemini", AGY, self.state)
        self.assertEqual(qw.waiting_until("gemini", self.state), wait.until)
        self.assertIsNone(qw.waiting_until("claude", self.state))

    def test_expired_wait_and_manual_lock_do_not_hold_the_router(self):
        now = datetime.now().astimezone()
        self.path.write_text(json.dumps({"retry_after": (now - timedelta(minutes=1)).isoformat()}), encoding="utf-8")
        self.assertIsNone(qw.waiting_until("gemini", self.state))
        self.path.write_text(json.dumps({"retry_after": (now + timedelta(hours=1)).isoformat(), "manual_lock": True}), encoding="utf-8")
        self.assertIsNone(qw.waiting_until("gemini", self.state))

    def test_hourly_check_reopens_only_when_every_window_has_room(self):
        now = datetime.now().astimezone()
        data = {
            "paused_at": (now - timedelta(hours=2)).isoformat(),
            "retry_after": (now + timedelta(hours=9)).isoformat(),
        }
        for windows, waiting in (([], True), ([(100.0, None), (0.0, None)], True), ([(100.0, None), (97.0, None)], False)):
            self.path.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch.object(qw, "read_windows", return_value=windows):
                self.assertEqual(qw.waiting_until("gemini", self.state) is not None, waiting, windows)
            self.assertEqual(self.path.exists(), waiting)

    def test_chain_skips_a_waiting_provider_without_starting_it(self):
        qw.record_wait("gemini", AGY, self.state)
        with mock.patch.object(runners, "_backup_settings", return_value=({}, self.state)), \
                mock.patch.object(runners, "_resolve_agy_executable", return_value="agy"), \
                mock.patch.object(runners, "_resolve_claude_executable", return_value=None), \
                mock.patch.object(runners.subprocess, "run") as run:
            res = runners._run_light_model_chain(prompt="x", models=["gemini-helium-low"])
        run.assert_not_called()
        self.assertFalse(res["ok"])
        self.assertTrue(res["is_rate_limit"])
        self.assertIn("yenilenme", res["skipped_models"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
