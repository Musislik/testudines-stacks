"""Declarative target registry and Gate 1 path policies for GitOps Evolver.

Because GitOps Evolver runs ABOVE application containers and deploys via `gitops-deployer`,
stack targets MAY safely modify Dockerfiles, requirements files, compose.yaml, Python code,
templates, and tests -- while still forbidding `.env*`, `.git`, secrets, and self-mutation
of `gitops-evolver`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROTECTED_STACKS = frozenset({"gitops-evolver", "dockge", "tailscale"})

SANDBOX_STRIP_ENV_VARS = (
    "GIT_SSH_COMMAND",
    "EVOLVER_GIT_SSH_KEY",
    "EVOLVER_GIT_KNOWN_HOSTS",
    "EVOLVER_STACKS_REPO_DIR",
    "DEPLOYER_INTERNAL_TOKEN",
    "DEPLOYER_URL",
)


def parse_allowed_stacks(raw: str | None = None) -> set[str]:
    val = raw if raw is not None else os.environ.get("EVOLVER_ALLOWED_STACKS", "study-hub")
    return {s.strip() for s in val.split(",") if s.strip() and s.strip() not in PROTECTED_STACKS}

ALLOWED_VAULT_ROOT_FILES = frozenset(
    {
        "AGENTS.md",
        "README.md",
        "LaTeX Makra.md",
    }
)


@dataclass(frozen=True)
class EvolutionTarget:
    name: str
    kind: str  # "stack" | "vault"
    description: str
    stack_dir: str = ""  # relative path inside testudines-stacks, e.g. "stacks/study-hub"
    health_url: str = ""
    include_vault: bool = False


BUILTIN_TARGETS: dict[str, EvolutionTarget] = {
    "study-hub": EvolutionTarget(
        name="study-hub",
        kind="stack",
        description="Modular Study Hub (study-web, study-worker, study-syncthing) + Study Vault system tooling",
        stack_dir="stacks/study-hub",
        health_url="http://study-web:3040/api/health",
        include_vault=True,
    ),
    "study-vault": EvolutionTarget(
        name="study-vault",
        kind="vault",
        description="Study Vault tooling only (scripts/, .agents/skills/, 98_Sablony/, AGENTS.md, LaTeX Makra.md)",
        stack_dir="",
        health_url="",
        include_vault=True,
    ),
}


def get_target(name: str, allowed_stacks: set[str] | None = None) -> EvolutionTarget:
    clean = (name or "study-hub").strip()
    if clean in BUILTIN_TARGETS:
        target = BUILTIN_TARGETS[clean]
        if target.kind == "stack" and allowed_stacks is not None and target.name not in allowed_stacks:
            raise ValueError(f"Target stack '{clean}' is not in allowed stacks ({sorted(allowed_stacks)}).")
        return target

    # Dynamic support for any other allowlisted stack in testudines-stacks/stacks/<name>
    if clean in PROTECTED_STACKS:
        raise ValueError(f"Stack '{clean}' is protected and cannot be evolved automatically.")
    if allowed_stacks is not None and clean not in allowed_stacks:
        raise ValueError(f"Unknown or disallowed target '{clean}'.")
    return EvolutionTarget(
        name=clean,
        kind="stack",
        description=f"Homelab stack stacks/{clean}",
        stack_dir=f"stacks/{clean}",
        health_url="",
        include_vault=False,
    )


def list_targets(allowed_stacks: set[str] | None = None) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, tgt in BUILTIN_TARGETS.items():
        if tgt.kind == "stack" and allowed_stacks is not None and name not in allowed_stacks:
            continue
        items.append({"name": tgt.name, "kind": tgt.kind, "description": tgt.description})
        seen.add(name)
    for stack in sorted(allowed_stacks or set()):
        if stack in seen or stack in PROTECTED_STACKS:
            continue
        items.append({"name": stack, "kind": "stack", "description": f"Homelab stack stacks/{stack}"})
    return items


def is_allowed_vault_system_path(rel_path: str) -> bool:
    rel = rel_path.strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return False
    if any(part.startswith(".git") or part == "__pycache__" for part in Path(rel).parts):
        return False
    if rel in ALLOWED_VAULT_ROOT_FILES:
        return True
    if rel.startswith("scripts/") and Path(rel).suffix.lower() in {".py", ".sh"}:
        return True
    if rel.startswith(".agents/skills/") and Path(rel).suffix.lower() in {".md", ".py", ".sh"}:
        return True
    if rel.startswith("98_Sablony/") and rel.lower().endswith(".md"):
        return True
    if rel.startswith("docs/") and rel.lower().endswith(".md"):
        return True
    return False


def is_allowed_stack_path(stack_name: str, rel_path: str) -> bool:
    """Validate modifiable files inside `stacks/<stack_name>/` (now permits Dockerfiles, requirements, compose.yaml)."""
    if stack_name in PROTECTED_STACKS:
        return False
    rel = rel_path.strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return False
    name = Path(rel).name
    if name.startswith(".env") or name.endswith(".key") or name.endswith(".pem") or name.endswith(".db"):
        return False
    if any(part in {"__pycache__", ".git", ".pytest_cache"} or part.startswith(".") for part in Path(rel).parts):
        return False

    if rel in {"README.md", "compose.yaml"}:
        return True
    if name.startswith("Dockerfile") or (name.startswith("requirements") and name.endswith(".txt")):
        return True
    suffix = Path(rel).suffix.lower()
    if suffix in {".py", ".html", ".css", ".js", ".yaml", ".yml", ".json", ".md", ".sh", ".toml"}:
        return True
    return False


def is_protected_deletion(stack_name: str, rel_path: str) -> bool:
    rel = rel_path.strip().lstrip("/")
    if rel == "compose.yaml":
        return True
    if stack_name == "study-hub" and rel in {"app/main.py", "app/worker.py", "app/db.py", "app/vault.py"}:
        return True
    return False
