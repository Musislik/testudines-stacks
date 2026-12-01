#!/usr/bin/env python3
"""Bidirectional Nextcloud WebDAV <-> Forgejo main synchronizer and 00_Inbox watcher."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


DAV_NS = "{DAV:}"
PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<d:propfind xmlns:d="DAV:">'
    "<d:prop>"
    "<d:getetag/>"
    "<d:getlastmodified/>"
    "<d:getcontentlength/>"
    "<d:resourcetype/>"
    "</d:prop>"
    "</d:propfind>"
)


def env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_etag(value: str | None) -> str:
    if not value:
        return ""
    etag = value.strip()
    if etag.startswith("W/"):
        etag = etag[2:].strip()
    return etag.strip('"')


@dataclass(frozen=True)
class SyncConfig:
    forgejo_url: str
    forgejo_token: str
    forgejo_owner: str
    forgejo_repo: str
    forgejo_branch: str
    agent_label: str
    webdav_url: str
    webdav_user: str
    webdav_password: str
    webdav_host_header: str
    interval_sec: int
    cache_dir: Path
    inbox_dirs: tuple[str, ...]
    extra_ignores: tuple[str, ...]

    @classmethod
    def from_env(cls) -> "SyncConfig":
        inbox_raw = env_str("NOTES_INBOX_DIRS", "")
        inbox_dirs = tuple(
            p.strip().strip("/") for p in inbox_raw.split(",") if p.strip().strip("/")
        )
        ignores_raw = env_str("NOTES_SYNC_EXTRA_IGNORES", "")
        extra_ignores = tuple(p.strip() for p in ignores_raw.split(",") if p.strip())
        return cls(
            forgejo_url=env_str("FORGEJO_INTERNAL_URL", "http://forgejo:3000").rstrip("/"),
            forgejo_token=env_str("FORGEJO_NOTES_TOKEN") or env_str("FORGEJO_SYNC_TOKEN"),
            forgejo_owner=env_str("FORGEJO_NOTES_OWNER") or env_str("FORGEJO_SYNC_OWNER"),
            forgejo_repo=env_str("FORGEJO_NOTES_REPO", "notes"),
            forgejo_branch=env_str("FORGEJO_NOTES_BRANCH", "main"),
            agent_label=env_str("FORGEJO_AGENT_LABEL", "agent"),
            webdav_url=env_str("NEXTCLOUD_WEBDAV_URL").rstrip("/"),
            webdav_user=env_str("NEXTCLOUD_USER") or env_str("NEXTCLOUD_WEBDAV_USER"),
            webdav_password=env_str("NEXTCLOUD_PASSWORD") or env_str("NEXTCLOUD_WEBDAV_PASSWORD"),
            webdav_host_header=env_str("NEXTCLOUD_HOST_HEADER"),
            interval_sec=max(30, int(env_str("NOTES_SYNC_INTERVAL", "90"))),
            cache_dir=Path(env_str("NOTES_SYNC_CACHE_DIR", "/cache")),
            inbox_dirs=inbox_dirs,
            extra_ignores=extra_ignores,
        )

    def missing_required(self) -> list[str]:
        missing: list[str] = []
        if not self.forgejo_token:
            missing.append("FORGEJO_NOTES_TOKEN/FORGEJO_SYNC_TOKEN")
        if not self.webdav_url:
            missing.append("NEXTCLOUD_WEBDAV_URL")
        if not self.webdav_user:
            missing.append("NEXTCLOUD_USER")
        if not self.webdav_password:
            missing.append("NEXTCLOUD_PASSWORD")
        return missing


@dataclass
class WebDavEntry:
    rel_path: str
    etag: str
    size: int
    last_modified: str


class ApiClient:
    """Minimal JSON HTTP client for Forgejo API."""

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Accept": "application/json",
            "Authorization": f"token {token}",
            "User-Agent": "forgejo-nextcloud-notes-sync/1.0",
        }

    def request(
        self,
        method: str,
        path: str,
        payload: dict | list | None = None,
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


class WebDavClient:
    """Nextcloud WebDAV client using Depth: 1 directory traversal."""

    def __init__(self, base_url: str, username: str, password: str, host_header: str = ""):
        parts = urllib.parse.urlsplit(base_url.rstrip("/"))
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.base_path = urllib.parse.unquote(parts.path).rstrip("/")
        creds = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        self.auth_header = f"Basic {creds}"
        self.host_header = host_header
        self._ensured_dirs: set[str] = set()

    def file_url(self, rel_path: str, is_dir: bool = False) -> str:
        rel_clean = rel_path.strip("/")
        full_path = f"{self.base_path}/{rel_clean}" if rel_clean else self.base_path
        encoded_path = urllib.parse.quote(full_path, safe="/")
        if is_dir and not encoded_path.endswith("/"):
            encoded_path += "/"
        return f"{self.origin}{encoded_path}"

    def _request(
        self,
        method: str,
        rel_path: str,
        is_dir: bool = False,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 60,
    ) -> tuple[int, dict[str, str], bytes]:
        url = self.file_url(rel_path, is_dir=is_dir)
        req_headers = {
            "Authorization": self.auth_header,
            "User-Agent": "forgejo-nextcloud-notes-sync/1.0",
        }
        if self.host_header:
            req_headers["Host"] = self.host_header
        if headers:
            req_headers.update(headers)

        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise WebDavHttpError(exc.code, method, url, body) from exc

    def propfind_dir(self, rel_dir: str) -> tuple[list[str], list[WebDavEntry]]:
        _, _, raw = self._request(
            "PROPFIND",
            rel_dir,
            is_dir=True,
            data=PROPFIND_BODY.encode("utf-8"),
            headers={
                "Depth": "1",
                "Content-Type": "application/xml; charset=utf-8",
            },
        )
        root = ET.fromstring(raw)
        current_decoded = (
            f"{self.base_path}/{rel_dir.strip('/')}".rstrip("/")
            if rel_dir.strip("/")
            else self.base_path
        )

        subdirs: list[str] = []
        files: list[WebDavEntry] = []

        for resp_el in root.findall(f"{DAV_NS}response"):
            href_el = resp_el.find(f"{DAV_NS}href")
            if href_el is None or not href_el.text:
                continue
            href_path = urllib.parse.unquote(urllib.parse.urlsplit(href_el.text).path).rstrip("/")
            if href_path == current_decoded:
                continue

            prefix = self.base_path + "/"
            if not href_path.startswith(prefix):
                continue
            rel_path = href_path[len(prefix) :]
            if not rel_path:
                continue

            prop = self._extract_ok_prop(resp_el)
            if prop is None:
                continue

            res_type = prop.find(f"{DAV_NS}resourcetype")
            is_collection = res_type is not None and res_type.find(f"{DAV_NS}collection") is not None
            if is_collection:
                subdirs.append(rel_path)
                continue

            etag = normalize_etag(self._child_text(prop, "getetag"))
            last_mod = self._child_text(prop, "getlastmodified")
            size_text = self._child_text(prop, "getcontentlength")
            size = int(size_text) if size_text.isdigit() else 0
            files.append(
                WebDavEntry(
                    rel_path=rel_path,
                    etag=etag,
                    size=size,
                    last_modified=last_mod,
                )
            )

        return subdirs, files

    @staticmethod
    def _extract_ok_prop(resp_el: ET.Element) -> ET.Element | None:
        for propstat in resp_el.findall(f"{DAV_NS}propstat"):
            status_el = propstat.find(f"{DAV_NS}status")
            if status_el is not None and status_el.text and " 200 " in status_el.text:
                prop = propstat.find(f"{DAV_NS}prop")
                if prop is not None:
                    return prop
        return resp_el.find(f"{DAV_NS}propstat/{DAV_NS}prop")

    @staticmethod
    def _child_text(parent: ET.Element, local_name: str) -> str:
        el = parent.find(f"{DAV_NS}{local_name}")
        return (el.text or "").strip() if el is not None else ""

    def walk(
        self,
        inbox_dirs: tuple[str, ...],
        ignore_matcher: "GitIgnoreMatcher",
    ) -> tuple[dict[str, WebDavEntry], dict[str, WebDavEntry]]:
        files: dict[str, WebDavEntry] = {}
        inbox_pdfs: dict[str, WebDavEntry] = {}
        queue: list[str] = [""]

        while queue:
            current_dir = queue.pop(0)
            subdirs, dir_files = self.propfind_dir(current_dir)

            dir_probes = [f"{s.strip('/')}/" for s in subdirs]
            file_probes = [e.rel_path for e in dir_files]
            ignored_dirs, ignored_files = ignore_matcher.match_batch(dir_probes, file_probes)

            for subdir in sorted(subdirs):
                if f"{subdir.strip('/')}/" in ignored_dirs:
                    continue
                queue.append(subdir)

            for entry in dir_files:
                if entry.rel_path in ignored_files:
                    if entry.rel_path.lower().endswith(".pdf") and is_inbox_file(
                        entry.rel_path, inbox_dirs
                    ):
                        inbox_pdfs[entry.rel_path] = entry
                    continue
                files[entry.rel_path] = entry

        return files, inbox_pdfs

    def download_file(self, rel_path: str) -> tuple[bytes, str]:
        _, headers, body = self._request("GET", rel_path, is_dir=False)
        return body, normalize_etag(headers.get("etag"))

    def ensure_dir(self, rel_dir: str) -> None:
        rel_dir = rel_dir.strip("/")
        if not rel_dir or rel_dir in self._ensured_dirs:
            return

        parts = rel_dir.split("/")
        built = ""
        for part in parts:
            built = f"{built}/{part}" if built else part
            if built in self._ensured_dirs:
                continue
            try:
                self._request("MKCOL", built, is_dir=True)
            except WebDavHttpError as exc:
                # 405 Method Not Allowed means the directory already exists on WebDAV.
                if exc.code not in (301, 405):
                    raise
            self._ensured_dirs.add(built)

    def upload_file(self, rel_path: str, data: bytes) -> str:
        parent = posixpath.dirname(rel_path)
        if parent:
            self.ensure_dir(parent)
        _, headers, _ = self._request(
            "PUT",
            rel_path,
            is_dir=False,
            data=data,
            headers={"Content-Type": "application/octet-stream"},
        )
        return normalize_etag(headers.get("etag"))

    def delete_path(self, rel_path: str) -> None:
        try:
            self._request("DELETE", rel_path, is_dir=False)
        except WebDavHttpError as exc:
            if exc.code != 404:
                raise


class WebDavHttpError(RuntimeError):
    def __init__(self, code: int, method: str, url: str, body: str):
        self.code = code
        super().__init__(f"WebDAV HTTP {code} on {method} {url}: {body[:300]}")


class GitIgnoreMatcher:
    """Evaluates repository .gitignore rules (including ! negations) via git check-ignore -v."""

    def __init__(self, repo_dir: Path, extra_ignores: tuple[str, ...] = ()):
        self.repo_dir = repo_dir
        self.extra_ignores = extra_ignores
        self.has_negations = self._detect_negations()

    def _detect_negations(self) -> bool:
        candidates: list[Path] = []
        exclude_file = self.repo_dir / ".git" / "info" / "exclude"
        if exclude_file.is_file():
            candidates.append(exclude_file)
        for root, dirs, filenames in os.walk(self.repo_dir):
            dirs[:] = [d for d in dirs if d != ".git"]
            if ".gitignore" in filenames:
                candidates.append(Path(root, ".gitignore"))

        for path in candidates:
            try:
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.lstrip()
                    if stripped.startswith("!"):
                        return True
            except OSError:
                continue
        return False

    def _matches_builtin_or_extra(self, probe: str) -> bool:
        clean = probe.strip("/")
        if not clean:
            return True
        parts = clean.split("/")
        if ".git" in parts:
            return True
        for pattern in self.extra_ignores:
            if fnmatch.fnmatch(clean, pattern) or fnmatch.fnmatch(parts[-1], pattern):
                return True
        return False

    def match_batch(
        self,
        dir_probes: list[str],
        file_probes: list[str],
    ) -> tuple[set[str], set[str]]:
        ignored_dirs: set[str] = set()
        ignored_files: set[str] = set()
        git_candidates: list[str] = []
        dir_set = set(dir_probes)

        for probe in dir_probes:
            if self._matches_builtin_or_extra(probe):
                ignored_dirs.add(probe)
            else:
                git_candidates.append(probe)

        for probe in file_probes:
            if self._matches_builtin_or_extra(probe):
                ignored_files.add(probe)
            else:
                git_candidates.append(probe)

        if not git_candidates:
            return ignored_dirs, ignored_files

        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "check-ignore", "-v", "--no-index", "--stdin", "-z"],
            cwd=str(self.repo_dir),
            input=("\0".join(git_candidates) + "\0").encode("utf-8"),
            capture_output=True,
        )
        # git check-ignore returns 0 if >=1 path matched a rule, 1 if none matched.
        if proc.returncode not in (0, 1):
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git check-ignore failed ({proc.returncode}): {err}")

        if proc.stdout:
            tokens = proc.stdout.decode("utf-8", errors="replace").split("\0")
            # With -v -z, each match is 4 NUL-separated fields: source, line, pattern, pathname.
            for idx in range(0, len(tokens) - 3, 4):
                pattern = tokens[idx + 2]
                pathname = tokens[idx + 3]
                if not pathname or pattern.startswith("!"):
                    continue
                if pathname in dir_set:
                    # Do not prune a directory whose rule only excludes contents (/*, /**, *)
                    # when negation rules (!) exist that could re-include entries inside it.
                    if self.has_negations and (
                        pattern == "*" or pattern.endswith("/*") or pattern.endswith("/**")
                    ):
                        continue
                    ignored_dirs.add(pathname)
                else:
                    ignored_files.add(pathname)

        return ignored_dirs, ignored_files


def is_inbox_file(rel_path: str, inbox_dirs: tuple[str, ...]) -> bool:
    clean = rel_path.strip("/")
    if "/" not in clean:
        return False
    if inbox_dirs:
        return any(clean.startswith(f"{prefix}/") for prefix in inbox_dirs)
    dir_parts = clean.split("/")[:-1]
    return "00_Inbox" in dir_parts


def has_dispatched_marker(data: bytes) -> bool:
    text = data.decode("utf-8", errors="replace")
    if text.startswith("---\n") or text.startswith("---\r\n"):
        lines = text.splitlines()
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if re.match(r"^\s*dispatched\s*:\s*true\s*$", line, re.IGNORECASE):
                return True
            if re.match(r"^\s*status\s*:\s*['\"]?dispatched['\"]?\s*$", line, re.IGNORECASE):
                return True
            if re.match(r"^\s*-\s*dispatched\s*$", line, re.IGNORECASE):
                return True
            if re.match(r"^\s*tags\s*:.*\bdispatched\b", line, re.IGNORECASE):
                return True
    return bool(re.search(r"(?:^|\s)#dispatched(?:\s|$)", text, re.MULTILINE))


def run_git(
    args: list[str],
    cwd: Path,
    username: str,
    token: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "/usr/local/bin/git-askpass.sh"
    env["SYNC_GIT_USERNAME"] = username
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


def sync_git_checkout(
    repo_dir: Path,
    repo_url: str,
    branch: str,
    username: str,
    token: str,
) -> str | None:
    if not (repo_dir / ".git").exists():
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        run_git(["clone", repo_url, str(repo_dir)], cwd=repo_dir.parent, username=username, token=token)
        run_git(["config", "user.name", "nextcloud-notes-sync"], cwd=repo_dir, username=username, token=token)
        run_git(
            ["config", "user.email", "nextcloud-notes-sync@forgejo.local"],
            cwd=repo_dir,
            username=username,
            token=token,
        )

    run_git(["fetch", "--prune", "origin"], cwd=repo_dir, username=username, token=token)
    ref_check = run_git(
        ["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
        cwd=repo_dir,
        username=username,
        token=token,
        check=False,
    )
    if ref_check.returncode != 0:
        return None

    run_git(["checkout", "-B", branch, f"origin/{branch}"], cwd=repo_dir, username=username, token=token)
    run_git(["reset", "--hard", f"origin/{branch}"], cwd=repo_dir, username=username, token=token)
    run_git(["clean", "-fd"], cwd=repo_dir, username=username, token=token)
    sha = run_git(["rev-parse", "HEAD"], cwd=repo_dir, username=username, token=token).stdout.strip()
    return sha


def read_git_tree_files(
    repo_dir: Path,
    ignore_matcher: GitIgnoreMatcher,
) -> dict[str, tuple[str, bytes]]:
    files: dict[str, tuple[str, bytes]] = {}
    for root, dirs, filenames in os.walk(repo_dir):
        dir_probes = [
            f"{Path(root, d).relative_to(repo_dir).as_posix().strip('/')}/"
            for d in dirs
            if d != ".git"
        ]
        file_probes = [
            Path(root, f).relative_to(repo_dir).as_posix()
            for f in filenames
        ]
        ignored_dirs, ignored_files = ignore_matcher.match_batch(dir_probes, file_probes)

        dirs[:] = [
            d
            for d in dirs
            if d != ".git"
            and f"{Path(root, d).relative_to(repo_dir).as_posix().strip('/')}/" not in ignored_dirs
        ]
        for filename in filenames:
            full_path = Path(root, filename)
            rel_path = full_path.relative_to(repo_dir).as_posix()
            if rel_path in ignored_files:
                continue
            data = full_path.read_bytes()
            files[rel_path] = (sha256_bytes(data), data)
    return files


def apply_worktree_changes(
    repo_dir: Path,
    writes: dict[str, bytes],
    deletes: set[str],
) -> None:
    for rel_path, data in writes.items():
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    for rel_path in deletes:
        target = repo_dir / rel_path
        if target.exists():
            target.unlink()
            clean_empty_parents(target.parent, repo_dir)


def clean_empty_parents(directory: Path, stop_at: Path) -> None:
    current = directory
    while current != stop_at and current.is_dir():
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def resolve_forgejo_identity(fj: ApiClient, owner_override: str) -> tuple[str, str]:
    _, me = fj.request("GET", "/api/v1/user")
    if not isinstance(me, dict) or not me.get("login"):
        raise RuntimeError("Failed to resolve Forgejo token user via /api/v1/user")
    token_user = str(me["login"])
    owner = owner_override or token_user
    return owner, token_user


def ensure_agent_label(fj: ApiClient, owner: str, repo: str, label_name: str) -> int:
    _, labels = fj.request(
        "GET",
        f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/labels?limit=100",
    )
    if isinstance(labels, list):
        for lbl in labels:
            if (lbl.get("name") or "").lower() == label_name.lower():
                return int(lbl["id"])

    _, created = fj.request(
        "POST",
        f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/labels",
        payload={"name": label_name, "color": "#0075ca"},
    )
    if not isinstance(created, dict) or "id" not in created:
        raise RuntimeError(f"Failed to create label '{label_name}' in {owner}/{repo}")
    return int(created["id"])


def fetch_open_issue_titles(fj: ApiClient, owner: str, repo: str) -> set[str]:
    titles: set[str] = set()
    page = 1
    while True:
        _, items = fj.request(
            "GET",
            f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/issues?state=open&type=issues&limit=50&page={page}",
        )
        if not items or not isinstance(items, list):
            break
        for item in items:
            title = item.get("title")
            if isinstance(title, str):
                titles.add(title)
        if len(items) < 50:
            break
        page += 1
    return titles


def fetch_open_pr_heads(fj: ApiClient, owner: str, repo: str) -> set[str]:
    heads: set[str] = set()
    page = 1
    while True:
        _, items = fj.request(
            "GET",
            f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/pulls?state=open&limit=50&page={page}",
        )
        if not items or not isinstance(items, list):
            break
        for item in items:
            head_ref = (item.get("head") or {}).get("ref")
            if isinstance(head_ref, str):
                heads.add(head_ref)
        if len(items) < 50:
            break
        page += 1
    return heads


def create_inbox_issue(
    fj: ApiClient,
    owner: str,
    repo: str,
    label_id: int,
    title: str,
    body: str,
) -> int:
    _, issue = fj.request(
        "POST",
        f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/issues",
        payload={"title": title, "body": body},
    )
    if not isinstance(issue, dict) or "number" not in issue:
        raise RuntimeError(f"Failed to create issue '{title}' in {owner}/{repo}")
    issue_num = int(issue["number"])

    # Add label in a second step so Forgejo reliably fires issues: [labeled].
    fj.request(
        "POST",
        f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/issues/{issue_num}/labels",
        payload={"labels": [label_id]},
    )
    return issue_num


def load_state(state_path: Path) -> dict:
    if not state_path.exists():
        return {"files": {}, "conflicts": {}, "dispatched_inbox": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("files", {})
            data.setdefault("conflicts", {})
            data.setdefault("dispatched_inbox", {})
            return data
    except Exception as exc:
        print(f"[notes-sync] Warning: failed to parse state file, starting fresh: {exc}", file=sys.stderr)
    return {"files": {}, "conflicts": {}, "dispatched_inbox": {}}


def save_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp_path, state_path)


def run_sync_cycle(cfg: SyncConfig) -> None:
    missing = cfg.missing_required()
    if missing:
        print(f"[notes-sync] Waiting for .env variables: {', '.join(missing)}", flush=True)
        return

    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    state_path = cfg.cache_dir / "state.json"
    repo_dir = cfg.cache_dir / "repo"
    state = load_state(state_path)

    fj = ApiClient(cfg.forgejo_url, cfg.forgejo_token)
    owner, token_user = resolve_forgejo_identity(fj, cfg.forgejo_owner)
    repo_url = f"{cfg.forgejo_url}/{owner}/{cfg.forgejo_repo}.git"

    try:
        fj.request("GET", f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(cfg.forgejo_repo)}")
    except RuntimeError as exc:
        print(f"[notes-sync] Waiting for Forgejo repo {owner}/{cfg.forgejo_repo}: {exc}", flush=True)
        return

    head_sha = sync_git_checkout(repo_dir, repo_url, cfg.forgejo_branch, token_user, cfg.forgejo_token)
    if head_sha is None:
        print(
            f"[notes-sync] Waiting for branch '{cfg.forgejo_branch}' in {owner}/{cfg.forgejo_repo}...",
            flush=True,
        )
        return

    ignore_matcher = GitIgnoreMatcher(repo_dir, cfg.extra_ignores)
    dav = WebDavClient(cfg.webdav_url, cfg.webdav_user, cfg.webdav_password, cfg.webdav_host_header)
    nc_entries, inbox_pdfs = dav.walk(cfg.inbox_dirs, ignore_matcher)
    git_files = read_git_tree_files(repo_dir, ignore_matcher)

    base_files: dict[str, dict] = state["files"]
    nc_hashes: dict[str, str] = {}
    nc_etags: dict[str, str] = {}
    nc_bytes_cache: dict[str, bytes] = {}

    for rel_path, entry in nc_entries.items():
        prev = base_files.get(rel_path)
        if prev and entry.etag and prev.get("nc_etag") == entry.etag and prev.get("nc_sha256"):
            nc_hashes[rel_path] = prev["nc_sha256"]
            nc_etags[rel_path] = entry.etag
        else:
            data, dl_etag = dav.download_file(rel_path)
            nc_bytes_cache[rel_path] = data
            nc_hashes[rel_path] = sha256_bytes(data)
            nc_etags[rel_path] = dl_etag or entry.etag

    git_writes: dict[str, bytes] = {}
    git_deletes: set[str] = set()
    nc_uploads: dict[str, bytes] = {}
    nc_deletes: set[str] = set()
    conflicts: dict[str, tuple[str, str, bytes | None]] = {}

    all_paths = sorted(set(base_files.keys()) | set(git_files.keys()) | set(nc_hashes.keys()))
    for rel_path in all_paths:
        base_sha = (base_files.get(rel_path) or {}).get("base_sha256")
        g_entry = git_files.get(rel_path)
        g_sha = g_entry[0] if g_entry else None
        n_sha = nc_hashes.get(rel_path)

        if g_sha == n_sha:
            state["conflicts"].pop(rel_path, None)
            continue

        if g_sha == base_sha and n_sha != base_sha:
            if n_sha is not None:
                data = nc_bytes_cache.get(rel_path)
                if data is None:
                    data, dl_etag = dav.download_file(rel_path)
                    nc_etags[rel_path] = dl_etag or nc_etags.get(rel_path, "")
                git_writes[rel_path] = data
            else:
                git_deletes.add(rel_path)
            continue

        if n_sha == base_sha and g_sha != base_sha:
            if g_entry is not None:
                nc_uploads[rel_path] = g_entry[1]
            else:
                nc_deletes.add(rel_path)
            continue

        # Both sides diverged from base_sha (or first-run mismatch).
        n_data: bytes | None = None
        if n_sha is not None:
            n_data = nc_bytes_cache.get(rel_path)
            if n_data is None:
                n_data, dl_etag = dav.download_file(rel_path)
                nc_etags[rel_path] = dl_etag or nc_etags.get(rel_path, "")
        conflicts[rel_path] = (g_sha or "DELETED", n_sha or "DELETED", n_data)

    # 1. Handle conflicts via dedicated branch + PR without touching main.
    if conflicts:
        open_pr_heads = fetch_open_pr_heads(fj, owner, cfg.forgejo_repo)
        new_conflicts: dict[str, tuple[str, str, bytes | None]] = {}
        for rel_path, (g_sha, n_sha, n_data) in conflicts.items():
            prev_c = state["conflicts"].get(rel_path)
            if (
                prev_c
                and prev_c.get("git_sha") == g_sha
                and prev_c.get("nc_sha") == n_sha
                and prev_c.get("branch") in open_pr_heads
            ):
                continue
            new_conflicts[rel_path] = (g_sha, n_sha, n_data)

        if new_conflicts:
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            conflict_branch = f"sync/nextcloud-conflict-{stamp}"
            run_git(
                ["checkout", "-B", conflict_branch, head_sha],
                cwd=repo_dir,
                username=token_user,
                token=cfg.forgejo_token,
            )
            c_writes = {p: d for p, (_, _, d) in new_conflicts.items() if d is not None}
            c_deletes = {p for p, (_, _, d) in new_conflicts.items() if d is None}
            apply_worktree_changes(repo_dir, c_writes, c_deletes)
            run_git(["add", "-A"], cwd=repo_dir, username=token_user, token=cfg.forgejo_token)
            run_git(
                ["commit", "-m", f"chore(sync): preserve conflicting nextcloud edits ({stamp})"],
                cwd=repo_dir,
                username=token_user,
                token=cfg.forgejo_token,
            )
            run_git(
                ["push", "-u", "origin", conflict_branch],
                cwd=repo_dir,
                username=token_user,
                token=cfg.forgejo_token,
            )

            conflict_lines = "\n".join(
                f"- `{p}` (main: `{g[:8]}`, nextcloud: `{n[:8]}`)"
                for p, (g, n, _) in sorted(new_conflicts.items())
            )
            fj.request(
                "POST",
                f"/api/v1/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(cfg.forgejo_repo)}/pulls",
                payload={
                    "base": cfg.forgejo_branch,
                    "head": conflict_branch,
                    "title": f"Sync conflict from Nextcloud ({stamp})",
                    "body": (
                        "Concurrent changes were detected in Nextcloud and Forgejo `main`.\n"
                        "`main` was left untouched; this PR contains the Nextcloud versions:\n\n"
                        f"{conflict_lines}\n"
                    ),
                },
            )
            for rel_path, (g_sha, n_sha, _) in new_conflicts.items():
                state["conflicts"][rel_path] = {
                    "git_sha": g_sha,
                    "nc_sha": n_sha,
                    "branch": conflict_branch,
                }
            print(
                f"[notes-sync] Opened conflict PR '{conflict_branch}' for {len(new_conflicts)} file(s)",
                flush=True,
            )
            run_git(
                ["checkout", "-B", cfg.forgejo_branch, head_sha],
                cwd=repo_dir,
                username=token_user,
                token=cfg.forgejo_token,
            )
            run_git(["reset", "--hard", head_sha], cwd=repo_dir, username=token_user, token=cfg.forgejo_token)
            run_git(["clean", "-fd"], cwd=repo_dir, username=token_user, token=cfg.forgejo_token)

    # 2. Push Nextcloud -> Git (main).
    if git_writes or git_deletes:
        apply_worktree_changes(repo_dir, git_writes, git_deletes)
        run_git(["add", "-A"], cwd=repo_dir, username=token_user, token=cfg.forgejo_token)
        status = run_git(["status", "--porcelain"], cwd=repo_dir, username=token_user, token=cfg.forgejo_token)
        if status.stdout.strip():
            run_git(
                ["commit", "-m", "docs(notes): sync manual edits from nextcloud"],
                cwd=repo_dir,
                username=token_user,
                token=cfg.forgejo_token,
            )
            push_res = run_git(
                ["push", "origin", cfg.forgejo_branch],
                cwd=repo_dir,
                username=token_user,
                token=cfg.forgejo_token,
                check=False,
            )
            if push_res.returncode != 0:
                print(
                    f"[notes-sync] Push to {cfg.forgejo_branch} deferred (remote updated concurrently); will retry next cycle.",
                    flush=True,
                )
                return
            for p, data in git_writes.items():
                s = sha256_bytes(data)
                git_files[p] = (s, data)
                base_files[p] = {"base_sha256": s, "nc_etag": nc_etags.get(p, ""), "nc_sha256": s}
            for p in git_deletes:
                git_files.pop(p, None)
                base_files.pop(p, None)
            print(
                f"[notes-sync] Nextcloud -> Git ({cfg.forgejo_branch}): +{len(git_writes)} -{len(git_deletes)}",
                flush=True,
            )

    # 3. Push Git (main) -> Nextcloud.
    if nc_uploads or nc_deletes:
        for rel_path, data in nc_uploads.items():
            new_etag = dav.upload_file(rel_path, data)
            s = sha256_bytes(data)
            nc_hashes[rel_path] = s
            nc_etags[rel_path] = new_etag
            base_files[rel_path] = {"base_sha256": s, "nc_etag": new_etag, "nc_sha256": s}
        for rel_path in nc_deletes:
            dav.delete_path(rel_path)
            nc_hashes.pop(rel_path, None)
            nc_etags.pop(rel_path, None)
            base_files.pop(rel_path, None)
        print(
            f"[notes-sync] Git ({cfg.forgejo_branch}) -> Nextcloud: +{len(nc_uploads)} -{len(nc_deletes)}",
            flush=True,
        )

    # Refresh base_files for paths that matched cleanly on both sides.
    for rel_path in list(set(git_files.keys()) | set(base_files.keys())):
        if rel_path in conflicts:
            continue
        g_entry = git_files.get(rel_path)
        n_sha = nc_hashes.get(rel_path)
        if g_entry and g_entry[0] == n_sha:
            base_files[rel_path] = {
                "base_sha256": g_entry[0],
                "nc_etag": nc_etags.get(rel_path, ""),
                "nc_sha256": n_sha,
            }
        elif g_entry is None and n_sha is None:
            base_files.pop(rel_path, None)

    # 4. Watch 00_Inbox/ for new/undispatched .md notes and .pdf files.
    dispatch_inbox_items(cfg, fj, owner, git_files, inbox_pdfs, state["dispatched_inbox"])

    save_state(state_path, state)


def dispatch_inbox_items(
    cfg: SyncConfig,
    fj: ApiClient,
    owner: str,
    git_files: dict[str, tuple[str, bytes]],
    inbox_pdfs: dict[str, WebDavEntry],
    dispatched: dict[str, dict],
) -> None:
    current_md_inbox = {
        rel_path: (file_sha, data)
        for rel_path, (file_sha, data) in git_files.items()
        if rel_path.lower().endswith(".md") and is_inbox_file(rel_path, cfg.inbox_dirs)
    }
    active_inbox_paths = set(current_md_inbox.keys()) | set(inbox_pdfs.keys())
    for tracked_path in list(dispatched.keys()):
        if tracked_path not in active_inbox_paths:
            dispatched.pop(tracked_path, None)

    candidates: list[tuple[str, str, str, str]] = []
    for rel_path, (file_sha, data) in sorted(current_md_inbox.items()):
        if has_dispatched_marker(data):
            dispatched.pop(rel_path, None)
            continue
        prev = dispatched.get(rel_path)
        if prev and prev.get("fingerprint") == file_sha:
            continue
        title = f"Process inbox item: {rel_path}"
        body = (
            f"New or updated inbox note detected in `{rel_path}` on branch `{cfg.forgejo_branch}`.\n\n"
            f"- Vault path: `{rel_path}`\n"
            f"- Content SHA-256: `{file_sha}`\n\n"
            "Process this inbox item according to vault instructions and mark it `dispatched`."
        )
        candidates.append((rel_path, file_sha, title, body))

    for rel_path, entry in sorted(inbox_pdfs.items()):
        fingerprint = entry.etag or f"{entry.size}:{entry.last_modified}"
        prev = dispatched.get(rel_path)
        if prev and prev.get("fingerprint") == fingerprint:
            continue
        title = f"Process inbox item: {rel_path}"
        body = (
            f"New PDF detected in Nextcloud inbox at `{rel_path}`.\n\n"
            f"- Vault path: `{rel_path}`\n"
            f"- Size: `{entry.size}` bytes\n\n"
            "Note: `*.pdf` files are excluded from Git. Download `<NEXTCLOUD_WEBDAV_URL>/"
            f"{urllib.parse.quote(rel_path, safe='/')}` using `NEXTCLOUD_USER` / `NEXTCLOUD_PASSWORD` "
            "before running `scripts/extract_pdf.py`."
        )
        candidates.append((rel_path, fingerprint, title, body))

    if not candidates:
        return

    label_id = ensure_agent_label(fj, owner, cfg.forgejo_repo, cfg.agent_label)
    open_titles = fetch_open_issue_titles(fj, owner, cfg.forgejo_repo)

    for rel_path, fingerprint, title, body in candidates:
        if title in open_titles:
            dispatched[rel_path] = {"fingerprint": fingerprint, "issue_number": None}
            continue
        issue_num = create_inbox_issue(fj, owner, cfg.forgejo_repo, label_id, title, body)
        dispatched[rel_path] = {"fingerprint": fingerprint, "issue_number": issue_num}
        open_titles.add(title)
        print(f"[notes-sync] Dispatched inbox issue #{issue_num} for '{rel_path}'", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run a single sync cycle and exit")
    args = parser.parse_args()

    cfg = SyncConfig.from_env()
    while True:
        try:
            run_sync_cycle(cfg)
        except Exception as exc:
            print(f"[notes-sync] Cycle failed: {exc}", file=sys.stderr, flush=True)
        if args.once:
            return 0
        time.sleep(cfg.interval_sec)


if __name__ == "__main__":
    raise SystemExit(main())
