"""Lightweight FastAPI Web UI and REST API for `study-web` (zero agy CLI, zero SSH, zero docker.sock)."""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import httpx

from app.anki import export_subject_apkg, summarize_anki_subjects
from app.db import StudyDatabase
from app.pdfs import PdfArchiveManager
from app.quota_client import (
    AVAILABLE_MODELS,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_GEMINI_MODEL,
    QuotaClient,
    is_within_time_window,
    offline_fallback_status,
)
from app.vault import (
    DiffConflictError,
    VaultManager,
    discover_cheat_sheets,
    discover_vault_subjects,
    resolve_active_subjects,
)

try:
    from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
    from fastapi.templating import Jinja2Templates
    from pydantic import BaseModel
except ImportError:
    FastAPI = None  # type: ignore[assignment]
    BaseModel = object  # type: ignore[assignment,misc]

QUOTA_SETTING_FIELDS = (
    "agy_night_window",
    "agy_pool_mode",
    "agy_gemini_model",
    "agy_gemini_day_protect_5h",
    "agy_gemini_day_5h_reserve_pct",
    "agy_gemini_night_drain_enabled",
    "agy_gemini_weekly_pct_per_day",
    "agy_gemini_weekly_anchor_time",
    "agy_claude_model",
    "agy_claude_day_protect_5h",
    "agy_claude_day_5h_reserve_pct",
    "agy_claude_night_drain_enabled",
    "agy_claude_weekly_pct_per_day",
    "agy_claude_weekly_anchor_time",
)


def _bool_setting_str(val: bool | str) -> str:
    if isinstance(val, bool):
        return "1" if val else "0"
    return "1" if str(val).strip().lower() in {"1", "true", "yes", "on"} else "0"


def extract_katex_macros(vault_dir: Path) -> dict[str, str]:
    """Parse \\def\\name{...} macros from LaTeX Makra.md for browser KaTeX rendering."""
    macros: dict[str, str] = {}
    macros_file = vault_dir / "LaTeX Makra.md"
    if not macros_file.is_file():
        return macros
    text = macros_file.read_text(encoding="utf-8")
    for line in text.splitlines():
        m = re.match(r"^\s*\\def(\\[A-Za-z]+)(?:#1)?\{(.+)\}\s*$", line)
        if m:
            macros[m.group(1)] = m.group(2)
    return macros


# ----------------------------------------------------------------------
# Module-scope Pydantic request models
# ----------------------------------------------------------------------
class ReworkBody(BaseModel):
    feedback: str
    provider: str | None = None


class ManualEditBody(BaseModel):
    content: str


class BatchApproveBody(BaseModel):
    diff_ids: list[int]


class SettingsBody(BaseModel):
    agy_night_window: str | None = None
    agy_pool_mode: str | None = None
    agy_gemini_model: str | None = None
    agy_gemini_day_protect_5h: bool | str | None = None
    agy_gemini_day_5h_reserve_pct: int | str | None = None
    agy_gemini_night_drain_enabled: bool | str | None = None
    agy_gemini_weekly_pct_per_day: float | str | None = None
    agy_gemini_weekly_anchor_time: str | None = None
    agy_claude_model: str | None = None
    agy_claude_day_protect_5h: bool | str | None = None
    agy_claude_day_5h_reserve_pct: int | str | None = None
    agy_claude_night_drain_enabled: bool | str | None = None
    agy_claude_weekly_pct_per_day: float | str | None = None
    agy_claude_weekly_anchor_time: str | None = None
    auto_idle_enabled: bool | str | None = None
    active_subjects: str | list[str] | None = None
    pdf_sync_subjects: str | list[str] | None = None
    default_provider: str | None = None
    gemini_model: str | None = None
    claude_model: str | None = None


class PdfSyncBody(BaseModel):
    subject: str | None = None
    enabled: bool | None = None
    subjects: list[str] | None = None


class PdfMoveBody(BaseModel):
    src_subject: str
    filename: str
    dst_subject: str


class CalcScriptPayload(BaseModel):
    path: str
    content: str


class DistillBody(BaseModel):
    subject: str
    title: str
    target_path: str = ""
    content: str
    auditor_notes: str = ""
    calc_scripts: list[CalcScriptPayload] = []
    force_diff: bool = False


class NoteAuditTriggerBody(BaseModel):
    schedule_mode: str = "immediate"


@dataclass
class StudyHubContext:
    vault_dir: Path
    data_dir: Path
    work_dir: Path
    db: StudyDatabase
    vault: VaultManager
    pdf_archive: PdfArchiveManager
    quota_client: QuotaClient
    evolver_internal_url: str = ""
    evolver_public_url: str = ""
    status_fetcher: Callable[[], dict[str, Any]] | None = None


def create_context(
    *,
    vault_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
    quota_url: str | None = None,
    evolver_internal_url: str | None = None,
    evolver_public_url: str | None = None,
    status_fetcher: Callable[[], dict[str, Any]] | None = None,
) -> StudyHubContext:
    v_dir = Path(vault_dir or os.environ.get("STUDY_VAULT_DIR", "/vault"))
    d_dir = Path(data_dir or os.environ.get("STUDY_HUB_DATA_DIR", "/data"))
    w_dir = Path(work_dir or os.environ.get("STUDY_HUB_WORK_DIR", "/work"))
    d_dir.mkdir(parents=True, exist_ok=True)
    w_dir.mkdir(parents=True, exist_ok=True)

    db = StudyDatabase(
        d_dir / "study_hub.db",
        default_provider=os.environ.get("DEFAULT_PROVIDER", "agy"),
        default_drain_window=os.environ.get("AGY_DRAIN_WINDOW", "22:00-07:00"),
    )
    vault = VaultManager(v_dir, w_dir, db)
    pdf_archive = PdfArchiveManager(v_dir, d_dir, w_dir, db)
    q_client = QuotaClient(base_url=quota_url, consumer="study-web")
    ev_int = (
        evolver_internal_url
        if evolver_internal_url is not None
        else os.environ.get("EVOLVER_INTERNAL_URL", "http://evolver-web:3050")
    ).strip().rstrip("/")
    ev_pub = (
        evolver_public_url
        if evolver_public_url is not None
        else os.environ.get("EVOLVER_PUBLIC_URL", "")
    ).strip().rstrip("/")

    return StudyHubContext(
        vault_dir=v_dir,
        data_dir=d_dir,
        work_dir=w_dir,
        db=db,
        vault=vault,
        pdf_archive=pdf_archive,
        quota_client=q_client,
        evolver_internal_url=ev_int,
        evolver_public_url=ev_pub,
        status_fetcher=status_fetcher,
    )


def create_app(ctx: StudyHubContext | None = None) -> Any:
    if FastAPI is None:
        raise RuntimeError("FastAPI is not installed in this Python environment.")

    hub = ctx or create_context()
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    app = FastAPI(title="Study Hub Web", version="2.0.0")
    app.state.hub = hub

    def _get_quota_bundle() -> dict[str, Any]:
        settings = hub.db.get_all_settings()
        if hub.status_fetcher is not None:
            return hub.status_fetcher()
        if hub.quota_client.enabled:
            try:
                bundle = hub.quota_client.get_status()
                merged = {**settings, **(bundle.get("settings") or {})}
                bundle["settings"] = merged
                return bundle
            except Exception:
                pass
        return offline_fallback_status(settings)

    def _get_evolver_summary() -> dict[str, Any]:
        if not hub.evolver_internal_url:
            return {"pending": 0, "reworking": 0, "reachable": False}
        try:
            with httpx.Client(timeout=1.2) as client:
                resp = client.get(f"{hub.evolver_internal_url}/api/proposals/summary")
                if resp.status_code == 200:
                    data = resp.json()
                    data["reachable"] = True
                    return data
        except Exception:
            pass
        return {"pending": 0, "reworking": 0, "reachable": False}

    def _annotate_diff(diff: dict[str, Any], *, include_current_content: bool = False) -> dict[str, Any]:
        if hub.vault_dir.is_dir():
            info = hub.vault.describe_diff_conflict(diff, include_current_content=include_current_content)
        else:
            info = {"has_conflict": False, "conflict_code": "", "conflict_reason": ""}
            if include_current_content:
                info["current_content"] = None
        return {**diff, **info}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        bundle = _get_quota_bundle()
        agy_info = bundle.get("agy") or {}
        settings = bundle.get("settings") or hub.db.get_all_settings()
        quota_sched = bundle.get("schedule") or {}
        active_lease = bundle.get("active_lease")
        evolver_summary = _get_evolver_summary()

        try:
            anki_subjects = summarize_anki_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        except Exception:
            anki_subjects = {}
        calc_scripts = hub.vault.list_calc_scripts() if hub.vault_dir.is_dir() else []
        cheat_sheets = discover_cheat_sheets(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        cheat_sheets_lower = {k.lower(): v for k, v in cheat_sheets.items()}

        vault_subjects = discover_vault_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), vault_subjects)
        pdf_archive_data = hub.pdf_archive.list_archive()
        subj_map: dict[str, str] = {}
        for subj in vault_subjects:
            subj_map.setdefault(subj.lower(), subj)
        for item in pdf_archive_data.get("subjects", []):
            subj = str(item.get("subject") or "").strip()
            if subj:
                subj_map.setdefault(subj.lower(), subj)
        subject_suggestions = sorted(subj_map.values(), key=lambda s: s.lower())
        audit_progress = (
            hub.vault.summarize_note_audit_progress(active_subjects)
            if hub.vault_dir.is_dir()
            else {"total_targets": 0, "audited_targets": 0, "untouched_targets": 0, "per_subject": {}}
        )
        diffs = [_annotate_diff(d, include_current_content=True) for d in hub.db.list_diffs(status=None, limit=50)]
        evolver_url = hub.evolver_public_url or f"http://{request.url.hostname or '127.0.0.1'}:3050"

        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "agy": agy_info,
                "settings": settings,
                "available_models": bundle.get("available_models") or AVAILABLE_MODELS,
                "quota": quota_sched,
                "active_lease": active_lease,
                "in_drain_window": bool(quota_sched.get("can_drain")),
                "jobs": hub.db.list_jobs(limit=50),
                "active_jobs_count": len(hub.db.list_active_jobs()),
                "diffs": diffs,
                "approvable_count": sum(
                    1 for d in diffs if d["status"] in {"pending", "reworking"} and not d["has_conflict"]
                ),
                "conflict_count": sum(
                    1 for d in diffs if d["status"] in {"pending", "reworking"} and d["has_conflict"]
                ),
                "pending_count": len(hub.db.list_diffs(status="pending")),
                "evolver_pending_count": int(evolver_summary.get("pending", 0))
                + int(evolver_summary.get("reworking", 0)),
                "evolver_reachable": bool(evolver_summary.get("reachable")),
                "evolver_url": evolver_url,
                "vault_subjects": vault_subjects,
                "subject_suggestions": subject_suggestions,
                "pdf_archive": pdf_archive_data,
                "active_subjects": active_subjects,
                "active_subjects_lower": {s.lower() for s in active_subjects},
                "audit_progress": audit_progress,
                "anki_subjects": anki_subjects,
                "cheat_sheets": cheat_sheets,
                "cheat_sheets_lower": cheat_sheets_lower,
                "calc_scripts": calc_scripts,
                "katex_macros": extract_katex_macros(hub.vault_dir),
                "notes_count": hub.vault.count_notes() if hub.vault_dir.is_dir() else 0,
            },
        )

    @app.get("/api/health")
    def health():
        bundle = _get_quota_bundle()
        settings = bundle.get("settings") or hub.db.get_all_settings()
        agy_info = bundle.get("agy") or {}
        quota_sched = bundle.get("schedule") or {}
        vault_ok = hub.vault_dir.is_dir()
        night_window = settings.get("agy_night_window", "22:00-07:00")
        in_night = is_within_time_window(night_window)
        return {
            "status": "ok",
            "service": "study-web",
            "vault_exists": vault_ok,
            "vault_notes": hub.vault.count_notes() if vault_ok else 0,
            "pending_diffs": len(hub.db.list_diffs(status="pending")),
            "queued_jobs": len(hub.db.list_queued_jobs()),
            "agy_installed": bool(agy_info.get("installed")),
            "agy_has_auth_state": bool(agy_info.get("has_auth_state")),
            "agy_usage": bundle.get("usage") or agy_info.get("usage", {}),
            "agy_pool_mode": settings.get("agy_pool_mode", "auto"),
            "agy_gemini_model": settings.get("agy_gemini_model", DEFAULT_GEMINI_MODEL),
            "agy_claude_model": settings.get("agy_claude_model", DEFAULT_CLAUDE_MODEL),
            "agy_night_window": night_window,
            "in_night_window": in_night,
            "in_drain_window": in_night,
            "can_drain_now": bool(quota_sched.get("can_drain")),
            "quota_schedule": quota_sched,
            "active_lease": bundle.get("active_lease"),
        }

    @app.get("/api/quota/status")
    def quota_status():
        bundle = _get_quota_bundle()
        settings = bundle.get("settings") or hub.db.get_all_settings()
        vault_subjects = discover_vault_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), vault_subjects)
        progress = hub.vault.summarize_note_audit_progress(active_subjects) if hub.vault_dir.is_dir() else {}
        return {
            "schedule": bundle.get("schedule") or {},
            "active_lease": bundle.get("active_lease"),
            "settings": settings,
            "vault_subjects": vault_subjects,
            "active_subjects": active_subjects,
            "audit_progress": progress,
        }

    @app.get("/api/subjects")
    def list_subjects():
        settings = hub.db.get_all_settings()
        vault_subjects = discover_vault_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), vault_subjects)
        progress = hub.vault.summarize_note_audit_progress(active_subjects) if hub.vault_dir.is_dir() else {}
        return {
            "subjects": vault_subjects,
            "active_subjects": active_subjects,
            "audit_progress": progress,
        }

    @app.post("/api/jobs")
    async def create_job(
        subject: str = Form(...),
        title: str = Form(...),
        prompt: str = Form(""),
        job_type: str = Form("ingest_pdf"),
        provider: str = Form("agy"),
        schedule_mode: str = Form("immediate"),
        allow_api_fallback: bool = Form(False),
        target_path: str = Form(""),
        files: list[UploadFile] | None = File(None),
        file: UploadFile | None = File(None),
    ):
        try:
            canon_subject = hub.pdf_archive.canonicalize_subject(subject)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        incoming_files = [*(files or []), *([file] if file is not None else [])]
        attachment_paths: list[str] = []
        uploads_dir = hub.work_dir / "uploads"
        for up in incoming_files:
            if up is None or not up.filename:
                continue
            raw_bytes = await up.read()
            if Path(up.filename).suffix.lower() == ".pdf":
                try:
                    meta = hub.pdf_archive.store_pdf_bytes(
                        subject=canon_subject,
                        filename=up.filename,
                        content=raw_bytes,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                attachment_paths.append(meta["archive_path"])
            else:
                safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(up.filename).name) or "upload.bin"
                uploads_dir.mkdir(parents=True, exist_ok=True)
                dst = uploads_dir / f"{uuid.uuid4().hex[:10]}_{safe_name}"
                dst.write_bytes(raw_bytes)
                attachment_paths.append(str(dst))

        if not prompt.strip() and not attachment_paths:
            raise HTTPException(
                status_code=400,
                detail="Provide either prompt instructions or at least one uploaded file.",
            )

        if prompt.strip():
            effective_prompt = prompt.strip()
        elif len(attachment_paths) == 1:
            effective_prompt = f"Process uploaded file: {Path(attachment_paths[0]).name}"
        else:
            effective_prompt = f"Process {len(attachment_paths)} uploaded files: " + ", ".join(
                Path(p).name for p in attachment_paths
            )

        job = hub.db.create_job(
            job_type=job_type,
            subject=canon_subject,
            title=title,
            prompt=effective_prompt,
            provider=provider,
            schedule_mode=schedule_mode,
            allow_api_fallback=allow_api_fallback,
            attachment_paths=attachment_paths,
            target_path=target_path.strip(),
        )
        return JSONResponse(job, status_code=201)

    @app.get("/api/jobs")
    def list_jobs(limit: int = 50):
        return {"jobs": hub.db.list_jobs(limit=limit)}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: int):
        job = hub.db.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.post("/api/jobs/{job_id}/retry")
    def retry_job(job_id: int):
        job = hub.db.retry_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: int):
        existing = hub.db.get_job(job_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Job not found")
        if not hub.db.cancel_job(job_id):
            current = hub.db.get_job(job_id) or existing
            raise HTTPException(
                status_code=409,
                detail=f"Job #{job_id} cannot be cancelled in status '{current['status']}'.",
            )
        return hub.db.get_job(job_id)

    @app.post("/api/queue/trigger-drain")
    def trigger_drain():
        promoted = hub.db.promote_drain_jobs()
        hub.db.set_setting("drain_trigger_requested", "1")
        if hub.quota_client.enabled:
            try:
                hub.quota_client.update_settings({"drain_trigger_requested": True})
            except Exception:
                pass
        return {"promoted": promoted, "status": "triggered"}

    @app.post("/api/review/trigger")
    def trigger_note_review(body: NoteAuditTriggerBody | None = None):
        mode = (body.schedule_mode if body else "immediate").strip() or "immediate"
        if mode not in {"immediate", "drain"}:
            raise HTTPException(status_code=400, detail="schedule_mode must be 'immediate' or 'drain'")
        job = hub.vault.create_note_audit_job(schedule_mode=mode, allow_stale_recheck=True)
        if job is None:
            raise HTTPException(status_code=400, detail="No eligible notes found for currently active subjects.")
        return JSONResponse(job, status_code=201)

    # ------------------------------------------------------------------
    # Note Diff Review Endpoints
    # ------------------------------------------------------------------
    @app.get("/api/diffs")
    def list_diffs(status: str | None = None, limit: int = 50):
        return {"diffs": [_annotate_diff(d) for d in hub.db.list_diffs(status=status, limit=limit)]}

    @app.post("/api/diffs/approve-batch")
    def approve_diffs_batch(body: BatchApproveBody):
        try:
            return hub.vault.approve_diffs_batch(body.diff_ids)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DiffConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/diffs/{diff_id}")
    def get_diff(diff_id: int):
        diff = hub.db.get_diff(diff_id)
        if not diff:
            raise HTTPException(status_code=404, detail="Diff not found")
        return _annotate_diff(diff)

    @app.post("/api/diffs/{diff_id}/approve")
    def approve_diff(diff_id: int):
        try:
            return hub.vault.approve_diff(diff_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DiffConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/diffs/{diff_id}/rework")
    def rework_diff(diff_id: int, body: ReworkBody):
        try:
            return hub.vault.rework_diff(diff_id, body.feedback, provider=body.provider)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/diffs/{diff_id}/manual-edit")
    def manual_edit_diff(diff_id: int, body: ManualEditBody):
        try:
            return hub.vault.manual_edit_diff(diff_id, body.content)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/diffs/{diff_id}/reject")
    def reject_diff(diff_id: int):
        try:
            return hub.vault.reject_diff(diff_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/distill")
    def distill(body: DistillBody):
        try:
            return hub.vault.apply_distill_submission(
                subject=body.subject,
                title=body.title,
                target_path=body.target_path,
                content=body.content,
                auditor_notes=body.auditor_notes,
                calc_scripts=[{"path": c.path, "content": c.content} for c in body.calc_scripts],
                force_diff=body.force_diff,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Canonical PDF Archive Endpoints
    # ------------------------------------------------------------------
    @app.get("/api/pdfs")
    def list_pdfs():
        return hub.pdf_archive.list_archive()

    @app.post("/api/pdfs/sync")
    def sync_pdfs(body: PdfSyncBody):
        try:
            if body.subjects is not None:
                res = hub.pdf_archive.set_pdf_sync_subjects(body.subjects)
            elif body.subject is not None:
                if body.enabled is None:
                    raise HTTPException(status_code=400, detail="'enabled' is required when 'subject' is provided.")
                canon = hub.pdf_archive.canonicalize_subject(body.subject)
                current = hub.pdf_archive.get_pdf_sync_subjects()
                if body.enabled:
                    if all(s.lower() != canon.lower() for s in current):
                        updated = [*current, canon]
                    else:
                        updated = current
                else:
                    updated = [s for s in current if s.lower() != canon.lower()]
                res = hub.pdf_archive.set_pdf_sync_subjects(updated)
            else:
                raise HTTPException(status_code=400, detail="Provide either 'subjects' or both 'subject' and 'enabled'.")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {**res, "archive": hub.pdf_archive.list_archive()}

    @app.post("/api/pdfs/reconcile")
    def reconcile_pdfs():
        sync = hub.pdf_archive.sync_vault_projections()
        return {"sync": sync, "archive": hub.pdf_archive.list_archive()}

    @app.post("/api/pdfs/move")
    def move_pdf(body: PdfMoveBody):
        try:
            moved = hub.pdf_archive.move_pdf(body.src_subject, body.filename, body.dst_subject)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {**moved, "archive": hub.pdf_archive.list_archive()}

    @app.get("/api/pdfs/{subject}/{filename}")
    def get_pdf(subject: str, filename: str, download: bool = False):
        try:
            path = hub.pdf_archive.get_pdf_path(subject, filename)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        disp_type = "attachment" if download else "inline"
        ascii_name = path.name.encode("ascii", "ignore").decode("ascii").replace('"', "_") or "document.pdf"
        utf8_name = quote(path.name, safe="")
        headers = {
            "Content-Disposition": f'{disp_type}; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'
        }
        return FileResponse(path=str(path), media_type="application/pdf", headers=headers)

    @app.delete("/api/pdfs/{subject}/{filename}")
    def delete_pdf(subject: str, filename: str):
        try:
            deleted = hub.pdf_archive.delete_pdf(subject, filename)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {**deleted, "archive": hub.pdf_archive.list_archive()}

    @app.get("/api/anki/subjects")
    def anki_subjects():
        try:
            cheat_sheets = discover_cheat_sheets(hub.vault_dir) if hub.vault_dir.is_dir() else {}
            return {
                "subjects": summarize_anki_subjects(hub.vault_dir),
                "cheat_sheets": {k: v["path"] for k, v in cheat_sheets.items()},
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/anki/export/{subject}")
    def anki_export(subject: str):
        try:
            out_path, count = export_subject_apkg(hub.vault_dir, subject, hub.work_dir / "exports")
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(
            path=str(out_path),
            filename=out_path.name,
            media_type="application/octet-stream",
            headers={"X-Anki-Card-Count": str(count)},
        )

    @app.get("/api/calc")
    def list_calc():
        return {"scripts": hub.vault.list_calc_scripts()}

    @app.post("/api/calc/verify")
    def verify_calc():
        ok, output = hub.vault.run_validator(root=hub.vault_dir, verify_calc=True)
        return {"ok": ok, "output": output}

    @app.get("/api/settings")
    def get_settings():
        bundle = _get_quota_bundle()
        return {
            "settings": bundle.get("settings") or hub.db.get_all_settings(),
            "available_models": bundle.get("available_models") or AVAILABLE_MODELS,
            "agy": bundle.get("agy") or {},
            "schedule": bundle.get("schedule") or {},
            "active_lease": bundle.get("active_lease"),
        }

    @app.post("/api/settings")
    def update_settings(body: SettingsBody):
        updates: dict[str, str] = {}

        for field_name in (
            "agy_night_window",
            "agy_pool_mode",
            "agy_gemini_model",
            "agy_gemini_day_5h_reserve_pct",
            "agy_gemini_weekly_pct_per_day",
            "agy_gemini_weekly_anchor_time",
            "agy_claude_model",
            "agy_claude_day_5h_reserve_pct",
            "agy_claude_weekly_pct_per_day",
            "agy_claude_weekly_anchor_time",
            "default_provider",
            "gemini_model",
            "claude_model",
        ):
            val = getattr(body, field_name)
            if val is not None:
                updates[field_name] = str(val).strip()

        for bool_field in (
            "agy_gemini_day_protect_5h",
            "agy_gemini_night_drain_enabled",
            "agy_claude_day_protect_5h",
            "agy_claude_night_drain_enabled",
            "auto_idle_enabled",
        ):
            val = getattr(body, bool_field)
            if val is not None:
                updates[bool_field] = _bool_setting_str(val)

        if body.active_subjects is not None:
            if isinstance(body.active_subjects, list):
                cleaned = [str(s).strip() for s in body.active_subjects if str(s).strip()]
                updates["active_subjects"] = ",".join(cleaned) if cleaned else "none"
            else:
                updates["active_subjects"] = body.active_subjects.strip() or "none"

        hub.db.set_settings_bulk(updates)
        if body.pdf_sync_subjects is not None:
            try:
                hub.pdf_archive.set_pdf_sync_subjects(body.pdf_sync_subjects)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        quota_updates = {k: v for k, v in updates.items() if k in QUOTA_SETTING_FIELDS}
        if quota_updates and hub.quota_client.enabled:
            try:
                hub.quota_client.update_settings(quota_updates)
            except Exception:
                pass
        return {"settings": hub.db.get_all_settings()}

    return app


app = create_app() if (FastAPI is not None and os.environ.get("STUDY_HUB_SKIP_AUTOCREATE") != "1") else None
