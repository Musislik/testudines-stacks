"""FastAPI web application and REST API for Study Hub."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.anki import export_subject_apkg, summarize_anki_subjects
from app.db import StudyDatabase
from app.providers import check_agy_status
from app.quota import evaluate_agy_schedule
from app.sandbox import SandboxManager
from app.supervisor import resolve_boot_target
from app.vault import (
    VaultManager,
    discover_cheat_sheets,
    discover_vault_subjects,
    resolve_active_subjects,
)
from app.worker import StudyWorker, is_within_drain_window

try:
    from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
    from fastapi.templating import Jinja2Templates
    from pydantic import BaseModel
except ImportError:
    FastAPI = None  # type: ignore[assignment]
    BaseModel = object  # type: ignore[assignment,misc]

_WINDOW_PARSE_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def _invert_window(win: str) -> str | None:
    m = _WINDOW_PARSE_RE.match(win or "")
    if not m:
        return None
    return f"{int(m.group(3)) % 24:02d}:{int(m.group(4)) % 60:02d}-{int(m.group(1)) % 24:02d}:{int(m.group(2)) % 60:02d}"


# ----------------------------------------------------------------------
# Module-scope Pydantic request models (Pitfall #19: never inside create_app)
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
    sandbox_enabled: bool | str | None = None
    sandbox_window: str | None = None
    sandbox_cooldown_hours: float | str | None = None
    sandbox_max_pending: int | str | None = None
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


class ProposalReworkBody(BaseModel):
    feedback: str
    provider: str | None = None


class ProposalEditedFilePayload(BaseModel):
    repo: str
    path: str
    proposed_content: str


class ProposalManualEditBody(BaseModel):
    files: list[ProposalEditedFilePayload]
    approve_immediately: bool = True


class ProposalRejectBody(BaseModel):
    feedback: str = ""


class SandboxTriggerBody(BaseModel):
    schedule_mode: str = "drain"
    hint: str = ""


class NoteAuditTriggerBody(BaseModel):
    schedule_mode: str = "immediate"


@dataclass
class StudyHubContext:
    vault_dir: Path
    data_dir: Path
    work_dir: Path
    home_dir: Path
    db: StudyDatabase
    vault: VaultManager
    sandbox: SandboxManager
    worker: StudyWorker


AGY_RUNTIME_SUBDIRS = ("brain", "cache", "conversations", "crashes", "log")


def ensure_agy_nosync_links(home_dir: Path, work_dir: Path) -> list[str]:
    """Ensure heavy agy runtime dirs live on data-nosync (/work/agy-runtime) via symlinks."""
    cli_dir = home_dir / ".gemini" / "antigravity-cli"
    runtime_dir = work_dir / "agy-runtime"
    cli_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)

    linked: list[str] = []
    for name in AGY_RUNTIME_SUBDIRS:
        dst = runtime_dir / name
        dst.mkdir(parents=True, exist_ok=True)
        src = cli_dir / name
        if src.is_symlink():
            if os.readlink(src) == str(dst):
                continue
            src.unlink()
        elif src.is_dir():
            for item in src.iterdir():
                target = dst / item.name
                if target.exists():
                    if target.is_dir() and not target.is_symlink():
                        shutil.copytree(item, target, dirs_exist_ok=True)
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
                else:
                    shutil.move(str(item), str(target))
            shutil.rmtree(src, ignore_errors=True)
        elif src.exists():
            src.unlink()
        src.symlink_to(dst)
        linked.append(name)
    return linked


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


def _bool_setting_str(val: bool | str) -> str:
    if isinstance(val, bool):
        return "1" if val else "0"
    return "1" if str(val).strip().lower() in {"1", "true", "yes", "on"} else "0"


def create_context(
    *,
    vault_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    golden_root: Path | str | None = None,
    hub_repo_dir: Path | str | None = None,
    forgejo_remote: str | None = None,
    ssh_key_path: Path | str | None = None,
    known_hosts_path: Path | str | None = None,
    providers_override: dict[str, Any] | None = None,
    usage_fetcher: Callable[[], dict[str, Any]] | None = None,
) -> StudyHubContext:
    v_dir = Path(vault_dir or os.environ.get("STUDY_VAULT_DIR", "/vault"))
    d_dir = Path(data_dir or os.environ.get("STUDY_HUB_DATA_DIR", "/data"))
    w_dir = Path(work_dir or os.environ.get("STUDY_HUB_WORK_DIR", "/work"))
    h_dir = Path(home_dir or os.environ.get("STUDY_HUB_HOME_DIR") or str(d_dir / "home"))
    g_root = Path(golden_root or os.environ.get("STUDY_HUB_GOLDEN_ROOT") or Path(__file__).resolve().parents[1])

    d_dir.mkdir(parents=True, exist_ok=True)
    w_dir.mkdir(parents=True, exist_ok=True)
    h_dir.mkdir(parents=True, exist_ok=True)
    ensure_agy_nosync_links(h_dir, w_dir)

    default_provider = os.environ.get("DEFAULT_PROVIDER", "agy")
    drain_window = os.environ.get("AGY_DRAIN_WINDOW", "22:00-08:00")

    db = StudyDatabase(
        d_dir / "study_hub.db",
        default_provider=default_provider,
        default_drain_window=drain_window,
    )
    vault = VaultManager(v_dir, w_dir, db)
    sandbox = SandboxManager(
        db=db,
        vault=vault,
        data_dir=d_dir,
        work_dir=w_dir,
        golden_root=g_root,
        hub_repo_dir=hub_repo_dir,
        forgejo_remote=forgejo_remote,
        ssh_key_path=ssh_key_path,
        known_hosts_path=known_hosts_path,
    )
    worker = StudyWorker(
        db=db,
        vault=vault,
        sandbox=sandbox,
        gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        providers_override=providers_override,
        usage_fetcher=usage_fetcher,
    )
    return StudyHubContext(
        vault_dir=v_dir,
        data_dir=d_dir,
        work_dir=w_dir,
        home_dir=h_dir,
        db=db,
        vault=vault,
        sandbox=sandbox,
        worker=worker,
    )


def create_app(ctx: StudyHubContext | None = None) -> Any:
    if FastAPI is None:
        raise RuntimeError("FastAPI is not installed in this Python environment.")

    hub = ctx or create_context()
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    @asynccontextmanager
    async def lifespan(_app: Any):
        await asyncio.to_thread(hub.sandbox.finalize_pending_hub_merges)
        task = asyncio.create_task(hub.worker.run_forever(poll_seconds=10.0))
        try:
            yield
        finally:
            hub.worker.stop()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(title="Study Hub", version="1.1.0", lifespan=lifespan)
    app.state.hub = hub

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        agy_info = check_agy_status(home_dir=hub.home_dir)
        settings = hub.db.get_all_settings()
        quota_decision = evaluate_agy_schedule(agy_info.get("usage", {}), settings)
        try:
            anki_subjects = summarize_anki_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        except Exception:
            anki_subjects = {}
        calc_scripts = hub.vault.list_calc_scripts() if hub.vault_dir.is_dir() else []
        cheat_sheets = discover_cheat_sheets(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        cheat_sheets_lower = {k.lower(): v for k, v in cheat_sheets.items()}

        vault_subjects = discover_vault_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), vault_subjects)
        audit_progress = hub.vault.summarize_note_audit_progress(active_subjects) if hub.vault_dir.is_dir() else {
            "total_targets": 0,
            "audited_targets": 0,
            "untouched_targets": 0,
            "per_subject": {},
        }

        diffs = hub.db.list_diffs(status=None, limit=50)
        proposals = hub.db.list_proposals(status=None, limit=40)
        pending_proposals_count = sum(1 for p in proposals if p["status"] in {"pending", "reworking"})
        _boot_root, active_prop_id, boot_mode = resolve_boot_target(hub.sandbox.golden_root, hub.data_dir)

        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "agy": agy_info,
                "settings": settings,
                "quota": quota_decision.to_dict(),
                "in_drain_window": quota_decision.can_drain,
                "jobs": hub.db.list_jobs(limit=50),
                "diffs": diffs,
                "approvable_count": sum(1 for d in diffs if d["status"] in {"pending", "reworking"}),
                "pending_count": len(hub.db.list_diffs(status="pending")),
                "proposals": proposals,
                "pending_proposals_count": pending_proposals_count,
                "active_overlay_proposal": active_prop_id if boot_mode == "overlay" else None,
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
        settings = hub.db.get_all_settings()
        agy_info = check_agy_status(home_dir=hub.home_dir)
        quota_decision = evaluate_agy_schedule(agy_info.get("usage", {}), settings)
        vault_ok = hub.vault_dir.is_dir()
        _boot_root, active_prop_id, boot_mode = resolve_boot_target(hub.sandbox.golden_root, hub.data_dir)
        return {
            "status": "ok",
            "vault_exists": vault_ok,
            "vault_notes": hub.vault.count_notes() if vault_ok else 0,
            "pending_diffs": len(hub.db.list_diffs(status="pending")),
            "pending_proposals": len(hub.db.list_proposals(status="pending")),
            "active_overlay_proposal": active_prop_id if boot_mode == "overlay" else None,
            "queued_jobs": len(hub.db.list_queued_jobs()),
            "agy_installed": agy_info["installed"],
            "agy_has_auth_state": agy_info["has_auth_state"],
            "agy_usage": agy_info.get("usage", {}),
            "agy_model": settings.get("agy_model", "auto"),
            "agy_active_window": settings.get("agy_active_window", "08:00-22:00"),
            "agy_drain_window": settings.get("agy_drain_window", "22:00-08:00"),
            "in_drain_window": is_within_drain_window(settings.get("agy_drain_window", "22:00-08:00")),
            "can_drain_now": quota_decision.can_drain,
            "quota_schedule": quota_decision.to_dict(),
        }

    @app.get("/api/quota/status")
    async def quota_status():
        settings = hub.db.get_all_settings()
        agy_info = check_agy_status(home_dir=hub.home_dir)
        decision = evaluate_agy_schedule(agy_info.get("usage", {}), settings)
        vault_subjects = discover_vault_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        active_subjects = resolve_active_subjects(settings.get("active_subjects", "*"), vault_subjects)
        progress = hub.vault.summarize_note_audit_progress(active_subjects) if hub.vault_dir.is_dir() else {}
        return {
            "schedule": decision.to_dict(),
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
        hub.worker.wake()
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
        hub.worker.wake()
        return job

    @app.post("/api/queue/trigger-drain")
    async def trigger_drain():
        promoted = hub.db.promote_drain_jobs()
        hub.db.set_setting("drain_trigger_requested", "1")
        hub.worker.wake()
        return {"promoted": promoted, "status": "triggered"}

    @app.post("/api/review/trigger")
    async def trigger_note_review(body: NoteAuditTriggerBody | None = None):
        mode = (body.schedule_mode if body else "immediate").strip() or "immediate"
        if mode not in {"immediate", "drain"}:
            raise HTTPException(status_code=400, detail="schedule_mode must be 'immediate' or 'drain'")
        job = hub.worker.create_note_audit_job(schedule_mode=mode, allow_stale_recheck=True)
        if job is None:
            raise HTTPException(
                status_code=400,
                detail="No eligible notes found for currently active subjects.",
            )
        hub.worker.wake()
        return JSONResponse(job, status_code=201)

    @app.post("/api/sandbox/trigger")
    async def trigger_sandbox(body: SandboxTriggerBody | None = None):
        mode = (body.schedule_mode if body else "drain").strip() or "drain"
        if mode not in {"immediate", "drain"}:
            raise HTTPException(status_code=400, detail="schedule_mode must be 'immediate' or 'drain'")
        hint = (body.hint if body else "").strip()
        job = hub.worker.create_sandbox_improvement_job(schedule_mode=mode, hint=hint)
        hub.worker.wake()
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
            res = hub.vault.rework_diff(diff_id, body.feedback, provider=body.provider)
            hub.worker.wake()
            return res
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

    # ------------------------------------------------------------------
    # Sandboxed System Proposal Endpoints (1-Click Approve / Rework / Edit / Reject / Revert)
    # ------------------------------------------------------------------
    @app.get("/api/proposals")
    async def list_proposals(status: str | None = None, limit: int = 50):
        return {"proposals": hub.db.list_proposals(status=status, limit=limit)}

    @app.get("/api/proposals/{proposal_id}")
    async def get_proposal(proposal_id: int):
        prop = hub.db.get_proposal(proposal_id)
        if not prop:
            raise HTTPException(status_code=404, detail="Proposal not found")
        return prop

    @app.post("/api/proposals/{proposal_id}/approve")
    async def approve_proposal(proposal_id: int):
        try:
            return hub.sandbox.approve_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/rework")
    async def rework_proposal(proposal_id: int, body: ProposalReworkBody):
        try:
            res = hub.sandbox.rework_proposal(proposal_id, body.feedback, provider=body.provider)
            hub.worker.wake()
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/manual-edit")
    async def manual_edit_proposal(proposal_id: int, body: ProposalManualEditBody):
        try:
            files_payload = [
                {"repo": f.repo, "path": f.path, "proposed_content": f.proposed_content}
                for f in body.files
            ]
            return hub.sandbox.manual_edit_proposal(
                proposal_id,
                files_payload,
                approve_immediately=body.approve_immediately,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/reject")
    async def reject_proposal(proposal_id: int, body: ProposalRejectBody | None = None):
        try:
            fb = body.feedback if body else ""
            return hub.sandbox.reject_proposal(proposal_id, feedback=fb)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/revert")
    async def revert_proposal(proposal_id: int):
        try:
            return hub.sandbox.revert_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/push")
    async def push_proposal(proposal_id: int):
        try:
            return hub.sandbox.retry_proposal_push(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/proposals/{proposal_id}/patch")
    async def download_proposal_patch(proposal_id: int):
        prop = hub.db.get_proposal(proposal_id)
        if not prop:
            raise HTTPException(status_code=404, detail="Proposal not found")
        patch_p = str(prop.get("patch_path") or "").strip()
        if patch_p and Path(patch_p).is_file():
            return FileResponse(
                path=patch_p,
                filename=f"study-hub-proposal-{proposal_id}.patch",
                media_type="text/x-diff",
            )
        return PlainTextResponse(
            prop.get("unified_diff", ""),
            headers={"Content-Disposition": f'attachment; filename="proposal-{proposal_id}.patch"'},
        )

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
        settings = hub.db.get_all_settings()
        agy_info = check_agy_status(home_dir=hub.home_dir)
        return {
            "settings": settings,
            "agy": agy_info,
            "schedule": evaluate_agy_schedule(agy_info.get("usage", {}), settings).to_dict(),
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
            "sandbox_window",
            "sandbox_cooldown_hours",
            "sandbox_max_pending",
            "default_provider",
            "agy_model",
            "gemini_model",
            "claude_model",
        ):
            val = getattr(body, field_name)
            if val is not None:
                updates[field_name] = str(val).strip()

        for bool_field in ("agy_conserve_claude", "auto_idle_enabled", "sandbox_enabled"):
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
        hub.worker.wake()
        return {"settings": hub.db.get_all_settings()}

    return app


app = create_app() if FastAPI is not None else None
