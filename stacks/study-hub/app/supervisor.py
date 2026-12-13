"""Immutable Dual-Bank Watchdog Bootloader for Study Hub.

Bank A (Golden): Immutable `/app` baked into the Docker image via GitOps.
Bank B (Overlay): Optional user-approved proposals under `/data/app-overlay/active`.

NOTE: `app/supervisor.py` is strictly forbidden from modification by sandbox proposals.
If Bank B ever crashes on startup, fails `/api/health`, or was built against an older
Docker image fingerprint, this supervisor detaches Bank B, records `rolled_back` in SQLite,
and boots Bank A automatically so production never stays down.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def compute_app_fingerprint(app_pkg_dir: Path) -> str:
    """Compute a deterministic SHA-256 fingerprint of `app/` source files (excluding __pycache__)."""
    h = hashlib.sha256()
    if not app_pkg_dir.is_dir():
        return "missing"
    for path in sorted(app_pkg_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(app_pkg_dir)
        if "__pycache__" in rel.parts or path.suffix == ".pyc":
            continue
        h.update(rel.as_posix().encode("utf-8"))
        h.update(b"\0")
        h.update(path.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:20]


def mark_proposal_rolled_back(db_path: Path, proposal_id: int | None, reason: str) -> None:
    """Record automatic watchdog rollback directly in SQLite without importing overlay code."""
    if not proposal_id or not db_path.is_file():
        return
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            conn.execute(
                """
                UPDATE system_proposals
                SET status = 'rolled_back',
                    feedback = CASE
                        WHEN feedback = '' THEN ?
                        ELSE feedback || ' | ' || ?
                    END,
                    updated_at = ?
                WHERE id = ?
                """,
                (reason, reason, now, int(proposal_id)),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[supervisor] warning: could not mark proposal #{proposal_id} rolled_back: {exc}", flush=True)


def detach_active_overlay(data_dir: Path) -> None:
    active_link = data_dir / "app-overlay" / "active"
    try:
        if active_link.is_symlink() or active_link.is_file():
            active_link.unlink(missing_ok=True)
    except OSError as exc:
        print(f"[supervisor] warning: failed to unlink active overlay: {exc}", flush=True)


def resolve_boot_target(golden_root: Path, data_dir: Path) -> tuple[Path, int | None, str]:
    """
    Decide whether to boot from `/data/app-overlay/active` (Bank B) or `golden_root` (Bank A).
    Returns `(pythonpath_root, proposal_id_or_none, status_note)`.
    """
    golden_fp = compute_app_fingerprint(golden_root / "app")
    active_link = data_dir / "app-overlay" / "active"
    if not active_link.exists():
        return golden_root, None, "golden"

    manifest_file = active_link / "manifest.json"
    if not manifest_file.is_file() or not (active_link / "app" / "main.py").is_file():
        detach_active_overlay(data_dir)
        return golden_root, None, "detached_corrupt_overlay"

    try:
        manifest: dict[str, Any] = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        detach_active_overlay(data_dir)
        return golden_root, None, "detached_invalid_manifest"

    prop_id = manifest.get("proposal_id")
    base_fp = str(manifest.get("base_fingerprint") or "")
    if base_fp != golden_fp:
        print(
            f"[supervisor] Golden image fingerprint changed ({base_fp} -> {golden_fp}); "
            f"detaching stale overlay proposal #{prop_id} in favor of newer GitOps image.",
            flush=True,
        )
        detach_active_overlay(data_dir)
        return golden_root, None, "detached_stale_fingerprint"

    resolved_dir = active_link.resolve()
    return resolved_dir, (int(prop_id) if prop_id is not None else None), "overlay"


def check_http_health(port: int, timeout: float = 1.5) -> bool:
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            return payload.get("status") == "ok"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return False


def wait_for_startup_health(proc: subprocess.Popen[Any], port: int, timeout_sec: float = 15.0) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            return False, f"uvicorn exited during startup with rc={rc}"
        if check_http_health(port):
            return True, "ok"
        time.sleep(0.35)
    return False, f"/api/health did not respond 200 OK within {timeout_sec:.0f}s"


def _terminate_child(proc: subprocess.Popen[Any], grace_sec: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=grace_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)


def run_supervisor() -> int:
    golden_root = Path(os.environ.get("STUDY_HUB_GOLDEN_ROOT") or Path(__file__).resolve().parents[1])
    data_dir = Path(os.environ.get("STUDY_HUB_DATA_DIR", "/data"))
    host = os.environ.get("STUDY_HUB_HOST", "0.0.0.0")
    port = int(os.environ.get("STUDY_HUB_PORT", "3040"))
    reload_flag = data_dir / "app-overlay" / ".reload-requested"
    db_path = data_dir / "study_hub.db"

    stop_requested = False
    reload_signal = False

    def _on_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    def _on_reload(_signum: int, _frame: Any) -> None:
        nonlocal reload_signal
        reload_signal = True

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, _on_reload)

    while not stop_requested:
        reload_flag.unlink(missing_ok=True)
        reload_signal = False

        boot_root, prop_id, mode = resolve_boot_target(golden_root, data_dir)
        using_overlay = prop_id is not None and boot_root != golden_root

        env = os.environ.copy()
        env["PYTHONPATH"] = f"{boot_root}:{golden_root}" if using_overlay else str(golden_root)
        env["STUDY_HUB_GOLDEN_ROOT"] = str(golden_root)
        env["STUDY_HUB_SUPERVISED"] = "1"
        env["STUDY_HUB_ACTIVE_PROPOSAL"] = str(prop_id or "")

        print(
            f"[supervisor] Booting Study Hub ({mode}"
            + (f" proposal #{prop_id}" if using_overlay else "")
            + f") on {host}:{port}",
            flush=True,
        )
        child = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", host, "--port", str(port)],
            cwd=str(boot_root),
            env=env,
        )

        if using_overlay:
            healthy, reason = wait_for_startup_health(child, port=port, timeout_sec=15.0)
            if not healthy:
                print(
                    f"[supervisor] WATCHDOG ROLLBACK: overlay proposal #{prop_id} failed startup ({reason}); "
                    "reverting to golden /app!",
                    flush=True,
                )
                _terminate_child(child)
                detach_active_overlay(data_dir)
                mark_proposal_rolled_back(db_path, prop_id, f"Watchdog rollback: {reason}")
                continue
            print(f"[supervisor] Overlay proposal #{prop_id} passed /api/health watchdog.", flush=True)

        while not stop_requested:
            rc = child.poll()
            if rc is not None:
                if using_overlay and not reload_signal and not reload_flag.exists():
                    print(
                        f"[supervisor] WATCHDOG ROLLBACK: overlay proposal #{prop_id} crashed (rc={rc}); "
                        "reverting to golden /app!",
                        flush=True,
                    )
                    detach_active_overlay(data_dir)
                    mark_proposal_rolled_back(db_path, prop_id, f"Watchdog rollback: runtime exit rc={rc}")
                    break
                return int(rc)

            if reload_signal or reload_flag.exists():
                print("[supervisor] Graceful hot-reload requested; restarting uvicorn...", flush=True)
                _terminate_child(child)
                break

            time.sleep(0.4)

        if stop_requested:
            _terminate_child(child)
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(run_supervisor())
