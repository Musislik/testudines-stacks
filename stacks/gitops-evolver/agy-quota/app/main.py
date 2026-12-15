"""FastAPI service for central agy quota scheduling and mutual-exclusion worker leases."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from app.agy_cli import check_agy_status, ensure_agy_nosync_links, parse_agy_usage
from app.leases import QuotaStore
from app.quota import evaluate_agy_schedule

_WINDOW_PARSE_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def _invert_window(win: str) -> str | None:
    m = _WINDOW_PARSE_RE.match(win or "")
    if not m:
        return None
    return f"{int(m.group(3)) % 24:02d}:{int(m.group(4)) % 60:02d}-{int(m.group(1)) % 24:02d}:{int(m.group(2)) % 60:02d}"


def _bool_setting_str(val: bool | str) -> str:
    if isinstance(val, bool):
        return "1" if val else "0"
    return "1" if str(val).strip().lower() in {"1", "true", "yes", "on"} else "0"


class QuotaSettingsBody(BaseModel):
    agy_active_window: str | None = None
    agy_drain_window: str | None = None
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
    agy_model: str | None = None
    drain_trigger_requested: bool | str | None = None


class LeaseAcquireBody(BaseModel):
    consumer: str
    tier: int = 1  # 0=manual/immediate, 1=study drain queue, 2=study idle, 3=system proposal
    job_ref: str = ""
    ttl_sec: int = 900
    require_drain: bool | None = None


class LeaseHeartbeatBody(BaseModel):
    lease_id: str
    ttl_sec: int = 900


class LeaseReleaseBody(BaseModel):
    lease_id: str
    invalidate_cache: bool = True


@dataclass
class QuotaServiceContext:
    store: QuotaStore
    home_dir: Path
    work_dir: Path
    usage_fetcher: Callable[[], dict[str, Any]] | None = None
    now_provider: Callable[[], datetime | None] | None = None
    cache_ttl_sec: float = 30.0
    _cached_usage: dict[str, Any] | None = None
    _cached_ts: float = 0.0

    def invalidate_cache(self) -> None:
        self._cached_usage = None
        self._cached_ts = 0.0

    def get_usage(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if self.usage_fetcher is not None:
            return self.usage_fetcher()
        now_m = time.monotonic()
        if not force_refresh and self._cached_usage is not None and (now_m - self._cached_ts) < self.cache_ttl_sec:
            return self._cached_usage
        usage = parse_agy_usage(home_dir=self.home_dir)
        self._cached_usage = usage
        self._cached_ts = now_m
        return usage

    def current_now(self) -> datetime | None:
        return self.now_provider() if self.now_provider is not None else None


def create_context(
    *,
    data_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    usage_fetcher: Callable[[], dict[str, Any]] | None = None,
    now_provider: Callable[[], datetime | None] | None = None,
) -> QuotaServiceContext:
    d_dir = Path(data_dir or os.environ.get("AGY_QUOTA_DATA_DIR", "/data"))
    w_dir = Path(work_dir or os.environ.get("AGY_QUOTA_WORK_DIR", "/work"))
    h_dir = Path(home_dir or os.environ.get("HOME", "/agy-home"))
    d_dir.mkdir(parents=True, exist_ok=True)
    w_dir.mkdir(parents=True, exist_ok=True)
    h_dir.mkdir(parents=True, exist_ok=True)
    ensure_agy_nosync_links(h_dir, w_dir)
    store = QuotaStore(d_dir / "quota.db")
    return QuotaServiceContext(
        store=store,
        home_dir=h_dir,
        work_dir=w_dir,
        usage_fetcher=usage_fetcher,
        now_provider=now_provider,
    )


def create_app(ctx: QuotaServiceContext | None = None) -> FastAPI:
    svc = ctx or create_context()
    app = FastAPI(title="Testudines agy-quota", version="1.0.0")
    app.state.svc = svc

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        agy_info = check_agy_status(home_dir=svc.home_dir, include_usage=False)
        lease = svc.store.get_active_lease(now=svc.current_now())
        return {
            "status": "ok",
            "agy_installed": agy_info["installed"],
            "agy_has_auth_state": agy_info["has_auth_state"],
            "active_lease": lease,
        }

    @app.get("/api/quota/status")
    def quota_status(force_refresh: bool = False) -> dict[str, Any]:
        settings = svc.store.get_all_settings()
        agy_info = check_agy_status(home_dir=svc.home_dir, include_usage=False)
        usage = svc.get_usage(force_refresh=force_refresh)
        agy_info["usage"] = usage
        decision = evaluate_agy_schedule(usage, settings, now=svc.current_now())
        lease = svc.store.get_active_lease(now=svc.current_now())
        return {
            "agy": agy_info,
            "usage": usage,
            "settings": settings,
            "schedule": decision.to_dict(),
            "active_lease": lease,
        }

    @app.get("/api/quota/settings")
    def get_settings() -> dict[str, Any]:
        return {"settings": svc.store.get_all_settings()}

    @app.post("/api/quota/settings")
    def update_settings(body: QuotaSettingsBody) -> dict[str, Any]:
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
            "agy_model",
        ):
            val = getattr(body, field_name)
            if val is not None:
                updates[field_name] = str(val).strip()

        for bool_field in ("agy_conserve_claude", "drain_trigger_requested"):
            val = getattr(body, bool_field)
            if val is not None:
                updates[bool_field] = _bool_setting_str(val)

        merged = svc.store.set_settings_bulk(updates)
        return {"settings": merged}

    @app.post("/api/quota/invalidate")
    def invalidate_cache() -> dict[str, str]:
        svc.invalidate_cache()
        return {"status": "ok"}

    @app.get("/api/lease/active")
    def active_lease() -> dict[str, Any]:
        return {"active_lease": svc.store.get_active_lease(now=svc.current_now())}

    @app.post("/api/lease/acquire")
    def acquire_lease(body: LeaseAcquireBody) -> dict[str, Any]:
        consumer = body.consumer.strip()
        if not consumer:
            raise HTTPException(status_code=400, detail="consumer is required")
        tier = max(0, min(3, int(body.tier)))
        need_drain = body.require_drain if body.require_drain is not None else (tier >= 1)

        settings = svc.store.get_all_settings()
        usage = svc.get_usage(force_refresh=True)
        decision = evaluate_agy_schedule(usage, settings, now=svc.current_now())

        if need_drain and not decision.can_drain:
            return {
                "granted": False,
                "reason": f"drain_blocked:{decision.reason}",
                "lease": None,
                "active_lease": svc.store.get_active_lease(now=svc.current_now()),
                "schedule": decision.to_dict(),
                "recommended_pool": decision.recommended_drain_pool,
            }

        if tier == 0:
            g = decision.pools["gemini"]
            c = decision.pools["claude"]
            if not g.can_run_immediate and not c.can_run_immediate:
                return {
                    "granted": False,
                    "reason": "all_pools_exhausted",
                    "lease": None,
                    "active_lease": svc.store.get_active_lease(now=svc.current_now()),
                    "schedule": decision.to_dict(),
                    "recommended_pool": decision.recommended_drain_pool,
                }
            g_low = (g.five_hour_pct is not None and g.five_hour_pct < 5) or (
                g.weekly_pct is not None and g.weekly_pct < 5
            )
            chosen_pool = "claude" if (g_low and c.can_run_immediate) else "gemini"
        else:
            chosen_pool = decision.recommended_drain_pool

        granted, lease_row, reason = svc.store.acquire_lease(
            consumer=consumer,
            tier=tier,
            pool=chosen_pool,
            job_ref=body.job_ref.strip(),
            ttl_sec=body.ttl_sec,
            now=svc.current_now(),
        )
        return {
            "granted": granted,
            "reason": reason,
            "lease": lease_row if granted else None,
            "active_lease": lease_row,
            "schedule": decision.to_dict(),
            "recommended_pool": chosen_pool,
        }

    @app.post("/api/lease/heartbeat")
    def heartbeat_lease(body: LeaseHeartbeatBody) -> dict[str, Any]:
        updated = svc.store.heartbeat_lease(body.lease_id, ttl_sec=body.ttl_sec, now=svc.current_now())
        if updated is None:
            raise HTTPException(status_code=404, detail="Active lease not found or already expired")
        return {"ok": True, "lease": updated}

    @app.post("/api/lease/release")
    def release_lease(body: LeaseReleaseBody) -> dict[str, Any]:
        released = svc.store.release_lease(body.lease_id)
        if body.invalidate_cache:
            svc.invalidate_cache()
        return {"released": released}

    return app


app = create_app() if os.environ.get("AGY_QUOTA_SKIP_AUTOCREATE") != "1" else None
