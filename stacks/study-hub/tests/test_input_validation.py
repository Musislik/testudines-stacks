"""Tests for server-side validation of settings and job submissions."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

STACK_DIR = Path(__file__).resolve().parents[1]
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))
os.environ.setdefault("STUDY_HUB_SKIP_AUTOCREATE", "1")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app, create_context  # noqa: E402
from app.validation import (  # noqa: E402
    VALID_PROVIDERS,
    validate_choice,
    validate_clock,
    validate_numeric_setting,
    validate_time_window,
)


class ValidationHelperTests(unittest.TestCase):
    def test_time_window_normalizes_and_rejects_garbage(self) -> None:
        self.assertEqual(validate_time_window("8:00-22:05"), "08:00-22:05")
        self.assertEqual(validate_time_window(" 22:00 - 08:00 "), "22:00-08:00")
        for bad in ("", "22-08", "25:00-08:00", "08:60-09:00", "08:00", "a:b-c:d", "08:00-09:00-10:00"):
            with self.assertRaises(ValueError, msg=bad):
                validate_time_window(bad)

    def test_clock_allows_empty_only_when_requested(self) -> None:
        self.assertEqual(validate_clock("9:00"), "09:00")
        self.assertEqual(validate_clock("  ", allow_empty=True), "")
        with self.assertRaises(ValueError):
            validate_clock("")
        for bad in ("24:00", "09:61", "9", "09:00:00"):
            with self.assertRaises(ValueError, msg=bad):
                validate_clock(bad)

    def test_numeric_limits(self) -> None:
        self.assertEqual(validate_numeric_setting("agy_daytime_5h_reserve_pct", " 30 "), "30")
        self.assertEqual(validate_numeric_setting("agy_weekly_daily_reserve_pct", 7.5), "7.5")
        for field, bad in (
            ("agy_daytime_5h_reserve_pct", "96"),
            ("agy_daytime_5h_reserve_pct", "-1"),
            ("agy_daytime_5h_reserve_pct", "abc"),
            ("agy_daytime_5h_reserve_pct", "3.5"),
            ("agy_weekly_burn_per_5h_pct", "1"),
            ("agy_weekly_extra_buffer_days", "nan"),
            ("agy_weekly_extra_buffer_days", "inf"),
            ("agy_pre_reset_weekly_minutes", "1441"),
        ):
            with self.assertRaises(ValueError, msg=f"{field}={bad}"):
                validate_numeric_setting(field, bad)

    def test_choice_is_case_insensitive(self) -> None:
        self.assertEqual(validate_choice("provider", " Gemini-API ", VALID_PROVIDERS), "gemini-api")
        with self.assertRaises(ValueError):
            validate_choice("provider", "openai", VALID_PROVIDERS)


class ValidationHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        (base / "vault").mkdir()
        self.ctx = create_context(
            vault_dir=base / "vault",
            data_dir=base / "data",
            work_dir=base / "work",
            quota_url="",
            evolver_internal_url="",
        )
        self.client = TestClient(create_app(self.ctx))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_invalid_settings_rejected_atomically(self) -> None:
        before = self.ctx.db.get_all_settings()
        # One valid field plus one invalid field: nothing may be persisted.
        r = self.client.post(
            "/api/settings",
            json={"agy_model": "auto-changed", "agy_drain_window": "22-08"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("agy_drain_window", r.json()["detail"])
        self.assertEqual(self.ctx.db.get_all_settings(), before)

        for payload in (
            {"agy_active_window": "25:00-08:00"},
            {"agy_5h_reset_anchor": "nine"},
            {"agy_5h_anchor_idle_action": "explode"},
            {"agy_daytime_5h_reserve_pct": "abc"},
            {"agy_daytime_5h_reserve_pct": 500},
            {"agy_weekly_burn_per_5h_pct": "0"},
            {"default_provider": "openai"},
            {"agy_model": "   "},
        ):
            r = self.client.post("/api/settings", json=payload)
            self.assertEqual(r.status_code, 400, msg=str(payload))
        self.assertEqual(self.ctx.db.get_all_settings(), before)

    def test_valid_settings_are_normalized_and_saved(self) -> None:
        r = self.client.post(
            "/api/settings",
            json={
                "agy_active_window": "8:30-21:30",
                "agy_5h_reset_anchor": "",
                "agy_5h_anchor_idle_action": "None",
                "agy_daytime_5h_reserve_pct": "40",
                "agy_weekly_daily_reserve_pct": 7.5,
                "default_provider": "Claude-API",
                "agy_conserve_claude": True,
            },
        )
        self.assertEqual(r.status_code, 200, msg=r.text)
        s = r.json()["settings"]
        self.assertEqual(s["agy_active_window"], "08:30-21:30")
        self.assertEqual(s["agy_drain_window"], "21:30-08:30")
        self.assertEqual(s["agy_5h_reset_anchor"], "")
        self.assertEqual(s["agy_5h_anchor_idle_action"], "none")
        self.assertEqual(s["agy_daytime_5h_reserve_pct"], "40")
        self.assertEqual(s["agy_weekly_daily_reserve_pct"], "7.5")
        self.assertEqual(s["default_provider"], "claude-api")
        self.assertEqual(s["agy_conserve_claude"], "1")

    def test_create_job_rejects_bad_provider_and_mode_without_saving_uploads(self) -> None:
        r = self.client.post(
            "/api/jobs",
            data={"subject": "PSO", "title": "t", "prompt": "p", "provider": "openai"},
        )
        self.assertEqual(r.status_code, 400)
        r = self.client.post(
            "/api/jobs",
            data={"subject": "PSO", "title": "t", "prompt": "p", "schedule_mode": "tomorrow"},
            files=[("files", ("a.txt", b"hello", "text/plain"))],
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.ctx.db.list_jobs(), [])
        self.assertEqual(list((self.ctx.work_dir / "uploads").glob("*")), [])

        r = self.client.post(
            "/api/jobs",
            data={"subject": "PSO", "title": "t", "prompt": "p", "provider": "Gemini-API", "schedule_mode": "Drain"},
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["provider"], "gemini-api")
        self.assertEqual(r.json()["schedule_mode"], "drain")


if __name__ == "__main__":
    unittest.main()
