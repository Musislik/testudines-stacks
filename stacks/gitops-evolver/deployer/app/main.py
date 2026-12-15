"""Minimal, auditable GitOps Docker Compose Deployer.

This is the ONLY container in the platform with `/var/run/docker.sock` access.
Security invariants:
1. Bound strictly to internal Docker network `agent-bus` (no host/Tailscale ports).
2. Protected by `DEPLOYER_INTERNAL_TOKEN` Bearer authentication.
3. Enforces an explicit `EVOLVER_ALLOWED_STACKS` allowlist and ALWAYS forbids self-deploy (`gitops-evolver`).
4. Tags existing stack images as `:rollback` before build, verifies container + HTTP health after deploy,
   and automatically rolls back to the previous commit + `:rollback` images if anything fails.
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

DEFAULT_STACK_HEALTH_URLS: dict[str, str] = {
    "study-hub": "http://study-web:3040/api/health",
}

_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_INTERNAL_HOST_RE = re.compile(r"^(localhost|127\.0\.0\.1|[a-z0-9][a-z0-9-]{0,62})$")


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


class DeployRequestBody(BaseModel):
    stack: str
    remote: str = "forgejo"
    branch: str = "master"
    expected_commit: str = ""
    health_url: str = ""
    health_timeout_sec: int = 90
    skip_git_pull: bool = False


class RollbackRequestBody(BaseModel):
    stack: str
    target_commit: str = ""
    health_url: str = ""
    health_timeout_sec: int = 90


def _parse_allowed_stacks(raw: str) -> set[str]:
    items = {part.strip() for part in (raw or "").split(",") if part.strip()}
    return {s for s in items if s not in FORBIDDEN_SELF_STACKS}


def _rollback_tag(image_ref: str) -> str:
    base = image_ref.split("@", 1)[0]
    last_slash = base.rfind("/")
    last_colon = base.rfind(":")
    if last_colon > last_slash:
        repo = base[:last_colon]
    else:
        repo = base
    return f"{repo}:rollback"


def _build_git_env(ssh_key: Path | None, known_hosts: Path | None) -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_SSH_COMMAND", None)
    if ssh_key is not None and ssh_key.is_file():
        parts = [
            "ssh",
            "-i",
            shlex.quote(str(ssh_key)),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
        ]
        if known_hosts is not None and known_hosts.is_file():
            parts.extend(
                [
                    "-o",
                    f"UserKnownHostsFile={shlex.quote(str(known_hosts))}",
                    "-o",
                    "StrictHostKeyChecking=yes",
                ]
            )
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
    allowed_stacks: set[str]
    internal_token: str
    ssh_key_path: Path | None = None
    known_hosts_path: Path | None = None
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] = _default_cmd_runner
    http_checker: Callable[[str, float], tuple[bool, str]] = _default_http_checker
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def validate_stack(self, stack: str) -> Path:
        clean = (stack or "").strip()
        if not clean or "/" in clean or "\\" in clean or ".." in clean:
            raise HTTPException(status_code=400, detail=f"Invalid stack name: '{stack}'")
        if clean in FORBIDDEN_SELF_STACKS:
            raise HTTPException(status_code=403, detail=f"Stack '{clean}' is protected and cannot be self-deployed.")
        if clean not in self.allowed_stacks:
            raise HTTPException(
                status_code=403,
                detail=f"Stack '{clean}' is not in EVOLVER_ALLOWED_STACKS ({sorted(self.allowed_stacks)}).",
            )
        compose_file = self.stacks_root / "stacks" / clean / "compose.yaml"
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
        return self._run(
            ["git", "-c", "safe.directory=*", *args],
            cwd=self.stacks_root,
            use_ssh=use_ssh,
            timeout=timeout,
        )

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
            inspect = self._run(["docker", "image", "inspect", img], timeout=15.0)
            if inspect.returncode != 0:
                continue
            rb = _rollback_tag(img)
            res = self._run(["docker", "tag", img, rb], timeout=15.0)
            if res.returncode == 0:
                tagged.append((img, rb))
                logs.append(f"[tag] saved {img} -> {rb}")
        return tagged

    def _restore_rollback_tags(self, tagged: list[tuple[str, str]], logs: list[str]) -> None:
        for img, rb in tagged:
            res = self._run(["docker", "tag", rb, img], timeout=15.0)
            if res.returncode == 0:
                logs.append(f"[rollback:tag] restored {rb} -> {img}")

    def _check_stack_containers_healthy(self, compose_file: Path) -> tuple[bool, str]:
        proc = self._run(
            self._compose_cmd(compose_file, ["ps", "--format", "json"]),
            cwd=compose_file.parent,
            timeout=20.0,
        )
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
        for name in sorted(self.allowed_stacks):
            compose_file = self.stacks_root / "stacks" / name / "compose.yaml"
            exists = compose_file.is_file()
            healthy = False
            detail = "missing compose.yaml"
            if exists:
                healthy, detail = self._check_stack_containers_healthy(compose_file)
            result.append(
                {
                    "stack": name,
                    "compose_exists": exists,
                    "healthy": healthy,
                    "detail": detail,
                }
            )
        return result

    def deploy_stack(self, req: DeployRequestBody) -> dict[str, Any]:
        compose_file = self.validate_stack(req.stack)
        health_url = _validate_health_url(req.health_url or DEFAULT_STACK_HEALTH_URLS.get(req.stack, ""))
        expected_commit = _validate_git_sha(req.expected_commit, "expected_commit")
        rem = _validate_git_ref(req.remote or "forgejo", "remote")
        br = _validate_git_ref(req.branch or "master", "branch")
        logs: list[str] = []

        with self._lock:
            prev_proc = self._git(["rev-parse", "HEAD"])
            prev_commit = prev_proc.stdout.strip() if prev_proc.returncode == 0 else ""
            logs.append(f"[git] previous HEAD={prev_commit[:12] or 'unknown'}")

            images = self._discover_stack_images(compose_file)
            rollback_tags = self._snapshot_rollback_tags(images, logs)

            if not req.skip_git_pull:
                has_rem = self._git(["remote", "get-url", "--", rem]).returncode == 0
                if not has_rem:
                    rem = "origin"
                pull = self._git(["pull", "--ff-only", "--", rem, br], use_ssh=True, timeout=45.0)
                if pull.returncode != 0:
                    err = (pull.stderr or pull.stdout).strip()[:400]
                    logs.append(f"[git:error] pull --ff-only {rem} {br} failed: {err}")
                    return {
                        "status": "failed",
                        "stack": req.stack,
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
                    "stack": req.stack,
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
                    "stack": req.stack,
                    "previous_commit": prev_commit,
                    "deployed_commit": prev_commit,
                    "failed_commit": new_commit,
                    "reason": failure_reason,
                    "logs": "\n".join(logs),
                }

            build = self._run(
                self._compose_cmd(compose_file, ["build"]),
                cwd=compose_file.parent,
                timeout=600.0,
            )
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

            healthy, reason = self._wait_for_health(compose_file, health_url, req.health_timeout_sec)
            if not healthy:
                logs.append(f"[health:error] {reason}")
                return _perform_rollback(f"post-deploy healthcheck failed: {reason}")
            logs.append(f"[health] OK ({reason})")

            return {
                "status": "deployed",
                "stack": req.stack,
                "previous_commit": prev_commit,
                "deployed_commit": new_commit,
                "reason": reason,
                "logs": "\n".join(logs),
            }

    def rollback_stack(self, req: RollbackRequestBody) -> dict[str, Any]:
        compose_file = self.validate_stack(req.stack)
        health_url = _validate_health_url(req.health_url or DEFAULT_STACK_HEALTH_URLS.get(req.stack, ""))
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
            healthy, reason = self._wait_for_health(compose_file, health_url, req.health_timeout_sec)
            logs.append(f"[rollback:health] ok={healthy} ({reason})")
            head = self._git(["rev-parse", "HEAD"]).stdout.strip()
            return {
                "status": "rolled_back" if healthy else "degraded",
                "stack": req.stack,
                "deployed_commit": head,
                "reason": reason,
                "logs": "\n".join(logs),
            }


def create_service(
    *,
    stacks_root: Path | str | None = None,
    allowed_stacks: set[str] | None = None,
    internal_token: str | None = None,
    ssh_key_path: Path | str | None = None,
    known_hosts_path: Path | str | None = None,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] = _default_cmd_runner,
    http_checker: Callable[[str, float], tuple[bool, str]] = _default_http_checker,
) -> DeployerService:
    root = Path(stacks_root or os.environ.get("STACKS_ROOT", "/opt/testudines-stacks"))
    allowed = (
        {s for s in allowed_stacks if s not in FORBIDDEN_SELF_STACKS}
        if allowed_stacks is not None
        else _parse_allowed_stacks(os.environ.get("EVOLVER_ALLOWED_STACKS", "study-hub"))
    )
    token = internal_token if internal_token is not None else os.environ.get("DEPLOYER_INTERNAL_TOKEN", "")
    raw_key = ssh_key_path if ssh_key_path is not None else os.environ.get("DEPLOYER_GIT_SSH_KEY", "/ssh/id_ed25519_agent")
    raw_kh = known_hosts_path if known_hosts_path is not None else os.environ.get("DEPLOYER_GIT_KNOWN_HOSTS", "/ssh/known_hosts")
    return DeployerService(
        stacks_root=root,
        allowed_stacks=allowed,
        internal_token=token,
        ssh_key_path=Path(raw_key) if str(raw_key).strip() else None,
        known_hosts_path=Path(raw_kh) if str(raw_kh).strip() else None,
        cmd_runner=cmd_runner,
        http_checker=http_checker,
    )


def create_app(svc: DeployerService | None = None) -> Any:
    if FastAPI is None:
        raise RuntimeError("FastAPI is not installed in this Python environment.")
    service = svc or create_service()
    app = FastAPI(title="Testudines GitOps Deployer", version="1.0.0")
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
        return {
            "status": "ok",
            "allowed_stacks": sorted(service.allowed_stacks),
            "stacks_root_exists": service.stacks_root.is_dir(),
        }

    @app.get("/api/stacks", dependencies=[Depends(_require_auth)])
    def list_stacks() -> dict[str, Any]:
        return {"stacks": service.list_stacks()}

    @app.post("/api/deploy", dependencies=[Depends(_require_auth)])
    def deploy(body: DeployRequestBody) -> dict[str, Any]:
        return service.deploy_stack(body)

    @app.post("/api/rollback", dependencies=[Depends(_require_auth)])
    def rollback(body: RollbackRequestBody) -> dict[str, Any]:
        return service.rollback_stack(body)

    return app


app = create_app() if (FastAPI is not None and os.environ.get("DEPLOYER_SKIP_AUTOCREATE") != "1") else None
