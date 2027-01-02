"""FastAPI Web UI and GitOps Control Plane for GitOps Evolver (:3050)."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from evolver.db import EvolverDatabase
from evolver.quota_client import AVAILABLE_MODELS, QuotaClient, offline_fallback_status
from evolver.sandbox import DeployerClient, SandboxManager
from evolver.targets import TargetRegistry

QUOTA_BOOL_FIELDS = (
    "agy_gemini_day_protect_5h",
    "agy_gemini_night_drain_enabled",
    "agy_claude_day_protect_5h",
    "agy_claude_night_drain_enabled",
)

QUOTA_VALUE_FIELDS = (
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
)


# ----------------------------------------------------------------------
# Module-scope Pydantic request models
# ----------------------------------------------------------------------
class TriggerProposalBody(BaseModel):
    target: str = "study-hub"
    targets: list[str] | None = None
    schedule_mode: str = "drain"
    hint: str = ""
    provider: str | None = None


class ProposalReworkBody(BaseModel):
    feedback: str
    provider: str | None = None


class ProposalEditedFilePayload(BaseModel):
    target: str = ""
    repo: str = ""
    path: str
    proposed_content: str


class ProposalManualEditBody(BaseModel):
    files: list[ProposalEditedFilePayload]


class ProposalRejectBody(BaseModel):
    feedback: str = ""


class EvolverSettingsBody(BaseModel):
    sandbox_enabled: bool | str | None = None
    sandbox_cooldown_hours: float | str | None = None
    sandbox_max_pending: int | str | None = None
    default_provider: str | None = None
    gemini_model: str | None = None
    claude_model: str | None = None
    default_target: str | None = None
    agy_night_window: str | None = None
    agy_pool_mode: str | None = None
    agy_gemini_model: str | None = None
    agy_gemini_day_protect_5h: bool | str | None = None
    agy_gemini_day_5h_reserve_pct: int | float | str | None = None
    agy_gemini_night_drain_enabled: bool | str | None = None
    agy_gemini_weekly_pct_per_day: int | float | str | None = None
    agy_gemini_weekly_anchor_time: str | None = None
    agy_claude_model: str | None = None
    agy_claude_day_protect_5h: bool | str | None = None
    agy_claude_day_5h_reserve_pct: int | float | str | None = None
    agy_claude_night_drain_enabled: bool | str | None = None
    agy_claude_weekly_pct_per_day: int | float | str | None = None
    agy_claude_weekly_anchor_time: str | None = None


def _bool_setting_str(val: bool | str) -> str:
    if isinstance(val, bool):
        return "1" if val else "0"
    return "1" if str(val).strip().lower() in {"1", "true", "yes", "on"} else "0"


@dataclass
class EvolverWebContext:
    db: EvolverDatabase
    registry: TargetRegistry
    sandbox: SandboxManager
    quota_client: QuotaClient | None
    deployer: DeployerClient | None
    study_hub_public_url: str


def create_context(
    *,
    data_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
    repos_dir: Path | str | None = None,
    stacks_src_dir: Path | str | None = None,
    targets_file: Path | str | None = None,
    quota_url: str | None = None,
    deployer_url: str | None = None,
    deployer_token: str | None = None,
    ssh_key_path: Path | str | None = None,
    known_hosts_path: Path | str | None = None,
) -> EvolverWebContext:
    d_dir = Path(data_dir or os.environ.get("EVOLVER_DATA_DIR", "/data"))
    w_dir = Path(work_dir or os.environ.get("EVOLVER_WORK_DIR", "/work"))
    r_dir = Path(repos_dir or os.environ.get("EVOLVER_REPOS_DIR", "/data/repos"))
    s_src = Path(stacks_src_dir or os.environ.get("EVOLVER_STACKS_SRC_DIR", "/stacks-src"))
    registry = TargetRegistry(targets_file)

    d_dir.mkdir(parents=True, exist_ok=True)
    w_dir.mkdir(parents=True, exist_ok=True)
    db = EvolverDatabase(d_dir / "evolver.db", default_provider=os.environ.get("DEFAULT_PROVIDER", "agy"))

    q_url = quota_url if quota_url is not None else os.environ.get("AGY_QUOTA_URL", "http://agy-quota-evolver:8090")
    qc = QuotaClient(q_url, consumer="evolver-web") if q_url.strip() else None

    dep_url = deployer_url if deployer_url is not None else os.environ.get("DEPLOYER_URL", "http://gitops-deployer:8095")
    dep_tok = deployer_token if deployer_token is not None else os.environ.get("DEPLOYER_INTERNAL_TOKEN", "")
    dep = DeployerClient(dep_url, dep_tok) if dep_url.strip() else None

    sandbox = SandboxManager(
        db=db,
        registry=registry,
        repos_dir=r_dir,
        stacks_src_dir=s_src,
        work_dir=w_dir,
        ssh_key_path=ssh_key_path,
        known_hosts_path=known_hosts_path,
        deployer=dep,
    )
    study_url = os.environ.get("STUDY_HUB_PUBLIC_URL", "").strip()
    return EvolverWebContext(
        db=db,
        registry=registry,
        sandbox=sandbox,
        quota_client=qc,
        deployer=dep,
        study_hub_public_url=study_url,
    )


def create_app(ctx: EvolverWebContext | None = None) -> FastAPI:
    ev = ctx or create_context()
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    async def _branch_sync_loop() -> None:
        while True:
            try:
                for prop in ev.db.list_proposals(limit=30):
                    if prop.get("push_status") == "pending_branch_sync":
                        await asyncio.to_thread(ev.sandbox.sync_proposal_branch, int(prop["id"]))
            except Exception as exc:
                print(f"[evolver-web] branch sync error: {exc}", flush=True)
            await asyncio.sleep(20.0)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            await asyncio.to_thread(ev.sandbox.sync_all_targets)
        except Exception as exc:
            print(f"[evolver-web] initial target repo sync warning: {exc}", flush=True)
        sync_task = asyncio.create_task(_branch_sync_loop())
        try:
            yield
        finally:
            sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass

    app = FastAPI(title="Testudines GitOps Evolver", version="2.0.0", lifespan=lifespan)
    app.state.ev = ev

    def _safe_quota_status() -> dict[str, Any]:
        local_settings = ev.db.get_all_settings()
        if ev.quota_client is None or not ev.quota_client.enabled:
            return offline_fallback_status(local_settings, reason_override="offline")
        try:
            bundle = ev.quota_client.get_status()
            bundle["settings"] = {**local_settings, **(bundle.get("settings") or {})}
            bundle.setdefault("available_models", AVAILABLE_MODELS)
            return bundle
        except Exception as exc:
            return offline_fallback_status(local_settings, reason_override=f"unreachable: {exc}")

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        proposals = ev.db.list_proposals(limit=50)
        jobs = ev.db.list_jobs(limit=40)
        deploys = ev.db.list_deploys(limit=30)
        targets = ev.registry.list_summaries(include_disabled=False)
        all_targets = ev.registry.list_summaries(include_disabled=True)
        quota_info = await asyncio.to_thread(_safe_quota_status)
        settings = quota_info.get("settings") or ev.db.get_all_settings()
        stacks_status = await asyncio.to_thread(ev.deployer.list_stacks) if ev.deployer else []
        pending_count = sum(1 for p in proposals if p["status"] in {"pending", "reworking", "verifying"})

        study_url = ev.study_hub_public_url
        if not study_url:
            host = request.url.hostname or "127.0.0.1"
            study_url = f"http://{host}:3040"

        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "proposals": proposals,
                "pending_count": pending_count,
                "jobs": jobs,
                "deploys": deploys,
                "settings": settings,
                "targets": targets,
                "all_targets": all_targets,
                "agy": quota_info.get("agy") or {},
                "quota": quota_info.get("schedule") or {},
                "available_models": quota_info.get("available_models") or AVAILABLE_MODELS,
                "active_lease": quota_info.get("active_lease"),
                "stacks_status": stacks_status,
                "study_hub_url": study_url,
            },
        )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        props = ev.db.list_proposals(limit=100)
        return {
            "status": "ok",
            "pending_proposals": sum(1 for p in props if p["status"] in {"pending", "reworking", "verifying"}),
            "queued_jobs": len(ev.db.list_queued_jobs()),
            "targets": [t.name for t in ev.registry.list_targets()],
        }

    @app.get("/api/targets")
    def get_targets(include_disabled: bool = False) -> dict[str, Any]:
        return {"targets": ev.registry.list_summaries(include_disabled=include_disabled)}

    @app.post("/api/targets/sync")
    async def sync_targets() -> dict[str, Any]:
        try:
            results = await asyncio.to_thread(ev.sandbox.sync_all_targets)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"results": results, "targets": ev.registry.list_summaries(include_disabled=True)}

    @app.get("/api/proposals/summary")
    def proposals_summary() -> dict[str, Any]:
        props = ev.db.list_proposals(limit=100)
        return {
            "pending": sum(1 for p in props if p["status"] == "pending"),
            "reworking": sum(1 for p in props if p["status"] == "reworking"),
            "approved": sum(1 for p in props if p["status"] == "approved"),
            "rolled_back": sum(1 for p in props if p["status"] == "rolled_back"),
            "total": len(props),
        }

    @app.get("/api/proposals")
    def list_proposals(status: str | None = None, limit: int = 50) -> dict[str, Any]:
        return {"proposals": ev.db.list_proposals(status=status, limit=limit)}

    @app.get("/api/proposals/{proposal_id}")
    def get_proposal(proposal_id: int) -> dict[str, Any]:
        prop = ev.db.get_proposal(proposal_id)
        if not prop:
            raise HTTPException(status_code=404, detail="Proposal not found")
        return prop

    @app.post("/api/proposals/trigger")
    def trigger_proposal(body: TriggerProposalBody) -> JSONResponse:
        mode = (body.schedule_mode or "drain").strip()
        if mode not in {"immediate", "drain"}:
            raise HTTPException(status_code=400, detail="schedule_mode must be 'immediate' or 'drain'")
        requested = body.targets if body.targets else [body.target]
        try:
            resolved = ev.registry.resolve_job_targets(requested, include_companions=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        primary = resolved[0]
        hint = (body.hint or "").strip()
        prompt = (
            hint
            if hint
            else f"Autonomous review of {primary.name}: propose, implement, and test one high-value upgrade or fix."
        )
        provider = (body.provider or ev.db.get_setting("default_provider", "agy")).strip()
        job = ev.db.create_job(
            job_type="auto_system_improve",
            target=primary.name,
            targets=[t.name for t in resolved],
            title=f"Revize {primary.name}" + (f": {hint[:42]}" if hint else ""),
            prompt=prompt,
            provider=provider,
            schedule_mode=mode,
        )
        return JSONResponse(job, status_code=201)

    @app.post("/api/proposals/{proposal_id}/approve")
    def approve_proposal(proposal_id: int) -> dict[str, Any]:
        try:
            return ev.sandbox.approve_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/rework")
    def rework_proposal(proposal_id: int, body: ProposalReworkBody) -> dict[str, Any]:
        try:
            return ev.sandbox.rework_proposal(proposal_id, body.feedback, provider=body.provider)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/manual-edit")
    def manual_edit_proposal(proposal_id: int, body: ProposalManualEditBody) -> dict[str, Any]:
        try:
            files_payload = [
                {"target": f.target, "repo": f.repo, "path": f.path, "proposed_content": f.proposed_content}
                for f in body.files
            ]
            return ev.sandbox.manual_edit_proposal(proposal_id, files_payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/retry-deploy")
    def retry_deploy_proposal(proposal_id: int) -> dict[str, Any]:
        try:
            return ev.sandbox.retry_deploy(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/reject")
    def reject_proposal(proposal_id: int, body: ProposalRejectBody | None = None) -> dict[str, Any]:
        try:
            return ev.sandbox.reject_proposal(proposal_id, feedback=(body.feedback if body else ""))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/revert")
    def revert_proposal(proposal_id: int) -> dict[str, Any]:
        try:
            return ev.sandbox.revert_proposal(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/proposals/{proposal_id}/push")
    def push_proposal(proposal_id: int) -> dict[str, Any]:
        try:
            return ev.sandbox.retry_proposal_push(proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/proposals/{proposal_id}/patch")
    def download_patch(proposal_id: int) -> PlainTextResponse:
        prop = ev.db.get_proposal(proposal_id)
        if not prop:
            raise HTTPException(status_code=404, detail="Proposal not found")
        return PlainTextResponse(
            prop.get("unified_diff", ""),
            headers={"Content-Disposition": f'attachment; filename="proposal-{proposal_id}.patch"'},
        )

    @app.get("/api/jobs")
    def list_jobs(limit: int = 50) -> dict[str, Any]:
        return {"jobs": ev.db.list_jobs(limit=limit)}

    @app.post("/api/jobs/{job_id}/retry")
    def retry_job(job_id: int) -> dict[str, Any]:
        job = ev.db.retry_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    @app.get("/api/deploys")
    def list_deploys(limit: int = 30) -> dict[str, Any]:
        return {"deploys": ev.db.list_deploys(limit=limit)}

    @app.get("/api/stacks")
    def list_stacks() -> dict[str, Any]:
        return {"stacks": ev.deployer.list_stacks() if ev.deployer else []}

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        quota_info = _safe_quota_status()
        return {
            "settings": quota_info.get("settings") or ev.db.get_all_settings(),
            "quota": quota_info,
            "agy": quota_info.get("agy") or {},
            "active_lease": quota_info.get("active_lease"),
            "available_models": quota_info.get("available_models") or AVAILABLE_MODELS,
        }

    @app.post("/api/settings")
    def update_settings(body: EvolverSettingsBody) -> dict[str, Any]:
        local_updates: dict[str, str] = {}
        quota_updates: dict[str, str] = {}

        for field_name in (
            "sandbox_cooldown_hours",
            "sandbox_max_pending",
            "default_provider",
            "gemini_model",
            "claude_model",
            "default_target",
        ):
            val = getattr(body, field_name)
            if val is not None:
                local_updates[field_name] = str(val).strip()
        if body.sandbox_enabled is not None:
            local_updates["sandbox_enabled"] = _bool_setting_str(body.sandbox_enabled)

        for field_name in QUOTA_VALUE_FIELDS:
            val = getattr(body, field_name)
            if val is not None:
                quota_updates[field_name] = str(val).strip()
        for bool_field in QUOTA_BOOL_FIELDS:
            val = getattr(body, bool_field)
            if val is not None:
                quota_updates[bool_field] = _bool_setting_str(val)

        if local_updates:
            ev.db.set_settings_bulk(local_updates)

        remote_quota_settings: dict[str, str] = {}
        available_models = AVAILABLE_MODELS
        if quota_updates:
            if ev.quota_client is not None and ev.quota_client.enabled:
                try:
                    resp = ev.quota_client.update_settings(quota_updates)
                    remote_quota_settings = dict(resp.get("settings") or {})
                    available_models = resp.get("available_models") or AVAILABLE_MODELS
                except httpx.HTTPStatusError as exc:
                    detail = exc.response.text
                    try:
                        detail = exc.response.json().get("detail", detail)
                    except Exception:
                        pass
                    if exc.response.status_code == 400:
                        raise HTTPException(status_code=400, detail=str(detail)) from exc
                    raise HTTPException(status_code=502, detail=f"agy-quota-evolver error: {detail}") from exc
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=f"agy-quota-evolver unreachable: {exc}") from exc
            else:
                ev.db.set_settings_bulk(quota_updates)
                remote_quota_settings = dict(quota_updates)
        elif ev.quota_client is not None and ev.quota_client.enabled:
            try:
                bundle = ev.quota_client.get_status()
                remote_quota_settings = dict(bundle.get("settings") or {})
                available_models = bundle.get("available_models") or AVAILABLE_MODELS
            except Exception:
                pass

        merged = {**ev.db.get_all_settings(), **remote_quota_settings}
        return {"settings": merged, "available_models": available_models}

    return app


app = create_app() if os.environ.get("EVOLVER_SKIP_AUTOCREATE") != "1" else None
