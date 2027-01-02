"""Canonical backed-up PDF archive with selective per-subject Syncthing vault projection."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db import StudyDatabase
from app.vault import ProcessFileLock, discover_vault_subjects

_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{10}_")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_DISALLOWED_SUBJECT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_MULTISPACE_RE = re.compile(r"\s+")
_PDFS_DIR_SUFFIX = "_PDFs"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{max(1, round(num_bytes / 1024))} KB"


def _atomic_write_bytes(dst: Path, content: bytes, *, mtime: float | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        if mtime is not None:
            os.utime(tmp_path, (mtime, mtime))
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_copy_file(src: Path, dst: Path) -> None:
    st = src.stat()
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.utime(tmp_path, (st.st_atime, st.st_mtime))
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def sanitize_subject_name(raw_subject: str) -> str:
    """Validate and normalize a subject directory name (single safe path segment)."""
    text = _CONTROL_CHARS_RE.sub("", (raw_subject or "")).strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text or ".." in text:
        raise ValueError(f"Invalid subject name: '{raw_subject}'")
    cleaned = _DISALLOWED_SUBJECT_RE.sub("_", text)
    cleaned = cleaned.lstrip("._").rstrip(". ")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"Invalid subject name: '{raw_subject}'")
    return cleaned


def sanitize_pdf_filename(raw_name: str) -> str:
    """Return a clean readable PDF filename preserving spaces, hyphens, and parentheses."""
    text = _CONTROL_CHARS_RE.sub("", (raw_name or "")).strip()
    if not text:
        raise ValueError("PDF filename cannot be empty")
    name = text.replace("\\", "/").split("/")[-1].strip()
    name = _UPLOAD_PREFIX_RE.sub("", name)
    name = _MULTISPACE_RE.sub(" ", name).lstrip(".").strip()
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError(f"Invalid PDF filename: '{raw_name}'")
    p = Path(name)
    if p.suffix.lower() != ".pdf":
        raise ValueError(f"Not a PDF filename: '{raw_name}'")
    stem = p.stem.strip()
    if not stem or stem in {".", ".."}:
        raise ValueError(f"Invalid PDF filename: '{raw_name}'")
    return f"{stem}.pdf"


def _validate_single_segment(value: str, label: str) -> str:
    text = value or ""
    if (
        not text
        or text in {".", ".."}
        or "/" in text
        or "\\" in text
        or "\x00" in text
        or text.strip() != text
    ):
        raise ValueError(f"Invalid {label}: '{value}'")
    return text


def _pick_non_colliding_path(directory: Path, filename: str, digest: str) -> tuple[Path, bool]:
    """Return (target_path, deduplicated) using SHA-256 dedup and _2/_3 collision suffixes."""
    existing_pdfs: list[Path] = []
    if directory.is_dir():
        existing_pdfs = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
        for candidate in existing_pdfs:
            if _sha256_file(candidate) == digest:
                return candidate, True

    base = directory / filename
    if not base.exists():
        return base, False

    stem = Path(filename).stem
    suffix = Path(filename).suffix or ".pdf"
    idx = 2
    while True:
        cand = directory / f"{stem}_{idx}{suffix}"
        if not cand.exists():
            return cand, False
        idx += 1


def _remove_dir_if_empty(directory: Path) -> bool:
    try:
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
            return True
    except OSError:
        pass
    return False


class PdfArchiveManager:
    """Manages canonical PDF storage in /data/pdfs/<Subject>/ and optional /vault projections."""

    def __init__(
        self,
        vault_dir: Path | str,
        data_dir: Path | str,
        work_dir: Path | str,
        db: StudyDatabase,
    ):
        self.vault_dir = Path(vault_dir)
        self.data_dir = Path(data_dir)
        self.work_dir = Path(work_dir)
        self.db = db
        self.pdfs_dir = self.data_dir / "pdfs"
        self.pdfs_dir.mkdir(parents=True, exist_ok=True)
        self.pdf_lock = ProcessFileLock(self.data_dir, lock_name="study-pdfs.lock")

    # ------------------------------------------------------------------
    # Subject & path helpers
    # ------------------------------------------------------------------
    def _known_subjects(self) -> dict[str, str]:
        """Return case-insensitive map {lower: canonical} from vault, archive, and *_PDFs dirs."""
        known: dict[str, str] = {}
        if self.vault_dir.is_dir():
            for subj in discover_vault_subjects(self.vault_dir):
                try:
                    clean = sanitize_subject_name(subj)
                except ValueError:
                    continue
                known.setdefault(clean.lower(), clean)

        if self.pdfs_dir.is_dir():
            for child in sorted(self.pdfs_dir.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                try:
                    clean = sanitize_subject_name(child.name)
                except ValueError:
                    continue
                known.setdefault(clean.lower(), clean)

        att_dir = self.vault_dir / "99_Prilohy"
        if att_dir.is_dir():
            for child in sorted(att_dir.iterdir()):
                if not child.is_dir() or not child.name.endswith(_PDFS_DIR_SUFFIX):
                    continue
                raw = child.name[: -len(_PDFS_DIR_SUFFIX)]
                try:
                    clean = sanitize_subject_name(raw)
                except ValueError:
                    continue
                known.setdefault(clean.lower(), clean)

        raw_sync = (self.db.get_setting("pdf_sync_subjects", "none") or "").strip()
        if raw_sync and raw_sync.lower() != "none":
            for item in raw_sync.split(","):
                part = item.strip()
                if not part or part.lower() == "none":
                    continue
                try:
                    clean = sanitize_subject_name(part)
                except ValueError:
                    continue
                known.setdefault(clean.lower(), clean)
        return known

    def canonicalize_subject(self, raw_subject: str) -> str:
        clean = sanitize_subject_name(raw_subject)
        return self._known_subjects().get(clean.lower(), clean)

    def _vault_pdf_dir(self, subject: str) -> Path:
        return self.vault_dir / "99_Prilohy" / f"{subject}{_PDFS_DIR_SUFFIX}"

    def _resolve_archive_dir(self, subject: str) -> tuple[str, Path]:
        _validate_single_segment(subject, "subject")
        base = self.pdfs_dir.resolve()
        matched = subject
        if self.pdfs_dir.is_dir():
            for child in sorted(self.pdfs_dir.iterdir()):
                if child.is_dir() and child.name.lower() == subject.lower():
                    matched = child.name
                    break
        subj_dir = (self.pdfs_dir / matched).resolve()
        if subj_dir.parent != base or not subj_dir.is_relative_to(base):
            raise ValueError(f"Invalid subject path: '{subject}'")
        return matched, subj_dir

    def _resolve_archive_path(self, subject: str, filename: str, *, must_exist: bool = True) -> Path:
        _, subj_dir = self._resolve_archive_dir(subject)
        _validate_single_segment(filename, "filename")
        base = self.pdfs_dir.resolve()
        target = (subj_dir / filename).resolve()
        if target.parent != subj_dir or not target.is_relative_to(base):
            raise ValueError(f"Invalid PDF path: '{subject}/{filename}'")
        if must_exist and not target.is_file():
            raise FileNotFoundError(f"PDF not found: '{subject}/{filename}'")
        return target

    def vault_rel_path(self, subject: str, filename: str) -> str:
        return f"99_Prilohy/{subject}{_PDFS_DIR_SUFFIX}/{filename}"

    # ------------------------------------------------------------------
    # Selective Syncthing settings
    # ------------------------------------------------------------------
    def get_pdf_sync_subjects(self) -> list[str]:
        raw = (self.db.get_setting("pdf_sync_subjects", "none") or "").strip()
        if not raw or raw.lower() == "none":
            return []
        known = self._known_subjects()
        resolved: list[str] = []
        seen: set[str] = set()
        for item in raw.split(","):
            part = item.strip()
            if not part or part.lower() == "none":
                continue
            try:
                clean = sanitize_subject_name(part)
            except ValueError:
                continue
            canon = known.get(clean.lower(), clean)
            if canon.lower() not in seen:
                seen.add(canon.lower())
                resolved.append(canon)
        return resolved

    def set_pdf_sync_subjects(self, subjects: list[str] | str) -> dict[str, Any]:
        if isinstance(subjects, str):
            raw_items = [] if subjects.strip().lower() in {"", "none"} else subjects.split(",")
        else:
            raw_items = list(subjects)

        known = self._known_subjects()
        resolved: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            part = str(item).strip()
            if not part or part.lower() == "none":
                continue
            canon = known.get(sanitize_subject_name(part).lower(), sanitize_subject_name(part))
            if canon.lower() not in seen:
                seen.add(canon.lower())
                resolved.append(canon)

        self.db.set_setting("pdf_sync_subjects", ",".join(resolved) if resolved else "none")
        sync_stats = self.sync_vault_projections()
        return {"pdf_sync_subjects": resolved, "sync": sync_stats}

    # ------------------------------------------------------------------
    # Storage & projection sync
    # ------------------------------------------------------------------
    def _mirror_to_vault_if_enabled(self, canon_subject: str, archive_file: Path) -> bool:
        enabled_lower = {s.lower() for s in self.get_pdf_sync_subjects()}
        if canon_subject.lower() not in enabled_lower:
            return False
        dst = self._vault_pdf_dir(canon_subject) / archive_file.name
        if not dst.is_file() or _sha256_file(dst) != _sha256_file(archive_file):
            _atomic_copy_file(archive_file, dst)
        return True

    def store_pdf_bytes(
        self,
        *,
        subject: str,
        filename: str,
        content: bytes,
        mtime: float | None = None,
    ) -> dict[str, Any]:
        with self.pdf_lock:
            canon_subject = self.canonicalize_subject(subject)
            clean_name = sanitize_pdf_filename(filename)
            digest = _sha256_bytes(content)
            arch_dir = self.pdfs_dir / canon_subject
            arch_dir.mkdir(parents=True, exist_ok=True)

            dst, deduplicated = _pick_non_colliding_path(arch_dir, clean_name, digest)
            if not deduplicated:
                _atomic_write_bytes(dst, content, mtime=mtime)

            synced = self._mirror_to_vault_if_enabled(canon_subject, dst)
            return {
                "subject": canon_subject,
                "filename": dst.name,
                "archive_path": str(dst),
                "vault_rel_path": self.vault_rel_path(canon_subject, dst.name),
                "size_bytes": len(content),
                "sha256": digest,
                "deduplicated": deduplicated,
                "synced": synced,
            }

    def store_pdf_file(
        self,
        src_path: Path,
        *,
        subject: str,
        filename: str | None = None,
    ) -> dict[str, Any]:
        st = src_path.stat()
        content = src_path.read_bytes()
        return self.store_pdf_bytes(
            subject=subject,
            filename=filename or src_path.name,
            content=content,
            mtime=st.st_mtime,
        )

    def sync_vault_projections(self) -> dict[str, Any]:
        """
        Safely reconcile /data/pdfs/<Subject>/ with /vault/99_Prilohy/<Subject>_PDFs/:
        1. Pull back modified/newer or newly added PDFs from vault into canonical archive.
        2. Mirror enabled subjects from canonical archive to vault.
        3. Prune disabled subjects from vault ONLY after verifying matching SHA-256 exists in archive.
        """
        with self.pdf_lock:
            enabled = self.get_pdf_sync_subjects()
            enabled_lower = {s.lower(): s for s in enabled}
            pulled_to_archive = 0
            copied_to_vault = 0
            removed_from_vault = 0

            att_dir = self.vault_dir / "99_Prilohy"

            # Phase 1: Safe pull-back Vault -> Archive.
            if att_dir.is_dir():
                for child in sorted(att_dir.iterdir()):
                    if not child.is_dir() or not child.name.endswith(_PDFS_DIR_SUFFIX):
                        continue
                    raw_subj = child.name[: -len(_PDFS_DIR_SUFFIX)]
                    try:
                        canon_subj = self.canonicalize_subject(raw_subj)
                    except ValueError:
                        continue
                    arch_dir = self.pdfs_dir / canon_subj
                    arch_hashes: dict[str, Path] = {}
                    if arch_dir.is_dir():
                        for af in sorted(arch_dir.iterdir()):
                            if af.is_file() and af.suffix.lower() == ".pdf":
                                arch_hashes[_sha256_file(af)] = af

                    for vf in sorted(child.iterdir()):
                        if not vf.is_file() or vf.suffix.lower() != ".pdf":
                            continue
                        try:
                            clean_name = sanitize_pdf_filename(vf.name)
                        except ValueError:
                            continue
                        v_sha = _sha256_file(vf)
                        arch_same_name = arch_dir / clean_name
                        if arch_same_name.is_file():
                            a_sha = _sha256_file(arch_same_name)
                            if v_sha != a_sha and vf.stat().st_mtime > arch_same_name.stat().st_mtime + 1.0:
                                _atomic_copy_file(vf, arch_same_name)
                                arch_hashes[v_sha] = arch_same_name
                                pulled_to_archive += 1
                            elif v_sha != a_sha and v_sha not in arch_hashes:
                                arch_dir.mkdir(parents=True, exist_ok=True)
                                dst, dedup = _pick_non_colliding_path(arch_dir, clean_name, v_sha)
                                if not dedup:
                                    _atomic_copy_file(vf, dst)
                                    arch_hashes[v_sha] = dst
                                    pulled_to_archive += 1
                        elif v_sha not in arch_hashes:
                            arch_dir.mkdir(parents=True, exist_ok=True)
                            dst, dedup = _pick_non_colliding_path(arch_dir, clean_name, v_sha)
                            if not dedup:
                                _atomic_copy_file(vf, dst)
                                arch_hashes[v_sha] = dst
                                pulled_to_archive += 1

            # Phase 2: Mirror enabled subjects Archive -> Vault.
            for subj in enabled:
                arch_dir = self.pdfs_dir / subj
                if not arch_dir.is_dir():
                    continue
                arch_pdfs = sorted(
                    p for p in arch_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"
                )
                if not arch_pdfs:
                    continue
                v_dir = self._vault_pdf_dir(subj)
                v_dir.mkdir(parents=True, exist_ok=True)
                for af in arch_pdfs:
                    dst = v_dir / af.name
                    if not dst.is_file() or _sha256_file(dst) != _sha256_file(af):
                        _atomic_copy_file(af, dst)
                        copied_to_vault += 1

            # Phase 3: Prune disabled subjects from Vault (only verified archived files).
            if att_dir.is_dir():
                for child in sorted(att_dir.iterdir()):
                    if not child.is_dir() or not child.name.endswith(_PDFS_DIR_SUFFIX):
                        continue
                    raw_subj = child.name[: -len(_PDFS_DIR_SUFFIX)]
                    try:
                        canon_subj = self.canonicalize_subject(raw_subj)
                    except ValueError:
                        continue
                    if canon_subj.lower() in enabled_lower:
                        continue

                    arch_dir = self.pdfs_dir / canon_subj
                    arch_shas: set[str] = set()
                    if arch_dir.is_dir():
                        for af in arch_dir.iterdir():
                            if af.is_file() and af.suffix.lower() == ".pdf":
                                arch_shas.add(_sha256_file(af))

                    for vf in sorted(child.iterdir()):
                        if not vf.is_file() or vf.suffix.lower() != ".pdf":
                            continue
                        if _sha256_file(vf) in arch_shas:
                            vf.unlink()
                            removed_from_vault += 1
                    _remove_dir_if_empty(child)

            return {
                "synced_subjects": enabled,
                "pulled_to_archive": pulled_to_archive,
                "copied_to_vault": copied_to_vault,
                "removed_from_vault": removed_from_vault,
            }

    # ------------------------------------------------------------------
    # Archive query & management
    # ------------------------------------------------------------------
    def list_archive(self) -> dict[str, Any]:
        enabled = self.get_pdf_sync_subjects()
        enabled_lower = {s.lower(): s for s in enabled}
        subject_names: dict[str, str] = {}

        if self.pdfs_dir.is_dir():
            for child in sorted(self.pdfs_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    subject_names[child.name.lower()] = child.name
        for subj in enabled:
            subject_names.setdefault(subj.lower(), subj)

        subjects_out: list[dict[str, Any]] = []
        total_files = 0
        total_bytes = 0
        synced_files = 0
        synced_bytes = 0

        for key in sorted(subject_names):
            subj = subject_names[key]
            arch_dir = self.pdfs_dir / subj
            v_dir = self._vault_pdf_dir(subj)
            files_out: list[dict[str, Any]] = []
            subj_bytes = 0
            if arch_dir.is_dir():
                for f in sorted(
                    (p for p in arch_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"),
                    key=lambda p: p.name.lower(),
                ):
                    st = f.stat()
                    synced_in_vault = (v_dir / f.name).is_file()
                    size_b = int(st.st_size)
                    subj_bytes += size_b
                    total_files += 1
                    total_bytes += size_b
                    if synced_in_vault:
                        synced_files += 1
                        synced_bytes += size_b
                    files_out.append(
                        {
                            "filename": f.name,
                            "size_bytes": size_b,
                            "size_label": _format_size(size_b),
                            "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime(
                                "%Y-%m-%d %H:%M"
                            ),
                            "vault_rel_path": self.vault_rel_path(subj, f.name),
                            "synced_in_vault": synced_in_vault,
                        }
                    )

            subjects_out.append(
                {
                    "subject": subj,
                    "sync_enabled": key in enabled_lower,
                    "count": len(files_out),
                    "total_bytes": subj_bytes,
                    "total_mb": round(subj_bytes / (1024 * 1024), 2),
                    "files": files_out,
                }
            )

        return {
            "subjects": subjects_out,
            "total_files": total_files,
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "synced_files": synced_files,
            "synced_bytes": synced_bytes,
            "synced_mb": round(synced_bytes / (1024 * 1024), 2),
            "synced_subjects": enabled,
        }

    def get_pdf_path(self, subject: str, filename: str) -> Path:
        return self._resolve_archive_path(subject, filename, must_exist=True)

    def move_pdf(self, src_subject: str, filename: str, dst_subject: str) -> dict[str, Any]:
        with self.pdf_lock:
            src_resolved_subj, _ = self._resolve_archive_dir(src_subject)
            src_path = self._resolve_archive_path(src_resolved_subj, filename, must_exist=True)
            canon_dst = self.canonicalize_subject(dst_subject)
            if canon_dst.lower() == src_resolved_subj.lower():
                raise ValueError(f"PDF is already in subject '{src_resolved_subj}'.")

            src_sha = _sha256_file(src_path)
            st = src_path.stat()
            meta = self.store_pdf_bytes(
                subject=canon_dst,
                filename=src_path.name,
                content=src_path.read_bytes(),
                mtime=st.st_mtime,
            )
            dst_path = Path(meta["archive_path"])
            if not dst_path.is_file() or _sha256_file(dst_path) != src_sha:
                raise RuntimeError(f"Move verification failed for '{src_path}' -> '{dst_path}'")

            src_path.unlink()
            _remove_dir_if_empty(src_path.parent)

            old_vault_dir = self._vault_pdf_dir(src_resolved_subj)
            old_vault_file = old_vault_dir / filename
            if old_vault_file.is_file():
                old_vault_file.unlink()
            _remove_dir_if_empty(old_vault_dir)

            updated_jobs = self.db.replace_attachment_path(str(src_path), str(dst_path))
            return {
                **meta,
                "old_subject": src_resolved_subj,
                "old_filename": filename,
                "updated_jobs": updated_jobs,
            }

    def delete_pdf(self, subject: str, filename: str) -> dict[str, Any]:
        with self.pdf_lock:
            resolved_subj, _ = self._resolve_archive_dir(subject)
            target = self._resolve_archive_path(resolved_subj, filename, must_exist=True)
            target.unlink()
            _remove_dir_if_empty(target.parent)

            v_dir = self._vault_pdf_dir(resolved_subj)
            v_file = v_dir / filename
            removed_from_vault = False
            if v_file.is_file():
                v_file.unlink()
                removed_from_vault = True
            _remove_dir_if_empty(v_dir)

            return {
                "deleted": True,
                "subject": resolved_subj,
                "filename": filename,
                "removed_from_vault": removed_from_vault,
            }

    def archive_inbox_pdf(self, inbox_path: Path, subject: str) -> dict[str, Any]:
        """Archive a processed 00_Inbox/*.pdf into /data/pdfs/<Subject>/ and remove the inbox copy."""
        with self.pdf_lock:
            if not inbox_path.is_file():
                raise FileNotFoundError(f"Inbox PDF not found: {inbox_path}")
            src_sha = _sha256_file(inbox_path)
            meta = self.store_pdf_file(inbox_path, subject=subject)
            dst_path = Path(meta["archive_path"])
            if not dst_path.is_file() or _sha256_file(dst_path) != src_sha:
                raise RuntimeError(f"Inbox PDF archive verification failed for {inbox_path}")
            inbox_path.unlink()
            return meta

    def cleanup_old_ephemeral_uploads(
        self,
        max_age_days: int = 7,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Remove expired temporary files in /work/uploads/ not referenced by active/failed jobs."""
        uploads_dir = self.work_dir / "uploads"
        if not uploads_dir.is_dir():
            return {"removed": [], "kept": 0}

        ref_now = time.time() if now_ts is None else now_ts
        cutoff = ref_now - max(0, max_age_days) * 86400.0
        protected_raw = self.db.list_protected_attachment_paths()
        protected_names: set[str] = set()
        protected_resolved: set[str] = set()
        for raw in protected_raw:
            p = Path(raw)
            protected_resolved.add(raw)
            try:
                protected_resolved.add(str(p.resolve()))
            except OSError:
                pass
            if "/uploads/" in raw.replace("\\", "/"):
                protected_names.add(p.name)

        removed: list[str] = []
        kept = 0
        for item in sorted(uploads_dir.iterdir()):
            if not item.is_file():
                continue
            if item.suffix.lower() == ".pdf":
                kept += 1
                continue
            item_res = ""
            try:
                item_res = str(item.resolve())
            except OSError:
                pass
            is_protected = (
                str(item) in protected_resolved
                or item_res in protected_resolved
                or f"/work/uploads/{item.name}" in protected_resolved
                or item.name in protected_names
            )
            if is_protected or item.stat().st_mtime > cutoff:
                kept += 1
                continue
            item.unlink()
            removed.append(item.name)
        return {"removed": removed, "kept": kept}

    # ------------------------------------------------------------------
    # Legacy migration (idempotent)
    # ------------------------------------------------------------------
    def _locate_legacy_upload(self, raw_path: str) -> Path | None:
        direct = Path(raw_path)
        if direct.is_file():
            return direct
        norm = raw_path.replace("\\", "/")
        if "/uploads/" in norm:
            candidate = self.work_dir / "uploads" / direct.name
            if candidate.is_file():
                return candidate
        return None

    def migrate_legacy_pdfs(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Idempotently migrate 99_Prilohy/*_PDFs/ and /work/uploads/*.pdf into /data/pdfs/<Subject>/."""
        with self.pdf_lock:
            report: dict[str, Any] = {
                "dry_run": dry_run,
                "vault_pdfs_migrated": [],
                "upload_pdfs_migrated": [],
                "orphan_uploads_migrated": [],
                "missing_legacy_uploads": [],
                "jobs_updated": 0,
                "sync": None,
                "errors": [],
            }
            known = self._known_subjects()

            # 1. Vault 99_Prilohy/*_PDFs/*.pdf -> canonical archive.
            att_dir = self.vault_dir / "99_Prilohy"
            if att_dir.is_dir():
                for child in sorted(att_dir.iterdir()):
                    if not child.is_dir() or not child.name.endswith(_PDFS_DIR_SUFFIX):
                        continue
                    raw_subj = child.name[: -len(_PDFS_DIR_SUFFIX)]
                    try:
                        canon_subj = self.canonicalize_subject(raw_subj)
                    except ValueError as exc:
                        report["errors"].append(f"vault dir {child.name}: {exc}")
                        continue
                    for vf in sorted(child.iterdir()):
                        if not vf.is_file() or vf.suffix.lower() != ".pdf":
                            continue
                        try:
                            clean_name = sanitize_pdf_filename(vf.name)
                        except ValueError as exc:
                            report["errors"].append(f"vault pdf {vf}: {exc}")
                            continue
                        if dry_run:
                            report["vault_pdfs_migrated"].append(
                                {"src": str(vf), "dst": str(self.pdfs_dir / canon_subj / clean_name)}
                            )
                        else:
                            meta = self.store_pdf_file(vf, subject=canon_subj, filename=clean_name)
                            if _sha256_file(Path(meta["archive_path"])) != _sha256_file(vf):
                                report["errors"].append(f"SHA mismatch after copying {vf}")
                                continue
                            report["vault_pdfs_migrated"].append(
                                {
                                    "src": str(vf),
                                    "dst": meta["archive_path"],
                                    "deduplicated": meta["deduplicated"],
                                }
                            )

            # 2. Job-referenced PDFs in /work/uploads/ -> canonical archive + DB rewrite.
            processed_uploads: set[Path] = set()
            for job in self.db.list_all_jobs_with_attachments():
                orig_paths = list(job.get("attachment_paths") or [])
                if not orig_paths:
                    continue
                try:
                    canon_subj = self.canonicalize_subject(job.get("subject") or "Inbox")
                except ValueError:
                    canon_subj = "Inbox"

                new_paths: list[str] = []
                changed = False
                for raw_p in orig_paths:
                    p = Path(raw_p)
                    norm = raw_p.replace("\\", "/")
                    if p.suffix.lower() != ".pdf" or "/uploads/" not in norm:
                        new_paths.append(raw_p)
                        continue
                    src = self._locate_legacy_upload(raw_p)
                    if src is None:
                        report["missing_legacy_uploads"].append(f"job #{job['id']}: missing upload PDF {raw_p}")
                        new_paths.append(raw_p)
                        continue
                    try:
                        clean_name = sanitize_pdf_filename(src.name)
                    except ValueError as exc:
                        report["errors"].append(f"job #{job['id']}: {exc}")
                        new_paths.append(raw_p)
                        continue

                    if dry_run:
                        dst_preview = str(self.pdfs_dir / canon_subj / clean_name)
                        report["upload_pdfs_migrated"].append(
                            {"job_id": job["id"], "src": str(src), "dst": dst_preview}
                        )
                        new_paths.append(dst_preview)
                        processed_uploads.add(src.resolve())
                        changed = True
                    else:
                        src_sha = _sha256_file(src)
                        meta = self.store_pdf_file(src, subject=canon_subj, filename=clean_name)
                        dst_p = Path(meta["archive_path"])
                        if _sha256_file(dst_p) != src_sha:
                            report["errors"].append(f"job #{job['id']}: SHA mismatch for {src}")
                            new_paths.append(raw_p)
                            continue
                        report["upload_pdfs_migrated"].append(
                            {
                                "job_id": job["id"],
                                "src": str(src),
                                "dst": meta["archive_path"],
                                "deduplicated": meta["deduplicated"],
                            }
                        )
                        new_paths.append(meta["archive_path"])
                        processed_uploads.add(src.resolve())
                        changed = True

                if changed and not dry_run:
                    self.db.update_job_attachments(job["id"], new_paths)
                    report["jobs_updated"] += 1
                elif changed and dry_run:
                    report["jobs_updated"] += 1

            # 3. Orphaned PDFs still sitting in /work/uploads/.
            uploads_dir = self.work_dir / "uploads"
            if uploads_dir.is_dir():
                for uf in sorted(uploads_dir.iterdir()):
                    if not uf.is_file() or uf.suffix.lower() != ".pdf":
                        continue
                    if uf.resolve() in processed_uploads:
                        if not dry_run:
                            uf.unlink()
                        continue
                    try:
                        clean_name = sanitize_pdf_filename(uf.name)
                    except ValueError as exc:
                        report["errors"].append(f"orphan upload {uf}: {exc}")
                        continue
                    inferred = "Inbox"
                    low_name = clean_name.lower()
                    for subj_low, subj_canon in sorted(known.items(), key=lambda kv: -len(kv[0])):
                        if subj_low and subj_low in low_name:
                            inferred = subj_canon
                            break
                    if dry_run:
                        report["orphan_uploads_migrated"].append(
                            {"src": str(uf), "dst": str(self.pdfs_dir / inferred / clean_name)}
                        )
                    else:
                        src_sha = _sha256_file(uf)
                        meta = self.store_pdf_file(uf, subject=inferred, filename=clean_name)
                        dst_p = Path(meta["archive_path"])
                        if _sha256_file(dst_p) != src_sha:
                            report["errors"].append(f"orphan upload SHA mismatch for {uf}")
                            continue
                        uf.unlink()
                        report["orphan_uploads_migrated"].append(
                            {
                                "src": str(uf),
                                "dst": meta["archive_path"],
                                "deduplicated": meta["deduplicated"],
                            }
                        )

            # 4. Prune disabled *_PDFs/ from vault (only verified copies).
            if not dry_run and not report["errors"]:
                report["sync"] = self.sync_vault_projections()
            return report


def _cli_main(argv: list[str] | None = None) -> int:
    import json

    parser = argparse.ArgumentParser(description="Study Hub PDF archive utilities")
    sub = parser.add_subparsers(dest="command", required=True)
    mig = sub.add_parser("migrate", help="Migrate legacy vault and upload PDFs into /data/pdfs/")
    mig.add_argument("--dry-run", action="store_true", help="Report planned actions without modifying files/DB")
    args = parser.parse_args(argv)

    vault_dir = Path(os.environ.get("STUDY_VAULT_DIR", "/vault"))
    data_dir = Path(os.environ.get("STUDY_HUB_DATA_DIR", "/data"))
    work_dir = Path(os.environ.get("STUDY_HUB_WORK_DIR", "/work"))
    db = StudyDatabase(
        data_dir / "study_hub.db",
        default_provider=os.environ.get("DEFAULT_PROVIDER", "agy"),
        default_drain_window=os.environ.get("AGY_DRAIN_WINDOW", "22:00-07:00"),
    )
    mgr = PdfArchiveManager(vault_dir, data_dir, work_dir, db)

    if args.command == "migrate":
        res = mgr.migrate_legacy_pdfs(dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 1 if res.get("errors") else 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
