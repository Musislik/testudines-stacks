"""Tests for Study Hub dashboard UI simplification and progressive disclosure."""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

STACK_DIR = Path(__file__).resolve().parents[1]
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))

try:
    from fastapi.testclient import TestClient  # type: ignore
    from app.main import create_app, create_context  # noqa: E402
except ImportError:  # pragma: no cover
    TestClient = None  # type: ignore


def _init_sample_vault(root: Path) -> None:
    (root / "02_Koncepty").mkdir(parents=True, exist_ok=True)
    (root / "03_MOC").mkdir(parents=True, exist_ok=True)
    (root / "02_Koncepty" / "RANSAC.md").write_text(
        "---\ntyp: koncept\npredmet: [POVa]\nstatus: prostudovano\ntags: [koncept]\n"
        "posledni_revize: 2026-12-01\n---\n\n# RANSAC\n\nRobust estimation.\n",
        encoding="utf-8",
    )
    (root / "02_Koncepty" / "Bayes.md").write_text(
        "---\ntyp: koncept\npredmet: [PSO]\nstatus: rozpracovano\ntags: [koncept]\n"
        "posledni_revize: 2026-12-01\n---\n\n# Bayes\n\nConditional probability.\n",
        encoding="utf-8",
    )


def _extract_section(html: str, section_id: str) -> str:
    match = re.search(
        rf'<section\s+id="{re.escape(section_id)}"[^>]*>(.*?)</section>',
        html,
        re.DOTALL,
    )
    if not match:
        raise AssertionError(f"Section '#{section_id}' not found in rendered HTML")
    return match.group(1)


def _extract_form(html: str, form_id: str) -> str:
    match = re.search(
        rf'<form\s+id="{re.escape(form_id)}"[^>]*>(.*?)</form>',
        html,
        re.DOTALL,
    )
    if not match:
        raise AssertionError(f"Form '#{form_id}' not found in rendered HTML")
    return match.group(1)


def _extract_details(html: str, details_id: str) -> tuple[str, str]:
    match = re.search(
        rf'<details\s+id="{re.escape(details_id)}"([^>]*)>(.*?)</details>',
        html,
        re.DOTALL,
    )
    if not match:
        raise AssertionError(f"Details '#{details_id}' not found in rendered HTML")
    return match.group(1), match.group(2)


@unittest.skipIf(TestClient is None, "FastAPI TestClient not installed in offline sandbox")
class UiSimplificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.vault_dir = base / "vault"
        _init_sample_vault(self.vault_dir)
        self.ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=base / "data",
            work_dir=base / "work",
            quota_url="",
            evolver_internal_url="",
        )
        self.client = TestClient(create_app(self.ctx))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dashboard_separates_queue_and_settings_tabs_and_counts_active_jobs(self) -> None:
        for status in ("completed", "failed", "cancelled", "paused_quota"):
            self.ctx.db.create_job(
                job_type="ingest_pdf",
                subject="POVa",
                title=f"Job {status}",
                prompt="p",
                status=status,
            )

        res0 = self.client.get("/")
        self.assertEqual(res0.status_code, 200)
        html0 = res0.text

        for tab in ("upload", "review", "queue", "pdfs", "anki", "settings"):
            self.assertIn(f'data-tab="{tab}"', html0)
            self.assertIn(f'id="tab-{tab}"', html0)

        self.assertIn('<button data-tab="queue">Fronta</button>', html0)
        self.assertNotIn("Fronta (0)", html0)
        self.assertIn('<button data-tab="pdfs">PDF Archiv</button>', html0)
        self.assertNotIn("PDF Archiv (0)", html0)

        queued = self.ctx.db.create_job(
            job_type="ingest_pdf",
            subject="POVa",
            title="Active queued",
            prompt="p",
            status="queued",
        )
        self.ctx.db.create_job(
            job_type="qa_calc",
            subject="PSO",
            title="Active running",
            prompt="p",
            status="running",
        )

        res1 = self.client.get("/")
        self.assertEqual(res1.status_code, 200)
        html1 = res1.text
        self.assertIn('<button data-tab="queue">Fronta (2)</button>', html1)

        queue_html = _extract_section(html1, "tab-queue")
        settings_html = _extract_section(html1, "tab-settings")

        self.assertIn(f'id="cancel-btn-{queued["id"]}"', queue_html)
        self.assertIn("Active queued", queue_html)
        self.assertIn("Active running", queue_html)
        self.assertNotIn('id="settings-form"', queue_html)
        self.assertIn('id="settings-form"', settings_html)
        self.assertNotIn(f'id="cancel-btn-{queued["id"]}"', settings_html)

    def test_upload_form_progressive_disclosure_and_subject_autocomplete(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.text
        form_html = _extract_form(html, "job-form")

        self.assertIn('list="subject-suggestions"', form_html)
        self.assertNotIn("vault-subjects-list", html)
        self.assertEqual(html.count('id="subject-suggestions"'), 1)
        datalist_match = re.search(
            r'<datalist\s+id="subject-suggestions">(.*?)</datalist>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(datalist_match)
        assert datalist_match is not None
        datalist_html = datalist_match.group(1)
        self.assertIn('<option value="POVa"></option>', datalist_html)
        self.assertIn('<option value="PSO"></option>', datalist_html)

        attrs, adv_html = _extract_details(form_html, "upload-advanced")
        self.assertNotIn("open", attrs.split())
        self.assertIn('id="upload-advanced-summary"', adv_html)
        self.assertIn('id="target_path"', adv_html)
        self.assertIn('id="provider"', adv_html)
        self.assertIn('id="schedule_mode"', adv_html)
        self.assertIn('name="allow_api_fallback"', adv_html)

        adv_pos = form_html.index('id="upload-advanced"')
        for core_id in ("subject", "job_type", "title", "files", "prompt"):
            core_pos = form_html.index(f'id="{core_id}"')
            self.assertLess(core_pos, adv_pos, f"Core input '#{core_id}' should precede advanced options")

    def test_settings_tab_progressive_disclosure_and_round_trip(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        settings_html = _extract_section(res.text, "tab-settings")
        form_html = _extract_form(settings_html, "settings-form")

        pool_attrs, pool_html = _extract_details(form_html, "pool-settings-advanced")
        self.assertNotIn("open", pool_attrs.split())
        for pool_key in ("gemini", "claude"):
            for suffix in (
                "model",
                "day_protect_5h",
                "day_5h_reserve_pct",
                "night_drain_enabled",
                "weekly_pct_per_day",
                "weekly_anchor_time",
            ):
                self.assertIn(f'id="agy_{pool_key}_{suffix}"', pool_html)

        diag_attrs, _diag_html = _extract_details(settings_html, "quota-diagnostics")
        self.assertNotIn("open", diag_attrs.split())

        update = self.client.post(
            "/api/settings",
            json={
                "agy_gemini_model": "gemini-helium-xhigh",
                "agy_claude_model": "claude-opus-5-5-high",
                "agy_gemini_day_protect_5h": False,
                "agy_claude_night_drain_enabled": False,
            },
        )
        self.assertEqual(update.status_code, 200)

        res2 = self.client.get("/")
        self.assertEqual(res2.status_code, 200)
        settings_html2 = _extract_section(res2.text, "tab-settings")
        _, pool_html2 = _extract_details(settings_html2, "pool-settings-advanced")
        self.assertIn("Gemini: gemini-helium-xhigh", pool_html2)
        self.assertIn("Claude: claude-opus-5-5-high", pool_html2)
        self.assertRegex(
            pool_html2,
            r'<option\s+value="gemini-helium-xhigh"\s+selected>',
        )
        self.assertRegex(
            pool_html2,
            r'<option\s+value="claude-opus-5-5-high"\s+selected>',
        )

    def test_pdf_archive_tab_integration_and_progressive_disclosure(self) -> None:
        self.ctx.pdf_archive.store_pdf_bytes(
            subject="POVa",
            filename="P01 Intro.pdf",
            content=b"%PDF-1.4\npova\n",
        )
        self.ctx.pdf_archive.store_pdf_bytes(
            subject="RKO",
            filename="P02 Filters.pdf",
            content=b"%PDF-1.4\nrko\n",
        )

        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.text

        self.assertIn('<button data-tab="pdfs">PDF Archiv (2)</button>', html)
        datalist_match = re.search(
            r'<datalist\s+id="subject-suggestions">(.*?)</datalist>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(datalist_match)
        assert datalist_match is not None
        datalist_html = datalist_match.group(1)
        for subj in ("POVa", "PSO", "RKO"):
            self.assertIn(f'<option value="{subj}"></option>', datalist_html)

        pdfs_html = _extract_section(html, "tab-pdfs")
        self.assertIn('id="pdf-filter-input"', pdfs_html)
        self.assertIn("reconcilePdfArchive()", pdfs_html)
        self.assertIn('onchange="togglePdfSync(this.dataset.subject, this.checked)"', pdfs_html)
        self.assertIn('href="/api/pdfs/POVa/P01%20Intro.pdf"', pdfs_html)
        self.assertIn('href="/api/pdfs/RKO/P02%20Filters.pdf?download=1"', pdfs_html)

        manage_blocks = re.findall(
            r'<details\s+class="pdf-manage"([^>]*)>(.*?)</details>',
            pdfs_html,
            re.DOTALL,
        )
        self.assertEqual(len(manage_blocks), 2)
        for attrs, body in manage_blocks:
            self.assertNotIn("open", attrs.split())
            self.assertIn('list="subject-suggestions"', body)
            self.assertIn("movePdfFromButton(this)", body)
            self.assertIn("deletePdfFromButton(this)", body)

        r_rec = self.client.post("/api/pdfs/reconcile")
        self.assertEqual(r_rec.status_code, 200)
        rec_data = r_rec.json()
        self.assertIn("sync", rec_data)
        self.assertIn("archive", rec_data)
        self.assertEqual(rec_data["archive"]["total_files"], 2)

    def test_simplified_js_helpers_present_and_balanced(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        html = res.text

        scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.DOTALL)
        self.assertEqual(len(re.findall(r"<script\b", html)), len(re.findall(r"</script>", html)))
        self.assertEqual(len(re.findall(r"<details\b", html)), len(re.findall(r"</details>", html)))

        inline_js = "\n".join(s for s in scripts if s.strip())
        self.assertIn("async function apiRequest(", inline_js)
        self.assertIn("async function apiPost(", inline_js)
        self.assertIn("async function apiDelete(", inline_js)
        self.assertIn("function suggestTitleFromFilename(", inline_js)
        self.assertIn("function updateUploadAdvancedSummary(", inline_js)
        self.assertIn('apiPost("/api/diffs/" + id + "/reject")', inline_js)
        self.assertIn('apiPost("/api/jobs/" + id + "/retry")', inline_js)


if __name__ == "__main__":
    unittest.main()
