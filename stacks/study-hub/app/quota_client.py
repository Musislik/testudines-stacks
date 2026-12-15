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


def offline_fallback_status(settings: dict[str, str], now: datetime | None = None) -> dict[str, Any]:
    """Deterministic fallback payload when agy-quota is disabled or unreachable."""
    local_now = ensure_prague_dt(now)
    drain_win = settings.get("agy_drain_window", "22:00-08:00")
    active_win = settings.get("agy_active_window", "08:00-22:00")
    in_active = is_within_time_window(active_win, now=local_now)
    manual = settings.get("drain_trigger_requested", "0") == "1"
    can_drain = manual or is_within_time_window(drain_win, now=local_now)
    reason = "manual_drain_trigger" if manual else ("offline_off_hours" if can_drain else "offline_active_hours_protected")
    empty_pool = lambda pool, model: {
        "pool": pool,
        "model": model,
        "has_telemetry": False,
        "weekly_pct": None,
        "weekly_reset": "",
        "hours_to_weekly_reset": 168.0,
        "five_hour_pct": None,
        "five_hour_reset": "",
        "is_5h_active": False,
        "hours_to_5h_reset": 0.0,
        "remaining_5h_windows": 33.6,
        "user_linear_reserve_pct": 0.0,
        "effective_weekly_reserve_pct": 0.0,
        "weekly_surplus_pct": 0.0,
        "required_burn_per_5h_pct": 0.0,
        "min_5h_floor_pct": 30 if in_active else 0,
        "can_run_immediate": True,
        "can_drain": can_drain,
        "reason": reason,
        "urgency_score": 10.0 if can_drain else 0.0,
    }
    return {
        "agy": {
            "installed": False,
            "binary_path": "",
            "version": "",
            "home_dir": "",
            "has_auth_state": False,
            "usage": {
                "gemini_weekly_pct": None,
                "gemini_weekly_reset": "",
                "gemini_5h_pct": None,
                "gemini_5h_reset": "",
                "claude_weekly_pct": None,
                "claude_weekly_reset": "",
                "claude_5h_pct": None,
                "claude_5h_reset": "",
                "raw_rows": [],
            },
        },
        "usage": {
            "gemini_weekly_pct": None,
            "gemini_weekly_reset": "",
            "gemini_5h_pct": None,
            "gemini_5h_reset": "",
            "claude_weekly_pct": None,
            "claude_weekly_reset": "",
            "claude_5h_pct": None,
            "claude_5h_reset": "",
            "raw_rows": [],
        },
        "settings": dict(settings),
        "schedule": {
            "now_iso": local_now.isoformat(),
            "in_active_window": in_active,
            "can_drain": can_drain,
            "recommended_drain_pool": "gemini",
            "recommended_drain_model": "gemini-4-neon-high",
            "recommended_immediate_model": "gemini-4-neon-high",
            "reason": reason,
            "is_anchor_trigger": False,
            "pools": {
                "gemini": empty_pool("gemini", "gemini-4-neon-high"),
                "claude": empty_pool("claude", "claude-sonnet-5-5-high"),
            },
        },
        "active_lease": None,
    }


class QuotaClient:
    """HTTP client talking to central `agy-quota` service."""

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
            return {"granted": True, "lease": None, "recommended_pool": "gemini", "reason": "offline_no_quota_svc"}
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
