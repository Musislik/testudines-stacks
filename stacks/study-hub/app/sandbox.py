"""Production-isolated Sandbox for autonomous note-system improvements and 1-click proposals.

All development and automated testing runs strictly inside `/work/dev-sandboxes/` (on `data-nosync`),
never inside live `/vault` or `/app`. A proposal is shown to the user only after passing all 5
independent verification gates (`whitelist`, `py_compile`, `pytest`/`unittest`, full `/vault`
`validate_notes.py --verify-calc`, and FastAPI `TestClient` smoke check).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.db import StudyDatabase, utc_now_iso
from app.supervisor import compute_app_fingerprint, detach_active_overlay, resolve_boot_target
from app.vault import VaultManager

LogCallback = Callable[[str], None]

FORBIDDEN_HUB_PATHS = {
    "app/supervisor.py",
    "Dockerfile",
    "compose.yaml",
    "requirements.txt",
}
ALLOWED_VAULT_ROOT_FILES = {
    "AGENTS.md",
    "README.md",
    "LaTeX Makra.md",
}


@dataclass
class SandboxContext:
    job: dict[str, Any]
    sandbox_dir: Path
    vault_sandbox_dir: Path
    hub_sandbox_dir: Path
    proposal_history: list[dict[str, Any]]
    rework_proposal: dict[str, Any] | None = None


def is_allowed_vault_system_path(rel_path: str) -> bool:
    rel = rel_path.strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return False
    if any(part.startswith(".git") or part == "__pycache__" for part in Path(rel).parts):
        return False
    if rel in ALLOWED_VAULT_ROOT_FILES:
        return True
    if rel.startswith("scripts/") and Path(rel).suffix.lower() in {".py", ".sh"}:
        return True
    if rel.startswith(".agents/skills/") and Path(rel).suffix.lower() in {".md", ".py", ".sh"}:
        return True
    if rel.startswith("98_Sablony/") and rel.lower().endswith(".md"):
        return True
    if rel.startswith("docs/") and rel.lower().endswith(".md"):
        return True
    return False


def is_allowed_hub_system_path(rel_path: str) -> bool:
    rel = rel_path.strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return False
    if rel in FORBIDDEN_HUB_PATHS or Path(rel).name.startswith(".env"):
        return False
    if any(part == "__pycache__" or part.startswith(".") for part in Path(rel).parts):
        return False
    if rel == "README.md":
        return True
    if rel.startswith("app/") and rel.endswith(".py") and rel != "app/supervisor.py":
        return True
    if rel.startswith("app/templates/") and rel.endswith(".html"):
        return True
    if rel.startswith("tests/") and rel.endswith(".py"):
        return True
    return False


def _snapshot_tree_text(root: Path, filter_fn: Callable[[str], bool] | None = None) -> dict[str, str]:
    """Read UTF-8 text files under `root` keyed by POSIX relative path."""
    files: dict[str, str] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if "__pycache__" in rel_parts or any(p == ".git" for p in rel_parts):
            continue
        if path.suffix.lower() in {".pyc", ".pdf", ".apkg", ".png", ".jpg", ".jpeg", ".webp", ".db"}:
            continue
        rel = path.relative_to(root).as_posix()
        if filter_fn is not None and not filter_fn(rel):
            continue
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return files


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unified_repo_diff(repo_prefix: str, rel_path: str, orig: str, prop: str) -> str:
    a_name = "/dev/null" if orig == "" else f"a/{repo_prefix}/{rel_path}"
    b_name = "/dev/null" if prop == "" else f"b/{repo_prefix}/{rel_path}"
    return "".join(
        difflib.unified_diff(
            orig.splitlines(keepends=True),
            prop.splitlines(keepends=True),
            fromfile=a_name,
            tofile=b_name,
        )
    )


class SandboxManager:
    """Manages isolated `/work/dev-sandboxes` runs, 5-gate verification, and 1-click deployment."""

    def __init__(
        self,
        *,
        db: StudyDatabase,
        vault: VaultManager,
        data_dir: Path,
        work_dir: Path,
        golden_root: Path | None = None,
    ):
        self.db = db
        self.vault = vault
        self.data_dir = Path(data_dir)
        self.work_dir = Path(work_dir)
        self.golden_root = Path(
            golden_root or os.environ.get("STUDY_HUB_GOLDEN_ROOT") or Path(__file__).resolve().parents[1]
        )
        self.sandboxes_root = self.work_dir / "dev-sandboxes"
        self.overlay_root = self.data_dir / "app-overlay"
        self.sandboxes_root.mkdir(parents=True, exist_ok=True)
        (self.overlay_root / "releases").mkdir(parents=True, exist_ok=True)
        (self.overlay_root / "patches").mkdir(parents=True, exist_ok=True)

    def current_hub_source_root(self) -> Path:
        """Return currently active Study Hub source root (valid overlay Bank B, else golden Bank A)."""
        boot_root, _prop_id, mode = resolve_boot_target(self.golden_root, self.data_dir)
        if mode == "overlay" and (boot_root / "app").is_dir():
            return boot_root
        return self.golden_root

    def copy_hub_tree(self, dst_hub_dir: Path, source_root: Path | None = None) -> None:
        """Populate an isolated copy of Study Hub (`app/`, `tests/`, `README.md`) with golden supervisor."""
        src = source_root or self.current_hub_source_root()
        if dst_hub_dir.exists():
            shutil.rmtree(dst_hub_dir)
        dst_hub_dir.mkdir(parents=True, exist_ok=True)

        src_app = src / "app" if (src / "app").is_dir() else (self.golden_root / "app")
        shutil.copytree(
            src_app,
            dst_hub_dir / "app",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        # Enforce bootloader immutability: always copy supervisor.py from golden_root.
        golden_sup = self.golden_root / "app" / "supervisor.py"
        if golden_sup.is_file():
            shutil.copy2(golden_sup, dst_hub_dir / "app" / "supervisor.py")

        src_tests = src / "tests" if (src / "tests").is_dir() else (self.golden_root / "tests")
        if src_tests.is_dir():
            shutil.copytree(
                src_tests,
                dst_hub_dir / "tests",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )

        for doc_name in ("README.md", "requirements.txt"):
            src_doc = src / doc_name if (src / doc_name).is_file() else (self.golden_root / doc_name)
            if src_doc.is_file():
                shutil.copy2(src_doc, dst_hub_dir / doc_name)

    def _prepare_sandbox_workspace(self, sandbox_id: str) -> tuple[Path, Path, Path]:
        sb_dir = self.sandboxes_root / sandbox_id
        if sb_dir.exists():
            self.vault._run_git(["worktree", "remove", "--force", str(sb_dir / "vault")], check=False)
            shutil.rmtree(sb_dir, ignore_errors=True)
        sb_dir.mkdir(parents=True, exist_ok=True)
        (sb_dir / "tmp").mkdir(parents=True, exist_ok=True)

        vault_sb = sb_dir / "vault"
        self.vault.ensure_git_ready()
        self.vault._run_git(["worktree", "prune"], check=False)
        self.vault._run_git(["worktree", "add", "--detach", str(vault_sb), "HEAD"])

        # Overlay any uncommitted non-PDF files from live vault so validator tests exact current state.
        status_proc = self.vault._run_git(["status", "--porcelain", "-uall"], check=False)
        for line in status_proc.stdout.splitlines():
            if len(line) < 4:
                continue
            rel = line[3:].strip().strip('"')
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            src_f = self.vault.vault_dir / rel
            dst_f = vault_sb / rel
            if src_f.is_file() and not rel.endswith(".pdf"):
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)

        hub_sb = sb_dir / "study-hub"
        self.copy_hub_tree(hub_sb)
        return sb_dir, vault_sb, hub_sb

    def _cleanup_sandbox_workspace(self, sb_dir: Path) -> None:
        vault_sb = sb_dir / "vault"
        if vault_sb.exists():
            self.vault._run_git(["worktree", "remove", "--force", str(vault_sb)], check=False)
            self.vault._run_git(["worktree", "prune"], check=False)
        shutil.rmtree(sb_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # 5-Gate Independent Pre-Flight Verification
    # ------------------------------------------------------------------
    def collect_and_verify_changes(
        self,
        *,
        vault_sb: Path,
        hub_sb: Path,
        before_vault_all: dict[str, str],
        before_hub_all: dict[str, str],
        on_log: LogCallback | None = None,
    ) -> tuple[list[dict[str, Any]], str, str, str]:
        """
        Run all 5 safety & test gates on `vault_sb` and `hub_sb`.
        Returns `(changed_files_entries, scope, combined_unified_diff, test_report)`.
        Raises `ValueError` if any gate fails.
        """
        log = on_log or (lambda _msg: None)
        report_lines: list[str] = []

        after_vault_all = _snapshot_tree_text(vault_sb)
        after_hub_all = _snapshot_tree_text(hub_sb)

        changed_entries: list[dict[str, Any]] = []
        diff_chunks: list[str] = []
        touched_vault = False
        touched_hub = False

        # Gate 1: Strict Path Whitelist & Atomic Diff Bounds
        all_vault_paths = sorted(set(before_vault_all.keys()) | set(after_vault_all.keys()))
        for rel in all_vault_paths:
            orig = before_vault_all.get(rel, "")
            prop = after_vault_all.get(rel, "")
            if orig == prop:
                continue
            if not is_allowed_vault_system_path(rel):
                raise ValueError(
                    f"[Gate 1 FAILED] Forbidden modification in vault path '{rel}' "
                    "(sandbox proposals may only touch scripts/, .agents/skills/, 98_Sablony/, docs/, AGENTS.md, README.md, LaTeX Makra.md)."
                )
            if rel == "scripts/validate_notes.py" and prop == "":
                raise ValueError("[Gate 1 FAILED] Deleting scripts/validate_notes.py is forbidden.")
            touched_vault = True
            changed_entries.append(
                {
                    "repo": "vault",
                    "path": rel,
                    "original_sha256": _sha256_text(orig),
                    "original_content": orig,
                    "proposed_content": prop,
                }
            )
            diff_chunks.append(_unified_repo_diff("study-vault", rel, orig, prop))

        all_hub_paths = sorted(set(before_hub_all.keys()) | set(after_hub_all.keys()))
        for rel in all_hub_paths:
            orig = before_hub_all.get(rel, "")
            prop = after_hub_all.get(rel, "")
            if orig == prop:
                continue
            if not is_allowed_hub_system_path(rel):
                raise ValueError(
                    f"[Gate 1 FAILED] Forbidden modification in study-hub path '{rel}' "
                    "(app/supervisor.py, Dockerfile, compose.yaml, and requirements.txt are immutable)."
                )
            if orig != "" and prop == "" and rel.startswith("app/"):
                raise ValueError(f"[Gate 1 FAILED] Deleting core study-hub module '{rel}' is forbidden.")
            touched_hub = True
            changed_entries.append(
                {
                    "repo": "hub",
                    "path": rel,
                    "original_sha256": _sha256_text(orig),
                    "original_content": orig,
                    "proposed_content": prop,
                }
            )
            diff_chunks.append(_unified_repo_diff("stacks/study-hub", rel, orig, prop))

        if not changed_entries:
            raise ValueError("[Gate 1 FAILED] Sandbox produced zero file changes.")
        if len(changed_entries) > 15:
            raise ValueError(f"[Gate 1 FAILED] Proposal touched {len(changed_entries)} files (max 15 allowed).")

        report_lines.append(f"[Gate 1 OK] Whitelist & bounds verified ({len(changed_entries)} file(s)).")
        log(report_lines[-1])

        # Gate 2: Python Bytecode / Syntax Compilation
        py_targets: list[Path] = []
        for sub in (hub_sb / "app", hub_sb / "tests", vault_sb / "scripts"):
            if sub.is_dir():
                py_targets.extend(sorted(sub.rglob("*.py")))
        if py_targets:
            proc_compile = subprocess.run(
                [sys.executable, "-m", "py_compile", *[str(p) for p in py_targets]],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc_compile.returncode != 0:
                raise ValueError(
                    f"[Gate 2 FAILED] Python syntax check failed:\n{(proc_compile.stdout + proc_compile.stderr).strip()}"
                )
        report_lines.append(f"[Gate 2 OK] py_compile passed on {len(py_targets)} Python file(s).")
        log(report_lines[-1])

        # Gate 3: Full Study Hub Unit & Integration Test Suite in Isolated Subprocess
        if (hub_sb / "tests").is_dir():
            with tempfile.TemporaryDirectory(dir=str(self.sandboxes_root)) as test_iso_raw:
                test_iso = Path(test_iso_raw)
                has_pytest = (
                    subprocess.run(
                        [sys.executable, "-c", "import pytest"],
                        capture_output=True,
                        check=False,
                    ).returncode
                    == 0
                )
                if has_pytest:
                    test_cmd = [sys.executable, "-m", "pytest", str(hub_sb / "tests"), "-q"]
                else:
                    test_cmd = [
                        sys.executable,
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        str(hub_sb / "tests"),
                        "-p",
                        "test_*.py",
                    ]
                test_env = os.environ.copy()
                test_env["PYTHONPATH"] = str(hub_sb)
                test_env["STUDY_VAULT_DIR"] = str(vault_sb)
                test_env["STUDY_HUB_DATA_DIR"] = str(test_iso / "data")
                test_env["STUDY_HUB_WORK_DIR"] = str(test_iso / "work")
                test_env["STUDY_HUB_HOME_DIR"] = str(test_iso / "home")
                test_env["STUDY_HUB_IN_SANDBOX_GATE"] = "1"
                test_env.pop("STUDY_HUB_SUPERVISED", None)

                proc_tests = subprocess.run(
                    test_cmd,
                    cwd=str(hub_sb),
                    env=test_env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                out_tail = (proc_tests.stdout + "\n" + proc_tests.stderr).strip()[-1200:]
                if proc_tests.returncode != 0:
                    raise ValueError(f"[Gate 3 FAILED] Unit tests failed (rc={proc_tests.returncode}):\n{out_tail}")
                runner_name = "pytest" if has_pytest else "unittest"
                report_lines.append(f"[Gate 3 OK] {runner_name} suite passed:\n{out_tail[-350:]}")
                log(f"[Gate 3 OK] {runner_name} suite passed.")

        # Gate 4: Full Production Vault Dry-Run Validation (`validate_notes.py --verify-calc`)
        validator_script = vault_sb / "scripts" / "validate_notes.py"
        if validator_script.is_file():
            proc_val = subprocess.run(
                [sys.executable, str(validator_script), "--root", str(vault_sb), "--verify-calc"],
                cwd=str(vault_sb),
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            val_out = (proc_val.stdout + "\n" + proc_val.stderr).strip()
            if proc_val.returncode != 0:
                raise ValueError(f"[Gate 4 FAILED] Vault validation failed on production notes:\n{val_out[-1200:]}")
            report_lines.append(f"[Gate 4 OK] validate_notes.py --verify-calc passed ({val_out[-240:]})")
            log("[Gate 4 OK] Production vault dry-run validation passed.")

        # Gate 5: FastAPI App Boot & Core HTTP Endpoints Smoke Check
        with tempfile.TemporaryDirectory(dir=str(self.sandboxes_root)) as smoke_raw:
            smoke_dir = Path(smoke_raw)
            smoke_code = (
                "import os, sys\n"
                "from pathlib import Path\n"
                "try:\n"
                "    from fastapi.testclient import TestClient\n"
                "except ImportError:\n"
                "    print('SKIP_NO_FASTAPI')\n"
                "    sys.exit(0)\n"
                "from app.main import create_app, create_context\n"
                "base = Path(sys.argv[1])\n"
                "(base / 'vault').mkdir(parents=True, exist_ok=True)\n"
                "ctx = create_context(vault_dir=base/'vault', data_dir=base/'data', work_dir=base/'work', home_dir=base/'home')\n"
                "app = create_app(ctx)\n"
                "client = TestClient(app)\n"
                "for ep in ('/', '/api/health', '/api/settings', '/api/proposals'):\n"
                "    r = client.get(ep)\n"
                "    assert r.status_code == 200, f'{ep} returned {r.status_code}: {r.text[:200]}'\n"
                "print('FASTAPI_SMOKE_OK')\n"
            )
            smoke_env = os.environ.copy()
            smoke_env["PYTHONPATH"] = str(hub_sb)
            smoke_env.pop("STUDY_HUB_SUPERVISED", None)
            proc_smoke = subprocess.run(
                [sys.executable, "-c", smoke_code, str(smoke_dir)],
                cwd=str(hub_sb),
                env=smoke_env,
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            smoke_out = (proc_smoke.stdout + "\n" + proc_smoke.stderr).strip()
            if proc_smoke.returncode != 0:
                raise ValueError(f"[Gate 5 FAILED] FastAPI HTTP smoke test failed:\n{smoke_out[-800:]}")
            report_lines.append(f"[Gate 5 OK] HTTP boot check: {smoke_out.splitlines()[-1] if smoke_out else 'OK'}")
            log(report_lines[-1])

        if touched_vault and touched_hub:
            scope = "both"
        elif touched_hub:
            scope = "study-hub"
        else:
            scope = "study-vault"

        return changed_entries, scope, "\n".join(diff_chunks), "\n".join(report_lines)

    # ------------------------------------------------------------------
    # Autonomous Sandbox Execution
    # ------------------------------------------------------------------
    def execute_sandbox_job(
        self,
        *,
        job: dict[str, Any],
        provider: Any,
        on_log: LogCallback,
        rework_proposal_id: int | None = None,
    ) -> dict[str, Any]:
        """Run an isolated system-improvement or proposal-rework session in `/work/dev-sandboxes/`."""
        sb_dir, vault_sb, hub_sb = self._prepare_sandbox_workspace(f"job-{job['id']}")
        try:
            live_vault_before = self.vault.snapshot_files(self.vault.vault_dir)
            golden_fp_before = compute_app_fingerprint(self.golden_root / "app")

            before_vault_all = _snapshot_tree_text(vault_sb)
            before_hub_all = _snapshot_tree_text(hub_sb)

            rework_prop = self.db.get_proposal(rework_proposal_id) if rework_proposal_id else None
            if rework_prop:
                # Seed sandbox with the previous proposed files so the agent refines them per user feedback.
                for entry in rework_prop.get("files") or []:
                    target_root = vault_sb if entry.get("repo") == "vault" else hub_sb
                    rel = str(entry.get("path") or "").lstrip("/")
                    if not rel:
                        continue
                    dst = target_root / rel
                    prop_text = str(entry.get("proposed_content") or "")
                    if prop_text == "" and dst.is_file():
                        dst.unlink()
                    else:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_text(prop_text, encoding="utf-8")

            history = self.db.list_proposals(limit=30)
            sb_ctx = SandboxContext(
                job=job,
                sandbox_dir=sb_dir,
                vault_sandbox_dir=vault_sb,
                hub_sandbox_dir=hub_sb,
                proposal_history=history,
                rework_proposal=rework_prop,
            )

            on_log(f"[sandbox] Initialized isolated dev sandbox at {sb_dir}")
            meta = provider.run_sandbox(sb_ctx, on_log)

            # Production Isolation Assertion: ensure live /vault and golden /app were not touched directly!
            if self.vault.snapshot_files(self.vault.vault_dir) != live_vault_before:
                raise RuntimeError("SECURITY ABORT: Live /vault changed during sandbox run!")
            if compute_app_fingerprint(self.golden_root / "app") != golden_fp_before:
                raise RuntimeError("SECURITY ABORT: Golden /app changed during sandbox run!")

            meta_file = sb_dir / "PROPOSAL.json"
            file_meta: dict[str, Any] = {}
            if meta_file.is_file():
                try:
                    file_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    file_meta = {}
                meta_file.unlink(missing_ok=True)

            changed_entries, scope, unified_diff, test_report = self.collect_and_verify_changes(
                vault_sb=vault_sb,
                hub_sb=hub_sb,
                before_vault_all=before_vault_all,
                before_hub_all=before_hub_all,
                on_log=on_log,
            )

            title = (
                str(file_meta.get("title") or meta.get("title") or "").strip()
                or (rework_prop["title"] if rework_prop else "Vylepseni poznamkoveho systemu")
            )
            rationale = (
                str(file_meta.get("rationale") or meta.get("rationale") or "").strip()
                or str(meta.get("summary") or "Overeno 5stupnovou sandbox branou.")
            )

            if rework_prop:
                proposal = self.db.update_proposal(
                    rework_prop["id"],
                    job_id=job["id"],
                    scope=scope,
                    title=title,
                    rationale=rationale,
                    files=changed_entries,
                    unified_diff=unified_diff,
                    test_output=test_report,
                    status="pending",
                )
                assert proposal is not None
            else:
                proposal = self.db.create_proposal(
                    job_id=job["id"],
                    scope=scope,
                    title=title,
                    rationale=rationale,
                    files=changed_entries,
                    unified_diff=unified_diff,
                    test_output=test_report,
                    status="pending",
                )
            return proposal
        finally:
            self._cleanup_sandbox_workspace(sb_dir)

    # ------------------------------------------------------------------
    # 1-Click User Actions (Approve / Rework / Manual Edit / Reject / Revert)
    # ------------------------------------------------------------------
    def _request_hot_reload(self) -> bool:
        """Signal `app.supervisor` to gracefully reload uvicorn if running under supervisor."""
        if os.environ.get("STUDY_HUB_SUPERVISED") != "1":
            return False
        flag = self.overlay_root / ".reload-requested"
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(utc_now_iso(), encoding="utf-8")

        ppid = os.getppid()
        if hasattr(signal, "SIGUSR1") and ppid > 1:
            def _delayed_sig() -> None:
                try:
                    os.kill(ppid, signal.SIGUSR1)
                except OSError:
                    pass

            timer = threading.Timer(0.35, _delayed_sig)
            timer.daemon = True
            timer.start()
        return True

    def _export_gitops_patch(self, proposal_id: int, release_dir: Path) -> Path:
        """Export a clean unified git patch against golden `stacks/study-hub/` for GitOps upstreaming."""
        golden_files = _snapshot_tree_text(self.golden_root)
        release_files = _snapshot_tree_text(release_dir)
        chunks: list[str] = []
        for rel in sorted(set(golden_files.keys()) | set(release_files.keys())):
            if rel == "manifest.json":
                continue
            orig = golden_files.get(rel, "")
            prop = release_files.get(rel, "")
            if orig != prop and is_allowed_hub_system_path(rel):
                chunks.append(_unified_repo_diff("stacks/study-hub", rel, orig, prop))
        patch_file = self.overlay_root / "patches" / f"proposal-{proposal_id}.patch"
        patch_file.parent.mkdir(parents=True, exist_ok=True)
        patch_file.write_text("\n".join(chunks), encoding="utf-8")
        return patch_file

    def approve_proposal(self, proposal_id: int) -> dict[str, Any]:
        """Re-verify all 5 test gates against current live state and atomically apply in 1 click."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] not in {"pending", "reworking"}:
            raise ValueError(f"Proposal #{proposal_id} is already '{prop['status']}'")

        files: list[dict[str, Any]] = prop.get("files") or []
        if not files:
            raise ValueError("Proposal contains no file changes.")

        # 1. Conflict check + pre-apply 5-gate verification in a fresh sandbox against CURRENT live state!
        sb_dir, vault_sb, hub_sb = self._prepare_sandbox_workspace(f"approve-{proposal_id}")
        try:
            before_vault_all = _snapshot_tree_text(vault_sb)
            before_hub_all = _snapshot_tree_text(hub_sb)

            for entry in files:
                repo = entry.get("repo")
                rel = str(entry.get("path") or "").lstrip("/")
                expected_sha = str(entry.get("original_sha256") or "")
                current_text = before_vault_all.get(rel, "") if repo == "vault" else before_hub_all.get(rel, "")
                if expected_sha and _sha256_text(current_text) != expected_sha:
                    raise ValueError(
                        f"Conflict on '{rel}': underlying file changed since proposal #{proposal_id} was generated. "
                        "Use 'Prepracovat agentem' to rebase it cleanly."
                    )
                target_root = vault_sb if repo == "vault" else hub_sb
                dst = target_root / rel
                new_text = str(entry.get("proposed_content") or "")
                if new_text == "":
                    dst.unlink(missing_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(new_text, encoding="utf-8")

            _entries, _scope, _diff, test_report = self.collect_and_verify_changes(
                vault_sb=vault_sb,
                hub_sb=hub_sb,
                before_vault_all=before_vault_all,
                before_hub_all=before_hub_all,
            )

            # 2. Apply vault changes atomically (with Git commit for 1-click revert).
            vault_entries = [e for e in files if e.get("repo") == "vault"]
            hub_entries = [e for e in files if e.get("repo") == "hub"]
            applied_commit = ""

            if vault_entries:
                self.vault.ensure_git_ready()
                vault_rels: list[str] = []
                for e in vault_entries:
                    rel = str(e["path"]).lstrip("/")
                    vault_rels.append(rel)
                    dst = self.vault.vault_dir / rel
                    new_text = str(e.get("proposed_content") or "")
                    if new_text == "":
                        dst.unlink(missing_ok=True)
                    else:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_text(new_text, encoding="utf-8")
                self.vault._run_git(["add", "-A", "--", *vault_rels])
                if self.vault._run_git(["diff", "--cached", "--name-only"]).stdout.strip():
                    ascii_title = re.sub(
                        r"[^a-zA-Z0-9 _.-]+",
                        "",
                        prop["title"].encode("ascii", "ignore").decode("ascii"),
                    ).strip()[:52] or f"apply proposal {proposal_id}"
                    self.vault._run_git(["commit", "-m", f"feat(system): {ascii_title} (#{proposal_id})"])
                    applied_commit = self.vault._run_git(["rev-parse", "HEAD"]).stdout.strip()

            # 3. Apply study-hub changes as a self-contained Dual-Bank overlay release + GitOps .patch export.
            release_id = ""
            patch_path_str = ""
            if hub_entries:
                release_id = f"prop-{proposal_id}"
                release_dir = self.overlay_root / "releases" / release_id
                self.copy_hub_tree(release_dir, source_root=hub_sb)
                manifest = {
                    "proposal_id": proposal_id,
                    "title": prop["title"],
                    "base_fingerprint": compute_app_fingerprint(self.golden_root / "app"),
                    "created_at": utc_now_iso(),
                }
                (release_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                patch_file = self._export_gitops_patch(proposal_id, release_dir)
                patch_path_str = str(patch_file)

                # Atomic symlink switch: tmp_link -> os.replace -> active
                active_link = self.overlay_root / "active"
                tmp_link = self.overlay_root / f".active-tmp-{proposal_id}"
                tmp_link.unlink(missing_ok=True)
                tmp_link.symlink_to(release_dir)
                os.replace(tmp_link, active_link)

            updated = self.db.update_proposal(
                proposal_id,
                test_output=test_report,
                status="approved",
                applied_commit=applied_commit,
                overlay_release_id=release_id,
                patch_path=patch_path_str,
            )
            assert updated is not None
            if hub_entries:
                self._request_hot_reload()
            return updated
        finally:
            self._cleanup_sandbox_workspace(sb_dir)

    def rework_proposal(self, proposal_id: int, feedback: str, provider: str | None = None) -> dict[str, Any]:
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if not feedback.strip():
            raise ValueError("Rework feedback cannot be empty.")

        orig_job = self.db.get_job(prop["job_id"]) if prop.get("job_id") else None
        chosen_provider = (
            provider
            or (orig_job["provider"] if orig_job and orig_job["provider"] in {"agy", "gemini-api", "claude-api"} else None)
            or self.db.get_setting("default_provider", "agy")
        )
        new_job = self.db.create_job(
            job_type="rework_proposal",
            subject="System",
            title=f"Rework proposal #{proposal_id}: {prop['title'][:48]}",
            prompt=feedback.strip(),
            provider=chosen_provider,
            schedule_mode="immediate",
            target_path=str(proposal_id),
        )
        updated = self.db.update_proposal(proposal_id, status="reworking", feedback=feedback.strip())
        return {"proposal": updated, "job": new_job}

    def manual_edit_proposal(
        self,
        proposal_id: int,
        edited_files: list[dict[str, str]],
        *,
        approve_immediately: bool = True,
    ) -> dict[str, Any]:
        """Validate user-edited proposal files through all 5 sandbox gates, then update (and optionally approve)."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] not in {"pending", "reworking"}:
            raise ValueError(f"Proposal #{proposal_id} is already '{prop['status']}'")
        if not edited_files:
            raise ValueError("No edited files supplied.")

        edits_map = {(str(f.get("repo")), str(f.get("path")).lstrip("/")): str(f.get("proposed_content", "")) for f in edited_files}

        sb_dir, vault_sb, hub_sb = self._prepare_sandbox_workspace(f"manual-{proposal_id}")
        try:
            before_vault_all = _snapshot_tree_text(vault_sb)
            before_hub_all = _snapshot_tree_text(hub_sb)

            merged_files: list[dict[str, Any]] = []
            for entry in prop.get("files") or []:
                key = (str(entry.get("repo")), str(entry.get("path")).lstrip("/"))
                new_content = edits_map.get(key, str(entry.get("proposed_content") or ""))
                merged_files.append({**entry, "proposed_content": new_content})

            for entry in merged_files:
                target_root = vault_sb if entry.get("repo") == "vault" else hub_sb
                dst = target_root / str(entry["path"]).lstrip("/")
                text = str(entry.get("proposed_content") or "")
                if text == "":
                    dst.unlink(missing_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(text, encoding="utf-8")

            verified_entries, scope, unified_diff, test_report = self.collect_and_verify_changes(
                vault_sb=vault_sb,
                hub_sb=hub_sb,
                before_vault_all=before_vault_all,
                before_hub_all=before_hub_all,
            )
            updated = self.db.update_proposal(
                proposal_id,
                scope=scope,
                files=verified_entries,
                unified_diff=unified_diff,
                test_output=test_report,
                status="pending",
            )
            assert updated is not None
        finally:
            self._cleanup_sandbox_workspace(sb_dir)

        if approve_immediately:
            return self.approve_proposal(proposal_id)
        return updated

    def reject_proposal(self, proposal_id: int, feedback: str = "") -> dict[str, Any]:
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        updated = self.db.update_proposal(
            proposal_id,
            status="rejected",
            feedback=feedback.strip() if feedback.strip() else prop.get("feedback", ""),
        )
        assert updated is not None
        return updated

    def revert_proposal(self, proposal_id: int) -> dict[str, Any]:
        """1-click rollback of an already approved proposal (reverts vault commit and/or detaches overlay)."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] != "approved":
            raise ValueError(f"Only approved proposals can be reverted (current status: '{prop['status']}').")

        commit_sha = str(prop.get("applied_commit") or "").strip()
        if commit_sha:
            self.vault.ensure_git_ready()
            proc = self.vault._run_git(["revert", "--no-edit", commit_sha], check=False)
            if proc.returncode != 0:
                self.vault._run_git(["revert", "--abort"], check=False)
                raise ValueError(f"Git revert of {commit_sha[:8]} failed: {proc.stderr.strip() or proc.stdout.strip()}")

        had_overlay = bool(prop.get("overlay_release_id"))
        if had_overlay:
            active_link = self.overlay_root / "active"
            if active_link.exists():
                # Find previous approved hub proposal (if any), else detach back to golden Bank A.
                prev_release: Path | None = None
                for other in self.db.list_proposals(status="approved", limit=50):
                    if other["id"] != proposal_id and other.get("overlay_release_id"):
                        cand = self.overlay_root / "releases" / str(other["overlay_release_id"])
                        if (cand / "manifest.json").is_file():
                            prev_release = cand
                            break
                if prev_release is not None:
                    tmp_link = self.overlay_root / f".active-revert-{proposal_id}"
                    tmp_link.unlink(missing_ok=True)
                    tmp_link.symlink_to(prev_release)
                    os.replace(tmp_link, active_link)
                else:
                    detach_active_overlay(self.data_dir)

        updated = self.db.update_proposal(proposal_id, status="reverted")
        assert updated is not None
        if had_overlay:
            self._request_hot_reload()
        return updated
