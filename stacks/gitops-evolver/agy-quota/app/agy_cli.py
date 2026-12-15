"""Antigravity CLI (`agy`) usage parser, auth probe, and data-nosync runtime symlinks."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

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


def parse_agy_usage(raw_text: str | None = None, *, home_dir: Path | str | None = None) -> dict[str, Any]:
    """Parse `agy usage` TSV output into structured Gemini and Claude quota pools."""
    result: dict[str, Any] = {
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
    text = raw_text
    if text is None:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            return result
        env = os.environ.copy()
        if home_dir is not None:
            env["HOME"] = str(home_dir)
        try:
            proc = subprocess.run(
                [agy_bin, "usage"],
                env=env,
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
            if proc.returncode != 0:
                return result
            text = proc.stdout or ""
        except Exception:
            return result

    for line in text.splitlines():
        if not line.strip() or "\t" not in line:
            continue
        parts = line.rstrip("\r\n").split("\t")
        if len(parts) < 3:
            continue
        pool = parts[0].strip()
        metric = parts[1].strip()
        pct_match = re.search(r"(\d+)", parts[2])
        pct = int(pct_match.group(1)) if pct_match else None
        reset = parts[3].strip() if len(parts) > 3 else ""
        result["raw_rows"].append({"pool": pool, "metric": metric, "pct": pct, "reset": reset})

        p_low = pool.lower()
        m_low = metric.lower()
        if "gemini" in p_low:
            if "weekly" in m_low:
                result["gemini_weekly_pct"] = pct
                result["gemini_weekly_reset"] = reset
            elif "five" in m_low or "5" in m_low:
                result["gemini_5h_pct"] = pct
                result["gemini_5h_reset"] = reset
        elif "claude" in p_low:
            if "weekly" in m_low:
                result["claude_weekly_pct"] = pct
                result["claude_weekly_reset"] = reset
            elif "five" in m_low or "5" in m_low:
                result["claude_5h_pct"] = pct
                result["claude_5h_reset"] = reset

    return result


def check_agy_status(home_dir: Path | str | None = None, include_usage: bool = True) -> dict[str, Any]:
    """Inspect agy binary installation, OAuth state, and optional usage telemetry."""
    agy_bin = shutil.which("agy")
    version = ""
    if agy_bin:
        try:
            proc = subprocess.run(
                [agy_bin, "--version"], capture_output=True, text=True, timeout=5, check=False
            )
            combined = (proc.stdout or proc.stderr).strip()
            version = combined.splitlines()[0] if combined else ""
        except Exception:
            version = ""

    home = Path(home_dir) if home_dir else Path(os.environ.get("HOME", "/agy-home"))
    auth_dirs = [
        home / ".gemini" / "antigravity-cli",
        home / ".gemini" / "antigravity",
        home / ".config" / "Antigravity",
    ]
    runtime_names = set(AGY_RUNTIME_SUBDIRS)

    def _has_real_auth_entries(d: Path) -> bool:
        if not d.is_dir():
            return False
        for entry in d.iterdir():
            if d.name == "antigravity-cli" and entry.name in runtime_names and entry.is_symlink():
                continue
            return True
        return False

    has_auth_state = any(_has_real_auth_entries(p) for p in auth_dirs)
    usage = parse_agy_usage(home_dir=home) if (include_usage and agy_bin and has_auth_state) else parse_agy_usage("")
    return {
        "installed": bool(agy_bin),
        "binary_path": agy_bin or "",
        "version": version,
        "home_dir": str(home),
        "has_auth_state": has_auth_state,
        "usage": usage,
    }
