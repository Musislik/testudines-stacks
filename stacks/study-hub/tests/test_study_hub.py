"""Offline-capable unit and integration tests for Study Hub."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import os

STACK_DIR = Path(__file__).resolve().parents[1]


def _resolve_validator_src() -> Path:
    candidates = [
        Path("/home/musislik/Projekty/zaloha/Škola/scripts/validate_notes.py"),
        Path(os.environ.get("STUDY_VAULT_DIR", "/vault")) / "scripts" / "validate_notes.py",
        Path("/vault/scripts/validate_notes.py"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    raise FileNotFoundError(f"Could not locate validate_notes.py in {candidates}")


VALIDATOR_SRC = _resolve_validator_src()
if str(STACK_DIR) not in sys.path:
    sys.path.insert(0, str(STACK_DIR))

from unittest import mock

from app.anki import export_subject_apkg, parse_vault_anki_cards, summarize_anki_subjects  # noqa: E402
from app.db import StudyDatabase  # noqa: E402
from app.main import AGY_RUNTIME_SUBDIRS, create_context, ensure_agy_nosync_links  # noqa: E402
from app.providers import (  # noqa: E402
    AgyCliProvider,
    ProviderContext,
    ProviderResult,
    QuotaOrAuthError,
    _pass1_instructions,
    _pass2_auditor_instructions,
    parse_agy_usage,
    select_agy_model,
)
from app.quota import compute_remaining_5h_windows, evaluate_agy_schedule  # noqa: E402
from app.sandbox import SandboxContext  # noqa: E402
from app.supervisor import (  # noqa: E402
    compute_app_fingerprint,
    detach_active_overlay,
    mark_proposal_rolled_back,
    resolve_boot_target,
)
from app.vault import (  # noqa: E402
    compute_unified_diff,
    discover_cheat_sheets,
    discover_vault_subjects,
    load_subject_cheat_sheet,
    resolve_active_subjects,
)
from app.worker import is_within_drain_window  # noqa: E402


class _MockProvider:
    def __init__(self, handler=None, sandbox_handler=None):
        self.handler = handler
        self.sandbox_handler = sandbox_handler

    def run(self, ctx: ProviderContext, on_log) -> ProviderResult:
        on_log("[mock] running")
        assert self.handler is not None
        return self.handler(ctx)

    def run_sandbox(self, sb_ctx: SandboxContext, on_log) -> dict[str, str]:
        on_log("[mock:sandbox] running")
        assert self.sandbox_handler is not None
        return self.sandbox_handler(sb_ctx)


def _init_test_vault(root: Path) -> None:
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(VALIDATOR_SRC, root / "scripts" / "validate_notes.py")
    (root / "02_Koncepty").mkdir(parents=True, exist_ok=True)
    (root / "03_MOC").mkdir(parents=True, exist_ok=True)
    (root / "05_Priklady").mkdir(parents=True, exist_ok=True)
    (root / "99_Prilohy" / "POVa_Calc").mkdir(parents=True, exist_ok=True)

    (root / "LaTeX Makra.md").write_text(
        "# Makra\n\n$$\n\\def\\vect#1{\\mathbf{#1}}\n$$\n", encoding="utf-8"
    )
    (root / "03_MOC" / "MOC - POVa.md").write_text(
        "---\ntyp: moc\npredmet: [POVa]\ntags: [moc]\n---\n\n# MOC - POVa\n- [[RANSAC]]\n",
        encoding="utf-8",
    )
    (root / "02_Koncepty" / "RANSAC.md").write_text(
        "---\n"
        "typ: koncept\n"
        "predmet: [POVa]\n"
        "status: prostudovano\n"
        "tags: [koncept]\n"
        "posledni_revize: 2026-12-01\n"
        "---\n\n"
        "# RANSAC\n\n"
        "## 1. Jadro konceptu\n"
        "Robustni odhad modelu pri pritomnosti outlieru.\n\n"
        "## Karticky (Anki)\n\n"
        "<!-- anki-id: pova-ransac-01 | tags: POVa, chytak -->\n"
        "**Q:** Kolik bodu potrebuje RANSAC pro odhad homografie s $p=0.99$?\n"
        "**A:** Minimalne 4 korespondence; pocet iteraci je $$N = \\frac{\\ln(1-p)}{\\ln(1-(1-\\varepsilon)^4)}$$.\n\n"
        "<!-- anki-id: pova-ransac-02 | type: cloze | tags: POVa, vzorec -->\n"
        "**C:** Homografie ma {{c1::8}} stupnu volnosti a vyzaduje {{c2::4}} body.\n\n"
        "<!-- anki-id: pova-ransac-skip | tags: POVa -->\n"
        "<!-- anki-skip -->\n"
        "**Q:** Preskocena karta?\n"
        "**A:** Ano.\n",
        encoding="utf-8",
    )


def _add_homografie_note(vault_dir: Path) -> Path:
    hom_path = vault_dir / "02_Koncepty" / "Homografie.md"
    hom_path.write_text(
        "---\n"
        "typ: koncept\n"
        "predmet: [POVa]\n"
        "status: prostudovano\n"
        "tags: [koncept]\n"
        "posledni_revize: 2026-12-01\n"
        "---\n\n"
        "# Homografie\n\n"
        "Projektivni transformace roviny odhadovana napr. pomoci [[RANSAC]].\n",
        encoding="utf-8",
    )
    return hom_path


class StudyHubTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.vault_dir = base / "data-sync" / "study-vault"
        self.data_dir = base / "data-sync" / "study-hub"
        self.work_dir = base / "data-nosync" / "study-hub-work"
        _init_test_vault(self.vault_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_split_rule_new_file_auto_commits_and_edit_stages_diff(self) -> None:
        def handler(ctx: ProviderContext) -> ProviderResult:
            calc_path = ctx.wt_path / "99_Prilohy" / "POVa_Calc" / "ransac_iters.py"
            calc_path.write_text(
                "import math\n"
                "n = math.ceil(math.log(1 - 0.99) / math.log(1 - (1 - 0.5) ** 4))\n"
                "assert n == 72\n"
                "print('N =', n)\n",
                encoding="utf-8",
            )
            new_ex = ctx.wt_path / "05_Priklady" / "POVa - RANSAC iterace.md"
            new_ex.write_text(
                "---\ntyp: priklad\npredmet: [POVa]\nstatus: zpracovano\ntags: [priklad]\n---\n\n"
                "# Vypocet RANSAC\n"
                "> Overeno skriptem: [ransac_iters.py](../99_Prilohy/POVa_Calc/ransac_iters.py)\n\n"
                "Navazuje na [[RANSAC]].\n",
                encoding="utf-8",
            )
            existing = ctx.wt_path / "02_Koncepty" / "RANSAC.md"
            existing.write_text(
                existing.read_text(encoding="utf-8") + "\n### Doplneni\nPri 50 % outlieru je N = 72.\n",
                encoding="utf-8",
            )
            return ProviderResult(summary="Added calc example and updated RANSAC", auditor_notes="Verified with Python")

        ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            providers_override={"agy": _MockProvider(handler)},
        )
        job = ctx.db.create_job(
            job_type="qa_calc",
            subject="POVa",
            title="RANSAC N=72",
            prompt="Spocitej N",
            provider="agy",
        )
        res_job = ctx.worker.run_job(job["id"])
        assert res_job is not None
        self.assertEqual(res_job["status"], "completed")

        # New files must be committed directly in /vault with status: rozpracovano enforced.
        new_note = self.vault_dir / "05_Priklady" / "POVa - RANSAC iterace.md"
        self.assertTrue(new_note.is_file())
        self.assertIn("status: rozpracovano", new_note.read_text(encoding="utf-8"))
        self.assertTrue((self.vault_dir / "99_Prilohy" / "POVa_Calc" / "ransac_iters.py").is_file())

        # Existing note MUST NOT be overwritten directly on disk; must sit in pending_diffs.
        ransac_on_disk = (self.vault_dir / "02_Koncepty" / "RANSAC.md").read_text(encoding="utf-8")
        self.assertNotIn("Pri 50 % outlieru", ransac_on_disk)

        diffs = ctx.db.list_diffs(status="pending")
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["file_path"], "02_Koncepty/RANSAC.md")
        self.assertIn("+Pri 50 % outlieru", diffs[0]["unified_diff"])

        # Ephemeral worktree inside /work/worktrees must be cleaned up.
        self.assertEqual(list((self.work_dir / "worktrees").iterdir()), [])

    def test_four_diff_review_actions(self) -> None:
        def handler(ctx: ProviderContext) -> ProviderResult:
            p = ctx.wt_path / "02_Koncepty" / "RANSAC.md"
            text = p.read_text(encoding="utf-8")
            if "OPRAVENO" in ctx.job["prompt"]:
                p.write_text(text + "\n### Reworked\nStrucna oprava.\n", encoding="utf-8")
            else:
                p.write_text(text + "\n### Draft\nPuvodni navrh.\n", encoding="utf-8")
            return ProviderResult(summary="ok", auditor_notes="audited")

        ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            providers_override={"agy": _MockProvider(handler)},
        )

        # 1. Rework action -> creates rework_diff job -> updates diff back to pending.
        j1 = ctx.db.create_job(job_type="qa_calc", subject="POVa", title="Edit 1", prompt="Initial", provider="agy")
        ctx.worker.run_job(j1["id"])
        diff = ctx.db.list_diffs(status="pending")[0]
        rework_res = ctx.vault.rework_diff(diff["id"], "Pridej sekci OPRAVENO")
        self.assertEqual(rework_res["diff"]["status"], "reworking")
        ctx.worker.run_job(rework_res["job"]["id"])
        refreshed = ctx.db.get_diff(diff["id"])
        assert refreshed is not None
        self.assertEqual(refreshed["status"], "pending")
        self.assertIn("Strucna oprava.", refreshed["proposed_content"])

        # 2. Approve action -> commits to vault.
        approved = ctx.vault.approve_diff(diff["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertIn("Strucna oprava.", (self.vault_dir / "02_Koncepty" / "RANSAC.md").read_text(encoding="utf-8"))

        # 3. Manual edit action -> rejects invalid YAML, accepts valid edit.
        j2 = ctx.db.create_job(job_type="qa_calc", subject="POVa", title="Edit 2", prompt="Initial", provider="agy")
        ctx.worker.run_job(j2["id"])
        diff2 = ctx.db.list_diffs(status="pending")[0]
        with self.assertRaises(ValueError):
            ctx.vault.manual_edit_diff(diff2["id"], "# Broken without frontmatter\n")
        self.assertNotIn("Broken without frontmatter", (self.vault_dir / "02_Koncepty" / "RANSAC.md").read_text(encoding="utf-8"))

        valid_manual = diff2["original_content"] + "\n### Rucni uprava\nOvereny detail.\n"
        edited = ctx.vault.manual_edit_diff(diff2["id"], valid_manual)
        self.assertEqual(edited["status"], "approved")
        self.assertIn("Rucni uprava", (self.vault_dir / "02_Koncepty" / "RANSAC.md").read_text(encoding="utf-8"))

        # 4. Reject action -> does not touch disk.
        j3 = ctx.db.create_job(job_type="qa_calc", subject="POVa", title="Edit 3", prompt="Initial", provider="agy")
        ctx.worker.run_job(j3["id"])
        diff3 = ctx.db.list_diffs(status="pending")[0]
        rejected = ctx.vault.reject_diff(diff3["id"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertNotIn("Puvodni navrh", (self.vault_dir / "02_Koncepty" / "RANSAC.md").read_text(encoding="utf-8"))

    def test_batch_approve_diffs(self) -> None:
        hom_path = _add_homografie_note(self.vault_dir)
        ransac_path = self.vault_dir / "02_Koncepty" / "RANSAC.md"
        ctx = create_context(vault_dir=self.vault_dir, data_dir=self.data_dir, work_dir=self.work_dir)
        ctx.vault.ensure_git_ready()

        ransac_orig = ransac_path.read_text(encoding="utf-8")
        hom_orig = hom_path.read_text(encoding="utf-8")

        def _stage(rel: str, orig: str, prop: str) -> dict:
            return ctx.db.create_diff(
                job_id=None,
                file_path=rel,
                original_content=orig,
                proposed_content=prop,
                unified_diff=compute_unified_diff(rel, orig, prop),
            )

        diff_a = _stage("02_Koncepty/RANSAC.md", ransac_orig, ransac_orig + "\n### Batch A\nValidni doplneni RANSAC.\n")
        diff_b = _stage("02_Koncepty/Homografie.md", hom_orig, hom_orig + "\n### Batch B\nValidni doplneni Homografie.\n")
        diff_c = _stage("02_Koncepty/RANSAC.md", ransac_orig, ransac_orig + "\n### Batch C\nKonfliktni navrh RANSAC.\n")
        diff_d = _stage("02_Koncepty/Homografie.md", hom_orig, "# Broken Homografie without YAML frontmatter\n")

        with self.assertRaises(ValueError):
            ctx.vault.approve_diffs_batch([])

        with self.assertRaises(KeyError):
            ctx.vault.approve_diffs_batch([99999])

        with self.assertRaises(ValueError):
            ctx.vault.approve_diffs_batch([diff_a["id"], diff_c["id"]])
        self.assertEqual(ctx.db.get_diff(diff_a["id"])["status"], "pending")  # type: ignore[index]
        self.assertEqual(ctx.db.get_diff(diff_c["id"])["status"], "pending")  # type: ignore[index]
        self.assertEqual(ransac_path.read_text(encoding="utf-8"), ransac_orig)
        self.assertEqual(hom_path.read_text(encoding="utf-8"), hom_orig)

        with self.assertRaises(ValueError):
            ctx.vault.approve_diffs_batch([diff_a["id"], diff_d["id"]])
        self.assertEqual(ransac_path.read_text(encoding="utf-8"), ransac_orig)
        self.assertEqual(hom_path.read_text(encoding="utf-8"), hom_orig)
        self.assertEqual(ctx.db.get_diff(diff_a["id"])["status"], "pending")  # type: ignore[index]
        self.assertEqual(ctx.db.get_diff(diff_d["id"])["status"], "pending")  # type: ignore[index]

        before_count = int(
            subprocess.run(
                ["git", "-C", str(self.vault_dir), "rev-list", "--count", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )

        res = ctx.vault.approve_diffs_batch([diff_a["id"], diff_b["id"], diff_a["id"]])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["ids"], [diff_a["id"], diff_b["id"]])
        self.assertEqual(ctx.db.get_diff(diff_a["id"])["status"], "approved")  # type: ignore[index]
        self.assertEqual(ctx.db.get_diff(diff_b["id"])["status"], "approved")  # type: ignore[index]
        self.assertIn("Validni doplneni RANSAC.", ransac_path.read_text(encoding="utf-8"))
        self.assertIn("Validni doplneni Homografie.", hom_path.read_text(encoding="utf-8"))

        after_count = int(
            subprocess.run(
                ["git", "-C", str(self.vault_dir), "rev-list", "--count", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )
        self.assertEqual(after_count, before_count + 1)

        last_subject = subprocess.run(
            ["git", "-C", str(self.vault_dir), "log", "-1", "--pretty=%s"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertIn("approve 2 study hub diffs", last_subject)

        git_status = subprocess.run(
            ["git", "-C", str(self.vault_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(git_status, "")

        with self.assertRaises(ValueError):
            ctx.vault.approve_diffs_batch([diff_a["id"]])

    def test_chat_distill_submission(self) -> None:
        ctx = create_context(vault_dir=self.vault_dir, data_dir=self.data_dir, work_dir=self.work_dir)
        orig = (self.vault_dir / "02_Koncepty" / "RANSAC.md").read_text(encoding="utf-8")
        res = ctx.vault.apply_distill_submission(
            subject="POVa",
            title="Distilled RANSAC check",
            target_path="02_Koncepty/RANSAC.md",
            content=orig + "\n> Ověřeno skriptem: [check_p.py](../99_Prilohy/POVa_Calc/check_p.py)\n",
            auditor_notes="Distilled from chat",
            calc_scripts=[{"path": "99_Prilohy/POVa_Calc/check_p.py", "content": "assert 2 + 2 == 4\nprint('ok')\n"}],
        )
        self.assertEqual(res["committed_files"], ["99_Prilohy/POVa_Calc/check_p.py"])
        self.assertEqual(len(res["staged_diffs"]), 1)
        self.assertEqual(res["staged_diffs"][0]["status"], "pending")

    def test_anki_parser_and_deterministic_apkg_export(self) -> None:
        cards = parse_vault_anki_cards(self.vault_dir, subject_filter="POVa")
        self.assertEqual([c.anki_id for c in cards], ["pova-ransac-01", "pova-ransac-02"])
        self.assertEqual(cards[0].card_type, "basic")
        self.assertEqual(cards[1].card_type, "cloze")

        counts = summarize_anki_subjects(self.vault_dir)
        self.assertEqual(counts, {"POVa": 2})

        apkg1, n1 = export_subject_apkg(self.vault_dir, "POVa", self.work_dir / "exports")
        self.assertEqual(n1, 2)
        self.assertTrue(apkg1.is_file())
        self.assertEqual(apkg1.parent, self.work_dir / "exports")

        with zipfile.ZipFile(apkg1, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("collection.anki2", names)
            with tempfile.TemporaryDirectory() as tmpdb:
                db_path = Path(zf.extract("collection.anki2", tmpdb))
                conn = sqlite3.connect(str(db_path))
                rows = conn.execute("SELECT guid, flds, tags FROM notes ORDER BY id").fetchall()
                card_rows = conn.execute("SELECT ord FROM cards ORDER BY id").fetchall()
                conn.close()

        self.assertEqual(len(rows), 2)
        self.assertEqual(len(card_rows), 3)  # 1 basic + 2 cloze cards (c1, c2)
        rows_by_guid = {r[0]: r[1] for r in rows}
        self.assertEqual(set(rows_by_guid.keys()), {c.guid for c in cards})
        self.assertIn(r"\(p=0.99\)", rows_by_guid[cards[0].guid])
        self.assertIn(r"\[N =", rows_by_guid[cards[0].guid])

        # Re-exporting preserves identical GUIDs so AnkiDroid flags/history are untouched.
        apkg2, _ = export_subject_apkg(self.vault_dir, "POVa", self.work_dir / "exports")
        with zipfile.ZipFile(apkg2, "r") as zf2, tempfile.TemporaryDirectory() as tmpdb2:
            db2 = Path(zf2.extract("collection.anki2", tmpdb2))
            conn2 = sqlite3.connect(str(db2))
            guids2 = {r[0] for r in conn2.execute("SELECT guid FROM notes").fetchall()}
            conn2.close()
        self.assertEqual(guids2, set(rows_by_guid.keys()))

    def test_drain_window_and_quota_fallback(self) -> None:
        self.assertTrue(is_within_drain_window("22:00-07:00", datetime(2026, 12, 9, 23, 30)))
        self.assertTrue(is_within_drain_window("22:00-07:00", datetime(2026, 12, 9, 5, 15)))
        self.assertFalse(is_within_drain_window("22:00-07:00", datetime(2026, 12, 9, 14, 0)))

        def quota_fail(_ctx: ProviderContext) -> ProviderResult:
            raise QuotaOrAuthError("5-day quota exhausted")

        def gemini_ok(ctx: ProviderContext) -> ProviderResult:
            (ctx.wt_path / "05_Priklady" / "POVa - Fallback.md").write_text(
                "---\ntyp: priklad\npredmet: [POVa]\nstatus: zpracovano\ntags: [priklad]\n---\n\n# Fallback\n[[RANSAC]]\n",
                encoding="utf-8",
            )
            return ProviderResult(summary="fallback ok", auditor_notes="ok")

        ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            providers_override={"agy": _MockProvider(quota_fail), "gemini-api": _MockProvider(gemini_ok)},
        )

        # Without fallback -> paused_quota
        j_pause = ctx.db.create_job(
            job_type="qa_calc", subject="POVa", title="Pause test", prompt="x", provider="agy", allow_api_fallback=False
        )
        res_pause = ctx.worker.run_job(j_pause["id"])
        assert res_pause is not None
        self.assertEqual(res_pause["status"], "paused_quota")

        # With fallback -> switches to gemini-api and completes
        j_fb = ctx.db.create_job(
            job_type="qa_calc", subject="POVa", title="Fallback test", prompt="x", provider="agy", allow_api_fallback=True
        )
        res_fb = ctx.worker.run_job(j_fb["id"])
        assert res_fb is not None
        self.assertEqual(res_fb["status"], "completed")
        self.assertEqual(res_fb["provider"], "gemini-api")

    def test_validator_catches_broken_calc_and_anki_errors(self) -> None:
        # 1. Failing calc script
        bad_py = self.vault_dir / "99_Prilohy" / "POVa_Calc" / "bad_calc.py"
        bad_py.write_text("assert 1 == 2\n", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(self.vault_dir / "scripts" / "validate_notes.py"), "--root", str(self.vault_dir), "--verify-calc"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("bad_calc.py", proc.stdout)
        bad_py.unlink()

        # 2. Duplicate anki-id + missing .py link
        dup_note = self.vault_dir / "05_Priklady" / "Broken.md"
        dup_note.write_text(
            "---\ntyp: priklad\npredmet: [POVa]\nstatus: rozpracovano\ntags: [priklad]\n---\n\n"
            "[missing.py](../99_Prilohy/POVa_Calc/missing.py)\n\n"
            "<!-- anki-id: pova-ransac-01 -->\n"
            "**Q:** Duplicate?\n"
            "**A:** Yes.\n",
            encoding="utf-8",
        )
        proc2 = subprocess.run(
            [sys.executable, str(self.vault_dir / "scripts" / "validate_notes.py"), "--root", str(self.vault_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc2.returncode, 0)
        self.assertIn("missing linked Python calc script", proc2.stdout)
        self.assertIn("duplicate anki-id 'pova-ransac-01'", proc2.stdout)

    def test_agy_usage_model_selection_and_nosync_symlinks(self) -> None:
        tsv_low_gemini = (
            "Gemini Models\tWeekly Limit Remaining\t56%\t2026-12-14T15:41:11Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t3%\t2026-12-09T20:28:33Z\n"
            "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
            "Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n"
        )
        u_low = parse_agy_usage(tsv_low_gemini)
        self.assertEqual(u_low["gemini_5h_pct"], 3)
        self.assertEqual(u_low["gemini_weekly_pct"], 56)
        self.assertEqual(u_low["claude_5h_pct"], 100)
        self.assertEqual(u_low["claude_weekly_pct"], 100)
        self.assertEqual(select_agy_model("auto", u_low), "claude-sonnet-5-5-high")
        self.assertEqual(select_agy_model("gemini-4-hydrogen-high", u_low), "gemini-4-hydrogen-high")

        u_ok = parse_agy_usage(tsv_low_gemini.replace("\t3%\t", "\t95%\t"))
        self.assertEqual(select_agy_model("auto", u_ok), "gemini-4-neon-high")

        home_dir = self.data_dir / "home"
        cli_dir = home_dir / ".gemini" / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        (cli_dir / "antigravity-oauth-token").write_text("secret-placeholder", encoding="utf-8")
        (cli_dir / "log").mkdir(parents=True, exist_ok=True)
        (cli_dir / "log" / "cli.log").write_text("old-log", encoding="utf-8")

        ensure_agy_nosync_links(home_dir, self.work_dir)
        self.assertTrue((cli_dir / "antigravity-oauth-token").is_file())
        self.assertFalse((cli_dir / "antigravity-oauth-token").is_symlink())
        for sub in AGY_RUNTIME_SUBDIRS:
            link_path = cli_dir / sub
            self.assertTrue(link_path.is_symlink(), f"{sub} must be a symlink")
            self.assertEqual(os.readlink(link_path), str(self.work_dir / "agy-runtime" / sub))
        self.assertEqual((self.work_dir / "agy-runtime" / "log" / "cli.log").read_text(encoding="utf-8"), "old-log")

    def test_agy_cli_provider_flags_and_stream_json_parsing(self) -> None:
        recorded_cmds: list[list[str]] = []
        ndjson_lines = [
            '{"event":"init","conversation_id":"c1","init":{"cwd":"/work","permission_mode":"bypass-permissions"}}\n',
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"user_input"}}\n',
            '{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"Updated "}}\n',
            '{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"note.","usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}}\n',
            '{"event":"result","result":{"status":"SUCCESS","response":"Updated note.","duration_seconds":1.2,"num_turns":1}}\n',
        ]

        class _FakePopen:
            def __init__(self, cmd, **_kwargs):
                recorded_cmds.append(cmd)
                self.stdout = iter(ndjson_lines)

            def wait(self) -> int:
                return 0

        logs: list[str] = []
        ctx_obj = ProviderContext(
            job={"job_type": "qa_calc", "subject": "POVa", "title": "Test", "prompt": "Check"},
            wt_path=self.vault_dir,
        )
        with (
            mock.patch("app.providers.shutil.which", return_value="/usr/local/bin/agy"),
            mock.patch("app.providers.parse_agy_usage", return_value={"gemini_5h_pct": 95, "gemini_weekly_pct": 51, "claude_5h_pct": 100, "claude_weekly_pct": 50}),
            mock.patch("app.providers.subprocess.Popen", side_effect=_FakePopen),
        ):
            res = AgyCliProvider(model="auto").run(ctx_obj, logs.append)

        self.assertEqual(len(recorded_cmds), 2)
        for cmd in recorded_cmds:
            self.assertIn("--dangerously-skip-permissions", cmd)
            self.assertIn("--output-format", cmd)
            self.assertIn("stream-json", cmd)
            self.assertIn("--model", cmd)
            self.assertIn("gemini-4-neon-high", cmd)
        self.assertEqual(res.summary, "Updated note.")
        self.assertTrue(any("[agy:result] status=SUCCESS" in line for line in logs))
        self.assertTrue(any("[agy:tokens] in=10 out=5 total=15" in line for line in logs))

    def test_null_byte_sanitization_and_multi_attachments(self) -> None:
        # 1. Legacy SQLite migration compatibility (DB without attachment_paths_json).
        legacy_db = self.data_dir / "legacy_study_hub.db"
        legacy_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                job_type TEXT NOT NULL,
                subject TEXT NOT NULL,
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                provider TEXT NOT NULL,
                schedule_mode TEXT NOT NULL DEFAULT 'immediate',
                allow_api_fallback INTEGER NOT NULL DEFAULT 0,
                attachment_path TEXT NOT NULL DEFAULT '',
                target_path TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued',
                logs TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                result_summary TEXT NOT NULL DEFAULT '',
                created_files_json TEXT NOT NULL DEFAULT '[]'
            );
            INSERT INTO jobs(created_at, updated_at, job_type, subject, title, prompt, provider, attachment_path)
            VALUES ('2026-12-13T00:00:00Z', '2026-12-13T00:00:00Z', 'ingest_pdf', 'PSO', 'Old', 'Prompt', 'agy', '/work/uploads/0123456789_old.pdf');
            """
        )
        conn.commit()
        conn.close()

        migrated_db = StudyDatabase(legacy_db)
        old_job = migrated_db.get_job(1)
        assert old_job is not None
        self.assertEqual(old_job["attachment_paths"], ["/work/uploads/0123456789_old.pdf"])
        self.assertEqual(old_job["attachment_names"], ["old.pdf"])

        # 2. Multi-file staging + PDF NUL/\x01 byte sanitization inside StudyWorker.
        uploads_dir = self.work_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        pdf_up = uploads_dir / "aaaaaaaaaa_cv3.pdf"
        png_up = uploads_dir / "bbbbbbbbbb_board.png"
        txt_up = uploads_dir / "cccccccccc_notes.txt"
        pdf_up.write_bytes(b"%PDF-1.4\n%stub\n")
        png_up.write_bytes(b"\x89PNG\r\n\x1a\n")
        txt_up.write_text("Poznamka\x00 s kontrolnim \x01znakem.\n", encoding="utf-8")

        captured: dict[str, object] = {}

        class _FakePage:
            def __init__(self, content: str):
                self._content = content

            def get_text(self, mode: str = "text") -> str:
                return self._content

        class _FakeDoc:
            def __init__(self, pages: list[_FakePage]):
                self._pages = pages
                self.closed = False

            def __len__(self) -> int:
                return len(self._pages)

            def __iter__(self):
                return iter(self._pages)

            def close(self) -> None:
                self.closed = True

        fake_fitz = mock.Mock()
        fake_fitz.open.return_value = _FakeDoc(
            [_FakePage("Vysledky:\n5. p(A) =\n\x00 1\n6\n\x012\n")]
        )

        def capture_handler(ctx: ProviderContext) -> ProviderResult:
            captured["extracted_text"] = ctx.extracted_text
            captured["attachment_files"] = [Path(p) for p in ctx.attachment_files]
            captured["image_paths"] = [Path(p) for p in ctx.image_paths]
            captured["tmp_job_dir"] = ctx.tmp_job_dir
            captured["has_extracted_file"] = bool(
                ctx.tmp_job_dir and (ctx.tmp_job_dir / "extracted_input.txt").is_file()
            )
            return ProviderResult(summary="Captured multi-attachments", auditor_notes="ok")

        ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            providers_override={"agy": _MockProvider(capture_handler)},
        )
        job = ctx.db.create_job(
            job_type="ingest_pdf",
            subject="PSO",
            title="PSO cv3 multi",
            prompt="Sjednot cviceni\x00",
            provider="agy",
            attachment_paths=[str(pdf_up), str(png_up), str(txt_up)],
        )
        with mock.patch("app.worker.fitz", fake_fitz):
            res_job = ctx.worker.run_job(job["id"])

        assert res_job is not None
        self.assertEqual(res_job["status"], "completed")
        ext_text = str(captured["extracted_text"])
        self.assertNotIn("\x00", ext_text)
        self.assertNotIn("\x01", ext_text)
        self.assertIn("cv3.pdf", ext_text)
        self.assertIn("Poznamka s kontrolnim znakem.", ext_text)
        self.assertEqual(len(captured["attachment_files"]), 3)  # type: ignore[arg-type]
        self.assertEqual(len(captured["image_paths"]), 1)  # type: ignore[arg-type]
        self.assertTrue(captured["has_extracted_file"])

        # 3. AgyCliProvider strips NUL bytes, passes --add-dir, and overflows >90 KiB prompts to file.
        with tempfile.TemporaryDirectory() as tmpdir_raw:
            tmp_job = Path(tmpdir_raw)
            att_dir = tmp_job / "attachments"
            att_dir.mkdir(parents=True, exist_ok=True)
            staged_pdf = att_dir / "01_cv3.pdf"
            staged_pdf.write_bytes(b"%PDF-1.4\n")

            recorded_cmds: list[list[str]] = []

            class _FakePopen:
                def __init__(self, cmd, **_kwargs):
                    recorded_cmds.append(cmd)
                    self.stdout = iter(['{"event":"result","result":{"status":"SUCCESS","response":"OK"}}\n'])

                def wait(self) -> int:
                    return 0

            big_text = "A" * 95_000 + "\x00\x01"
            cli_ctx = ProviderContext(
                job={"job_type": "ingest_pdf", "subject": "PSO", "title": "CLI\x00", "prompt": "P" * 95_000 + "\x00\x01"},
                wt_path=self.vault_dir,
                extracted_text=big_text,
                attachment_files=[staged_pdf],
                tmp_job_dir=tmp_job,
            )
            cli_logs: list[str] = []
            with (
                mock.patch("app.providers.shutil.which", return_value="/usr/local/bin/agy"),
                mock.patch("app.providers.parse_agy_usage", return_value={"gemini_5h_pct": 90, "gemini_weekly_pct": 50}),
                mock.patch("app.providers.subprocess.Popen", side_effect=_FakePopen),
            ):
                AgyCliProvider(model="auto").run(cli_ctx, cli_logs.append)

            self.assertEqual(len(recorded_cmds), 2)
            for cmd in recorded_cmds:
                self.assertTrue(all("\x00" not in part and "\x01" not in part for part in cmd))
                idx_dir = cmd.index("--add-dir")
                self.assertEqual(cmd[idx_dir + 1], str(tmp_job))
            p_arg = recorded_cmds[0][recorded_cmds[0].index("-p") + 1]
            self.assertLess(len(p_arg.encode("utf-8")), 90_000)
            self.assertTrue((tmp_job / "prompt_overflow.txt").is_file())
            self.assertNotIn("\x00", (tmp_job / "prompt_overflow.txt").read_text(encoding="utf-8"))

    def test_optional_cheat_sheet_discovery_prompt_injection_and_diff_review(self) -> None:
        # 1. Default vault without 04_Zkouska -> empty discovery and unchanged prompts.
        self.assertEqual(discover_cheat_sheets(self.vault_dir), {})
        self.assertEqual(load_subject_cheat_sheet(self.vault_dir, "POVa"), ("", ""))

        empty_ctx = ProviderContext(
            job={"job_type": "qa_calc", "subject": "POVa", "title": "T", "prompt": "P"},
            wt_path=self.vault_dir,
        )
        self.assertNotIn("Active Exam Cheat Sheet", _pass1_instructions(empty_ctx))
        self.assertNotIn("CHEAT SHEET ANKI AUDIT", _pass2_auditor_instructions(empty_ctx))

        # 2. Add optional typ: tahak for PSO (no status required) and link from MOC - PSO.
        (self.vault_dir / "04_Zkouska").mkdir(parents=True, exist_ok=True)
        cs_rel = "04_Zkouska/PSO - Tahák.md"
        cs_content = (
            "---\n"
            "typ: tahak\n"
            "predmet: [PSO]\n"
            "nazev: PSO - Zkouskovy tahak\n"
            "povoleno: Vzorce a tabulky\n"
            "zakazano: Postupy vypoctu\n"
            "tags: [zkouska, tahak, pso]\n"
            "---\n\n"
            "# PSO Tahak\n\n"
            "$f(k) = \\binom{n}{k} p^k (1-p)^{n-k}$\n"
        )
        (self.vault_dir / cs_rel).write_text(cs_content, encoding="utf-8")
        (self.vault_dir / "03_MOC" / "MOC - PSO.md").write_text(
            "---\ntyp: moc\npredmet: [PSO]\ntags: [moc]\n---\n\n# MOC - PSO\n- [[PSO - Tahák]]\n",
            encoding="utf-8",
        )

        # Validator passes with 0 errors and 0 orphan warnings.
        proc = subprocess.run(
            [
                sys.executable,
                str(self.vault_dir / "scripts" / "validate_notes.py"),
                "--root",
                str(self.vault_dir),
                "--strict-warnings",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        # 3. Run jobs for POVa (no cheat sheet) and PSO (active cheat sheet + diff review on edit).
        captured_by_subj: dict[str, ProviderContext] = {}

        def handler(ctx: ProviderContext) -> ProviderResult:
            captured_by_subj[ctx.job["subject"]] = ctx
            if ctx.job["subject"].lower() == "pso":
                cs_file = ctx.wt_path / cs_rel
                cs_file.write_text(cs_file.read_text(encoding="utf-8") + "\n$E[X] = np$\n", encoding="utf-8")
            return ProviderResult(summary="ok", auditor_notes="checked")

        hub_ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            providers_override={"agy": _MockProvider(handler)},
        )

        j_pova = hub_ctx.db.create_job(job_type="qa_calc", subject="POVa", title="POVa check", prompt="P", provider="agy")
        res_pova = hub_ctx.worker.run_job(j_pova["id"])
        assert res_pova is not None
        self.assertEqual(res_pova["status"], "completed")
        self.assertEqual(captured_by_subj["POVa"].cheat_sheet_path, "")
        self.assertEqual(captured_by_subj["POVa"].cheat_sheet_content, "")
        self.assertNotIn("Active exam cheat sheet detected", res_pova["logs"])

        j_pso = hub_ctx.db.create_job(job_type="qa_calc", subject="pso", title="PSO check", prompt="P", provider="agy")
        res_pso = hub_ctx.worker.run_job(j_pso["id"])
        assert res_pso is not None
        self.assertEqual(res_pso["status"], "completed")
        pso_ctx = captured_by_subj["pso"]
        self.assertEqual(pso_ctx.cheat_sheet_path, cs_rel)
        self.assertIn("\\binom{n}{k}", pso_ctx.cheat_sheet_content)
        self.assertIn(f"[prep] Active exam cheat sheet detected: {cs_rel}", res_pso["logs"])

        p1 = _pass1_instructions(pso_ctx)
        p2 = _pass2_auditor_instructions(pso_ctx, "draft")
        self.assertIn("Active Exam Cheat Sheet for pso", p1)
        self.assertIn("do NOT restrict length", p1)
        self.assertNotIn("1x A4", p1)
        self.assertIn("CHEAT SHEET ANKI AUDIT", p2)

        # Cheat sheet edit staged into Diff Review instead of overwriting /vault directly.
        self.assertNotIn("E[X] = np", (self.vault_dir / cs_rel).read_text(encoding="utf-8"))
        diffs = hub_ctx.db.list_diffs(status="pending")
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["file_path"], cs_rel)

    def test_anki_skip_for_shared_subject_and_skip_reason(self) -> None:
        (self.vault_dir / "02_Koncepty" / "Bayes.md").write_text(
            "---\n"
            "typ: koncept\n"
            "predmet: [PSO, POVa]\n"
            "status: prostudovano\n"
            "tags: [koncept]\n"
            "posledni_revize: 2026-12-13\n"
            "---\n\n"
            "# Bayes\n\n"
            "## Karticky (Anki)\n\n"
            "<!-- anki-id: shared-bayes-01 | type: cloze | tags: POVa, PSO, vzorec | skip-for: PSO -->\n"
            "**C:** Bayesuv vzorec: {{c1::$P(H|A)$}}.\n\n"
            "<!-- anki-id: shared-bayes-02 | tags: POVa, PSO, chytak -->\n"
            "**Q:** Co je inverse fallacy?\n"
            "**A:** Zamena P(A|B) a P(B|A).\n\n"
            "<!-- anki-id: shared-bayes-03 | tags: POVa, PSO -->\n"
            "<!-- anki-skip: tahak -->\n"
            "**Q:** Docasne preskocena?\n"
            "**A:** Ano.\n",
            encoding="utf-8",
        )

        counts = summarize_anki_subjects(self.vault_dir)
        self.assertEqual(counts, {"POVa": 4, "PSO": 1})

        pova_cards = parse_vault_anki_cards(self.vault_dir, subject_filter="POVa")
        self.assertIn("shared-bayes-01", [c.anki_id for c in pova_cards])
        self.assertIn("shared-bayes-02", [c.anki_id for c in pova_cards])
        self.assertNotIn("shared-bayes-03", [c.anki_id for c in pova_cards])

        pso_cards = parse_vault_anki_cards(self.vault_dir, subject_filter="PSO")
        self.assertEqual([c.anki_id for c in pso_cards], ["shared-bayes-02"])

        apkg_pso, n_pso = export_subject_apkg(self.vault_dir, "PSO", self.work_dir / "exports")
        self.assertEqual(n_pso, 1)
        self.assertTrue(apkg_pso.is_file())

        # Empty skip-for metadata must fail validation.
        (self.vault_dir / "05_Priklady" / "BadSkipFor.md").write_text(
            "---\ntyp: priklad\npredmet: [PSO]\nstatus: rozpracovano\ntags: [priklad]\n---\n\n"
            "<!-- anki-id: pso-bad-skip | skip-for: -->\n"
            "**Q:** Bad?\n"
            "**A:** Yes.\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(self.vault_dir / "scripts" / "validate_notes.py"), "--root", str(self.vault_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("empty 'skip-for:' metadata", proc.stdout)

    def test_two_horizon_quota_reserve_5h_windows_and_daytime_sprints(self) -> None:
        # 1. Exact remaining 5h window calculations.
        self.assertAlmostEqual(
            compute_remaining_5h_windows(
                hours_to_weekly_reset=10.0,
                is_5h_active=False,
                hours_to_5h_reset=0.0,
                five_hour_pct=100,
            ),
            2.0,
        )
        self.assertAlmostEqual(
            compute_remaining_5h_windows(
                hours_to_weekly_reset=7.0,
                is_5h_active=False,
                hours_to_5h_reset=0.0,
                five_hour_pct=100,
            ),
            2.0,
        )
        self.assertAlmostEqual(
            compute_remaining_5h_windows(
                hours_to_weekly_reset=5.75,
                is_5h_active=False,
                hours_to_5h_reset=0.0,
                five_hour_pct=100,
            ),
            1.5,
        )

        settings = {
            "agy_model": "auto",
            "agy_active_window": "08:00-22:00",
            "agy_daytime_5h_reserve_pct": "30",
            "agy_5h_reset_anchor": "09:00",
            "agy_pre_reset_5h_minutes": "60",
            "agy_pre_reset_5h_floor_pct": "15",
            "agy_weekly_daily_reserve_pct": "7.0",
            "agy_weekly_extra_buffer_days": "1.0",
            "agy_weekly_burn_per_5h_pct": "22.0",
            "agy_pre_reset_weekly_minutes": "120",
        }

        # 2. Linear + extra-day constant buffer protects early-week user quota even at night!
        # 5 days left -> reserve = 7 * (5 + 1) = 42%. At 38% weekly remaining, drain MUST be blocked.
        now_night = datetime(2026, 12, 13, 22, 30)  # CET = UTC+1 -> 21:30Z
        usage_tight_wk = {
            "gemini_weekly_pct": 38,
            "gemini_weekly_reset": "2026-12-18T21:30:00Z",
            "gemini_5h_pct": 95,
            "gemini_5h_reset": "2026-12-14T01:30:00Z",
            "claude_weekly_pct": 35,
            "claude_weekly_reset": "2026-12-18T21:30:00Z",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        dec_tight = evaluate_agy_schedule(usage_tight_wk, settings, now=now_night)
        self.assertFalse(dec_tight.can_drain)
        self.assertEqual(dec_tight.pools["gemini"].reason, "weekly_reserve_protected")

        # 3. Daytime protection vs 1-hour pre-5h-reset sprint (14:00 local = 13:00Z).
        now_day = datetime(2026, 12, 14, 14, 0)
        usage_day_normal = {
            "gemini_weekly_pct": 55,
            "gemini_weekly_reset": "2026-12-16T13:00:00Z",  # 2 days left -> reserve = 7*(2+1) = 21%
            "gemini_5h_pct": 70,
            "gemini_5h_reset": "2026-12-14T16:30:00Z",  # 3.5h left (> 60 min) -> protected
            "claude_weekly_pct": 20,
            "claude_weekly_reset": "2026-12-17T13:00:00Z",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        dec_day_block = evaluate_agy_schedule(usage_day_normal, settings, now=now_day)
        self.assertFalse(dec_day_block.can_drain)
        self.assertEqual(dec_day_block.pools["gemini"].reason, "active_hours_protected")

        # Move 5h reset to 40 minutes away (13:40Z) -> daytime 5h pre-reset sprint engages down to 15% floor!
        usage_day_sprint = {**usage_day_normal, "gemini_5h_reset": "2026-12-14T13:40:00Z"}
        dec_day_sprint = evaluate_agy_schedule(usage_day_sprint, settings, now=now_day)
        self.assertTrue(dec_day_sprint.can_drain)
        self.assertEqual(dec_day_sprint.recommended_drain_pool, "gemini")
        self.assertEqual(dec_day_sprint.reason, "daytime_5h_pre_reset")
        self.assertEqual(dec_day_sprint.pools["gemini"].min_5h_floor_pct, 15)

        # Once 5h drops to 15%, daytime sprint stops to keep emergency interactive cushion.
        dec_day_floor = evaluate_agy_schedule({**usage_day_sprint, "gemini_5h_pct": 15}, settings, now=now_day)
        self.assertFalse(dec_day_floor.can_drain)
        self.assertEqual(dec_day_floor.pools["gemini"].reason, "daytime_5h_floor_reached")

        # 4. Multi-5h-window burn pacing catch-up during daytime when weekly balance is high relative to remaining 5h windows.
        usage_catchup = {
            "gemini_weekly_pct": 72,
            "gemini_weekly_reset": "2026-12-15T04:00:00Z",  # 15h left (~3 windows), 72/3 = 24% > 65% of 22%
            "gemini_5h_pct": 85,
            "gemini_5h_reset": "2026-12-14T16:30:00Z",  # 3.5h left, NOT in 1h pre-reset
            "claude_weekly_pct": 10,
            "claude_weekly_reset": "2026-12-18T13:00:00Z",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        dec_catchup = evaluate_agy_schedule(usage_catchup, settings, now=now_day)
        self.assertTrue(dec_catchup.can_drain)
        self.assertEqual(dec_catchup.reason, "multi_5h_window_catchup")

        # 5. Pool-aware selection: Gemini has fresh week (95%, 6 days left), Claude has 35% expiring in 50 minutes!
        usage_claude_expiring = {
            "gemini_weekly_pct": 95,
            "gemini_weekly_reset": "2026-12-20T13:00:00Z",
            "gemini_5h_pct": 100,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 35,
            "claude_weekly_reset": "2026-12-14T13:50:00Z",  # 50 min left!
            "claude_5h_pct": 80,
            "claude_5h_reset": "2026-12-14T14:30:00Z",
        }
        dec_claude = evaluate_agy_schedule(usage_claude_expiring, settings, now=now_day)
        self.assertTrue(dec_claude.can_drain)
        self.assertEqual(dec_claude.recommended_drain_pool, "claude")
        self.assertEqual(dec_claude.recommended_drain_model, "claude-sonnet-5-5-high")
        self.assertEqual(dec_claude.reason, "weekly_pre_reset_sprint")

    def test_morning_5h_reset_anchor_phase_alignment(self) -> None:
        settings = {
            "agy_model": "auto",
            "agy_active_window": "08:00-22:00",
            "agy_daytime_5h_reserve_pct": "30",
            "agy_5h_reset_anchor": "09:00",
            "agy_pre_reset_5h_minutes": "60",
            "agy_pre_reset_5h_floor_pct": "15",
            "agy_weekly_daily_reserve_pct": "7.0",
            "agy_weekly_extra_buffer_days": "1.0",
            "agy_weekly_burn_per_5h_pct": "22.0",
            "agy_pre_reset_weekly_minutes": "120",
            "agy_conserve_claude": "1",
        }
        base_usage = {
            "gemini_weekly_pct": 80,
            "gemini_weekly_reset": "2026-12-18T12:00:00Z",
            "gemini_5h_pct": 100,
            "gemini_5h_reset": "",
            "claude_weekly_pct": 80,
            "claude_weekly_reset": "2026-12-18T12:00:00Z",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }

        # 22:15 local -> 10.75h before 09:00 anchor -> starts deep night cycle #1 (floor 5%).
        d_2215 = evaluate_agy_schedule(base_usage, settings, now=datetime(2026, 12, 13, 22, 15))
        self.assertTrue(d_2215.can_drain)
        self.assertEqual(d_2215.pools["gemini"].min_5h_floor_pct, 5)

        # 03:20 local (after night cycle #1 reset to 100% idle) -> 5.67h before 09:00 -> waits for 04:00 anchor!
        d_0320 = evaluate_agy_schedule(base_usage, settings, now=datetime(2026, 12, 14, 3, 20))
        self.assertFalse(d_0320.can_drain)
        self.assertEqual(d_0320.pools["gemini"].reason, "waiting_for_5h_anchor")

        # 04:00 local -> 5.0h before 09:00 -> fires morning_5h_anchor, capping at 30% reserve!
        d_0400 = evaluate_agy_schedule(base_usage, settings, now=datetime(2026, 12, 14, 4, 0))
        self.assertTrue(d_0400.can_drain)
        self.assertTrue(d_0400.is_anchor_trigger)
        self.assertEqual(d_0400.reason, "morning_5h_anchor")
        self.assertEqual(d_0400.pools["gemini"].min_5h_floor_pct, 30)

        # 05:30 local -> active window resetting at 09:00 local (08:00Z), 5h reached 30% -> holds 30%!
        anchored_30 = {**base_usage, "gemini_5h_pct": 30, "gemini_5h_reset": "2026-12-14T08:00:00Z"}
        d_0530 = evaluate_agy_schedule(anchored_30, settings, now=datetime(2026, 12, 14, 5, 30))
        self.assertFalse(d_0530.can_drain)
        self.assertEqual(d_0530.pools["gemini"].reason, "morning_5h_reserve_reached")

        # 08:30 local (inside active window, 30 min before 09:00 anchor reset) -> preserves 30% for user morning start!
        d_0830 = evaluate_agy_schedule(anchored_30, settings, now=datetime(2026, 12, 14, 8, 30))
        self.assertFalse(d_0830.can_drain)
        self.assertEqual(d_0830.pools["gemini"].min_5h_floor_pct, 30)

    def test_paused_quota_auto_revival_and_four_tier_idle_cascade(self) -> None:
        # Add a PSO note and an unprocessed 00_Inbox markdown note.
        (self.vault_dir / "03_MOC" / "MOC - PSO.md").write_text(
            "---\ntyp: moc\npredmet: [PSO]\ntags: [moc]\n---\n\n# MOC - PSO\n- [[Rozptyl]]\n",
            encoding="utf-8",
        )
        (self.vault_dir / "02_Koncepty" / "Rozptyl.md").write_text(
            "---\ntyp: koncept\npredmet: [PSO]\nstatus: rozpracovano\ntags: [koncept]\nposledni_revize: 2026-12-01\n---\n\n"
            "# Rozptyl\n\nStredni kvadraticka odchylka.\n",
            encoding="utf-8",
        )
        (self.vault_dir / "00_Inbox").mkdir(parents=True, exist_ok=True)
        inbox_md = self.vault_dir / "00_Inbox" / "POVa_poznamka.md"
        inbox_md.write_text("---\npredmet: [POVa]\n---\nRychla poznamka o epipolarni geometrii.\n", encoding="utf-8")

        live_usage = {
            "gemini_weekly_pct": 85,
            "gemini_weekly_reset": "2026-12-18T12:00:00Z",
            "gemini_5h_pct": 90,
            "gemini_5h_reset": "2026-12-13T23:00:00Z",
            "claude_weekly_pct": 80,
            "claude_weekly_reset": "2026-12-18T12:00:00Z",
            "claude_5h_pct": 100,
            "claude_5h_reset": "",
        }
        executed_types: list[tuple[str, str]] = []
        fail_once = {"flag": True}

        def note_handler(ctx: ProviderContext) -> ProviderResult:
            jtype = ctx.job["job_type"]
            executed_types.append((jtype, ctx.job["subject"]))
            if jtype == "qa_calc" and fail_once["flag"]:
                fail_once["flag"] = False
                raise QuotaOrAuthError("5h limit exhausted")
            if jtype == "auto_inbox":
                (ctx.wt_path / "05_Priklady" / "POVa - Epipolarni zapis.md").write_text(
                    "---\ntyp: priklad\npredmet: [POVa]\nstatus: rozpracovano\ntags: [priklad]\n---\n\n"
                    "# Epipolarni zapis\nNavazuje na [[RANSAC]].\n",
                    encoding="utf-8",
                )
                (ctx.wt_path / "00_Inbox" / "POVa_poznamka.md").unlink()
                return ProviderResult(summary="Triaged inbox", auditor_notes="clean")
            # For auto_note_audit, leave clean note untouched (zero noise).
            return ProviderResult(summary="Note verified clean", auditor_notes="no issues")

        ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            providers_override={"agy": _MockProvider(handler=note_handler)},
            usage_fetcher=lambda: dict(live_usage),
        )
        # Restrict active subjects strictly to POVa (PSO must NOT be auto-audited) and disable sandbox for this cascade part.
        ctx.db.set_settings_bulk({"active_subjects": "POVa", "sandbox_enabled": "0"})

        # 1. User job pauses on quota, stays paused before reset/cooldown, then auto-revives once 5h reset passes!
        user_job = ctx.db.create_job(
            job_type="qa_calc",
            subject="POVa",
            title="User task",
            prompt="Compute",
            provider="agy",
            schedule_mode="drain",
        )
        ctx.worker.process_once(now=datetime(2026, 12, 13, 22, 30))
        paused = ctx.db.get_job(user_job["id"])
        assert paused is not None
        self.assertEqual(paused["status"], "paused_quota")

        # 2 minutes later (before 23:00Z reset and <15m cooldown) -> not revived yet; idle work runs 00_Inbox first!
        ctx.db.update_job(
            user_job["id"],
            quota_snapshot={
                "paused_at": "2026-12-13T21:30:00Z",
                "gemini_5h_reset": "2026-12-13T23:00:00Z",
            },
        )
        ctx.worker.process_once(now=datetime(2026, 12, 13, 22, 32))
        self.assertEqual(ctx.db.get_job(user_job["id"])["status"], "paused_quota")  # type: ignore[index]
        self.assertIn(("auto_inbox", "POVa"), executed_types)
        self.assertTrue((self.vault_dir / "05_Priklady" / "POVa - Epipolarni zapis.md").is_file())

        # Inbox file removal is staged safely in pending_diffs (still on disk until approved!).
        self.assertTrue(inbox_md.is_file())
        inbox_diffs = [d for d in ctx.db.list_diffs(status="pending") if d["file_path"] == "00_Inbox/POVa_poznamka.md"]
        self.assertEqual(len(inbox_diffs), 1)
        ctx.vault.approve_diff(inbox_diffs[0]["id"])
        self.assertFalse(inbox_md.is_file())

        # Advance past 23:00Z reset (00:10 local = 23:10Z) -> paused user job auto-revives and completes!
        live_usage["gemini_5h_reset"] = "2026-12-14T04:10:00Z"
        ctx.worker.process_once(now=datetime(2026, 12, 14, 0, 10))
        self.assertEqual(ctx.db.get_job(user_job["id"])["status"], "completed")  # type: ignore[index]

        # Next idle drain cycles audit untouched POVa notes ONLY (RANSAC.md and Epipolarni zapis.md), never PSO!
        ctx.worker.process_once(now=datetime(2026, 12, 14, 0, 20))
        ctx.worker.process_once(now=datetime(2026, 12, 14, 0, 30))
        audit_runs = [item for item in executed_types if item[0] == "auto_note_audit"]
        self.assertEqual(len(audit_runs), 2)
        self.assertTrue(all(subj == "POVa" for _, subj in audit_runs))

        # Both POVa notes are now recorded clean at their current SHA-256 -> next cycle spawns 0 jobs (no endless re-audit!).
        self.assertEqual(ctx.worker.process_once(now=datetime(2026, 12, 14, 0, 40)), 0)

        avail = discover_vault_subjects(self.vault_dir)
        self.assertEqual(resolve_active_subjects("pova", avail), ["POVa"])
        self.assertEqual(resolve_active_subjects("none", avail), [])

    @unittest.skipIf(os.environ.get("STUDY_HUB_IN_SANDBOX_GATE") == "1", "Skip nested sandbox recursion")
    def test_sandbox_five_gates_one_click_lifecycle_and_supervisor_watchdog(self) -> None:
        # Build a compact isolated golden_root fixture with real app/ + fast smoke test suite.
        golden_dir = Path(self._tmp.name) / "golden-study-hub"
        shutil.copytree(
            STACK_DIR / "app",
            golden_dir / "app",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (golden_dir / "tests").mkdir(parents=True, exist_ok=True)
        (golden_dir / "tests" / "test_fast_gate.py").write_text(
            "import unittest\n"
            "from app.quota import compute_remaining_5h_windows\n"
            "class FastGateTest(unittest.TestCase):\n"
            "    def test_quota_helper(self):\n"
            "        self.assertGreater(compute_remaining_5h_windows("
            "hours_to_weekly_reset=5.0, is_5h_active=False, hours_to_5h_reset=0.0, five_hour_pct=100), 0.5)\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n",
            encoding="utf-8",
        )
        (self.vault_dir / "98_Sablony").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "98_Sablony" / "Koncept.md").write_text("# Sablona konceptu\n", encoding="utf-8")

        mode = {"step": "forbidden_supervisor"}

        def sb_handler(sb_ctx: SandboxContext) -> dict[str, str]:
            step = mode["step"]
            if step == "forbidden_supervisor":
                (sb_ctx.hub_sandbox_dir / "app" / "supervisor.py").write_text("# hacked\n", encoding="utf-8")
                return {"title": "Bad supervisor edit", "rationale": "Should fail Gate 1"}
            if step == "failing_unit_test":
                (sb_ctx.hub_sandbox_dir / "tests" / "test_fast_gate.py").write_text(
                    "import unittest\nclass BrokenTest(unittest.TestCase):\n"
                    "    def test_fail(self):\n        self.assertEqual(1, 2)\n",
                    encoding="utf-8",
                )
                return {"title": "Broken test", "rationale": "Should fail Gate 3"}
            if step == "valid_upgrade":
                tpl = sb_ctx.vault_sandbox_dir / "98_Sablony" / "Koncept.md"
                tpl.write_text("# Sablona konceptu\n\n## 1. Jadro\n", encoding="utf-8")
                readme = sb_ctx.hub_sandbox_dir / "README.md"
                readme.write_text("# Study Hub Upgraded\n", encoding="utf-8")
                (sb_ctx.sandbox_dir / "PROPOSAL.json").write_text(
                    '{"title": "Doplneni sablony a dokumentace", "rationale": "Sjednoceni struktury sablony."}',
                    encoding="utf-8",
                )
                return {}
            if step == "rework_upgrade":
                tpl = sb_ctx.vault_sandbox_dir / "98_Sablony" / "Koncept.md"
                tpl.write_text("# Sablona konceptu\n\n## 1. Jadro\n## 2. Chytaky\n", encoding="utf-8")
                return {"title": "Doplneni sablony v2", "rationale": "Doplneno dle pripominky."}
            return {}

        ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            golden_root=golden_dir,
            providers_override={"agy": _MockProvider(sandbox_handler=sb_handler)},
        )

        # 1. Gate 1 blocks edits to immutable app/supervisor.py!
        j_bad1 = ctx.worker.create_sandbox_improvement_job(schedule_mode="immediate")
        res_bad1 = ctx.worker.run_job(j_bad1["id"])
        assert res_bad1 is not None
        self.assertEqual(res_bad1["status"], "failed")
        self.assertIn("Gate 1 FAILED", res_bad1["error_message"])
        self.assertEqual(ctx.db.list_proposals(), [])

        # 2. Gate 3 blocks proposals with failing unit tests!
        mode["step"] = "failing_unit_test"
        j_bad3 = ctx.worker.create_sandbox_improvement_job(schedule_mode="immediate")
        res_bad3 = ctx.worker.run_job(j_bad3["id"])
        assert res_bad3 is not None
        self.assertEqual(res_bad3["status"], "failed")
        self.assertIn("Gate 3 FAILED", res_bad3["error_message"])
        self.assertEqual(ctx.db.list_proposals(), [])

        # 3. Valid proposal passes all 5 gates without touching live /vault or golden_dir!
        mode["step"] = "valid_upgrade"
        j_ok = ctx.worker.create_sandbox_improvement_job(schedule_mode="immediate")
        res_ok = ctx.worker.run_job(j_ok["id"])
        assert res_ok is not None
        self.assertEqual(res_ok["status"], "completed")
        self.assertNotIn("## 1. Jadro", (self.vault_dir / "98_Sablony" / "Koncept.md").read_text(encoding="utf-8"))

        props = ctx.db.list_proposals(status="pending")
        self.assertEqual(len(props), 1)
        prop_id = props[0]["id"]
        self.assertEqual(props[0]["scope"], "both")
        self.assertIn("[Gate 1 OK]", props[0]["test_output"])
        self.assertIn("[Gate 3 OK]", props[0]["test_output"])
        self.assertIn("[Gate 4 OK]", props[0]["test_output"])

        # 4. Rework with agent updates the proposal cleanly in sandbox.
        mode["step"] = "rework_upgrade"
        rw = ctx.sandbox.rework_proposal(prop_id, "Pridej i sekci Chytaky")
        self.assertEqual(rw["proposal"]["status"], "reworking")
        ctx.worker.run_job(rw["job"]["id"])
        refreshed = ctx.db.get_proposal(prop_id)
        assert refreshed is not None
        self.assertEqual(refreshed["status"], "pending")
        self.assertIn("## 2. Chytaky", refreshed["unified_diff"])

        # 5. 1-Click Approve deploys vault commit + Dual-Bank overlay release + .patch export!
        self.assertEqual(resolve_boot_target(golden_dir, self.data_dir)[2], "golden")
        approved = ctx.sandbox.approve_proposal(prop_id)
        self.assertEqual(approved["status"], "approved")
        self.assertIn("## 2. Chytaky", (self.vault_dir / "98_Sablony" / "Koncept.md").read_text(encoding="utf-8"))
        self.assertTrue(Path(approved["patch_path"]).is_file())

        boot_root, active_pid, boot_mode = resolve_boot_target(golden_dir, self.data_dir)
        self.assertEqual(boot_mode, "overlay")
        self.assertEqual(active_pid, prop_id)
        self.assertEqual((boot_root / "README.md").read_text(encoding="utf-8"), "# Study Hub Upgraded\n")

        # 6. 1-Click Revert rolls back both the vault Git commit and the active overlay!
        reverted = ctx.sandbox.revert_proposal(prop_id)
        self.assertEqual(reverted["status"], "reverted")
        self.assertNotIn("## 2. Chytaky", (self.vault_dir / "98_Sablony" / "Koncept.md").read_text(encoding="utf-8"))
        self.assertEqual(resolve_boot_target(golden_dir, self.data_dir)[2], "golden")

        # 7. Dual-Bank Watchdog Rollback & GitOps Image Upgrade Protection.
        prop2 = ctx.db.create_proposal(
            job_id=None,
            scope="study-hub",
            title="Test overlay watchdog",
            rationale="Verify rollback",
            files=[
                {
                    "repo": "hub",
                    "path": "README.md",
                    "original_sha256": "",
                    "original_content": "",
                    "proposed_content": "# Watchdog Overlay\n",
                }
            ],
            unified_diff="--- /dev/null\n+++ b/stacks/study-hub/README.md\n+# Watchdog Overlay\n",
        )
        ctx.sandbox.approve_proposal(prop2["id"])
        self.assertEqual(resolve_boot_target(golden_dir, self.data_dir)[1], prop2["id"])

        # Simulate watchdog startup failure -> detaches active overlay and marks proposal rolled_back.
        detach_active_overlay(self.data_dir)
        mark_proposal_rolled_back(self.data_dir / "study_hub.db", prop2["id"], "Watchdog rollback: /api/health timeout")
        self.assertEqual(ctx.db.get_proposal(prop2["id"])["status"], "rolled_back")  # type: ignore[index]
        self.assertEqual(resolve_boot_target(golden_dir, self.data_dir)[2], "golden")

        # Simulate stale fingerprint after a newer GitOps Docker image build -> auto-detaches stale overlay!
        prop3 = ctx.db.create_proposal(
            job_id=None,
            scope="study-hub",
            title="Stale overlay check",
            rationale="GitOps supersede",
            files=[
                {
                    "repo": "hub",
                    "path": "README.md",
                    "original_sha256": "",
                    "original_content": "",
                    "proposed_content": "# Old Overlay\n",
                }
            ],
            unified_diff="--- /dev/null\n+++ b/stacks/study-hub/README.md\n+# Old Overlay\n",
        )
        ctx.sandbox.approve_proposal(prop3["id"])
        fp_before = compute_app_fingerprint(golden_dir / "app")
        (golden_dir / "app" / "__init__.py").write_text('"""Updated via GitOps."""\n', encoding="utf-8")
        self.assertNotEqual(compute_app_fingerprint(golden_dir / "app"), fp_before)
        self.assertEqual(resolve_boot_target(golden_dir, self.data_dir)[2], "detached_stale_fingerprint")

    @unittest.skipIf(os.environ.get("STUDY_HUB_IN_SANDBOX_GATE") == "1", "Skip nested sandbox recursion")
    def test_standard_git_branch_workflow_rework_merge_watchdog_and_dirty_guard(self) -> None:
        base_tmp = Path(self._tmp.name)
        golden_dir = base_tmp / "golden-hub"
        shutil.copytree(
            STACK_DIR / "app",
            golden_dir / "app",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (golden_dir / "tests").mkdir(parents=True, exist_ok=True)
        (golden_dir / "tests" / "test_fast_gate.py").write_text(
            "import unittest\n"
            "class FastGateTest(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (golden_dir / "README.md").write_text("# Study Hub Base\n", encoding="utf-8")
        (self.vault_dir / "98_Sablony").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "98_Sablony" / "Koncept.md").write_text("# Sablona\n", encoding="utf-8")
        subprocess.run(["git", "init", "-b", "main", str(self.vault_dir)], check=True, capture_output=True)
        subprocess.run(["git", "add", "-A"], cwd=self.vault_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@local", "commit", "-m", "chore: add template"],
            cwd=self.vault_dir,
            check=True,
            capture_output=True,
        )

        # Bare remotes simulating Forgejo for both vault and hub_repo.
        vault_remote = base_tmp / "vault-remote.git"
        hub_remote = base_tmp / "hub-remote.git"
        subprocess.run(["git", "init", "--bare", str(vault_remote)], check=True, capture_output=True)
        subprocess.run(["git", "init", "--bare", str(hub_remote)], check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "forgejo", str(vault_remote)], cwd=self.vault_dir, check=True)
        subprocess.run(["git", "push", "forgejo", "main"], cwd=self.vault_dir, check=True, capture_output=True)

        # Standalone testudines-stacks clone for Study Hub repo.
        hub_repo = base_tmp / "testudines-stacks"
        subprocess.run(["git", "init", "-b", "master", str(hub_repo)], check=True, capture_output=True)
        shutil.copytree(golden_dir, hub_repo / "stacks" / "study-hub")
        subprocess.run(["git", "add", "-A"], cwd=hub_repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@local", "commit", "-m", "chore: init stacks"],
            cwd=hub_repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "remote", "add", "forgejo", str(hub_remote)], cwd=hub_repo, check=True)
        subprocess.run(["git", "push", "forgejo", "master"], cwd=hub_repo, check=True, capture_output=True)

        # Simulate live Obsidian/Syncthing dirty/untracked non-target files in /vault.
        (self.vault_dir / ".obsidian").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / ".obsidian" / "appearance.json").write_text('{"theme":"obsidian"}\n', encoding="utf-8")
        subprocess.run(["git", "add", ".obsidian/appearance.json"], cwd=self.vault_dir, check=True)
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@local", "commit", "-m", "chore: track obsidian"],
            cwd=self.vault_dir,
            check=True,
            capture_output=True,
        )
        (self.vault_dir / ".obsidian" / "appearance.json").write_text('{"theme":"moonstone"}\n', encoding="utf-8")
        (self.vault_dir / ".stfolder").mkdir(exist_ok=True)
        (self.vault_dir / ".stfolder" / "marker").write_text("syncthing", encoding="utf-8")

        captured_prompts: list[str] = []
        step = {"name": "v1"}

        def sb_handler(sb_ctx: SandboxContext) -> dict[str, str]:
            captured_prompts.append(sb_ctx.job["prompt"])
            tpl = sb_ctx.vault_sandbox_dir / "98_Sablony" / "Koncept.md"
            readme = sb_ctx.hub_sandbox_dir / "README.md"
            if step["name"] == "v1":
                tpl.write_text("# Sablona\n\n## 1. Jadro\n", encoding="utf-8")
                readme.write_text("# Study Hub Base\n\n## Features\n", encoding="utf-8")
                (sb_ctx.sandbox_dir / "PROPOSAL.json").write_text(
                    '{"title": "Vylepseni sablony", "rationale": "Pridan zaklad.", '
                    '"commit_message": "feat(system): add template core and docs\\n\\nInclude base sections."}',
                    encoding="utf-8",
                )
            elif step["name"] == "v2":
                tpl.write_text("# Sablona\n\n## 1. Jadro\n## 2. Gemini review\n", encoding="utf-8")
                readme.write_text("# Study Hub Base\n\n## Features\n- Reworked\n", encoding="utf-8")
                (sb_ctx.sandbox_dir / "PROPOSAL.json").write_text(
                    '{"title": "Vylepseni sablony v2", "rationale": "Zapracovano review.", '
                    '"commit_message": "fix(system): address multiline review feedback"}',
                    encoding="utf-8",
                )
            elif step["name"] == "hub_only":
                readme.write_text("# Study Hub Base\n\n## Watchdog Test\n", encoding="utf-8")
                (sb_ctx.sandbox_dir / "PROPOSAL.json").write_text(
                    '{"title": "Watchdog hub zmena", "rationale": "Test odlozeneho merge.", '
                    '"commit_message": "feat(hub): add watchdog test section"}',
                    encoding="utf-8",
                )
            return {}

        ctx = create_context(
            vault_dir=self.vault_dir,
            data_dir=self.data_dir,
            work_dir=self.work_dir,
            golden_root=golden_dir,
            hub_repo_dir=hub_repo,
            forgejo_remote="forgejo",
            providers_override={"agy": _MockProvider(sandbox_handler=sb_handler)},
        )

        # 1. Initial proposal commits branch `agent/proposal-<id>` in isolated worktree and pushes to bare remote.
        j1 = ctx.worker.create_sandbox_improvement_job(schedule_mode="immediate")
        ctx.worker.run_job(j1["id"])
        prop = ctx.db.list_proposals(status="pending")[0]
        pid = prop["id"]
        branch = f"agent/proposal-{pid}"
        self.assertEqual(prop["branch_name"], branch)
        self.assertIn("feat(system): add template core and docs", prop["commit_message"])
        self.assertEqual(prop["push_status"], "pushed")
        self.assertEqual(
            subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], cwd=self.vault_dir, text=True, capture_output=True).stdout.strip(),
            "main",
        )
        self.assertEqual(
            subprocess.run(["git", "rev-parse", "--verify", f"refs/heads/{branch}"], cwd=vault_remote, check=False).returncode,
            0,
        )
        self.assertEqual(
            subprocess.run(["git", "rev-parse", "--verify", f"refs/heads/{branch}"], cwd=hub_remote, check=False).returncode,
            0,
        )

        # 2. Rework with multiline review preserves newlines and adds a 2nd commit onto the branch.
        step["name"] = "v2"
        multiline_fb = "Bod 1: pridej sekci Gemini review\n- Bod 2: aktualizuj README"
        rw = ctx.sandbox.rework_proposal(pid, multiline_fb)
        ctx.worker.run_job(rw["job"]["id"])
        self.assertIn(multiline_fb, captured_prompts[-1])
        cnt_vault = subprocess.run(
            ["git", "rev-list", "--count", f"main..{branch}"], cwd=self.vault_dir, text=True, capture_output=True, check=True
        ).stdout.strip()
        cnt_hub = subprocess.run(
            ["git", "rev-list", "--count", f"master..{branch}"], cwd=hub_repo, text=True, capture_output=True, check=True
        ).stdout.strip()
        self.assertEqual(cnt_vault, "2")
        self.assertEqual(cnt_hub, "2")

        # 3. Manual edit appends a 3rd commit onto the branch before approval.
        ctx.sandbox.manual_edit_proposal(
            pid,
            [
                {"repo": "vault", "path": "98_Sablony/Koncept.md", "proposed_content": "# Sablona\n\n## Manual\n"},
                {"repo": "hub", "path": "README.md", "proposed_content": "# Study Hub Base\n\n## Manual Hub\n"},
            ],
            approve_immediately=False,
        )
        cnt_vault_after_edit = subprocess.run(
            ["git", "rev-list", "--count", f"main..{branch}"], cwd=self.vault_dir, text=True, capture_output=True, check=True
        ).stdout.strip()
        self.assertEqual(cnt_vault_after_edit, "3")

        # 4. Dirty guard blocks uncommitted edits on proposal target file, while ignoring .obsidian/.stfolder.
        (self.vault_dir / "98_Sablony" / "Koncept.md").write_text("# Conflict dirty\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            ctx.sandbox.approve_proposal(pid)
        subprocess.run(["git", "checkout", "--", "98_Sablony/Koncept.md"], cwd=self.vault_dir, check=True)

        # 5. Approve performs `git merge --no-ff` (2 parents) in both vault and hub_repo and pushes!
        approved = ctx.sandbox.approve_proposal(pid)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["push_status"], "pushed")
        v_parents = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", approved["applied_commit"]],
            cwd=self.vault_dir,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip().split()
        h_parents = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", approved["hub_applied_commit"]],
            cwd=hub_repo,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip().split()
        self.assertEqual(len(v_parents), 3)
        self.assertEqual(len(h_parents), 3)
        self.assertEqual((self.vault_dir / "98_Sablony" / "Koncept.md").read_text(encoding="utf-8"), "# Sablona\n\n## Manual\n")
        self.assertEqual((self.vault_dir / ".obsidian" / "appearance.json").read_text(encoding="utf-8"), '{"theme":"moonstone"}\n')
        self.assertTrue((self.vault_dir / ".stfolder" / "marker").is_file())

        # 6. Revert uses `git revert -m 1` for merge commits cleanly and pushes.
        reverted = ctx.sandbox.revert_proposal(pid)
        self.assertEqual(reverted["status"], "reverted")
        self.assertEqual((self.vault_dir / "98_Sablony" / "Koncept.md").read_text(encoding="utf-8"), "# Sablona\n")
        self.assertEqual((hub_repo / "stacks" / "study-hub" / "README.md").read_text(encoding="utf-8"), "# Study Hub Base\n")

        # 7. Watchdog safety under STUDY_HUB_SUPERVISED=1: master stays clean on rollback, merges after healthy boot!
        step["name"] = "hub_only"
        j_fail = ctx.worker.create_sandbox_improvement_job(schedule_mode="immediate")
        ctx.worker.run_job(j_fail["id"])
        prop_fail = ctx.db.list_proposals(status="pending")[0]
        master_before = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=hub_repo, text=True, capture_output=True, check=True
        ).stdout.strip()
        with mock.patch.dict(os.environ, {"STUDY_HUB_SUPERVISED": "1"}), mock.patch.object(
            ctx.sandbox, "_request_hot_reload", return_value=True
        ):
            app_fail = ctx.sandbox.approve_proposal(prop_fail["id"])
        self.assertEqual(app_fail["pending_hub_merge"], 1)
        self.assertEqual(
            subprocess.run(["git", "rev-parse", "HEAD"], cwd=hub_repo, text=True, capture_output=True, check=True).stdout.strip(),
            master_before,
        )
        detach_active_overlay(self.data_dir)
        mark_proposal_rolled_back(self.data_dir / "study_hub.db", prop_fail["id"], "Watchdog rollback")
        ctx.sandbox.finalize_pending_hub_merges()
        self.assertEqual(
            subprocess.run(["git", "rev-parse", "HEAD"], cwd=hub_repo, text=True, capture_output=True, check=True).stdout.strip(),
            master_before,
        )
        self.assertEqual(ctx.db.get_proposal(prop_fail["id"])["pending_hub_merge"], 0)  # type: ignore[index]

        # Healthy Bank B boot completes merge --no-ff and push!
        j_ok2 = ctx.worker.create_sandbox_improvement_job(schedule_mode="immediate")
        ctx.worker.run_job(j_ok2["id"])
        prop_ok2 = ctx.db.list_proposals(status="pending")[0]
        with mock.patch.dict(os.environ, {"STUDY_HUB_SUPERVISED": "1"}), mock.patch.object(
            ctx.sandbox, "_request_hot_reload", return_value=True
        ):
            app_ok2 = ctx.sandbox.approve_proposal(prop_ok2["id"])
        self.assertEqual(app_ok2["pending_hub_merge"], 1)
        ctx.sandbox.finalize_pending_hub_merges()
        done_ok2 = ctx.db.get_proposal(prop_ok2["id"])
        assert done_ok2 is not None
        self.assertEqual(done_ok2["pending_hub_merge"], 0)
        self.assertTrue(done_ok2["hub_applied_commit"])
        self.assertEqual(done_ok2["push_status"], "pushed")
        self.assertIn("## Watchdog Test", (hub_repo / "stacks" / "study-hub" / "README.md").read_text(encoding="utf-8"))

        # 8. Best-effort push failure & retry_proposal_push recovery.
        subprocess.run(
            ["git", "remote", "set-url", "forgejo", str(base_tmp / "missing-remote.git")],
            cwd=self.vault_dir,
            check=True,
        )
        prop_offline = ctx.db.create_proposal(
            job_id=None,
            scope="study-vault",
            title="Offline Forgejo Push Test",
            rationale="Verify best-effort push",
            files=[
                {
                    "repo": "vault",
                    "path": "98_Sablony/Offline.md",
                    "original_sha256": "",
                    "original_content": "",
                    "proposed_content": "# Offline\n",
                }
            ],
            unified_diff="--- /dev/null\n+++ b/study-vault/98_Sablony/Offline.md\n+# Offline\n",
        )
        app_off = ctx.sandbox.approve_proposal(prop_offline["id"])
        self.assertEqual(app_off["status"], "approved")
        self.assertTrue(app_off["push_status"].startswith("push_failed:"))
        subprocess.run(["git", "remote", "set-url", "forgejo", str(vault_remote)], cwd=self.vault_dir, check=True)
        retried = ctx.sandbox.retry_proposal_push(prop_offline["id"])
        self.assertEqual(retried["push_status"], "pushed")

    def test_agy_cli_strips_git_ssh_secrets_from_subprocess_env(self) -> None:
        provider = AgyCliProvider()
        captured_env: dict[str, str] = {}

        class _FakeProc:
            def __init__(self) -> None:
                self.stdout = iter(
                    ['{"event":"result","result":{"status":"SUCCESS","response":"ok"}}\n']
                )

            def wait(self) -> int:
                return 0

        def fake_popen(cmd, **kwargs):  # type: ignore[no-untyped-def]
            captured_env.update(kwargs.get("env") or {})
            return _FakeProc()

        with mock.patch.dict(
            os.environ,
            {
                "GIT_SSH_COMMAND": "ssh -i /secret",
                "STUDY_HUB_GIT_SSH_KEY": "/data/ssh/id_ed25519_agent",
                "STUDY_HUB_GIT_REPO_DIR": "/data/repos/testudines-stacks",
            },
        ), mock.patch("subprocess.Popen", side_effect=fake_popen):
            out = provider._exec_agy("agy", "test prompt", Path(self._tmp.name), "", lambda _m: None)
        self.assertEqual(out, "ok")
        self.assertNotIn("GIT_SSH_COMMAND", captured_env)
        self.assertNotIn("STUDY_HUB_GIT_SSH_KEY", captured_env)
        self.assertNotIn("STUDY_HUB_GIT_REPO_DIR", captured_env)


try:
    from fastapi.testclient import TestClient  # type: ignore
    from app.main import create_app  # noqa: E402
except ImportError:
    TestClient = None  # type: ignore


@unittest.skipIf(TestClient is None, "FastAPI TestClient not installed in offline sandbox")
class StudyHubApiTests(unittest.TestCase):
    def test_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            _init_test_vault(v_dir)
            ctx = create_context(vault_dir=v_dir, data_dir=base / "data", work_dir=base / "work")
            app = create_app(ctx)
            client = TestClient(app)

            r = client.get("/api/health")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["status"], "ok")

            r_anki = client.get("/api/anki/export/POVa")
            self.assertEqual(r_anki.status_code, 200)
            self.assertEqual(r_anki.headers.get("X-Anki-Card-Count"), "2")

            r_settings = client.post("/api/settings", json={"agy_model": "auto"})
            self.assertEqual(r_settings.status_code, 200)
            self.assertEqual(r_settings.json()["settings"]["agy_model"], "auto")

    def test_batch_approve_http_and_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            _init_test_vault(v_dir)
            hom_path = _add_homografie_note(v_dir)
            ctx = create_context(vault_dir=v_dir, data_dir=base / "data", work_dir=base / "work")
            ctx.vault.ensure_git_ready()

            ransac_path = v_dir / "02_Koncepty" / "RANSAC.md"
            ransac_orig = ransac_path.read_text(encoding="utf-8")
            hom_orig = hom_path.read_text(encoding="utf-8")
            ransac_prop = ransac_orig + "\n### API Batch 1\nDoplneni RANSAC.\n"
            hom_prop = hom_orig + "\n### API Batch 2\nDoplneni Homografie.\n"

            d1 = ctx.db.create_diff(
                job_id=None,
                file_path="02_Koncepty/RANSAC.md",
                original_content=ransac_orig,
                proposed_content=ransac_prop,
                unified_diff=compute_unified_diff("02_Koncepty/RANSAC.md", ransac_orig, ransac_prop),
            )
            d2 = ctx.db.create_diff(
                job_id=None,
                file_path="02_Koncepty/Homografie.md",
                original_content=hom_orig,
                proposed_content=hom_prop,
                unified_diff=compute_unified_diff("02_Koncepty/Homografie.md", hom_orig, hom_prop),
            )

            app = create_app(ctx)
            client = TestClient(app)

            r_ui = client.get("/")
            self.assertEqual(r_ui.status_code, 200)
            self.assertIn('id="select-all-diffs"', r_ui.text)
            self.assertIn('id="batch-approve-btn"', r_ui.text)
            self.assertIn('class="diff-select-cb"', r_ui.text)
            self.assertIn("approveSelectedDiffs", r_ui.text)

            r_empty = client.post("/api/diffs/approve-batch", json={"diff_ids": []})
            self.assertEqual(r_empty.status_code, 400)

            r_missing = client.post("/api/diffs/approve-batch", json={"diff_ids": [99999]})
            self.assertEqual(r_missing.status_code, 404)

            r_ok = client.post("/api/diffs/approve-batch", json={"diff_ids": [d1["id"], d2["id"]]})
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertEqual(body["count"], 2)
            self.assertEqual(body["ids"], [d1["id"], d2["id"]])

            r_health = client.get("/api/health")
            self.assertEqual(r_health.status_code, 200)
            self.assertEqual(r_health.json()["pending_diffs"], 0)

            r_repeat = client.post("/api/diffs/approve-batch", json={"diff_ids": [d1["id"]]})
            self.assertEqual(r_repeat.status_code, 400)

    def test_multi_file_upload_http_and_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            _init_test_vault(v_dir)
            ctx = create_context(vault_dir=v_dir, data_dir=base / "data", work_dir=base / "work")
            app = create_app(ctx)
            client = TestClient(app)

            r_ui = client.get("/")
            self.assertEqual(r_ui.status_code, 200)
            self.assertIn('id="files"', r_ui.text)
            self.assertIn("multiple", r_ui.text)
            self.assertIn("selected-files-list", r_ui.text)

            r_multi = client.post(
                "/api/jobs",
                data={"subject": "PSO", "title": "Multi upload", "prompt": ""},
                files=[
                    ("files", ("lec1.txt", b"Hello\x00World", "text/plain")),
                    ("files", ("board.png", b"\x89PNG\r\n\x1a\n", "image/png")),
                ],
            )
            self.assertEqual(r_multi.status_code, 201)
            body_multi = r_multi.json()
            self.assertEqual(len(body_multi["attachment_paths"]), 2)
            self.assertEqual(body_multi["attachment_names"], ["lec1.txt", "board.png"])
            for p in body_multi["attachment_paths"]:
                self.assertTrue(Path(p).is_file())

            r_legacy = client.post(
                "/api/jobs",
                data={"subject": "PSO", "title": "Single legacy", "prompt": ""},
                files={"file": ("single.txt", b"ok", "text/plain")},
            )
            self.assertEqual(r_legacy.status_code, 201)
            self.assertEqual(len(r_legacy.json()["attachment_paths"]), 1)
            self.assertEqual(r_legacy.json()["attachment_names"], ["single.txt"])

            r_empty = client.post(
                "/api/jobs",
                data={"subject": "PSO", "title": "Empty", "prompt": "   "},
            )
            self.assertEqual(r_empty.status_code, 400)

    def test_cheat_sheet_api_and_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            _init_test_vault(v_dir)
            (v_dir / "04_Zkouska").mkdir(parents=True, exist_ok=True)
            (v_dir / "04_Zkouska" / "PSO - Tahák.md").write_text(
                "---\ntyp: tahak\npredmet: [PSO]\ntags: [zkouska, tahak]\n---\n\n# PSO Tahak\n",
                encoding="utf-8",
            )
            (v_dir / "02_Koncepty" / "PSO_Test.md").write_text(
                "---\ntyp: koncept\npredmet: [PSO]\nstatus: rozpracovano\ntags: [koncept]\n---\n\n"
                "# PSO Test\n\n<!-- anki-id: pso-api-01 | tags: PSO -->\n**Q:** Postup?\n**A:** Krok 1.\n",
                encoding="utf-8",
            )
            ctx = create_context(vault_dir=v_dir, data_dir=base / "data", work_dir=base / "work")
            app = create_app(ctx)
            client = TestClient(app)

            r_subj = client.get("/api/anki/subjects")
            self.assertEqual(r_subj.status_code, 200)
            data = r_subj.json()
            self.assertEqual(data["subjects"], {"POVa": 2, "PSO": 1})
            self.assertEqual(data["cheat_sheets"], {"PSO": "04_Zkouska/PSO - Tahák.md"})

            r_ui = client.get("/")
            self.assertEqual(r_ui.status_code, 200)
            self.assertIn("Aktivní zkouškové taháky", r_ui.text)
            self.assertIn("04_Zkouska/PSO - Tahák.md", r_ui.text)

    def test_quota_subjects_and_proposals_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            _init_test_vault(v_dir)
            ctx = create_context(vault_dir=v_dir, data_dir=base / "data", work_dir=base / "work")
            prop = ctx.db.create_proposal(
                job_id=None,
                scope="study-vault",
                title="API Proposal Test",
                rationale="Check REST API",
                files=[
                    {
                        "repo": "vault",
                        "path": "98_Sablony/Test.md",
                        "original_sha256": "",
                        "original_content": "",
                        "proposed_content": "# Test\n",
                    }
                ],
                unified_diff="--- /dev/null\n+++ b/study-vault/98_Sablony/Test.md\n+# Test\n",
            )
            app = create_app(ctx)
            client = TestClient(app)

            r_quota = client.get("/api/quota/status")
            self.assertEqual(r_quota.status_code, 200)
            self.assertIn("schedule", r_quota.json())

            r_sub = client.get("/api/subjects")
            self.assertEqual(r_sub.status_code, 200)
            self.assertIn("POVa", r_sub.json()["subjects"])

            r_set = client.post(
                "/api/settings",
                json={
                    "agy_active_window": "08:30-21:30",
                    "agy_5h_reset_anchor": "09:00",
                    "agy_5h_anchor_idle_action": "review",
                    "agy_weekly_extra_buffer_days": 1.5,
                    "active_subjects": ["POVa"],
                    "sandbox_window": "20:00-05:00",
                },
            )
            self.assertEqual(r_set.status_code, 200)
            saved = r_set.json()["settings"]
            self.assertEqual(saved["agy_active_window"], "08:30-21:30")
            self.assertEqual(saved["agy_drain_window"], "21:30-08:30")
            self.assertEqual(saved["agy_weekly_extra_buffer_days"], "1.5")
            self.assertEqual(saved["active_subjects"], "POVa")

            r_props = client.get("/api/proposals")
            self.assertEqual(r_props.status_code, 200)
            self.assertEqual(len(r_props.json()["proposals"]), 1)

            r_patch = client.get(f"/api/proposals/{prop['id']}/patch")
            self.assertEqual(r_patch.status_code, 200)
            self.assertIn("98_Sablony/Test.md", r_patch.text)

            r_rej = client.post(f"/api/proposals/{prop['id']}/reject", json={"feedback": "Not needed"})
            self.assertEqual(r_rej.status_code, 200)
            self.assertEqual(r_rej.json()["status"], "rejected")
            self.assertEqual(r_rej.json()["feedback"], "Not needed")

    @unittest.skipIf(os.environ.get("STUDY_HUB_IN_SANDBOX_GATE") == "1", "Skip nested sandbox recursion")
    def test_proposal_push_endpoint_and_multiline_rework_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            v_dir = base / "vault"
            _init_test_vault(v_dir)
            vault_remote = base / "vault-remote.git"
            subprocess.run(["git", "init", "--bare", str(vault_remote)], check=True, capture_output=True)

            golden_dir = base / "golden-hub"
            shutil.copytree(
                STACK_DIR / "app",
                golden_dir / "app",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            (golden_dir / "tests").mkdir(parents=True, exist_ok=True)
            (golden_dir / "tests" / "test_fast_gate.py").write_text(
                "import unittest\n"
                "class FastGateTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )

            ctx = create_context(
                vault_dir=v_dir,
                data_dir=base / "data",
                work_dir=base / "work",
                golden_root=golden_dir,
            )
            ctx.vault.ensure_git_ready()
            subprocess.run(["git", "remote", "add", "forgejo", str(base / "missing.git")], cwd=v_dir, check=True)

            prop = ctx.db.create_proposal(
                job_id=None,
                scope="study-vault",
                title="UI Rework & Push Test",
                rationale="Check textarea and push button",
                files=[
                    {
                        "repo": "vault",
                        "path": "98_Sablony/UI.md",
                        "original_sha256": "",
                        "original_content": "",
                        "proposed_content": "# UI\n",
                    }
                ],
                unified_diff="--- /dev/null\n+++ b/study-vault/98_Sablony/UI.md\n+# UI\n",
            )
            app = create_app(ctx)
            client = TestClient(app)

            r_ui_pending = client.get("/")
            self.assertEqual(r_ui_pending.status_code, 200)
            self.assertIn(f'<textarea id="prop-rework-input-{prop["id"]}"', r_ui_pending.text)

            ctx.sandbox.approve_proposal(prop["id"])

            r_ui = client.get("/")
            self.assertEqual(r_ui.status_code, 200)
            self.assertIn("Znovu pushnout na Forgejo", r_ui.text)
            self.assertIn(f"agent/proposal-{prop['id']}", r_ui.text)

            r_404 = client.post("/api/proposals/99999/push")
            self.assertEqual(r_404.status_code, 404)

            subprocess.run(["git", "remote", "set-url", "forgejo", str(vault_remote)], cwd=v_dir, check=True)
            r_push = client.post(f"/api/proposals/{prop['id']}/push")
            self.assertEqual(r_push.status_code, 200)
            self.assertEqual(r_push.json()["push_status"], "pushed")


if __name__ == "__main__":
    unittest.main()
