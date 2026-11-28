#!/usr/bin/env python3
"""Bidirectional GitHub <-> Forgejo repository and branch synchronizer."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


class ApiClient:
    """Minimal JSON HTTP client using Python standard library."""

    def __init__(self, base_url: str, headers: dict[str, str]):
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Accept": "application/json",
            "User-Agent": "forgejo-github-sync/1.0",
            **headers,
        }

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        timeout: int = 30,
    ) -> tuple[int, dict | list | None]:
        url = f"{self.base_url}{path}"
        data = None
        headers = dict(self.headers)
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} on {method} {url}: {body}") from exc


def fetch_paginated(client: ApiClient, path_template: str) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        sep = "&" if "?" in path_template else "?"
        _, data = client.request("GET", f"{path_template}{sep}page={page}")
        if not data:
            break
        if not isinstance(data, list):
            raise RuntimeError(f"Expected list response from {path_template}, got {type(data).__name__}")
        items.extend(data)
        page += 1
    return items


def run_git(
    args: list[str],
    cwd: Path,
    username: str | None = None,
    token: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token is not None:
        env["GIT_ASKPASS"] = "/usr/local/bin/git-askpass.sh"
        env["SYNC_GIT_USERNAME"] = username or "x-access-token"
        env["SYNC_GIT_TOKEN"] = token

    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def ensure_bare_repo(cache_dir: Path, repo_name: str) -> Path:
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", repo_name)
    repo_dir = cache_dir / f"{safe_name}.git"
    if not (repo_dir / "HEAD").exists():
        repo_dir.mkdir(parents=True, exist_ok=True)
        run_git(["init", "--bare"], cwd=repo_dir)
    return repo_dir


def list_remote_refs(repo_dir: Path, prefix: str) -> dict[str, str]:
    proc = run_git(["for-each-ref", "--format=%(refname) %(objectname)", prefix], cwd=repo_dir)
    refs: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        refname, sha = line.split(" ", 1)
        branch = refname[len(prefix) :]
        refs[branch] = sha
    return refs


def is_ancestor(repo_dir: Path, older_sha: str, newer_sha: str) -> bool:
    proc = run_git(["merge-base", "--is-ancestor", older_sha, newer_sha], cwd=repo_dir, check=False)
    return proc.returncode == 0


def list_github_repos(gh: ApiClient, owner: str) -> tuple[dict[str, dict], bool]:
    _, me = gh.request("GET", "/user")
    is_user_self = isinstance(me, dict) and me.get("login", "").lower() == owner.lower()

    if is_user_self:
        raw_repos = fetch_paginated(gh, "/user/repos?affiliation=owner&per_page=100")
        is_org = False
    else:
        try:
            raw_repos = fetch_paginated(gh, f"/orgs/{urllib.parse.quote(owner)}/repos?per_page=100")
            is_org = True
        except RuntimeError:
            raw_repos = fetch_paginated(gh, f"/users/{urllib.parse.quote(owner)}/repos?per_page=100")
            is_org = False

    repos: dict[str, dict] = {}
    for repo in raw_repos:
        if repo.get("fork"):
            continue
        if (repo.get("owner") or {}).get("login", "").lower() != owner.lower():
            continue
        repos[repo["name"]] = repo
    return repos, is_org


def list_forgejo_repos(fj: ApiClient, owner_override: str) -> tuple[dict[str, dict], str, str, bool]:
    _, me = fj.request("GET", "/api/v1/user")
    if not isinstance(me, dict) or not me.get("login"):
        raise RuntimeError("Failed to identify Forgejo token user via /api/v1/user")

    token_user = me["login"]
    target_owner = owner_override or token_user
    is_org = target_owner.lower() != token_user.lower()

    if not is_org:
        raw_repos = fetch_paginated(fj, "/api/v1/user/repos?limit=50")
    else:
        raw_repos = fetch_paginated(fj, f"/api/v1/orgs/{urllib.parse.quote(target_owner)}/repos?limit=50")

    repos: dict[str, dict] = {}
    for repo in raw_repos:
        if repo.get("fork") or repo.get("mirror"):
            continue
        if (repo.get("owner") or {}).get("login", "").lower() != target_owner.lower():
            continue
        repos[repo["name"]] = repo
    return repos, target_owner, token_user, is_org


def create_forgejo_repo(fj: ApiClient, owner: str, is_org: bool, gh_repo: dict) -> dict:
    path = f"/api/v1/orgs/{urllib.parse.quote(owner)}/repos" if is_org else "/api/v1/user/repos"
    payload = {
        "name": gh_repo["name"],
        "private": bool(gh_repo.get("private", True)),
        "description": (gh_repo.get("description") or "")[:255],
        "default_branch": gh_repo.get("default_branch") or "main",
        "auto_init": False,
    }
    _, created = fj.request("POST", path, payload=payload)
    print(f"[sync] Created Forgejo repo '{owner}/{gh_repo['name']}' (private={payload['private']})")
    return created if isinstance(created, dict) else {}


def create_github_repo(gh: ApiClient, owner: str, is_org: bool, fj_repo: dict) -> dict:
    path = f"/orgs/{urllib.parse.quote(owner)}/repos" if is_org else "/user/repos"
    payload = {
        "name": fj_repo["name"],
        "private": True,
        "description": fj_repo.get("description") or "",
        "auto_init": False,
    }
    _, created = gh.request("POST", path, payload=payload)
    print(f"[sync] Created GitHub repo '{owner}/{fj_repo['name']}' (private=True)")
    return created if isinstance(created, dict) else {}


def ensure_divergence_pr(
    fj: ApiClient,
    fj_owner: str,
    repo_name: str,
    base_branch: str,
    sync_branch: str,
    gh_sha: str,
    fj_sha: str,
) -> None:
    open_prs = fetch_paginated(
        fj,
        f"/api/v1/repos/{urllib.parse.quote(fj_owner)}/{urllib.parse.quote(repo_name)}/pulls?state=open&limit=50",
    )
    for pr in open_prs:
        head_ref = (pr.get("head") or {}).get("ref")
        base_ref = (pr.get("base") or {}).get("ref")
        if head_ref == sync_branch and base_ref == base_branch:
            return

    fj.request(
        "POST",
        f"/api/v1/repos/{urllib.parse.quote(fj_owner)}/{urllib.parse.quote(repo_name)}/pulls",
        payload={
            "base": base_branch,
            "head": sync_branch,
            "title": f"Sync: GitHub {base_branch} diverged",
            "body": (
                f"GitHub `{base_branch}` (`{gh_sha}`) diverged from Forgejo `{base_branch}` (`{fj_sha}`).\n"
                "Review and merge this PR to reconcile both branches."
            ),
        },
    )
    print(f"[sync] Opened divergence PR {sync_branch} -> {base_branch} in {fj_owner}/{repo_name}")


def sync_repo_branches(
    repo_name: str,
    cache_dir: Path,
    gh_url: str,
    gh_token: str,
    gh_archived: bool,
    fj: ApiClient,
    fj_url: str,
    fj_owner: str,
    fj_token_user: str,
    fj_token: str,
    push_branches: set[str],
) -> None:
    repo_dir = ensure_bare_repo(cache_dir, repo_name)

    run_git(
        ["fetch", "--prune", gh_url, "+refs/heads/*:refs/remotes/github/*"],
        cwd=repo_dir,
        username="x-access-token",
        token=gh_token,
    )
    run_git(
        ["fetch", "--prune", fj_url, "+refs/heads/*:refs/remotes/forgejo/*"],
        cwd=repo_dir,
        username=fj_token_user,
        token=fj_token,
    )

    gh_branches = list_remote_refs(repo_dir, "refs/remotes/github/")
    fj_branches = list_remote_refs(repo_dir, "refs/remotes/forgejo/")
    all_branches = sorted(set(gh_branches.keys()) | set(fj_branches.keys()))

    for branch in all_branches:
        if branch.startswith("sync/"):
            continue

        gh_sha = gh_branches.get(branch)
        fj_sha = fj_branches.get(branch)

        if gh_sha and not fj_sha:
            print(f"[sync] {repo_name}: GitHub -> Forgejo new branch '{branch}' ({gh_sha[:8]})")
            run_git(
                ["push", fj_url, f"refs/remotes/github/{branch}:refs/heads/{branch}"],
                cwd=repo_dir,
                username=fj_token_user,
                token=fj_token,
            )
            continue

        if fj_sha and not gh_sha:
            if branch in push_branches and not branch.startswith("agent/") and not gh_archived:
                print(f"[sync] {repo_name}: Forgejo -> GitHub new branch '{branch}' ({fj_sha[:8]})")
                run_git(
                    ["push", gh_url, f"refs/remotes/forgejo/{branch}:refs/heads/{branch}"],
                    cwd=repo_dir,
                    username="x-access-token",
                    token=gh_token,
                )
            continue

        if not gh_sha or not fj_sha or gh_sha == fj_sha:
            continue

        if is_ancestor(repo_dir, gh_sha, fj_sha):
            if branch in push_branches and not branch.startswith("agent/") and not gh_archived:
                print(f"[sync] {repo_name}: Forgejo -> GitHub FF '{branch}' ({gh_sha[:8]} -> {fj_sha[:8]})")
                run_git(
                    ["push", gh_url, f"refs/remotes/forgejo/{branch}:refs/heads/{branch}"],
                    cwd=repo_dir,
                    username="x-access-token",
                    token=gh_token,
                )
            continue

        if is_ancestor(repo_dir, fj_sha, gh_sha):
            print(f"[sync] {repo_name}: GitHub -> Forgejo FF '{branch}' ({fj_sha[:8]} -> {gh_sha[:8]})")
            run_git(
                ["push", fj_url, f"refs/remotes/github/{branch}:refs/heads/{branch}"],
                cwd=repo_dir,
                username=fj_token_user,
                token=fj_token,
            )
            continue

        sync_branch = f"sync/github-{branch}"
        if fj_branches.get(sync_branch) == gh_sha:
            continue

        print(f"[sync] {repo_name}: branch '{branch}' diverged (FJ={fj_sha[:8]}, GH={gh_sha[:8]})")
        run_git(
            ["push", "-f", fj_url, f"refs/remotes/github/{branch}:refs/heads/{sync_branch}"],
            cwd=repo_dir,
            username=fj_token_user,
            token=fj_token,
        )
        ensure_divergence_pr(fj, fj_owner, repo_name, branch, sync_branch, gh_sha, fj_sha)


def run_sync_cycle() -> None:
    gh_owner = env_str("GITHUB_MIRROR_OWNER")
    gh_token = env_str("GITHUB_MIRROR_TOKEN")
    fj_token = env_str("FORGEJO_SYNC_TOKEN")
    fj_owner_override = env_str("FORGEJO_SYNC_OWNER")
    fj_base_url = env_str("FORGEJO_INTERNAL_URL", "http://forgejo:3000").rstrip("/")
    push_branches = {
        b.strip()
        for b in env_str("GITHUB_SYNC_PUSH_BRANCHES", "main,master,releases").split(",")
        if b.strip()
    }
    cache_dir = Path(env_str("GITHUB_SYNC_CACHE_DIR", "/cache"))
    cache_dir.mkdir(parents=True, exist_ok=True)

    if not gh_owner or not gh_token or not fj_token:
        print(
            "[sync] Waiting for GITHUB_MIRROR_OWNER, GITHUB_MIRROR_TOKEN, and FORGEJO_SYNC_TOKEN in .env.",
            flush=True,
        )
        return

    gh = ApiClient(
        "https://api.github.com",
        {
            "Authorization": f"Bearer {gh_token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    fj = ApiClient(fj_base_url, {"Authorization": f"token {fj_token}"})

    gh_repos, gh_is_org = list_github_repos(gh, gh_owner)
    fj_repos, fj_owner, fj_token_user, fj_is_org = list_forgejo_repos(fj, fj_owner_override)

    for name, gh_repo in sorted(gh_repos.items()):
        if name not in fj_repos:
            fj_repos[name] = create_forgejo_repo(fj, fj_owner, fj_is_org, gh_repo)

    for name, fj_repo in sorted(fj_repos.items()):
        if name not in gh_repos:
            gh_repos[name] = create_github_repo(gh, gh_owner, gh_is_org, fj_repo)

    all_repo_names = sorted(set(gh_repos.keys()) | set(fj_repos.keys()))
    print(f"[sync] Syncing {len(all_repo_names)} repositories ({gh_owner} <-> {fj_owner})...", flush=True)

    for name in all_repo_names:
        gh_repo = gh_repos[name]
        gh_url = f"https://github.com/{gh_owner}/{name}.git"
        fj_url = f"{fj_base_url}/{fj_owner}/{name}.git"
        try:
            sync_repo_branches(
                repo_name=name,
                cache_dir=cache_dir,
                gh_url=gh_url,
                gh_token=gh_token,
                gh_archived=bool(gh_repo.get("archived", False)),
                fj=fj,
                fj_url=fj_url,
                fj_owner=fj_owner,
                fj_token_user=fj_token_user,
                fj_token=fj_token,
                push_branches=push_branches,
            )
        except Exception as exc:
            print(f"[sync] ERROR in '{name}': {exc}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run a single sync cycle and exit")
    args = parser.parse_args()

    interval = max(60, int(env_str("GITHUB_SYNC_INTERVAL", "900")))
    while True:
        try:
            run_sync_cycle()
        except Exception as exc:
            print(f"[sync] Cycle failed: {exc}", file=sys.stderr, flush=True)
        if args.once:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
