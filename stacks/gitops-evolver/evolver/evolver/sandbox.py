"""Isolated Sandbox Verification, GitOps Branching, and Deployer Integration for GitOps Evolver.

Key design invariants:
- `evolver-worker` calls `execute_sandbox_job()` strictly inside `/work/dev-sandboxes/` with ZERO
  `docker.sock`, ZERO Forgejo SSH keys, and ZERO direct writes to `/vault` or live stacks.
- `evolver-web` calls `approve_proposal()`, `manual_edit_proposal()`, `revert_proposal()`, and
  `retry_proposal_push()`, holding the Forgejo SSH key and `DEPLOYER_INTERNAL_TOKEN`.
- Cross-process Git writes to `/vault` are serialized via `fcntl.flock` on `/vault/.git/study-vault.lock`.
- No `supervisor.py` or `PYTHONPATH` overlay hacks: approved stack changes are merged to Git and
  rolled out by `gitops-deployer` via `docker compose build && up -d` with automatic tag rollback.
"""

from __future__ import annotations

import contextlib
import difflib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx
import yaml

from evolver.db import EvolverDatabase
from evolver.targets import (
    EvolutionTarget,
    get_target,
    is_allowed_stack_path,
    is_allowed_vault_system_path,
    is_protected_deletion,
)

LogCallback = Callable[[str], None]

CONVENTIONAL_HEADER_RE = re.compile(
    r"^(feat|fix|refactor|docs|test|chore|perf|ci|build)(\([a-z0-9._/-]+\))?!?: [^\s].{2,71}$"
)

_SANDBOX_STRIP_ENV_VARS = (
    "GIT_SSH_COMMAND",
    "EVOLVER_GIT_SSH_KEY",
    "EVOLVER_GIT_KNOWN_HOSTS",
    "EVOLVER_STACKS_REPO_DIR",
    "DEPLOYER_INTERNAL_TOKEN",
    "DEPLOYER_URL",
)


def normalize_conventional_commit(
    raw_msg: str,
    fallback_title: str,
    proposal_id: int | None = None,
) -> str:
    lines = (raw_msg or "").strip().splitlines()
    if lines:
        header = lines[0].strip().encode("ascii", "ignore").decode("ascii")
        if CONVENTIONAL_HEADER_RE.match(header):
            body_lines: list[str] = []
            for ln in lines[1:]:
                clean_ln = ln.encode("ascii", "ignore").decode("ascii").rstrip()
                if not body_lines and not clean_ln.strip():
                    continue
                body_lines.append(clean_ln)
            while body_lines and not body_lines[-1].strip():
                body_lines.pop()
            if body_lines:
                return f"{header}\n\n" + "\n".join(body_lines)
            return header

    ascii_title = re.sub(
        r"[^a-zA-Z0-9 _./:-]+",
        "",
        (fallback_title or "").encode("ascii", "ignore").decode("ascii"),
    ).strip()
    suffix = f" (#{proposal_id})" if proposal_id is not None else ""
    max_len = max(16, 72 - len("feat(system): ") - len(suffix))
    summary = ascii_title[:max_len].strip() or (
        f"apply proposal {proposal_id}" if proposal_id is not None else "improve homelab stack"
    )
    return f"feat(system): {summary}{suffix}"


def _combine_push_statuses(statuses: list[str]) -> str:
    unique = list(dict.fromkeys(s for s in statuses if s))
    if not unique:
        return ""
    failures = [
        s
        for s in unique
        if s.startswith("push_failed:") or s.startswith("merge_failed:") or s == "stacks_repo_out_of_sync"
    ]
    if failures:
        return "; ".join(failures)
    if "pushed" in unique:
        return "pushed"
    return unique[0]


def _snapshot_tree_text(root: Path, filter_fn: Callable[[str], bool] | None = None) -> dict[str, str]:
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


def _safe_join(root: Path, rel_path: str) -> Path:
    """Resolve `root / rel_path` and reject path traversal outside `root`."""
    rel = (rel_path or "").strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise ValueError(f"Unsafe relative path: '{rel_path}'")
    root_resolved = root.resolve()
    dst = (root_resolved / rel).resolve()
    if not dst.is_relative_to(root_resolved):
        raise ValueError(f"Path '{rel_path}' escapes root '{root_resolved}'")
    return dst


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


@contextlib.contextmanager
def cross_process_git_lock(repo_dir: Path, lock_name: str = "study-vault.lock") -> Iterator[None]:
    """Acquire an OS-level flock inside `<repo>/.git/<lock_name>` to serialize multi-container Git ops."""
    git_dir = repo_dir / ".git"
    lock_path = (git_dir / lock_name) if git_dir.is_dir() else (repo_dir / f".{lock_name}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@dataclass
class SandboxContext:
    job: dict[str, Any]
    target: EvolutionTarget
    sandbox_dir: Path
    vault_sandbox_dir: Path | None
    stack_sandbox_dir: Path | None
    proposal_history: list[dict[str, Any]]
    rework_proposal: dict[str, Any] | None = None


class DeployerClient:
    """HTTP client talking to the bounded gitops-deployer container on internal agent-bus."""

    def __init__(self, base_url: str = "", token: str = "", timeout: float = 660.0):
        self.base_url = (base_url or os.environ.get("DEPLOYER_URL", "http://gitops-deployer:8095")).rstrip("/")
        self.token = token or os.environ.get("DEPLOYER_INTERNAL_TOKEN", "")
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def list_stacks(self) -> list[dict[str, Any]]:
        if not self.base_url or not self.token:
            return []
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(f"{self.base_url}/api/stacks", headers=self._headers())
                resp.raise_for_status()
                return list(resp.json().get("stacks") or [])
        except Exception:
            return []

    def deploy(
        self,
        *,
        stack: str,
        remote: str = "forgejo",
        branch: str = "master",
        expected_commit: str = "",
        health_url: str = "",
        skip_git_pull: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "stack": stack,
            "remote": remote,
            "branch": branch,
            "expected_commit": expected_commit,
            "health_url": health_url,
            "skip_git_pull": skip_git_pull,
        }
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/deploy", json=payload, headers=self._headers())
            if resp.status_code >= 400:
                raise RuntimeError(f"gitops-deployer HTTP {resp.status_code}: {resp.text[:300]}")
            return resp.json()

    def rollback(self, *, stack: str, target_commit: str = "", health_url: str = "") -> dict[str, Any]:
        payload = {
            "stack": stack,
            "target_commit": target_commit,
            "health_url": health_url,
        }
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/rollback", json=payload, headers=self._headers())
            if resp.status_code >= 400:
                raise RuntimeError(f"gitops-deployer rollback HTTP {resp.status_code}: {resp.text[:300]}")
            return resp.json()


class SandboxManager:
    """Manages isolated `/work/dev-sandboxes` runs, 5-gate verification, Git branching, and GitOps rollout."""

    def __init__(
        self,
        *,
        db: EvolverDatabase,
        vault_dir: Path | str | None,
        stacks_src_dir: Path | str,
        work_dir: Path | str,
        stacks_repo_dir: Path | str | None = None,
        allowed_stacks: set[str] | None = None,
        forgejo_remote: str = "forgejo",
        ssh_key_path: Path | str | None = None,
        known_hosts_path: Path | str | None = None,
        deployer: DeployerClient | None = None,
    ):
        self.db = db
        self.vault_dir = Path(vault_dir) if vault_dir else None
        self.stacks_src_dir = Path(stacks_src_dir)
        self.work_dir = Path(work_dir)
        raw_repo = stacks_repo_dir if stacks_repo_dir is not None else os.environ.get("EVOLVER_STACKS_REPO_DIR", "")
        self.stacks_repo_dir: Path | None = Path(raw_repo) if str(raw_repo).strip() else None
        self.allowed_stacks = allowed_stacks if allowed_stacks is not None else {"study-hub"}
        self.forgejo_remote = (forgejo_remote or "forgejo").strip()
        raw_key = ssh_key_path if ssh_key_path is not None else os.environ.get("EVOLVER_GIT_SSH_KEY", "")
        self.ssh_key_path: Path | None = Path(raw_key) if str(raw_key).strip() else None
        raw_kh = known_hosts_path if known_hosts_path is not None else os.environ.get("EVOLVER_GIT_KNOWN_HOSTS", "")
        self.known_hosts_path: Path | None = Path(raw_kh) if str(raw_kh).strip() else None
        self.deployer = deployer
        self.sandboxes_root = self.work_dir / "dev-sandboxes"
        self.sandboxes_root.mkdir(parents=True, exist_ok=True)
        self._thread_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Git Helpers (used by control plane / vault snapshot)
    # ------------------------------------------------------------------
    def _git_env(self, *, use_ssh: bool = False) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env.pop("GIT_SSH_COMMAND", None)
        if use_ssh and self.ssh_key_path is not None and self.ssh_key_path.is_file():
            ssh_parts = [
                "ssh",
                "-i",
                shlex.quote(str(self.ssh_key_path)),
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "BatchMode=yes",
            ]
            if self.known_hosts_path is not None and self.known_hosts_path.is_file():
                ssh_parts.extend(
                    [
                        "-o",
                        f"UserKnownHostsFile={shlex.quote(str(self.known_hosts_path))}",
                        "-o",
                        "StrictHostKeyChecking=yes",
                    ]
                )
            else:
                ssh_parts.extend(["-o", "StrictHostKeyChecking=accept-new"])
            env["GIT_SSH_COMMAND"] = " ".join(ssh_parts)
        return env

    def _run_git(
        self,
        repo_dir: Path,
        args: list[str],
        *,
        check: bool = True,
        use_ssh: bool = False,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        author_name = (os.environ.get("EVOLVER_GIT_AUTHOR_NAME") or "gitops-evolver").strip()
        author_email = (os.environ.get("EVOLVER_GIT_AUTHOR_EMAIL") or "gitops-evolver@testudines.local").strip()
        cmd = [
            "git",
            "-c",
            "safe.directory=*",
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            *args,
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            env=self._git_env(use_ssh=use_ssh),
            timeout=timeout,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc

    def _has_remote(self, repo_dir: Path, remote: str | None = None) -> bool:
        rem = (remote or self.forgejo_remote).strip()
        if not rem:
            return False
        return self._run_git(repo_dir, ["remote", "get-url", rem], check=False).returncode == 0

    def _current_branch(self, repo_dir: Path) -> str:
        proc = self._run_git(repo_dir, ["symbolic-ref", "--short", "HEAD"], check=False)
        return proc.stdout.strip() or "main"

    def _branch_exists(self, repo_dir: Path, branch_name: str) -> bool:
        return (
            self._run_git(
                repo_dir, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"], check=False
            ).returncode
            == 0
        )

    def _best_effort_push(self, repo_dir: Path, refspecs: list[str]) -> tuple[str, str]:
        if not refspecs or not self._has_remote(repo_dir):
            return "local_only", ""
        try:
            proc = self._run_git(
                repo_dir,
                ["push", self.forgejo_remote, *refspecs],
                check=False,
                use_ssh=True,
                timeout=25.0,
            )
        except subprocess.TimeoutExpired as exc:
            err = f"git push timed out after {exc.timeout}s"
            return f"push_failed: {err}", err
        if proc.returncode == 0:
            return "pushed", ""
        err = (proc.stderr or proc.stdout or "git push failed").strip().replace("\n", " ")
        return f"push_failed: {err[:180]}", err

    def _stacks_repo_ready(self) -> Path | None:
        if self.stacks_repo_dir is None:
            return None
        if (self.stacks_repo_dir / ".git").exists():
            return self.stacks_repo_dir
        return None

    def _sync_stacks_repo(self, repo_dir: Path) -> None:
        with self._thread_lock, cross_process_git_lock(repo_dir, "stacks-repo.lock"):
            if not self._has_remote(repo_dir):
                return
            try:
                self._run_git(repo_dir, ["fetch", self.forgejo_remote], check=False, use_ssh=True, timeout=20.0)
            except subprocess.TimeoutExpired:
                return
            if self._run_git(repo_dir, ["status", "--porcelain"], check=False).stdout.strip():
                return
            cur = self._current_branch(repo_dir)
            remote_ref = f"refs/remotes/{self.forgejo_remote}/{cur}"
            if self._run_git(repo_dir, ["show-ref", "--verify", "--quiet", remote_ref], check=False).returncode == 0:
                self._run_git(repo_dir, ["merge", "--ff-only", f"{self.forgejo_remote}/{cur}"], check=False)

    def _resolve_stack_source(self, target: EvolutionTarget) -> Path:
        repo = self._stacks_repo_ready()
        if repo is not None and (repo / target.stack_dir).is_dir():
            return repo / target.stack_dir
        cand = self.stacks_src_dir / target.stack_dir
        if cand.is_dir():
            return cand
        raise FileNotFoundError(f"Target stack directory not found: {target.stack_dir}")

    # ------------------------------------------------------------------
    # Sandbox Workspace Setup (Read-Only Source Copy -> /work/dev-sandboxes)
    # ------------------------------------------------------------------
    def _prepare_sandbox_workspace(
        self,
        sandbox_id: str,
        target: EvolutionTarget,
    ) -> tuple[Path, Path | None, Path | None]:
        sb_dir = self.sandboxes_root / sandbox_id
        if sb_dir.exists():
            shutil.rmtree(sb_dir, ignore_errors=True)
        sb_dir.mkdir(parents=True, exist_ok=True)
        (sb_dir / "tmp").mkdir(parents=True, exist_ok=True)

        vault_sb: Path | None = None
        if target.include_vault and self.vault_dir is not None and self.vault_dir.is_dir():
            vault_sb = sb_dir / "vault"
            shutil.copytree(
                self.vault_dir,
                vault_sb,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "*.pdf", "*.apkg"),
            )

        stack_sb: Path | None = None
        if target.kind == "stack" and target.stack_dir:
            src_stack = self._resolve_stack_source(target)
            stack_sb = sb_dir / "stack"
            shutil.copytree(
                src_stack,
                stack_sb,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".env*", "*.db", ".pytest_cache"),
            )

        return sb_dir, vault_sb, stack_sb

    def _cleanup_sandbox_workspace(self, sb_dir: Path) -> None:
        shutil.rmtree(sb_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # 5-Gate Independent Pre-Flight Verification
    # ------------------------------------------------------------------
    def collect_and_verify_changes(
        self,
        *,
        target: EvolutionTarget,
        vault_sb: Path | None,
        stack_sb: Path | None,
        before_vault_all: dict[str, str],
        before_stack_all: dict[str, str],
        on_log: LogCallback | None = None,
    ) -> tuple[list[dict[str, Any]], str, str, str]:
        log = on_log or (lambda _msg: None)
        report_lines: list[str] = []

        after_vault_all = _snapshot_tree_text(vault_sb) if vault_sb is not None else {}
        after_stack_all = _snapshot_tree_text(stack_sb) if stack_sb is not None else {}

        changed_entries: list[dict[str, Any]] = []
        diff_chunks: list[str] = []
        touched_vault = False
        touched_stack = False

        # Gate 1: Strict Path Whitelist, YAML Syntax, & Atomic Diff Bounds
        for rel in sorted(set(before_vault_all.keys()) | set(after_vault_all.keys())):
            orig = before_vault_all.get(rel, "")
            prop = after_vault_all.get(rel, "")
            if orig == prop:
                continue
            if not is_allowed_vault_system_path(rel):
                raise ValueError(
                    f"[Gate 1 FAILED] Forbidden modification in vault path '{rel}' "
                    "(only scripts/, .agents/skills/, 98_Sablony/, docs/, AGENTS.md, README.md, LaTeX Makra.md allowed)."
                )
            if rel == "scripts/validate_notes.py" and prop == "":
                raise ValueError("[Gate 1 FAILED] Deleting scripts/validate_notes.py is forbidden.")
            touched_vault = True
            changed_entries.append(
                {
                    "repo": "vault",
                    "stack": "",
                    "path": rel,
                    "original_sha256": _sha256_text(orig),
                    "original_content": orig,
                    "proposed_content": prop,
                }
            )
            diff_chunks.append(_unified_repo_diff("study-vault", rel, orig, prop))

        for rel in sorted(set(before_stack_all.keys()) | set(after_stack_all.keys())):
            orig = before_stack_all.get(rel, "")
            prop = after_stack_all.get(rel, "")
            if orig == prop:
                continue
            if not is_allowed_stack_path(target.name, rel):
                raise ValueError(f"[Gate 1 FAILED] Forbidden modification in stack '{target.name}' path '{rel}'.")
            if orig != "" and prop == "" and is_protected_deletion(target.name, rel):
                raise ValueError(f"[Gate 1 FAILED] Deleting protected file '{rel}' in stack '{target.name}' is forbidden.")
            if Path(rel).suffix.lower() in {".yaml", ".yml"} and prop.strip():
                try:
                    parsed = yaml.safe_load(prop)
                    if rel == "compose.yaml" and (not isinstance(parsed, dict) or "services" not in parsed):
                        raise ValueError("compose.yaml must define a top-level 'services' mapping")
                except Exception as exc:
                    raise ValueError(f"[Gate 1 FAILED] Invalid YAML in '{rel}': {exc}") from exc
            touched_stack = True
            changed_entries.append(
                {
                    "repo": "stack",
                    "stack": target.name,
                    "path": rel,
                    "original_sha256": _sha256_text(orig),
                    "original_content": orig,
                    "proposed_content": prop,
                }
            )
            diff_chunks.append(_unified_repo_diff(target.stack_dir or f"stacks/{target.name}", rel, orig, prop))

        if not changed_entries:
            raise ValueError("[Gate 1 FAILED] Sandbox produced zero file changes.")
        if len(changed_entries) > 20:
            raise ValueError(f"[Gate 1 FAILED] Proposal touched {len(changed_entries)} files (max 20 allowed).")

        report_lines.append(f"[Gate 1 OK] Whitelist, YAML & bounds verified ({len(changed_entries)} file(s)).")
        log(report_lines[-1])

        # Gate 2: Python Bytecode / Syntax Compilation
        py_targets: list[Path] = []
        if stack_sb is not None:
            py_targets.extend(sorted(stack_sb.rglob("*.py")))
        if vault_sb is not None and (vault_sb / "scripts").is_dir():
            py_targets.extend(sorted((vault_sb / "scripts").rglob("*.py")))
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

        # Gate 3: Stack Unit & Integration Test Suite
        if stack_sb is not None and (stack_sb / "tests").is_dir():
            with tempfile.TemporaryDirectory(dir=str(self.sandboxes_root)) as test_iso_raw:
                test_iso = Path(test_iso_raw)
                test_env = os.environ.copy()
                for var in _SANDBOX_STRIP_ENV_VARS:
                    test_env.pop(var, None)
                test_env["PYTHONPATH"] = str(stack_sb)
                if vault_sb is not None:
                    test_env["STUDY_VAULT_DIR"] = str(vault_sb)
                test_env["STUDY_HUB_DATA_DIR"] = str(test_iso / "data")
                test_env["STUDY_HUB_WORK_DIR"] = str(test_iso / "work")
                test_env["STUDY_HUB_HOME_DIR"] = str(test_iso / "home")
                test_env["AGY_QUOTA_URL"] = ""
                test_env["EVOLVER_INTERNAL_URL"] = ""

                has_pytest = (
                    subprocess.run([sys.executable, "-c", "import pytest"], capture_output=True, check=False).returncode
                    == 0
                )
                test_cmd = (
                    [sys.executable, "-m", "pytest", str(stack_sb / "tests"), "-q"]
                    if has_pytest
                    else [sys.executable, "-m", "unittest", "discover", "-s", str(stack_sb / "tests"), "-p", "test_*.py"]
                )
                proc_tests = subprocess.run(
                    test_cmd,
                    cwd=str(stack_sb),
                    env=test_env,
                    capture_output=True,
                    text=True,
                    timeout=240,
                    check=False,
                )
                out_tail = (proc_tests.stdout + "\n" + proc_tests.stderr).strip()[-1200:]
                if proc_tests.returncode != 0:
                    raise ValueError(f"[Gate 3 FAILED] tests failed (rc={proc_tests.returncode}):\n{out_tail}")
                runner_name = "pytest" if has_pytest else "unittest"
                report_lines.append(f"[Gate 3 OK] {runner_name} suite passed:\n{out_tail[-350:]}")
                log(f"[Gate 3 OK] {runner_name} suite passed.")

        # Gate 4: Production Vault Dry-Run Validation (`validate_notes.py --verify-calc`)
        if vault_sb is not None and (vault_sb / "scripts" / "validate_notes.py").is_file():
            validator_script = vault_sb / "scripts" / "validate_notes.py"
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
                raise ValueError(f"[Gate 4 FAILED] Vault validation failed:\n{val_out[-1200:]}")
            report_lines.append(f"[Gate 4 OK] validate_notes.py --verify-calc passed ({val_out[-240:]})")
            log("[Gate 4 OK] Production vault validation passed.")

        # Gate 5: FastAPI HTTP Smoke Check (for study-hub)
        if stack_sb is not None and target.name == "study-hub" and (stack_sb / "app" / "main.py").is_file():
            with tempfile.TemporaryDirectory(dir=str(self.sandboxes_root)) as smoke_raw:
                smoke_code = (
                    "import sys\n"
                    "from pathlib import Path\n"
                    "try:\n"
                    "    from fastapi.testclient import TestClient\n"
                    "except ImportError:\n"
                    "    print('SKIP_NO_FASTAPI')\n"
                    "    sys.exit(0)\n"
                    "from app.main import create_app, create_context\n"
                    "base = Path(sys.argv[1])\n"
                    "(base / 'vault').mkdir(parents=True, exist_ok=True)\n"
                    "ctx = create_context(vault_dir=base/'vault', data_dir=base/'data', work_dir=base/'work', quota_url='')\n"
                    "app = create_app(ctx)\n"
                    "client = TestClient(app)\n"
                    "for ep in ('/', '/api/health', '/api/settings', '/api/diffs'):\n"
                    "    r = client.get(ep)\n"
                    "    assert r.status_code == 200, f'{ep} returned {r.status_code}: {r.text[:200]}'\n"
                    "print('FASTAPI_SMOKE_OK')\n"
                )
                smoke_env = os.environ.copy()
                for var in _SANDBOX_STRIP_ENV_VARS:
                    smoke_env.pop(var, None)
                smoke_env["PYTHONPATH"] = str(stack_sb)
                smoke_env["AGY_QUOTA_URL"] = ""
                smoke_env["EVOLVER_INTERNAL_URL"] = ""
                proc_smoke = subprocess.run(
                    [sys.executable, "-c", smoke_code, smoke_raw],
                    cwd=str(stack_sb),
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

        if touched_vault and touched_stack:
            scope = f"{target.name}+vault"
        elif touched_stack:
            scope = target.name
        else:
            scope = "study-vault"

        return changed_entries, scope, "\n".join(diff_chunks), "\n".join(report_lines)

    # ------------------------------------------------------------------
    # Worker-Side: Unprivileged Sandbox Execution
    # ------------------------------------------------------------------
    def execute_sandbox_job(
        self,
        *,
        job: dict[str, Any],
        provider: Any,
        on_log: LogCallback,
        rework_proposal_id: int | None = None,
    ) -> dict[str, Any]:
        target = get_target(str(job.get("target") or "study-hub"), allowed_stacks=self.allowed_stacks)
        sb_dir, vault_sb, stack_sb = self._prepare_sandbox_workspace(f"job-{job['id']}", target)
        try:
            before_vault_all = _snapshot_tree_text(vault_sb) if vault_sb is not None else {}
            before_stack_all = _snapshot_tree_text(stack_sb) if stack_sb is not None else {}

            rework_prop = self.db.get_proposal(rework_proposal_id) if rework_proposal_id else None
            if rework_prop:
                for entry in rework_prop.get("files") or []:
                    target_root = vault_sb if entry.get("repo") == "vault" else stack_sb
                    rel = str(entry.get("path") or "").lstrip("/")
                    if target_root is None or not rel:
                        continue
                    dst = _safe_join(target_root, rel)
                    prop_text = str(entry.get("proposed_content") or "")
                    if prop_text == "" and dst.is_file():
                        dst.unlink()
                    else:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_text(prop_text, encoding="utf-8")

            sb_ctx = SandboxContext(
                job=job,
                target=target,
                sandbox_dir=sb_dir,
                vault_sandbox_dir=vault_sb,
                stack_sandbox_dir=stack_sb,
                proposal_history=self.db.list_proposals(limit=30),
                rework_proposal=rework_prop,
            )

            on_log(f"[sandbox] Initialized isolated dev sandbox for target='{target.name}' at {sb_dir}")
            meta = provider.run_sandbox(sb_ctx, on_log)

            meta_file = sb_dir / "PROPOSAL.json"
            file_meta: dict[str, Any] = {}
            if meta_file.is_file():
                try:
                    file_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    file_meta = {}
                meta_file.unlink(missing_ok=True)

            changed_entries, scope, unified_diff, test_report = self.collect_and_verify_changes(
                target=target,
                vault_sb=vault_sb,
                stack_sb=stack_sb,
                before_vault_all=before_vault_all,
                before_stack_all=before_stack_all,
                on_log=on_log,
            )

            title = (
                str(file_meta.get("title") or meta.get("title") or "").strip()
                or (rework_prop["title"] if rework_prop else f"Vylepseni {target.name}")
            )
            rationale = (
                str(file_meta.get("rationale") or meta.get("rationale") or "").strip()
                or str(meta.get("summary") or "Overeno 5stupnovou sandbox branou.")
            )
            raw_commit_msg = str(file_meta.get("commit_message") or meta.get("commit_message") or "").strip()

            if rework_prop:
                proposal = self.db.update_proposal(
                    int(rework_prop["id"]),
                    job_id=job["id"],
                    target=target.name,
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
                    target=target.name,
                    scope=scope,
                    title=title,
                    rationale=rationale,
                    files=changed_entries,
                    unified_diff=unified_diff,
                    test_output=test_report,
                    status="pending",
                )

            prop_id = int(proposal["id"])
            branch_name = str(proposal.get("branch_name") or "").strip() or f"agent/proposal-{prop_id}"
            commit_msg = normalize_conventional_commit(raw_commit_msg, title, prop_id)
            updated = self.db.update_proposal(
                prop_id,
                branch_name=branch_name,
                commit_message=commit_msg,
                push_status="pending_branch_sync",
            )
            assert updated is not None
            return updated
        finally:
            self._cleanup_sandbox_workspace(sb_dir)

    # ------------------------------------------------------------------
    # Control-Plane Git Operations (`evolver-web` with SSH + Deployer)
    # ------------------------------------------------------------------
    def _commit_proposal_branch(
        self,
        repo_dir: Path,
        lock_name: str,
        branch_name: str,
        entries: list[dict[str, Any]],
        commit_msg: str,
        path_prefix: str = "",
    ) -> str:
        prefix = path_prefix.strip("/")
        with self._thread_lock, cross_process_git_lock(repo_dir, lock_name):
            wt_dir = self.sandboxes_root / f"git-op-{uuid.uuid4().hex[:8]}"
            self._run_git(repo_dir, ["worktree", "prune"], check=False)
            existed = self._branch_exists(repo_dir, branch_name)
            if existed:
                self._run_git(repo_dir, ["worktree", "add", str(wt_dir), branch_name])
            else:
                self._run_git(repo_dir, ["worktree", "add", "-b", branch_name, str(wt_dir), "HEAD"])

            try:
                target_paths: set[str] = set()
                for e in entries:
                    rel = str(e["path"]).lstrip("/")
                    repo_rel = f"{prefix}/{rel}" if prefix else rel
                    target_paths.add(repo_rel)
                    dst = _safe_join(wt_dir, repo_rel)
                    new_text = str(e.get("proposed_content") or "")
                    if new_text == "":
                        dst.unlink(missing_ok=True)
                    else:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_text(new_text, encoding="utf-8")

                if target_paths:
                    self._run_git(wt_dir, ["add", "-A", "--", *sorted(target_paths)])
                if self._run_git(wt_dir, ["diff", "--cached", "--name-only"]).stdout.strip():
                    self._run_git(wt_dir, ["commit", "-m", commit_msg])
                return self._run_git(wt_dir, ["rev-parse", "HEAD"]).stdout.strip()
            finally:
                self._run_git(repo_dir, ["worktree", "remove", "--force", str(wt_dir)], check=False)
                shutil.rmtree(wt_dir, ignore_errors=True)
                self._run_git(repo_dir, ["worktree", "prune"], check=False)

    def _merge_proposal_branch(
        self,
        repo_dir: Path,
        lock_name: str,
        branch_name: str,
        touched_rel_paths: list[str],
        merge_msg: str,
    ) -> str:
        with self._thread_lock, cross_process_git_lock(repo_dir, lock_name):
            if touched_rel_paths:
                st = self._run_git(repo_dir, ["status", "--porcelain", "--", *touched_rel_paths], check=False)
                if st.stdout.strip():
                    raise ValueError(
                        f"Uncommitted local changes on target file(s): {st.stdout.strip()}. Commit/discard first."
                    )

            proc = self._run_git(
                repo_dir,
                ["merge", "--no-ff", "--no-edit", "-m", merge_msg, branch_name],
                check=False,
            )
            if proc.returncode != 0:
                self._run_git(repo_dir, ["merge", "--abort"], check=False)
                detail = (proc.stderr or proc.stdout).strip()[-400:]
                raise ValueError(f"Git merge --no-ff of '{branch_name}' failed: {detail}")
            return self._run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()

    def _revert_commit(self, repo_dir: Path, lock_name: str, commit_sha: str) -> str:
        with self._thread_lock, cross_process_git_lock(repo_dir, lock_name):
            rev_proc = self._run_git(repo_dir, ["rev-list", "--parents", "-n", "1", commit_sha], check=False)
            is_merge = len(rev_proc.stdout.strip().split()) >= 3
            cmd = ["revert", "--no-edit", "-m", "1", commit_sha] if is_merge else ["revert", "--no-edit", commit_sha]
            proc = self._run_git(repo_dir, cmd, check=False)
            if proc.returncode != 0:
                self._run_git(repo_dir, ["revert", "--abort"], check=False)
                raise ValueError(f"Git revert of {commit_sha[:8]} failed: {(proc.stderr or proc.stdout).strip()}")
            return self._run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()

    def sync_proposal_branch(self, proposal_id: int) -> dict[str, Any]:
        """Commit a verified proposal onto `agent/proposal-<id>` and push best-effort to Forgejo."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        target = get_target(str(prop.get("target") or "study-hub"), allowed_stacks=self.allowed_stacks)
        files = prop.get("files") or []
        branch_name = str(prop.get("branch_name") or f"agent/proposal-{proposal_id}")
        commit_msg = normalize_conventional_commit(
            str(prop.get("commit_message") or ""), str(prop.get("title") or ""), proposal_id
        )

        vault_entries = [e for e in files if e.get("repo") == "vault"]
        stack_entries = [e for e in files if e.get("repo") in {"stack", "hub"}]
        push_statuses: list[str] = []

        if vault_entries and self.vault_dir is not None and (self.vault_dir / ".git").exists():
            self._commit_proposal_branch(self.vault_dir, "study-vault.lock", branch_name, vault_entries, commit_msg)
            st_v, _ = self._best_effort_push(self.vault_dir, [branch_name])
            push_statuses.append(st_v)

        if stack_entries:
            stacks_repo = self._stacks_repo_ready()
            if stacks_repo is not None:
                self._sync_stacks_repo(stacks_repo)
                self._commit_proposal_branch(
                    stacks_repo,
                    "stacks-repo.lock",
                    branch_name,
                    stack_entries,
                    commit_msg,
                    path_prefix=target.stack_dir,
                )
                st_s, _ = self._best_effort_push(stacks_repo, [branch_name])
                push_statuses.append(st_s)

        updated = self.db.update_proposal(
            proposal_id,
            branch_name=branch_name,
            commit_message=commit_msg,
            push_status=_combine_push_statuses(push_statuses) or "local_only",
        )
        assert updated is not None
        return updated

    # ------------------------------------------------------------------
    # 1-Click User Actions (Approve & Deploy / Rework / Manual Edit / Reject / Revert)
    # ------------------------------------------------------------------
    def approve_proposal(self, proposal_id: int) -> dict[str, Any]:
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] not in {"pending", "reworking"}:
            raise ValueError(f"Proposal #{proposal_id} is already '{prop['status']}'")
        files: list[dict[str, Any]] = prop.get("files") or []
        if not files:
            raise ValueError("Proposal contains no file changes.")

        target = get_target(str(prop.get("target") or "study-hub"), allowed_stacks=self.allowed_stacks)
        vault_entries = [e for e in files if e.get("repo") == "vault"]
        stack_entries = [e for e in files if e.get("repo") in {"stack", "hub"}]

        # Pre-flight repo readiness & sync before sandbox verification
        if vault_entries and (self.vault_dir is None or not (self.vault_dir / ".git").exists()):
            raise ValueError("Study vault Git repository is not mounted.")
        stacks_repo: Path | None = None
        if stack_entries:
            stacks_repo = self._stacks_repo_ready()
            if stacks_repo is None:
                raise ValueError("testudines-stacks Git repository is not configured for Evolver.")
            self._sync_stacks_repo(stacks_repo)

        # 1. Fresh 5-gate verification against current live state
        sb_dir, vault_sb, stack_sb = self._prepare_sandbox_workspace(f"approve-{proposal_id}", target)
        try:
            before_vault_all = _snapshot_tree_text(vault_sb) if vault_sb is not None else {}
            before_stack_all = _snapshot_tree_text(stack_sb) if stack_sb is not None else {}

            for entry in files:
                repo = entry.get("repo")
                rel = str(entry.get("path") or "").lstrip("/")
                expected_sha = str(entry.get("original_sha256") or "")
                current_text = before_vault_all.get(rel, "") if repo == "vault" else before_stack_all.get(rel, "")
                if expected_sha and _sha256_text(current_text) != expected_sha:
                    raise ValueError(
                        f"Conflict on '{rel}': underlying file changed since proposal #{proposal_id} was generated. "
                        "Use 'Prepracovat agentem' to rebase it cleanly."
                    )
                target_root = vault_sb if repo == "vault" else stack_sb
                if target_root is None:
                    raise ValueError(f"Missing target sandbox root for repo '{repo}'")
                dst = _safe_join(target_root, rel)
                new_text = str(entry.get("proposed_content") or "")
                if new_text == "":
                    dst.unlink(missing_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(new_text, encoding="utf-8")

            _entries, _scope, _diff, test_report = self.collect_and_verify_changes(
                target=target,
                vault_sb=vault_sb,
                stack_sb=stack_sb,
                before_vault_all=before_vault_all,
                before_stack_all=before_stack_all,
            )
        finally:
            self._cleanup_sandbox_workspace(sb_dir)

        branch_name = str(prop.get("branch_name") or "").strip() or f"agent/proposal-{proposal_id}"
        commit_msg = normalize_conventional_commit(
            str(prop.get("commit_message") or ""), str(prop.get("title") or ""), proposal_id
        )
        merge_header = commit_msg.splitlines()[0]

        vault_commit = ""
        stacks_commit = ""
        push_statuses: list[str] = []
        deploy_status = "not_needed"
        deploy_logs = ""

        def _rollback_vault_if_applied() -> None:
            if vault_commit and self.vault_dir is not None and (self.vault_dir / ".git").exists():
                try:
                    self._revert_commit(self.vault_dir, "study-vault.lock", vault_commit)
                    self._best_effort_push(self.vault_dir, [self._current_branch(self.vault_dir)])
                except Exception:
                    pass

        # 2. Commit latest proposal content & merge vault changes under cross-process flock
        if vault_entries:
            assert self.vault_dir is not None
            self._commit_proposal_branch(self.vault_dir, "study-vault.lock", branch_name, vault_entries, commit_msg)
            vault_rels = [str(e["path"]).lstrip("/") for e in vault_entries]
            vault_commit = self._merge_proposal_branch(
                self.vault_dir,
                "study-vault.lock",
                branch_name,
                vault_rels,
                f"merge: {merge_header} (#{proposal_id})",
            )
            cur_v = self._current_branch(self.vault_dir)
            st_v, _ = self._best_effort_push(self.vault_dir, [cur_v, branch_name])
            push_statuses.append(st_v)

        # 3. Commit latest proposal content, merge into testudines-stacks, push to Forgejo, and deploy
        final_status = "approved"
        if stack_entries:
            assert stacks_repo is not None
            self._commit_proposal_branch(
                stacks_repo,
                "stacks-repo.lock",
                branch_name,
                stack_entries,
                commit_msg,
                path_prefix=target.stack_dir,
            )
            touched_s = [f"{target.stack_dir}/{str(e['path']).lstrip('/')}" for e in stack_entries]
            try:
                stacks_commit = self._merge_proposal_branch(
                    stacks_repo,
                    "stacks-repo.lock",
                    branch_name,
                    touched_s,
                    f"merge: {merge_header} (#{proposal_id})",
                )
            except Exception:
                _rollback_vault_if_applied()
                raise
            cur_s = self._current_branch(stacks_repo)
            st_s, push_err = self._best_effort_push(stacks_repo, [cur_s, branch_name])
            push_statuses.append(st_s)

            if self.deployer is not None and self.deployer.token:
                if st_s.startswith("push_failed:"):
                    deploy_status = f"push_failed_before_deploy: {push_err[:160]}"
                    deploy_logs = push_err
                    self._revert_commit(stacks_repo, "stacks-repo.lock", stacks_commit)
                    _rollback_vault_if_applied()
                    final_status = "rolled_back"
                    self.db.record_deploy(
                        proposal_id=proposal_id,
                        stack=target.name,
                        action="deploy",
                        status="rolled_back",
                        previous_commit="",
                        deployed_commit="",
                        reason=f"Skipped deploy because Forgejo push failed: {push_err[:180]}",
                        logs=deploy_logs,
                    )
                else:
                    try:
                        dep_res = self.deployer.deploy(
                            stack=target.name,
                            remote=self.forgejo_remote,
                            branch=cur_s,
                            expected_commit=stacks_commit,
                            health_url=target.health_url,
                        )
                        deploy_status = str(dep_res.get("status") or "unknown")
                        deploy_logs = str(dep_res.get("logs") or "")
                        self.db.record_deploy(
                            proposal_id=proposal_id,
                            stack=target.name,
                            action="deploy",
                            status=deploy_status,
                            previous_commit=str(dep_res.get("previous_commit") or ""),
                            deployed_commit=str(dep_res.get("deployed_commit") or ""),
                            reason=str(dep_res.get("reason") or ""),
                            logs=deploy_logs,
                        )
                        if deploy_status != "deployed":
                            # Auto-revert stacks merge commit (and vault commit if any) so Forgejo matches rolled-back host state
                            self._revert_commit(stacks_repo, "stacks-repo.lock", stacks_commit)
                            self._best_effort_push(stacks_repo, [cur_s])
                            _rollback_vault_if_applied()
                            final_status = "rolled_back"
                    except Exception as exc:
                        deploy_status = f"deploy_error: {str(exc)[:180]}"
                        deploy_logs = str(exc)
                        self._revert_commit(stacks_repo, "stacks-repo.lock", stacks_commit)
                        self._best_effort_push(stacks_repo, [cur_s])
                        _rollback_vault_if_applied()
                        final_status = "rolled_back"
                        self.db.record_deploy(
                            proposal_id=proposal_id,
                            stack=target.name,
                            action="deploy",
                            status="rolled_back",
                            previous_commit="",
                            deployed_commit="",
                            reason=str(exc)[:200],
                            logs=deploy_logs,
                        )
            else:
                deploy_status = "git_merged_only"

        updated = self.db.update_proposal(
            proposal_id,
            test_output=test_report,
            status=final_status,
            branch_name=branch_name,
            commit_message=commit_msg,
            push_status=_combine_push_statuses(push_statuses) or str(prop.get("push_status") or ""),
            vault_applied_commit=vault_commit,
            stacks_applied_commit=stacks_commit,
            deploy_status=deploy_status,
            deploy_logs=deploy_logs,
        )
        assert updated is not None
        return updated

    def rework_proposal(self, proposal_id: int, feedback: str, provider: str | None = None) -> dict[str, Any]:
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if not feedback.strip():
            raise ValueError("Rework feedback cannot be empty.")
        chosen_provider = provider or self.db.get_setting("default_provider", "agy")
        job = self.db.create_job(
            job_type="rework_proposal",
            target=str(prop.get("target") or "study-hub"),
            title=f"Rework proposal #{proposal_id}: {prop['title'][:48]}",
            prompt=feedback.strip(),
            provider=chosen_provider,
            schedule_mode="immediate",
            rework_proposal_id=proposal_id,
        )
        updated = self.db.update_proposal(proposal_id, status="reworking", feedback=feedback.strip())
        return {"proposal": updated, "job": job}

    def manual_edit_proposal(
        self,
        proposal_id: int,
        edited_files: list[dict[str, str]],
        *,
        approve_immediately: bool = True,
    ) -> dict[str, Any]:
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] not in {"pending", "reworking"}:
            raise ValueError(f"Proposal #{proposal_id} is already '{prop['status']}'")
        if not edited_files:
            raise ValueError("No edited files supplied.")

        target = get_target(str(prop.get("target") or "study-hub"), allowed_stacks=self.allowed_stacks)
        edits_map = {
            (str(f.get("repo")), str(f.get("path")).lstrip("/")): str(f.get("proposed_content", ""))
            for f in edited_files
        }
        sb_dir, vault_sb, stack_sb = self._prepare_sandbox_workspace(f"manual-{proposal_id}", target)
        try:
            before_vault_all = _snapshot_tree_text(vault_sb) if vault_sb is not None else {}
            before_stack_all = _snapshot_tree_text(stack_sb) if stack_sb is not None else {}

            merged_files: list[dict[str, Any]] = []
            for entry in prop.get("files") or []:
                key = (str(entry.get("repo")), str(entry.get("path")).lstrip("/"))
                merged_files.append({**entry, "proposed_content": edits_map.get(key, str(entry.get("proposed_content") or ""))})

            for entry in merged_files:
                target_root = vault_sb if entry.get("repo") == "vault" else stack_sb
                if target_root is None:
                    continue
                dst = _safe_join(target_root, str(entry["path"]).lstrip("/"))
                text = str(entry.get("proposed_content") or "")
                if text == "":
                    dst.unlink(missing_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(text, encoding="utf-8")

            verified_entries, scope, unified_diff, test_report = self.collect_and_verify_changes(
                target=target,
                vault_sb=vault_sb,
                stack_sb=stack_sb,
                before_vault_all=before_vault_all,
                before_stack_all=before_stack_all,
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

        updated = self.sync_proposal_branch(proposal_id)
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
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] != "approved":
            raise ValueError(f"Only approved proposals can be reverted (current status: '{prop['status']}').")

        target = get_target(str(prop.get("target") or "study-hub"), allowed_stacks=self.allowed_stacks)
        push_statuses: list[str] = []
        deploy_status = str(prop.get("deploy_status") or "")
        deploy_logs = str(prop.get("deploy_logs") or "")

        v_sha = str(prop.get("vault_applied_commit") or "").strip()
        if v_sha and self.vault_dir is not None and (self.vault_dir / ".git").exists():
            self._revert_commit(self.vault_dir, "study-vault.lock", v_sha)
            st_v, _ = self._best_effort_push(self.vault_dir, [self._current_branch(self.vault_dir)])
            push_statuses.append(st_v)

        s_sha = str(prop.get("stacks_applied_commit") or "").strip()
        stacks_repo = self._stacks_repo_ready()
        if s_sha and stacks_repo is not None:
            rev_sha = self._revert_commit(stacks_repo, "stacks-repo.lock", s_sha)
            cur_s = self._current_branch(stacks_repo)
            st_s, push_err = self._best_effort_push(stacks_repo, [cur_s])
            push_statuses.append(st_s)
            if self.deployer is not None and self.deployer.token:
                if st_s.startswith("push_failed:"):
                    deploy_status = f"revert_push_failed: {push_err[:160]}"
                    deploy_logs = push_err
                    self.db.record_deploy(
                        proposal_id=proposal_id,
                        stack=target.name,
                        action="revert",
                        status="failed",
                        previous_commit=s_sha,
                        deployed_commit=s_sha,
                        reason=f"Skipped revert deploy because Forgejo push failed: {push_err[:180]}",
                        logs=deploy_logs,
                    )
                else:
                    dep_res = self.deployer.deploy(
                        stack=target.name,
                        remote=self.forgejo_remote,
                        branch=cur_s,
                        expected_commit=rev_sha,
                        health_url=target.health_url,
                    )
                    deploy_status = f"reverted:{dep_res.get('status', 'ok')}"
                    deploy_logs = str(dep_res.get("logs") or "")
                    self.db.record_deploy(
                        proposal_id=proposal_id,
                        stack=target.name,
                        action="revert",
                        status=str(dep_res.get("status") or "rolled_back"),
                        previous_commit=s_sha,
                        deployed_commit=rev_sha,
                        reason=f"User reverted proposal #{proposal_id}",
                        logs=deploy_logs,
                    )

        updated = self.db.update_proposal(
            proposal_id,
            status="reverted",
            push_status=_combine_push_statuses(push_statuses) or str(prop.get("push_status") or ""),
            deploy_status=deploy_status,
            deploy_logs=deploy_logs,
        )
        assert updated is not None
        return updated

    def retry_proposal_push(self, proposal_id: int) -> dict[str, Any]:
        return self.sync_proposal_branch(proposal_id)
