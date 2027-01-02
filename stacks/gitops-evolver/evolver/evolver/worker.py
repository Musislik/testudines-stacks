"""Unprivileged GitOps Evolver background worker.

Runs inside `evolver-worker` container with ZERO `docker.sock` and ZERO Forgejo SSH keys.
Coordinates exclusively with `agy-quota-evolver:8090` (Account B) so it stays isolated
from `study-hub` (Account A) and respects user quota reserves.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from evolver.db import EvolverDatabase
from evolver.providers import (
    AgyCliProvider,
    ClaudeApiProvider,
    GeminiApiProvider,
    QuotaOrAuthError,
    ensure_agy_nosync_links,
)
from evolver.quota_client import LeaseKeeper, QuotaClient
from evolver.sandbox import SandboxManager
from evolver.targets import TargetRegistry

PRAGUE_TZ = ZoneInfo("Europe/Prague")
_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


def is_within_time_window(window_str: str, now: datetime | None = None) -> bool:
    m = _WINDOW_RE.match(window_str or "")
    if not m:
        return False
    start = time(int(m.group(1)) % 24, int(m.group(2)) % 60)
    end = time(int(m.group(3)) % 24, int(m.group(4)) % 60)
    local_now = (now.astimezone(PRAGUE_TZ) if now and now.tzinfo else (now.replace(tzinfo=PRAGUE_TZ) if now else datetime.now(PRAGUE_TZ)))
    current = local_now.time().replace(second=0, microsecond=0)
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end


class EvolverWorker:
    """Executes queued manual/rework proposals and Tier-3 autonomous evening proposals."""

    def __init__(
        self,
        *,
        db: EvolverDatabase,
        sandbox: SandboxManager,
        quota_client: QuotaClient | None = None,
        gemini_api_key: str = "",
        anthropic_api_key: str = "",
        providers_override: dict[str, Any] | None = None,
    ):
        self.db = db
        self.sandbox = sandbox
        self.quota_client = quota_client
        self.gemini_api_key = gemini_api_key.strip()
        self.anthropic_api_key = anthropic_api_key.strip()
        self.providers_override = providers_override or {}
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _get_provider(
        self,
        provider_name: str,
        preferred_pool: str | None = None,
        chosen_model: str | None = None,
    ) -> Any:
        if provider_name in self.providers_override:
            return self.providers_override[provider_name]
        if provider_name == "agy":
            model = (chosen_model or "").strip() or "gemini-pro-orchestrator-neon"
            return AgyCliProvider(
                model=model,
                preferred_pool=preferred_pool,
            )
        if provider_name == "gemini-api":
            return GeminiApiProvider(
                self.gemini_api_key or os.environ.get("GEMINI_API_KEY", ""),
                model=self.db.get_setting("gemini_model", "gemini-2.5-pro"),
            )
        if provider_name == "claude-api":
            return ClaudeApiProvider(
                self.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", ""),
                model=self.db.get_setting("claude_model", "claude-3-7-sonnet-latest"),
            )
        raise ValueError(f"Unsupported provider '{provider_name}'")

    def _can_spawn_autonomous(self, now: datetime | None = None) -> bool:
        settings = self.db.get_all_settings()
        if settings.get("sandbox_enabled", "1") != "1":
            return False
        if self.db.list_active_jobs():
            return False
        try:
            max_pending = max(1, int(settings.get("sandbox_max_pending", "2")))
        except ValueError:
            max_pending = 2
        open_props = [p for p in self.db.list_proposals(limit=50) if p["status"] in {"pending", "reworking"}]
        if len(open_props) >= max_pending:
            return False

        local_now = now.astimezone(PRAGUE_TZ) if (now and now.tzinfo) else (now.replace(tzinfo=PRAGUE_TZ) if now else datetime.now(PRAGUE_TZ))
        utc_now = local_now.astimezone(timezone.utc)
        try:
            cooldown_h = max(0.0, float(settings.get("sandbox_cooldown_hours", "18")))
        except ValueError:
            cooldown_h = 18.0
        last_sb = self.db.last_sandbox_job_time()
        if last_sb is not None and (utc_now - last_sb) < timedelta(hours=cooldown_h):
            return False
        return True

    def _pause_job_on_quota(self, job_id: int, exc: QuotaOrAuthError) -> dict[str, Any] | None:
        usage: dict[str, Any] = {}
        if self.quota_client is not None:
            self.quota_client.invalidate_cache()
            try:
                status = self.quota_client.get_status(force_refresh=True)
                usage = status.get("usage") or {}
            except Exception:
                usage = {}
        snap = {
            "paused_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "gemini_5h_reset": usage.get("gemini_5h_reset", ""),
            "gemini_weekly_reset": usage.get("gemini_weekly_reset", ""),
            "claude_5h_reset": usage.get("claude_5h_reset", ""),
            "claude_weekly_reset": usage.get("claude_weekly_reset", ""),
        }
        self.db.append_job_log(job_id, f"[paused_quota] {exc}")
        return self.db.update_job(job_id, status="paused_quota", error_message=str(exc), quota_snapshot=snap)

    def run_job(
        self,
        job_id: int,
        *,
        preferred_pool: str | None = None,
        chosen_model: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.db.claim_job(job_id):
            return self.db.get_job(job_id)
        job = self.db.get_job(job_id)
        assert job is not None
        meta = f"target={job['target']}"
        if preferred_pool:
            meta += f", pool={preferred_pool}"
        if chosen_model:
            meta += f", model={chosen_model}"
        self.db.append_job_log(job_id, f"[evolver-worker] Claimed job #{job_id} ({job['job_type']} {meta})")
        try:
            if job["job_type"] == "verify_proposal":
                prop_id = int(job["rework_proposal_id"])
                proposal = self.sandbox.verify_existing_proposal(
                    prop_id,
                    on_log=lambda line: self.db.append_job_log(job_id, line),
                )
                summary = f"Verified proposal #{proposal['id']} [{proposal['scope']}]"
                self.db.append_job_log(job_id, f"[done] {summary}")
                return self.db.update_job(job_id, status="completed", result_summary=summary)

            provider = self._get_provider(
                job["provider"],
                preferred_pool=preferred_pool,
                chosen_model=chosen_model,
            )
            proposal = self.sandbox.execute_sandbox_job(
                job=job,
                provider=provider,
                on_log=lambda line: self.db.append_job_log(job_id, line),
                rework_proposal_id=job.get("rework_proposal_id"),
            )
            summary = f"Proposal #{proposal['id']} [{proposal['scope']}]: {proposal['title']}"
            self.db.append_job_log(job_id, f"[done] {summary}")
            return self.db.update_job(job_id, status="completed", result_summary=summary)
        except QuotaOrAuthError as exc:
            return self._pause_job_on_quota(job_id, exc)
        except Exception as exc:
            self.db.append_job_log(job_id, f"[error] {exc}")
            return self.db.update_job(job_id, status="failed", error_message=str(exc))

    def process_once(self, now: datetime | None = None) -> int:
        processed = 0
        quota_status: dict[str, Any] | None = None
        if self.quota_client is not None and self.quota_client.enabled:
            try:
                quota_status = self.quota_client.get_status()
                utc_now = (
                    now.astimezone(timezone.utc)
                    if (now and now.tzinfo)
                    else (now.replace(tzinfo=PRAGUE_TZ).astimezone(timezone.utc) if now else datetime.now(timezone.utc))
                )
                self.db.revive_paused_quota_jobs(current_usage=quota_status.get("usage") or {}, now_utc=utc_now)
            except Exception:
                quota_status = None

        for job in self.db.list_queued_jobs():
            if job["job_type"] == "verify_proposal":
                self.run_job(job["id"])
                processed += 1
                continue
            is_immediate = job["schedule_mode"] == "immediate"
            tier = 0 if is_immediate else 3
            if job["provider"] == "agy" and self.quota_client is not None and self.quota_client.enabled:
                try:
                    acq = self.quota_client.acquire_lease(
                        tier=tier,
                        job_ref=f"evolver-job-{job['id']}",
                        ttl_sec=1200,
                        require_drain=(not is_immediate),
                    )
                except Exception as exc:
                    print(f"[evolver-worker] agy-quota-evolver unavailable: {exc}", flush=True)
                    return processed
                if not acq.get("granted"):
                    continue
                lease = acq["lease"]
                pool = str(acq.get("recommended_pool") or "") or None
                model = str(acq.get("recommended_model") or "") or None
                with LeaseKeeper(self.quota_client, str(lease["lease_id"]), ttl_sec=1200):
                    self.run_job(job["id"], preferred_pool=pool, chosen_model=model)
                processed += 1
            else:
                self.run_job(job["id"])
                processed += 1

        if processed == 0 and self.quota_client is not None and self.quota_client.enabled:
            if quota_status is None:
                try:
                    quota_status = self.quota_client.get_status()
                except Exception:
                    return processed
            schedule = quota_status.get("schedule") or {}
            if (
                not quota_status.get("active_lease")
                and schedule.get("can_drain")
                and self._can_spawn_autonomous(now=now)
            ):
                acq = self.quota_client.acquire_lease(
                    tier=3,
                    job_ref="evolver-auto-sandbox",
                    ttl_sec=1200,
                    require_drain=True,
                )
                if acq.get("granted"):
                    lease = acq["lease"]
                    pool = str(acq.get("recommended_pool") or "") or None
                    model = str(acq.get("recommended_model") or "") or None
                    with LeaseKeeper(self.quota_client, str(lease["lease_id"]), ttl_sec=1200):
                        target_name = self.db.get_setting("default_target", "study-hub")
                        job = self.db.create_job(
                            job_type="auto_system_improve",
                            target=target_name,
                            title=f"Autonomni revize {target_name}",
                            prompt=f"Autonomous system review of {target_name}: propose, implement, and test one high-value upgrade or fix.",
                            provider="agy",
                            schedule_mode="drain",
                        )
                        self.run_job(job["id"], preferred_pool=pool, chosen_model=model)
                    processed += 1

        return processed

    def recover_orphaned_jobs(self) -> dict[str, list[int]]:
        """Re-queue jobs left in `running` state by a crashed or restarted worker."""
        result = self.db.recover_orphaned_running_jobs()
        if result["requeued"] or result["failed"]:
            print(
                f"[evolver-worker] recovered orphaned jobs: requeued={result['requeued']} "
                f"failed={result['failed']}",
                flush=True,
            )
        return result

    async def run_forever(self, poll_seconds: float = 15.0) -> None:
        try:
            await asyncio.to_thread(self.recover_orphaned_jobs)
        except Exception as exc:
            print(f"[evolver-worker] orphan recovery failed: {exc}", flush=True)
        while not self._stop_event.is_set():
            try:
                await asyncio.to_thread(self.process_once)
            except Exception as exc:
                print(f"[evolver-worker] unexpected loop error: {exc}", flush=True)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass


def main() -> int:
    data_dir = Path(os.environ.get("EVOLVER_DATA_DIR", "/data"))
    work_dir = Path(os.environ.get("EVOLVER_WORK_DIR", "/work"))
    repos_dir = Path(os.environ.get("EVOLVER_REPOS_DIR", "/data/repos"))
    stacks_src = Path(os.environ.get("EVOLVER_STACKS_SRC_DIR", "/stacks-src"))
    home_dir = Path(os.environ.get("HOME", "/agy-home"))
    targets_file = Path(os.environ.get("EVOLVER_TARGETS_FILE", "/config/targets.yaml"))
    registry = TargetRegistry(targets_file)

    ensure_agy_nosync_links(home_dir, work_dir)
    db = EvolverDatabase(data_dir / "evolver.db", default_provider=os.environ.get("DEFAULT_PROVIDER", "agy"))
    sandbox = SandboxManager(
        db=db,
        registry=registry,
        repos_dir=repos_dir,
        stacks_src_dir=stacks_src,
        work_dir=work_dir,
        deployer=None,  # Worker never talks to gitops-deployer!
    )
    quota_url = os.environ.get("AGY_QUOTA_URL", "http://agy-quota-evolver:8090").strip()
    qc = QuotaClient(quota_url, consumer="evolver-worker") if quota_url else None
    worker = EvolverWorker(
        db=db,
        sandbox=sandbox,
        quota_client=qc,
        gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
    )

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:
            pass
    print("[evolver-worker] Starting unprivileged GitOps Evolver worker...", flush=True)
    try:
        loop.run_until_complete(worker.run_forever(poll_seconds=15.0))
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
