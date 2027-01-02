"""SQLite WAL storage for GitOps Evolver jobs, system proposals, deploy logs, and settings."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_iso(raw: str) -> datetime | None:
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


RECOVERY_REQUEUE_MARKER = "[recovery] requeued:"
RECOVERY_FAIL_MARKER = "[recovery] failed:"

DEFAULT_EVOLVER_SETTINGS: dict[str, str] = {
    "sandbox_enabled": "1",
    "sandbox_cooldown_hours": "18",
    "sandbox_max_pending": "2",
    "default_provider": "agy",
    "gemini_model": "gemini-2.5-pro",
    "claude_model": "claude-3-7-sonnet-latest",
    "default_target": "study-hub",
}


class EvolverDatabase:
    """Thread-safe and process-safe SQLite WAL store for GitOps Evolver."""

    def __init__(self, db_path: Path | str, default_provider: str = "agy"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_provider = default_provider
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA foreign_keys=ON;")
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
                CREATE TABLE IF NOT EXISTS evolver_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    job_type TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT 'study-hub',
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT 'agy',
                    schedule_mode TEXT NOT NULL DEFAULT 'drain',
                    rework_proposal_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'queued',
                    logs TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    result_summary TEXT NOT NULL DEFAULT '',
                    quota_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    targets_json TEXT NOT NULL DEFAULT '[]'
                );

                CREATE INDEX IF NOT EXISTS idx_evolver_jobs_status
                    ON evolver_jobs(status, schedule_mode, created_at);

                CREATE TABLE IF NOT EXISTS proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER REFERENCES evolver_jobs(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT 'study-hub',
                    scope TEXT NOT NULL,
                    title TEXT NOT NULL,
                    rationale TEXT NOT NULL DEFAULT '',
                    files_json TEXT NOT NULL,
                    unified_diff TEXT NOT NULL,
                    test_output TEXT NOT NULL DEFAULT '',
                    feedback TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    branch_name TEXT NOT NULL DEFAULT '',
                    commit_message TEXT NOT NULL DEFAULT '',
                    push_status TEXT NOT NULL DEFAULT '',
                    vault_applied_commit TEXT NOT NULL DEFAULT '',
                    stacks_applied_commit TEXT NOT NULL DEFAULT '',
                    deploy_status TEXT NOT NULL DEFAULT '',
                    deploy_logs TEXT NOT NULL DEFAULT '',
                    applied_commits_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_proposals_status
                    ON proposals(status, created_at);

                CREATE TABLE IF NOT EXISTS deploy_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proposal_id INTEGER REFERENCES proposals(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    stack TEXT NOT NULL,
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    previous_commit TEXT NOT NULL DEFAULT '',
                    deployed_commit TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    logs TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            defaults = dict(DEFAULT_EVOLVER_SETTINGS)
            defaults["default_provider"] = self.default_provider
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(evolver_jobs)").fetchall()}
            if "quota_snapshot_json" not in cols:
                conn.execute("ALTER TABLE evolver_jobs ADD COLUMN quota_snapshot_json TEXT NOT NULL DEFAULT '{}'")
            if "targets_json" not in cols:
                conn.execute("ALTER TABLE evolver_jobs ADD COLUMN targets_json TEXT NOT NULL DEFAULT '[]'")
            pcols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(proposals)").fetchall()}
            if "applied_commits_json" not in pcols:
                conn.execute("ALTER TABLE proposals ADD COLUMN applied_commits_json TEXT NOT NULL DEFAULT '{}'")

    # ---- Settings ----
    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def get_all_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        merged = dict(DEFAULT_EVOLVER_SETTINGS)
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

    # ---- Jobs ----
    @staticmethod
    def _row_to_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            parsed = json.loads(d.get("targets_json") or "[]")
            targets = [str(t).strip() for t in parsed if str(t).strip()] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            targets = []
        if not targets and d.get("target"):
            targets = [str(d["target"])]
        d["targets"] = targets
        return d

    def create_job(
        self,
        *,
        job_type: str,
        target: str,
        title: str,
        prompt: str,
        provider: str = "agy",
        schedule_mode: str = "drain",
        rework_proposal_id: int | None = None,
        targets: list[str] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        target_list = [str(t).strip() for t in (targets or []) if str(t).strip()] or [target]
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO evolver_jobs (
                    created_at, updated_at, job_type, target, title, prompt,
                    provider, schedule_mode, rework_proposal_id, status, targets_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)
                """,
                (
                    now,
                    now,
                    job_type,
                    target,
                    title,
                    prompt,
                    provider,
                    schedule_mode,
                    rework_proposal_id,
                    json.dumps(target_list, ensure_ascii=False),
                ),
            )
            job_id = int(cur.lastrowid)
        job = self.get_job(job_id)
        assert job is not None
        return job

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM evolver_jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM evolver_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_job(r) for r in rows if r is not None]

    def list_queued_jobs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM evolver_jobs
                WHERE status = 'queued'
                ORDER BY CASE WHEN schedule_mode = 'immediate' THEN 0 ELSE 1 END, id ASC
                """
            ).fetchall()
        return [self._row_to_job(r) for r in rows if r is not None]

    def list_active_jobs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evolver_jobs WHERE status IN ('queued', 'running') ORDER BY id ASC"
            ).fetchall()
        return [self._row_to_job(r) for r in rows if r is not None]

    def claim_job(self, job_id: int) -> bool:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE evolver_jobs SET status = 'running', updated_at = ? WHERE id = ? AND status = 'queued'",
                (now, job_id),
            )
            return cur.rowcount == 1

    def append_job_log(self, job_id: int, line: str) -> None:
        now = utc_now_iso()
        stamped = f"[{now}] {line.rstrip()}\n"
        with self._connect() as conn:
            conn.execute(
                "UPDATE evolver_jobs SET logs = logs || ?, updated_at = ? WHERE id = ?",
                (stamped, now, job_id),
            )

    def update_job(self, job_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_job(job_id)
        if "quota_snapshot" in fields:
            fields["quota_snapshot_json"] = json.dumps(fields.pop("quota_snapshot"), ensure_ascii=False)
        allowed = {"status", "error_message", "result_summary", "provider", "schedule_mode", "quota_snapshot_json"}
        cols = [k for k in fields if k in allowed]
        if not cols:
            return self.get_job(job_id)
        now = utc_now_iso()
        sets = ", ".join(f"{c} = ?" for c in cols) + ", updated_at = ?"
        vals = [fields[c] for c in cols] + [now, job_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE evolver_jobs SET {sets} WHERE id = ?", vals)
        return self.get_job(job_id)

    def retry_job(self, job_id: int) -> dict[str, Any] | None:
        return self.update_job(job_id, status="queued", schedule_mode="immediate", error_message="")

    def revive_paused_quota_jobs(
        self,
        *,
        current_usage: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> list[int]:
        """Re-queue `paused_quota` jobs once a 5h/weekly reset passes or pool quota recovers."""
        now_dt = now_utc or datetime.now(timezone.utc)
        usage = current_usage or {}
        revived: list[int] = []
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM evolver_jobs WHERE status = 'paused_quota' ORDER BY id ASC").fetchall()
            for row in rows:
                try:
                    snap = json.loads(str(row["quota_snapshot_json"] or "{}"))
                except json.JSONDecodeError:
                    snap = {}
                should_revive = False
                for key in ("gemini_5h_reset", "gemini_weekly_reset", "claude_5h_reset", "claude_weekly_reset"):
                    old_reset = str(snap.get(key) or "").strip()
                    new_reset = str(usage.get(key) or "").strip()
                    if old_reset and new_reset and new_reset != old_reset:
                        should_revive = True
                        break
                    dt_reset = _parse_utc_iso(old_reset)
                    if dt_reset is not None and now_dt >= dt_reset:
                        should_revive = True
                        break
                if not should_revive:
                    for pool in ("gemini", "claude"):
                        pct_5h = usage.get(f"{pool}_5h_pct")
                        pct_wk = usage.get(f"{pool}_weekly_pct")
                        if (
                            isinstance(pct_5h, (int, float))
                            and pct_5h >= 5
                            and (pct_wk is None or (isinstance(pct_wk, (int, float)) and pct_wk >= 5))
                        ):
                            paused_dt = _parse_utc_iso(str(snap.get("paused_at") or row["updated_at"]))
                            if paused_dt is None or (now_dt - paused_dt).total_seconds() >= 900:
                                should_revive = True
                                break
                if should_revive:
                    jid = int(row["id"])
                    now_iso = utc_now_iso()
                    conn.execute(
                        "UPDATE evolver_jobs SET status = 'queued', error_message = '', updated_at = ? WHERE id = ?",
                        (now_iso, jid),
                    )
                    revived.append(jid)
        return revived

    def recover_orphaned_running_jobs(self, *, max_recoveries: int = 2) -> dict[str, list[int]]:
        """Re-queue jobs stranded in `running` by a previous worker restart (startup only)."""
        now = utc_now_iso()
        result: dict[str, list[int]] = {"requeued": [], "failed": []}
        limit = max(0, int(max_recoveries))
        with self._connect() as conn:
            rows = conn.execute("SELECT id, logs FROM evolver_jobs WHERE status = 'running' ORDER BY id ASC").fetchall()
            for row in rows:
                job_id = int(row["id"])
                logs_text = str(row["logs"] or "")
                last_fail_idx = logs_text.rfind(RECOVERY_FAIL_MARKER)
                recent_logs = (
                    logs_text[last_fail_idx + len(RECOVERY_FAIL_MARKER) :] if last_fail_idx != -1 else logs_text
                )
                prior = recent_logs.count(RECOVERY_REQUEUE_MARKER)
                if prior >= limit:
                    msg = f"Interrupted {prior + 1} times by worker restarts; giving up."
                    cur = conn.execute(
                        "UPDATE evolver_jobs SET status = 'failed', error_message = ?, "
                        "logs = logs || ?, updated_at = ? WHERE id = ? AND status = 'running'",
                        (msg, f"[{now}] {RECOVERY_FAIL_MARKER} {msg}\n", now, job_id),
                    )
                    if cur.rowcount == 1:
                        result["failed"].append(job_id)
                else:
                    cur = conn.execute(
                        "UPDATE evolver_jobs SET status = 'queued', error_message = '', "
                        "logs = logs || ?, updated_at = ? WHERE id = ? AND status = 'running'",
                        (
                            f"[{now}] {RECOVERY_REQUEUE_MARKER} Worker restarted while job was running; "
                            f"re-queued (attempt {prior + 1}/{limit}).\n",
                            now,
                            job_id,
                        ),
                    )
                    if cur.rowcount == 1:
                        result["requeued"].append(job_id)
        return result

    def last_sandbox_job_time(self) -> datetime | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT created_at FROM evolver_jobs
                WHERE job_type = 'auto_system_improve' AND status IN ('completed', 'running', 'queued')
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        return _parse_utc_iso(str(row["created_at"])) if row else None

    # ---- Proposals ----
    @staticmethod
    def _row_to_proposal(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["files"] = json.loads(d.get("files_json") or "[]")
        except json.JSONDecodeError:
            d["files"] = []
        try:
            parsed_commits = json.loads(d.get("applied_commits_json") or "{}")
            d["applied_commits"] = parsed_commits if isinstance(parsed_commits, dict) else {}
        except json.JSONDecodeError:
            d["applied_commits"] = {}
        return d

    def create_proposal(
        self,
        *,
        job_id: int | None,
        target: str,
        scope: str,
        title: str,
        rationale: str,
        files: list[dict[str, Any]],
        unified_diff: str,
        test_output: str = "",
        status: str = "pending",
        branch_name: str = "",
        commit_message: str = "",
        push_status: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO proposals (
                    job_id, created_at, updated_at, target, scope, title, rationale,
                    files_json, unified_diff, test_output, status, branch_name, commit_message, push_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    now,
                    now,
                    target,
                    scope,
                    title,
                    rationale,
                    json.dumps(files, ensure_ascii=False),
                    unified_diff,
                    test_output,
                    status,
                    branch_name,
                    commit_message,
                    push_status,
                ),
            )
            pid = int(cur.lastrowid)
        prop = self.get_proposal(pid)
        assert prop is not None
        return prop

    def get_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        return self._row_to_proposal(row)

    def list_proposals(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM proposals WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_proposal(r) for r in rows if r is not None]

    def update_proposal(self, proposal_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_proposal(proposal_id)
        if "files" in fields:
            fields["files_json"] = json.dumps(fields.pop("files"), ensure_ascii=False)
        if "applied_commits" in fields:
            fields["applied_commits_json"] = json.dumps(fields.pop("applied_commits"), ensure_ascii=False)
        allowed = {
            "job_id",
            "target",
            "scope",
            "title",
            "rationale",
            "files_json",
            "unified_diff",
            "test_output",
            "feedback",
            "status",
            "branch_name",
            "commit_message",
            "push_status",
            "vault_applied_commit",
            "stacks_applied_commit",
            "applied_commits_json",
            "deploy_status",
            "deploy_logs",
        }
        cols = [k for k in fields if k in allowed]
        if not cols:
            return self.get_proposal(proposal_id)
        now = utc_now_iso()
        sets = ", ".join(f"{c} = ?" for c in cols) + ", updated_at = ?"
        vals = [fields[c] for c in cols] + [now, proposal_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE proposals SET {sets} WHERE id = ?", vals)
        return self.get_proposal(proposal_id)

    # ---- Deploy History ----
    def record_deploy(
        self,
        *,
        proposal_id: int | None,
        stack: str,
        action: str,
        status: str,
        previous_commit: str = "",
        deployed_commit: str = "",
        reason: str = "",
        logs: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO deploy_history (
                    proposal_id, created_at, stack, action, status,
                    previous_commit, deployed_commit, reason, logs
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (proposal_id, now, stack, action, status, previous_commit, deployed_commit, reason, logs),
            )
            did = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM deploy_history WHERE id = ?", (did,)).fetchone()
        return dict(row) if row else {}

    def list_deploys(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM deploy_history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
