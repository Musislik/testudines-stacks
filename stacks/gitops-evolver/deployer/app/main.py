"""Minimal, auditable GitOps Deployer supporting `local_compose` and `ssh_script` targets.

This is the ONLY container in the platform with `/var/run/docker.sock` and remote deploy SSH keys.
Security invariants:
1. Bound strictly to internal Docker network `agent-bus` (no host/Tailscale ports).
2. Protected by `DEPLOYER_INTERNAL_TOKEN` Bearer authentication.
3. Reads ALL target definitions (hosts, users, key paths, remote scripts, compose stacks, health URLs)
   exclusively from the read-only Git-tracked `targets.yaml`. HTTP requests only supply `target` and
   `expected_commit` -- never arbitrary SSH hosts, scripts, or health URLs.
4. Hardcoded `FORBIDDEN_SELF_STACKS` (`gitops-evolver`, `dockge`, `tailscale`) are always rejected.
5. `local_compose` tags existing images as `:rollback`, verifies container + HTTP health, and rolls back
   automatically on failure.
6. `ssh_script` runs the configured script over SSH with strict host key checking and distinguishes
   `unreachable` (SSH transport failure) from `failed` and `deployed`.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
import yaml

try:
    from fastapi import Depends, FastAPI, Header, HTTPException
    from pydantic import BaseModel
except ImportError:
    FastAPI = None  # type: ignore[assignment]
    Depends = Header = None  # type: ignore[assignment]

    class HTTPException(Exception):  # type: ignore[no-redef]
        def __init__(self, status_code: int, detail: str = ""):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    class BaseModel:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any):
            for k, v in self.__class__.__dict__.items():
                if not k.startswith("_") and not callable(v):
                    setattr(self, k, v)
            for k, v in kwargs.items():
                setattr(self, k, v)

FORBIDDEN_SELF_STACKS = frozenset({"gitops-evolver", "dockge", "tailscale"})

_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_INTERNAL_HOST_RE = re.compile(r"^(localhost|127\.0\.0\.1|[a-z0-9][a-z0-9-]{0,62})$")
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
_SAFE_USER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9._-]{0,63}$")
_SAFE_SCRIPT_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_UNREACHABLE_RE = re.compile(
    r"(connection refused|no route to host|network is unreachable|connection timed out|"
    r"operation timed out|could not resolve hostname|host is down|banner exchange)",
    re.IGNORECASE,
)


def _validate_git_ref(value: str, field_name: str) -> str:
    clean = (value or "").strip()
    if not clean or ".." in clean or clean.startswith("-") or not _GIT_REF_RE.match(clean):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}: '{value}'")
    return clean


def _validate_git_sha(value: str, field_name: str) -> str:
    clean = (value or "").strip()
    if not clean:
        return ""
    if not _GIT_SHA_RE.match(clean):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}: '{value}'")
    return clean.lower()


def _validate_health_url(value: str) -> str:
    clean = (value or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=400, detail=f"Invalid health_url: '{value}'")
    if not _INTERNAL_HOST_RE.match(parsed.hostname.lower()):
        raise HTTPException(
            status_code=400,
            detail=f"health_url host '{parsed.hostname}' must be an internal Docker service name or localhost",
        )
    return clean


def _validate_ssh_path(path_str: str, field_name: str, ssh_dir: Path) -> Path:
    raw = (path_str or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail=f"Missing {field_name} in targets.yaml")
    p = Path(raw).resolve()
    ssh_root = ssh_dir.resolve()
    if not p.is_relative_to(ssh_root):
        raise HTTPException(status_code=403, detail=f"{field_name} '{raw}' must reside under {ssh_root}")
    return p


@dataclass(frozen=True)
class DeployTarget:
    name: str
    enabled: bool
    mode: str  # "none" | "local_compose" | "ssh_script"
    remote: str = "forgejo"
    default_branch: str = "master"
    stack: str = ""
    host: str = ""
    port: int = 22
    user: str = ""
    ssh_key_path: str = ""
    known_hosts_path: str = ""
    remote_script: str = ""
    health_url: str = ""
    health_timeout_sec: int = 90


def _load_targets_yaml(path: Path) -> dict[str, DeployTarget]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or data.get("version", 1) != 1:
        raise ValueError(f"Invalid targets.yaml format at {path}")
    raw_targets = data.get("targets") or {}
    if not isinstance(raw_targets, dict):
        raise ValueError(f"Invalid 'targets' mapping at {path}")

    result: dict[str, DeployTarget] = {}
    for name, raw in raw_targets.items():
        clean = str(name).strip()
        if not clean or clean in FORBIDDEN_SELF_STACKS or not isinstance(raw, dict):
            continue
        git_raw = raw.get("git") or {}
        dep_raw = raw.get("deploy") or {}
        mode = str(dep_raw.get("mode") or "none").strip() or "none"
        stack = str(dep_raw.get("stack") or (clean if mode == "local_compose" else "")).strip()
        if mode == "local_compose" and stack in FORBIDDEN_SELF_STACKS:
            continue
        result[clean] = DeployTarget(
            name=clean,
            enabled=bool(raw.get("enabled", True)),
            mode=mode,
            remote=str(git_raw.get("remote") or "forgejo").strip() or "forgejo",
            default_branch=str(git_raw.get("default_branch") or "master").strip() or "master",
            stack=stack,
            host=str(dep_raw.get("host") or "").strip(),
            port=int(dep_raw.get("port") or 22),
            user=str(dep_raw.get("user") or "").strip(),
            ssh_key_path=str(dep_raw.get("ssh_key_path") or "").strip(),
            known_hosts_path=str(dep_raw.get("known_hosts_path") or "").strip(),
            remote_script=str(dep_raw.get("remote_script") or "").strip(),
            health_url=str(dep_raw.get("health_url") or "").strip(),
            health_timeout_sec=int(dep_raw.get("health_timeout_sec") or 90),
        )
    return result


class DeployRequestBody(BaseModel):
    target: str = ""
    stack: str = ""  # alias for target
    expected_commit: str = ""
    skip_git_pull: bool = False


class RollbackRequestBody(BaseModel):
    target: str = ""
    stack: str = ""
    target_commit: str = ""


def _rollback_tag(image_ref: str) -> str:
    base = image_ref.split("@", 1)[0]
    last_slash = base.rfind("/")
    last_colon = base.rfind(":")
    repo = base[:last_colon] if last_colon > last_slash else base
    return f"{repo}:rollback"


def _build_git_env(ssh_key: Path | None, known_hosts: Path | None) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_SSH_COMMAND", None)
    if ssh_key is not None and ssh_key.is_file():
        parts = ["ssh", "-i", shlex.quote(str(ssh_key)), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"]
        if known_hosts is not None and known_hosts.is_file():
            parts.extend(["-o", f"UserKnownHostsFile={shlex.quote(str(known_hosts))}", "-o", "StrictHostKeyChecking=yes"])
        else:
            parts.extend(["-o", "StrictHostKeyChecking=accept-new"])
        env["GIT_SSH_COMMAND"] = " ".join(parts)
    return env


def _default_cmd_runner(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _default_http_checker(url: str, timeout: float = 2.0) -> tuple[bool, str]:
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(url)
        if resp.status_code != 200:
            return False, f"HTTP {resp.status_code}"
        try:
            data = resp.json()
            if isinstance(data, dict) and data.get("status") not in (None, "ok"):
                return False, f"status={data.get('status')}"
        except ValueError:
            pass
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


@dataclass
class DeployerService:
    stacks_root: Path
    targets_file: Path
    internal_token: str
    ssh_dir: Path = Path("/ssh")
    ssh_key_path: Path | None = None
    known_hosts_path: Path | None = None
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] = _default_cmd_runner
    http_checker: Callable[[str, float], tuple[bool, str]] = _default_http_checker
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _targets_mtime_ns: int | None = None
    _targets_cache: dict[str, DeployTarget] = field(default_factory=dict)

    def _load_targets(self) -> dict[str, DeployTarget]:
        if not self.targets_file.is_file():
            raise HTTPException(status_code=503, detail=f"Targets config not found: {self.targets_file}")
        mtime_ns = self.targets_file.stat().st_mtime_ns
        if self._targets_mtime_ns != mtime_ns or not self._targets_cache:
            try:
                self._targets_cache = _load_targets_yaml(self.targets_file)
                self._targets_mtime_ns = mtime_ns
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Failed to parse targets.yaml: {exc}") from exc
        return self._targets_cache

    def _resolve_target(self, raw_name: str) -> DeployTarget:
        clean = (raw_name or "").strip()
        if not clean or "/" in clean or "\\" in clean or ".." in clean:
            raise HTTPException(status_code=400, detail=f"Invalid target name: '{raw_name}'")
        if clean in FORBIDDEN_SELF_STACKS:
            raise HTTPException(status_code=403, detail=f"Target '{clean}' is protected and cannot be self-deployed.")
        targets = self._load_targets()
        tgt = targets.get(clean)
        if tgt is None:
            raise HTTPException(status_code=403, detail=f"Target '{clean}' is not registered in targets.yaml.")
        if not tgt.enabled:
            raise HTTPException(status_code=403, detail=f"Target '{clean}' is disabled in targets.yaml.")
        if tgt.mode == "local_compose" and tgt.stack in FORBIDDEN_SELF_STACKS:
            raise HTTPException(status_code=403, detail=f"Stack '{tgt.stack}' is protected.")
        return tgt

    def _validate_compose_file(self, stack_name: str) -> Path:
        compose_file = self.stacks_root / "stacks" / stack_name / "compose.yaml"
        if not compose_file.is_file():
            raise HTTPException(status_code=404, detail=f"Compose file not found: {compose_file}")
        return compose_file

    def _run(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        use_ssh: bool = False,
        timeout: float = 300.0,
    ) -> subprocess.CompletedProcess[str]:
        env = _build_git_env(self.ssh_key_path, self.known_hosts_path) if use_ssh else None
        return self.cmd_runner(cmd, cwd=cwd, env=env, timeout=timeout)

    def _git(self, args: list[str], *, use_ssh: bool = False, timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
        return self._run(["git", "-c", "safe.directory=*", *args], cwd=self.stacks_root, use_ssh=use_ssh, timeout=timeout)

    def _compose_cmd(self, compose_file: Path, args: list[str]) -> list[str]:
        return ["docker", "compose", "-f", str(compose_file), *args]

    def _discover_stack_images(self, compose_file: Path) -> list[str]:
        proc = self._run(self._compose_cmd(compose_file, ["config", "--images"]), cwd=compose_file.parent, timeout=30.0)
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def _snapshot_rollback_tags(self, images: list[str], logs: list[str]) -> list[tuple[str, str]]:
        tagged: list[tuple[str, str]] = []
        for img in images:
            if self._run(["docker", "image", "inspect", img], timeout=15.0).returncode != 0:
                continue
            rb = _rollback_tag(img)
            if self._run(["docker", "tag", img, rb], timeout=15.0).returncode == 0:
                tagged.append((img, rb))
                logs.append(f"[tag] saved {img} -> {rb}")
        return tagged

    def _restore_rollback_tags(self, tagged: list[tuple[str, str]], logs: list[str]) -> None:
        for img, rb in tagged:
            if self._run(["docker", "tag", rb, img], timeout=15.0).returncode == 0:
                logs.append(f"[rollback:tag] restored {rb} -> {img}")

    def _check_stack_containers_healthy(self, compose_file: Path) -> tuple[bool, str]:
        proc = self._run(self._compose_cmd(compose_file, ["ps", "--format", "json"]), cwd=compose_file.parent, timeout=20.0)
        if proc.returncode != 0:
            return False, f"docker compose ps failed: {(proc.stderr or proc.stdout).strip()[:200]}"
        raw = proc.stdout.strip()
        if not raw:
            return False, "no containers reported by docker compose ps"
        rows: list[dict[str, Any]] = []
        try:
            parsed = json.loads(raw)
            rows = parsed if isinstance(parsed, list) else [parsed]
        except json.JSONDecodeError:
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        if not rows:
            return False, "empty container list"
        for row in rows:
            state = str(row.get("State") or "").lower()
            health = str(row.get("Health") or "").lower()
            name = str(row.get("Service") or row.get("Name") or "?")
            if state != "running":
                return False, f"container '{name}' state={state}"
            if health and health not in {"healthy", ""}:
                return False, f"container '{name}' health={health}"
        return True, f"{len(rows)} container(s) running"

    def _wait_for_health(self, compose_file: Path, health_url: str, timeout_sec: int) -> tuple[bool, str]:
        deadline = time.monotonic() + max(5, min(180, int(timeout_sec)))
        last_reason = "health timeout"
        while time.monotonic() < deadline:
            c_ok, c_msg = self._check_stack_containers_healthy(compose_file)
            if c_ok:
                if not health_url:
                    return True, c_msg
                h_ok, h_msg = self.http_checker(health_url, 2.0)
                if h_ok:
                    return True, f"{c_msg}; http={h_msg}"
                last_reason = f"http check failed ({h_msg})"
            else:
                last_reason = c_msg
            time.sleep(1.0)
        return False, last_reason

    def list_stacks(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for tgt in sorted(self._load_targets().values(), key=lambda t: t.name):
            if tgt.mode == "local_compose":
                compose_file = self.stacks_root / "stacks" / tgt.stack / "compose.yaml"
                exists = compose_file.is_file()
                healthy = False
                detail = "missing compose.yaml"
                if exists:
                    healthy, detail = self._check_stack_containers_healthy(compose_file)
                result.append(
                    {
                        "stack": tgt.name,
                        "mode": tgt.mode,
                        "enabled": tgt.enabled,
                        "compose_exists": exists,
                        "healthy": healthy,
                        "detail": detail,
                    }
                )
            elif tgt.mode == "ssh_script":
                result.append(
                    {
                        "stack": tgt.name,
                        "mode": tgt.mode,
                        "enabled": tgt.enabled,
                        "compose_exists": False,
                        "healthy": tgt.enabled,
                        "detail": f"ssh://{tgt.user}@{tgt.host}:{tgt.port}",
                    }
                )
        return result

    def deploy(self, req: DeployRequestBody) -> dict[str, Any]:
        target_name = (req.target or req.stack or "").strip()
        tgt = self._resolve_target(target_name)
        expected_commit = _validate_git_sha(req.expected_commit, "expected_commit")

        if tgt.mode == "none":
            return {
                "status": "deployed",
                "stack": tgt.name,
                "previous_commit": "",
                "deployed_commit": expected_commit,
                "reason": "deploy.mode is 'none'",
                "logs": "",
            }
        if tgt.mode == "ssh_script":
            return self._deploy_ssh_script(tgt, expected_commit)
        if tgt.mode == "local_compose":
            return self._deploy_local_compose(tgt, expected_commit, skip_git_pull=bool(req.skip_git_pull))
        raise HTTPException(status_code=400, detail=f"Unsupported deploy.mode '{tgt.mode}' for '{tgt.name}'")

    def _deploy_ssh_script(self, tgt: DeployTarget, expected_commit: str) -> dict[str, Any]:
        if not tgt.host or not _SAFE_HOST_RE.match(tgt.host):
            raise HTTPException(status_code=400, detail=f"Invalid deploy.host '{tgt.host}' for target '{tgt.name}'")
        if not tgt.user or not _SAFE_USER_RE.match(tgt.user):
            raise HTTPException(status_code=400, detail=f"Invalid deploy.user '{tgt.user}' for target '{tgt.name}'")
        if not tgt.remote_script or not _SAFE_SCRIPT_RE.match(tgt.remote_script) or ".." in tgt.remote_script:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid deploy.remote_script '{tgt.remote_script}' for target '{tgt.name}'",
            )
        port = int(tgt.port or 22)
        if port < 1 or port > 65535:
            raise HTTPException(status_code=400, detail=f"Invalid deploy.port '{port}' for target '{tgt.name}'")

        key_path = _validate_ssh_path(tgt.ssh_key_path, "ssh_key_path", self.ssh_dir)
        kh_path = _validate_ssh_path(tgt.known_hosts_path, "known_hosts_path", self.ssh_dir)
        if not key_path.is_file():
            raise HTTPException(status_code=400, detail=f"Deploy SSH key not found: {key_path}")
        if not kh_path.is_file():
            raise HTTPException(status_code=400, detail=f"Deploy known_hosts not found: {kh_path}")

        remote_cmd = tgt.remote_script if not expected_commit else f"{tgt.remote_script} {expected_commit}"
        ssh_cmd = [
            "ssh",
            "-i",
            str(key_path),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={kh_path}",
            "-o",
            "ConnectTimeout=15",
            "-p",
            str(port),
            f"{tgt.user}@{tgt.host}",
            remote_cmd,
        ]
        timeout_sec = max(30, min(600, int(tgt.health_timeout_sec or 90) + 120))
        with self._lock:
            try:
                proc = self.cmd_runner(ssh_cmd, cwd=None, env=None, timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                return {
                    "status": "unreachable",
                    "stack": tgt.name,
                    "previous_commit": "",
                    "deployed_commit": "",
                    "reason": f"SSH command timed out connecting to {tgt.host}:{port}",
                    "logs": f"[ssh] timeout after {timeout_sec}s for {tgt.user}@{tgt.host}:{port}",
                }

        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            return {
                "status": "deployed",
                "stack": tgt.name,
                "previous_commit": "",
                "deployed_commit": expected_commit,
                "reason": "ssh_script exited 0",
                "logs": combined[-4000:],
            }

        if proc.returncode == 255 or _UNREACHABLE_RE.search(proc.stderr or ""):
            return {
                "status": "unreachable",
                "stack": tgt.name,
                "previous_commit": "",
                "deployed_commit": "",
                "reason": f"Remote host {tgt.host}:{port} unreachable (ssh rc={proc.returncode})",
                "logs": combined[-2000:],
            }

        return {
            "status": "failed",
            "stack": tgt.name,
            "previous_commit": "",
            "deployed_commit": "",
            "reason": f"Remote deploy script failed (rc={proc.returncode})",
            "logs": combined[-4000:],
        }

    def _deploy_local_compose(
        self,
        tgt: DeployTarget,
        expected_commit: str,
        *,
        skip_git_pull: bool = False,
    ) -> dict[str, Any]:
        compose_file = self._validate_compose_file(tgt.stack)
        health_url = _validate_health_url(tgt.health_url)
        rem = _validate_git_ref(tgt.remote or "forgejo", "remote")
        br = _validate_git_ref(tgt.default_branch or "master", "branch")
        logs: list[str] = []

        with self._lock:
            prev_proc = self._git(["rev-parse", "HEAD"])
            prev_commit = prev_proc.stdout.strip() if prev_proc.returncode == 0 else ""
            logs.append(f"[git] previous HEAD={prev_commit[:12] or 'unknown'}")

            images = self._discover_stack_images(compose_file)
            rollback_tags = self._snapshot_rollback_tags(images, logs)

            if not skip_git_pull:
                has_rem = self._git(["remote", "get-url", "--", rem]).returncode == 0
                if not has_rem:
                    rem = "origin"
                pull = self._git(["pull", "--ff-only", "--", rem, br], use_ssh=True, timeout=45.0)
                if pull.returncode != 0:
                    err = (pull.stderr or pull.stdout).strip()[:400]
                    logs.append(f"[git:error] pull --ff-only {rem} {br} failed: {err}")
                    return {
                        "status": "failed",
                        "stack": tgt.name,
                        "previous_commit": prev_commit,
                        "deployed_commit": prev_commit,
                        "reason": f"git pull --ff-only failed: {err}",
                        "logs": "\n".join(logs),
                    }
                logs.append(f"[git] pulled {rem}/{br}")

            new_proc = self._git(["rev-parse", "HEAD"])
            new_commit = new_proc.stdout.strip() if new_proc.returncode == 0 else prev_commit
            logs.append(f"[git] target HEAD={new_commit[:12] or 'unknown'}")

            if expected_commit and not new_commit.lower().startswith(expected_commit):
                reason = f"expected_commit mismatch: expected {expected_commit[:12]}, got {new_commit[:12] or 'unknown'}"
                logs.append(f"[git:error] {reason}")
                if prev_commit and prev_commit != new_commit:
                    reset = self._git(["reset", "--hard", prev_commit])
                    logs.append(f"[rollback:git] reset --hard {prev_commit[:12]} rc={reset.returncode}")
                return {
                    "status": "failed",
                    "stack": tgt.name,
                    "previous_commit": prev_commit,
                    "deployed_commit": prev_commit,
                    "reason": reason,
                    "logs": "\n".join(logs),
                }

            def _perform_rollback(failure_reason: str) -> dict[str, Any]:
                logs.append(f"[rollback] Triggered due to: {failure_reason}")
                if prev_commit and prev_commit != new_commit:
                    reset = self._git(["reset", "--hard", prev_commit])
                    logs.append(f"[rollback:git] reset --hard {prev_commit[:12]} rc={reset.returncode}")
                self._restore_rollback_tags(rollback_tags, logs)
                up_rb = self._run(
                    self._compose_cmd(compose_file, ["up", "-d", "--no-build", "--remove-orphans"]),
                    cwd=compose_file.parent,
                    timeout=120.0,
                )
                logs.append(f"[rollback:compose] up -d --no-build rc={up_rb.returncode}")
                return {
                    "status": "rolled_back",
                    "stack": tgt.name,
                    "previous_commit": prev_commit,
                    "deployed_commit": prev_commit,
                    "failed_commit": new_commit,
                    "reason": failure_reason,
                    "logs": "\n".join(logs),
                }

            build = self._run(self._compose_cmd(compose_file, ["build"]), cwd=compose_file.parent, timeout=600.0)
            if build.returncode != 0:
                err = (build.stderr or build.stdout).strip()[-600:]
                logs.append(f"[build:error] rc={build.returncode}: {err}")
                return _perform_rollback(f"docker compose build failed (rc={build.returncode}): {err[:220]}")
            logs.append("[build] docker compose build OK")

            up = self._run(
                self._compose_cmd(compose_file, ["up", "-d", "--remove-orphans"]),
                cwd=compose_file.parent,
                timeout=180.0,
            )
            if up.returncode != 0:
                err = (up.stderr or up.stdout).strip()[-600:]
                logs.append(f"[up:error] rc={up.returncode}: {err}")
                return _perform_rollback(f"docker compose up -d failed (rc={up.returncode}): {err[:220]}")
            logs.append("[up] docker compose up -d OK")

            healthy, reason = self._wait_for_health(compose_file, health_url, tgt.health_timeout_sec)
            if not healthy:
                logs.append(f"[health:error] {reason}")
                return _perform_rollback(f"post-deploy healthcheck failed: {reason}")
            logs.append(f"[health] OK ({reason})")

            return {
                "status": "deployed",
                "stack": tgt.name,
                "previous_commit": prev_commit,
                "deployed_commit": new_commit,
                "reason": reason,
                "logs": "\n".join(logs),
            }

    def rollback_stack(self, req: RollbackRequestBody) -> dict[str, Any]:
        tgt = self._resolve_target(req.target or req.stack)
        if tgt.mode != "local_compose":
            raise HTTPException(status_code=400, detail=f"Rollback is only supported for local_compose targets ('{tgt.name}')")
        compose_file = self._validate_compose_file(tgt.stack)
        health_url = _validate_health_url(tgt.health_url)
        target_commit = _validate_git_sha(req.target_commit, "target_commit")
        logs: list[str] = []

        with self._lock:
            if target_commit:
                reset = self._git(["reset", "--hard", target_commit])
                if reset.returncode != 0:
                    raise HTTPException(
                        status_code=400,
                        detail=f"git reset --hard failed: {(reset.stderr or reset.stdout).strip()[:200]}",
                    )
                logs.append(f"[rollback:git] reset --hard {target_commit[:12]}")
            else:
                pairs = [
                    (img, rb)
                    for img in self._discover_stack_images(compose_file)
                    if self._run(["docker", "image", "inspect", (rb := _rollback_tag(img))], timeout=15.0).returncode == 0
                ]
                self._restore_rollback_tags(pairs, logs)

            up = self._run(
                self._compose_cmd(compose_file, ["up", "-d", "--build" if target_commit else "--no-build", "--remove-orphans"]),
                cwd=compose_file.parent,
                timeout=300.0,
            )
            if up.returncode != 0:
                raise HTTPException(
                    status_code=500,
                    detail=f"Rollback compose up failed: {(up.stderr or up.stdout).strip()[:300]}",
                )
            healthy, reason = self._wait_for_health(compose_file, health_url, tgt.health_timeout_sec)
            logs.append(f"[rollback:health] ok={healthy} ({reason})")
            head = self._git(["rev-parse", "HEAD"]).stdout.strip()
            return {
                "status": "rolled_back" if healthy else "degraded",
                "stack": tgt.name,
                "deployed_commit": head,
                "reason": reason,
                "logs": "\n".join(logs),
            }


def create_service(
    *,
    stacks_root: Path | str | None = None,
    targets_file: Path | str | None = None,
    internal_token: str | None = None,
    ssh_dir: Path | str | None = None,
    ssh_key_path: Path | str | None = None,
    known_hosts_path: Path | str | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] = _default_cmd_runner,
    http_checker: Callable[[str, float], tuple[bool, str]] = _default_http_checker,
) -> DeployerService:
    root = Path(stacks_root or os.environ.get("STACKS_ROOT", "/opt/testudines-stacks"))
    t_file = Path(targets_file or os.environ.get("EVOLVER_TARGETS_FILE", "/config/targets.yaml"))
    token = internal_token if internal_token is not None else os.environ.get("DEPLOYER_INTERNAL_TOKEN", "")
    s_dir = Path(ssh_dir or os.environ.get("DEPLOYER_SSH_DIR", "/ssh"))
    raw_key = ssh_key_path if ssh_key_path is not None else os.environ.get("DEPLOYER_GIT_SSH_KEY", "/ssh/id_ed25519_agent")
    raw_kh = known_hosts_path if known_hosts_path is not None else os.environ.get("DEPLOYER_GIT_KNOWN_HOSTS", "/ssh/known_hosts")
    return DeployerService(
        stacks_root=root,
        targets_file=t_file,
        internal_token=token,
        ssh_dir=s_dir,
        ssh_key_path=Path(raw_key) if str(raw_key).strip() else None,
        known_hosts_path=Path(raw_kh) if str(raw_kh).strip() else None,
        cmd_runner=cmd_runner,
        http_checker=http_checker,
    )


def create_app(svc: DeployerService | None = None) -> Any:
    if FastAPI is None:
        raise RuntimeError("FastAPI is not installed in this Python environment.")
    service = svc or create_service()
    app = FastAPI(title="Testudines GitOps Deployer", version="2.0.0")
    app.state.deployer = service

    def _require_auth(authorization: str | None = Header(default=None)) -> None:
        if not service.internal_token:
            raise HTTPException(status_code=503, detail="DEPLOYER_INTERNAL_TOKEN is not configured")
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        supplied = authorization[len("Bearer ") :].strip()
        if not hmac.compare_digest(supplied, service.internal_token):
            raise HTTPException(status_code=403, detail="Invalid Bearer token")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        targets = sorted(service._load_targets().keys()) if service.targets_file.is_file() else []
        return {
            "status": "ok",
            "targets": targets,
            "stacks_root_exists": service.stacks_root.is_dir(),
        }

    @app.get("/api/stacks", dependencies=[Depends(_require_auth)])
    def list_stacks() -> dict[str, Any]:
        return {"stacks": service.list_stacks()}

    @app.post("/api/deploy", dependencies=[Depends(_require_auth)])
    def deploy(body: DeployRequestBody) -> dict[str, Any]:
        return service.deploy(body)

    @app.post("/api/rollback", dependencies=[Depends(_require_auth)])
    def rollback(body: RollbackRequestBody) -> dict[str, Any]:
        return service.rollback_stack(body)

    return app


app = create_app() if (FastAPI is not None and os.environ.get("DEPLOYER_SKIP_AUTOCREATE") != "1") else None
