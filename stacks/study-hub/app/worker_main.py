"""Standalone entrypoint for the isolated `study-worker` Docker container."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
from pathlib import Path

from app.db import StudyDatabase
from app.quota_client import QuotaClient
from app.vault import VaultManager
from app.worker import StudyWorker

AGY_RUNTIME_SUBDIRS = ("brain", "cache", "conversations", "crashes", "log")


def ensure_agy_nosync_links(home_dir: Path, work_dir: Path) -> list[str]:
    """Ensure heavy agy runtime dirs live on data-nosync (/work/agy-runtime) via symlinks."""
    cli_dir = home_dir / ".gemini" / "antigravity-cli"
    runtime_dir = work_dir / "agy-runtime"
    cli_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)

    linked: list[str] = []
    for name in AGY_RUNTIME_SUBDIRS:
        dst = runtime_dir / name
        dst.mkdir(parents=True, exist_ok=True)
        src = cli_dir / name
        if src.is_symlink():
            if os.readlink(src) == str(dst):
                continue
            src.unlink()
        elif src.is_dir():
            for item in src.iterdir():
                target = dst / item.name
                if target.exists():
                    if target.is_dir() and not target.is_symlink():
                        shutil.copytree(item, target, dirs_exist_ok=True)
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
                else:
                    shutil.move(str(item), str(target))
            shutil.rmtree(src, ignore_errors=True)
        elif src.exists():
            src.unlink(missing_ok=True)
        try:
            src.symlink_to(dst)
        except FileExistsError:
            if not (src.is_symlink() and os.readlink(src) == str(dst)):
                raise
        linked.append(name)
    return linked


def main() -> int:
    vault_dir = Path(os.environ.get("STUDY_VAULT_DIR", "/vault"))
    data_dir = Path(os.environ.get("STUDY_HUB_DATA_DIR", "/data"))
    work_dir = Path(os.environ.get("STUDY_HUB_WORK_DIR", "/work"))
    home_dir = Path(os.environ.get("HOME", "/agy-home"))

    data_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    ensure_agy_nosync_links(home_dir, work_dir)

    db = StudyDatabase(
        data_dir / "study_hub.db",
        default_provider=os.environ.get("DEFAULT_PROVIDER", "agy"),
        default_drain_window=os.environ.get("AGY_DRAIN_WINDOW", "22:00-08:00"),
    )
    vault = VaultManager(vault_dir, work_dir, db)
    quota_url = os.environ.get("AGY_QUOTA_URL", "http://agy-quota:8090")
    quota_client = QuotaClient(quota_url, consumer="study-worker")

    worker = StudyWorker(
        db=db,
        vault=vault,
        quota_client=quota_client,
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

    print("[study-worker] Starting isolated Study Hub worker...", flush=True)
    try:
        loop.run_until_complete(worker.run_forever(poll_seconds=5.0))
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
