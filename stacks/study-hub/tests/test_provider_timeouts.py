"""Tests for AgyCliProvider timeouts, stdin isolation, process-group cleanup, and calc timeouts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

STACK_DIR = Path(__file__).resolve().parents[1]
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))

from app.main import create_context  # noqa: E402
from app.providers import (  # noqa: E402
    DEFAULT_AGY_IDLE_TIMEOUT_SEC,
    DEFAULT_AGY_PASS_TIMEOUT_SEC,
    AgyCliProvider,
    ProviderContext,
    ProviderError,
    QuotaOrAuthError,
    _JsonApiProviderBase,
    _env_positive_float,
)
from app.worker import StudyWorker  # noqa: E402


def _resolve_validator_src() -> Path:
    candidates = [
        Path(os.environ.get("STUDY_VAULT_DIR", "/vault")) / "scripts" / "validate_notes.py",
        STACK_DIR.parent / "vault" / "scripts" / "validate_notes.py",
        Path("/vault/scripts/validate_notes.py"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"Could not locate validate_notes.py in {candidates}")


VALIDATOR_SRC = _resolve_validator_src()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            # Treat un-reaped zombie processes (state 'Z') as terminated.
            stat_text = stat_path.read_text(encoding="utf-8", errors="ignore")
            after_comm = stat_text.rsplit(")", 1)[-1].lstrip()
            if after_comm.startswith("Z"):
                return False
        except OSError:
            pass
    return True


def _wait_until_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _write_fake_agy(directory: Path, body: str) -> Path:
    script = directory / "fake_agy.py"
    script.write_text("#!" + sys.executable + "\n" + textwrap.dedent(body), encoding="utf-8")
    script.chmod(0o755)
    return script


def _init_minimal_vault(root: Path) -> None:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(VALIDATOR_SRC, root / "scripts" / "validate_notes.py")
    (root / "02_Koncepty").mkdir(parents=True, exist_ok=True)
    (root / "03_MOC").mkdir(parents=True, exist_ok=True)
    (root / "03_MOC" / "MOC - POVa.md").write_text(
        "---\ntyp: moc\npredmet: [POVa]\ntags: [moc]\n---\n\n# MOC - POVa\n- [[RANSAC]]\n",
        encoding="utf-8",
    )
    (root / "02_Koncepty" / "RANSAC.md").write_text(
        "---\ntyp: koncept\npredmet: [POVa]\nstatus: prostudovano\ntags: [koncept]\n"
        "posledni_revize: 2026-12-01\n---\n\n# RANSAC\n\nRobustni odhad.\n",
        encoding="utf-8",
    )


class ProviderTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_idle_timeout_terminates_silent_subprocess(self) -> None:
        pid_file = self.base / "idle.pid"
        fake_agy = _write_fake_agy(
            self.base,
            f"""
            import json, os, time
            from pathlib import Path
            Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
            print(json.dumps({{"event": "init", "init": {{"cwd": ".", "permission_mode": "bypass"}}}}), flush=True)
            time.sleep(30)
            """,
        )
        provider = AgyCliProvider(
            model="gemini-helium-high",
            pass_timeout_sec=10.0,
            idle_timeout_sec=0.35,
            terminate_grace_sec=0.2,
        )
        logs: list[str] = []
        started = time.monotonic()
        with self.assertRaises(ProviderError) as err_ctx:
            provider._exec_agy(str(fake_agy), "prompt", self.base, "gemini-helium-high", logs.append)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 5.0)
        self.assertIn("idle", str(err_ctx.exception).lower())
        self.assertTrue(any("[agy:timeout]" in line for line in logs))
        pid = int(pid_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until_dead(pid), f"Process {pid} should be dead after idle timeout")

    def test_pass_timeout_terminates_chatty_subprocess(self) -> None:
        pid_file = self.base / "chatty.pid"
        fake_agy = _write_fake_agy(
            self.base,
            f"""
            import json, os, time
            from pathlib import Path
            Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
            i = 0
            while True:
                evt = {{
                    "event": "step_update",
                    "step_update": {{
                        "step_index": i,
                        "step_type": "agent_response",
                        "state": "ACTIVE",
                        "text_delta": "tick",
                    }},
                }}
                print(json.dumps(evt), flush=True)
                i += 1
                time.sleep(0.05)
            """,
        )
        provider = AgyCliProvider(
            model="gemini-helium-high",
            pass_timeout_sec=0.45,
            idle_timeout_sec=5.0,
            terminate_grace_sec=0.2,
        )
        logs: list[str] = []
        started = time.monotonic()
        with self.assertRaises(ProviderError) as err_ctx:
            provider._exec_agy(str(fake_agy), "prompt", self.base, "gemini-helium-high", logs.append)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 5.0)
        self.assertIn("pass limit", str(err_ctx.exception).lower())
        self.assertTrue(any("[agy:timeout]" in line for line in logs))
        pid = int(pid_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until_dead(pid), f"Chatty process {pid} should be dead after pass timeout")

    @unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups required")
    def test_process_group_cleanup_kills_sigterm_ignoring_parent_and_grandchild(self) -> None:
        parent_pid_file = self.base / "parent.pid"
        child_pid_file = self.base / "child.pid"
        fake_agy = _write_fake_agy(
            self.base,
            f"""
            import json, os, signal, subprocess, sys, time
            from pathlib import Path
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            Path({str(parent_pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
            child = subprocess.Popen(
                [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
                stdout=sys.stdout,
                stderr=sys.stderr,
            )
            Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
            print(json.dumps({{"event": "init", "init": {{"cwd": ".", "permission_mode": "bypass"}}}}), flush=True)
            time.sleep(60)
            """,
        )
        provider = AgyCliProvider(
            model="gemini-helium-high",
            pass_timeout_sec=10.0,
            idle_timeout_sec=0.4,
            terminate_grace_sec=0.25,
        )
        logs: list[str] = []
        with self.assertRaises(ProviderError):
            provider._exec_agy(str(fake_agy), "prompt", self.base, "gemini-helium-high", logs.append)

        parent_pid = int(parent_pid_file.read_text(encoding="utf-8"))
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until_dead(parent_pid), f"Parent {parent_pid} survived SIGKILL escalation")
        self.assertTrue(_wait_until_dead(child_pid), f"Grandchild {child_pid} survived process-group SIGKILL")

    def test_timeout_when_process_hangs_after_closing_stdout(self) -> None:
        pid_file = self.base / "post_eof.pid"
        fake_agy = _write_fake_agy(
            self.base,
            f"""
            import json, os, time
            from pathlib import Path
            Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
            print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "done"}}}}), flush=True)
            os.close(1)
            os.close(2)
            time.sleep(30)
            """,
        )
        provider = AgyCliProvider(
            model="gemini-helium-high",
            pass_timeout_sec=0.45,
            idle_timeout_sec=5.0,
            terminate_grace_sec=0.2,
        )
        logs: list[str] = []
        with self.assertRaises(ProviderError) as err_ctx:
            provider._exec_agy(str(fake_agy), "prompt", self.base, "gemini-helium-high", logs.append)

        self.assertIn("did not exit after stdout closed", str(err_ctx.exception).lower())
        self.assertTrue(any("[agy:timeout]" in line for line in logs))
        pid = int(pid_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until_dead(pid), f"Post-EOF hung process {pid} should be dead")

    def test_timeout_after_auth_output_raises_quota_or_auth_error_and_stdin_is_devnull(self) -> None:
        fake_auth_agy = _write_fake_agy(
            self.base,
            """
            import time
            print("Authentication required: please log in", flush=True)
            time.sleep(30)
            """,
        )
        provider = AgyCliProvider(
            model="gemini-helium-high",
            pass_timeout_sec=10.0,
            idle_timeout_sec=0.35,
            terminate_grace_sec=0.2,
        )
        logs: list[str] = []
        with self.assertRaises(QuotaOrAuthError) as err_ctx:
            provider._exec_agy(str(fake_auth_agy), "prompt", self.base, "gemini-helium-high", logs.append)
        self.assertIn("authentication required", str(err_ctx.exception).lower())

        stdin_agy = self.base / "stdin_check.py"
        stdin_agy.write_text(
            "#" + "!" + sys.executable + "\n"
            + textwrap.dedent(
                """
                import json, sys
                data = sys.stdin.read()
                assert data == "", f"expected empty stdin from DEVNULL, got {data!r}"
                print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "eof_ok"}}), flush=True)
                """
            ),
            encoding="utf-8",
        )
        stdin_agy.chmod(0o755)
        out = provider._exec_agy(str(stdin_agy), "prompt", self.base, "gemini-helium-high", [].append)
        self.assertEqual(out, "eof_ok")

    def test_on_log_exception_terminates_running_subprocess(self) -> None:
        pid_file = self.base / "on_log.pid"
        fake_agy = _write_fake_agy(
            self.base,
            f"""
            import json, os, time
            from pathlib import Path
            Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
            print(json.dumps({{"event": "init", "init": {{"cwd": ".", "permission_mode": "bypass"}}}}), flush=True)
            time.sleep(30)
            """,
        )
        provider = AgyCliProvider(
            model="gemini-helium-high",
            pass_timeout_sec=10.0,
            idle_timeout_sec=10.0,
            terminate_grace_sec=0.2,
        )

        def boom_log(_line: str) -> None:
            raise RuntimeError("log sink failed")

        with self.assertRaises(RuntimeError) as err_ctx:
            provider._exec_agy(str(fake_agy), "prompt", self.base, "gemini-helium-high", boom_log)

        self.assertIn("log sink failed", str(err_ctx.exception))
        pid = int(pid_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until_dead(pid), f"Process {pid} should be terminated when on_log raises")

    def test_env_var_timeout_parsing_and_invalid_fallbacks(self) -> None:
        for bad in ("", "   ", "abc", "0", "-1", "-0.5", "nan", "inf", "-inf"):
            with mock.patch.dict(
                os.environ,
                {
                    "STUDY_HUB_AGY_PASS_TIMEOUT_SEC": bad,
                    "STUDY_HUB_AGY_IDLE_TIMEOUT_SEC": bad,
                },
                clear=False,
            ):
                self.assertEqual(
                    _env_positive_float("STUDY_HUB_AGY_PASS_TIMEOUT_SEC", DEFAULT_AGY_PASS_TIMEOUT_SEC),
                    DEFAULT_AGY_PASS_TIMEOUT_SEC,
                )
                p = AgyCliProvider()
                self.assertEqual(p.pass_timeout_sec, DEFAULT_AGY_PASS_TIMEOUT_SEC)
                self.assertEqual(p.idle_timeout_sec, DEFAULT_AGY_IDLE_TIMEOUT_SEC)

        with mock.patch.dict(
            os.environ,
            {
                "STUDY_HUB_AGY_PASS_TIMEOUT_SEC": "42.5",
                "STUDY_HUB_AGY_IDLE_TIMEOUT_SEC": "12",
            },
            clear=False,
        ):
            p = AgyCliProvider()
            self.assertEqual(p.pass_timeout_sec, 42.5)
            self.assertEqual(p.idle_timeout_sec, 12.0)

        p_override = AgyCliProvider(pass_timeout_sec=7.0, idle_timeout_sec=0.0)
        self.assertEqual(p_override.pass_timeout_sec, 7.0)
        self.assertEqual(p_override.idle_timeout_sec, DEFAULT_AGY_IDLE_TIMEOUT_SEC)

    def test_worker_releases_lease_and_cleans_worktree_on_agy_timeout(self) -> None:
        vault_dir = self.base / "vault"
        data_dir = self.base / "data"
        work_dir = self.base / "work"
        _init_minimal_vault(vault_dir)

        ctx = create_context(
            vault_dir=vault_dir,
            data_dir=data_dir,
            work_dir=work_dir,
            quota_url="",
            evolver_internal_url="",
        )
        fake_agy = _write_fake_agy(
            self.base,
            """
            import json, time
            print(json.dumps({"event": "init", "init": {"cwd": ".", "permission_mode": "bypass"}}), flush=True)
            time.sleep(30)
            """,
        )

        class _RecordingQuotaClient:
            enabled = True

            def __init__(self) -> None:
                self.acquired: list[dict[str, object]] = []
                self.released: list[str] = []
                self.invalidated = 0

            def get_status(self, *, force_refresh: bool = False) -> dict:
                return {
                    "usage": {},
                    "settings": {},
                    "schedule": {
                        "can_drain": False,
                        "recommended_immediate_pool": "gemini",
                        "recommended_immediate_model": "gemini-helium-high",
                        "pools": {},
                    },
                    "active_lease": None,
                }

            def acquire_lease(self, *, tier: int, job_ref: str = "", ttl_sec: int = 900, require_drain=None) -> dict:
                self.acquired.append({"tier": tier, "job_ref": job_ref, "ttl_sec": ttl_sec})
                return {
                    "granted": True,
                    "lease": {"lease_id": "lease-timeout-1"},
                    "recommended_pool": "gemini",
                    "recommended_model": "gemini-helium-high",
                }

            def heartbeat(self, lease_id: str, *, ttl_sec: int = 900) -> bool:
                return True

            def release_lease(self, lease_id: str, *, invalidate_cache: bool = True) -> bool:
                self.released.append(lease_id)
                return True

            def invalidate_cache(self) -> None:
                self.invalidated += 1

        qc = _RecordingQuotaClient()
        provider = AgyCliProvider(
            model="gemini-helium-high",
            preferred_pool="gemini",
            pass_timeout_sec=10.0,
            idle_timeout_sec=0.35,
            terminate_grace_sec=0.2,
        )
        worker = StudyWorker(
            db=ctx.db,
            vault=ctx.vault,
            quota_client=qc,  # type: ignore[arg-type]
            providers_override={"agy": provider},
        )
        job = ctx.db.create_job(
            job_type="qa_calc",
            subject="POVa",
            title="Timeout integration",
            prompt="Run check",
            provider="agy",
            schedule_mode="immediate",
        )
        with mock.patch("app.providers.shutil.which", return_value=str(fake_agy)):
            processed = worker.process_once()

        self.assertEqual(processed, 1)
        finished = ctx.db.get_job(job["id"])
        assert finished is not None
        self.assertEqual(finished["status"], "failed")
        self.assertIn("[agy:timeout]", finished["logs"])
        self.assertIn("timed out", finished["error_message"].lower())
        self.assertEqual(len(qc.acquired), 1)
        self.assertEqual(qc.released, ["lease-timeout-1"])
        self.assertEqual(list((work_dir / "worktrees").iterdir()), [])
        self.assertFalse((work_dir / "tmp" / f"job-{job['id']}").exists())

    def test_json_api_provider_handles_calc_script_timeout_gracefully(self) -> None:
        prompts_seen: list[str] = []

        class _StubJsonProvider(_JsonApiProviderBase):
            name = "stub-api"

            def _call_model(self, system_prompt: str, user_prompt: str, image_paths: list[Path]) -> str:
                prompts_seen.append(user_prompt)
                if len(prompts_seen) == 1:
                    return json.dumps(
                        {
                            "summary": "pass1",
                            "auditor_notes": "n1",
                            "files": [],
                            "calc_scripts": [
                                {"path": "99_Prilohy/POVa_Calc/slow.py", "content": "print('slow')\n"}
                            ],
                        }
                    )
                return json.dumps(
                    {
                        "summary": "pass2",
                        "auditor_notes": "saw timeout",
                        "files": [],
                        "calc_scripts": [],
                    }
                )

        wt_dir = self.base / "wt"
        wt_dir.mkdir(parents=True, exist_ok=True)
        ctx = ProviderContext(
            job={"job_type": "qa_calc", "subject": "POVa", "title": "Slow calc", "prompt": "Check"},
            wt_path=wt_dir,
        )
        logs: list[str] = []
        with mock.patch(
            "app.providers.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["python", "slow.py"], timeout=30),
        ) as mock_run:
            res = _StubJsonProvider().run(ctx, logs.append)

        self.assertEqual(res.summary, "pass2")
        self.assertEqual(len(prompts_seen), 2)
        self.assertIn("TIMEOUT after 30s", prompts_seen[1])
        self.assertTrue(any("TIMEOUT after 30s" in line for line in logs))
        self.assertEqual(mock_run.call_args.args[0][0], sys.executable)


if __name__ == "__main__":
    unittest.main()
