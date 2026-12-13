"""Background job queue worker, PDF preprocessing, and scheduled agy drain logic."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from datetime import datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz  # type: ignore
    except ImportError:
        fitz = None

from app.db import StudyDatabase
from app.providers import (
    AgyCliProvider,
    ClaudeApiProvider,
    GeminiApiProvider,
    ProviderContext,
    QuotaOrAuthError,
    build_vault_catalog,
)
from app.vault import VaultManager, load_subject_cheat_sheet

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{10}_")


def sanitize_extracted_text(text: str) -> str:
    """Strip NUL bytes and non-whitespace ASCII control chars (e.g. TeX cmex glyphs)."""
    return _CONTROL_CHARS_RE.sub("", text or "")


def is_within_drain_window(window_str: str, now: datetime | None = None) -> bool:
    """Return True if local time falls inside HH:MM-HH:MM (supports overnight wrap)."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$", window_str or "")
    if not m:
        return False
    start = time(int(m.group(1)) % 24, int(m.group(2)) % 60)
    end = time(int(m.group(3)) % 24, int(m.group(4)) % 60)
    current = (now or datetime.now(ZoneInfo("Europe/Prague"))).time().replace(second=0, microsecond=0)
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end


class StudyWorker:
    """Executes queued Study Hub jobs in isolated /work worktrees."""

    def __init__(
        self,
        *,
        db: StudyDatabase,
        vault: VaultManager,
        gemini_api_key: str = "",
        anthropic_api_key: str = "",
        providers_override: dict[str, Any] | None = None,
    ):
        self.db = db
        self.vault = vault
        self.gemini_api_key = gemini_api_key.strip()
        self.anthropic_api_key = anthropic_api_key.strip()
        self.providers_override = providers_override or {}
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

    def wake(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def _get_provider(self, provider_name: str) -> Any:
        if provider_name in self.providers_override:
            return self.providers_override[provider_name]
        if provider_name == "agy":
            return AgyCliProvider(model=self.db.get_setting("agy_model", "auto"))
        if provider_name == "gemini-api":
            return GeminiApiProvider(
                self.gemini_api_key or os.environ.get("GEMINI_API_KEY", ""),
                model=self.db.get_setting("gemini_model", "gemini-2.5-pro"),
            )
        if provider_name == "claude-api":
            return ClaudeApiProvider(
                self.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", ""),
                model=self.db.get_setting("claude_model", "claude-3-7-sonnet-latest"),
            )
        raise ValueError(f"Unsupported provider '{provider_name}'")

    def _select_fallback_provider(self) -> str | None:
        if "gemini-api" in self.providers_override or self.gemini_api_key or os.environ.get("GEMINI_API_KEY"):
            return "gemini-api"
        if "claude-api" in self.providers_override or self.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY"):
            return "claude-api"
        return None

    def _prepare_attachments(self, job: dict[str, Any], tmp_job_dir: Path) -> tuple[str, list[Path], list[Path]]:
        """Extract text from uploaded PDFs/text files and stage original attachments under /work/tmp/job-<id>."""
        raw_paths = [
            str(p).strip()
            for p in (job.get("attachment_paths") or [])
            if str(p).strip()
        ]
        if not raw_paths:
            single = (job.get("attachment_path") or "").strip()
            if single:
                raw_paths = [single]
        if not raw_paths:
            return "", [], []

        tmp_job_dir.mkdir(parents=True, exist_ok=True)
        attachments_dir = tmp_job_dir / "attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)

        sections: list[str] = []
        image_paths: list[Path] = []
        staged_files: list[Path] = []
        first_pdf_written = False

        for idx, raw_path in enumerate(raw_paths, start=1):
            att_path = Path(raw_path)
            if not att_path.is_file():
                self.db.append_job_log(job["id"], f"[warn] Attachment not found: {raw_path}")
                continue

            display_name = sanitize_extracted_text(_UPLOAD_PREFIX_RE.sub("", att_path.name) or att_path.name)
            staged_path = attachments_dir / f"{idx:02d}_{display_name}"
            shutil.copy2(att_path, staged_path)
            staged_files.append(staged_path)

            suffix = att_path.suffix.lower()
            if suffix == ".pdf":
                if fitz is None:
                    self.db.append_job_log(job["id"], f"[warn] pymupdf unavailable; staged PDF {display_name}")
                    sections.append(
                        f"=== File {idx}: {display_name} (PDF) ===\nPDF file staged at: {staged_path}"
                    )
                    continue

                pages_text: list[str] = []
                slides_meta: list[dict[str, Any]] = []
                doc = fitz.open(str(att_path))
                try:
                    page_count = len(doc)
                    for page_idx, page in enumerate(doc):
                        txt = sanitize_extracted_text(page.get_text("text")).strip()
                        pages_text.append(f"--- Page {page_idx + 1} ---\n{txt}")
                        slides_meta.append({"page": page_idx + 1, "text": txt})
                finally:
                    doc.close()

                slides_json = json.dumps(slides_meta, ensure_ascii=False, indent=2)
                slides_file = tmp_job_dir / f"slides_{idx:02d}.json"
                slides_file.write_text(slides_json, encoding="utf-8")
                if not first_pdf_written:
                    (tmp_job_dir / "slides.json").write_text(slides_json, encoding="utf-8")
                    first_pdf_written = True

                self.db.append_job_log(
                    job["id"],
                    f"[prep] Extracted {page_count} PDF page(s) from {display_name} to {slides_file}",
                )
                sections.append(
                    f"=== File {idx}: {display_name} ({page_count} pages) ===\n"
                    + "\n\n".join(pages_text)
                )
            elif suffix in IMAGE_SUFFIXES:
                image_paths.append(staged_path)
                self.db.append_job_log(job["id"], f"[prep] Staged image {staged_path.name}")
                sections.append(
                    f"=== File {idx}: {display_name} (Image) ===\n"
                    f"Uploaded photo/image staged at: {staged_path}"
                )
            else:
                try:
                    txt = sanitize_extracted_text(att_path.read_text(encoding="utf-8", errors="replace")).strip()
                except OSError:
                    txt = ""
                self.db.append_job_log(
                    job["id"], f"[prep] Loaded text attachment {display_name} ({len(txt)} chars)"
                )
                sections.append(f"=== File {idx}: {display_name} ===\n{txt}")

        combined_text = sanitize_extracted_text("\n\n".join(sections))
        if combined_text:
            (tmp_job_dir / "extracted_input.txt").write_text(combined_text, encoding="utf-8")
        return combined_text, image_paths, staged_files

    def is_job_eligible(self, job: dict[str, Any], now: datetime | None = None) -> bool:
        if job["status"] != "queued":
            return False
        if job["schedule_mode"] != "drain":
            return True
        if self.db.get_setting("drain_trigger_requested", "0") == "1":
            return True
        window = self.db.get_setting("agy_drain_window", "22:00-07:00")
        return is_within_drain_window(window, now=now)

    def run_job(self, job_id: int) -> dict[str, Any] | None:
        """Claim and execute a single job synchronously (safe for executor or unit tests)."""
        if not self.db.claim_job(job_id):
            return self.db.get_job(job_id)

        job = self.db.get_job(job_id)
        assert job is not None
        self.db.append_job_log(job_id, f"[worker] Claimed job #{job_id} ({job['job_type']} / {job['provider']})")

        tmp_job_dir = self.vault.work_dir / "tmp" / f"job-{job_id}"
        rework_diff_id: int | None = None
        target_rel = job.get("target_path", "")
        if job["job_type"] == "rework_diff" and ":" in target_rel:
            prefix_id, target_rel = target_rel.split(":", 1)
            if prefix_id.isdigit():
                rework_diff_id = int(prefix_id)

        try:
            extracted_text, image_paths, attachment_files = self._prepare_attachments(job, tmp_job_dir)
            before_snap = self.vault.snapshot_files(self.vault.vault_dir)

            with self.vault.isolated_worktree(job_id) as wt_path:
                existing_content = ""
                if target_rel and (wt_path / target_rel).is_file():
                    existing_content = (wt_path / target_rel).read_text(encoding="utf-8")

                macros = ""
                if (wt_path / "LaTeX Makra.md").is_file():
                    macros = (wt_path / "LaTeX Makra.md").read_text(encoding="utf-8")

                cheat_sheet_path, cheat_sheet_content = load_subject_cheat_sheet(wt_path, job["subject"])
                if cheat_sheet_path:
                    self.db.append_job_log(job_id, f"[prep] Active exam cheat sheet detected: {cheat_sheet_path}")

                ctx = ProviderContext(
                    job=job,
                    wt_path=wt_path,
                    extracted_text=extracted_text,
                    image_paths=image_paths,
                    vault_catalog=build_vault_catalog(wt_path),
                    latex_macros=macros,
                    target_existing_content=existing_content,
                    attachment_files=attachment_files,
                    tmp_job_dir=tmp_job_dir if tmp_job_dir.exists() else None,
                    cheat_sheet_path=cheat_sheet_path,
                    cheat_sheet_content=cheat_sheet_content,
                )

                active_provider_name = job["provider"]
                provider = self._get_provider(active_provider_name)
                try:
                    res = provider.run(ctx, lambda line: self.db.append_job_log(job_id, line))
                except QuotaOrAuthError as q_err:
                    self.db.append_job_log(job_id, f"[quota/auth] {q_err}")
                    if job.get("allow_api_fallback") and active_provider_name == "agy":
                        fb_name = self._select_fallback_provider()
                        if fb_name:
                            self.db.append_job_log(job_id, f"[fallback] Switching provider to {fb_name}")
                            self.db.update_job(job_id, provider=fb_name)
                            fb_provider = self._get_provider(fb_name)
                            res = fb_provider.run(ctx, lambda line: self.db.append_job_log(job_id, line))
                        else:
                            raise
                    else:
                        raise

                outcome = self.vault.apply_worktree_outputs(
                    wt_path=wt_path,
                    before_snapshot=before_snap,
                    job_id=job_id,
                    subject=job["subject"],
                    title=job["title"],
                    auditor_notes=res.auditor_notes,
                    rework_diff_id=rework_diff_id,
                )

            summary = (
                f"{res.summary} | committed={len(outcome['committed_files'])}, "
                f"diffs={len(outcome['staged_diffs'])}"
            )
            self.db.append_job_log(job_id, f"[done] {summary}")
            return self.db.update_job(
                job_id,
                status="completed",
                result_summary=summary,
                created_files=outcome["committed_files"],
            )
        except QuotaOrAuthError as exc:
            self.db.append_job_log(job_id, f"[paused_quota] {exc}")
            return self.db.update_job(job_id, status="paused_quota", error_message=str(exc))
        except Exception as exc:
            self.db.append_job_log(job_id, f"[error] {exc}")
            return self.db.update_job(job_id, status="failed", error_message=str(exc))
        finally:
            shutil.rmtree(tmp_job_dir, ignore_errors=True)

    def process_once(self, now: datetime | None = None) -> int:
        """Process all currently eligible queued jobs; return number processed."""
        processed = 0
        for job in self.db.list_queued_jobs():
            if self.is_job_eligible(job, now=now):
                self.run_job(job["id"])
                processed += 1
        # Reset manual one-shot drain flag after queue drain cycle finishes.
        if self.db.get_setting("drain_trigger_requested", "0") == "1":
            self.db.set_setting("drain_trigger_requested", "0")
        return processed

    async def run_forever(self, poll_seconds: float = 10.0) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.to_thread(self.process_once)
            except Exception as exc:
                print(f"[study-worker] unexpected loop error: {exc}", flush=True)
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass
