"""SQLite WAL state store for agy-quota settings and mutual-exclusion worker leases."""

from __future__ import annotations

import contextlib
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso(dt: datetime | None = None) -> str:
    return (dt or utc_now_dt()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


DEFAULT_QUOTA_SETTINGS: dict[str, str] = {
    "agy_active_window": "08:00-22:00",
    "agy_drain_window": "22:00-08:00",
    "agy_daytime_5h_reserve_pct": "30",
    "agy_5h_reset_anchor": "09:00",
    "agy_5h_anchor_idle_action": "review",
    "agy_pre_reset_5h_minutes": "60",
    "agy_pre_reset_5h_floor_pct": "15",
    "agy_weekly_daily_reserve_pct": "7",
    "agy_weekly_extra_buffer_days": "1.0",
    "agy_weekly_burn_per_5h_pct": "22",
    "agy_pre_reset_weekly_minutes": "120",
    "agy_conserve_claude": "0",
    "agy_model": "auto",
    "drain_trigger_requested": "0",
}


class QuotaStore:
    """Thread-safe and process-safe SQLite WAL store for quota settings and worker leases."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None if immediate else "",
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=15000;")
            if immediate:
                conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS active_lease (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    lease_id TEXT NOT NULL,
                    consumer TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    pool TEXT NOT NULL DEFAULT '',
                    job_ref TEXT NOT NULL DEFAULT '',
                    acquired_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                """
            )
            for k, v in DEFAULT_QUOTA_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    def get_all_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        merged = dict(DEFAULT_QUOTA_SETTINGS)
        for row in rows:
            merged[str(row["key"])] = str(row["value"])
        return merged

    def set_settings_bulk(self, updates: dict[str, str]) -> dict[str, str]:
        if not updates:
            return self.get_all_settings()
        now = utc_now_iso()
        with self._connect() as conn:
            for k, v in updates.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (str(k), str(v), now),
                )
        return self.get_all_settings()

    def get_active_lease(self, now: datetime | None = None) -> dict[str, Any] | None:
        now_dt = now.astimezone(timezone.utc) if now else utc_now_dt()
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM active_lease WHERE slot = 1").fetchone()
            if row is None:
                return None
            exp = parse_utc_iso(str(row["expires_at"]))
            if exp is not None and exp <= now_dt:
                conn.execute("DELETE FROM active_lease WHERE slot = 1")
                return None
            return dict(row)

    def acquire_lease(
        self,
        *,
        consumer: str,
        tier: int,
        pool: str = "",
        job_ref: str = "",
        ttl_sec: int = 900,
        now: datetime | None = None,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        """Atomically acquire the exclusive agy execution lease if unoccupied or expired."""
        now_dt = now.astimezone(timezone.utc) if now else utc_now_dt()
        ttl = max(30, min(7200, int(ttl_sec)))
        now_iso = utc_now_iso(now_dt)
        exp_iso = utc_now_iso(now_dt + timedelta(seconds=ttl))

        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM active_lease WHERE slot = 1").fetchone()
            if row is not None:
                exp = parse_utc_iso(str(row["expires_at"]))
                if exp is not None and exp <= now_dt:
                    conn.execute("DELETE FROM active_lease WHERE slot = 1")
                    row = None
                else:
                    return (
                        False,
                        dict(row),
                        f"lease_held_by_{row['consumer']}_tier_{row['tier']}",
                    )

            lease_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO active_lease
                    (slot, lease_id, consumer, tier, pool, job_ref, acquired_at, heartbeat_at, expires_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (lease_id, consumer, int(tier), pool, job_ref, now_iso, now_iso, exp_iso),
            )
            created = conn.execute("SELECT * FROM active_lease WHERE slot = 1").fetchone()
            return True, dict(created) if created else None, "granted"

    def heartbeat_lease(
        self,
        lease_id: str,
        *,
        ttl_sec: int = 900,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_dt = now.astimezone(timezone.utc) if now else utc_now_dt()
        ttl = max(30, min(7200, int(ttl_sec)))
        now_iso = utc_now_iso(now_dt)
        exp_iso = utc_now_iso(now_dt + timedelta(seconds=ttl))

        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM active_lease WHERE slot = 1 AND lease_id = ?",
                (lease_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE active_lease SET heartbeat_at = ?, expires_at = ? WHERE slot = 1 AND lease_id = ?",
                (now_iso, exp_iso, lease_id),
            )
            updated = conn.execute("SELECT * FROM active_lease WHERE slot = 1").fetchone()
            return dict(updated) if updated else None

    def release_lease(self, lease_id: str) -> bool:
        with self._connect(immediate=True) as conn:
            cur = conn.execute(
                "DELETE FROM active_lease WHERE slot = 1 AND lease_id = ?",
                (lease_id,),
            )
            return cur.rowcount > 0
