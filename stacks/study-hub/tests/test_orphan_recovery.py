"""Tests for recovery of jobs orphaned in `running` state by a worker restart."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

STACK_DIR = Path(__file__).resolve().parents[1]
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))

from app.db import RECOVERY_REQUEUE_MARKER, StudyDatabase  # noqa: E402
from app.quota_client import QuotaClient  # noqa: E402
from app.worker import StudyWorker  # noqa: E402


class _StubVault:
    """Minimal vault stand-in; recovery never touches the vault."""

    work_dir = Path("/nonexistent")


class OrphanRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StudyDatabase(Path(self._tmp.name) / "study_hub.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _job(self, status: str, job_type: str = "ingest_pdf") -> int:
        job = self.db.create_job(
            job_type=job_type,
            subject="PSO",
            title="t",
            prompt="p",
            status=status,
        )
        return int(job["id"])

    def test_running_job_is_requeued_with_log_marker(self) -> None:
        jid = self._job("running")
        res = self.db.recover_orphaned_running_jobs()
        self.assertEqual(res, {"requeued": [jid], "failed": []})
        job = self.db.get_job(jid)
        assert job is not None
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["error_message"], "")
        self.assertIn(RECOVERY_REQUEUE_MARKER, job["logs"])
        self.assertIn("attempt 1/2", job["logs"])
        self.assertEqual([j["id"] for j in self.db.list_queued_jobs()], [jid])

    def test_other_statuses_are_untouched(self) -> None:
        ids = {s: self._job(s) for s in ("queued", "completed", "failed", "paused_quota")}
        res = self.db.recover_orphaned_running_jobs()
        self.assertEqual(res, {"requeued": [], "failed": []})
        for status, jid in ids.items():
            job = self.db.get_job(jid)
            assert job is not None
            self.assertEqual(job["status"], status)
            self.assertEqual(job["logs"], "")

    def test_chat_distill_jobs_are_skipped(self) -> None:
        jid = self._job("running", job_type="chat_distill")
        res = self.db.recover_orphaned_running_jobs()
        self.assertEqual(res, {"requeued": [], "failed": []})
        job = self.db.get_job(jid)
        assert job is not None
        self.assertEqual(job["status"], "running")

    def test_crash_looping_job_is_failed_after_max_recoveries(self) -> None:
        jid = self._job("running")
        for expected_attempt in (1, 2):
            res = self.db.recover_orphaned_running_jobs(max_recoveries=2)
            self.assertEqual(res["requeued"], [jid])
            job = self.db.get_job(jid)
            assert job is not None
            self.assertIn(f"attempt {expected_attempt}/2", job["logs"])
            self.assertTrue(self.db.claim_job(jid))  # simulate the next crashed run

        res = self.db.recover_orphaned_running_jobs(max_recoveries=2)
        self.assertEqual(res, {"requeued": [], "failed": [jid]})
        job = self.db.get_job(jid)
        assert job is not None
        self.assertEqual(job["status"], "failed")
        self.assertIn("giving up", job["error_message"])
        self.assertEqual(job["logs"].count(RECOVERY_REQUEUE_MARKER), 2)
        self.assertIn("[recovery] failed:", job["logs"])

    def test_zero_max_recoveries_fails_immediately_and_manual_retry_works(self) -> None:
        jid = self._job("running")
        res = self.db.recover_orphaned_running_jobs(max_recoveries=0)
        self.assertEqual(res["failed"], [jid])
        retried = self.db.retry_job(jid)
        assert retried is not None
        self.assertEqual(retried["status"], "queued")

    def test_empty_database_is_a_noop(self) -> None:
        self.assertEqual(self.db.recover_orphaned_running_jobs(), {"requeued": [], "failed": []})

    def test_worker_recovers_on_startup_before_polling(self) -> None:
        jid = self._job("running")
        worker = StudyWorker(db=self.db, vault=_StubVault(), quota_client=QuotaClient(base_url=""))  # type: ignore[arg-type]
        seen: list[str] = []

        def fake_process_once(now=None) -> int:
            job = self.db.get_job(jid)
            assert job is not None
            seen.append(job["status"])
            worker.stop()
            return 0

        worker.process_once = fake_process_once  # type: ignore[method-assign]

        async def _run() -> None:
            await asyncio.wait_for(worker.run_forever(poll_seconds=0.05), timeout=10)

        asyncio.run(_run())
        self.assertEqual(seen, ["queued"])

    def test_worker_startup_survives_recovery_errors(self) -> None:
        worker = StudyWorker(db=self.db, vault=_StubVault(), quota_client=QuotaClient(base_url=""))  # type: ignore[arg-type]
        calls: list[int] = []

        def boom():
            raise RuntimeError("db locked")

        def fake_process_once(now=None) -> int:
            calls.append(1)
            worker.stop()
            return 0

        worker.recover_orphaned_jobs = boom  # type: ignore[method-assign]
        worker.process_once = fake_process_once  # type: ignore[method-assign]
        asyncio.run(asyncio.wait_for(worker.run_forever(poll_seconds=0.05), timeout=10))
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
