"""SQLite WAL state store for agy-quota settings and mutual-exclusion worker leases."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.quota import (
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_NIGHT_WINDOW,
    invert_time_window,
    parse_iso_utc as parse_utc_iso,
    parse_window_endpoints,
)


def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso(dt: datetime | None = None) -> str:
    return (dt or utc_now_dt()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_default_quota_settings(
    default_gemini_model: str | None = None,
    default_claude_model: str | None = None,
) -> dict[str, str]:
    gem = (
        (default_gemini_model if default_gemini_model is not None else os.environ.get("AGY_DEFAULT_GEMINI_MODEL", ""))
        .strip()
        or DEFAULT_GEMINI_MODEL
    )
    cld = (
        (default_claude_model if default_claude_model is not None else os.environ.get("AGY_DEFAULT_CLAUDE_MODEL", ""))
        .strip()
        or DEFAULT_CLAUDE_MODEL
    )
    return {
        "agy_night_window": DEFAULT_NIGHT_WINDOW,
        "agy_pool_mode": "auto",
        "drain_trigger_requested": "0",
        "agy_gemini_model": gem,
        "agy_gemini_day_protect_5h": "1",
        "agy_gemini_day_5h_reserve_pct": "30",
        "agy_gemini_night_drain_enabled": "1",
        "agy_gemini_weekly_pct_per_day": "20",
        "agy_gemini_weekly_anchor_time": "",
        "agy_claude_model": cld,
        "agy_claude_day_protect_5h": "1",
        "agy_claude_day_5h_reserve_pct": "30",
        "agy_claude_night_drain_enabled": "1",
        "agy_claude_weekly_pct_per_day": "20",
        "agy_claude_weekly_anchor_time": "",
    }


DEFAULT_QUOTA_SETTINGS: dict[str, str] = build_default_quota_settings()


class QuotaStore:
    """Thread-safe and process-safe SQLite WAL store for quota settings and worker leases."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        default_gemini_model: str | None = None,
        default_claude_model: str | None = None,
    ):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_settings = build_default_quota_settings(
            default_gemini_model=default_gemini_model,
            default_claude_model=default_claude_model,
        )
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

    def _migrate_legacy_settings(self, conn: sqlite3.Connection, now: str) -> None:
        """Non-destructively migrate legacy quota.db settings keys (keeps old rows for rollback)."""
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        existing = {str(r["key"]): str(r["value"]) for r in rows}
        migrated: dict[str, str] = {}

        if "agy_night_window" not in existing:
            legacy_drain = existing.get("agy_drain_window", "").strip()
            legacy_active = existing.get("agy_active_window", "").strip()
            if parse_window_endpoints(legacy_drain) is not None:
                migrated["agy_night_window"] = legacy_drain
            else:
                inv = invert_time_window(legacy_active)
                if inv and parse_window_endpoints(inv) is not None:
                    migrated["agy_night_window"] = inv

        legacy_model = existing.get("agy_model", "").strip()
        legacy_model_low = legacy_model.lower()
        if "agy_gemini_model" not in existing and legacy_model and "gemini" in legacy_model_low:
            migrated["agy_gemini_model"] = legacy_model
        if "agy_claude_model" not in existing and legacy_model and "claude" in legacy_model_low:
            migrated["agy_claude_model"] = legacy_model

        legacy_reserve = existing.get("agy_daytime_5h_reserve_pct", "").strip()
        if legacy_reserve:
            if "agy_gemini_day_5h_reserve_pct" not in existing:
                migrated["agy_gemini_day_5h_reserve_pct"] = legacy_reserve
            if "agy_claude_day_5h_reserve_pct" not in existing:
                migrated["agy_claude_day_5h_reserve_pct"] = legacy_reserve

        for k, v in migrated.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                (k, v, now),
            )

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
                    model TEXT NOT NULL DEFAULT '',
                    job_ref TEXT NOT NULL DEFAULT '',
                    acquired_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(active_lease)").fetchall()}
            if "model" not in cols:
                conn.execute("ALTER TABLE active_lease ADD COLUMN model TEXT NOT NULL DEFAULT ''")

            self._migrate_legacy_settings(conn, now)
            for k, v in self.default_settings.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    def get_all_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        merged = dict(self.default_settings)
        for row in rows:
            key = str(row["key"])
            if key in self.default_settings:
                merged[key] = str(row["value"])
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
        model: str = "",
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
                    (slot, lease_id, consumer, tier, pool, model, job_ref, acquired_at, heartbeat_at, expires_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (lease_id, consumer, int(tier), pool, model, job_ref, now_iso, now_iso, exp_iso),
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
