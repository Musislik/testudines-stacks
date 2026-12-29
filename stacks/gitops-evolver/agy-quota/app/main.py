"""FastAPI service for per-account agy quota scheduling, model selection, and leases."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

try:
    from fastapi import FastAPI, HTTPException
    from pydantic import BaseModel
except ImportError:
    FastAPI = None  # type: ignore[assignment]
    HTTPException = None  # type: ignore[assignment]
    BaseModel = object  # type: ignore[assignment,misc]

from app.agy_cli import check_agy_status, ensure_agy_nosync_links, parse_agy_usage
from app.leases import QuotaStore
from app.quota import (
    AVAILABLE_MODELS,
    VALID_POOL_MODES,
    evaluate_agy_schedule,
    parse_hhmm,
    parse_window_endpoints,
)


def _bool_setting_str(val: bool | str) -> str:
    if isinstance(val, bool):
        return "1" if val else "0"
    return "1" if str(val).strip().lower() in {"1", "true", "yes", "on"} else "0"


def _clamp_int_str(raw: int | float | str, lo: int = 0, hi: int = 100) -> str:
    try:
        val = int(float(str(raw).strip()))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected integer value, got {raw!r}") from exc
    return str(max(lo, min(hi, val)))


def _clamp_float_str(raw: int | float | str, lo: float = 0.0, hi: float = 100.0) -> str:
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected numeric value, got {raw!r}") from exc
    clamped = max(lo, min(hi, val))
    return str(int(clamped)) if clamped.is_integer() else str(round(clamped, 2))


def _validate_anchor_time(raw: str) -> str:
    text = raw.strip().lower()
    if not text:
        return ""
    if text == "off":
        return "off"
    parsed = parse_hhmm(text)
    if parsed is None:
        raise ValueError(f"Invalid weekly anchor time {raw!r}; expected '', 'off', or 'HH:MM'.")
    return f"{parsed.hour:02d}:{parsed.minute:02d}"


# ----------------------------------------------------------------------
# Module-scope Pydantic request models
# ----------------------------------------------------------------------
class QuotaSettingsBody(BaseModel):
    agy_night_window: str | None = None
    agy_pool_mode: str | None = None
    drain_trigger_requested: bool | str | None = None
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


class LeaseAcquireBody(BaseModel):
    consumer: str
    tier: int = 1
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
        now_m = time.monotonic()
        if not force_refresh and self._cached_usage is not None and (now_m - self._cached_ts) < self.cache_ttl_sec:
            return self._cached_usage
        usage = self.usage_fetcher() if self.usage_fetcher is not None else parse_agy_usage(home_dir=self.home_dir)
        self._cached_usage = usage
        self._cached_ts = now_m
        return usage

    def current_now(self) -> datetime | None:
        return self.now_provider() if self.now_provider is not None else None

    def evaluate(self, usage: dict[str, Any], settings: dict[str, str], now: datetime | None) -> Any:
        return evaluate_agy_schedule(
            usage,
            settings,
            now=now,
            default_gemini_model=self.store.default_settings["agy_gemini_model"],
            default_claude_model=self.store.default_settings["agy_claude_model"],
        )

    def try_acquire_lease(
        self,
        *,
        consumer: str,
        tier: int = 1,
        job_ref: str = "",
        ttl_sec: int = 900,
        require_drain: bool | None = None,
    ) -> dict[str, Any]:
        clean_consumer = consumer.strip()
        if not clean_consumer:
            raise ValueError("consumer is required")
        clamped_tier = max(0, min(3, int(tier)))
        need_drain = require_drain if require_drain is not None else (clamped_tier >= 1)
        now = self.current_now()
        settings = self.store.get_all_settings()

        # Fast-reject when another lease is already active without spawning `agy usage` CLI.
        existing = self.store.get_active_lease(now=now)
        if existing is not None:
            cached_decision = self.evaluate(self.get_usage(force_refresh=False), settings, now)
            rec_pool = cached_decision.recommended_drain_pool if need_drain else cached_decision.recommended_immediate_pool
            rec_model = (
                cached_decision.recommended_drain_model if need_drain else cached_decision.recommended_immediate_model
            )
            return {
                "granted": False,
                "reason": f"lease_held_by_{existing['consumer']}_tier_{existing['tier']}",
                "lease": None,
                "active_lease": existing,
                "schedule": cached_decision.to_dict(),
                "recommended_pool": rec_pool,
                "recommended_model": rec_model,
            }

        usage = self.get_usage(force_refresh=True)
        decision = self.evaluate(usage, settings, now)

        if need_drain:
            if not decision.can_drain:
                return {
                    "granted": False,
                    "reason": f"drain_blocked:{decision.reason}",
                    "lease": None,
                    "active_lease": None,
                    "schedule": decision.to_dict(),
                    "recommended_pool": decision.recommended_drain_pool,
                    "recommended_model": decision.recommended_drain_model,
                }
            chosen_pool = decision.recommended_drain_pool
            chosen_model = decision.recommended_drain_model
        else:
            if not decision.can_run_immediate:
                return {
                    "granted": False,
                    "reason": "all_pools_exhausted",
                    "lease": None,
                    "active_lease": None,
                    "schedule": decision.to_dict(),
                    "recommended_pool": decision.recommended_immediate_pool,
                    "recommended_model": decision.recommended_immediate_model,
                }
            chosen_pool = decision.recommended_immediate_pool
            chosen_model = decision.recommended_immediate_model

        granted, lease_row, reason = self.store.acquire_lease(
            consumer=clean_consumer,
            tier=clamped_tier,
            pool=chosen_pool,
            model=chosen_model,
            job_ref=job_ref.strip(),
            ttl_sec=ttl_sec,
            now=now,
        )
        return {
            "granted": granted,
            "reason": reason,
            "lease": lease_row if granted else None,
            "active_lease": lease_row,
            "schedule": decision.to_dict(),
            "recommended_pool": chosen_pool,
            "recommended_model": chosen_model,
        }


def create_context(
    *,
    data_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    usage_fetcher: Callable[[], dict[str, Any]] | None = None,
    now_provider: Callable[[], datetime | None] | None = None,
    default_gemini_model: str | None = None,
    default_claude_model: str | None = None,
) -> QuotaServiceContext:
    d_dir = Path(data_dir or os.environ.get("AGY_QUOTA_DATA_DIR", "/data"))
    w_dir = Path(work_dir or os.environ.get("AGY_QUOTA_WORK_DIR", "/work"))
    h_dir = Path(home_dir or os.environ.get("HOME", "/agy-home"))
    d_dir.mkdir(parents=True, exist_ok=True)
    w_dir.mkdir(parents=True, exist_ok=True)
    h_dir.mkdir(parents=True, exist_ok=True)
    ensure_agy_nosync_links(h_dir, w_dir)
    store = QuotaStore(
        d_dir / "quota.db",
        default_gemini_model=default_gemini_model,
        default_claude_model=default_claude_model,
    )
    return QuotaServiceContext(
        store=store,
        home_dir=h_dir,
        work_dir=w_dir,
        usage_fetcher=usage_fetcher,
        now_provider=now_provider,
    )


def create_app(ctx: QuotaServiceContext | None = None) -> Any:
    if FastAPI is None:
        raise RuntimeError("FastAPI is not installed in this Python environment.")
    svc = ctx or create_context()
    app = FastAPI(title="Testudines agy-quota", version="2.0.0")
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
        now = svc.current_now()
        settings = svc.store.get_all_settings()
        agy_info = check_agy_status(home_dir=svc.home_dir, include_usage=False)
        usage = svc.get_usage(force_refresh=force_refresh)
        agy_info["usage"] = usage
        decision = svc.evaluate(usage, settings, now)
        lease = svc.store.get_active_lease(now=now)
        return {
            "agy": agy_info,
            "usage": usage,
            "settings": settings,
            "schedule": decision.to_dict(),
            "active_lease": lease,
            "available_models": AVAILABLE_MODELS,
        }

    @app.get("/api/quota/settings")
    def get_settings() -> dict[str, Any]:
        return {
            "settings": svc.store.get_all_settings(),
            "available_models": AVAILABLE_MODELS,
        }

    @app.post("/api/quota/settings")
    def update_settings(body: QuotaSettingsBody) -> dict[str, Any]:
        updates: dict[str, str] = {}
        try:
            if body.agy_night_window is not None:
                nw = body.agy_night_window.strip()
                if parse_window_endpoints(nw) is None:
                    raise ValueError(f"Invalid agy_night_window {nw!r}; expected 'HH:MM-HH:MM'.")
                updates["agy_night_window"] = nw

            if body.agy_pool_mode is not None:
                mode = body.agy_pool_mode.strip().lower()
                if mode not in VALID_POOL_MODES:
                    raise ValueError(f"Invalid agy_pool_mode {mode!r}; expected one of {VALID_POOL_MODES}.")
                updates["agy_pool_mode"] = mode

            if body.drain_trigger_requested is not None:
                updates["drain_trigger_requested"] = _bool_setting_str(body.drain_trigger_requested)

            for pool in ("gemini", "claude"):
                model_val = getattr(body, f"agy_{pool}_model")
                if model_val is not None:
                    clean_model = str(model_val).strip()
                    if not clean_model:
                        raise ValueError(f"agy_{pool}_model cannot be empty.")
                    updates[f"agy_{pool}_model"] = clean_model

                for bool_suffix in ("day_protect_5h", "night_drain_enabled"):
                    b_val = getattr(body, f"agy_{pool}_{bool_suffix}")
                    if b_val is not None:
                        updates[f"agy_{pool}_{bool_suffix}"] = _bool_setting_str(b_val)

                reserve_val = getattr(body, f"agy_{pool}_day_5h_reserve_pct")
                if reserve_val is not None:
                    updates[f"agy_{pool}_day_5h_reserve_pct"] = _clamp_int_str(reserve_val, 0, 100)

                weekly_val = getattr(body, f"agy_{pool}_weekly_pct_per_day")
                if weekly_val is not None:
                    updates[f"agy_{pool}_weekly_pct_per_day"] = _clamp_float_str(weekly_val, 0.0, 100.0)

                anchor_val = getattr(body, f"agy_{pool}_weekly_anchor_time")
                if anchor_val is not None:
                    updates[f"agy_{pool}_weekly_anchor_time"] = _validate_anchor_time(anchor_val)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        merged = svc.store.set_settings_bulk(updates)
        return {"settings": merged, "available_models": AVAILABLE_MODELS}

    @app.post("/api/quota/invalidate")
    def invalidate_cache() -> dict[str, str]:
        svc.invalidate_cache()
        return {"status": "ok"}

    @app.get("/api/lease/active")
    def active_lease() -> dict[str, Any]:
        return {"active_lease": svc.store.get_active_lease(now=svc.current_now())}

    @app.post("/api/lease/acquire")
    def acquire_lease(body: LeaseAcquireBody) -> dict[str, Any]:
        try:
            return svc.try_acquire_lease(
                consumer=body.consumer,
                tier=body.tier,
                job_ref=body.job_ref,
                ttl_sec=body.ttl_sec,
                require_drain=body.require_drain,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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


app = create_app() if (FastAPI is not None and os.environ.get("AGY_QUOTA_SKIP_AUTOCREATE") != "1") else None
