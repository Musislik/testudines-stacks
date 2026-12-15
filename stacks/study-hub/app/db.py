"""SQLite WAL storage for Study Hub jobs, pending diffs, note audits, system proposals, and settings."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{10}_")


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


class StudyDatabase:
    """Thread-safe SQLite store (WAL mode) for jobs, diffs, audits, system proposals, and settings."""

    def __init__(
        self,
        db_path: Path | str,
        default_provider: str = "agy",
        default_drain_window: str = "22:00-08:00",
    ):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_provider = default_provider
        self.default_drain_window = default_drain_window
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
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    job_type TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    schedule_mode TEXT NOT NULL DEFAULT 'immediate',
                    allow_api_fallback INTEGER NOT NULL DEFAULT 0,
                    attachment_path TEXT NOT NULL DEFAULT '',
                    attachment_paths_json TEXT NOT NULL DEFAULT '[]',
                    target_path TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    logs TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    result_summary TEXT NOT NULL DEFAULT '',
                    created_files_json TEXT NOT NULL DEFAULT '[]',
                    quota_snapshot_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_status_mode
                    ON jobs(status, schedule_mode, created_at);

                CREATE TABLE IF NOT EXISTS pending_diffs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    original_content TEXT NOT NULL,
                    proposed_content TEXT NOT NULL,
                    unified_diff TEXT NOT NULL,
                    auditor_notes TEXT NOT NULL DEFAULT '',
                    feedback TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending'
                );

                CREATE INDEX IF NOT EXISTS idx_diffs_status_created
                    ON pending_diffs(status, created_at);

                CREATE TABLE IF NOT EXISTS note_reviews (
                    file_path TEXT NOT NULL,
                    section_heading TEXT NOT NULL DEFAULT '',
                    file_sha256 TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL,
                    outcome TEXT NOT NULL DEFAULT 'clean',
                    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
                    PRIMARY KEY (file_path, section_heading)
                );

                CREATE TABLE IF NOT EXISTS inbox_triages (
                    file_path TEXT PRIMARY KEY,
                    file_sha256 TEXT NOT NULL,
                    triaged_at TEXT NOT NULL,
                    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS system_proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    title TEXT NOT NULL,
                    rationale TEXT NOT NULL DEFAULT '',
                    files_json TEXT NOT NULL,
                    unified_diff TEXT NOT NULL,
                    test_output TEXT NOT NULL DEFAULT '',
                    feedback TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    applied_commit TEXT NOT NULL DEFAULT '',
                    overlay_release_id TEXT NOT NULL DEFAULT '',
                    patch_path TEXT NOT NULL DEFAULT '',
                    branch_name TEXT NOT NULL DEFAULT '',
                    commit_message TEXT NOT NULL DEFAULT '',
                    push_status TEXT NOT NULL DEFAULT '',
                    hub_applied_commit TEXT NOT NULL DEFAULT '',
                    pending_hub_merge INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_proposals_status_created
                    ON system_proposals(status, created_at);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "attachment_paths_json" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN attachment_paths_json TEXT NOT NULL DEFAULT '[]'")
            if "quota_snapshot_json" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN quota_snapshot_json TEXT NOT NULL DEFAULT '{}'")

            prop_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(system_proposals)").fetchall()}
            for col_name, ddl in (
                ("branch_name", "TEXT NOT NULL DEFAULT ''"),
                ("commit_message", "TEXT NOT NULL DEFAULT ''"),
                ("push_status", "TEXT NOT NULL DEFAULT ''"),
                ("hub_applied_commit", "TEXT NOT NULL DEFAULT ''"),
                ("pending_hub_merge", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in prop_cols:
                    conn.execute(f"ALTER TABLE system_proposals ADD COLUMN {col_name} {ddl}")

            defaults = {
                "default_provider": self.default_provider,
                "agy_model": "auto",
                "agy_drain_window": self.default_drain_window,
                "agy_active_window": "08:00-22:00",
                "agy_daytime_5h_reserve_pct": "30",
                "agy_5h_reset_anchor": "09:00",
                "agy_5h_anchor_idle_action": "review",
                "agy_pre_reset_5h_minutes": "60",
                "agy_pre_reset_5h_floor_pct": "15",
                "agy_weekly_daily_reserve_pct": "7.0",
                "agy_weekly_extra_buffer_days": "1.0",
                "agy_weekly_burn_per_5h_pct": "22.0",
                "agy_pre_reset_weekly_minutes": "120",
                "agy_conserve_claude": "0",
                "auto_idle_enabled": "1",
                "active_subjects": "*",
                "sandbox_enabled": "1",
                "sandbox_window": "19:00-06:00",
                "sandbox_cooldown_hours": "18",
                "sandbox_max_pending": "2",
                "gemini_model": "gemini-2.5-pro",
                "claude_model": "claude-3-7-sonnet-latest",
                "drain_trigger_requested": "0",
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        if "created_files_json" in d:
            try:
                d["created_files"] = json.loads(d["created_files_json"])
            except json.JSONDecodeError:
                d["created_files"] = []
        if "quota_snapshot_json" in d:
            try:
                d["quota_snapshot"] = json.loads(d["quota_snapshot_json"])
            except json.JSONDecodeError:
                d["quota_snapshot"] = {}
        if "files_json" in d:
            try:
                d["files"] = json.loads(d["files_json"])
            except json.JSONDecodeError:
                d["files"] = []
        if "attachment_paths_json" in d or "attachment_path" in d:
            att_list: list[str] = []
            raw_json = d.get("attachment_paths_json", "[]")
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, list):
                    att_list = [str(p).strip() for p in parsed if str(p).strip()]
            except json.JSONDecodeError:
                att_list = []
            if not att_list and str(d.get("attachment_path") or "").strip():
                att_list = [str(d["attachment_path"]).strip()]
            d["attachment_paths"] = att_list
            d["attachment_names"] = [
                _UPLOAD_PREFIX_RE.sub("", Path(p).name) for p in att_list
            ]
        return d

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def set_settings_bulk(self, updates: dict[str, str]) -> None:
        if not updates:
            return
        now = utc_now_iso()
        with self._connect() as conn:
            for key, value in updates.items():
                conn.execute(
                    """
                    INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (key, value, now),
                )

    def get_all_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def create_job(
        self,
        *,
        job_type: str,
        subject: str,
        title: str,
        prompt: str,
        provider: str = "agy",
        schedule_mode: str = "immediate",
        allow_api_fallback: bool = False,
        attachment_path: str = "",
        attachment_paths: list[str] | None = None,
        target_path: str = "",
        status: str = "queued",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        raw_list: list[str] = []
        if attachment_path and attachment_path.strip():
            raw_list.append(attachment_path.strip())
        for item in attachment_paths or []:
            if str(item).strip():
                raw_list.append(str(item).strip())
        norm_paths = list(dict.fromkeys(raw_list))
        primary_attachment = norm_paths[0] if norm_paths else ""
        attachments_json = json.dumps(norm_paths)

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs(
                    created_at, updated_at, job_type, subject, title, prompt,
                    provider, schedule_mode, allow_api_fallback,
                    attachment_path, attachment_paths_json, target_path, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    now,
                    job_type,
                    subject.strip(),
                    title.strip(),
                    prompt,
                    provider.strip(),
                    schedule_mode.strip(),
                    1 if allow_api_fallback else 0,
                    primary_attachment,
                    attachments_json,
                    target_path,
                    status,
                ),
            )
            job_id = int(cur.lastrowid)
        job = self.get_job(job_id)
        assert job is not None
        return job

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_dict(row)

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [d for r in rows if (d := self._row_to_dict(r)) is not None]

    def list_queued_jobs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' ORDER BY id ASC"
            ).fetchall()
            return [d for r in rows if (d := self._row_to_dict(r)) is not None]

    def list_active_jobs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY id ASC"
            ).fetchall()
            return [d for r in rows if (d := self._row_to_dict(r)) is not None]

    def claim_job(self, job_id: int) -> bool:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ? AND status = 'queued'",
                (now, job_id),
            )
            return cur.rowcount == 1

    def append_job_log(self, job_id: int, line: str) -> None:
        now = utc_now_iso()
        chunk = line.rstrip("\n") + "\n"
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET logs = logs || ?, updated_at = ? WHERE id = ?",
                (chunk, now, job_id),
            )

    def update_job(
        self,
        job_id: int,
        *,
        status: str | None = None,
        provider: str | None = None,
        schedule_mode: str | None = None,
        error_message: str | None = None,
        result_summary: str | None = None,
        created_files: list[str] | None = None,
        quota_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [utc_now_iso()]
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if provider is not None:
            fields.append("provider = ?")
            params.append(provider)
        if schedule_mode is not None:
            fields.append("schedule_mode = ?")
            params.append(schedule_mode)
        if error_message is not None:
            fields.append("error_message = ?")
            params.append(error_message)
        if result_summary is not None:
            fields.append("result_summary = ?")
            params.append(result_summary)
        if created_files is not None:
            fields.append("created_files_json = ?")
            params.append(json.dumps(created_files))
        if quota_snapshot is not None:
            fields.append("quota_snapshot_json = ?")
            params.append(json.dumps(quota_snapshot))
        params.append(job_id)

        with self._connect() as conn:
            conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_job(job_id)

    def promote_drain_jobs(self) -> int:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'queued', schedule_mode = 'immediate', updated_at = ?
                WHERE (status = 'queued' AND schedule_mode = 'drain')
                   OR (status = 'paused_quota')
                """,
                (now,),
            )
            return int(cur.rowcount)

    def revive_paused_quota_jobs(
        self,
        *,
        current_usage: dict[str, Any],
        now_utc: datetime | None = None,
        cooldown_minutes: int = 15,
    ) -> int:
        """
        Automatically re-queue `paused_quota` jobs when either:
        - A quota reset timestamp recorded at pause time has elapsed / changed, OR
        - Cooldown elapsed and at least one agy pool reports >= 5% headroom.
        """
        ref_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_str = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")

        g_ok = (current_usage.get("gemini_5h_pct") or 0) >= 5 and (current_usage.get("gemini_weekly_pct") or 0) >= 5
        c_ok = (current_usage.get("claude_5h_pct") or 0) >= 5 and (current_usage.get("claude_weekly_pct") or 0) >= 5
        has_live_headroom = g_ok or c_ok
        if not has_live_headroom:
            return 0

        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status = 'paused_quota' ORDER BY id ASC").fetchall()
            revived = 0
            for row in rows:
                job = self._row_to_dict(row)
                if not job:
                    continue
                snap = job.get("quota_snapshot") or {}
                paused_at = _parse_utc_iso(str(snap.get("paused_at") or job.get("updated_at") or ""))

                reset_occurred = False
                for key in ("gemini_5h_reset", "gemini_weekly_reset", "claude_5h_reset", "claude_weekly_reset"):
                    old_reset = str(snap.get(key) or "")
                    new_reset = str(current_usage.get(key) or "")
                    old_dt = _parse_utc_iso(old_reset)
                    if old_dt is not None and ref_now >= old_dt:
                        reset_occurred = True
                        break
                    if old_reset and old_reset != new_reset:
                        reset_occurred = True
                        break

                cooldown_passed = (
                    paused_at is None
                    or (ref_now - paused_at) >= timedelta(minutes=max(1, cooldown_minutes))
                )
                if reset_occurred or cooldown_passed:
                    conn.execute(
                        "UPDATE jobs SET status = 'queued', error_message = '', updated_at = ? WHERE id = ?",
                        (now_str, job["id"]),
                    )
                    revived += 1
            return revived

    def retry_job(self, job_id: int) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'queued', schedule_mode = 'immediate', error_message = '', updated_at = ?
                WHERE id = ? AND status IN ('paused_quota', 'failed')
                """,
                (now, job_id),
            )
        return self.get_job(job_id)

    # ------------------------------------------------------------------
    # Note Audit & Inbox Triage Tracking
    # ------------------------------------------------------------------
    def record_note_review(
        self,
        *,
        file_path: str,
        section_heading: str,
        file_sha256: str,
        subject: str,
        outcome: str,
        job_id: int | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO note_reviews(file_path, section_heading, file_sha256, subject, reviewed_at, outcome, job_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path, section_heading) DO UPDATE SET
                    file_sha256 = excluded.file_sha256,
                    subject = excluded.subject,
                    reviewed_at = excluded.reviewed_at,
                    outcome = excluded.outcome,
                    job_id = excluded.job_id
                """,
                (file_path, section_heading, file_sha256, subject, now, outcome, job_id),
            )

    def list_note_reviews(self) -> dict[tuple[str, str], dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM note_reviews").fetchall()
            return {(str(r["file_path"]), str(r["section_heading"])): dict(r) for r in rows}

    def record_inbox_triage(self, *, file_path: str, file_sha256: str, job_id: int | None = None) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO inbox_triages(file_path, file_sha256, triaged_at, job_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    file_sha256 = excluded.file_sha256,
                    triaged_at = excluded.triaged_at,
                    job_id = excluded.job_id
                """,
                (file_path, file_sha256, now, job_id),
            )

    def get_inbox_triages(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT file_path, file_sha256 FROM inbox_triages").fetchall()
            return {str(r["file_path"]): str(r["file_sha256"]) for r in rows}

    # ------------------------------------------------------------------
    # System Proposals (Sandboxed Note-System Improvements)
    # ------------------------------------------------------------------
    def create_proposal(
        self,
        *,
        job_id: int | None,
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
        hub_applied_commit: str = "",
        pending_hub_merge: int | bool = 0,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO system_proposals(
                    job_id, created_at, updated_at, scope, title, rationale,
                    files_json, unified_diff, test_output, status,
                    branch_name, commit_message, push_status, hub_applied_commit, pending_hub_merge
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    now,
                    now,
                    scope,
                    title.strip(),
                    rationale.strip(),
                    json.dumps(files, ensure_ascii=False),
                    unified_diff,
                    test_output,
                    status,
                    branch_name.strip(),
                    commit_message.strip(),
                    push_status.strip(),
                    hub_applied_commit.strip(),
                    int(bool(pending_hub_merge)),
                ),
            )
            prop_id = int(cur.lastrowid)
        prop = self.get_proposal(prop_id)
        assert prop is not None
        return prop

    def get_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM system_proposals WHERE id = ?", (proposal_id,)).fetchone()
            return self._row_to_dict(row)

    def list_proposals(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM system_proposals WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM system_proposals ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [d for r in rows if (d := self._row_to_dict(r)) is not None]

    def update_proposal(
        self,
        proposal_id: int,
        *,
        job_id: int | None = None,
        scope: str | None = None,
        title: str | None = None,
        rationale: str | None = None,
        files: list[dict[str, Any]] | None = None,
        unified_diff: str | None = None,
        test_output: str | None = None,
        feedback: str | None = None,
        status: str | None = None,
        applied_commit: str | None = None,
        overlay_release_id: str | None = None,
        patch_path: str | None = None,
        branch_name: str | None = None,
        commit_message: str | None = None,
        push_status: str | None = None,
        hub_applied_commit: str | None = None,
        pending_hub_merge: int | bool | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [utc_now_iso()]
        if job_id is not None:
            fields.append("job_id = ?")
            params.append(job_id)
        if scope is not None:
            fields.append("scope = ?")
            params.append(scope)
        if title is not None:
            fields.append("title = ?")
            params.append(title)
        if rationale is not None:
            fields.append("rationale = ?")
            params.append(rationale)
        if files is not None:
            fields.append("files_json = ?")
            params.append(json.dumps(files, ensure_ascii=False))
        if unified_diff is not None:
            fields.append("unified_diff = ?")
            params.append(unified_diff)
        if test_output is not None:
            fields.append("test_output = ?")
            params.append(test_output)
        if feedback is not None:
            fields.append("feedback = ?")
            params.append(feedback)
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if applied_commit is not None:
            fields.append("applied_commit = ?")
            params.append(applied_commit)
        if overlay_release_id is not None:
            fields.append("overlay_release_id = ?")
            params.append(overlay_release_id)
        if patch_path is not None:
            fields.append("patch_path = ?")
            params.append(patch_path)
        if branch_name is not None:
            fields.append("branch_name = ?")
            params.append(branch_name)
        if commit_message is not None:
            fields.append("commit_message = ?")
            params.append(commit_message)
        if push_status is not None:
            fields.append("push_status = ?")
            params.append(push_status)
        if hub_applied_commit is not None:
            fields.append("hub_applied_commit = ?")
            params.append(hub_applied_commit)
        if pending_hub_merge is not None:
            fields.append("pending_hub_merge = ?")
            params.append(int(bool(pending_hub_merge)))
        params.append(proposal_id)

        with self._connect() as conn:
            conn.execute(f"UPDATE system_proposals SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_proposal(proposal_id)

    def last_sandbox_job_time(self) -> datetime | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT created_at FROM jobs
                WHERE job_type = 'auto_system_improve'
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
            if not row:
                return None
            return _parse_utc_iso(str(row["created_at"]))

    # ------------------------------------------------------------------
    # Pending Diffs
    # ------------------------------------------------------------------
    def create_diff(
        self,
        *,
        job_id: int | None,
        file_path: str,
        original_content: str,
        proposed_content: str,
        unified_diff: str,
        auditor_notes: str = "",
        status: str = "pending",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO pending_diffs(
                    job_id, created_at, updated_at, file_path,
                    original_content, proposed_content, unified_diff,
                    auditor_notes, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    now,
                    now,
                    file_path,
                    original_content,
                    proposed_content,
                    unified_diff,
                    auditor_notes,
                    status,
                ),
            )
            diff_id = int(cur.lastrowid)
        diff = self.get_diff(diff_id)
        assert diff is not None
        return diff

    def get_diff(self, diff_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM pending_diffs WHERE id = ?", (diff_id,)).fetchone()
            return self._row_to_dict(row)

    def list_diffs(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM pending_diffs WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pending_diffs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [d for r in rows if (d := self._row_to_dict(r)) is not None]

    def update_diff(
        self,
        diff_id: int,
        *,
        status: str | None = None,
        proposed_content: str | None = None,
        unified_diff: str | None = None,
        auditor_notes: str | None = None,
        feedback: str | None = None,
        job_id: int | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [utc_now_iso()]
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if proposed_content is not None:
            fields.append("proposed_content = ?")
            params.append(proposed_content)
        if unified_diff is not None:
            fields.append("unified_diff = ?")
            params.append(unified_diff)
        if auditor_notes is not None:
            fields.append("auditor_notes = ?")
            params.append(auditor_notes)
        if feedback is not None:
            fields.append("feedback = ?")
            params.append(feedback)
        if job_id is not None:
            fields.append("job_id = ?")
            params.append(job_id)
        params.append(diff_id)

        with self._connect() as conn:
            conn.execute(f"UPDATE pending_diffs SET {', '.join(fields)} WHERE id = ?", params)
        return self.get_diff(diff_id)
