"""Vault Git operations, worktree isolation, Anti-Balast Split Rule, and Diff Review actions."""

from __future__ import annotations

import difflib
import fcntl
import hashlib
import os
import random
import re
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None

from app.db import StudyDatabase

ALLOWED_NOTE_PREFIXES = (
    "01_Zdroje/",
    "02_Koncepty/",
    "03_MOC/",
    "04_Zkouska/",
    "05_Priklady/",
)
ALLOWED_ATTACHMENT_RE = re.compile(r"^99_Prilohy/[A-Za-z0-9_.-]+_(Imgs|Calc)/.+$")
INBOX_SUPPORTED_SUFFIXES = {".md", ".txt", ".pdf", ".png", ".jpg", ".jpeg", ".webp"}
_H2_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


class DiffConflictError(ValueError):
    """Raised when approving a diff whose underlying vault file changed since generation."""

    def __init__(self, message: str, *, conflicts: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.conflicts = conflicts or []


def is_allowed_auto_new_path(rel_path: str) -> bool:
    rel = rel_path.lstrip("/")
    if rel.startswith(ALLOWED_NOTE_PREFIXES) and rel.lower().endswith(".md"):
        return True
    if ALLOWED_ATTACHMENT_RE.match(rel):
        return True
    return False


def enforce_rozpracovano_status(markdown_text: str) -> str:
    """Force 'status: rozpracovano' inside YAML frontmatter for newly created notes."""
    lines = markdown_text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return markdown_text
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return markdown_text

    fm_lines = lines[1:end_idx]
    note_type = ""
    status_idx = None
    for idx, line in enumerate(fm_lines):
        if re.match(r"^\s*typ\s*:", line):
            note_type = line.split(":", 1)[1].strip().strip("\"'").lower()
        if re.match(r"^\s*status\s*:", line):
            status_idx = idx

    if note_type in {"moc", "zkouska", "tahak"} and status_idx is None:
        return markdown_text

    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    if status_idx is not None:
        fm_lines[status_idx] = f"status: rozpracovano{newline}"
    else:
        fm_lines.append(f"status: rozpracovano{newline}")

    return "".join([lines[0], *fm_lines, *lines[end_idx:]])


def compute_unified_diff(rel_path: str, original: str, proposed: str) -> str:
    diff_lines = difflib.unified_diff(
        original.splitlines(keepends=True),
        proposed.splitlines(keepends=True),
        fromfile=f"a/{rel_path}",
        tofile="/dev/null" if (original and proposed == "") else f"b/{rel_path}",
    )
    return "".join(diff_lines)


def _ascii_commit_message(prefix: str, subject: str, title: str) -> str:
    raw = f"{subject} {title}".strip()
    ascii_part = raw.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9 _./:-]+", "", ascii_part).strip() or "update study notes"
    scope = re.sub(r"[^a-z0-9_-]+", "", subject.lower()) or "notes"
    return f"{prefix}({scope}): {cleaned[:64]}"


def _parse_frontmatter_mapping(text: str) -> dict[str, Any]:
    """Extract YAML frontmatter dictionary with line-based fallback if PyYAML is absent."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}
    raw = "\n".join(lines[1:end_idx])
    if yaml is not None:
        try:
            data = yaml.safe_load(raw) or {}
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    parsed: dict[str, Any] = {}
    current_key: str | None = None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_key is not None:
            existing = parsed.get(current_key)
            if not isinstance(existing, list):
                existing = []
                parsed[current_key] = existing
            existing.append(stripped[2:].strip().strip("\"'"))
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip()
            current_key = k
            if v.startswith("[") and v.endswith("]"):
                parsed[k] = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
            elif v == "":
                parsed[k] = ""
            else:
                parsed[k] = v.strip("\"'")
    return parsed


def _extract_note_subjects(fm: dict[str, Any], rel_path: str) -> list[str]:
    raw_predmet = fm.get("predmet")
    subjects: list[str] = []
    if isinstance(raw_predmet, list):
        subjects = [str(s).strip() for s in raw_predmet if str(s).strip()]
    elif isinstance(raw_predmet, str) and raw_predmet.strip():
        subjects = [s.strip() for s in raw_predmet.split(",") if s.strip()]
    if not subjects and rel_path.startswith("01_Zdroje/"):
        parts = rel_path.split("/")
        if len(parts) >= 3 and parts[1].strip():
            subjects = [parts[1].strip()]
    return subjects


def discover_vault_subjects(vault_dir: Path) -> dict[str, int]:
    """Discover all subjects in the vault with their total Markdown note counts."""
    counts: dict[str, int] = {}
    canonical: dict[str, str] = {}
    if not vault_dir.is_dir():
        return {}

    for folder in ("01_Zdroje", "02_Koncepty", "03_MOC", "04_Zkouska", "05_Priklady"):
        d = vault_dir / folder
        if not d.is_dir():
            continue
        for md in sorted(d.rglob("*.md")):
            rel = md.relative_to(vault_dir).as_posix()
            try:
                fm = _parse_frontmatter_mapping(md.read_text(encoding="utf-8"))
            except OSError:
                continue
            for subj in _extract_note_subjects(fm, rel):
                low = subj.lower()
                canon = canonical.setdefault(low, subj)
                counts[canon] = counts.get(canon, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: kv[0].lower()))


def resolve_active_subjects(raw_setting: str, available_subjects: dict[str, int]) -> list[str]:
    """Resolve active subject codes from user setting ('*', 'none', or comma-separated list)."""
    val = (raw_setting or "").strip()
    if val == "*":
        return list(available_subjects.keys())
    if not val or val.lower() == "none":
        return []

    canon_map = {k.lower(): k for k in available_subjects}
    resolved: list[str] = []
    for item in val.split(","):
        s = item.strip()
        if not s:
            continue
        mapped = canon_map.get(s.lower(), s)
        if mapped not in resolved:
            resolved.append(mapped)
    return resolved


def discover_cheat_sheets(vault_dir: Path) -> dict[str, dict[str, str]]:
    """Discover optional typ: tahak files in 04_Zkouska/, keyed by subject code."""
    exam_dir = vault_dir / "04_Zkouska"
    if not exam_dir.is_dir():
        return {}

    found: dict[str, dict[str, str]] = {}
    for md_path in sorted(exam_dir.glob("*.md")):
        try:
            text = md_path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm = _parse_frontmatter_mapping(text)
        if str(fm.get("typ", "")).strip().lower() != "tahak":
            continue

        subjects = _extract_note_subjects(fm, md_path.relative_to(vault_dir).as_posix())
        for subj in subjects:
            if subj in found:
                continue
            found[subj] = {
                "path": md_path.relative_to(vault_dir).as_posix(),
                "subject": subj,
                "title": str(fm.get("nazev") or md_path.stem).strip(),
                "povoleno": str(fm.get("povoleno") or "").strip(),
                "zakazano": str(fm.get("zakazano") or "").strip(),
            }
    return dict(sorted(found.items()))


def load_subject_cheat_sheet(vault_dir: Path, subject: str) -> tuple[str, str]:
    """Return (rel_path, markdown_content) for an optional subject cheat sheet, or ('', '')."""
    target = (subject or "").strip().lower()
    if not target:
        return "", ""
    for subj, info in discover_cheat_sheets(vault_dir).items():
        if subj.lower() == target:
            cs_file = vault_dir / info["path"]
            if cs_file.is_file():
                return info["path"], cs_file.read_text(encoding="utf-8")
    return "", ""


class ProcessFileLock:
    """Thread-reentrant + cross-process fcntl.flock lock for multi-container Git serialization."""

    def __init__(self, vault_dir: Path, lock_name: str = "study-vault.lock"):
        self.vault_dir = vault_dir
        self.lock_name = lock_name
        self._rlock = threading.RLock()
        self._local = threading.local()

    def _resolve_lock_path(self) -> Path:
        git_dir = self.vault_dir / ".git"
        if git_dir.is_dir():
            return git_dir / self.lock_name
        return self.vault_dir / f".{self.lock_name}"

    def __enter__(self) -> "ProcessFileLock":
        self._rlock.acquire()
        depth = getattr(self._local, "depth", 0)
        if depth == 0:
            if self.vault_dir.exists():
                lp = self._resolve_lock_path()
                lp.parent.mkdir(parents=True, exist_ok=True)
                fh = open(lp, "a+", encoding="utf-8")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                except Exception:
                    fh.close()
                    self._rlock.release()
                    raise
                self._local.fh = fh
            else:
                self._local.fh = None
        self._local.depth = depth + 1
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        depth = getattr(self._local, "depth", 1) - 1
        self._local.depth = max(0, depth)
        try:
            if self._local.depth == 0:
                fh = getattr(self._local, "fh", None)
                self._local.fh = None
                if fh is not None:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        fh.close()
        finally:
            self._rlock.release()


class VaultManager:
    """Manages vault validation, isolated worktrees in /work, Split Rule, and Diff Review."""

    def __init__(self, vault_dir: Path | str, work_dir: Path | str, db: StudyDatabase):
        self.vault_dir = Path(vault_dir)
        self.work_dir = Path(work_dir)
        self.db = db
        self.git_lock = ProcessFileLock(self.vault_dir)
        (self.work_dir / "worktrees").mkdir(parents=True, exist_ok=True)
        (self.work_dir / "uploads").mkdir(parents=True, exist_ok=True)
        (self.work_dir / "tmp").mkdir(parents=True, exist_ok=True)
        (self.work_dir / "exports").mkdir(parents=True, exist_ok=True)

    def _run_git(
        self,
        args: list[str],
        cwd: Path | None = None,
        check: bool = True,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        target_cwd = cwd or self.vault_dir
        author_name = (os.environ.get("STUDY_HUB_GIT_AUTHOR_NAME") or "study-hub").strip() or "study-hub"
        author_email = (
            os.environ.get("STUDY_HUB_GIT_AUTHOR_EMAIL") or "study-hub@testudines.local"
        ).strip() or "study-hub@testudines.local"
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
            cwd=str(target_cwd),
            env=env,
            timeout=timeout,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc

    def ensure_git_ready(self) -> None:
        if not self.vault_dir.exists():
            raise FileNotFoundError(f"Vault directory does not exist: {self.vault_dir}")
        with self.git_lock:
            if not (self.vault_dir / ".git").exists():
                self._run_git(["init", "-b", "main"])
            has_head = self._run_git(["rev-parse", "--verify", "HEAD"], check=False).returncode == 0
            if not has_head:
                self._run_git(["add", "-A"])
                self._run_git(["commit", "--allow-empty", "-m", "chore(vault): initialize study vault"])

    def run_validator(self, root: Path | None = None, verify_calc: bool = True) -> tuple[bool, str]:
        target_root = root or self.vault_dir
        validator = target_root / "scripts" / "validate_notes.py"
        if not validator.is_file():
            validator = self.vault_dir / "scripts" / "validate_notes.py"
        if not validator.is_file():
            return False, f"Missing validator script at {target_root / 'scripts' / 'validate_notes.py'}"

        cmd = [sys.executable, str(validator), "--root", str(target_root)]
        if verify_calc:
            cmd.append("--verify-calc")
        proc = subprocess.run(cmd, cwd=str(target_root), capture_output=True, text=True, check=False)
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, output

    @staticmethod
    def snapshot_files(root: Path) -> dict[str, bytes]:
        """Hash non-hidden vault files for fast post-job diff detection."""
        hashes: dict[str, bytes] = {}
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
                continue
            if rel.as_posix().lower().endswith(".pdf"):
                continue
            hashes[rel.as_posix()] = hashlib.sha256(path.read_bytes()).digest()
        return hashes

    def _snapshot_manual_edits(self) -> bool:
        """Commit non-hidden manual vault edits before branching a worktree."""
        status_proc = self._run_git(["status", "--porcelain", "-z", "-uall"], check=False)
        tokens = status_proc.stdout.split("\0")
        manual_paths: list[str] = []
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) < 4:
                continue
            xy = entry[:2]
            rel = entry[3:]
            if xy[0] in ("R", "C") and idx < len(tokens):
                # Rename/copy emits new_path\0old_path\0; also stage old_path if non-hidden.
                old_rel = tokens[idx]
                idx += 1
                if old_rel and not any(part.startswith(".") for part in Path(old_rel).parts):
                    manual_paths.append(old_rel)
            if rel and not any(part.startswith(".") for part in Path(rel).parts):
                manual_paths.append(rel)

        if not manual_paths:
            return False

        unique_paths = list(dict.fromkeys(manual_paths))
        for start in range(0, len(unique_paths), 200):
            self._run_git(["add", "-A", "--", *unique_paths[start : start + 200]])

        staged = self._run_git(["diff", "--cached", "--name-only"], check=False).stdout.strip()
        if not staged:
            return False
        self._run_git(["commit", "-m", "chore(vault): snapshot manual edits before agent run"])
        return True

    @contextmanager
    def isolated_worktree(self, job_id: int | str) -> Iterator[Path]:
        """Create a detached Git worktree inside /work/worktrees/job-<id> (on data-nosync)."""
        with self.git_lock:
            self.ensure_git_ready()
            self._snapshot_manual_edits()
            wt_path = self.work_dir / "worktrees" / f"job-{job_id}"
            if wt_path.exists():
                self._run_git(["worktree", "remove", "--force", str(wt_path)], check=False)
                shutil.rmtree(wt_path, ignore_errors=True)
            self._run_git(["worktree", "prune"], check=False)
            self._run_git(["worktree", "add", "--detach", str(wt_path), "HEAD"])

        for std_dir in ("00_Inbox", "01_Zdroje", "02_Koncepty", "03_MOC", "04_Zkouska", "05_Priklady", "99_Prilohy"):
            (wt_path / std_dir).mkdir(parents=True, exist_ok=True)
        att_root = self.vault_dir / "99_Prilohy"
        if att_root.is_dir():
            for child in att_root.iterdir():
                if child.is_dir():
                    (wt_path / "99_Prilohy" / child.name).mkdir(parents=True, exist_ok=True)

        try:
            yield wt_path
        finally:
            with self.git_lock:
                self._run_git(["worktree", "remove", "--force", str(wt_path)], check=False)
                shutil.rmtree(wt_path, ignore_errors=True)
                self._run_git(["worktree", "prune"], check=False)

    def _read_worktree_base_text(self, wt_path: Path, rel: str) -> str:
        """Read the base commit content for a file from the worktree HEAD, falling back to vault disk."""
        proc = self._run_git(["show", f"HEAD:{rel}"], cwd=wt_path, check=False)
        if proc.returncode == 0:
            return proc.stdout
        return (self.vault_dir / rel).read_text(encoding="utf-8")

    def apply_worktree_outputs(
        self,
        *,
        wt_path: Path,
        before_snapshot: dict[str, bytes],
        job_id: int,
        subject: str,
        title: str,
        auditor_notes: str = "",
        rework_diff_id: int | None = None,
    ) -> dict[str, Any]:
        """
        Enforce the Anti-Balast Split Rule:
        - New allowed files -> written directly to /vault (with status: rozpracovano), validated, committed.
        - Modified existing .md files (or deleted 00_Inbox/*.md files) -> staged in pending_diffs for user review.
        """
        after_snapshot = self.snapshot_files(wt_path)
        changed_paths = [
            rel
            for rel, digest in sorted(after_snapshot.items())
            if before_snapshot.get(rel) != digest
        ]
        deleted_inbox_md = [
            rel
            for rel in sorted(before_snapshot.keys())
            if rel not in after_snapshot
            and rel.startswith("00_Inbox/")
            and rel.lower().endswith(".md")
            and (self.vault_dir / rel).is_file()
        ]

        if not changed_paths and not deleted_inbox_md:
            if rework_diff_id is not None:
                self._restore_unchanged_rework_diff(rework_diff_id, job_id=job_id, auditor_notes=auditor_notes)
            return {"committed_files": [], "staged_diffs": [], "ignored_files": []}

        new_files: list[str] = []
        modified_md_files: list[str] = []
        ignored_files: list[str] = []

        for rel in changed_paths:
            vault_target = self.vault_dir / rel
            wt_file = wt_path / rel
            if not vault_target.exists():
                if is_allowed_auto_new_path(rel):
                    if rel.lower().endswith(".md"):
                        content = wt_file.read_text(encoding="utf-8")
                        wt_file.write_text(enforce_rozpracovano_status(content), encoding="utf-8")
                    new_files.append(rel)
                else:
                    ignored_files.append(rel)
            else:
                if rel.lower().endswith(".md"):
                    modified_md_files.append(rel)
                else:
                    ignored_files.append(rel)

        val_ok, val_output = self.run_validator(root=wt_path, verify_calc=True)
        if not val_ok:
            raise ValueError(f"Worktree validation failed:\n{val_output}")

        committed_files: list[str] = []
        if new_files:
            with self.git_lock:
                for rel in new_files:
                    dst = self.vault_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(wt_path / rel, dst)
                val_vault_ok, val_vault_out = self.run_validator(root=self.vault_dir, verify_calc=True)
                if not val_vault_ok:
                    for rel in new_files:
                        target = self.vault_dir / rel
                        if target.exists():
                            target.unlink()
                    raise ValueError(f"Vault validation failed after applying new files:\n{val_vault_out}")

                self._run_git(["add", *new_files])
                diff_staged = self._run_git(["diff", "--cached", "--name-only"])
                if diff_staged.stdout.strip():
                    msg = _ascii_commit_message("feat", subject, title)
                    self._run_git(["commit", "-m", msg])
                committed_files = list(new_files)

        staged_diffs: list[dict[str, Any]] = []
        rework_updated = False
        for rel in modified_md_files:
            orig_text = self._read_worktree_base_text(wt_path, rel)
            prop_text = (wt_path / rel).read_text(encoding="utf-8")
            if orig_text == prop_text:
                continue
            unified = compute_unified_diff(rel, orig_text, prop_text)

            if rework_diff_id is not None:
                existing = self.db.get_diff(rework_diff_id)
                if existing and existing["file_path"] == rel:
                    updated = self.db.update_diff(
                        rework_diff_id,
                        job_id=job_id,
                        original_content=orig_text,
                        proposed_content=prop_text,
                        unified_diff=unified,
                        auditor_notes=auditor_notes or existing.get("auditor_notes", ""),
                        status="pending",
                    )
                    if updated:
                        staged_diffs.append(updated)
                        rework_updated = True
                        continue

            created = self.db.create_diff(
                job_id=job_id,
                file_path=rel,
                original_content=orig_text,
                proposed_content=prop_text,
                unified_diff=unified,
                auditor_notes=auditor_notes,
                status="pending",
            )
            staged_diffs.append(created)

        for rel in deleted_inbox_md:
            orig_text = self._read_worktree_base_text(wt_path, rel)
            unified = compute_unified_diff(rel, orig_text, "")
            if rework_diff_id is not None:
                existing = self.db.get_diff(rework_diff_id)
                if existing and existing["file_path"] == rel:
                    updated = self.db.update_diff(
                        rework_diff_id,
                        job_id=job_id,
                        original_content=orig_text,
                        proposed_content="",
                        unified_diff=unified,
                        auditor_notes=f"[Inbox cleanup] {auditor_notes}".strip()
                        or existing.get("auditor_notes", ""),
                        status="pending",
                    )
                    if updated:
                        staged_diffs.append(updated)
                        rework_updated = True
                        continue

            created = self.db.create_diff(
                job_id=job_id,
                file_path=rel,
                original_content=orig_text,
                proposed_content="",
                unified_diff=unified,
                auditor_notes=f"[Inbox cleanup] {auditor_notes}".strip(),
                status="pending",
            )
            staged_diffs.append(created)

        if rework_diff_id is not None and not rework_updated:
            self._restore_unchanged_rework_diff(rework_diff_id, job_id=job_id, auditor_notes=auditor_notes)

        return {
            "committed_files": committed_files,
            "staged_diffs": staged_diffs,
            "ignored_files": ignored_files,
        }

    def _restore_unchanged_rework_diff(
        self,
        rework_diff_id: int,
        *,
        job_id: int,
        auditor_notes: str = "",
    ) -> None:
        existing = self.db.get_diff(rework_diff_id)
        if not existing or existing["status"] != "reworking":
            return
        suffix = "[Rework completed without modifying target file]"
        base_notes = (auditor_notes or existing.get("auditor_notes", "")).strip()
        merged_notes = f"{base_notes}\n{suffix}".strip() if suffix not in base_notes else base_notes
        self.db.update_diff(
            rework_diff_id,
            job_id=job_id,
            auditor_notes=merged_notes,
            status="pending",
        )

    # ------------------------------------------------------------------
    # Autonomous Inbox & Untouched Active-Subject Note Selection
    # ------------------------------------------------------------------
    def discover_unprocessed_inbox_item(self) -> dict[str, Any] | None:
        """Return the oldest unprocessed file in /vault/00_Inbox/, or None."""
        inbox_dir = self.vault_dir / "00_Inbox"
        if not inbox_dir.is_dir():
            return None

        triaged_map = self.db.get_inbox_triages()
        busy_targets = {
            str(d["file_path"])
            for d in self.db.list_diffs(limit=200)
            if d["status"] in {"pending", "reworking"}
        }
        for job in self.db.list_active_jobs():
            if job.get("target_path"):
                busy_targets.add(str(job["target_path"]))

        candidates: list[tuple[float, Path, str, str]] = []
        for path in sorted(inbox_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.vault_dir).as_posix()
            if any(part.startswith(".") for part in path.relative_to(inbox_dir).parts):
                continue
            if path.name.lower() in {"readme.md", ".gitkeep"}:
                continue
            if path.suffix.lower() not in INBOX_SUPPORTED_SUFFIXES:
                continue
            if rel in busy_targets:
                continue
            try:
                raw_bytes = path.read_bytes()
                mtime = path.stat().st_mtime
            except OSError:
                continue
            sha = hashlib.sha256(raw_bytes).hexdigest()
            if triaged_map.get(rel) == sha:
                continue
            candidates.append((mtime, path, rel, sha))

        if not candidates:
            return None

        candidates.sort(key=lambda item: (item[0], item[2]))
        _, chosen_path, chosen_rel, chosen_sha = candidates[0]

        subject = "Inbox"
        avail = discover_vault_subjects(self.vault_dir)
        if chosen_path.suffix.lower() == ".md":
            try:
                fm = _parse_frontmatter_mapping(chosen_path.read_text(encoding="utf-8", errors="replace"))
                subjs = _extract_note_subjects(fm, chosen_rel)
                if subjs:
                    subject = subjs[0]
            except OSError:
                pass
        if subject == "Inbox":
            stem_low = chosen_path.stem.lower()
            for known in avail:
                if known.lower() in stem_low:
                    subject = known
                    break

        return {
            "rel_path": chosen_rel,
            "abs_path": chosen_path,
            "sha256": chosen_sha,
            "subject": subject,
        }

    def summarize_note_audit_progress(self, active_subjects: list[str]) -> dict[str, Any]:
        """Compute total vs. audited notes/sections for currently active subjects."""
        targets = self._collect_audit_candidates(active_subjects)
        reviews = self.db.list_note_reviews()
        untouched = 0
        audited = 0
        per_subject: dict[str, dict[str, int]] = {}
        for t in targets:
            subj = t["subject"]
            entry = per_subject.setdefault(subj, {"total": 0, "audited": 0, "untouched": 0})
            entry["total"] += 1
            rev = reviews.get((t["file_path"], t["section_heading"]))
            if rev and rev.get("file_sha256") == t["file_sha256"]:
                audited += 1
                entry["audited"] += 1
            else:
                untouched += 1
                entry["untouched"] += 1
        return {
            "total_targets": len(targets),
            "audited_targets": audited,
            "untouched_targets": untouched,
            "per_subject": per_subject,
        }

    def _collect_audit_candidates(self, active_subjects: list[str]) -> list[dict[str, Any]]:
        if not active_subjects or not self.vault_dir.is_dir():
            return []

        active_map = {s.lower(): s for s in active_subjects}
        busy_files = {
            str(d["file_path"])
            for d in self.db.list_diffs(limit=200)
            if d["status"] in {"pending", "reworking"}
        }
        for job in self.db.list_active_jobs():
            t_path = str(job.get("target_path") or "")
            if t_path:
                busy_files.add(t_path.split("#", 1)[0])

        candidates: list[dict[str, Any]] = []
        for folder in ("01_Zdroje", "02_Koncepty", "04_Zkouska", "05_Priklady"):
            d = self.vault_dir / folder
            if not d.is_dir():
                continue
            for md in sorted(d.rglob("*.md")):
                rel = md.relative_to(self.vault_dir).as_posix()
                if rel in busy_files:
                    continue
                try:
                    raw = md.read_bytes()
                    text = raw.decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                fm = _parse_frontmatter_mapping(text)
                note_type = str(fm.get("typ") or "").strip().lower()
                if note_type in {"moc", "tahak"}:
                    continue
                note_subjs = _extract_note_subjects(fm, rel)
                matched_subj = next((active_map[s.lower()] for s in note_subjs if s.lower() in active_map), None)
                if not matched_subj:
                    continue

                sha = hashlib.sha256(raw).hexdigest()
                last_rev = str(fm.get("posledni_revize") or "0000-00-00").strip()
                status_val = str(fm.get("status") or "rozpracovano").strip().lower()

                headings = [
                    m.group(1).strip()
                    for m in _H2_HEADING_RE.finditer(text)
                    if not m.group(1).strip().lower().startswith(("kartičky", "karticky"))
                ]
                if len(text) >= 3500 and len(headings) >= 2:
                    for h in headings:
                        candidates.append(
                            {
                                "file_path": rel,
                                "section_heading": h,
                                "file_sha256": sha,
                                "subject": matched_subj,
                                "posledni_revize": last_rev,
                                "status": status_val,
                            }
                        )
                else:
                    candidates.append(
                        {
                            "file_path": rel,
                            "section_heading": "",
                            "file_sha256": sha,
                            "subject": matched_subj,
                            "posledni_revize": last_rev,
                            "status": status_val,
                        }
                    )
        return candidates

    def select_untouched_note_target(
        self,
        active_subjects: list[str],
        *,
        allow_stale_recheck: bool = False,
        rng: random.Random | None = None,
    ) -> dict[str, Any] | None:
        """
        Pick a random note/section from active subjects, prioritizing notes untouched by audit
        at their current SHA-256 and favoring older `posledni_revize` / `rozpracovano` notes.
        """
        candidates = self._collect_audit_candidates(active_subjects)
        if not candidates:
            return None

        reviews = self.db.list_note_reviews()
        untouched = [
            c
            for c in candidates
            if (rev := reviews.get((c["file_path"], c["section_heading"]))) is None
            or rev.get("file_sha256") != c["file_sha256"]
        ]

        chooser = rng or random
        if untouched:
            # Prioritize `rozpracovano` and oldest `posledni_revize`, keeping a pool of >=5 items for random sampling.
            untouched.sort(
                key=lambda c: (
                    0 if c["status"] == "rozpracovano" else 1,
                    c["posledni_revize"],
                    c["file_path"],
                )
            )
            pool_size = max(min(len(untouched), 8), len(untouched) // 2)
            return chooser.choice(untouched[:pool_size])

        if not allow_stale_recheck:
            return None

        # Fallback when explicitly requested and all notes were already audited once: pick from oldest-audited.
        candidates.sort(
            key=lambda c: str(
                (reviews.get((c["file_path"], c["section_heading"])) or {}).get("reviewed_at", "")
            )
        )
        pool_size = max(1, min(len(candidates), 6))
        return chooser.choice(candidates[:pool_size])

    def plan_note_audit_job(
        self,
        *,
        schedule_mode: str = "drain",
        allow_stale_recheck: bool = False,
    ) -> dict[str, Any] | None:
        """Select an eligible note/section audit target and build job creation kwargs without writing to DB."""
        settings = self.db.get_all_settings()
        avail_subjects = discover_vault_subjects(self.vault_dir)
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), avail_subjects)
        target = self.select_untouched_note_target(active_subjects, allow_stale_recheck=allow_stale_recheck)
        if not target:
            return None

        rel_file = target["file_path"]
        sec = target["section_heading"]
        target_spec = f"{rel_file}#{sec}" if sec else rel_file
        sec_label = f" (sekce: {sec})" if sec else ""
        prompt = (
            f"Proved hloubkovou kontrolu poznamky `{rel_file}`{sec_label} pro aktualni predmet `{target['subject']}`.\n"
            "- Zkontroluj matematickou a fyzikalni spravnost vzorcu, jednotek a predpokladu.\n"
            "- Pokud obsahuje netrivialni vypocet bez skriptu, vytvor a spust overovaci Python skript v `99_Prilohy/"
            f"{target['subject']}_Calc/` a propoj ho.\n"
            "- Zkontroluj wikilinky na `02_Koncepty/` a `03_MOC/` a kvalitu Anki karticek (vcetne pravidel pro Tahak.md).\n"
            "- Pokud je poznamka/sekce uz zcela vecne spravna a cista, NEPROVADEJ kosmeticke zmeny a ponech soubor beze zmeny."
        )
        return {
            "job_type": "auto_note_audit",
            "subject": target["subject"],
            "title": f"Kontrola poznamky: {Path(rel_file).stem}{sec_label}",
            "prompt": prompt,
            "provider": "agy",
            "schedule_mode": schedule_mode,
            "target_path": target_spec,
        }

    def create_note_audit_job(
        self,
        *,
        schedule_mode: str = "drain",
        allow_stale_recheck: bool = False,
    ) -> dict[str, Any] | None:
        plan = self.plan_note_audit_job(schedule_mode=schedule_mode, allow_stale_recheck=allow_stale_recheck)
        return self.db.create_job(**plan) if plan else None

    def apply_distill_submission(
        self,
        *,
        subject: str,
        title: str,
        target_path: str,
        content: str,
        auditor_notes: str = "",
        calc_scripts: list[dict[str, str]] | None = None,
        force_diff: bool = False,
    ) -> dict[str, Any]:
        """Process a direct chat-distill submission using the same Split Rule + validation."""
        self.ensure_git_ready()
        clean_target = target_path.strip().lstrip("/")
        if not clean_target:
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", title.strip()) or "distilled_note"
            clean_target = f"05_Priklady/{subject.strip()} - {slug}.md"
        self._resolve_vault_target(clean_target)

        job = self.db.create_job(
            job_type="chat_distill",
            subject=subject,
            title=title,
            prompt=f"Direct chat distillation to {clean_target}",
            provider="antigravity-chat",
            schedule_mode="immediate",
            target_path=clean_target,
            status="running",
        )

        try:
            before = self.snapshot_files(self.vault_dir)
            with self.isolated_worktree(job["id"]) as wt_path:
                for script in calc_scripts or []:
                    s_rel = str(script.get("path", "")).strip().lstrip("/")
                    s_code = str(script.get("content", ""))
                    if not s_rel or not ALLOWED_ATTACHMENT_RE.match(s_rel):
                        raise ValueError(f"Invalid calc script path: '{s_rel}'")
                    s_dst = wt_path / s_rel
                    s_dst.parent.mkdir(parents=True, exist_ok=True)
                    s_dst.write_text(s_code, encoding="utf-8")

                t_dst = wt_path / clean_target
                existed_in_vault = (self.vault_dir / clean_target).exists()
                t_dst.parent.mkdir(parents=True, exist_ok=True)
                t_dst.write_text(content, encoding="utf-8")

                if force_diff and not existed_in_vault:
                    val_ok, val_out = self.run_validator(root=wt_path, verify_calc=True)
                    if not val_ok:
                        raise ValueError(f"Validation failed:\n{val_out}")
                    unified = compute_unified_diff(clean_target, "", content)
                    diff = self.db.create_diff(
                        job_id=job["id"],
                        file_path=clean_target,
                        original_content="",
                        proposed_content=enforce_rozpracovano_status(content),
                        unified_diff=unified,
                        auditor_notes=auditor_notes,
                        status="pending",
                    )
                    outcome = {"committed_files": [], "staged_diffs": [diff], "ignored_files": []}
                else:
                    outcome = self.apply_worktree_outputs(
                        wt_path=wt_path,
                        before_snapshot=before,
                        job_id=job["id"],
                        subject=subject,
                        title=title,
                        auditor_notes=auditor_notes,
                    )

            self.db.update_job(
                job["id"],
                status="completed",
                result_summary=f"committed={len(outcome['committed_files'])}, diffs={len(outcome['staged_diffs'])}",
                created_files=outcome["committed_files"],
            )
            return {"job_id": job["id"], **outcome}
        except Exception as exc:
            self.db.update_job(job["id"], status="failed", error_message=str(exc))
            raise

    # ------------------------------------------------------------------
    # 4 Diff Review Actions & Conflict Detection
    # ------------------------------------------------------------------
    def _resolve_vault_target(self, rel_path: str) -> Path:
        cleaned = (rel_path or "").strip()
        if not cleaned or cleaned.startswith("/") or "\\" in cleaned:
            raise ValueError(f"Invalid relative vault path: '{rel_path}'")
        vault_root = self.vault_dir.resolve()
        target = (vault_root / cleaned).resolve()
        try:
            target.relative_to(vault_root)
        except ValueError as exc:
            raise ValueError(f"Path escapes vault root: '{rel_path}'") from exc
        if target == vault_root:
            raise ValueError(f"Invalid relative vault path: '{rel_path}'")
        return target

    @staticmethod
    def _check_snapshot_conflict(
        diff: dict[str, Any],
        existed: bool,
        prev_content: str | None,
    ) -> tuple[bool, str, str]:
        """Compare a staged diff's original snapshot against current on-disk state."""
        rel = str(diff.get("file_path") or "")
        diff_id = diff.get("id")
        orig = str(diff.get("original_content", ""))
        proposed = str(diff.get("proposed_content", ""))
        is_inbox_delete = rel.startswith("00_Inbox/") and proposed == ""

        if orig == "":
            if existed and prev_content:
                return (
                    True,
                    "created_externally",
                    f"Conflict on '{rel}' (diff #{diff_id}): file did not exist when diff was generated, "
                    "but now exists in the vault. Use 'Rework with Agent' to rebase or 'Edit Manually'.",
                )
            return False, "", ""

        if not existed:
            if is_inbox_delete:
                return False, "", ""
            return (
                True,
                "deleted_externally",
                f"Conflict on '{rel}' (diff #{diff_id}): underlying file was removed from the vault "
                "since diff was generated. Use 'Rework with Agent' or 'Reject'.",
            )

        if prev_content != orig:
            return (
                True,
                "modified_externally",
                f"Conflict on '{rel}' (diff #{diff_id}): underlying file changed since diff was generated. "
                "Use 'Rework with Agent' to rebase cleanly or 'Edit Manually'.",
            )
        return False, "", ""

    def describe_diff_conflict(
        self,
        diff: dict[str, Any],
        *,
        include_current_content: bool = False,
    ) -> dict[str, Any]:
        """Check whether a pending/reworking diff conflicts with the current vault file on disk."""
        result: dict[str, Any] = {
            "has_conflict": False,
            "conflict_code": "",
            "conflict_reason": "",
        }
        if include_current_content:
            result["current_content"] = None
        if diff.get("status") not in {"pending", "reworking"}:
            return result
        try:
            target = self._resolve_vault_target(str(diff.get("file_path") or ""))
        except ValueError as exc:
            result["has_conflict"] = True
            result["conflict_code"] = "invalid_path"
            result["conflict_reason"] = str(exc)
            return result

        existed = target.is_file()
        prev_content = target.read_text(encoding="utf-8") if existed else None
        has_conflict, code, reason = self._check_snapshot_conflict(diff, existed, prev_content)
        result["has_conflict"] = has_conflict
        result["conflict_code"] = code
        result["conflict_reason"] = reason
        if include_current_content and has_conflict:
            result["current_content"] = prev_content
        return result

    def _filter_stageable_git_paths(self, rel_paths: list[str]) -> list[str]:
        """Return only paths that either exist on disk or are tracked in the Git index."""
        stageable: list[str] = []
        for rel in rel_paths:
            target = self._resolve_vault_target(rel)
            if target.exists():
                stageable.append(rel)
                continue
            if self._run_git(["ls-files", "--error-unmatch", "--", rel], check=False).returncode == 0:
                stageable.append(rel)
        return stageable

    def _write_and_commit_diff_content(
        self,
        diff: dict[str, Any],
        new_content: str,
        commit_msg: str,
        *,
        check_conflict: bool = True,
    ) -> str:
        with self.git_lock:
            self.ensure_git_ready()
            rel = str(diff["file_path"])
            target = self._resolve_vault_target(rel)
            if target.is_dir():
                raise ValueError(f"Target path is a directory: '{rel}'")
            existed = target.is_file()
            prev_content = target.read_text(encoding="utf-8") if existed else None
            if check_conflict:
                has_conflict, code, reason = self._check_snapshot_conflict(diff, existed, prev_content)
                if has_conflict:
                    raise DiffConflictError(
                        reason,
                        conflicts=[
                            {
                                "diff_id": diff.get("id"),
                                "file_path": rel,
                                "code": code,
                                "reason": reason,
                            }
                        ],
                    )

            is_inbox_delete = rel.startswith("00_Inbox/") and new_content == ""
            if is_inbox_delete:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_content, encoding="utf-8")

            val_ok, val_output = self.run_validator(root=self.vault_dir, verify_calc=True)
            if not val_ok:
                if existed and prev_content is not None:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(prev_content, encoding="utf-8")
                elif target.exists():
                    target.unlink()
                raise ValueError(f"Validation failed:\n{val_output}")

            stageable = self._filter_stageable_git_paths([rel])
            if stageable:
                self._run_git(["add", "-A", "--", *stageable])
                staged = self._run_git(["diff", "--cached", "--name-only"]).stdout.strip()
                if staged:
                    self._run_git(["commit", "-m", commit_msg])
            return prev_content if prev_content is not None else ""

    def approve_diff(self, diff_id: int) -> dict[str, Any]:
        with self.git_lock:
            diff = self.db.get_diff(diff_id)
            if not diff:
                raise KeyError(f"Diff #{diff_id} not found")
            if diff["status"] not in {"pending", "reworking"}:
                raise ValueError(f"Diff #{diff_id} is already '{diff['status']}'")

            self._write_and_commit_diff_content(
                diff,
                diff["proposed_content"],
                f"docs(notes): approve study hub diff #{diff_id}",
                check_conflict=True,
            )
            updated = self.db.update_diff(diff_id, status="approved")
            assert updated is not None
            return updated

    def approve_diffs_batch(self, diff_ids: list[int]) -> dict[str, Any]:
        """Validate, apply, and commit multiple pending or reworking diffs in one batch."""
        unique_ids = list(dict.fromkeys(diff_ids))
        if not unique_ids:
            raise ValueError("No diff IDs provided")

        with self.git_lock:
            diffs: list[dict[str, Any]] = []
            seen_paths: dict[str, int] = {}
            for diff_id in unique_ids:
                diff = self.db.get_diff(diff_id)
                if not diff:
                    raise KeyError(f"Diff #{diff_id} not found")
                if diff["status"] not in {"pending", "reworking"}:
                    raise ValueError(f"Diff #{diff_id} is already '{diff['status']}'")
                rel = str(diff["file_path"])
                self._resolve_vault_target(rel)
                if rel in seen_paths:
                    raise ValueError(
                        f"Multiple selected diffs target the same file '{rel}' "
                        f"(#{seen_paths[rel]}, #{diff_id}); approve them individually."
                    )
                seen_paths[rel] = diff_id
                diffs.append(diff)

            self.ensure_git_ready()

            rel_paths = [str(d["file_path"]) for d in diffs]
            snapshots: list[tuple[str, Path, bool, str | None]] = []
            conflict_items: list[dict[str, Any]] = []
            for diff in diffs:
                rel = str(diff["file_path"])
                target = self._resolve_vault_target(rel)
                if target.is_dir():
                    raise ValueError(f"Target path is a directory: '{rel}'")
                existed = target.is_file()
                prev_content = target.read_text(encoding="utf-8") if existed else None
                snapshots.append((rel, target, existed, prev_content))
                has_conflict, code, reason = self._check_snapshot_conflict(diff, existed, prev_content)
                if has_conflict:
                    conflict_items.append(
                        {
                            "diff_id": diff.get("id"),
                            "file_path": rel,
                            "code": code,
                            "reason": reason,
                        }
                    )

            if conflict_items:
                if len(conflict_items) == 1:
                    msg = conflict_items[0]["reason"]
                else:
                    msg = "Conflicts detected in batch approval: " + "; ".join(
                        item["reason"] for item in conflict_items
                    )
                raise DiffConflictError(msg, conflicts=conflict_items)

            stageable_paths: list[str] = []
            git_staged = False
            try:
                for diff, (_, target, _, _) in zip(diffs, snapshots):
                    rel = str(diff["file_path"])
                    if rel.startswith("00_Inbox/") and diff["proposed_content"] == "":
                        if target.exists():
                            target.unlink()
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(diff["proposed_content"], encoding="utf-8")

                val_ok, val_output = self.run_validator(root=self.vault_dir, verify_calc=True)
                if not val_ok:
                    raise ValueError(f"Validation failed:\n{val_output}")

                stageable_paths = self._filter_stageable_git_paths(rel_paths)
                if stageable_paths:
                    git_staged = True
                    self._run_git(["add", "-A", "--", *stageable_paths])
                    staged = self._run_git(["diff", "--cached", "--name-only"]).stdout.strip()
                    if staged:
                        if len(unique_ids) == 1:
                            commit_msg = f"docs(notes): approve study hub diff #{unique_ids[0]}"
                        elif len(unique_ids) <= 5:
                            ids_str = ", ".join(f"#{i}" for i in unique_ids)
                            commit_msg = f"docs(notes): approve {len(unique_ids)} study hub diffs ({ids_str})"
                        else:
                            commit_msg = (
                                f"docs(notes): approve {len(unique_ids)} study hub diffs "
                                f"(#{unique_ids[0]}..#{unique_ids[-1]})"
                            )
                        self._run_git(["commit", "-m", commit_msg])
            except Exception:
                for _, target, existed, prev_content in snapshots:
                    if existed and prev_content is not None:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(prev_content, encoding="utf-8")
                    elif target.exists():
                        target.unlink()
                if git_staged and stageable_paths:
                    self._run_git(["reset", "HEAD", "--", *stageable_paths], check=False)
                raise

            updated_diffs: list[dict[str, Any]] = []
            for diff_id in unique_ids:
                updated = self.db.update_diff(diff_id, status="approved")
                assert updated is not None
                updated_diffs.append(updated)

        return {
            "approved": updated_diffs,
            "count": len(updated_diffs),
            "ids": [d["id"] for d in updated_diffs],
        }

    def manual_edit_diff(self, diff_id: int, edited_content: str) -> dict[str, Any]:
        diff = self.db.get_diff(diff_id)
        if not diff:
            raise KeyError(f"Diff #{diff_id} not found")
        if diff["status"] not in {"pending", "reworking"}:
            raise ValueError(f"Diff #{diff_id} is already '{diff['status']}'")

        prev_base = self._write_and_commit_diff_content(
            diff,
            edited_content,
            f"docs(notes): apply manually edited diff #{diff_id}",
            check_conflict=False,
        )
        new_unified = compute_unified_diff(diff["file_path"], prev_base, edited_content)
        updated = self.db.update_diff(
            diff_id,
            original_content=prev_base,
            proposed_content=edited_content,
            unified_diff=new_unified,
            status="approved",
        )
        assert updated is not None
        return updated

    def rework_diff(self, diff_id: int, feedback: str, provider: str | None = None) -> dict[str, Any]:
        diff = self.db.get_diff(diff_id)
        if not diff:
            raise KeyError(f"Diff #{diff_id} not found")
        if not feedback.strip():
            raise ValueError("Rework feedback cannot be empty")
        self._resolve_vault_target(str(diff["file_path"]))

        orig_job = self.db.get_job(diff["job_id"]) if diff.get("job_id") else None
        chosen_provider = (
            provider
            or (orig_job["provider"] if orig_job and orig_job["provider"] in {"agy", "gemini-api", "claude-api"} else None)
            or self.db.get_setting("default_provider", "agy")
        )
        subject = (orig_job["subject"] if orig_job else "") or Path(diff["file_path"]).stem
        conflict = self.describe_diff_conflict(diff, include_current_content=True)
        conflict_notice = ""
        if conflict["has_conflict"]:
            current_disk = conflict.get("current_content")
            if current_disk is not None:
                current_block = (
                    "Current file content on disk (NEWER - preserve these edits):\n"
                    f"```markdown\n{current_disk}\n```\n\n"
                )
            else:
                current_block = "Current file on disk: (file no longer exists on disk)\n\n"
            conflict_notice = (
                "IMPORTANT REBASE NOTICE: The underlying vault file changed on disk since this diff was generated.\n"
                "Rebase the intent of the previous proposal and the user feedback onto the CURRENT file on disk "
                "without reverting newer edits.\n\n"
                f"{current_block}"
            )
        prompt = (
            f"Rework proposed diff #{diff_id} for `{diff['file_path']}` based on user feedback.\n"
            f"User feedback: {feedback.strip()}\n\n"
            f"{conflict_notice}"
            f"Original file content (base of previous proposal):\n```markdown\n{diff['original_content']}\n```\n\n"
            f"Previous proposed content:\n```markdown\n{diff['proposed_content']}\n```\n"
        )
        new_job = self.db.create_job(
            job_type="rework_diff",
            subject=subject,
            title=f"Rework #{diff_id}: {Path(diff['file_path']).name}",
            prompt=prompt,
            provider=chosen_provider,
            schedule_mode="immediate",
            allow_api_fallback=bool(orig_job["allow_api_fallback"]) if orig_job else False,
            target_path=f"{diff_id}:{diff['file_path']}",
        )
        updated = self.db.update_diff(diff_id, status="reworking", feedback=feedback.strip())
        return {"diff": updated, "job": new_job}

    def reject_diff(self, diff_id: int) -> dict[str, Any]:
        diff = self.db.get_diff(diff_id)
        if not diff:
            raise KeyError(f"Diff #{diff_id} not found")
        updated = self.db.update_diff(diff_id, status="rejected")
        assert updated is not None
        return updated

    # ------------------------------------------------------------------
    # Calc scripts & stats helpers
    # ------------------------------------------------------------------
    def list_calc_scripts(self) -> list[dict[str, str]]:
        attachments = self.vault_dir / "99_Prilohy"
        if not attachments.is_dir():
            return []
        items: list[dict[str, str]] = []
        for script in sorted(attachments.glob("*_Calc/*.py")):
            rel = script.relative_to(self.vault_dir).as_posix()
            items.append(
                {
                    "path": rel,
                    "subject": script.parent.name.removesuffix("_Calc"),
                    "name": script.name,
                    "size_bytes": str(script.stat().st_size),
                }
            )
        return items

    def count_notes(self) -> int:
        count = 0
        for folder in ("01_Zdroje", "02_Koncepty", "03_MOC", "04_Zkouska", "05_Priklady"):
            d = self.vault_dir / folder
            if d.is_dir():
                count += sum(1 for _ in d.rglob("*.md"))
        return count
