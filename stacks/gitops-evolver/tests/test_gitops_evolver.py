"""Comprehensive unit and integration tests for agy-quota, gitops-deployer, and gitops-evolver."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

EVOLVER_STACK = Path(__file__).resolve().parents[1]
STUDY_HUB_STACK = EVOLVER_STACK.parent / "study-hub"


def _load_submodule(root_dir: Path, mod_name: str):
    """Import a module cleanly from an isolated service directory without `app` namespace collision."""
    # Purge any cached `app` package from another service directory
    for k in list(sys.modules.keys()):
        if k == "app" or k.startswith("app."):
            del sys.modules[k]
    path_str = str(root_dir)
    if path_str in sys.path:
        sys.path.remove(path_str)
    sys.path.insert(0, path_str)
    return importlib.import_module(mod_name)


try:
    from fastapi.testclient import TestClient  # type: ignore
except ImportError:
    TestClient = None  # type: ignore


class AgyQuotaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        os.environ["AGY_QUOTA_SKIP_AUTOCREATE"] = "1"
        self.quota_mod = _load_submodule(EVOLVER_STACK / "agy-quota", "app.quota")
        self.leases_mod = _load_submodule(EVOLVER_STACK / "agy-quota", "app.leases")
        self.main_mod = _load_submodule(EVOLVER_STACK / "agy-quota", "app.main")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_two_layer_per_pool_separation_and_linear_weekly_reserve(self) -> None:
        eval_sched = self.quota_mod.evaluate_agy_schedule
        base_settings = dict(self.leases_mod.DEFAULT_QUOTA_SETTINGS)

        # 1. Independent daytime 5h protection: Gemini protected (blocks at 25% <= 30%), Claude unprotected (allows).
        day_usage = {
            "gemini_weekly_pct": 95,
            "gemini_weekly_reset": "2026-12-16T12:00:00Z",  # 2 days left -> reserve 40%
            "gemini_5h_pct": 25,
            "gemini_5h_reset": "2026-12-14T16:00:00Z",
            "claude_weekly_pct": 95,
            "claude_weekly_reset": "2026-12-16T12:00:00Z",
            "claude_5h_pct": 25,
            "claude_5h_reset": "2026-12-14T16:00:00Z",
        }
        s_split_day = {
            **base_settings,
            "agy_gemini_day_protect_5h": "1",
            "agy_gemini_day_5h_reserve_pct": "30",
            "agy_claude_day_protect_5h": "0",
        }
        d_day = eval_sched(day_usage, s_split_day, now=datetime(2026, 12, 14, 13, 0))
        self.assertTrue(d_day.can_drain)
        self.assertFalse(d_day.pools["gemini"].can_drain)
        self.assertEqual(d_day.pools["gemini"].reason, "daytime_5h_protected")
        self.assertTrue(d_day.pools["claude"].can_drain)
        self.assertEqual(d_day.pools["claude"].reason, "daytime_drain_unprotected")
        self.assertEqual(d_day.recommended_drain_pool, "claude")
        self.assertEqual(d_day.recommended_drain_model, "claude-sonnet-5-5-high")

        # 2. Independent night drain toggle: Gemini drains at night, Claude blocked.
        night_usage = {
            **day_usage,
            "gemini_5h_pct": 100,
            "claude_5h_pct": 100,
        }
        s_split_night = {
            **base_settings,
            "agy_gemini_night_drain_enabled": "1",
            "agy_claude_night_drain_enabled": "0",
        }
        d_night = eval_sched(night_usage, s_split_night, now=datetime(2026, 12, 14, 23, 30))
        self.assertTrue(d_night.can_drain)
        self.assertEqual(d_night.recommended_drain_pool, "gemini")
        self.assertEqual(d_night.pools["claude"].reason, "night_drain_disabled")

        # 3. Linear weekly reserve: 20%/day * 4 days = 80% (79% blocked, 81% allowed); 6 days clamped to 100%.
        now_night = datetime(2026, 12, 14, 23, 0)  # 22:00Z
        four_days = {
            "gemini_weekly_pct": 79,
            "gemini_weekly_reset": "2026-12-18T22:00:00Z",
            "gemini_5h_pct": 100,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 79,
            "claude_weekly_reset": "2026-12-18T22:00:00Z",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        d_79 = eval_sched(four_days, base_settings, now=now_night)
        self.assertFalse(d_79.can_drain)
        self.assertAlmostEqual(d_79.pools["gemini"].weekly_reserve_pct, 80.0, places=1)
        self.assertEqual(d_79.pools["gemini"].reason, "weekly_reserve_protected")

        four_days["gemini_weekly_pct"] = 81
        d_81 = eval_sched(four_days, base_settings, now=now_night)
        self.assertTrue(d_81.can_drain)
        self.assertEqual(d_81.recommended_drain_pool, "gemini")
        self.assertEqual(d_81.pools["gemini"].reason, "night_drain")

        six_days = {
            **four_days,
            "gemini_weekly_pct": 100,
            "gemini_weekly_reset": "2026-12-20T22:00:00Z",
        }
        d_6d = eval_sched(six_days, {**base_settings, "agy_pool_mode": "gemini"}, now=now_night)
        self.assertFalse(d_6d.can_drain)
        self.assertAlmostEqual(d_6d.pools["gemini"].weekly_reserve_pct, 100.0, places=1)

    def test_hard_floor_immediate_fallback_and_pool_modes(self) -> None:
        eval_sched = self.quota_mod.evaluate_agy_schedule
        base_settings = dict(self.leases_mod.DEFAULT_QUOTA_SETTINGS)
        low_gemini = {
            "gemini_weekly_pct": 90,
            "gemini_weekly_reset": "2026-12-18T12:00:00Z",
            "gemini_5h_pct": 3,
            "gemini_5h_reset": "2026-12-14T16:00:00Z",
            "claude_weekly_pct": 90,
            "claude_weekly_reset": "2026-12-18T12:00:00Z",
            "claude_5h_pct": 85,
            "claude_5h_reset": "2026-12-14T16:00:00Z",
        }
        now_dt = datetime(2026, 12, 14, 14, 0)
        d_auto = eval_sched(low_gemini, {**base_settings, "agy_pool_mode": "auto"}, now=now_dt)
        self.assertTrue(d_auto.can_run_immediate)
        self.assertEqual(d_auto.recommended_immediate_pool, "claude")
        self.assertEqual(d_auto.recommended_immediate_model, "claude-sonnet-5-5-high")
        self.assertFalse(d_auto.pools["gemini"].can_run_immediate)

        d_gem_only = eval_sched(low_gemini, {**base_settings, "agy_pool_mode": "gemini"}, now=now_dt)
        self.assertFalse(d_gem_only.can_run_immediate)

        both_low = {**low_gemini, "claude_5h_pct": 4}
        d_both = eval_sched(both_low, base_settings, now=now_dt)
        self.assertFalse(d_both.can_run_immediate)

    def test_weekly_anchor_last_night_sprint_and_priority_tiebreak(self) -> None:
        eval_sched = self.quota_mod.evaluate_agy_schedule
        base_settings = dict(self.leases_mod.DEFAULT_QUOTA_SETTINGS)
        inactive = {
            "gemini_weekly_pct": 100,
            "gemini_weekly_reset": "",
            "gemini_5h_pct": 100,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 100,
            "claude_weekly_reset": "",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        # Midpoint of 22:00-07:00 is 02:30. Wait at 23:00, launch at 02:30.
        d_wait = eval_sched(inactive, base_settings, now=datetime(2026, 12, 14, 23, 0))
        self.assertFalse(d_wait.can_drain)
        self.assertEqual(d_wait.pools["gemini"].anchor_target_hhmm, "02:30")
        self.assertIn("waiting_for_weekly_anchor", d_wait.reason)

        d_mid = eval_sched(inactive, base_settings, now=datetime(2026, 12, 15, 2, 30))
        self.assertTrue(d_mid.can_drain)
        self.assertTrue(d_mid.is_weekly_anchor)
        self.assertEqual(d_mid.reason, "weekly_anchor_start")
        self.assertEqual(d_mid.recommended_drain_pool, "gemini")

        # Explicit HH:MM anchor 04:00 blocks at 02:30 and launches at 04:00.
        s_0400 = {**base_settings, "agy_gemini_weekly_anchor_time": "04:00", "agy_claude_weekly_anchor_time": "off"}
        d_0230 = eval_sched(inactive, s_0400, now=datetime(2026, 12, 15, 2, 30))
        self.assertFalse(d_0230.can_drain)
        d_0400 = eval_sched(inactive, s_0400, now=datetime(2026, 12, 15, 4, 0))
        self.assertTrue(d_0400.can_drain)
        self.assertTrue(d_0400.is_weekly_anchor)
        self.assertEqual(d_0400.recommended_drain_pool, "gemini")

        # Once active (~168h left), Gate 4 stops further drain immediately.
        just_started = {
            **inactive,
            "gemini_weekly_reset": "2026-12-22T02:30:00Z",
            "claude_weekly_reset": "2026-12-22T02:30:00Z",
        }
        d_started = eval_sched(just_started, base_settings, now=datetime(2026, 12, 15, 3, 35))
        self.assertFalse(d_started.can_drain)
        self.assertIn("weekly_reserve_protected", d_started.reason)

        # Last-night sprint: reset at 02:30 inside 22:00-07:00 lifts reserves; daytime reset at 16:41 does not.
        # 2026-12-15 02:30 CET = 01:30Z; 2026-12-14 23:00 CET = 22:00Z.
        sprint_and_regular = {
            "gemini_weekly_pct": 85,
            "gemini_weekly_reset": "2026-12-15T15:41:00Z",  # Daytime reset -> regular night_drain (prio 1)
            "gemini_5h_pct": 100,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 12,
            "claude_weekly_reset": "2026-12-15T01:30:00Z",  # Inside current night -> last_night_sprint (prio 3)
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        d_prio = eval_sched(sprint_and_regular, base_settings, now=datetime(2026, 12, 14, 23, 0))
        self.assertTrue(d_prio.can_drain)
        self.assertTrue(d_prio.is_last_night_sprint)
        self.assertEqual(d_prio.recommended_drain_pool, "claude")
        self.assertEqual(d_prio.pools["claude"].effective_weekly_reserve_pct, 0.0)
        self.assertEqual(d_prio.pools["gemini"].reason, "night_drain")
        self.assertFalse(d_prio.pools["gemini"].is_last_night_sprint)

        # Anchor (prio 2) beats regular night drain (prio 1).
        anchor_vs_regular = {
            "gemini_weekly_pct": 85,
            "gemini_weekly_reset": "2026-12-15T15:41:00Z",
            "gemini_5h_pct": 100,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 100,
            "claude_weekly_reset": "",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        d_av = eval_sched(anchor_vs_regular, base_settings, now=datetime(2026, 12, 15, 2, 30))
        self.assertTrue(d_av.can_drain)
        self.assertTrue(d_av.is_weekly_anchor)
        self.assertEqual(d_av.recommended_drain_pool, "claude")

    def test_legacy_quota_db_migration_preserves_study_hub_and_seeds_evolver(self) -> None:
        import sqlite3

        # Account A: legacy Study Hub with agy_model=gemini-helium-high.
        db_a = self.base / "quota_a.db"
        conn = sqlite3.connect(str(db_a))
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            INSERT INTO settings VALUES ('agy_drain_window', '22:00-08:00', '2026-12-20T00:00:00Z');
            INSERT INTO settings VALUES ('agy_daytime_5h_reserve_pct', '35', '2026-12-20T00:00:00Z');
            INSERT INTO settings VALUES ('agy_model', 'gemini-helium-high', '2026-12-20T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()
        store_a = self.leases_mod.QuotaStore(db_a, default_gemini_model="gemini-helium-high")
        sa = store_a.get_all_settings()
        self.assertEqual(sa["agy_night_window"], "22:00-08:00")
        self.assertEqual(sa["agy_gemini_model"], "gemini-helium-high")
        self.assertEqual(sa["agy_claude_model"], "claude-sonnet-5-5-high")
        self.assertEqual(sa["agy_pool_mode"], "auto")
        self.assertEqual(sa["agy_gemini_day_5h_reserve_pct"], "35")
        self.assertEqual(sa["agy_claude_day_5h_reserve_pct"], "35")

        # Account B: legacy Evolver with agy_model=auto seeds gemini-pro-orchestrator-neon.
        db_b = self.base / "quota_b.db"
        conn = sqlite3.connect(str(db_b))
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            INSERT INTO settings VALUES ('agy_drain_window', '22:00-08:00', '2026-12-20T00:00:00Z');
            INSERT INTO settings VALUES ('agy_model', 'auto', '2026-12-20T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()
        store_b = self.leases_mod.QuotaStore(db_b, default_gemini_model="gemini-pro-orchestrator-neon")
        sb = store_b.get_all_settings()
        self.assertEqual(sb["agy_gemini_model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(sb["agy_claude_model"], "claude-sonnet-5-5-high")
        self.assertEqual(sb["agy_pool_mode"], "auto")

    def test_exclusive_lease_mutex_heartbeat_and_ttl_expiry(self) -> None:
        store = self.leases_mod.QuotaStore(self.base / "quota.db")
        t0 = datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc)

        ok1, lease1, reason1 = store.acquire_lease(
            consumer="study-worker", tier=1, pool="gemini", job_ref="study-1", ttl_sec=600, now=t0
        )
        self.assertTrue(ok1)
        self.assertEqual(reason1, "granted")
        assert lease1 is not None

        # Second consumer is blocked while lease is active
        ok2, holder, reason2 = store.acquire_lease(
            consumer="evolver-worker", tier=3, pool="gemini", job_ref="ev-1", ttl_sec=600, now=t0 + timedelta(seconds=60)
        )
        self.assertFalse(ok2)
        self.assertIn("study-worker", reason2)
        assert holder is not None and holder["lease_id"] == lease1["lease_id"]

        # Heartbeat extends TTL
        hb = store.heartbeat_lease(lease1["lease_id"], ttl_sec=900, now=t0 + timedelta(seconds=300))
        self.assertIsNotNone(hb)

        # Expiry automatically clears stale lease after crash
        ok3, lease3, _ = store.acquire_lease(
            consumer="evolver-worker",
            tier=3,
            pool="gemini",
            job_ref="ev-2",
            ttl_sec=300,
            now=t0 + timedelta(seconds=1500),
        )
        self.assertTrue(ok3)
        assert lease3 is not None
        self.assertEqual(lease3["consumer"], "evolver-worker")
        self.assertTrue(store.release_lease(lease3["lease_id"]))
        self.assertIsNone(store.get_active_lease(now=t0 + timedelta(seconds=1510)))

    def test_agy_has_auth_state_ignores_empty_nosync_symlinks(self) -> None:
        cli_mod = _load_submodule(EVOLVER_STACK / "agy-quota", "app.agy_cli")
        home_dir = self.base / "fresh-home"
        work_dir = self.base / "fresh-work"
        cli_mod.ensure_agy_nosync_links(home_dir, work_dir)
        # Idempotent second call must succeed cleanly
        cli_mod.ensure_agy_nosync_links(home_dir, work_dir)
        info_empty = cli_mod.check_agy_status(home_dir=home_dir, include_usage=False)
        self.assertFalse(info_empty["has_auth_state"])

        # Adding an actual auth file marks has_auth_state=True
        (home_dir / ".gemini" / "antigravity-cli" / "oauth_creds.json").write_text("{}", encoding="utf-8")
        info_auth = cli_mod.check_agy_status(home_dir=home_dir, include_usage=False)
        self.assertTrue(info_auth["has_auth_state"])

    def test_try_acquire_lease_fast_rejects_contender_without_forcing_cli_refresh(self) -> None:
        calls = {"count": 0}
        usage_sample = {
            "gemini_weekly_pct": 85,
            "gemini_weekly_reset": "2026-12-18T12:00:00Z",
            "gemini_5h_pct": 95,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 85,
            "claude_weekly_reset": "2026-12-18T12:00:00Z",
            "claude_5h_pct": 95,
            "claude_5h_reset": "",
        }

        def count_usage():
            calls["count"] += 1
            return dict(usage_sample)

        ctx = self.main_mod.create_context(
            data_dir=self.base / "fdata",
            work_dir=self.base / "fwork",
            home_dir=self.base / "fhome",
            usage_fetcher=count_usage,
            now_provider=lambda: datetime(2026, 12, 14, 23, 0),
        )
        first = ctx.try_acquire_lease(consumer="study-worker", tier=1, ttl_sec=600)
        self.assertTrue(first["granted"])
        self.assertEqual(first["recommended_pool"], "gemini")
        self.assertEqual(first["recommended_model"], "gemini-helium-high")
        self.assertEqual(first["lease"]["model"], "gemini-helium-high")
        self.assertEqual(calls["count"], 1)

        # Second consumer contends while lease is held -> must fast-reject using cached usage (no extra CLI call)
        second = ctx.try_acquire_lease(consumer="evolver-worker", tier=3, ttl_sec=600)
        self.assertFalse(second["granted"])
        self.assertIn("lease_held_by_study-worker", second["reason"])
        self.assertEqual(second["recommended_model"], "gemini-helium-high")
        self.assertEqual(calls["count"], 1)

    @unittest.skipIf(TestClient is None, "FastAPI TestClient not installed")
    def test_agy_quota_http_api_blocks_drain_in_daytime_and_validates_settings(self) -> None:
        now_box = {"dt": datetime(2026, 12, 14, 14, 0)}  # 14:00 daytime
        usage_sample = {
            "gemini_weekly_pct": 85,
            "gemini_weekly_reset": "2026-12-18T12:00:00Z",
            "gemini_5h_pct": 20,  # Below 30% daytime floor
            "gemini_5h_reset": "2026-12-14T16:00:00Z",
            "claude_weekly_pct": 85,
            "claude_weekly_reset": "2026-12-18T12:00:00Z",
            "claude_5h_pct": 20,
            "claude_5h_reset": "2026-12-14T16:00:00Z",
        }
        ctx = self.main_mod.create_context(
            data_dir=self.base / "qdata",
            work_dir=self.base / "qwork",
            home_dir=self.base / "qhome",
            usage_fetcher=lambda: dict(usage_sample),
            now_provider=lambda: now_box["dt"],
            default_gemini_model="gemini-pro-orchestrator-neon",
        )
        app = self.main_mod.create_app(ctx)
        client = TestClient(app)

        self.assertEqual(client.get("/api/health").status_code, 200)
        st = client.get("/api/quota/status").json()
        self.assertIn("gemini-pro-orchestrator-neon", st["available_models"]["gemini"])
        self.assertEqual(st["settings"]["agy_gemini_model"], "gemini-pro-orchestrator-neon")

        # Invalid settings rejected with HTTP 400
        self.assertEqual(client.post("/api/quota/settings", json={"agy_night_window": "bad"}).status_code, 400)
        self.assertEqual(client.post("/api/quota/settings", json={"agy_pool_mode": "invalid"}).status_code, 400)
        self.assertEqual(client.post("/api/quota/settings", json={"agy_gemini_weekly_anchor_time": "25:00"}).status_code, 400)

        # Tier 3 drain denied during daytime when 5h is below protected reserve
        r_deny = client.post("/api/lease/acquire", json={"consumer": "evolver-worker", "tier": 3, "ttl_sec": 300})
        self.assertEqual(r_deny.status_code, 200)
        self.assertFalse(r_deny.json()["granted"])
        self.assertIn("drain_blocked", r_deny.json()["reason"])

        # Tier 0 immediate allowed during daytime and returns resolved model
        r_imm = client.post("/api/lease/acquire", json={"consumer": "evolver-worker", "tier": 0, "ttl_sec": 300})
        self.assertTrue(r_imm.json()["granted"])
        self.assertEqual(r_imm.json()["recommended_model"], "gemini-pro-orchestrator-neon")
        lid = r_imm.json()["lease"]["lease_id"]
        self.assertEqual(r_imm.json()["lease"]["model"], "gemini-pro-orchestrator-neon")
        self.assertTrue(client.post("/api/lease/release", json={"lease_id": lid}).json()["released"])


class GitOpsDeployerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        os.environ["DEPLOYER_SKIP_AUTOCREATE"] = "1"
        self.dep_mod = _load_submodule(EVOLVER_STACK / "deployer", "app.main")

        self.stacks_root = self.base / "testudines-stacks"
        (self.stacks_root / "stacks" / "study-hub").mkdir(parents=True, exist_ok=True)
        (self.stacks_root / "stacks" / "study-hub" / "compose.yaml").write_text(
            "services:\n  study-web:\n    image: study-hub-web:latest\n",
            encoding="utf-8",
        )
        (self.stacks_root / "stacks" / "gitops-evolver").mkdir(parents=True, exist_ok=True)
        (self.stacks_root / "stacks" / "gitops-evolver" / "compose.yaml").write_text(
            "services:\n  evolver-web:\n    image: testudines-gitops-evolver:latest\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_deployer_service_guards_and_auto_rollback_offline(self) -> None:
        executed_cmds: list[list[str]] = []
        health_ok = {"val": True}
        head_sha = {"val": "aaaa1111"}

        def fake_runner(cmd: list[str], *, cwd=None, env=None, timeout=300.0):
            executed_cmds.append(cmd)
            joined = " ".join(cmd)
            if "rev-parse HEAD" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{head_sha['val']}\n", stderr="")
            if "pull --ff-only" in joined:
                head_sha["val"] = "cccc3333" if head_sha["val"] == "bbbb2222" else "bbbb2222"
                return subprocess.CompletedProcess(cmd, 0, stdout="Fast-forward\n", stderr="")
            if "reset --hard" in joined:
                head_sha["val"] = "aaaa1111"
                return subprocess.CompletedProcess(cmd, 0, stdout="HEAD is now at aaaa1111\n", stderr="")
            if "config --images" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="study-hub-web:latest\n", stderr="")
            if "ps --format json" in joined:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='[{"Service":"study-web","State":"running","Health":"healthy"}]\n', stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        svc = self.dep_mod.create_service(
            stacks_root=self.stacks_root,
            allowed_stacks={"study-hub", "gitops-evolver"},
            internal_token="secret-deploy-token",
            cmd_runner=fake_runner,
            http_checker=lambda _url, _t: (health_ok["val"], "ok" if health_ok["val"] else "500 error"),
        )
        Req = self.dep_mod.DeployRequestBody
        HttpExc = self.dep_mod.HTTPException

        with self.assertRaises(HttpExc) as e_self:
            svc.deploy_stack(Req(stack="gitops-evolver"))
        self.assertEqual(e_self.exception.status_code, 403)

        with self.assertRaises(HttpExc) as e_ref:
            svc.deploy_stack(Req(stack="study-hub", branch="--evil"))
        self.assertEqual(e_ref.exception.status_code, 400)

        with self.assertRaises(HttpExc) as e_ssrf:
            svc.deploy_stack(Req(stack="study-hub", health_url="http://169.254.169.254/latest/meta-data"))
        self.assertEqual(e_ssrf.exception.status_code, 400)

        ok = svc.deploy_stack(Req(stack="study-hub", health_timeout_sec=5))
        self.assertEqual(ok["status"], "deployed")
        self.assertTrue(any("study-hub-web:rollback" in c for c in executed_cmds))

        executed_cmds.clear()
        health_ok["val"] = False
        rb = svc.deploy_stack(Req(stack="study-hub", health_timeout_sec=2))
        self.assertEqual(rb["status"], "rolled_back")
        self.assertTrue(any("reset" in c and "--hard" in c for c in executed_cmds))

    @unittest.skipIf(TestClient is None, "FastAPI TestClient not installed")
    def test_auth_allowlist_self_deploy_guard_and_auto_rollback(self) -> None:
        executed_cmds: list[list[str]] = []
        health_ok = {"val": True}
        head_sha = {"val": "aaaa1111"}

        def fake_runner(cmd: list[str], *, cwd=None, env=None, timeout=300.0):
            executed_cmds.append(cmd)
            joined = " ".join(cmd)
            if "rev-parse HEAD" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{head_sha['val']}\n", stderr="")
            if "pull --ff-only" in joined:
                head_sha["val"] = "cccc3333" if head_sha["val"] == "bbbb2222" else "bbbb2222"
                return subprocess.CompletedProcess(cmd, 0, stdout="Fast-forward\n", stderr="")
            if "reset --hard" in joined:
                head_sha["val"] = "aaaa1111"
                return subprocess.CompletedProcess(cmd, 0, stdout="HEAD is now at aaaa1111\n", stderr="")
            if "config --images" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="study-hub-web:latest\n", stderr="")
            if "ps --format json" in joined:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout='[{"Service":"study-web","State":"running","Health":"healthy"}]\n', stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        svc = self.dep_mod.create_service(
            stacks_root=self.stacks_root,
            allowed_stacks={"study-hub", "gitops-evolver"},  # gitops-evolver MUST still be stripped!
            internal_token="secret-deploy-token",
            cmd_runner=fake_runner,
            http_checker=lambda _url, _t: (health_ok["val"], "ok" if health_ok["val"] else "500 error"),
        )
        app = self.dep_mod.create_app(svc)
        client = TestClient(app)

        # 1. Missing/wrong token rejected
        self.assertEqual(client.post("/api/deploy", json={"stack": "study-hub"}).status_code, 401)
        self.assertEqual(
            client.post("/api/deploy", json={"stack": "study-hub"}, headers={"Authorization": "Bearer wrong"}).status_code,
            403,
        )

        hdrs = {"Authorization": "Bearer secret-deploy-token"}

        # 2. Protected self-deploy strictly blocked even if configured in allowed_stacks
        self.assertEqual(client.post("/api/deploy", json={"stack": "gitops-evolver"}, headers=hdrs).status_code, 403)
        self.assertEqual(client.post("/api/deploy", json={"stack": "minecraft"}, headers=hdrs).status_code, 403)

        # 3. Happy path deploy
        r_ok = client.post("/api/deploy", json={"stack": "study-hub", "health_timeout_sec": 5}, headers=hdrs)
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.json()
        self.assertEqual(body["status"], "deployed")
        self.assertEqual(body["previous_commit"], "aaaa1111")
        self.assertEqual(body["deployed_commit"], "bbbb2222")
        self.assertTrue(any("tag" in c and "study-hub-web:rollback" in c for c in executed_cmds))

        # 4. Failed post-deploy healthcheck -> automatic rollback to previous commit + :rollback tag!
        executed_cmds.clear()
        head_sha["val"] = "bbbb2222"
        health_ok["val"] = False
        r_rb = client.post("/api/deploy", json={"stack": "study-hub", "health_timeout_sec": 5}, headers=hdrs)
        self.assertEqual(r_rb.status_code, 200)
        rb_body = r_rb.json()
        self.assertEqual(rb_body["status"], "rolled_back")
        self.assertTrue(any("reset" in c and "--hard" in c for c in executed_cmds))
        self.assertTrue(any("up" in c and "--no-build" in c for c in executed_cmds))

        # 5. expected_commit mismatch fails before docker compose build and resets HEAD back
        executed_cmds.clear()
        head_sha["val"] = "aaaa1111"
        health_ok["val"] = True
        r_mis = client.post(
            "/api/deploy",
            json={"stack": "study-hub", "expected_commit": "deadbeef", "health_timeout_sec": 5},
            headers=hdrs,
        )
        self.assertEqual(r_mis.status_code, 200)
        self.assertEqual(r_mis.json()["status"], "failed")
        self.assertIn("expected_commit mismatch", r_mis.json()["reason"])
        self.assertFalse(any("build" in c for c in executed_cmds))

        # 6. Invalid git ref or external health_url rejected with HTTP 400
        self.assertEqual(
            client.post("/api/deploy", json={"stack": "study-hub", "branch": "--evil"}, headers=hdrs).status_code,
            400,
        )
        self.assertEqual(
            client.post(
                "/api/deploy",
                json={"stack": "study-hub", "health_url": "http://169.254.169.254/latest/meta-data"},
                headers=hdrs,
            ).status_code,
            400,
        )


class GitOpsEvolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        os.environ["EVOLVER_SKIP_AUTOCREATE"] = "1"
        if str(EVOLVER_STACK / "evolver") not in sys.path:
            sys.path.insert(0, str(EVOLVER_STACK / "evolver"))

        from evolver.db import EvolverDatabase
        from evolver.sandbox import SandboxManager
        from evolver.targets import is_allowed_stack_path

        self.EvolverDatabase = EvolverDatabase
        self.SandboxManager = SandboxManager
        self.is_allowed_stack_path = is_allowed_stack_path
        if TestClient is not None:
            from evolver.web import create_app, create_context

            self.create_app = create_app
            self.create_context = create_context
        else:
            self.create_app = None
            self.create_context = None

        # Set up isolated testudines-stacks repo with remote + study-hub fixture
        self.stacks_remote = self.base / "stacks-remote.git"
        subprocess.run(["git", "init", "--bare", str(self.stacks_remote)], check=True, capture_output=True)

        self.stacks_repo = self.base / "repos" / "testudines-stacks"
        sh_dir = self.stacks_repo / "stacks" / "study-hub"
        sh_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(STUDY_HUB_STACK / "app", sh_dir / "app", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copy2(STUDY_HUB_STACK / "compose.yaml", sh_dir / "compose.yaml")
        shutil.copy2(STUDY_HUB_STACK / "Dockerfile.web", sh_dir / "Dockerfile.web")
        shutil.copy2(STUDY_HUB_STACK / "requirements-web.txt", sh_dir / "requirements-web.txt")
        (sh_dir / "tests").mkdir(parents=True, exist_ok=True)
        (sh_dir / "tests" / "test_fast.py").write_text(
            "import unittest\nclass Fast(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-b", "master"], cwd=self.stacks_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=self.stacks_repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=self.stacks_repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=self.stacks_repo, check=True)
        subprocess.run(["git", "commit", "-m", "chore: init"], cwd=self.stacks_repo, check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "forgejo", str(self.stacks_remote)], cwd=self.stacks_repo, check=True)
        subprocess.run(["git", "push", "forgejo", "master"], cwd=self.stacks_repo, check=True, capture_output=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_target_whitelist_allows_dockerfile_and_compose_blocks_env_and_self(self) -> None:
        self.assertTrue(self.is_allowed_stack_path("study-hub", "Dockerfile.web"))
        self.assertTrue(self.is_allowed_stack_path("study-hub", "requirements-web.txt"))
        self.assertTrue(self.is_allowed_stack_path("study-hub", "compose.yaml"))
        self.assertFalse(self.is_allowed_stack_path("study-hub", ".env"))
        self.assertFalse(self.is_allowed_stack_path("gitops-evolver", "compose.yaml"))

    def test_five_gates_approve_deploy_and_auto_revert_on_deployer_rollback(self) -> None:
        db = self.EvolverDatabase(self.base / "data" / "evolver.db")

        class _FakeDeployer:
            token = "tok"

            def __init__(self, result_status: str):
                self.result_status = result_status
                self.calls: list[dict[str, Any]] = []

            def deploy(self, **kwargs):
                self.calls.append(kwargs)
                return {
                    "status": self.result_status,
                    "previous_commit": "prev",
                    "deployed_commit": kwargs.get("expected_commit", ""),
                    "reason": "simulated",
                    "logs": "[deploy] simulated",
                }

        class _MockProvider:
            def __init__(self, fn):
                self.fn = fn

            def run_sandbox(self, sb_ctx, on_log):
                on_log("[mock] running")
                return self.fn(sb_ctx)

        # 1. Invalid YAML in compose.yaml MUST fail Gate 1
        def bad_yaml_agent(sb_ctx):
            (sb_ctx.stack_sandbox_dir / "compose.yaml").write_text("not_services: [1, 2]\n", encoding="utf-8")
            return {"title": "Bad compose", "rationale": "Broken", "commit_message": "fix(study-hub): break compose"}

        mgr_ok = self.SandboxManager(
            db=db,
            vault_dir=None,
            stacks_src_dir=self.stacks_repo,
            work_dir=self.base / "work",
            stacks_repo_dir=self.stacks_repo,
            allowed_stacks={"study-hub"},
            deployer=_FakeDeployer("deployed"),
        )
        j_bad = db.create_job(job_type="auto_system_improve", target="study-hub", title="Bad", prompt="x")
        with self.assertRaises(ValueError) as ctx_err:
            mgr_ok.execute_sandbox_job(job=j_bad, provider=_MockProvider(bad_yaml_agent), on_log=lambda _m: None)
        self.assertIn("Gate 1 FAILED", str(ctx_err.exception))

        # 2. Valid Dockerfile.web comment + README change passes ALL 5 gates and deploys cleanly!
        def good_docker_agent(sb_ctx):
            df = sb_ctx.stack_sandbox_dir / "Dockerfile.web"
            df.write_text(df.read_text(encoding="utf-8") + "# evolved via gitops-evolver\n", encoding="utf-8")
            return {
                "title": "Uprava Dockerfile.web",
                "rationale": "Overuje moznost upravy Dockerfile nad kontejnery.",
                "commit_message": "chore(study-hub): document Dockerfile.web evolution",
            }

        j_ok = db.create_job(job_type="auto_system_improve", target="study-hub", title="Good", prompt="x")
        prop = mgr_ok.execute_sandbox_job(job=j_ok, provider=_MockProvider(good_docker_agent), on_log=lambda _m: None)
        self.assertEqual(prop["status"], "pending")
        self.assertIn("Gate 5 OK", prop["test_output"])

        approved = mgr_ok.approve_proposal(prop["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["deploy_status"], "deployed")
        self.assertEqual(approved["push_status"], "pushed")
        self.assertIn("# evolved via gitops-evolver", (self.stacks_repo / "stacks/study-hub/Dockerfile.web").read_text())

        # 3. If deployer rolls back, evolver automatically reverts the Git merge commit and marks proposal rolled_back!
        mgr_rb = self.SandboxManager(
            db=db,
            vault_dir=None,
            stacks_src_dir=self.stacks_repo,
            work_dir=self.base / "work",
            stacks_repo_dir=self.stacks_repo,
            allowed_stacks={"study-hub"},
            deployer=_FakeDeployer("rolled_back"),
        )

        def second_agent(sb_ctx):
            df = sb_ctx.stack_sandbox_dir / "Dockerfile.web"
            df.write_text(df.read_text(encoding="utf-8") + "# will rollback\n", encoding="utf-8")
            return {
                "title": "Rollback test",
                "rationale": "Simulace selhani healthchecku po deployi.",
                "commit_message": "chore(study-hub): test automatic rollback",
            }

        j_rb = db.create_job(job_type="auto_system_improve", target="study-hub", title="RB", prompt="x")
        prop2 = mgr_rb.execute_sandbox_job(job=j_rb, provider=_MockProvider(second_agent), on_log=lambda _m: None)
        res_rb = mgr_rb.approve_proposal(prop2["id"])
        self.assertEqual(res_rb["status"], "rolled_back")
        self.assertNotIn("# will rollback", (self.stacks_repo / "stacks/study-hub/Dockerfile.web").read_text())

    def test_rework_updates_existing_branch_and_push_failure_skips_deploy(self) -> None:
        db = self.EvolverDatabase(self.base / "data2" / "evolver.db")

        class _CountingDeployer:
            token = "tok"

            def __init__(self) -> None:
                self.calls: list[dict[str, Any]] = []

            def deploy(self, **kwargs):
                self.calls.append(kwargs)
                return {
                    "status": "deployed",
                    "previous_commit": "prev",
                    "deployed_commit": kwargs.get("expected_commit", ""),
                    "reason": "ok",
                    "logs": "ok",
                }

        class _MockProvider:
            def __init__(self, fn):
                self.fn = fn

            def run_sandbox(self, sb_ctx, on_log):
                return self.fn(sb_ctx)

        dep = _CountingDeployer()
        mgr = self.SandboxManager(
            db=db,
            vault_dir=None,
            stacks_src_dir=self.stacks_repo,
            work_dir=self.base / "work2",
            stacks_repo_dir=self.stacks_repo,
            allowed_stacks={"study-hub"},
            deployer=dep,
        )

        # 1. Generate v1 (with an extra file JUNK_V1.md) and sync its branch so agent/proposal-<id> already exists
        def v1_agent(sb_ctx):
            df = sb_ctx.stack_sandbox_dir / "Dockerfile.web"
            df.write_text(df.read_text(encoding="utf-8") + "# marker-v1\n", encoding="utf-8")
            (sb_ctx.stack_sandbox_dir / "JUNK_V1.md").write_text("temporary v1 file\n", encoding="utf-8")
            return {"title": "V1", "rationale": "V1", "commit_message": "chore(study-hub): v1 marker"}

        j1 = db.create_job(job_type="auto_system_improve", target="study-hub", title="V1", prompt="x")
        p1 = mgr.execute_sandbox_job(job=j1, provider=_MockProvider(v1_agent), on_log=lambda _m: None)
        p1_synced = mgr.sync_proposal_branch(p1["id"])
        self.assertEqual(p1_synced["push_status"], "pushed")

        # 2. Rework proposal to v2 (dropping JUNK_V1.md!) -> JUNK_V1.md MUST NOT leak into master on approve!
        rw = mgr.rework_proposal(p1["id"], "Replace v1 with v2 and remove JUNK_V1.md")

        def v2_agent(sb_ctx):
            df = sb_ctx.stack_sandbox_dir / "Dockerfile.web"
            txt = df.read_text(encoding="utf-8").replace("# marker-v1", "# marker-v2")
            df.write_text(txt, encoding="utf-8")
            (sb_ctx.stack_sandbox_dir / "JUNK_V1.md").unlink()
            return {"title": "V2", "rationale": "V2", "commit_message": "chore(study-hub): v2 marker"}

        p2 = mgr.execute_sandbox_job(
            job=rw["job"],
            provider=_MockProvider(v2_agent),
            on_log=lambda _m: None,
            rework_proposal_id=p1["id"],
        )
        self.assertEqual(p2["push_status"], "pending_branch_sync")
        approved = mgr.approve_proposal(p1["id"])
        self.assertEqual(approved["status"], "approved")
        final_df = (self.stacks_repo / "stacks/study-hub/Dockerfile.web").read_text(encoding="utf-8")
        self.assertIn("# marker-v2", final_df)
        self.assertNotIn("# marker-v1", final_df)
        self.assertFalse((self.stacks_repo / "stacks/study-hub/JUNK_V1.md").exists())
        self.assertEqual(len(dep.calls), 1)

        # 3. Break remote URL so git push fails -> deployer MUST NOT be called and merge commit MUST be reverted
        subprocess.run(
            ["git", "remote", "set-url", "forgejo", str(self.base / "nonexistent-remote.git")],
            cwd=self.stacks_repo,
            check=True,
        )

        def v3_agent(sb_ctx):
            df = sb_ctx.stack_sandbox_dir / "Dockerfile.web"
            df.write_text(df.read_text(encoding="utf-8") + "# marker-v3-unpushed\n", encoding="utf-8")
            return {"title": "V3", "rationale": "V3", "commit_message": "chore(study-hub): v3 marker"}

        j3 = db.create_job(job_type="auto_system_improve", target="study-hub", title="V3", prompt="x")
        p3 = mgr.execute_sandbox_job(job=j3, provider=_MockProvider(v3_agent), on_log=lambda _m: None)
        res3 = mgr.approve_proposal(p3["id"])
        self.assertEqual(res3["status"], "rolled_back")
        self.assertIn("push_failed_before_deploy", res3["deploy_status"])
        self.assertEqual(len(dep.calls), 1)  # Still 1: deploy was NOT invoked!
        self.assertNotIn(
            "# marker-v3-unpushed",
            (self.stacks_repo / "stacks/study-hub/Dockerfile.web").read_text(encoding="utf-8"),
        )

    def test_evolver_worker_revives_paused_quota_recovers_orphans_and_drops_sandbox_window(self) -> None:
        from evolver.worker import EvolverWorker

        db = self.EvolverDatabase(self.base / "data3" / "evolver.db")
        j = db.create_job(job_type="auto_system_improve", target="study-hub", title="Paused", prompt="x")
        db.update_job(
            j["id"],
            status="paused_quota",
            error_message="429 quota",
            quota_snapshot={"paused_at": "2026-12-14T10:00:00Z", "gemini_5h_reset": "2026-12-14T15:00:00Z"},
        )
        revived = db.revive_paused_quota_jobs(
            current_usage={"gemini_5h_reset": "2026-12-14T20:00:00Z", "gemini_5h_pct": 100},
            now_utc=datetime(2026, 12, 14, 15, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(revived, [j["id"]])
        self.assertEqual(db.get_job(j["id"])["status"], "queued")

        # Orphan recovery: requeues twice then marks failed.
        self.assertTrue(db.claim_job(j["id"]))
        self.assertEqual(db.recover_orphaned_running_jobs(max_recoveries=2)["requeued"], [j["id"]])
        self.assertTrue(db.claim_job(j["id"]))
        self.assertEqual(db.recover_orphaned_running_jobs(max_recoveries=2)["requeued"], [j["id"]])
        self.assertTrue(db.claim_job(j["id"]))
        self.assertEqual(db.recover_orphaned_running_jobs(max_recoveries=2)["failed"], [j["id"]])
        self.assertEqual(db.get_job(j["id"])["status"], "failed")

        mgr = self.SandboxManager(
            db=db,
            vault_dir=None,
            stacks_src_dir=self.stacks_repo,
            work_dir=self.base / "work3",
            stacks_repo_dir=None,
            allowed_stacks={"study-hub"},
            deployer=None,
        )
        worker = EvolverWorker(db=db, sandbox=mgr, quota_client=None)
        # No sandbox_window check: daytime 10:00 is allowed whenever agy-quota-evolver grants can_drain.
        self.assertTrue(worker._can_spawn_autonomous(now=datetime(2026, 12, 14, 10, 0)))

    @unittest.skipIf(TestClient is None, "FastAPI TestClient not installed")
    def test_evolver_web_http_api_and_quota_settings_sync(self) -> None:
        class _FakeQuotaClient:
            enabled = True

            def __init__(self) -> None:
                self.saved: dict[str, str] = {
                    "agy_night_window": "22:00-07:00",
                    "agy_pool_mode": "auto",
                    "agy_gemini_model": "gemini-pro-orchestrator-neon",
                    "agy_claude_model": "claude-sonnet-5-5-high",
                }
                self.last_update: dict[str, Any] = {}

            def get_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
                return {
                    "agy": {"usage": {}},
                    "settings": dict(self.saved),
                    "schedule": {"can_drain": False, "reason": "daytime_5h_protected", "pools": {}},
                    "active_lease": None,
                }

            def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
                self.last_update = dict(updates)
                self.saved.update({k: str(v) for k, v in updates.items()})
                return {"settings": dict(self.saved)}

        ctx = self.create_context(
            data_dir=self.base / "wdata",
            work_dir=self.base / "wwork",
            vault_dir=self.base / "missing-vault",
            stacks_src_dir=self.stacks_repo,
            stacks_repo_dir=self.stacks_repo,
            allowed_stacks={"study-hub"},
            quota_url="",
            deployer_url="",
            deployer_token="",
        )
        fake_qc = _FakeQuotaClient()
        ctx.quota_client = fake_qc  # type: ignore[assignment]
        app = self.create_app(ctx)
        client = TestClient(app)

        self.assertEqual(client.get("/api/health").status_code, 200)
        self.assertEqual(client.get("/").status_code, 200)
        r_trig = client.post(
            "/api/proposals/trigger",
            json={"target": "study-hub", "schedule_mode": "immediate", "hint": "Optimize Dockerfile"},
        )
        self.assertEqual(r_trig.status_code, 201)
        self.assertEqual(r_trig.json()["target"], "study-hub")

        r_sum = client.get("/api/proposals/summary")
        self.assertEqual(r_sum.status_code, 200)
        self.assertEqual(r_sum.json()["pending"], 0)

        # Updating agy_* settings forwards to agy-quota-evolver without colliding with direct API gemini_model.
        r_set = client.post(
            "/api/settings",
            json={
                "agy_gemini_model": "gemini-helium-high",
                "agy_claude_day_protect_5h": False,
                "gemini_model": "gemini-2.5-pro",
            },
        )
        self.assertEqual(r_set.status_code, 200)
        self.assertEqual(fake_qc.last_update["agy_gemini_model"], "gemini-helium-high")
        self.assertEqual(fake_qc.last_update["agy_claude_day_protect_5h"], "0")
        self.assertNotIn("gemini_model", fake_qc.last_update)
        merged = client.get("/api/settings").json()["settings"]
        self.assertEqual(merged["agy_gemini_model"], "gemini-helium-high")
        self.assertEqual(merged["gemini_model"], "gemini-2.5-pro")


if __name__ == "__main__":
    unittest.main()
