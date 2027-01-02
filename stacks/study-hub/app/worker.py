"""Background job queue worker, PDF preprocessing, and agy-quota leased study autonomy."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz  # type: ignore
    except ImportError:
        fitz = None

from app.db import StudyDatabase, utc_now_iso
from app.providers import (
    AgyCliProvider,
    ClaudeApiProvider,
    GeminiApiProvider,
    ProviderContext,
    QuotaOrAuthError,
    build_vault_catalog,
    sanitize_cli_text as sanitize_extracted_text,
)
from app.quota_client import (
    LeaseKeeper,
    QuotaClient,
    ensure_prague_dt,
    is_within_time_window,
    offline_fallback_status,
)
from app.pdfs import PdfArchiveManager, sanitize_pdf_filename
from app.vault import (
    VaultManager,
    _extract_note_subjects,
    _parse_frontmatter_mapping,
    load_subject_cheat_sheet,
)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{10}_")


def is_within_drain_window(window_str: str, now: datetime | None = None) -> bool:
    """Return True if local time falls inside HH:MM-HH:MM (supports overnight wrap)."""
    return is_within_time_window(window_str, now=now)


class StudyWorker:
    """Executes queued Study Hub jobs in isolated /work worktrees using agy-quota leases."""

    def __init__(
        self,
        *,
        db: StudyDatabase,
        vault: VaultManager,
        quota_client: QuotaClient | None = None,
        gemini_api_key: str = "",
        anthropic_api_key: str = "",
        providers_override: dict[str, Any] | None = None,
        status_fetcher: Callable[[], dict[str, Any]] | None = None,
        pdf_archive: PdfArchiveManager | None = None,
    ):
        self.db = db
        self.vault = vault
        self.quota_client = quota_client or QuotaClient(base_url="", consumer="study-worker")
        self.gemini_api_key = gemini_api_key.strip()
        self.anthropic_api_key = anthropic_api_key.strip()
        self.providers_override = providers_override or {}
        self._status_fetcher = status_fetcher
        self.pdf_archive = pdf_archive or PdfArchiveManager(
            getattr(vault, "vault_dir", vault.work_dir),
            db.db_path.parent,
            vault.work_dir,
            db,
        )
        self._last_upload_cleanup_ts: float = 0.0
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

    def wake(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def get_quota_status(self, now: datetime | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
        if self._status_fetcher is not None:
            return self._status_fetcher()
        settings = self.db.get_all_settings()
        if self.quota_client.enabled:
            try:
                return self.quota_client.get_status(force_refresh=force_refresh)
            except Exception as exc:
                print(f"[study-worker] agy-quota status fallback: {exc}", flush=True)
        return offline_fallback_status(settings, now=now)

    def _get_provider(
        self,
        provider_name: str,
        preferred_pool: str | None = None,
        chosen_model: str | None = None,
    ) -> Any:
        if provider_name in self.providers_override:
            return self.providers_override[provider_name]
        if provider_name == "agy":
            model = (chosen_model or "").strip() or self.db.get_setting("agy_gemini_model", "gemini-helium-high")
            return AgyCliProvider(
                model=model,
                preferred_pool=preferred_pool,
            )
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

    def _archived_pdf_refs_for_job(self, job: dict[str, Any]) -> list[str]:
        refs: list[str] = []
        raw_paths = [str(p).strip() for p in (job.get("attachment_paths") or []) if str(p).strip()]
        if not raw_paths:
            single = (job.get("attachment_path") or "").strip()
            if single:
                raw_paths = [single]
        pdfs_root = self.pdf_archive.pdfs_dir.resolve()
        for raw_p in raw_paths:
            p = Path(raw_p)
            if p.suffix.lower() != ".pdf":
                continue
            try:
                resolved = p.resolve()
                if resolved.is_relative_to(pdfs_root):
                    rel = resolved.relative_to(pdfs_root)
                    if len(rel.parts) == 2:
                        refs.append(self.pdf_archive.vault_rel_path(rel.parts[0], rel.parts[1]))
                        continue
            except OSError:
                pass
            subj = (job.get("subject") or "").strip()
            if subj and subj.lower() != "inbox":
                try:
                    canon_subj = self.pdf_archive.canonicalize_subject(subj)
                    clean_name = sanitize_pdf_filename(p.name)
                    refs.append(self.pdf_archive.vault_rel_path(canon_subj, clean_name))
                except ValueError:
                    continue
        return list(dict.fromkeys(refs))

    def _infer_subject_from_job_outputs(self, job: dict[str, Any], outcome: dict[str, Any]) -> str:
        candidates: list[tuple[str, str]] = []
        for rel in outcome.get("committed_files") or []:
            if not str(rel).lower().endswith(".md"):
                continue
            fp = self.vault.vault_dir / rel
            if fp.is_file():
                try:
                    candidates.append((str(rel), fp.read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    continue
        for diff in outcome.get("staged_diffs") or []:
            rel = str(diff.get("file_path") or "")
            if not rel.lower().endswith(".md"):
                continue
            content = str(diff.get("proposed_content") or "")
            if content:
                candidates.append((rel, content))

        for rel, text in candidates:
            fm = _parse_frontmatter_mapping(text)
            for subj in _extract_note_subjects(fm, rel):
                if subj and subj.strip().lower() != "inbox":
                    try:
                        return self.pdf_archive.canonicalize_subject(subj)
                    except ValueError:
                        continue

        fallback = (job.get("subject") or "").strip()
        if fallback and fallback.lower() != "inbox":
            try:
                return self.pdf_archive.canonicalize_subject(fallback)
            except ValueError:
                pass
        return "Inbox"

    def _prepare_attachments(self, job: dict[str, Any], tmp_job_dir: Path) -> tuple[str, list[Path], list[Path]]:
        """Extract text from uploaded PDFs/text files and stage original attachments under /work/tmp/job-<id>."""
        raw_paths = [str(p).strip() for p in (job.get("attachment_paths") or []) if str(p).strip()]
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
                    sections.append(f"=== File {idx}: {display_name} (PDF) ===\nPDF file staged at: {staged_path}")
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
                    f"=== File {idx}: {display_name} ({page_count} pages) ===\n" + "\n\n".join(pages_text)
                )
            elif suffix in IMAGE_SUFFIXES:
                image_paths.append(staged_path)
                self.db.append_job_log(job["id"], f"[prep] Staged image {staged_path.name}")
                sections.append(
                    f"=== File {idx}: {display_name} (Image) ===\nUploaded photo/image staged at: {staged_path}"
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
        status = self.get_quota_status(now=now)
        return bool((status.get("schedule") or {}).get("can_drain"))

    def run_job(
        self,
        job_id: int,
        *,
        preferred_pool: str | None = None,
        chosen_model: str | None = None,
    ) -> dict[str, Any] | None:
        """Claim and execute a single study job synchronously (safe for executor or unit tests)."""
        if not self.db.claim_job(job_id):
            return self.db.get_job(job_id)

        job = self.db.get_job(job_id)
        assert job is not None
        meta_parts = [job["job_type"], job["provider"]]
        if preferred_pool:
            meta_parts.append(f"pool={preferred_pool}")
        if chosen_model:
            meta_parts.append(f"model={chosen_model}")
        self.db.append_job_log(
            job_id,
            f"[study-worker] Claimed job #{job_id} ({' / '.join(meta_parts)})",
        )

        tmp_job_dir = self.vault.work_dir / "tmp" / f"job-{job_id}"
        rework_diff_id: int | None = None
        target_rel = job.get("target_path", "")
        section_heading = ""
        if job["job_type"] == "rework_diff" and ":" in target_rel:
            prefix_id, target_rel = target_rel.split(":", 1)
            if prefix_id.isdigit():
                rework_diff_id = int(prefix_id)
        elif "#" in target_rel:
            target_rel, section_heading = target_rel.split("#", 1)

        try:
            extracted_text, image_paths, attachment_files = self._prepare_attachments(job, tmp_job_dir)
            before_snap = self.vault.snapshot_files(self.vault.vault_dir)
            pre_target_sha = ""
            if target_rel and (self.vault.vault_dir / target_rel).is_file():
                pre_target_sha = hashlib.sha256((self.vault.vault_dir / target_rel).read_bytes()).hexdigest()

            with self.vault.isolated_worktree(job_id) as wt_path:
                existing_content = ""
                if target_rel and (wt_path / target_rel).is_file():
                    existing_content = (wt_path / target_rel).read_text(encoding="utf-8", errors="replace")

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
                    archived_pdf_refs=self._archived_pdf_refs_for_job(job),
                )

                active_provider_name = job["provider"]
                provider = self._get_provider(
                    active_provider_name,
                    preferred_pool=preferred_pool,
                    chosen_model=chosen_model,
                )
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

            if job["job_type"] == "auto_inbox" and target_rel and pre_target_sha:
                self.db.record_inbox_triage(file_path=target_rel, file_sha256=pre_target_sha, job_id=job_id)
                inbox_abs = self.vault.vault_dir / target_rel
                if target_rel.lower().endswith(".pdf") and inbox_abs.is_file():
                    inferred = self._infer_subject_from_job_outputs(job, outcome)
                    meta = self.pdf_archive.archive_inbox_pdf(inbox_abs, subject=inferred)
                    self.db.update_job_attachments(job_id, [meta["archive_path"]])
                    self.db.append_job_log(
                        job_id,
                        f"[pdf-archive] Archived inbox PDF {target_rel} -> {meta['subject']}/{meta['filename']}",
                    )
            elif job["job_type"] == "auto_note_audit" and target_rel and pre_target_sha:
                audit_outcome = "staged_diff" if outcome["staged_diffs"] else "clean"
                self.db.record_note_review(
                    file_path=target_rel,
                    section_heading=section_heading,
                    file_sha256=pre_target_sha,
                    subject=job["subject"],
                    outcome=audit_outcome,
                    job_id=job_id,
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
            return self._pause_job_on_quota(job_id, exc)
        except Exception as exc:
            self.db.append_job_log(job_id, f"[error] {exc}")
            return self.db.update_job(job_id, status="failed", error_message=str(exc))
        finally:
            self.quota_client.invalidate_cache()
            shutil.rmtree(tmp_job_dir, ignore_errors=True)

    def _pause_job_on_quota(self, job_id: int, exc: QuotaOrAuthError) -> dict[str, Any] | None:
        self.quota_client.invalidate_cache()
        status = self.get_quota_status(force_refresh=True)
        usage = status.get("usage") or {}
        snap = {
            "paused_at": utc_now_iso(),
            "gemini_5h_reset": usage.get("gemini_5h_reset", ""),
            "gemini_weekly_reset": usage.get("gemini_weekly_reset", ""),
            "claude_5h_reset": usage.get("claude_5h_reset", ""),
            "claude_weekly_reset": usage.get("claude_weekly_reset", ""),
        }
        self.db.append_job_log(job_id, f"[paused_quota] {exc}")
        return self.db.update_job(
            job_id,
            status="paused_quota",
            error_message=str(exc),
            quota_snapshot=snap,
        )

    # ------------------------------------------------------------------
    # Autonomous Study Idle Work (Tier 2: 00_Inbox & Note Audits)
    # ------------------------------------------------------------------
    def create_note_audit_job(
        self,
        *,
        schedule_mode: str = "drain",
        allow_stale_recheck: bool = False,
    ) -> dict[str, Any] | None:
        return self.vault.create_note_audit_job(
            schedule_mode=schedule_mode,
            allow_stale_recheck=allow_stale_recheck,
        )

    def _plan_autonomous_idle_job(
        self,
        schedule: dict[str, Any],
        quota_settings: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Select at most ONE autonomous study task (`00_Inbox/` triage or note audit) without DB writes."""
        if not schedule.get("can_drain"):
            return None
        settings = {**self.db.get_all_settings(), **(quota_settings or {})}
        if str(settings.get("auto_idle_enabled", "1")) != "1":
            return None
        pools = schedule.get("pools") or {}
        if not any(bool(p.get("has_telemetry")) for p in pools.values() if isinstance(p, dict)):
            return None
        if self.db.list_active_jobs():
            return None

        # Priority 1: Unprocessed 00_Inbox/ files.
        inbox_item = self.vault.discover_unprocessed_inbox_item()
        if inbox_item is not None:
            rel = inbox_item["rel_path"]
            abs_p = inbox_item["abs_path"]
            return {
                "job_type": "auto_inbox",
                "subject": inbox_item["subject"],
                "title": f"Inbox trideni: {abs_p.name}",
                "prompt": (
                    f"Zpracuj polozku `{rel}` ze slozky `00_Inbox/` do strukturovanych poznamek vaultu "
                    "(`01_Zdroje/`, `02_Koncepty/`, `05_Priklady/`), propoj ji z prislusneho `03_MOC/` a pokud "
                    "jde o `.md` soubor v `00_Inbox/`, po zacleneni jej ve worktree odstran (pujde ke schvaleni do Diff Review)."
                ),
                "provider": "agy",
                "schedule_mode": "drain",
                "attachment_paths": [str(abs_p)],
                "target_path": rel,
            }

        # Priority 2: Random untouched note/section audit across active subjects.
        # Allow stale re-audits only during the last-night sprint (weekly anchor runs untouched work only).
        return self.vault.plan_note_audit_job(
            schedule_mode="drain",
            allow_stale_recheck=bool(schedule.get("is_last_night_sprint")),
        )

    def spawn_autonomous_idle_job(
        self,
        schedule: dict[str, Any],
        quota_settings: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        plan = self._plan_autonomous_idle_job(schedule, quota_settings=quota_settings)
        return self.db.create_job(**plan) if plan else None

    def _run_with_optional_lease(
        self,
        job: dict[str, Any],
        *,
        tier: int,
        require_drain: bool,
        fallback_pool: str | None = None,
        fallback_model: str | None = None,
    ) -> bool:
        if job["provider"] == "agy" and self.quota_client.enabled:
            try:
                acq = self.quota_client.acquire_lease(
                    tier=tier,
                    job_ref=f"study-job-{job['id']}",
                    ttl_sec=1200,
                    require_drain=require_drain,
                )
            except Exception as exc:
                print(f"[study-worker] agy-quota lease error: {exc}", flush=True)
                return False
            if not acq.get("granted"):
                return False
            lease_id = (acq.get("lease") or {}).get("lease_id")
            pool = str(acq.get("recommended_pool") or fallback_pool or "gemini")
            model = str(acq.get("recommended_model") or fallback_model or "") or None
            with LeaseKeeper(self.quota_client, lease_id, ttl_sec=1200):
                self.run_job(job["id"], preferred_pool=pool, chosen_model=model)
            return True

        self.run_job(job["id"], preferred_pool=fallback_pool, chosen_model=fallback_model)
        return True

    def process_once(self, now: datetime | None = None) -> int:
        """Process eligible queued jobs using agy-quota leases + 1 autonomous study idle job if empty."""
        processed = 0
        local_now = ensure_prague_dt(now)
        utc_now = local_now.astimezone(timezone.utc)

        status = self.get_quota_status(now=local_now, force_refresh=False)
        usage = status.get("usage") or {}
        schedule = status.get("schedule") or {}
        self.db.revive_paused_quota_jobs(current_usage=usage, now_utc=utc_now)

        now_mono = time.monotonic()
        if self._last_upload_cleanup_ts == 0.0 or (now_mono - self._last_upload_cleanup_ts) >= 3600.0:
            self._last_upload_cleanup_ts = now_mono
            try:
                self.pdf_archive.cleanup_old_ephemeral_uploads(max_age_days=7)
            except Exception as exc:
                print(f"[study-worker] ephemeral upload cleanup failed: {exc}", flush=True)

        lease_blocked_drain = False
        for job in self.db.list_queued_jobs():
            # The queue snapshot can be stale (job cancelled via the web UI meanwhile);
            # skip without acquiring an agy-quota lease for a job that will not run.
            fresh = self.db.get_job(job["id"])
            if fresh is None or fresh["status"] != "queued":
                continue
            job = fresh
            if job["schedule_mode"] != "drain":
                imm_pool = str(schedule.get("recommended_immediate_pool") or "gemini")
                imm_model = str(schedule.get("recommended_immediate_model") or "") or None
                if self._run_with_optional_lease(
                    job,
                    tier=0,
                    require_drain=False,
                    fallback_pool=imm_pool,
                    fallback_model=imm_model,
                ):
                    processed += 1
            else:
                if processed > 0:
                    status = self.get_quota_status(now=local_now, force_refresh=True)
                    schedule = status.get("schedule") or {}
                if schedule.get("can_drain"):
                    pref_pool = str(schedule.get("recommended_drain_pool") or "gemini")
                    pref_model = str(schedule.get("recommended_drain_model") or "") or None
                    if self._run_with_optional_lease(
                        job,
                        tier=1,
                        require_drain=True,
                        fallback_pool=pref_pool,
                        fallback_model=pref_model,
                    ):
                        processed += 1
                    else:
                        lease_blocked_drain = True

        if processed == 0 and not lease_blocked_drain and not status.get("active_lease"):
            plan = self._plan_autonomous_idle_job(schedule, quota_settings=status.get("settings"))
            if plan is not None:
                pref_pool = str(schedule.get("recommended_drain_pool") or "gemini")
                pref_model = str(schedule.get("recommended_drain_model") or "") or None
                if self.quota_client.enabled:
                    try:
                        acq = self.quota_client.acquire_lease(
                            tier=2,
                            job_ref="study-auto-idle",
                            ttl_sec=1200,
                            require_drain=True,
                        )
                    except Exception as exc:
                        print(f"[study-worker] agy-quota lease error: {exc}", flush=True)
                        acq = {"granted": False}
                    if acq.get("granted"):
                        lease_id = (acq.get("lease") or {}).get("lease_id")
                        pool = str(acq.get("recommended_pool") or pref_pool)
                        model = str(acq.get("recommended_model") or pref_model or "") or None
                        with LeaseKeeper(self.quota_client, lease_id, ttl_sec=1200):
                            idle_job = self.db.create_job(**plan)
                            self.run_job(idle_job["id"], preferred_pool=pool, chosen_model=model)
                        processed += 1
                    else:
                        lease_blocked_drain = True
                else:
                    idle_job = self.db.create_job(**plan)
                    self.run_job(idle_job["id"], preferred_pool=pref_pool, chosen_model=pref_model)
                    processed += 1

        trigger_active = (
            self.db.get_setting("drain_trigger_requested", "0") == "1"
            or str((status.get("settings") or {}).get("drain_trigger_requested", "0")) == "1"
        )
        if trigger_active and not lease_blocked_drain:
            self.db.set_setting("drain_trigger_requested", "0")
            if self.quota_client.enabled:
                try:
                    self.quota_client.update_settings({"drain_trigger_requested": False})
                except Exception:
                    pass
        return processed

    def recover_orphaned_jobs(self) -> dict[str, list[int]]:
        """Re-queue jobs stranded in `running` by a previous worker process (startup only)."""
        result = self.db.recover_orphaned_running_jobs()
        for job_id in (*result["requeued"], *result["failed"]):
            tmp_job_dir = self.vault.work_dir / "tmp" / f"job-{job_id}"
            if tmp_job_dir.exists():
                shutil.rmtree(tmp_job_dir, ignore_errors=True)
        if result["requeued"] or result["failed"]:
            print(
                f"[study-worker] recovered orphaned jobs: requeued={result['requeued']} "
                f"failed={result['failed']}",
                flush=True,
            )
        return result

    async def run_forever(self, poll_seconds: float = 5.0) -> None:
        try:
            await asyncio.to_thread(self.recover_orphaned_jobs)
        except Exception as exc:
            print(f"[study-worker] orphan recovery failed: {exc}", flush=True)
        try:
            await asyncio.to_thread(self.pdf_archive.cleanup_old_ephemeral_uploads, 7)
            self._last_upload_cleanup_ts = time.monotonic()
        except Exception as exc:
            print(f"[study-worker] startup upload cleanup failed: {exc}", flush=True)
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
