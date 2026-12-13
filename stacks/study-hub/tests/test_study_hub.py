"""Offline-capable unit and integration tests for Study Hub."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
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
from app.main import AGY_RUNTIME_SUBDIRS, create_context, ensure_agy_nosync_links  # noqa: E402
from app.providers import (  # noqa: E402
    AgyCliProvider,
    ProviderContext,
    ProviderResult,
    QuotaOrAuthError,
    parse_agy_usage,
    select_agy_model,
)
from app.vault import compute_unified_diff  # noqa: E402
from app.worker import is_within_drain_window  # noqa: E402


class _MockProvider:
    def __init__(self, handler):
        self.handler = handler

    def run(self, ctx: ProviderContext, on_log) -> ProviderResult:
        on_log("[mock] running")
        return self.handler(ctx)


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


if __name__ == "__main__":
    unittest.main()
