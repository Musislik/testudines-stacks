"""HTTP client for the central agy-quota micro-container."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class ActiveLeaseHandle:
    lease_id: str
    pool: str
    schedule: dict[str, Any]


class QuotaClient:
    """Talks to http://agy-quota:8090 for 2-horizon quota telemetry and exclusive worker leases."""

    def __init__(self, base_url: str | None = None, *, consumer: str = "evolver-worker", timeout: float = 10.0):
        self.base_url = (base_url or os.environ.get("AGY_QUOTA_URL", "http://agy-quota:8090")).rstrip("/")
        self.consumer = consumer
        self.timeout = timeout

    def get_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.get(f"{self.base_url}/api/quota/status", params={"force_refresh": str(force_refresh).lower()})
            resp.raise_for_status()
            return resp.json()

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(f"{self.base_url}/api/quota/settings", json=updates)
            resp.raise_for_status()
            return resp.json()

    def invalidate_cache(self) -> None:
        try:
            with httpx.Client(timeout=5.0) as client:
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
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(
                    f"{self.base_url}/api/lease/heartbeat",
                    json={"lease_id": lease_id, "ttl_sec": int(ttl_sec)},
                )
                return resp.status_code == 200
        except Exception:
            return False

    def release_lease(self, lease_id: str, *, invalidate_cache: bool = True) -> bool:
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(
                    f"{self.base_url}/api/lease/release",
                    json={"lease_id": lease_id, "invalidate_cache": invalidate_cache},
                )
                return resp.status_code == 200
        except Exception:
            return False


class LeaseKeeper:
    """Context manager that keeps an agy-quota lease alive via background heartbeats and releases on exit."""

    def __init__(self, client: QuotaClient, lease_id: str, *, ttl_sec: int = 900, interval_sec: float = 120.0):
        self.client = client
        self.lease_id = lease_id
        self.ttl_sec = ttl_sec
        self.interval_sec = interval_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "LeaseKeeper":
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
        self.client.release_lease(self.lease_id, invalidate_cache=True)
