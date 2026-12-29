"""Tests for diff approval conflict detection, atomic batch protection, and clean agent rebase."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

STACK_DIR = Path(__file__).resolve().parents[1]
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))

from app.main import create_context  # noqa: E402
from app.providers import ProviderContext, ProviderResult  # noqa: E402
from app.quota_client import QuotaClient  # noqa: E402
from app.vault import DiffConflictError, compute_unified_diff  # noqa: E402
from app.worker import StudyWorker  # noqa: E402

try:
    from fastapi.testclient import TestClient  # type: ignore
    from app.main import create_app  # noqa: E402
except ImportError:
    TestClient = None  # type: ignore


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


class _MockProvider:
    def __init__(self, handler):
        self.handler = handler

    def run(self, ctx: ProviderContext, on_log) -> ProviderResult:
        on_log("[mock] running")
        return self.handler(ctx)


def _init_vault(root: Path) -> None:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(VALIDATOR_SRC, root / "scripts" / "validate_notes.py")
    (root / "00_Inbox").mkdir(parents=True, exist_ok=True)
    (root / "02_Koncepty").mkdir(parents=True, exist_ok=True)
    (root / "03_MOC").mkdir(parents=True, exist_ok=True)
    (root / "05_Priklady").mkdir(parents=True, exist_ok=True)

    (root / "03_MOC" / "MOC - POVa.md").write_text(
        "---\ntyp: moc\npredmet: [POVa]\ntags: [moc]\n---\n\n"
        "# MOC - POVa\n- [[RANSAC]]\n- [[Homografie]]\n",
        encoding="utf-8",
    )
    (root / "02_Koncepty" / "RANSAC.md").write_text(
        "---\ntyp: koncept\npredmet: [POVa]\nstatus: prostudovano\ntags: [koncept]\nposledni_revize: 2026-12-01\n---\n\n"
        "# RANSAC\n\nRobustni odhad modelu.\n",
        encoding="utf-8",
    )
    (root / "02_Koncepty" / "Homografie.md").write_text(
        "---\ntyp: koncept\npredmet: [POVa]\nstatus: prostudovano\ntags: [koncept]\nposledni_revize: 2026-12-01\n---\n\n"
        "# Homografie\n\nProjektivni transformace roviny odhadovana pomoci [[RANSAC]].\n",
        encoding="utf-8",
    )


class DiffConflictTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.vault_dir = base / "vault"
        self.data_dir = base / "data"
        self.work_dir = base / "work"
        _init_vault(self.vault_dir)
        self.ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            quota_url="",
            evolver_internal_url="",
        )
        self.ctx.vault.ensure_git_ready()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stage_diff(self, rel: str, orig: str, prop: str, *, job_id: int | None = None) -> dict:
        return self.ctx.db.create_diff(
            job_id=job_id,
            file_path=rel,
            original_content=orig,
            proposed_content=prop,
            unified_diff=compute_unified_diff(rel, orig, prop),
        )

    def test_single_approve_blocks_silent_overwrite_after_external_edit(self) -> None:
        ransac = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        orig = ransac.read_text(encoding="utf-8")
        proposed = orig + "\n## Agent Addition\nNove poznamky od agenta.\n"
        diff = self._stage_diff("02_Koncepty/RANSAC.md", orig, proposed)

        # Simulate manual Obsidian / Syncthing edit after diff generation.
        manual_disk = orig + "\n## Manual Obsidian Edit\nDulezita rucni poznamka.\n"
        ransac.write_text(manual_disk, encoding="utf-8")

        info = self.ctx.vault.describe_diff_conflict(diff, include_current_content=True)
        self.assertTrue(info["has_conflict"])
        self.assertEqual(info["conflict_code"], "modified_externally")
        self.assertEqual(info["current_content"], manual_disk)

        with self.assertRaises(DiffConflictError) as ctx_err:
            self.ctx.vault.approve_diff(diff["id"])
        self.assertIn("02_Koncepty/RANSAC.md", str(ctx_err.exception))
        self.assertEqual(ransac.read_text(encoding="utf-8"), manual_disk)
        refreshed = self.ctx.db.get_diff(diff["id"])
        assert refreshed is not None
        self.assertEqual(refreshed["status"], "pending")

    def test_sequential_diffs_on_same_file_block_second_approve(self) -> None:
        ransac = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        orig = ransac.read_text(encoding="utf-8")
        d1 = self._stage_diff("02_Koncepty/RANSAC.md", orig, orig + "\n## Diff 1\nPrvni zmena.\n")
        d2 = self._stage_diff("02_Koncepty/RANSAC.md", orig, orig + "\n## Diff 2\nDruha zmena.\n")

        approved = self.ctx.vault.approve_diff(d1["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertIn("Prvni zmena.", ransac.read_text(encoding="utf-8"))

        # Approving d2 must not silently clobber d1.
        with self.assertRaises(DiffConflictError):
            self.ctx.vault.approve_diff(d2["id"])
        disk_text = ransac.read_text(encoding="utf-8")
        self.assertIn("Prvni zmena.", disk_text)
        self.assertNotIn("Druha zmena.", disk_text)

    def test_batch_approve_rejects_atomically_when_any_diff_conflicts(self) -> None:
        ransac = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        hom = self.vault_dir / "02_Koncepty" / "Homografie.md"
        ransac_orig = ransac.read_text(encoding="utf-8")
        hom_orig = hom.read_text(encoding="utf-8")

        d_clean = self._stage_diff("02_Koncepty/Homografie.md", hom_orig, hom_orig + "\n## Clean\nOK.\n")
        d_stale = self._stage_diff("02_Koncepty/RANSAC.md", ransac_orig, ransac_orig + "\n## Stale\nAgent.\n")

        ransac_manual = ransac_orig + "\n## Newer Manual\nZachovat.\n"
        ransac.write_text(ransac_manual, encoding="utf-8")

        with self.assertRaises(DiffConflictError) as ctx_err:
            self.ctx.vault.approve_diffs_batch([d_clean["id"], d_stale["id"]])
        self.assertEqual(len(ctx_err.exception.conflicts), 1)
        self.assertEqual(ctx_err.exception.conflicts[0]["diff_id"], d_stale["id"])

        # Neither file nor DB status was touched.
        self.assertEqual(hom.read_text(encoding="utf-8"), hom_orig)
        self.assertEqual(ransac.read_text(encoding="utf-8"), ransac_manual)
        self.assertEqual(self.ctx.db.get_diff(d_clean["id"])["status"], "pending")  # type: ignore[index]
        self.assertEqual(self.ctx.db.get_diff(d_stale["id"])["status"], "pending")  # type: ignore[index]

    def test_inbox_deletion_conflict_and_already_removed_idempotency(self) -> None:
        inbox_file = self.vault_dir / "00_Inbox" / "quick.md"
        inbox_orig = "---\npredmet: [POVa]\n---\nPuvodni zachyt.\n"
        inbox_file.write_text(inbox_orig, encoding="utf-8")

        diff = self._stage_diff("00_Inbox/quick.md", inbox_orig, "")

        # User appended new thoughts to the inbox file -> deletion must be blocked!
        inbox_edited = inbox_orig + "\nDalsi myslenka z mobilu.\n"
        inbox_file.write_text(inbox_edited, encoding="utf-8")
        with self.assertRaises(DiffConflictError):
            self.ctx.vault.approve_diff(diff["id"])
        self.assertTrue(inbox_file.is_file())

        # If the user already removed the inbox file manually, approving cleanup succeeds cleanly.
        inbox_file.unlink()
        info = self.ctx.vault.describe_diff_conflict(diff)
        self.assertFalse(info["has_conflict"])
        approved = self.ctx.vault.approve_diff(diff["id"])
        self.assertEqual(approved["status"], "approved")

    def test_deleted_target_note_and_force_diff_created_externally_conflict(self) -> None:
        # 1. Existing note deleted externally -> approve must not resurrect it silently.
        hom = self.vault_dir / "02_Koncepty" / "Homografie.md"
        hom_orig = hom.read_text(encoding="utf-8")
        d_del = self._stage_diff("02_Koncepty/Homografie.md", hom_orig, hom_orig + "\n## Edit\nText.\n")
        hom.unlink()

        info_del = self.ctx.vault.describe_diff_conflict(d_del)
        self.assertTrue(info_del["has_conflict"])
        self.assertEqual(info_del["conflict_code"], "deleted_externally")
        with self.assertRaises(DiffConflictError):
            self.ctx.vault.approve_diff(d_del["id"])
        self.assertFalse(hom.exists())

        # 2. force_diff=True new note -> conflict if file was created externally before approval.
        new_rel = "05_Priklady/POVa - Novy.md"
        new_note = (
            "---\ntyp: priklad\npredmet: [POVa]\nstatus: rozpracovano\ntags: [priklad]\n---\n\n"
            "# Novy\nOdkaz na [[RANSAC]].\n"
        )
        res = self.ctx.vault.apply_distill_submission(
            subject="POVa",
            title="Novy priklad",
            target_path=new_rel,
            content=new_note,
            force_diff=True,
        )
        d_new = res["staged_diffs"][0]
        self.assertFalse(self.ctx.vault.describe_diff_conflict(d_new)["has_conflict"])

        (self.vault_dir / new_rel).write_text(new_note + "\nCreated manually.\n", encoding="utf-8")
        info_new = self.ctx.vault.describe_diff_conflict(d_new)
        self.assertTrue(info_new["has_conflict"])
        self.assertEqual(info_new["conflict_code"], "created_externally")
        with self.assertRaises(DiffConflictError):
            self.ctx.vault.approve_diff(d_new["id"])

    def test_rework_rebases_original_content_and_unblocks_approve(self) -> None:
        ransac = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        orig = ransac.read_text(encoding="utf-8")
        d_stale = self._stage_diff("02_Koncepty/RANSAC.md", orig, orig + "\n## Agent Draft\nPuvodni navrh.\n")

        # User edits note in Obsidian -> diff becomes conflicted.
        manual_disk = orig + "\n## User Section\nRucni uprava z Obsidianu.\n"
        ransac.write_text(manual_disk, encoding="utf-8")
        self.assertTrue(self.ctx.vault.describe_diff_conflict(d_stale)["has_conflict"])

        rework_res = self.ctx.vault.rework_diff(d_stale["id"], "Rebase onto latest file")
        rework_job = rework_res["job"]
        self.assertIn("IMPORTANT REBASE NOTICE", rework_job["prompt"])
        self.assertIn("Rucni uprava z Obsidianu.", rework_job["prompt"])

        def rebase_handler(ctx: ProviderContext) -> ProviderResult:
            wt_file = ctx.wt_path / "02_Koncepty" / "RANSAC.md"
            current = wt_file.read_text(encoding="utf-8")
            # Worktree must already contain the user's manual edit (snapshotted before branching).
            self.assertIn("Rucni uprava z Obsidianu.", current)
            wt_file.write_text(current + "\n## Rebased Agent Section\nSlouceny navrh.\n", encoding="utf-8")
            return ProviderResult(summary="Rebased cleanly", auditor_notes="Merged with manual edit")

        worker = StudyWorker(
            db=self.ctx.db,
            vault=self.ctx.vault,
            quota_client=QuotaClient(base_url=""),
            providers_override={"agy": _MockProvider(rebase_handler)},
        )
        done = worker.run_job(rework_job["id"])
        assert done is not None
        self.assertEqual(done["status"], "completed")

        rebased = self.ctx.db.get_diff(d_stale["id"])
        assert rebased is not None
        self.assertEqual(rebased["status"], "pending")
        self.assertEqual(rebased["original_content"], manual_disk)
        self.assertFalse(self.ctx.vault.describe_diff_conflict(rebased)["has_conflict"])

        approved = self.ctx.vault.approve_diff(d_stale["id"])
        self.assertEqual(approved["status"], "approved")
        final_disk = ransac.read_text(encoding="utf-8")
        self.assertIn("Rucni uprava z Obsidianu.", final_disk)
        self.assertIn("Slouceny navrh.", final_disk)

    def test_rework_without_target_change_restores_pending_status(self) -> None:
        ransac = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        orig = ransac.read_text(encoding="utf-8")
        diff = self._stage_diff("02_Koncepty/RANSAC.md", orig, orig + "\n## Draft\nText.\n")

        rework_res = self.ctx.vault.rework_diff(diff["id"], "Check if still needed")
        self.assertEqual(rework_res["diff"]["status"], "reworking")

        worker = StudyWorker(
            db=self.ctx.db,
            vault=self.ctx.vault,
            quota_client=QuotaClient(base_url=""),
            providers_override={"agy": _MockProvider(lambda _ctx: ProviderResult(summary="No-op", auditor_notes="Unchanged"))},
        )
        worker.run_job(rework_res["job"]["id"])

        restored = self.ctx.db.get_diff(diff["id"])
        assert restored is not None
        self.assertEqual(restored["status"], "pending")
        self.assertIn("Rework completed without modifying target file", restored["auditor_notes"])

    def test_manual_edit_resolves_conflict_and_updates_base_snapshot(self) -> None:
        ransac = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        orig = ransac.read_text(encoding="utf-8")
        diff = self._stage_diff("02_Koncepty/RANSAC.md", orig, orig + "\n## Agent\nStale.\n")

        manual_disk = orig + "\n## Disk V2\nZmena na disku.\n"
        ransac.write_text(manual_disk, encoding="utf-8")

        merged = manual_disk + "\n## Merged Manually\nSlouceno rucne.\n"
        updated = self.ctx.vault.manual_edit_diff(diff["id"], merged)
        self.assertEqual(updated["status"], "approved")
        self.assertEqual(updated["original_content"], manual_disk)
        self.assertIn("+Slouceno rucne.", updated["unified_diff"])
        self.assertNotIn("+Zmena na disku.", updated["unified_diff"])
        self.assertEqual(ransac.read_text(encoding="utf-8"), merged)

    def test_concurrent_external_edit_during_agent_run_triggers_conflict(self) -> None:
        ransac = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        v1_base = ransac.read_text(encoding="utf-8")
        v2_disk = v1_base + "\n## Concurrent Edit\nUprava behem behu agenta.\n"

        def concurrent_handler(ctx: ProviderContext) -> ProviderResult:
            # Simulate an external Syncthing/Obsidian edit while the agent runs in worktree.
            ransac.write_text(v2_disk, encoding="utf-8")
            wt_file = ctx.wt_path / "02_Koncepty" / "RANSAC.md"
            wt_file.write_text(
                wt_file.read_text(encoding="utf-8") + "\n## Agent Edit\nNavrh ze stareho zakladu.\n",
                encoding="utf-8",
            )
            return ProviderResult(summary="Agent edited V1", auditor_notes="ok")

        worker = StudyWorker(
            db=self.ctx.db,
            vault=self.ctx.vault,
            quota_client=QuotaClient(base_url=""),
            providers_override={"agy": _MockProvider(concurrent_handler)},
        )
        job = self.ctx.db.create_job(
            job_type="qa_calc",
            subject="POVa",
            title="Concurrent conflict test",
            prompt="Add section",
            provider="agy",
        )
        done = worker.run_job(job["id"])
        assert done is not None
        self.assertEqual(done["status"], "completed")

        diffs = self.ctx.db.list_diffs(status="pending")
        self.assertEqual(len(diffs), 1)
        staged = diffs[0]
        self.assertEqual(staged["original_content"], v1_base)

        info = self.ctx.vault.describe_diff_conflict(staged, include_current_content=True)
        self.assertTrue(info["has_conflict"])
        self.assertEqual(info["conflict_code"], "modified_externally")
        self.assertEqual(info["current_content"], v2_disk)

        with self.assertRaises(DiffConflictError):
            self.ctx.vault.approve_diff(staged["id"])
        self.assertEqual(ransac.read_text(encoding="utf-8"), v2_disk)

    def test_path_traversal_blocked_in_diff_and_distill(self) -> None:
        bad_diff = self._stage_diff("../escaped.md", "", "# Evil\n")
        info = self.ctx.vault.describe_diff_conflict(bad_diff)
        self.assertTrue(info["has_conflict"])
        self.assertEqual(info["conflict_code"], "invalid_path")

        with self.assertRaises(ValueError):
            self.ctx.vault.approve_diff(bad_diff["id"])

        with self.assertRaises(ValueError):
            self.ctx.vault.apply_distill_submission(
                subject="POVa",
                title="Escape",
                target_path="../escaped.md",
                content="# Evil\n",
            )


@unittest.skipIf(TestClient is None, "FastAPI TestClient not installed in offline sandbox")
class DiffConflictHttpTests(unittest.TestCase):
    def test_http_409_conflict_metadata_and_ui_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            _init_vault(v_dir)
            ctx = create_context(
                vault_dir=v_dir,
                data_dir=base / "data",
                work_dir=base / "work",
                quota_url="",
                evolver_internal_url="",
            )
            ctx.vault.ensure_git_ready()

            ransac = v_dir / "02_Koncepty" / "RANSAC.md"
            hom = v_dir / "02_Koncepty" / "Homografie.md"
            ransac_orig = ransac.read_text(encoding="utf-8")
            hom_orig = hom.read_text(encoding="utf-8")

            d_stale = ctx.db.create_diff(
                job_id=None,
                file_path="02_Koncepty/RANSAC.md",
                original_content=ransac_orig,
                proposed_content=ransac_orig + "\n## Stale\nAgent.\n",
                unified_diff=compute_unified_diff("02_Koncepty/RANSAC.md", ransac_orig, ransac_orig + "\n## Stale\nAgent.\n"),
            )
            d_clean = ctx.db.create_diff(
                job_id=None,
                file_path="02_Koncepty/Homografie.md",
                original_content=hom_orig,
                proposed_content=hom_orig + "\n## Clean\nOK.\n",
                unified_diff=compute_unified_diff("02_Koncepty/Homografie.md", hom_orig, hom_orig + "\n## Clean\nOK.\n"),
            )

            # Mutate RANSAC on disk to create conflict.
            ransac.write_text(ransac_orig + "\n## Obsidian Edit\nNovy text.\n", encoding="utf-8")

            app = create_app(ctx)
            client = TestClient(app)

            # GET /api/diffs and GET /api/diffs/{id} expose conflict metadata.
            r_list = client.get("/api/diffs")
            self.assertEqual(r_list.status_code, 200)
            by_id = {d["id"]: d for d in r_list.json()["diffs"]}
            self.assertTrue(by_id[d_stale["id"]]["has_conflict"])
            self.assertEqual(by_id[d_stale["id"]]["conflict_code"], "modified_externally")
            self.assertFalse(by_id[d_clean["id"]]["has_conflict"])

            r_one = client.get(f"/api/diffs/{d_stale['id']}")
            self.assertEqual(r_one.status_code, 200)
            self.assertTrue(r_one.json()["has_conflict"])

            # Single approve and batch approve return HTTP 409 Conflict.
            r_single = client.post(f"/api/diffs/{d_stale['id']}/approve")
            self.assertEqual(r_single.status_code, 409)
            self.assertIn("Conflict on '02_Koncepty/RANSAC.md'", r_single.json()["detail"])

            r_batch = client.post("/api/diffs/approve-batch", json={"diff_ids": [d_clean["id"], d_stale["id"]]})
            self.assertEqual(r_batch.status_code, 409)
            self.assertIn("Conflict on '02_Koncepty/RANSAC.md'", r_batch.json()["detail"])
            # Clean diff remained untouched due to atomic rejection.
            self.assertEqual(hom.read_text(encoding="utf-8"), hom_orig)

            # Dashboard renders conflict banner, rebase button, only 1 batch-approvable diff,
            # and the current per-pool quota settings controls.
            r_ui = client.get("/")
            self.assertEqual(r_ui.status_code, 200)
            self.assertIn('id="diff-conflict-summary"', r_ui.text)
            self.assertIn(f'id="rebase-btn-{d_stale["id"]}"', r_ui.text)
            self.assertIn("Za\u0161krtnout v\u0161e (1)", r_ui.text)
            self.assertIn("Novy text.", r_ui.text)
            self.assertIn('id="agy_night_window"', r_ui.text)
            self.assertIn('id="agy_pool_mode"', r_ui.text)
            self.assertIn('id="agy_gemini_model"', r_ui.text)
            self.assertIn('id="agy_claude_model"', r_ui.text)


if __name__ == "__main__":
    unittest.main()
