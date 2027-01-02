"""Unified Isolated Sandbox Verification, GitOps Branching, and Deployer Integration.

Key design invariants:
- `evolver-worker` is the ONLY container that runs LLM agents and `verify.checks` (inside
  `/work/dev-sandboxes/` with ZERO `docker.sock`, ZERO Forgejo SSH keys, and ZERO deployer token).
- `evolver-web` holds the Forgejo SSH key and `DEPLOYER_INTERNAL_TOKEN`, and NEVER executes
  repository code (`py_compile` / `verify.checks`). On Approve it performs only pure-Python
  SHA-256 drift detection + Gate 1 path/YAML checks before merging and calling `gitops-deployer`.
- Manual edits in the Web UI enqueue a fast, LLM-free `verify_proposal` job on `evolver-worker`
  which returns the proposal to `pending` once verification finishes.
- All targets share one uniform GitOps pipeline (no `stack` / `vault` / `repo` branching).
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
    SANDBOX_STRIP_ENV_VARS,
    TargetConfig,
    TargetRegistry,
    env_var_name_for_target,
    is_allowed_path,
    is_protected_deletion,
)

LogCallback = Callable[[str], None]

CONVENTIONAL_HEADER_RE = re.compile(
    r"^(feat|fix|refactor|docs|test|chore|perf|ci|build)(\([a-z0-9._/-]+\))?!?: [^\s].{2,71}$"
)

_IGNORED_SNAPSHOT_SUFFIXES = frozenset({".pyc", ".pdf", ".apkg", ".png", ".jpg", ".jpeg", ".webp", ".db"})
_COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".env*", "*.db", ".pytest_cache", "*.pdf", "*.apkg")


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
        f"apply proposal {proposal_id}" if proposal_id is not None else "improve target repository"
    )
    return f"feat(system): {summary}{suffix}"


def _combine_push_statuses(statuses: list[str]) -> str:
    unique = list(dict.fromkeys(s for s in statuses if s))
    if not unique:
        return ""
    failures = [s for s in unique if s.startswith("push_failed:") or s.startswith("merge_failed:")]
    if failures:
        return "; ".join(failures)
    if "pushed" in unique:
        return "pushed"
    return unique[0]


def _entry_target_name(entry: dict[str, Any], default_target: str) -> str:
    t = str(entry.get("target") or "").strip()
    if t:
        return t
    repo = str(entry.get("repo") or "").strip()
    if repo == "vault":
        return "study-vault"
    stack = str(entry.get("stack") or "").strip()
    if stack:
        return stack
    return default_target


def _snapshot_tree_text(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel_parts = path.relative_to(root).parts
        if "__pycache__" in rel_parts or ".pytest_cache" in rel_parts or any(p == ".git" for p in rel_parts):
            continue
        if path.suffix.lower() in _IGNORED_SNAPSHOT_SUFFIXES:
            continue
        rel = path.relative_to(root).as_posix()
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return files


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_join(root: Path, rel_path: str) -> Path:
    """Resolve `root / rel_path` and reject path traversal or symlink escapes outside `root`."""
    rel = (rel_path or "").strip().lstrip("/")
    if not rel or "\\" in rel or ".." in Path(rel).parts:
        raise ValueError(f"Unsafe relative path: '{rel_path}'")
    root_resolved = root.resolve()
    dst = (root_resolved / rel).resolve()
    if not dst.is_relative_to(root_resolved):
        raise ValueError(f"Path '{rel_path}' escapes root '{root_resolved}'")
    return dst


def _unified_repo_diff(prefix: str, rel_path: str, orig: str, prop: str) -> str:
    a_name = "/dev/null" if orig == "" else f"a/{prefix}/{rel_path}"
    b_name = "/dev/null" if prop == "" else f"b/{prefix}/{rel_path}"
    return "".join(
        difflib.unified_diff(
            orig.splitlines(keepends=True),
            prop.splitlines(keepends=True),
            fromfile=a_name,
            tofile=b_name,
        )
    )


@contextlib.contextmanager
def cross_process_git_lock(repo_dir: Path, lock_name: str = "evolver.lock") -> Iterator[None]:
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


def validate_entries_gate1(
    targets_by_name: dict[str, TargetConfig],
    entries: list[dict[str, Any]],
    *,
    default_target: str = "",
) -> list[str]:
    """Pure-Python Gate 1 check shared by `evolver-worker` and `evolver-web`.

    Enforces non-empty diff, max 20 files, path allow/protect globs, protected deletions,
    and YAML validity (including top-level `services` mapping for `compose.yaml`).
    Returns the ordered list of touched target names.
    """
    if not entries:
        raise ValueError("[Gate 1 FAILED] Sandbox produced zero file changes.")
    if len(entries) > 20:
        raise ValueError(f"[Gate 1 FAILED] Proposal touched {len(entries)} files (max 20 allowed).")

    touched: list[str] = []
    for entry in entries:
        tname = _entry_target_name(entry, default_target)
        tgt = targets_by_name.get(tname)
        if tgt is None:
            raise ValueError(f"[Gate 1 FAILED] Unknown or disabled target '{tname}' in proposal entry.")
        rel = str(entry.get("path") or "").strip().lstrip("/")
        if not is_allowed_path(tgt, rel):
            raise ValueError(f"[Gate 1 FAILED] Forbidden modification in '{tgt.name}' path '{rel}'.")
        orig = str(entry.get("original_content") or "")
        prop = str(entry.get("proposed_content") or "")
        if orig != "" and prop == "" and is_protected_deletion(tgt, rel):
            raise ValueError(f"[Gate 1 FAILED] Deleting protected file '{rel}' in target '{tgt.name}' is forbidden.")
        if Path(rel).suffix.lower() in {".yaml", ".yml"} and prop.strip():
            try:
                parsed = yaml.safe_load(prop)
                if Path(rel).name == "compose.yaml" and (not isinstance(parsed, dict) or "services" not in parsed):
                    raise ValueError("compose.yaml must define a top-level 'services' mapping")
            except Exception as exc:
                raise ValueError(f"[Gate 1 FAILED] Invalid YAML in '{tgt.name}/{rel}': {exc}") from exc
        if tgt.name not in touched:
            touched.append(tgt.name)
    return touched


@dataclass
class SandboxContext:
    job: dict[str, Any]
    targets: list[TargetConfig]
    primary_target: TargetConfig
    sandbox_dir: Path
    repo_dirs: dict[str, Path]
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
        target: str = "",
        stack: str = "",
        expected_commit: str = "",
        skip_git_pull: bool = False,
    ) -> dict[str, Any]:
        clean_target = (target or stack).strip()
        payload = {
            "target": clean_target,
            "stack": clean_target,
            "expected_commit": expected_commit,
            "skip_git_pull": skip_git_pull,
        }
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/deploy", json=payload, headers=self._headers())
            if resp.status_code >= 400:
                raise RuntimeError(f"gitops-deployer HTTP {resp.status_code}: {resp.text[:300]}")
            return resp.json()

    def rollback(self, *, target: str = "", stack: str = "", target_commit: str = "") -> dict[str, Any]:
        clean_target = (target or stack).strip()
        payload = {"target": clean_target, "stack": clean_target, "target_commit": target_commit}
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/rollback", json=payload, headers=self._headers())
            if resp.status_code >= 400:
                raise RuntimeError(f"gitops-deployer rollback HTTP {resp.status_code}: {resp.text[:300]}")
            return resp.json()


class SandboxManager:
    """Manages unified `/work/dev-sandboxes` runs, verification, Git branching, and deployment."""

    def __init__(
        self,
        *,
        db: EvolverDatabase,
        registry: TargetRegistry,
        repos_dir: Path | str = "/data/repos",
        stacks_src_dir: Path | str | None = None,
        work_dir: Path | str = "/work",
        ssh_key_path: Path | str | None = None,
        known_hosts_path: Path | str | None = None,
        deployer: DeployerClient | None = None,
    ):
        self.db = db
        self.registry = registry
        self.repos_dir = Path(repos_dir)
        raw_src = stacks_src_dir if stacks_src_dir is not None else os.environ.get("EVOLVER_STACKS_SRC_DIR", "")
        self.stacks_src_dir: Path | None = Path(raw_src) if str(raw_src).strip() else None
        self.work_dir = Path(work_dir)
        raw_key = ssh_key_path if ssh_key_path is not None else os.environ.get("EVOLVER_GIT_SSH_KEY", "")
        self.ssh_key_path: Path | None = Path(raw_key) if str(raw_key).strip() else None
        raw_kh = known_hosts_path if known_hosts_path is not None else os.environ.get("EVOLVER_GIT_KNOWN_HOSTS", "")
        self.known_hosts_path: Path | None = Path(raw_kh) if str(raw_kh).strip() else None
        self.deployer = deployer
        self.sandboxes_root = self.work_dir / "dev-sandboxes"
        self.sandboxes_root.mkdir(parents=True, exist_ok=True)
        self._thread_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Git Helpers & Repository Resolution / Sync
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

    def _has_remote(self, repo_dir: Path, remote: str) -> bool:
        rem = (remote or "forgejo").strip()
        return self._run_git(repo_dir, ["remote", "get-url", rem], check=False).returncode == 0

    def _current_branch(self, repo_dir: Path, fallback: str = "master") -> str:
        proc = self._run_git(repo_dir, ["symbolic-ref", "--short", "HEAD"], check=False)
        return proc.stdout.strip() or fallback

    def _best_effort_push(self, repo_dir: Path, remote: str, refspecs: list[str]) -> tuple[str, str]:
        if not refspecs or not self._has_remote(repo_dir, remote):
            return "local_only", ""
        try:
            proc = self._run_git(
                repo_dir,
                ["push", remote, *refspecs],
                check=False,
                use_ssh=True,
                timeout=30.0,
            )
        except subprocess.TimeoutExpired as exc:
            err = f"git push timed out after {exc.timeout}s"
            return f"push_failed: {err}", err
        if proc.returncode == 0:
            return "pushed", ""
        err = (proc.stderr or proc.stdout or "git push failed").strip().replace("\n", " ")
        return f"push_failed: {err[:180]}", err

    def _resolve_repo_root(self, target: TargetConfig) -> Path:
        if target.git.local_path:
            return Path(target.git.local_path)
        key = target.git.repo_key or target.name
        return self.repos_dir / key

    def _resolve_target_dir_in_repo(self, target: TargetConfig) -> Path:
        root = self._resolve_repo_root(target)
        return (root / target.git.subdir) if target.git.subdir else root

    def _resolve_worker_source(self, target: TargetConfig) -> Path:
        root = self._resolve_repo_root(target)
        cand = (root / target.git.subdir) if target.git.subdir else root
        if cand.is_dir():
            return cand
        if not target.git.local_path and target.git.repo_key == "testudines-stacks" and self.stacks_src_dir is not None:
            fb = (self.stacks_src_dir / target.git.subdir) if target.git.subdir else self.stacks_src_dir
            if fb.is_dir():
                return fb
        raise FileNotFoundError(f"Target '{target.name}' source directory not found: {cand}")

    def _lock_name(self, target: TargetConfig) -> str:
        key = re.sub(r"[^A-Za-z0-9._-]+", "_", target.git.repo_key or target.name)
        return f"{key}.lock"

    def sync_target_repo(self, target: TargetConfig) -> dict[str, str]:
        """Clone (if missing and `repo_url` configured) or fetch & ff-only `default_branch`."""
        repo_root = self._resolve_repo_root(target)
        remote = target.git.remote or "forgejo"
        branch = target.git.default_branch or "master"

        with self._thread_lock:
            if not (repo_root / ".git").exists():
                if target.git.local_path or not target.git.repo_url:
                    return {"target": target.name, "status": "missing_repo", "detail": str(repo_root)}
                repo_root.parent.mkdir(parents=True, exist_ok=True)
                proc = subprocess.run(
                    [
                        "git",
                        "-c",
                        "safe.directory=*",
                        "clone",
                        "--origin",
                        remote,
                        "--branch",
                        branch,
                        target.git.repo_url,
                        str(repo_root),
                    ],
                    env=self._git_env(use_ssh=True),
                    timeout=90.0,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout).strip()[:200]
                    return {"target": target.name, "status": "clone_failed", "detail": err}
                return {"target": target.name, "status": "cloned", "detail": str(repo_root)}

            with cross_process_git_lock(repo_root, self._lock_name(target)):
                if not self._has_remote(repo_root, remote):
                    return {"target": target.name, "status": "local_only", "detail": str(repo_root)}
                try:
                    fproc = self._run_git(
                        repo_root, ["fetch", "--prune", remote], check=False, use_ssh=True, timeout=30.0
                    )
                except subprocess.TimeoutExpired:
                    return {"target": target.name, "status": "fetch_timeout", "detail": remote}
                if fproc.returncode != 0:
                    return {
                        "target": target.name,
                        "status": "fetch_failed",
                        "detail": (fproc.stderr or fproc.stdout).strip()[:200],
                    }
                if self._run_git(repo_root, ["status", "--porcelain"], check=False).stdout.strip():
                    return {"target": target.name, "status": "dirty_skipped", "detail": "uncommitted local changes"}
                cur = self._current_branch(repo_root, branch)
                remote_ref = f"refs/remotes/{remote}/{cur}"
                if self._run_git(repo_root, ["show-ref", "--verify", "--quiet", remote_ref], check=False).returncode == 0:
                    mproc = self._run_git(repo_root, ["merge", "--ff-only", f"{remote}/{cur}"], check=False)
                    if mproc.returncode != 0:
                        return {
                            "target": target.name,
                            "status": "ff_failed",
                            "detail": (mproc.stderr or mproc.stdout).strip()[:200],
                        }
                return {"target": target.name, "status": "synced", "detail": cur}

    def sync_all_targets(self) -> list[dict[str, str]]:
        self.registry.reload()
        results: list[dict[str, str]] = []
        seen_roots: set[Path] = set()
        for tgt in self.registry.list_targets():
            root = self._resolve_repo_root(tgt)
            if root in seen_roots:
                results.append({"target": tgt.name, "status": "shared_repo_synced", "detail": str(root)})
                continue
            seen_roots.add(root)
            results.append(self.sync_target_repo(tgt))
        return results

    # ------------------------------------------------------------------
    # Sandbox Workspace Setup (`evolver-worker`)
    # ------------------------------------------------------------------
    def _prepare_sandbox_workspace(
        self,
        sandbox_id: str,
        targets: list[TargetConfig],
    ) -> tuple[Path, dict[str, Path]]:
        sb_dir = self.sandboxes_root / sandbox_id
        if sb_dir.exists():
            shutil.rmtree(sb_dir, ignore_errors=True)
        (sb_dir / "tmp").mkdir(parents=True, exist_ok=True)
        (sb_dir / "repos").mkdir(parents=True, exist_ok=True)

        repo_dirs: dict[str, Path] = {}
        for tgt in targets:
            src = self._resolve_worker_source(tgt)
            dst = sb_dir / "repos" / tgt.name
            shutil.copytree(src, dst, ignore=_COPY_IGNORE)
            repo_dirs[tgt.name] = dst
        return sb_dir, repo_dirs

    def _cleanup_sandbox_workspace(self, sb_dir: Path) -> None:
        shutil.rmtree(sb_dir, ignore_errors=True)

    @staticmethod
    def _apply_entries_to_sandbox(
        entries: list[dict[str, Any]],
        repo_dirs: dict[str, Path],
        *,
        default_target: str = "",
        strict_roots: bool = False,
    ) -> None:
        for entry in entries:
            tname = _entry_target_name(entry, default_target)
            root = repo_dirs.get(tname)
            if root is None:
                if strict_roots:
                    raise ValueError(f"Missing sandbox directory for target '{tname}'")
                continue
            rel = str(entry.get("path") or "").lstrip("/")
            if not rel:
                continue
            dst = _safe_join(root, rel)
            prop_text = str(entry.get("proposed_content") or "")
            if prop_text == "":
                dst.unlink(missing_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(prop_text, encoding="utf-8")

    # ------------------------------------------------------------------
    # Worker-Only Multi-Gate Verification
    # ------------------------------------------------------------------
    def _resolve_proposal_targets(self, prop: dict[str, Any], extra_targets: list[str] | None = None) -> list[TargetConfig]:
        names: list[str] = []
        primary = str(prop.get("target") or "").strip()
        if primary:
            names.append(primary)
        for t in extra_targets or []:
            if t not in names:
                names.append(t)
        for entry in prop.get("files") or []:
            tname = _entry_target_name(entry, primary)
            if tname and tname not in names:
                names.append(tname)
        return self.registry.resolve_job_targets(names, include_companions=True)

    def collect_and_verify_changes(
        self,
        *,
        targets: list[TargetConfig],
        sb_dir: Path,
        repo_dirs: dict[str, Path],
        before_snapshots: dict[str, dict[str, str]],
        on_log: LogCallback | None = None,
    ) -> tuple[list[dict[str, Any]], str, str, str]:
        log = on_log or (lambda _msg: None)
        report_lines: list[str] = []
        targets_by_name = {t.name: t for t in targets}

        changed_entries: list[dict[str, Any]] = []
        diff_chunks: list[str] = []
        touched_names: list[str] = []

        for tgt in targets:
            rdir = repo_dirs[tgt.name]
            before = before_snapshots.get(tgt.name, {})
            after = _snapshot_tree_text(rdir)
            prefix = f"{tgt.name}/{tgt.git.subdir}".strip("/") if tgt.git.subdir else tgt.name
            tgt_changed = False
            for rel in sorted(set(before.keys()) | set(after.keys())):
                orig = before.get(rel, "")
                prop = after.get(rel, "")
                if orig == prop:
                    continue
                tgt_changed = True
                changed_entries.append(
                    {
                        "target": tgt.name,
                        "path": rel,
                        "original_sha256": _sha256_text(orig),
                        "original_content": orig,
                        "proposed_content": prop,
                    }
                )
                diff_chunks.append(_unified_repo_diff(prefix, rel, orig, prop))
            if tgt_changed:
                touched_names.append(tgt.name)

        # Gate 1: Pure-Python allow/protect/YAML/bounds validation
        validate_entries_gate1(
            targets_by_name,
            changed_entries,
            default_target=targets[0].name if targets else "",
        )
        report_lines.append(
            f"[Gate 1 OK] Whitelist, YAML & bounds verified ({len(changed_entries)} file(s) across {touched_names})."
        )
        log(report_lines[-1])

        # Gate 2: Python syntax compilation for modified .py files
        for tname in touched_names:
            tgt = targets_by_name[tname]
            if not tgt.verify.compile_check:
                continue
            rdir = repo_dirs[tname]
            py_files = [
                rdir / str(e["path"])
                for e in changed_entries
                if e["target"] == tname
                and str(e["path"]).endswith(".py")
                and str(e.get("proposed_content") or "") != ""
                and (rdir / str(e["path"])).is_file()
            ]
            if not py_files:
                continue
            proc_compile = subprocess.run(
                [sys.executable, "-m", "py_compile", *[str(p) for p in py_files]],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc_compile.returncode != 0:
                raise ValueError(
                    f"[Gate 2 FAILED] py_compile failed for '{tname}':\n{(proc_compile.stdout + proc_compile.stderr).strip()}"
                )
            report_lines.append(f"[Gate 2 OK] {tname}: py_compile passed on {len(py_files)} file(s).")
            log(report_lines[-1])

        # Gate 3: Generic target verify.checks executed strictly inside worker sandbox
        base_env = os.environ.copy()
        for var in SANDBOX_STRIP_ENV_VARS:
            base_env.pop(var, None)
        base_env["EVOLVER_SANDBOX_DIR"] = str(sb_dir)
        for r_name, r_path in repo_dirs.items():
            base_env[env_var_name_for_target(r_name)] = str(r_path)

        for tname in touched_names:
            tgt = targets_by_name[tname]
            if not tgt.verify.checks:
                continue
            rdir = repo_dirs[tname]
            with tempfile.TemporaryDirectory(dir=str(self.sandboxes_root)) as tmp_raw:
                check_env = dict(base_env)
                check_env["EVOLVER_TARGET_DIR"] = str(rdir)
                check_env["EVOLVER_TMP_DIR"] = tmp_raw
                for k, v in tgt.verify.env.items():
                    check_env[k] = v

                for idx, cmd in enumerate(tgt.verify.checks, start=1):
                    proc = subprocess.run(
                        ["bash", "-lc", cmd],
                        cwd=str(rdir),
                        env=check_env,
                        capture_output=True,
                        text=True,
                        timeout=240,
                        check=False,
                    )
                    out_tail = (proc.stdout + "\n" + proc.stderr).strip()[-1200:]
                    if proc.returncode != 0:
                        raise ValueError(
                            f"[Gate 3 FAILED] {tname} check #{idx} failed (rc={proc.returncode}):\n{out_tail}"
                        )
                    report_lines.append(f"[Gate 3 OK] {tname} check #{idx} passed:\n{out_tail[-300:]}")
                    log(f"[Gate 3 OK] {tname} check #{idx} passed.")

        scope = "+".join(touched_names)
        return changed_entries, scope, "\n".join(diff_chunks), "\n".join(report_lines)

    # ------------------------------------------------------------------
    # Worker-Side Execution (`evolver-worker`)
    # ------------------------------------------------------------------
    def execute_sandbox_job(
        self,
        *,
        job: dict[str, Any],
        provider: Any,
        on_log: LogCallback,
        rework_proposal_id: int | None = None,
    ) -> dict[str, Any]:
        job_target_names = job.get("targets") or [str(job.get("target") or "")]
        targets = self.registry.resolve_job_targets(job_target_names, include_companions=True)
        primary = targets[0]

        sb_dir, repo_dirs = self._prepare_sandbox_workspace(f"job-{job['id']}", targets)
        try:
            before_snapshots = {name: _snapshot_tree_text(rdir) for name, rdir in repo_dirs.items()}
            rework_prop = self.db.get_proposal(rework_proposal_id) if rework_proposal_id else None
            if rework_prop:
                self._apply_entries_to_sandbox(
                    rework_prop.get("files") or [],
                    repo_dirs,
                    default_target=primary.name,
                )

            sb_ctx = SandboxContext(
                job=job,
                targets=targets,
                primary_target=primary,
                sandbox_dir=sb_dir,
                repo_dirs=repo_dirs,
                proposal_history=self.db.list_proposals(limit=30),
                rework_proposal=rework_prop,
            )
            on_log(f"[sandbox] Initialized sandbox for targets={[t.name for t in targets]} at {sb_dir}")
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
                targets=targets,
                sb_dir=sb_dir,
                repo_dirs=repo_dirs,
                before_snapshots=before_snapshots,
                on_log=on_log,
            )

            title = (
                str(file_meta.get("title") or meta.get("title") or "").strip()
                or (rework_prop["title"] if rework_prop else f"Vylepseni {primary.name}")
            )
            rationale = (
                str(file_meta.get("rationale") or meta.get("rationale") or "").strip()
                or str(meta.get("summary") or "Overeno sandbox branami.")
            )
            raw_commit_msg = str(file_meta.get("commit_message") or meta.get("commit_message") or "").strip()

            if rework_prop:
                proposal = self.db.update_proposal(
                    int(rework_prop["id"]),
                    job_id=job["id"],
                    target=primary.name,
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
                    target=primary.name,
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

    def verify_existing_proposal(self, proposal_id: int, on_log: LogCallback) -> dict[str, Any]:
        """Re-run full Gates 1-3 on an edited proposal inside `evolver-worker` (no LLM)."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        targets = self._resolve_proposal_targets(prop)
        primary = targets[0]

        sb_dir, repo_dirs = self._prepare_sandbox_workspace(f"verify-{proposal_id}-{uuid.uuid4().hex[:6]}", targets)
        try:
            before_snapshots = {name: _snapshot_tree_text(rdir) for name, rdir in repo_dirs.items()}
            self._apply_entries_to_sandbox(
                prop.get("files") or [],
                repo_dirs,
                default_target=primary.name,
                strict_roots=True,
            )
            try:
                verified_entries, scope, unified_diff, test_report = self.collect_and_verify_changes(
                    targets=targets,
                    sb_dir=sb_dir,
                    repo_dirs=repo_dirs,
                    before_snapshots=before_snapshots,
                    on_log=on_log,
                )
            except Exception as exc:
                self.db.update_proposal(
                    proposal_id,
                    status="pending",
                    test_output=f"[verify_proposal FAILED]\n{exc}",
                )
                raise

            updated = self.db.update_proposal(
                proposal_id,
                scope=scope,
                files=verified_entries,
                unified_diff=unified_diff,
                test_output=test_report,
                status="pending",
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
        items: list[tuple[str, dict[str, Any]]],  # (subdir_prefix, entry)
        commit_msg: str,
    ) -> str:
        with self._thread_lock, cross_process_git_lock(repo_dir, lock_name):
            wt_dir = self.sandboxes_root / f"git-op-{uuid.uuid4().hex[:8]}"
            self._run_git(repo_dir, ["worktree", "prune"], check=False)
            self._run_git(repo_dir, ["worktree", "add", "-B", branch_name, str(wt_dir), "HEAD"])
            try:
                target_paths: set[str] = set()
                for prefix, e in items:
                    rel = str(e["path"]).lstrip("/")
                    clean_prefix = prefix.strip("/")
                    repo_rel = f"{clean_prefix}/{rel}" if clean_prefix else rel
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

    def _group_entries_by_repo(
        self,
        targets_by_name: dict[str, TargetConfig],
        entries: list[dict[str, Any]],
        default_target: str,
    ) -> dict[Path, dict[str, Any]]:
        """Group proposal entries by underlying Git repo root to handle shared monorepos cleanly."""
        groups: dict[Path, dict[str, Any]] = {}
        for entry in entries:
            tname = _entry_target_name(entry, default_target)
            tgt = targets_by_name[tname]
            root = self._resolve_repo_root(tgt)
            if root not in groups:
                groups[root] = {
                    "repo_root": root,
                    "lock_name": self._lock_name(tgt),
                    "remote": tgt.git.remote or "forgejo",
                    "default_branch": tgt.git.default_branch or "master",
                    "targets": [],
                    "items": [],
                }
            if tgt not in groups[root]["targets"]:
                groups[root]["targets"].append(tgt)
            groups[root]["items"].append((tgt.git.subdir, entry))
        return groups

    def sync_proposal_branch(self, proposal_id: int) -> dict[str, Any]:
        """Commit a verified proposal onto `agent/proposal-<id>` and push best-effort."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        files = prop.get("files") or []
        targets = self._resolve_proposal_targets(prop)
        targets_by_name = {t.name: t for t in targets}
        branch_name = str(prop.get("branch_name") or f"agent/proposal-{proposal_id}")
        commit_msg = normalize_conventional_commit(
            str(prop.get("commit_message") or ""), str(prop.get("title") or ""), proposal_id
        )

        groups = self._group_entries_by_repo(targets_by_name, files, targets[0].name)
        push_statuses: list[str] = []

        for grp in groups.values():
            repo_root: Path = grp["repo_root"]
            if not (repo_root / ".git").exists():
                push_statuses.append("local_only")
                continue
            self.sync_target_repo(grp["targets"][0])
            self._commit_proposal_branch(repo_root, grp["lock_name"], branch_name, grp["items"], commit_msg)
            st, _ = self._best_effort_push(repo_root, grp["remote"], [f"+{branch_name}"])
            push_statuses.append(st)

        updated = self.db.update_proposal(
            proposal_id,
            branch_name=branch_name,
            commit_message=commit_msg,
            push_status=_combine_push_statuses(push_statuses) or "local_only",
        )
        assert updated is not None
        return updated

    # ------------------------------------------------------------------
    # 1-Click User Actions (`evolver-web` — ZERO repo code execution!)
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

        targets = self._resolve_proposal_targets(prop)
        targets_by_name = {t.name: t for t in targets}
        default_target = targets[0].name

        # 1. Pure-Python Gate 1 validation (NO py_compile, NO verify.checks in evolver-web!)
        touched_names = validate_entries_gate1(targets_by_name, files, default_target=default_target)
        groups = self._group_entries_by_repo(targets_by_name, files, default_target)

        for grp in groups.values():
            repo_root: Path = grp["repo_root"]
            if not (repo_root / ".git").exists():
                raise ValueError(f"Git repository not mounted/cloned: {repo_root}")
            self.sync_target_repo(grp["targets"][0])

        # 2. Pure-Python SHA-256 conflict detection against current HEAD working tree
        for entry in files:
            tname = _entry_target_name(entry, default_target)
            tgt = targets_by_name[tname]
            rel = str(entry.get("path") or "").lstrip("/")
            expected_sha = str(entry.get("original_sha256") or "")
            if not expected_sha:
                continue
            target_dir = self._resolve_target_dir_in_repo(tgt)
            disk_file = _safe_join(target_dir, rel)
            current_text = disk_file.read_text(encoding="utf-8") if disk_file.is_file() else ""
            if _sha256_text(current_text) != expected_sha:
                raise ValueError(
                    f"Conflict on '{tgt.name}/{rel}': underlying file changed since proposal #{proposal_id} "
                    "was verified. Use 'Prepracovat agentem' to rebase it cleanly."
                )

        branch_name = str(prop.get("branch_name") or "").strip() or f"agent/proposal-{proposal_id}"
        commit_msg = normalize_conventional_commit(
            str(prop.get("commit_message") or ""), str(prop.get("title") or ""), proposal_id
        )
        merge_header = commit_msg.splitlines()[0]

        applied_repo_commits: list[tuple[Path, str, str, str, str]] = []  # (root, lock, remote, branch, sha)
        applied_commits_by_target: dict[str, str] = {}
        push_statuses: list[str] = []
        deploy_statuses: list[str] = []
        deploy_logs_chunks: list[str] = []
        final_status = "approved"

        def _rollback_all_git(*, push_revert: bool) -> None:
            nonlocal final_status
            for root, lock_name, remote, br, sha in reversed(applied_repo_commits):
                try:
                    self._revert_commit(root, lock_name, sha)
                    if push_revert:
                        self._best_effort_push(root, remote, [br])
                except Exception:
                    pass
            final_status = "rolled_back"

        # 3. Commit & merge per Git repository
        pushed_by_repo: dict[Path, tuple[str, str]] = {}
        for root, grp in groups.items():
            try:
                self._commit_proposal_branch(root, grp["lock_name"], branch_name, grp["items"], commit_msg)
                touched_rels = [
                    f"{prefix.strip('/')}/{str(e['path']).lstrip('/')}".strip("/") for prefix, e in grp["items"]
                ]
                sha = self._merge_proposal_branch(
                    root,
                    grp["lock_name"],
                    branch_name,
                    touched_rels,
                    f"merge: {merge_header} (#{proposal_id})",
                )
            except Exception:
                _rollback_all_git(push_revert=True)
                raise

            cur_br = self._current_branch(root, grp["default_branch"])
            st_p, push_err = self._best_effort_push(root, grp["remote"], [cur_br, f"+{branch_name}"])
            push_statuses.append(st_p)
            pushed_by_repo[root] = (st_p, push_err)
            applied_repo_commits.append((root, grp["lock_name"], grp["remote"], cur_br, sha))
            for tgt in grp["targets"]:
                applied_commits_by_target[tgt.name] = sha

        # 4. Dispatch deploy per deployable touched target
        for tname in touched_names:
            tgt = targets_by_name[tname]
            if tgt.deploy.mode == "none":
                continue
            root = self._resolve_repo_root(tgt)
            st_p, push_err = pushed_by_repo.get(root, ("local_only", ""))
            commit_sha = applied_commits_by_target.get(tname, "")

            if self.deployer is None or not self.deployer.token:
                deploy_statuses.append(f"{tname}:git_merged_only")
                continue

            if st_p.startswith("push_failed:"):
                reason = f"Skipped deploy because push failed: {push_err[:180]}"
                deploy_statuses.append(f"push_failed_before_deploy: {push_err[:160]}")
                deploy_logs_chunks.append(f"[{tname}] {reason}")
                if tgt.deploy.mode == "local_compose":
                    _rollback_all_git(push_revert=False)
                self.db.record_deploy(
                    proposal_id=proposal_id,
                    stack=tname,
                    action="deploy",
                    status="rolled_back" if tgt.deploy.mode == "local_compose" else "skipped",
                    reason=reason,
                    logs=push_err,
                )
                break

            try:
                dep_res = self.deployer.deploy(target=tname, expected_commit=commit_sha)
                d_status = str(dep_res.get("status") or "unknown")
                d_logs = str(dep_res.get("logs") or "")
                deploy_statuses.append(d_status)
                if d_logs:
                    deploy_logs_chunks.append(f"[{tname}]\n{d_logs}")
                self.db.record_deploy(
                    proposal_id=proposal_id,
                    stack=tname,
                    action="deploy",
                    status=d_status,
                    previous_commit=str(dep_res.get("previous_commit") or ""),
                    deployed_commit=str(dep_res.get("deployed_commit") or commit_sha),
                    reason=str(dep_res.get("reason") or ""),
                    logs=d_logs,
                )
                if d_status != "deployed":
                    if tgt.deploy.mode == "local_compose":
                        _rollback_all_git(push_revert=True)
                    elif tgt.deploy.mode == "ssh_script" and d_status == "unreachable":
                        # Keep Git merge so user can click Retry Deploy once remote host is back.
                        pass
            except Exception as exc:
                err_txt = str(exc)
                deploy_statuses.append(f"deploy_error: {err_txt[:160]}")
                deploy_logs_chunks.append(f"[{tname}] {err_txt}")
                self.db.record_deploy(
                    proposal_id=proposal_id,
                    stack=tname,
                    action="deploy",
                    status="rolled_back" if tgt.deploy.mode == "local_compose" else "failed",
                    reason=err_txt[:200],
                    logs=err_txt,
                )
                if tgt.deploy.mode == "local_compose":
                    _rollback_all_git(push_revert=True)

        updated = self.db.update_proposal(
            proposal_id,
            status=final_status,
            branch_name=branch_name,
            commit_message=commit_msg,
            push_status=_combine_push_statuses(push_statuses) or str(prop.get("push_status") or ""),
            applied_commits=applied_commits_by_target,
            deploy_status=", ".join(deploy_statuses) if deploy_statuses else "not_needed",
            deploy_logs="\n\n".join(deploy_logs_chunks),
        )
        assert updated is not None
        return updated

    def retry_deploy(self, proposal_id: int) -> dict[str, Any]:
        """Re-trigger deployer for an already-approved proposal (e.g. after `unreachable` SSH host)."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] != "approved":
            raise ValueError(f"Proposal #{proposal_id} must be 'approved' to retry deploy (got '{prop['status']}').")
        if self.deployer is None or not self.deployer.token:
            raise ValueError("gitops-deployer is not configured.")

        targets = self._resolve_proposal_targets(prop)
        applied_commits: dict[str, str] = dict(prop.get("applied_commits") or {})
        deploy_statuses: list[str] = []
        deploy_logs_chunks: list[str] = []

        for tgt in targets:
            if tgt.deploy.mode == "none":
                continue
            commit_sha = str(applied_commits.get(tgt.name) or "")
            dep_res = self.deployer.deploy(target=tgt.name, expected_commit=commit_sha)
            d_status = str(dep_res.get("status") or "unknown")
            d_logs = str(dep_res.get("logs") or "")
            deploy_statuses.append(d_status)
            if d_logs:
                deploy_logs_chunks.append(f"[{tgt.name}]\n{d_logs}")
            self.db.record_deploy(
                proposal_id=proposal_id,
                stack=tgt.name,
                action="retry_deploy",
                status=d_status,
                previous_commit=str(dep_res.get("previous_commit") or ""),
                deployed_commit=str(dep_res.get("deployed_commit") or commit_sha),
                reason=str(dep_res.get("reason") or ""),
                logs=d_logs,
            )

        updated = self.db.update_proposal(
            proposal_id,
            deploy_status=", ".join(deploy_statuses) if deploy_statuses else "not_needed",
            deploy_logs="\n\n".join(deploy_logs_chunks),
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
        targets = self._resolve_proposal_targets(prop)
        job = self.db.create_job(
            job_type="rework_proposal",
            target=targets[0].name,
            targets=[t.name for t in targets],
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
    ) -> dict[str, Any]:
        """Validate Gate 1 in pure Python and enqueue a worker-only `verify_proposal` job (no auto-approve)."""
        prop = self.db.get_proposal(proposal_id)
        if not prop:
            raise KeyError(f"Proposal #{proposal_id} not found")
        if prop["status"] not in {"pending", "reworking"}:
            raise ValueError(f"Proposal #{proposal_id} is already '{prop['status']}'")
        if not edited_files:
            raise ValueError("No edited files supplied.")

        targets = self._resolve_proposal_targets(prop)
        targets_by_name = {t.name: t for t in targets}
        default_target = targets[0].name

        edits_map = {
            (_entry_target_name(f, default_target), str(f.get("path")).lstrip("/")): str(f.get("proposed_content", ""))
            for f in edited_files
        }
        merged_files: list[dict[str, Any]] = []
        for entry in prop.get("files") or []:
            tname = _entry_target_name(entry, default_target)
            rel = str(entry.get("path")).lstrip("/")
            key = (tname, rel)
            merged_files.append(
                {
                    **entry,
                    "target": tname,
                    "path": rel,
                    "proposed_content": edits_map.get(key, str(entry.get("proposed_content") or "")),
                }
            )

        validate_entries_gate1(targets_by_name, merged_files, default_target=default_target)
        updated = self.db.update_proposal(proposal_id, files=merged_files, status="verifying")
        job = self.db.create_job(
            job_type="verify_proposal",
            target=default_target,
            targets=[t.name for t in targets],
            title=f"Verify manual edit #{proposal_id}",
            prompt="Re-verify manual edits inside isolated worker sandbox.",
            provider="none",
            schedule_mode="immediate",
            rework_proposal_id=proposal_id,
        )
        return {"proposal": updated, "job": job}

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

        targets = self._resolve_proposal_targets(prop)
        targets_by_name = {t.name: t for t in targets}
        applied_commits: dict[str, str] = dict(prop.get("applied_commits") or {})
        if not applied_commits:
            if prop.get("vault_applied_commit") and "study-vault" in targets_by_name:
                applied_commits["study-vault"] = str(prop["vault_applied_commit"])
            if prop.get("stacks_applied_commit"):
                applied_commits[targets[0].name] = str(prop["stacks_applied_commit"])

        push_statuses: list[str] = []
        deploy_statuses: list[str] = []
        deploy_logs_chunks: list[str] = []
        reverted_repos: set[tuple[Path, str]] = set()

        for tname, sha in applied_commits.items():
            if not sha or tname not in targets_by_name:
                continue
            tgt = targets_by_name[tname]
            root = self._resolve_repo_root(tgt)
            if not (root / ".git").exists() or (root, sha) in reverted_repos:
                continue
            rev_sha = self._revert_commit(root, self._lock_name(tgt), sha)
            reverted_repos.add((root, sha))
            cur_br = self._current_branch(root, tgt.git.default_branch)
            st_p, push_err = self._best_effort_push(root, tgt.git.remote, [cur_br])
            push_statuses.append(st_p)

            if tgt.deploy.mode == "local_compose" and self.deployer is not None and self.deployer.token:
                if st_p.startswith("push_failed:"):
                    deploy_statuses.append(f"revert_push_failed: {push_err[:160]}")
                    deploy_logs_chunks.append(push_err)
                    self.db.record_deploy(
                        proposal_id=proposal_id,
                        stack=tname,
                        action="revert",
                        status="failed",
                        previous_commit=sha,
                        deployed_commit=sha,
                        reason=f"Skipped revert deploy because push failed: {push_err[:180]}",
                        logs=push_err,
                    )
                else:
                    dep_res = self.deployer.deploy(target=tname, expected_commit=rev_sha)
                    d_status = str(dep_res.get("status") or "rolled_back")
                    d_logs = str(dep_res.get("logs") or "")
                    deploy_statuses.append(f"reverted:{d_status}")
                    if d_logs:
                        deploy_logs_chunks.append(f"[{tname}]\n{d_logs}")
                    self.db.record_deploy(
                        proposal_id=proposal_id,
                        stack=tname,
                        action="revert",
                        status=d_status,
                        previous_commit=sha,
                        deployed_commit=rev_sha,
                        reason=f"User reverted proposal #{proposal_id}",
                        logs=d_logs,
                    )

        updated = self.db.update_proposal(
            proposal_id,
            status="reverted",
            push_status=_combine_push_statuses(push_statuses) or str(prop.get("push_status") or ""),
            deploy_status=", ".join(deploy_statuses) if deploy_statuses else str(prop.get("deploy_status") or ""),
            deploy_logs="\n\n".join(deploy_logs_chunks) if deploy_logs_chunks else str(prop.get("deploy_logs") or ""),
        )
        assert updated is not None
        return updated

    def retry_proposal_push(self, proposal_id: int) -> dict[str, Any]:
        return self.sync_proposal_branch(proposal_id)
