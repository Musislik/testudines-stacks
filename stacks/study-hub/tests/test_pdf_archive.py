"""Offline-capable unit and API tests for Study Hub canonical PDF archive & selective Syncthing sync."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

STACK_DIR = Path(__file__).resolve().parents[1]
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))

from app.main import create_context  # noqa: E402
from app.pdfs import PdfArchiveManager, sanitize_pdf_filename, sanitize_subject_name  # noqa: E402
from app.providers import ProviderContext, ProviderResult, _pass1_instructions  # noqa: E402
from app.quota_client import QuotaClient  # noqa: E402
from app.worker import StudyWorker  # noqa: E402

try:
    from fastapi.testclient import TestClient  # type: ignore
    from app.main import create_app  # noqa: E402
except ImportError:
    TestClient = None  # type: ignore


def _resolve_validator_src() -> Path:
    candidates = [
        Path(os.environ.get("STUDY_VAULT_DIR", "/vault")) / "scripts" / "validate_notes.py",
        Path("/vault/scripts/validate_notes.py"),
    ]
    resolved_parents = Path(__file__).resolve().parents
    if len(resolved_parents) > 4:
        candidates.append(resolved_parents[4] / "zaloha" / "\u0160kola" / "scripts" / "validate_notes.py")
    for c in candidates:
        if c.is_file():
            return c
    raise FileNotFoundError(f"Could not locate validate_notes.py in {candidates}")


VALIDATOR_SRC = _resolve_validator_src()


def _init_vault(root: Path) -> None:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(VALIDATOR_SRC, root / "scripts" / "validate_notes.py")
    (root / "01_Zdroje" / "POVa").mkdir(parents=True, exist_ok=True)
    (root / "02_Koncepty").mkdir(parents=True, exist_ok=True)
    (root / "03_MOC").mkdir(parents=True, exist_ok=True)
    (root / "99_Prilohy").mkdir(parents=True, exist_ok=True)
    (root / "03_MOC" / "MOC - POVa.md").write_text(
        "---\ntyp: moc\npredmet: [POVa]\ntags: [moc]\n---\n\n# MOC - POVa\n- [[RANSAC]]\n",
        encoding="utf-8",
    )
    (root / "02_Koncepty" / "RANSAC.md").write_text(
        "---\ntyp: koncept\npredmet: [POVa]\nstatus: zpracovano\ntags: [koncept]\nposledni_revize: 2026-12-01\n---\n\n# RANSAC\n",
        encoding="utf-8",
    )


class _MockProvider:
    def __init__(self, handler):
        self.handler = handler

    def run(self, ctx: ProviderContext, on_log) -> ProviderResult:
        on_log("[mock] run")
        return self.handler(ctx)


class PdfArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.vault_dir = base / "data-sync" / "study-vault"
        self.data_dir = base / "data-sync" / "study-hub"
        self.work_dir = base / "data-nosync" / "study-hub-work"
        _init_vault(self.vault_dir)
        self.ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            quota_url="",
            evolver_internal_url="",
        )
        self.ctx.vault.ensure_git_ready()
        self.mgr: PdfArchiveManager = self.ctx.pdf_archive

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_subject_normalization_and_traversal_rejection(self) -> None:
        self.assertEqual(self.mgr.canonicalize_subject("pova"), "POVa")
        self.assertEqual(self.mgr.canonicalize_subject("PSO"), "PSO")
        for bad in ("", " ", ".", "..", "../POVa", "a/b", "a\\b", "foo..bar"):
            with self.assertRaises(ValueError, msg=f"Should reject subject '{bad}'"):
                sanitize_subject_name(bad)
        for bad_pdf in ("", ".pdf", "../x.pdf", "notes.txt"):
            if bad_pdf == "../x.pdf":
                # sanitize_pdf_filename strips directory components safely,
                # while get_pdf_path must strictly reject traversal.
                self.assertEqual(sanitize_pdf_filename(bad_pdf), "x.pdf")
                with self.assertRaises(ValueError):
                    self.mgr.get_pdf_path("POVa", "../x.pdf")
            else:
                with self.assertRaises(ValueError, msg=f"Should reject filename '{bad_pdf}'"):
                    sanitize_pdf_filename(bad_pdf)

    def test_2_store_clean_names_dedup_and_collision_suffix(self) -> None:
        raw_name = "0123456789_02_POVa 2 - Part 1 - Image acquisition (2026).pdf"
        r1 = self.mgr.store_pdf_bytes(subject="pova", filename=raw_name, content=b"%PDF-1.4\nA\n")
        self.assertEqual(r1["subject"], "POVa")
        self.assertEqual(r1["filename"], "02_POVa 2 - Part 1 - Image acquisition (2026).pdf")
        self.assertFalse(r1["deduplicated"])
        self.assertFalse(r1["synced"])

        # Same bytes -> deduplicated without creating a second file.
        r2 = self.mgr.store_pdf_bytes(subject="POVa", filename="duplicate_name.pdf", content=b"%PDF-1.4\nA\n")
        self.assertTrue(r2["deduplicated"])
        self.assertEqual(r2["archive_path"], r1["archive_path"])

        # Same name, different bytes -> _2 suffix.
        r3 = self.mgr.store_pdf_bytes(subject="POVa", filename=raw_name, content=b"%PDF-1.4\nB\n")
        self.assertFalse(r3["deduplicated"])
        self.assertEqual(r3["filename"], "02_POVa 2 - Part 1 - Image acquisition (2026)_2.pdf")

        archive = self.mgr.list_archive()
        self.assertEqual(archive["total_files"], 2)
        self.assertEqual(archive["synced_files"], 0)
        self.assertEqual(archive["synced_subjects"], [])

    def test_3_selective_syncthing_projection_and_safe_pullback(self) -> None:
        r1 = self.mgr.store_pdf_bytes(subject="PSO", filename="cv03.pdf", content=b"%PDF-1.4\nv1\n")
        v_dir = self.vault_dir / "99_Prilohy" / "PSO_PDFs"
        self.assertFalse(v_dir.exists())

        # Enable sync for PSO -> mirrors cv03.pdf into vault.
        res_on = self.mgr.set_pdf_sync_subjects(["pso"])
        self.assertEqual(res_on["pdf_sync_subjects"], ["PSO"])
        self.assertTrue((v_dir / "cv03.pdf").is_file())
        self.assertEqual((v_dir / "cv03.pdf").read_bytes(), b"%PDF-1.4\nv1\n")

        # New upload while enabled mirrors immediately.
        self.mgr.store_pdf_bytes(subject="PSO", filename="cv04.pdf", content=b"%PDF-1.4\ncv4\n")
        self.assertTrue((v_dir / "cv04.pdf").is_file())

        # Simulate user annotating cv03.pdf (newer mtime) AND dropping extra.pdf in Obsidian/Syncthing.
        future_ts = time.time() + 120.0
        (v_dir / "cv03.pdf").write_bytes(b"%PDF-1.4\nv1-annotated\n")
        os.utime(v_dir / "cv03.pdf", (future_ts, future_ts))
        (v_dir / "extra.pdf").write_bytes(b"%PDF-1.4\nextra-from-pc\n")

        # Disable sync -> pulls back annotated + extra PDFs FIRST, then removes vault projection.
        res_off = self.mgr.set_pdf_sync_subjects([])
        self.assertEqual(res_off["pdf_sync_subjects"], [])
        self.assertEqual(res_off["sync"]["pulled_to_archive"], 2)
        self.assertEqual(res_off["sync"]["removed_from_vault"], 3)
        self.assertFalse(v_dir.exists())

        self.assertEqual(Path(r1["archive_path"]).read_bytes(), b"%PDF-1.4\nv1-annotated\n")
        self.assertEqual((self.data_dir / "pdfs" / "PSO" / "extra.pdf").read_bytes(), b"%PDF-1.4\nextra-from-pc\n")

    def test_4_move_and_delete_update_archive_vault_and_db(self) -> None:
        meta = self.mgr.store_pdf_bytes(subject="POVa", filename="lec1.pdf", content=b"%PDF-1.4\nlec1\n")
        self.mgr.set_pdf_sync_subjects(["POVa", "PSO"])
        job = self.ctx.db.create_job(
            job_type="ingest_pdf",
            subject="POVa",
            title="Lec 1",
            prompt="Process",
            attachment_paths=[meta["archive_path"]],
        )
        self.assertTrue((self.vault_dir / "99_Prilohy" / "POVa_PDFs" / "lec1.pdf").is_file())

        moved = self.mgr.move_pdf("POVa", "lec1.pdf", "pso")
        self.assertEqual(moved["subject"], "PSO")
        self.assertEqual(moved["updated_jobs"], 1)
        self.assertFalse((self.data_dir / "pdfs" / "POVa").exists())
        self.assertFalse((self.vault_dir / "99_Prilohy" / "POVa_PDFs").exists())
        self.assertTrue((self.vault_dir / "99_Prilohy" / "PSO_PDFs" / "lec1.pdf").is_file())
        reloaded_job = self.ctx.db.get_job(job["id"])
        assert reloaded_job is not None
        self.assertEqual(reloaded_job["attachment_paths"], [moved["archive_path"]])

        deleted = self.mgr.delete_pdf("PSO", "lec1.pdf")
        self.assertTrue(deleted["deleted"])
        self.assertTrue(deleted["removed_from_vault"])
        self.assertFalse(Path(moved["archive_path"]).exists())
        self.assertFalse((self.vault_dir / "99_Prilohy" / "PSO_PDFs").exists())

        # Subsequent sync must not resurrect deleted file.
        stats = self.mgr.sync_vault_projections()
        self.assertEqual(stats["pulled_to_archive"], 0)
        self.assertEqual(self.mgr.list_archive()["total_files"], 0)

    def test_5_path_traversal_guards(self) -> None:
        self.mgr.store_pdf_bytes(subject="PSO", filename="safe.pdf", content=b"%PDF-1.4\nok\n")
        for subj, fname in (
            ("..", "safe.pdf"),
            ("../PSO", "safe.pdf"),
            ("PSO", "../safe.pdf"),
            ("PSO", "a/b.pdf"),
            ("PSO", "a\\b.pdf"),
            ("PSO", ".."),
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {subj}/{fname}"):
                self.mgr.get_pdf_path(subj, fname)
            with self.assertRaises(ValueError, msg=f"Should reject delete {subj}/{fname}"):
                self.mgr.delete_pdf(subj, fname)

    def test_6_auto_inbox_pdf_triage_infers_subject_and_archives(self) -> None:
        inbox_dir = self.vault_dir / "00_Inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        inbox_pdf = inbox_dir / "lecture_unknown.pdf"
        inbox_pdf.write_bytes(b"%PDF-1.4\nauto-inbox\n")
        self.mgr.set_pdf_sync_subjects(["RKO"])

        def handler(ctx: ProviderContext) -> ProviderResult:
            note = ctx.wt_path / "01_Zdroje" / "RKO" / "P01 - DAB.md"
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(
                "---\ntyp: prednaska\npredmet: [RKO]\nstatus: rozpracovano\ntags: [prednaska]\nposledni_revize: 2027-01-02\n---\n\n"
                "# P01 - DAB\n\nZdroj: [lecture_unknown.pdf](../../99_Prilohy/RKO_PDFs/lecture_unknown.pdf)\n",
                encoding="utf-8",
            )
            return ProviderResult(summary="Triaged inbox PDF", auditor_notes="ok")

        worker = StudyWorker(
            db=self.ctx.db,
            vault=self.ctx.vault,
            quota_client=QuotaClient(base_url=""),
            providers_override={"agy": _MockProvider(handler)},
            pdf_archive=self.mgr,
        )
        job = self.ctx.db.create_job(
            job_type="auto_inbox",
            subject="Inbox",
            title="Inbox trideni: lecture_unknown.pdf",
            prompt="Process inbox",
            provider="agy",
            attachment_paths=[str(inbox_pdf)],
            target_path="00_Inbox/lecture_unknown.pdf",
        )
        with mock.patch("app.worker.fitz", None):
            finished = worker.run_job(job["id"])

        assert finished is not None
        self.assertEqual(finished["status"], "completed", finished.get("error_message"))
        self.assertFalse(inbox_pdf.exists())
        archived = self.data_dir / "pdfs" / "RKO" / "lecture_unknown.pdf"
        self.assertTrue(archived.is_file())
        self.assertTrue((self.vault_dir / "99_Prilohy" / "RKO_PDFs" / "lecture_unknown.pdf").is_file())
        self.assertEqual(finished["attachment_paths"], [str(archived)])

    def test_7_cleanup_old_ephemeral_uploads(self) -> None:
        up = self.work_dir / "uploads"
        up.mkdir(parents=True, exist_ok=True)
        old_done = up / "1111111111_done.png"
        old_failed = up / "2222222222_failed.png"
        old_queued = up / "3333333333_queued.txt"
        old_paused = up / "4444444444_paused.png"
        recent_done = up / "5555555555_recent.png"
        old_pdf = up / "6666666666_legacy.pdf"
        for f in (old_done, old_failed, old_queued, old_paused, recent_done, old_pdf):
            f.write_bytes(b"data")

        now_ts = time.time()
        ten_days_ago = now_ts - 10 * 86400
        one_day_ago = now_ts - 86400
        for f in (old_done, old_failed, old_queued, old_paused, old_pdf):
            os.utime(f, (ten_days_ago, ten_days_ago))
        os.utime(recent_done, (one_day_ago, one_day_ago))

        self.ctx.db.create_job(
            job_type="quick_capture", subject="POVa", title="done", prompt="x",
            status="completed", attachment_paths=[str(old_done)],
        )
        self.ctx.db.create_job(
            job_type="quick_capture", subject="POVa", title="failed", prompt="x",
            status="failed", attachment_paths=[str(old_failed)],
        )
        self.ctx.db.create_job(
            job_type="quick_capture", subject="POVa", title="queued", prompt="x",
            status="queued", attachment_paths=[str(old_queued)],
        )
        self.ctx.db.create_job(
            job_type="quick_capture", subject="POVa", title="paused", prompt="x",
            status="paused_quota", attachment_paths=[str(old_paused)],
        )
        self.ctx.db.create_job(
            job_type="quick_capture", subject="POVa", title="recent", prompt="x",
            status="completed", attachment_paths=[str(recent_done)],
        )
        self.ctx.db.create_job(
            job_type="ingest_pdf", subject="PSO", title="legacy-pdf", prompt="x",
            status="completed", attachment_paths=[str(old_pdf)],
        )

        res = self.mgr.cleanup_old_ephemeral_uploads(max_age_days=7, now_ts=now_ts)
        self.assertEqual(res["removed"], ["1111111111_done.png"])
        self.assertFalse(old_done.exists())
        for kept in (old_failed, old_queued, old_paused, recent_done, old_pdf):
            self.assertTrue(kept.exists(), f"{kept.name} must be preserved")

    def test_8_migrate_legacy_pdfs_dry_run_live_and_idempotent(self) -> None:
        pova_dir = self.vault_dir / "99_Prilohy" / "POVa_PDFs"
        pova_dir.mkdir(parents=True, exist_ok=True)
        pova_pdf = pova_dir / "02_POVa 2 - Part 1 - Image acquisition.pdf"
        pova_pdf.write_bytes(b"%PDF-1.4\npova-content\n")

        up = self.work_dir / "uploads"
        up.mkdir(parents=True, exist_ok=True)
        cv3 = up / "07d30c3475_MPCPSOcv3_2026_final.pdf"
        cv4 = up / "be5cb1c6ca_MPCPSOcv4_2026_final.pdf"
        cv5 = up / "587e818515_MPCPSOcv5_2026_final.pdf"
        cv3.write_bytes(b"%PDF-1.4\ncv3\n")
        cv4.write_bytes(b"%PDF-1.4\ncv4\n")
        cv5.write_bytes(b"%PDF-1.4\ncv5\n")

        # Insert legacy job #1 with attachment_path ONLY (attachment_paths_json='[]').
        conn = sqlite3.connect(str(self.data_dir / "study_hub.db"))
        conn.execute(
            """
            INSERT INTO jobs(created_at, updated_at, job_type, subject, title, prompt, provider, status, attachment_path, attachment_paths_json)
            VALUES ('2026-12-13T00:00:00Z', '2026-12-13T00:00:00Z', 'ingest_pdf', 'PSO', 'Cv3', 'p', 'agy', 'completed', ?, '[]')
            """,
            ("/work/uploads/07d30c3475_MPCPSOcv3_2026_final.pdf",),
        )
        conn.commit()
        conn.close()

        j_multi = self.ctx.db.create_job(
            job_type="ingest_pdf",
            subject="PSO",
            title="Cv4-5",
            prompt="p",
            status="completed",
            attachment_paths=[
                "/work/uploads/be5cb1c6ca_MPCPSOcv4_2026_final.pdf",
                "/work/uploads/587e818515_MPCPSOcv5_2026_final.pdf",
            ],
        )
        self.ctx.db.create_job(
            job_type="ingest_pdf",
            subject="PSO",
            title="Missing legacy",
            prompt="p",
            status="completed",
            attachment_paths=["/work/uploads/9999999999_missing.pdf"],
        )

        # Dry run leaves filesystem untouched.
        dry = self.mgr.migrate_legacy_pdfs(dry_run=True)
        self.assertEqual(dry["errors"], [])
        self.assertEqual(len(dry["missing_legacy_uploads"]), 1)
        self.assertIn("9999999999_missing.pdf", dry["missing_legacy_uploads"][0])
        self.assertEqual(len(dry["vault_pdfs_migrated"]), 1)
        self.assertEqual(len(dry["upload_pdfs_migrated"]), 3)
        self.assertTrue(pova_pdf.is_file())
        self.assertTrue(cv3.is_file())

        # Live migration archives all PDFs, rewrites both DB jobs, removes uploads and un-synced vault dir.
        live = self.mgr.migrate_legacy_pdfs(dry_run=False)
        self.assertEqual(live["errors"], [])
        self.assertEqual(len(live["missing_legacy_uploads"]), 1)
        self.assertEqual(live["jobs_updated"], 2)
        self.assertFalse(pova_dir.exists())
        self.assertFalse(cv3.exists())
        self.assertFalse(cv4.exists())
        self.assertFalse(cv5.exists())
        self.assertTrue((self.data_dir / "pdfs" / "POVa" / "02_POVa 2 - Part 1 - Image acquisition.pdf").is_file())
        self.assertTrue((self.data_dir / "pdfs" / "PSO" / "MPCPSOcv3_2026_final.pdf").is_file())
        self.assertTrue((self.data_dir / "pdfs" / "PSO" / "MPCPSOcv4_2026_final.pdf").is_file())
        self.assertTrue((self.data_dir / "pdfs" / "PSO" / "MPCPSOcv5_2026_final.pdf").is_file())

        j1_after = self.ctx.db.get_job(1)
        j2_after = self.ctx.db.get_job(j_multi["id"])
        assert j1_after is not None and j2_after is not None
        self.assertEqual(
            j1_after["attachment_paths"],
            [str(self.data_dir / "pdfs" / "PSO" / "MPCPSOcv3_2026_final.pdf")],
        )
        self.assertEqual(
            j2_after["attachment_paths"],
            [
                str(self.data_dir / "pdfs" / "PSO" / "MPCPSOcv4_2026_final.pdf"),
                str(self.data_dir / "pdfs" / "PSO" / "MPCPSOcv5_2026_final.pdf"),
            ],
        )

        # Second run is a clean idempotent no-op.
        again = self.mgr.migrate_legacy_pdfs(dry_run=False)
        self.assertEqual(again["errors"], [])
        self.assertEqual(again["vault_pdfs_migrated"], [])
        self.assertEqual(again["upload_pdfs_migrated"], [])
        self.assertEqual(again["orphan_uploads_migrated"], [])
        self.assertEqual(again["jobs_updated"], 0)

    def test_9_validator_allows_unmaterialized_pdf_links_and_prompt_injection(self) -> None:
        src_note = self.vault_dir / "01_Zdroje" / "POVa" / "P01 - Intro.md"
        src_note.write_text(
            "---\ntyp: prednaska\npredmet: [POVa]\nstatus: rozpracovano\ntags: [prednaska]\nposledni_revize: 2027-01-02\n---\n\n"
            "# P01 - Intro\n\n"
            "MD link: [cv03.pdf](../../99_Prilohy/PSO_PDFs/cv03.pdf)\n"
            "Wiki link: [[99_Prilohy/PSO_PDFs/cv03.pdf]]\n"
            "Souvislost: [[RANSAC]]\n",
            encoding="utf-8",
        )
        moc = self.vault_dir / "03_MOC" / "MOC - POVa.md"
        moc.write_text(moc.read_text(encoding="utf-8") + "- [[P01 - Intro]]\n", encoding="utf-8")

        proc = subprocess.run(
            [sys.executable, str(self.vault_dir / "scripts" / "validate_notes.py"), "--root", str(self.vault_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("unresolved wikilink", proc.stdout.lower())
        self.assertNotIn("warnings", proc.stdout.lower())

        p1 = _pass1_instructions(
            ProviderContext(
                job={"job_type": "ingest_pdf", "subject": "PSO", "title": "Cv3", "prompt": "Ingest"},
                wt_path=self.vault_dir,
                archived_pdf_refs=["99_Prilohy/PSO_PDFs/MPCPSOcv3_2026_final.pdf"],
            )
        )
        self.assertIn("99_Prilohy/PSO_PDFs/MPCPSOcv3_2026_final.pdf", p1)
        self.assertIn("[<filename>](../../99_Prilohy/<Subject>_PDFs/<filename>)", p1)


@unittest.skipIf(TestClient is None, "FastAPI TestClient not installed in offline sandbox")
class PdfArchiveApiTests(unittest.TestCase):
    def test_10_pdf_archive_http_endpoints_and_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            d_dir = base / "data"
            w_dir = base / "work"
            _init_vault(v_dir)
            ctx = create_context(
                vault_dir=v_dir,
                data_dir=d_dir,
                work_dir=w_dir,
                quota_url="",
                evolver_internal_url="",
            )
            app = create_app(ctx)
            client = TestClient(app)

            # PDF goes directly to /data/pdfs/<CanonicalSubject>/; PNG stays in /work/uploads/.
            r_job = client.post(
                "/api/jobs",
                data={"subject": "pova", "title": "Mix upload", "prompt": "Ingest"},
                files=[
                    ("files", ("01_POVa Intro 2026.pdf", b"%PDF-1.4\nhello\n", "application/pdf")),
                    ("files", ("board.png", b"\x89PNG\r\n\x1a\n", "image/png")),
                ],
            )
            self.assertEqual(r_job.status_code, 201, r_job.text)
            job = r_job.json()
            self.assertEqual(job["subject"], "POVa")
            self.assertEqual(len(job["attachment_paths"]), 2)
            self.assertTrue(job["attachment_paths"][0].endswith("/pdfs/POVa/01_POVa Intro 2026.pdf"))
            self.assertIn("/uploads/", job["attachment_paths"][1])

            r_list = client.get("/api/pdfs")
            self.assertEqual(r_list.status_code, 200)
            data = r_list.json()
            self.assertEqual(data["total_files"], 1)
            self.assertEqual(data["synced_files"], 0)

            # Enable sync for POVa via API.
            r_sync = client.post("/api/pdfs/sync", json={"subject": "POVa", "enabled": True})
            self.assertEqual(r_sync.status_code, 200)
            self.assertEqual(r_sync.json()["archive"]["synced_files"], 1)
            self.assertTrue((v_dir / "99_Prilohy" / "POVa_PDFs" / "01_POVa Intro 2026.pdf").is_file())

            # Inline & attachment downloads (with spaces in filename).
            r_inline = client.get("/api/pdfs/POVa/01_POVa%20Intro%202026.pdf")
            self.assertEqual(r_inline.status_code, 200)
            self.assertEqual(r_inline.headers["content-type"], "application/pdf")
            self.assertIn("inline", r_inline.headers.get("content-disposition", ""))
            self.assertEqual(r_inline.content, b"%PDF-1.4\nhello\n")

            r_dl = client.get("/api/pdfs/POVa/01_POVa%20Intro%202026.pdf?download=1")
            self.assertEqual(r_dl.status_code, 200)
            self.assertIn("attachment", r_dl.headers.get("content-disposition", ""))

            # Traversal rejected.
            r_bad = client.get("/api/pdfs/..%2FPOVa/01_POVa%20Intro%202026.pdf")
            self.assertIn(r_bad.status_code, (400, 404))

            # UI renders PDF Archiv tab + datalist.
            r_ui = client.get("/")
            self.assertEqual(r_ui.status_code, 200)
            self.assertIn('data-tab="pdfs"', r_ui.text)
            self.assertIn('id="subject-suggestions"', r_ui.text)
            self.assertIn("01_POVa Intro 2026.pdf", r_ui.text)

            # Move & delete via API.
            r_move = client.post(
                "/api/pdfs/move",
                json={"src_subject": "POVa", "filename": "01_POVa Intro 2026.pdf", "dst_subject": "PSO"},
            )
            self.assertEqual(r_move.status_code, 200, r_move.text)
            self.assertEqual(r_move.json()["subject"], "PSO")

            r_del = client.delete("/api/pdfs/PSO/01_POVa%20Intro%202026.pdf")
            self.assertEqual(r_del.status_code, 200, r_del.text)
            self.assertEqual(client.get("/api/pdfs").json()["total_files"], 0)


if __name__ == "__main__":
    unittest.main()
