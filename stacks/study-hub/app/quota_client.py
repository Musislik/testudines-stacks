"""HTTP client for central agy-quota service with graceful offline fallback for unit tests."""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

PRAGUE_TZ = ZoneInfo("Europe/Prague")
HARD_MIN_PCT = 5
DEFAULT_GEMINI_MODEL = "gemini-helium-high"
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5-high"

AVAILABLE_MODELS: dict[str, list[str]] = {
    "gemini": [
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-helium-xhigh",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-high",
    ],
    "claude": [
        "claude-sonnet-5-5-medium",
        "claude-sonnet-5-5-high",
        "claude-opus-5-5-medium",
        "claude-opus-5-5-high",
    ],
}

_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def ensure_prague_dt(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(PRAGUE_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=PRAGUE_TZ)
    return now.astimezone(PRAGUE_TZ)


def is_within_time_window(window_str: str, now: datetime | None = None) -> bool:
    """Return True if local time falls inside HH:MM-HH:MM (supports overnight wrap)."""
    m = _WINDOW_RE.match(window_str or "")
    if not m:
        return False
    start = time(int(m.group(1)) % 24, int(m.group(2)) % 60)
    end = time(int(m.group(3)) % 24, int(m.group(4)) % 60)
    current = ensure_prague_dt(now).time().replace(second=0, microsecond=0)
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end


def _bool_str(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def offline_fallback_status(settings: dict[str, str], now: datetime | None = None) -> dict[str, Any]:
    """Deterministic fallback payload when agy-quota is disabled or unreachable."""
    local_now = ensure_prague_dt(now)
    night_win = (settings.get("agy_night_window") or settings.get("agy_drain_window") or "22:00-07:00").strip()
    pool_mode = (settings.get("agy_pool_mode") or "auto").strip().lower()
    if pool_mode not in {"auto", "gemini", "claude"}:
        pool_mode = "auto"

    g_model = (settings.get("agy_gemini_model") or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    c_model = (settings.get("agy_claude_model") or DEFAULT_CLAUDE_MODEL).strip() or DEFAULT_CLAUDE_MODEL
    in_night = is_within_time_window(night_win, now=local_now)
    manual = settings.get("drain_trigger_requested", "0") == "1"

    def _empty_pool(pool: str, model: str) -> dict[str, Any]:
        night_ok = _bool_str(settings.get(f"agy_{pool}_night_drain_enabled"), True)
        day_prot = _bool_str(settings.get(f"agy_{pool}_day_protect_5h"), True)
        try:
            day_floor = int(float(str(settings.get(f"agy_{pool}_day_5h_reserve_pct", "30")).strip()))
        except (TypeError, ValueError):
            day_floor = 30
        can_drain_p = manual or (in_night and night_ok)
        if manual:
            reason = "manual_drain_trigger"
        elif in_night:
            reason = "offline_night_drain" if night_ok else "offline_night_disabled"
        else:
            reason = "offline_day_protected"
        return {
            "pool": pool,
            "model": model,
            "has_telemetry": False,
            "weekly_pct": None,
            "weekly_reset": "",
            "is_weekly_active": False,
            "hours_to_weekly_reset": 168.0,
            "five_hour_pct": None,
            "five_hour_reset": "",
            "is_5h_active": False,
            "hours_to_5h_reset": 0.0,
            "weekly_reserve_pct": 0.0,
            "effective_weekly_reserve_pct": 0.0,
            "weekly_surplus_pct": 0.0,
            "min_5h_floor_pct": HARD_MIN_PCT if in_night else (day_floor if day_prot else HARD_MIN_PCT),
            "can_run_immediate": True,
            "can_drain": can_drain_p,
            "is_last_night_sprint": False,
            "is_weekly_anchor": False,
            "anchor_target_hhmm": str(settings.get(f"agy_{pool}_weekly_anchor_time") or ""),
            "priority_tier": 1 if can_drain_p else 0,
            "reason": reason,
        }

    pools = {
        "gemini": _empty_pool("gemini", g_model),
        "claude": _empty_pool("claude", c_model),
    }
    candidates = ["gemini"] if pool_mode == "gemini" else (["claude"] if pool_mode == "claude" else ["gemini", "claude"])
    drainable = [pools[p] for p in candidates if pools[p]["can_drain"]]
    pick = drainable[0] if drainable else pools[candidates[0]]
    imm_pick = pools[candidates[0]]
    empty_usage: dict[str, Any] = {
        "gemini_weekly_pct": None,
        "gemini_weekly_reset": "",
        "gemini_5h_pct": None,
        "gemini_5h_reset": "",
        "claude_weekly_pct": None,
        "claude_weekly_reset": "",
        "claude_5h_pct": None,
        "claude_5h_reset": "",
        "raw_rows": [],
    }
    merged_settings = {
        "agy_night_window": night_win,
        "agy_pool_mode": pool_mode,
        "agy_gemini_model": g_model,
        "agy_gemini_day_protect_5h": "1" if _bool_str(settings.get("agy_gemini_day_protect_5h"), True) else "0",
        "agy_gemini_day_5h_reserve_pct": str(settings.get("agy_gemini_day_5h_reserve_pct", "30")),
        "agy_gemini_night_drain_enabled": "1" if _bool_str(settings.get("agy_gemini_night_drain_enabled"), True) else "0",
        "agy_gemini_weekly_pct_per_day": str(settings.get("agy_gemini_weekly_pct_per_day", "20")),
        "agy_gemini_weekly_anchor_time": str(settings.get("agy_gemini_weekly_anchor_time", "")),
        "agy_claude_model": c_model,
        "agy_claude_day_protect_5h": "1" if _bool_str(settings.get("agy_claude_day_protect_5h"), True) else "0",
        "agy_claude_day_5h_reserve_pct": str(settings.get("agy_claude_day_5h_reserve_pct", "30")),
        "agy_claude_night_drain_enabled": "1" if _bool_str(settings.get("agy_claude_night_drain_enabled"), True) else "0",
        "agy_claude_weekly_pct_per_day": str(settings.get("agy_claude_weekly_pct_per_day", "20")),
        "agy_claude_weekly_anchor_time": str(settings.get("agy_claude_weekly_anchor_time", "")),
        **dict(settings),
    }
    return {
        "agy": {
            "installed": False,
            "binary_path": "",
            "version": "",
            "home_dir": "",
            "has_auth_state": False,
            "usage": dict(empty_usage),
        },
        "usage": dict(empty_usage),
        "settings": merged_settings,
        "available_models": AVAILABLE_MODELS,
        "schedule": {
            "now_iso": local_now.isoformat(),
            "night_window": night_win,
            "in_night_window": in_night,
            "pool_mode": pool_mode,
            "can_run_immediate": True,
            "can_drain": bool(drainable),
            "recommended_immediate_pool": imm_pick["pool"],
            "recommended_immediate_model": imm_pick["model"],
            "recommended_drain_pool": pick["pool"],
            "recommended_drain_model": pick["model"],
            "reason": pick["reason"],
            "is_last_night_sprint": False,
            "is_weekly_anchor": False,
            "pools": pools,
        },
        "active_lease": None,
    }


class QuotaClient:
    """HTTP client talking to Account A `agy-quota` service."""

    def __init__(self, base_url: str | None = None, *, consumer: str = "study-worker", timeout: float = 8.0):
        raw = base_url if base_url is not None else os.environ.get("AGY_QUOTA_URL", "http://agy-quota:8090")
        self.base_url = raw.strip().rstrip("/")
        self.consumer = consumer
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def get_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("AGY_QUOTA_URL is not configured")
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.get(
                f"{self.base_url}/api/quota/status",
                params={"force_refresh": str(force_refresh).lower()},
            )
            resp.raise_for_status()
            return resp.json()

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled or not updates:
            return {}
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/quota/settings", json=updates)
            resp.raise_for_status()
            return resp.json()

    def invalidate_cache(self) -> None:
        if not self.enabled:
            return
        try:
            with httpx.Client(timeout=4.0) as client:
                client.post(f"{self.base_url}/api/quota/invalidate")
        except Exception:
            pass

    def acquire_lease(
        self,
        *,
        tier: int,
        job_ref: str = "",
        ttl_sec: int = 900,
        require_drain: bool | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            return {
                "granted": True,
                "lease": None,
                "recommended_pool": "gemini",
                "recommended_model": DEFAULT_GEMINI_MODEL,
                "reason": "offline_no_quota_svc",
            }
        payload: dict[str, Any] = {
            "consumer": self.consumer,
            "tier": int(tier),
            "job_ref": job_ref,
            "ttl_sec": int(ttl_sec),
        }
        if require_drain is not None:
            payload["require_drain"] = bool(require_drain)
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/lease/acquire", json=payload)
            resp.raise_for_status()
            return resp.json()

    def heartbeat(self, lease_id: str, *, ttl_sec: int = 900) -> bool:
        if not self.enabled or not lease_id:
            return True
        try:
            with httpx.Client(timeout=4.0) as client:
                resp = client.post(
                    f"{self.base_url}/api/lease/heartbeat",
                    json={"lease_id": lease_id, "ttl_sec": int(ttl_sec)},
                )
                return resp.status_code == 200
        except Exception:
            return False

    def release_lease(self, lease_id: str, *, invalidate_cache: bool = True) -> bool:
        if not self.enabled or not lease_id:
            return True
        try:
            with httpx.Client(timeout=4.0) as client:
                resp = client.post(
                    f"{self.base_url}/api/lease/release",
                    json={"lease_id": lease_id, "invalidate_cache": invalidate_cache},
                )
                return resp.status_code == 200
        except Exception:
            return False


class LeaseKeeper:
    """Context manager maintaining a heartbeat on an active agy-quota lease."""

    def __init__(self, client: QuotaClient, lease_id: str | None, *, ttl_sec: int = 900, interval_sec: float = 120.0):
        self.client = client
        self.lease_id = lease_id or ""
        self.ttl_sec = ttl_sec
        self.interval_sec = interval_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "LeaseKeeper":
        if self.lease_id and self.client.enabled:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return self

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_sec):
            self.client.heartbeat(self.lease_id, ttl_sec=self.ttl_sec)

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self.lease_id and self.client.enabled:
            self.client.release_lease(self.lease_id, invalidate_cache=True)
