"""Unified declarative target registry and Gate 1 path policies for GitOps Evolver.

`targets.yaml` (versioned in Git and mounted read-only into all services) is the single source
of truth for every evolution target -- homelab stacks, study vault, and external Git repositories.
Hardcoded `PROTECTED_STACKS` and `GLOBAL_PROTECTED_PATTERNS` can never be overridden by config.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

PROTECTED_STACKS = frozenset({"gitops-evolver", "dockge", "tailscale"})

GLOBAL_PROTECTED_PATTERNS: tuple[str, ...] = (
    ".git",
    ".git/**",
    ".env*",
    "**/.env*",
    "*.key",
    "**/*.key",
    "*.pem",
    "**/*.pem",
    "*.db",
    "**/*.db",
    "__pycache__",
    "__pycache__/**",
    "**/__pycache__/**",
    ".pytest_cache",
    ".pytest_cache/**",
    "**/.pytest_cache/**",
)

SANDBOX_STRIP_ENV_VARS = (
    "GIT_SSH_COMMAND",
    "EVOLVER_GIT_SSH_KEY",
    "EVOLVER_GIT_KNOWN_HOSTS",
    "EVOLVER_STACKS_REPO_DIR",
    "DEPLOYER_INTERNAL_TOKEN",
    "DEPLOYER_URL",
)

_TARGET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_DEPLOY_MODES = frozenset({"none", "local_compose", "ssh_script"})


def env_var_name_for_target(name: str) -> str:
    """Convert target name (e.g. `study-vault`) into `EVOLVER_REPO_STUDY_VAULT`."""
    sanitized = re.sub(r"[^A-Za-z0-9]+", "_", (name or "").strip()).strip("_").upper()
    return f"EVOLVER_REPO_{sanitized}"


def _clean_subdir(raw: str) -> str:
    sub = (raw or "").strip().strip("/")
    if not sub:
        return ""
    if "\\" in sub or ".." in PurePosixPath(sub).parts:
        raise ValueError(f"Unsafe git.subdir value: '{raw}'")
    return PurePosixPath(sub).as_posix()


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob pattern supporting `*`, `?`, and `**` path segments."""
    pat = pattern.strip().lstrip("/").replace("\\", "/")
    out: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                # `**/` matches zero or more directories; trailing `**` matches anything
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            end = pat.find("]", i + 1)
            if end == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                out.append(pat[i : end + 1])
                i = end + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _matches_glob(rel_path: str, pattern: str) -> bool:
    return bool(_glob_to_regex(pattern).match(rel_path))


def _str_tuple(raw: Any, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"Expected list for '{field_name}', got {type(raw).__name__}")
    return tuple(str(item).strip() for item in raw if str(item).strip())


@dataclass(frozen=True)
class TargetGitConfig:
    repo_key: str = ""
    local_path: str = ""
    remote: str = "forgejo"
    repo_url: str = ""
    default_branch: str = "master"
    subdir: str = ""


@dataclass(frozen=True)
class TargetPathsConfig:
    allowed: tuple[str, ...] = ()
    protected: tuple[str, ...] = ()
    protected_deletions: tuple[str, ...] = ()


@dataclass(frozen=True)
class TargetVerifyConfig:
    compile_check: bool = True
    env: dict[str, str] = field(default_factory=dict)
    checks: tuple[str, ...] = ()


@dataclass(frozen=True)
class TargetDeployConfig:
    mode: str = "none"  # "none" | "local_compose" | "ssh_script"
    stack: str = ""
    host: str = ""
    port: int = 22
    user: str = ""
    ssh_key_path: str = ""
    known_hosts_path: str = ""
    remote_script: str = ""
    health_url: str = ""
    health_timeout_sec: int = 90


@dataclass(frozen=True)
class TargetConfig:
    name: str
    enabled: bool = True
    description: str = ""
    companion_targets: tuple[str, ...] = ()
    git: TargetGitConfig = field(default_factory=TargetGitConfig)
    paths: TargetPathsConfig = field(default_factory=TargetPathsConfig)
    verify: TargetVerifyConfig = field(default_factory=TargetVerifyConfig)
    deploy: TargetDeployConfig = field(default_factory=TargetDeployConfig)

    def to_summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "description": self.description,
            "companion_targets": list(self.companion_targets),
            "repo_key": self.git.repo_key,
            "local_path": self.git.local_path,
            "repo_url": self.git.repo_url,
            "remote": self.git.remote,
            "default_branch": self.git.default_branch,
            "subdir": self.git.subdir,
            "deploy_mode": self.deploy.mode,
            "deploy_stack": self.deploy.stack,
            "deploy_host": self.deploy.host,
        }


def _parse_target(name: str, raw: dict[str, Any]) -> TargetConfig:
    clean_name = (name or "").strip()
    if not _TARGET_NAME_RE.match(clean_name):
        raise ValueError(f"Invalid target name '{name}'.")
    if clean_name in PROTECTED_STACKS:
        raise ValueError(f"Target '{clean_name}' is protected and cannot be registered.")
    if not isinstance(raw, dict):
        raise ValueError(f"Target '{clean_name}' definition must be a mapping.")

    git_raw = raw.get("git") or {}
    if not isinstance(git_raw, dict):
        raise ValueError(f"Target '{clean_name}': 'git' must be a mapping.")
    subdir = _clean_subdir(str(git_raw.get("subdir") or ""))
    if subdir:
        parts = PurePosixPath(subdir).parts
        if len(parts) >= 2 and parts[0] == "stacks" and parts[1] in PROTECTED_STACKS:
            raise ValueError(f"Target '{clean_name}' cannot point subdir to protected stack '{subdir}'.")

    git_cfg = TargetGitConfig(
        repo_key=(str(git_raw.get("repo_key") or "").strip() or clean_name),
        local_path=str(git_raw.get("local_path") or "").strip(),
        remote=(str(git_raw.get("remote") or "forgejo").strip() or "forgejo"),
        repo_url=str(git_raw.get("repo_url") or "").strip(),
        default_branch=(str(git_raw.get("default_branch") or "master").strip() or "master"),
        subdir=subdir,
    )

    paths_raw = raw.get("paths") or {}
    if not isinstance(paths_raw, dict):
        raise ValueError(f"Target '{clean_name}': 'paths' must be a mapping.")
    paths_cfg = TargetPathsConfig(
        allowed=_str_tuple(paths_raw.get("allowed"), f"{clean_name}.paths.allowed"),
        protected=_str_tuple(paths_raw.get("protected"), f"{clean_name}.paths.protected"),
        protected_deletions=_str_tuple(
            paths_raw.get("protected_deletions"),
            f"{clean_name}.paths.protected_deletions",
        ),
    )

    verify_raw = raw.get("verify") or {}
    if not isinstance(verify_raw, dict):
        raise ValueError(f"Target '{clean_name}': 'verify' must be a mapping.")
    env_raw = verify_raw.get("env") or {}
    if not isinstance(env_raw, dict):
        raise ValueError(f"Target '{clean_name}': 'verify.env' must be a mapping.")
    verify_cfg = TargetVerifyConfig(
        compile_check=bool(verify_raw.get("compile_check", True)),
        env={str(k): str(v) for k, v in env_raw.items()},
        checks=_str_tuple(verify_raw.get("checks"), f"{clean_name}.verify.checks"),
    )

    deploy_raw = raw.get("deploy") or {}
    if not isinstance(deploy_raw, dict):
        raise ValueError(f"Target '{clean_name}': 'deploy' must be a mapping.")
    mode = (str(deploy_raw.get("mode") or "none").strip() or "none")
    if mode not in _DEPLOY_MODES:
        raise ValueError(f"Target '{clean_name}': invalid deploy.mode '{mode}' (expected {sorted(_DEPLOY_MODES)}).")
    stack_name = str(deploy_raw.get("stack") or "").strip()
    if mode == "local_compose":
        stack_name = stack_name or clean_name
        if stack_name in PROTECTED_STACKS:
            raise ValueError(f"Target '{clean_name}' cannot deploy protected stack '{stack_name}'.")
    deploy_cfg = TargetDeployConfig(
        mode=mode,
        stack=stack_name,
        host=str(deploy_raw.get("host") or "").strip(),
        port=int(deploy_raw.get("port") or 22),
        user=str(deploy_raw.get("user") or "").strip(),
        ssh_key_path=str(deploy_raw.get("ssh_key_path") or "").strip(),
        known_hosts_path=str(deploy_raw.get("known_hosts_path") or "").strip(),
        remote_script=str(deploy_raw.get("remote_script") or "").strip(),
        health_url=str(deploy_raw.get("health_url") or "").strip(),
        health_timeout_sec=int(deploy_raw.get("health_timeout_sec") or 90),
    )

    return TargetConfig(
        name=clean_name,
        enabled=bool(raw.get("enabled", True)),
        description=str(raw.get("description") or "").strip(),
        companion_targets=_str_tuple(raw.get("companion_targets"), f"{clean_name}.companion_targets"),
        git=git_cfg,
        paths=paths_cfg,
        verify=verify_cfg,
        deploy=deploy_cfg,
    )


def load_targets_yaml(path: Path) -> dict[str, TargetConfig]:
    """Parse and validate a `targets.yaml` file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top-level YAML must be a mapping.")
    version = data.get("version", 1)
    if version != 1:
        raise ValueError(f"{path}: unsupported targets.yaml version '{version}' (expected 1).")
    raw_targets = data.get("targets") or {}
    if not isinstance(raw_targets, dict):
        raise ValueError(f"{path}: 'targets' must be a mapping.")

    parsed: dict[str, TargetConfig] = {}
    for name, raw_cfg in raw_targets.items():
        cfg = _parse_target(str(name), raw_cfg)
        parsed[cfg.name] = cfg
    return parsed


class TargetRegistry:
    """Thread-safe, mtime-cached loader for `targets.yaml`."""

    def __init__(self, targets_file: Path | str | None = None):
        raw_path = targets_file if targets_file is not None else os.environ.get("EVOLVER_TARGETS_FILE", "/config/targets.yaml")
        self.targets_file = Path(raw_path)
        self._mtime_ns: int | None = None
        self._targets: dict[str, TargetConfig] = {}

    def _ensure_loaded(self, *, force: bool = False) -> None:
        if not self.targets_file.is_file():
            raise FileNotFoundError(f"Targets config not found: {self.targets_file}")
        mtime_ns = self.targets_file.stat().st_mtime_ns
        if force or self._mtime_ns != mtime_ns or not self._targets:
            self._targets = load_targets_yaml(self.targets_file)
            self._mtime_ns = mtime_ns

    def reload(self) -> dict[str, TargetConfig]:
        self._ensure_loaded(force=True)
        return dict(self._targets)

    def get(self, name: str, *, include_disabled: bool = False) -> TargetConfig:
        clean = (name or "").strip()
        if clean in PROTECTED_STACKS:
            raise ValueError(f"Target '{clean}' is protected and cannot be evolved automatically.")
        self._ensure_loaded()
        tgt = self._targets.get(clean)
        if tgt is None:
            raise ValueError(f"Unknown target '{clean}'.")
        if not include_disabled and not tgt.enabled:
            raise ValueError(f"Target '{clean}' is disabled in {self.targets_file.name}.")
        return tgt

    def list_targets(self, *, include_disabled: bool = False) -> list[TargetConfig]:
        self._ensure_loaded()
        items = list(self._targets.values())
        if not include_disabled:
            items = [t for t in items if t.enabled]
        return items

    def list_summaries(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        return [t.to_summary() for t in self.list_targets(include_disabled=include_disabled)]

    def resolve_job_targets(
        self,
        primary_or_names: str | list[str] | tuple[str, ...],
        *,
        include_companions: bool = True,
    ) -> list[TargetConfig]:
        """Resolve one or more target names into an ordered, deduplicated list of enabled `TargetConfig`."""
        names = [primary_or_names] if isinstance(primary_or_names, str) else list(primary_or_names)
        resolved: list[TargetConfig] = []
        seen: set[str] = set()

        for raw in names:
            clean = (raw or "").strip()
            if not clean:
                continue
            tgt = self.get(clean)
            if tgt.name not in seen:
                resolved.append(tgt)
                seen.add(tgt.name)
            if include_companions:
                for comp in tgt.companion_targets:
                    if comp in seen:
                        continue
                    comp_tgt = self.get(comp)
                    resolved.append(comp_tgt)
                    seen.add(comp_tgt.name)

        if not resolved:
            raise ValueError("At least one enabled target must be specified.")
        return resolved


def is_allowed_path(target: TargetConfig, rel_path: str) -> bool:
    """Validate a relative POSIX path against global denylist and target allow/protect globs."""
    if target.name in PROTECTED_STACKS or target.deploy.stack in PROTECTED_STACKS:
        return False
    raw = (rel_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        return False
    parts = PurePosixPath(raw).parts
    if ".." in parts:
        return False
    rel = PurePosixPath(raw).as_posix()

    for pat in GLOBAL_PROTECTED_PATTERNS:
        if _matches_glob(rel, pat):
            return False
    for pat in target.paths.protected:
        if _matches_glob(rel, pat):
            return False
    if not target.paths.allowed:
        return False
    return any(_matches_glob(rel, pat) for pat in target.paths.allowed)


def is_protected_deletion(target: TargetConfig, rel_path: str) -> bool:
    rel = PurePosixPath((rel_path or "").strip().replace("\\", "/").lstrip("/")).as_posix()
    if target.deploy.mode == "local_compose" and rel == "compose.yaml":
        return True
    return any(_matches_glob(rel, pat) for pat in target.paths.protected_deletions)
