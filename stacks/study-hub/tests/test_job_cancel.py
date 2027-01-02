"""Tests for cancelling not-yet-running Study Hub jobs (DB, worker, HTTP API, UI)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

STACK_DIR = Path(__file__).resolve().parents[1]
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))

try:
    from fastapi.testclient import TestClient  # type: ignore
except ImportError:  # pragma: no cover
    TestClient = None  # type: ignore

from app.db import CANCEL_MARKER, MANUAL_RETRY_MARKER, StudyDatabase  # noqa: E402
from app.main import create_app, create_context  # noqa: E402
from app.quota_client import QuotaClient  # noqa: E402
from app.worker import StudyWorker  # noqa: E402


class _StubVault:
    def __init__(self, work_dir: Path) -> None:
        self.work_dir = work_dir


class DbCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StudyDatabase(Path(self._tmp.name) / "study_hub.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _job(self, status: str = "queued") -> int:
        job = self.db.create_job(job_type="ingest_pdf", subject="PSO", title="t", prompt="p", status=status)
        return int(job["id"])

    def test_queued_and_paused_jobs_can_be_cancelled(self) -> None:
        for status in ("queued", "paused_quota"):
            jid = self._job(status)
            self.assertTrue(self.db.cancel_job(jid))
            job = self.db.get_job(jid)
            assert job is not None
            self.assertEqual(job["status"], "cancelled")
            self.assertIn(CANCEL_MARKER, job["logs"])
            self.assertEqual(job["error_message"], "")

    def test_other_statuses_are_not_cancellable(self) -> None:
        for status in ("running", "completed", "failed", "cancelled"):
            jid = self._job(status)
            self.assertFalse(self.db.cancel_job(jid))
            job = self.db.get_job(jid)
            assert job is not None
            self.assertEqual(job["status"], status)
            self.assertNotIn(CANCEL_MARKER, job["logs"])

    def test_unknown_job_returns_false(self) -> None:
        self.assertFalse(self.db.cancel_job(9999))

    def test_cancelled_job_cannot_be_claimed_or_listed_as_queued(self) -> None:
        jid = self._job("queued")
        self.assertTrue(self.db.cancel_job(jid))
        self.assertFalse(self.db.claim_job(jid))
        self.assertEqual(self.db.list_queued_jobs(), [])
        self.assertEqual(self.db.list_active_jobs(), [])

    def test_claimed_job_cannot_be_cancelled(self) -> None:
        jid = self._job("queued")
        self.assertTrue(self.db.claim_job(jid))
        self.assertFalse(self.db.cancel_job(jid))
        job = self.db.get_job(jid)
        assert job is not None
        self.assertEqual(job["status"], "running")

    def test_cancelled_job_is_not_revived_or_promoted(self) -> None:
        jid = self._job("queued")
        self.db.cancel_job(jid)
        usage = {"gemini_5h_pct": 100, "gemini_weekly_pct": 100, "claude_5h_pct": 100, "claude_weekly_pct": 100}
        self.assertEqual(self.db.revive_paused_quota_jobs(current_usage=usage), 0)
        self.assertEqual(self.db.promote_drain_jobs(), 0)
        self.assertEqual(self.db.recover_orphaned_running_jobs(), {"requeued": [], "failed": []})
        job = self.db.get_job(jid)
        assert job is not None
        self.assertEqual(job["status"], "cancelled")

    def test_cancelled_job_can_be_retried(self) -> None:
        jid = self._job("queued")
        self.db.cancel_job(jid)
        job = self.db.retry_job(jid)
        assert job is not None
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["schedule_mode"], "immediate")
        self.assertIn(MANUAL_RETRY_MARKER, job["logs"])

    def test_retry_still_rejects_running_and_completed(self) -> None:
        for status in ("running", "completed", "queued"):
            jid = self._job(status)
            job = self.db.retry_job(jid)
            assert job is not None
            self.assertEqual(job["status"], status)
            self.assertNotIn(MANUAL_RETRY_MARKER, job["logs"])


class _CountingProvider:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, ctx: Any, log: Any) -> Any:  # pragma: no cover - must never be called
        self.calls += 1
        raise AssertionError("cancelled job must not execute")


class WorkerSkipsCancelledJobsTests(unittest.TestCase):
    def test_process_once_skips_job_cancelled_after_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = StudyDatabase(base / "study_hub.db")
            provider = _CountingProvider()
            worker = StudyWorker(
                db=db,
                vault=_StubVault(base / "work"),  # type: ignore[arg-type]
                quota_client=QuotaClient(base_url="", consumer="test"),
                providers_override={"agy": provider},
                status_fetcher=lambda: {"usage": {}, "schedule": {"can_drain": False}, "settings": {}},
            )
            job = db.create_job(job_type="ingest_pdf", subject="PSO", title="t", prompt="p")
            real_list = db.list_queued_jobs
            snapshot = real_list()
            self.assertEqual([j["id"] for j in snapshot], [job["id"]])
            # Cancellation lands after the worker took its queue snapshot.
            db.list_queued_jobs = lambda: (db.cancel_job(job["id"]), snapshot)[1]  # type: ignore[method-assign]

            processed = worker.process_once()

            self.assertEqual(processed, 0)
            self.assertEqual(provider.calls, 0)
            fresh = db.get_job(job["id"])
            assert fresh is not None
            self.assertEqual(fresh["status"], "cancelled")


@unittest.skipIf(TestClient is None, "FastAPI TestClient not installed in offline sandbox")
class JobCancelHttpTests(unittest.TestCase):
    def test_cancel_endpoint_and_dashboard_button(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ctx = create_context(
                vault_dir=base / "vault",
                data_dir=base / "data",
                work_dir=base / "work",
                quota_url="",
                evolver_internal_url="",
            )
            client = TestClient(create_app(ctx))
            queued = ctx.db.create_job(job_type="ingest_pdf", subject="PSO", title="Q", prompt="p")
            done = ctx.db.create_job(job_type="ingest_pdf", subject="PSO", title="D", prompt="p", status="completed")

            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'id="cancel-btn-{queued["id"]}"', page.text)
            self.assertNotIn(f'id="cancel-btn-{done["id"]}"', page.text)

            res = client.post(f"/api/jobs/{queued['id']}/cancel")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["status"], "cancelled")

            again = client.post(f"/api/jobs/{queued['id']}/cancel")
            self.assertEqual(again.status_code, 409)
            self.assertIn("cancelled", again.json()["detail"])

            self.assertEqual(client.post(f"/api/jobs/{done['id']}/cancel").status_code, 409)
            self.assertEqual(client.post("/api/jobs/9999/cancel").status_code, 404)

            page2 = client.get("/")
            self.assertNotIn(f'id="cancel-btn-{queued["id"]}"', page2.text)
            self.assertIn("status-cancelled", page2.text)

            retried = client.post(f"/api/jobs/{queued['id']}/retry")
            self.assertEqual(retried.status_code, 200)
            self.assertEqual(retried.json()["status"], "queued")


if __name__ == "__main__":
    unittest.main()
