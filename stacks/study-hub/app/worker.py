"""Background job queue worker, PDF preprocessing, two-horizon agy quota drain, and 4-tier idle autonomy."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import time as time_mod
from datetime import datetime, timedelta, timezone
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
    parse_agy_usage,
)
from app.quota import (
    ScheduleDecision,
    ensure_prague_dt,
    evaluate_agy_schedule,
    is_within_time_window,
)
from app.sandbox import SandboxManager
from app.vault import (
    VaultManager,
    discover_vault_subjects,
    load_subject_cheat_sheet,
    resolve_active_subjects,
)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{10}_")


def sanitize_extracted_text(text: str) -> str:
    """Strip NUL bytes and non-whitespace ASCII control chars (e.g. TeX cmex glyphs)."""
    return _CONTROL_CHARS_RE.sub("", text or "")


def is_within_drain_window(window_str: str, now: datetime | None = None) -> bool:
    """Return True if local time falls inside HH:MM-HH:MM (supports overnight wrap)."""
    return is_within_time_window(window_str, now=now)


class StudyWorker:
    """Executes queued Study Hub jobs in isolated /work worktrees or /work/dev-sandboxes."""

    def __init__(
        self,
        *,
        db: StudyDatabase,
        vault: VaultManager,
        sandbox: SandboxManager | None = None,
        gemini_api_key: str = "",
        anthropic_api_key: str = "",
        providers_override: dict[str, Any] | None = None,
        usage_fetcher: Callable[[], dict[str, Any]] | None = None,
    ):
        self.db = db
        self.vault = vault
        self.sandbox = sandbox
        self.gemini_api_key = gemini_api_key.strip()
        self.anthropic_api_key = anthropic_api_key.strip()
        self.providers_override = providers_override or {}
        self._usage_fetcher = usage_fetcher
        self._cached_usage: dict[str, Any] | None = None
        self._cached_usage_ts: float = 0.0
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

    def wake(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def invalidate_usage_cache(self) -> None:
        self._cached_usage = None
        self._cached_usage_ts = 0.0

    def get_usage(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if self._usage_fetcher is not None:
            return self._usage_fetcher()
        now_mono = time_mod.monotonic()
        if not force_refresh and self._cached_usage is not None and (now_mono - self._cached_usage_ts) < 30.0:
            return self._cached_usage
        usage = parse_agy_usage()
        self._cached_usage = usage
        self._cached_usage_ts = now_mono
        return usage

    def evaluate_schedule(self, now: datetime | None = None, *, force_refresh: bool = False) -> ScheduleDecision:
        usage = self.get_usage(force_refresh=force_refresh)
        settings = self.db.get_all_settings()
        return evaluate_agy_schedule(usage, settings, now=now)

    def _get_provider(self, provider_name: str, preferred_pool: str | None = None) -> Any:
        if provider_name in self.providers_override:
            return self.providers_override[provider_name]
        if provider_name == "agy":
            return AgyCliProvider(
                model=self.db.get_setting("agy_model", "auto"),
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
        return self.evaluate_schedule(now=now).can_drain

    def run_job(self, job_id: int, *, preferred_pool: str | None = None) -> dict[str, Any] | None:
        """Claim and execute a single job synchronously (safe for executor or unit tests)."""
        if not self.db.claim_job(job_id):
            return self.db.get_job(job_id)

        job = self.db.get_job(job_id)
        assert job is not None
        self.db.append_job_log(
            job_id,
            f"[worker] Claimed job #{job_id} ({job['job_type']} / {job['provider']}"
            + (f" / pool={preferred_pool}" if preferred_pool else "")
            + ")",
        )

        # Isolated Dev Sandbox path for autonomous system proposals & proposal reworks.
        if job["job_type"] in {"auto_system_improve", "rework_proposal"}:
            if self.sandbox is None:
                return self.db.update_job(
                    job_id,
                    status="failed",
                    error_message="SandboxManager is not configured on StudyWorker.",
                )
            rework_prop_id: int | None = None
            raw_target = str(job.get("target_path") or "").strip()
            if job["job_type"] == "rework_proposal" and raw_target.isdigit():
                rework_prop_id = int(raw_target)
            try:
                provider = self._get_provider(job["provider"], preferred_pool=preferred_pool)
                proposal = self.sandbox.execute_sandbox_job(
                    job=job,
                    provider=provider,
                    on_log=lambda line: self.db.append_job_log(job_id, line),
                    rework_proposal_id=rework_prop_id,
                )
                summary = f"Proposal #{proposal['id']} [{proposal['scope']}]: {proposal['title']}"
                self.db.append_job_log(job_id, f"[done] {summary}")
                return self.db.update_job(job_id, status="completed", result_summary=summary)
            except QuotaOrAuthError as exc:
                return self._pause_job_on_quota(job_id, exc)
            except Exception as exc:
                self.db.append_job_log(job_id, f"[error] {exc}")
                return self.db.update_job(job_id, status="failed", error_message=str(exc))
            finally:
                self.invalidate_usage_cache()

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
                )

                active_provider_name = job["provider"]
                provider = self._get_provider(active_provider_name, preferred_pool=preferred_pool)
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
            self.invalidate_usage_cache()
            shutil.rmtree(tmp_job_dir, ignore_errors=True)

    def _pause_job_on_quota(self, job_id: int, exc: QuotaOrAuthError) -> dict[str, Any] | None:
        self.invalidate_usage_cache()
        usage = self.get_usage(force_refresh=True)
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
    # 4-Tier Autonomous Idle Work Dispatcher
    # ------------------------------------------------------------------
    def _can_spawn_sandbox_proposal(
        self,
        settings: dict[str, str],
        decision: ScheduleDecision,
        now: datetime | None = None,
        *,
        ignore_window: bool = False,
    ) -> bool:
        if self.sandbox is None or settings.get("sandbox_enabled", "1") != "1":
            return False
        try:
            max_pending = max(1, int(settings.get("sandbox_max_pending", "2")))
        except ValueError:
            max_pending = 2
        open_props = [
            p for p in self.db.list_proposals(limit=50) if p["status"] in {"pending", "reworking"}
        ]
        if len(open_props) >= max_pending:
            return False

        local_now = ensure_prague_dt(now)
        utc_now = local_now.astimezone(timezone.utc)
        try:
            cooldown_h = max(0.0, float(settings.get("sandbox_cooldown_hours", "18")))
        except ValueError:
            cooldown_h = 18.0
        last_sb = self.db.last_sandbox_job_time()
        if last_sb is not None and (utc_now - last_sb) < timedelta(hours=cooldown_h):
            return False

        if ignore_window or decision.reason == "weekly_pre_reset_sprint":
            return True
        sb_window = settings.get("sandbox_window", "19:00-06:00")
        return is_within_time_window(sb_window, now=local_now)

    def create_note_audit_job(
        self,
        *,
        schedule_mode: str = "drain",
        allow_stale_recheck: bool = False,
    ) -> dict[str, Any] | None:
        settings = self.db.get_all_settings()
        avail_subjects = discover_vault_subjects(self.vault.vault_dir)
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), avail_subjects)
        target = self.vault.select_untouched_note_target(
            active_subjects,
            allow_stale_recheck=allow_stale_recheck,
        )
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
        return self.db.create_job(
            job_type="auto_note_audit",
            subject=target["subject"],
            title=f"Kontrola poznamky: {Path(rel_file).stem}{sec_label}",
            prompt=prompt,
            provider="agy",
            schedule_mode=schedule_mode,
            target_path=target_spec,
        )

    def create_sandbox_improvement_job(
        self,
        *,
        schedule_mode: str = "drain",
        hint: str = "",
    ) -> dict[str, Any]:
        prompt = (
            hint.strip()
            if hint.strip()
            else "Autonomous note-system review: propose, implement, and test one high-value upgrade or fix."
        )
        return self.db.create_job(
            job_type="auto_system_improve",
            subject="System",
            title="Sandbox revize poznamkoveho systemu",
            prompt=prompt,
            provider="agy",
            schedule_mode=schedule_mode,
        )

    def spawn_autonomous_idle_job(
        self,
        decision: ScheduleDecision,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """
        Spawn at most ONE autonomous drain task when the user queue is empty:
        Tier 1: `00_Inbox/` triage
        Tier 2: Morning 5h anchor preferred action (`review` or `sandbox`) / Evening Sandbox window
        Tier 3: Random untouched note/section audit of active subjects
        Tier 4: Fallback Sandbox or stale note re-audit during final Weekly Pre-Reset Sprint
        """
        if not decision.can_drain:
            return None
        settings = self.db.get_all_settings()
        if settings.get("auto_idle_enabled", "1") != "1":
            return None
        if not any(p.has_telemetry for p in decision.pools.values()):
            return None
        if self.db.list_active_jobs():
            return None

        # Priority 1: Unprocessed 00_Inbox/ files.
        inbox_item = self.vault.discover_unprocessed_inbox_item()
        if inbox_item is not None:
            rel = inbox_item["rel_path"]
            abs_p = inbox_item["abs_path"]
            subj = inbox_item["subject"]
            return self.db.create_job(
                job_type="auto_inbox",
                subject=subj,
                title=f"Inbox trideni: {abs_p.name}",
                prompt=(
                    f"Zpracuj polozku `{rel}` ze slozky `00_Inbox/` do strukturovanych poznamek vaultu "
                    "(`01_Zdroje/`, `02_Koncepty/`, `05_Priklady/`), propoj ji z prislusneho `03_MOC/` a pokud "
                    "jde o `.md` soubor v `00_Inbox/`, po zacleneni jej ve worktree odstran (pujde ke schvaleni do Diff Review)."
                ),
                provider="agy",
                schedule_mode="drain",
                attachment_paths=[str(abs_p)],
                target_path=rel,
            )

        # Priority 2a: Planned Morning 5h Reset Anchor action when nothing is queued.
        if decision.is_anchor_trigger:
            anchor_act = settings.get("agy_5h_anchor_idle_action", "review").strip().lower()
            if anchor_act == "none":
                return None
            if anchor_act == "sandbox" and self._can_spawn_sandbox_proposal(
                settings, decision, now=now, ignore_window=True
            ):
                return self.create_sandbox_improvement_job(schedule_mode="drain")
            job = self.create_note_audit_job(schedule_mode="drain", allow_stale_recheck=True)
            if job is not None:
                return job
            if self._can_spawn_sandbox_proposal(settings, decision, now=now, ignore_window=True):
                return self.create_sandbox_improvement_job(schedule_mode="drain")
            return None

        # Priority 2b: Scheduled evening Sandbox window (max 1 per cooldown, e.g. 18h).
        if self._can_spawn_sandbox_proposal(settings, decision, now=now):
            return self.create_sandbox_improvement_job(schedule_mode="drain")

        # Priority 3: Random untouched note/section audit across active subjects.
        audit_job = self.create_note_audit_job(
            schedule_mode="drain",
            allow_stale_recheck=(decision.reason == "weekly_pre_reset_sprint"),
        )
        if audit_job is not None:
            return audit_job

        return None

    def process_once(self, now: datetime | None = None) -> int:
        """Process currently eligible queued jobs (re-checking quota between drain jobs) + 1 idle job if empty."""
        processed = 0
        local_now = ensure_prague_dt(now)
        utc_now = local_now.astimezone(timezone.utc)

        usage = self.get_usage(force_refresh=True)
        self.db.revive_paused_quota_jobs(current_usage=usage, now_utc=utc_now)

        for job in self.db.list_queued_jobs():
            if job["schedule_mode"] != "drain":
                decision = self.evaluate_schedule(now=local_now)
                pref_pool = None
                if job["provider"] == "agy":
                    c_low = (decision.pools["gemini"].five_hour_pct or 100) < 5 or (
                        decision.pools["gemini"].weekly_pct or 100
                    ) < 5
                    pref_pool = "claude" if c_low else "gemini"
                self.run_job(job["id"], preferred_pool=pref_pool)
                processed += 1
            else:
                decision = self.evaluate_schedule(now=local_now, force_refresh=(processed > 0))
                if decision.can_drain:
                    pref_pool = decision.recommended_drain_pool if job["provider"] == "agy" else None
                    self.run_job(job["id"], preferred_pool=pref_pool)
                    processed += 1

        # If no user jobs ran (or queue is now drained) and drain budget is open, dispatch 1 autonomous idle task.
        if processed == 0:
            decision = self.evaluate_schedule(now=local_now)
            idle_job = self.spawn_autonomous_idle_job(decision, now=local_now)
            if idle_job is not None:
                self.run_job(idle_job["id"], preferred_pool=decision.recommended_drain_pool)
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
