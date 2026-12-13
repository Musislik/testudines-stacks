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
from typing import Any

from app.anki import export_subject_apkg, summarize_anki_subjects
from app.db import StudyDatabase
from app.providers import check_agy_status
from app.vault import VaultManager, discover_cheat_sheets
from app.worker import StudyWorker, is_within_drain_window

try:
    from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
    from fastapi.templating import Jinja2Templates
    from pydantic import BaseModel
except ImportError:
    FastAPI = None  # type: ignore[assignment]
    BaseModel = object  # type: ignore[assignment,misc]


class ReworkBody(BaseModel):
    feedback: str
    provider: str | None = None


class ManualEditBody(BaseModel):
    content: str


class BatchApproveBody(BaseModel):
    diff_ids: list[int]


class SettingsBody(BaseModel):
    agy_drain_window: str | None = None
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


@dataclass
class StudyHubContext:
    vault_dir: Path
    data_dir: Path
    work_dir: Path
    home_dir: Path
    db: StudyDatabase
    vault: VaultManager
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


def create_context(
    *,
    vault_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    providers_override: dict[str, Any] | None = None,
) -> StudyHubContext:
    v_dir = Path(vault_dir or os.environ.get("STUDY_VAULT_DIR", "/vault"))
    d_dir = Path(data_dir or os.environ.get("STUDY_HUB_DATA_DIR", "/data"))
    w_dir = Path(work_dir or os.environ.get("STUDY_HUB_WORK_DIR", "/work"))
    h_dir = Path(home_dir or os.environ.get("STUDY_HUB_HOME_DIR") or str(d_dir / "home"))

    d_dir.mkdir(parents=True, exist_ok=True)
    w_dir.mkdir(parents=True, exist_ok=True)
    h_dir.mkdir(parents=True, exist_ok=True)
    ensure_agy_nosync_links(h_dir, w_dir)

    default_provider = os.environ.get("DEFAULT_PROVIDER", "agy")
    drain_window = os.environ.get("AGY_DRAIN_WINDOW", "22:00-07:00")

    db = StudyDatabase(
        d_dir / "study_hub.db",
        default_provider=default_provider,
        default_drain_window=drain_window,
    )
    vault = VaultManager(v_dir, w_dir, db)
    worker = StudyWorker(
        db=db,
        vault=vault,
        gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        providers_override=providers_override,
    )
    return StudyHubContext(
        vault_dir=v_dir,
        data_dir=d_dir,
        work_dir=w_dir,
        home_dir=h_dir,
        db=db,
        vault=vault,
        worker=worker,
    )


def create_app(ctx: StudyHubContext | None = None) -> Any:
    if FastAPI is None:
        raise RuntimeError("FastAPI is not installed in this Python environment.")

    hub = ctx or create_context()
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    @asynccontextmanager
    async def lifespan(_app: Any):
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

    app = FastAPI(title="Study Hub", version="1.0.0", lifespan=lifespan)
    app.state.hub = hub

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        agy_info = check_agy_status(home_dir=hub.home_dir)
        settings = hub.db.get_all_settings()
        try:
            anki_subjects = summarize_anki_subjects(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        except Exception:
            anki_subjects = {}
        calc_scripts = hub.vault.list_calc_scripts() if hub.vault_dir.is_dir() else []
        cheat_sheets = discover_cheat_sheets(hub.vault_dir) if hub.vault_dir.is_dir() else {}
        cheat_sheets_lower = {k.lower(): v for k, v in cheat_sheets.items()}
        diffs = hub.db.list_diffs(status=None, limit=50)
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "agy": agy_info,
                "settings": settings,
                "in_drain_window": is_within_drain_window(settings.get("agy_drain_window", "22:00-07:00")),
                "jobs": hub.db.list_jobs(limit=50),
                "diffs": diffs,
                "approvable_count": sum(1 for d in diffs if d["status"] in {"pending", "reworking"}),
                "pending_count": len(hub.db.list_diffs(status="pending")),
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
        vault_ok = hub.vault_dir.is_dir()
        return {
            "status": "ok",
            "vault_exists": vault_ok,
            "vault_notes": hub.vault.count_notes() if vault_ok else 0,
            "pending_diffs": len(hub.db.list_diffs(status="pending")),
            "queued_jobs": len(hub.db.list_queued_jobs()),
            "agy_installed": agy_info["installed"],
            "agy_has_auth_state": agy_info["has_auth_state"],
            "agy_usage": agy_info.get("usage", {}),
            "agy_model": settings.get("agy_model", "auto"),
            "agy_drain_window": settings.get("agy_drain_window", "22:00-07:00"),
            "in_drain_window": is_within_drain_window(settings.get("agy_drain_window", "22:00-07:00")),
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
        return {"settings": hub.db.get_all_settings(), "agy": check_agy_status(home_dir=hub.home_dir)}

    @app.post("/api/settings")
    async def update_settings(body: SettingsBody):
        if body.agy_drain_window is not None:
            hub.db.set_setting("agy_drain_window", body.agy_drain_window.strip())
        if body.default_provider is not None:
            hub.db.set_setting("default_provider", body.default_provider.strip())
        if body.agy_model is not None:
            hub.db.set_setting("agy_model", body.agy_model.strip())
        if body.gemini_model is not None:
            hub.db.set_setting("gemini_model", body.gemini_model.strip())
        if body.claude_model is not None:
            hub.db.set_setting("claude_model", body.claude_model.strip())
        return {"settings": hub.db.get_all_settings()}

    return app


app = create_app() if FastAPI is not None else None
