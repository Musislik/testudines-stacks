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

    def test_two_horizon_reserves_and_morning_5h_anchor(self) -> None:
        compute_rem = self.quota_mod.compute_remaining_5h_windows
        eval_sched = self.quota_mod.evaluate_agy_schedule

        self.assertAlmostEqual(
            compute_rem(hours_to_weekly_reset=10.0, is_5h_active=False, hours_to_5h_reset=0.0, five_hour_pct=100),
            2.0,
            places=2,
        )

        # Quiet phase before 09:00 anchor (01:00 -> 8h to anchor -> waits to align 04:00 launch)
        settings = dict(self.leases_mod.DEFAULT_QUOTA_SETTINGS)
        idle_usage = {
            "gemini_weekly_pct": 85,
            "gemini_weekly_reset": "2026-12-18T12:00:00Z",
            "gemini_5h_pct": 100,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 85,
            "claude_weekly_reset": "2026-12-18T12:00:00Z",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        d_wait = eval_sched(idle_usage, settings, now=datetime(2026, 12, 14, 1, 0))
        self.assertFalse(d_wait.can_drain)
        self.assertIn("waiting_for_5h_anchor", d_wait.reason)

        # Anchor launch at 04:00 (5h before 09:00) -> allowed with 30% reserve floor
        d_launch = eval_sched(idle_usage, settings, now=datetime(2026, 12, 14, 4, 0))
        self.assertTrue(d_launch.can_drain)
        self.assertTrue(d_launch.is_anchor_trigger)
        self.assertEqual(d_launch.pools["gemini"].min_5h_floor_pct, 30)

        # Weekly pre-reset sprint overrides daytime active protection
        sprint_usage = {
            **idle_usage,
            "gemini_weekly_pct": 25,
            "gemini_weekly_reset": "2026-12-14T13:30:00Z",  # 1.5h from 13:00 CET (12:00Z)
        }
        d_sprint = eval_sched(sprint_usage, settings, now=datetime(2026, 12, 14, 13, 0))
        self.assertTrue(d_sprint.can_drain)
        self.assertEqual(d_sprint.reason, "weekly_pre_reset_sprint")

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
        self.assertEqual(calls["count"], 1)

        # Second consumer contends while lease is held -> must fast-reject using cached usage (no extra CLI call)
        second = ctx.try_acquire_lease(consumer="evolver-worker", tier=3, ttl_sec=600)
        self.assertFalse(second["granted"])
        self.assertIn("lease_held_by_study-worker", second["reason"])
        self.assertEqual(calls["count"], 1)

    @unittest.skipIf(TestClient is None, "FastAPI TestClient not installed")
    def test_agy_quota_http_api_blocks_drain_in_daytime_and_allows_off_hours(self) -> None:
        now_box = {"dt": datetime(2026, 12, 14, 14, 0)}  # 14:00 daytime active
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
        ctx = self.main_mod.create_context(
            data_dir=self.base / "qdata",
            work_dir=self.base / "qwork",
            home_dir=self.base / "qhome",
            usage_fetcher=lambda: dict(usage_sample),
            now_provider=lambda: now_box["dt"],
        )
        app = self.main_mod.create_app(ctx)
        client = TestClient(app)

        self.assertEqual(client.get("/api/health").status_code, 200)

        # Tier 3 drain denied during daytime active hours
        r_deny = client.post("/api/lease/acquire", json={"consumer": "evolver-worker", "tier": 3, "ttl_sec": 300})
        self.assertEqual(r_deny.status_code, 200)
        self.assertFalse(r_deny.json()["granted"])
        self.assertIn("drain_blocked", r_deny.json()["reason"])

        # Tier 0 immediate allowed during daytime
        r_imm = client.post("/api/lease/acquire", json={"consumer": "study-worker", "tier": 0, "ttl_sec": 300})
        self.assertTrue(r_imm.json()["granted"])
        lid = r_imm.json()["lease"]["lease_id"]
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

    def test_evolver_worker_revives_paused_quota_and_uses_quota_anchor_setting(self) -> None:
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

        mgr = self.SandboxManager(
            db=db,
            vault_dir=None,
            stacks_src_dir=self.stacks_repo,
            work_dir=self.base / "work3",
            stacks_repo_dir=None,
            allowed_stacks={"study-hub"},
            deployer=None,
        )
        # Clear queued job so _can_spawn_autonomous can evaluate anchor setting
        db.update_job(j["id"], status="failed")
        worker = EvolverWorker(db=db, sandbox=mgr, quota_client=None)
        # Daytime 10:00 outside sandbox_window 19:00-06:00, but anchor trigger + agy-quota setting == sandbox -> True
        can_spawn = worker._can_spawn_autonomous(
            now=datetime(2026, 12, 14, 10, 0),
            schedule={"is_anchor_trigger": True, "reason": "morning_5h_anchor"},
            quota_settings={"agy_5h_anchor_idle_action": "sandbox"},
        )
        self.assertTrue(can_spawn)

    @unittest.skipIf(TestClient is None, "FastAPI TestClient not installed")
    def test_evolver_web_http_api(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
