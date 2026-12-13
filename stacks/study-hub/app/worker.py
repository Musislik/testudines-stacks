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
from app.vault import VaultManager

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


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

    def _prepare_attachment(self, job: dict[str, Any], tmp_job_dir: Path) -> tuple[str, list[Path]]:
        att_raw = (job.get("attachment_path") or "").strip()
        if not att_raw:
            return "", []
        att_path = Path(att_raw)
        if not att_path.is_file():
            self.db.append_job_log(job["id"], f"[warn] Attachment not found: {att_raw}")
            return "", []

        tmp_job_dir.mkdir(parents=True, exist_ok=True)
        suffix = att_path.suffix.lower()
        if suffix == ".pdf":
            if fitz is None:
                self.db.append_job_log(job["id"], "[warn] pymupdf unavailable; passing PDF path only")
                return f"PDF file uploaded at: {att_path}", []
            doc = fitz.open(str(att_path))
            pages_text: list[str] = []
            slides_meta: list[dict[str, Any]] = []
            for idx, page in enumerate(doc):
                txt = page.get_text("text").strip()
                pages_text.append(f"--- Page {idx + 1} ---\n{txt}")
                slides_meta.append({"page": idx + 1, "text": txt})
            (tmp_job_dir / "slides.json").write_text(
                json.dumps(slides_meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self.db.append_job_log(
                job["id"], f"[prep] Extracted {len(doc)} PDF page(s) to {tmp_job_dir / 'slides.json'}"
            )
            return "\n\n".join(pages_text), []

        if suffix in IMAGE_SUFFIXES:
            dst_img = tmp_job_dir / att_path.name
            shutil.copy2(att_path, dst_img)
            self.db.append_job_log(job["id"], f"[prep] Staged image {dst_img.name}")
            return f"Uploaded photo/image: {dst_img.name}", [dst_img]

        try:
            return att_path.read_text(encoding="utf-8", errors="replace"), []
        except OSError:
            return "", []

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
            extracted_text, image_paths = self._prepare_attachment(job, tmp_job_dir)
            before_snap = self.vault.snapshot_files(self.vault.vault_dir)

            with self.vault.isolated_worktree(job_id) as wt_path:
                existing_content = ""
                if target_rel and (wt_path / target_rel).is_file():
                    existing_content = (wt_path / target_rel).read_text(encoding="utf-8")

                macros = ""
                if (wt_path / "LaTeX Makra.md").is_file():
                    macros = (wt_path / "LaTeX Makra.md").read_text(encoding="utf-8")

                ctx = ProviderContext(
                    job=job,
                    wt_path=wt_path,
                    extracted_text=extracted_text,
                    image_paths=image_paths,
                    vault_catalog=build_vault_catalog(wt_path),
                    latex_macros=macros,
                    target_existing_content=existing_content,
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
