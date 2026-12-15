"""Lightweight FastAPI Web UI and REST API for `study-web` (zero agy CLI, zero SSH, zero docker.sock)."""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from app.anki import export_subject_apkg, summarize_anki_subjects
from app.db import StudyDatabase
from app.quota_client import QuotaClient, is_within_time_window, offline_fallback_status
from app.vault import (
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

_WINDOW_PARSE_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")

QUOTA_SETTING_FIELDS = (
    "agy_active_window",
    "agy_drain_window",
    "agy_daytime_5h_reserve_pct",
    "agy_5h_reset_anchor",
    "agy_5h_anchor_idle_action",
    "agy_pre_reset_5h_minutes",
    "agy_pre_reset_5h_floor_pct",
    "agy_weekly_daily_reserve_pct",
    "agy_weekly_extra_buffer_days",
    "agy_weekly_burn_per_5h_pct",
    "agy_pre_reset_weekly_minutes",
    "agy_conserve_claude",
    "agy_model",
)


def _invert_window(win: str) -> str | None:
    m = _WINDOW_PARSE_RE.match(win or "")
    if not m:
        return None
    return f"{int(m.group(3)) % 24:02d}:{int(m.group(4)) % 60:02d}-{int(m.group(1)) % 24:02d}:{int(m.group(2)) % 60:02d}"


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
    agy_drain_window: str | None = None
    agy_active_window: str | None = None
    agy_daytime_5h_reserve_pct: int | str | None = None
    agy_5h_reset_anchor: str | None = None
    agy_5h_anchor_idle_action: str | None = None
    agy_pre_reset_5h_minutes: int | str | None = None
    agy_pre_reset_5h_floor_pct: int | str | None = None
    agy_weekly_daily_reserve_pct: float | str | None = None
    agy_weekly_extra_buffer_days: float | str | None = None
    agy_weekly_burn_per_5h_pct: float | str | None = None
    agy_pre_reset_weekly_minutes: int | str | None = None
    agy_conserve_claude: bool | str | None = None
    auto_idle_enabled: bool | str | None = None
    active_subjects: str | list[str] | None = None
    default_provider: str | None = None
    agy_model: str | None = None
    gemini_model: str | None = None
    claude_model: str | None = None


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
        default_drain_window=os.environ.get("AGY_DRAIN_WINDOW", "22:00-08:00"),
    )
    vault = VaultManager(v_dir, w_dir, db)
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

    def _create_note_audit_job(schedule_mode: str) -> dict[str, Any] | None:
        settings = hub.db.get_all_settings()
        avail_subjects = discover_vault_subjects(hub.vault_dir)
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), avail_subjects)
        target = hub.vault.select_untouched_note_target(active_subjects, allow_stale_recheck=True)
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
        return hub.db.create_job(
            job_type="auto_note_audit",
            subject=target["subject"],
            title=f"Kontrola poznamky: {Path(rel_file).stem}{sec_label}",
            prompt=prompt,
            provider="agy",
            schedule_mode=schedule_mode,
            target_path=target_spec,
        )

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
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
        audit_progress = (
            hub.vault.summarize_note_audit_progress(active_subjects)
            if hub.vault_dir.is_dir()
            else {"total_targets": 0, "audited_targets": 0, "untouched_targets": 0, "per_subject": {}}
        )
        diffs = hub.db.list_diffs(status=None, limit=50)
        evolver_url = hub.evolver_public_url or f"http://{request.url.hostname or '127.0.0.1'}:3050"

        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "agy": agy_info,
                "settings": settings,
                "quota": quota_sched,
                "active_lease": active_lease,
                "in_drain_window": bool(quota_sched.get("can_drain")),
                "jobs": hub.db.list_jobs(limit=50),
                "diffs": diffs,
                "approvable_count": sum(1 for d in diffs if d["status"] in {"pending", "reworking"}),
                "pending_count": len(hub.db.list_diffs(status="pending")),
                "evolver_pending_count": int(evolver_summary.get("pending", 0))
                + int(evolver_summary.get("reworking", 0)),
                "evolver_reachable": bool(evolver_summary.get("reachable")),
                "evolver_url": evolver_url,
                "vault_subjects": vault_subjects,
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
    async def health():
        bundle = _get_quota_bundle()
        settings = bundle.get("settings") or hub.db.get_all_settings()
        agy_info = bundle.get("agy") or {}
        quota_sched = bundle.get("schedule") or {}
        vault_ok = hub.vault_dir.is_dir()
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
            "agy_model": settings.get("agy_model", "auto"),
            "agy_active_window": settings.get("agy_active_window", "08:00-22:00"),
            "agy_drain_window": settings.get("agy_drain_window", "22:00-08:00"),
            "in_drain_window": is_within_time_window(settings.get("agy_drain_window", "22:00-08:00")),
            "can_drain_now": bool(quota_sched.get("can_drain")),
            "quota_schedule": quota_sched,
            "active_lease": bundle.get("active_lease"),
        }

    @app.get("/api/quota/status")
    async def quota_status():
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
    async def list_subjects():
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
        incoming_files = [*(files or []), *([file] if file is not None else [])]
        attachment_paths: list[str] = []
        uploads_dir = hub.work_dir / "uploads"
        for up in incoming_files:
            if up is None or not up.filename:
                continue
            safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(up.filename).name) or "upload.bin"
            uploads_dir.mkdir(parents=True, exist_ok=True)
            dst = uploads_dir / f"{uuid.uuid4().hex[:10]}_{safe_name}"
            dst.write_bytes(await up.read())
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
            subject=subject,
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
    async def list_jobs(limit: int = 50):
        return {"jobs": hub.db.list_jobs(limit=limit)}

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: int):
        job = hub.db.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.post("/api/jobs/{job_id}/retry")
    async def retry_job(job_id: int):
        job = hub.db.retry_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.post("/api/queue/trigger-drain")
    async def trigger_drain():
        promoted = hub.db.promote_drain_jobs()
        hub.db.set_setting("drain_trigger_requested", "1")
        if hub.quota_client.enabled:
            try:
                hub.quota_client.update_settings({"drain_trigger_requested": True})
            except Exception:
                pass
        return {"promoted": promoted, "status": "triggered"}

    @app.post("/api/review/trigger")
    async def trigger_note_review(body: NoteAuditTriggerBody | None = None):
        mode = (body.schedule_mode if body else "immediate").strip() or "immediate"
        if mode not in {"immediate", "drain"}:
            raise HTTPException(status_code=400, detail="schedule_mode must be 'immediate' or 'drain'")
        job = _create_note_audit_job(schedule_mode=mode)
        if job is None:
            raise HTTPException(status_code=400, detail="No eligible notes found for currently active subjects.")
        return JSONResponse(job, status_code=201)

    # ------------------------------------------------------------------
    # Note Diff Review Endpoints
    # ------------------------------------------------------------------
    @app.get("/api/diffs")
    async def list_diffs(status: str | None = None, limit: int = 50):
        return {"diffs": hub.db.list_diffs(status=status, limit=limit)}

    @app.post("/api/diffs/approve-batch")
    async def approve_diffs_batch(body: BatchApproveBody):
        try:
            return hub.vault.approve_diffs_batch(body.diff_ids)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/diffs/{diff_id}")
    async def get_diff(diff_id: int):
        diff = hub.db.get_diff(diff_id)
        if not diff:
            raise HTTPException(status_code=404, detail="Diff not found")
        return diff

    @app.post("/api/diffs/{diff_id}/approve")
    async def approve_diff(diff_id: int):
        try:
            return hub.vault.approve_diff(diff_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/diffs/{diff_id}/rework")
    async def rework_diff(diff_id: int, body: ReworkBody):
        try:
            return hub.vault.rework_diff(diff_id, body.feedback, provider=body.provider)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/diffs/{diff_id}/manual-edit")
    async def manual_edit_diff(diff_id: int, body: ManualEditBody):
        try:
            return hub.vault.manual_edit_diff(diff_id, body.content)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/diffs/{diff_id}/reject")
    async def reject_diff(diff_id: int):
        try:
            return hub.vault.reject_diff(diff_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/distill")
    async def distill(body: DistillBody):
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

    @app.get("/api/anki/subjects")
    async def anki_subjects():
        try:
            cheat_sheets = discover_cheat_sheets(hub.vault_dir) if hub.vault_dir.is_dir() else {}
            return {
                "subjects": summarize_anki_subjects(hub.vault_dir),
                "cheat_sheets": {k: v["path"] for k, v in cheat_sheets.items()},
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/anki/export/{subject}")
    async def anki_export(subject: str):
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
    async def list_calc():
        return {"scripts": hub.vault.list_calc_scripts()}

    @app.post("/api/calc/verify")
    async def verify_calc():
        ok, output = hub.vault.run_validator(root=hub.vault_dir, verify_calc=True)
        return {"ok": ok, "output": output}

    @app.get("/api/settings")
    async def get_settings():
        bundle = _get_quota_bundle()
        return {
            "settings": bundle.get("settings") or hub.db.get_all_settings(),
            "agy": bundle.get("agy") or {},
            "schedule": bundle.get("schedule") or {},
            "active_lease": bundle.get("active_lease"),
        }

    @app.post("/api/settings")
    async def update_settings(body: SettingsBody):
        updates: dict[str, str] = {}

        if body.agy_active_window is not None:
            aw = body.agy_active_window.strip()
            updates["agy_active_window"] = aw
            inv = _invert_window(aw)
            if inv and body.agy_drain_window is None:
                updates["agy_drain_window"] = inv

        if body.agy_drain_window is not None:
            dw = body.agy_drain_window.strip()
            updates["agy_drain_window"] = dw
            inv = _invert_window(dw)
            if inv and body.agy_active_window is None:
                updates["agy_active_window"] = inv

        for field_name in (
            "agy_daytime_5h_reserve_pct",
            "agy_5h_reset_anchor",
            "agy_5h_anchor_idle_action",
            "agy_pre_reset_5h_minutes",
            "agy_pre_reset_5h_floor_pct",
            "agy_weekly_daily_reserve_pct",
            "agy_weekly_extra_buffer_days",
            "agy_weekly_burn_per_5h_pct",
            "agy_pre_reset_weekly_minutes",
            "default_provider",
            "agy_model",
            "gemini_model",
            "claude_model",
        ):
            val = getattr(body, field_name)
            if val is not None:
                updates[field_name] = str(val).strip()

        for bool_field in ("agy_conserve_claude", "auto_idle_enabled"):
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
        quota_updates = {k: v for k, v in updates.items() if k in QUOTA_SETTING_FIELDS}
        if quota_updates and hub.quota_client.enabled:
            try:
                hub.quota_client.update_settings(quota_updates)
            except Exception:
                pass
        return {"settings": hub.db.get_all_settings()}

    return app


app = create_app() if (FastAPI is not None and os.environ.get("STUDY_HUB_SKIP_AUTOCREATE") != "1") else None
