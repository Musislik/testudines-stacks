"""Pluggable LLM providers (agy CLI, Gemini API, Claude API) for GitOps Evolver sandboxes."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import httpx

if TYPE_CHECKING:
    from evolver.sandbox import SandboxContext

LogCallback = Callable[[str], None]
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
QUOTA_OR_AUTH_RE = re.compile(
    r"(quota|rate[ _-]?limit|resource[ _-]?exhausted|429|authentication required|"
    r"not authenticated|login required|re-?authenticate|unauthorized)",
    re.IGNORECASE,
)

_AGENT_STRIP_ENV_VARS = (
    "GIT_SSH_COMMAND",
    "EVOLVER_GIT_SSH_KEY",
    "EVOLVER_GIT_KNOWN_HOSTS",
    "EVOLVER_STACKS_REPO_DIR",
    "DEPLOYER_INTERNAL_TOKEN",
    "DEPLOYER_URL",
)

AGY_RUNTIME_SUBDIRS = ("brain", "cache", "conversations", "crashes", "log")


class QuotaOrAuthError(RuntimeError):
    """Raised when agy CLI or API hits quota exhaustion or requires re-authentication."""


class ProviderError(RuntimeError):
    """Raised on non-recoverable provider execution failures."""


def sanitize_cli_text(text: str) -> str:
    return CONTROL_CHARS_RE.sub("", text or "")


def ensure_agy_nosync_links(home_dir: Path, work_dir: Path) -> list[str]:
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


def select_agy_model(requested_model: str, preferred_pool: str | None = None) -> str:
    req = (requested_model or "").strip()
    if req and req.lower() != "auto":
        return req
    if preferred_pool == "claude":
        return "claude-sonnet-5-5-high"
    return "gemini-4-neon-high"


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    return m.group(1).strip() if m else text


def build_sandbox_instructions(sb_ctx: "SandboxContext") -> str:
    """Build prompt instructions for isolated homelab stack / vault evolution."""
    history_lines: list[str] = []
    for p in sb_ctx.proposal_history[:20]:
        fb = f" | user_feedback: {p['feedback']}" if p.get("feedback") else ""
        history_lines.append(f"- #{p['id']} [{p['status']}] ({p['scope']}): {p['title']}{fb}")

    trees: list[str] = []
    if sb_ctx.vault_sandbox_dir is not None:
        trees.append(
            "- `vault/` -- disposable copy of study-vault (`scripts/*.py`, `.agents/skills/**`, `98_Sablony/*.md`, `AGENTS.md`, `LaTeX Makra.md`)."
        )
    if sb_ctx.stack_sandbox_dir is not None:
        trees.append(
            f"- `stack/` -- disposable copy of `stacks/{sb_ctx.target.name}` (`app/`, `tests/`, `Dockerfile*`, `requirements*.txt`, `compose.yaml`, `README.md`)."
        )

    lines = [
        f"You are an autonomous Staff Engineer improving the `{sb_ctx.target.name}` system via GitOps Evolver.",
        "You are running inside a 100% ISOLATED DEVELOPMENT SANDBOX directory containing:",
        *trees,
        "",
        "STRICT PRODUCTION-SAFETY & SCOPE RULES:",
        "1. NEVER modify files outside the current sandbox directory.",
        "2. Because deployment runs ABOVE the application containers via GitOps Deployer, you MAY safely update `Dockerfile*`, `requirements*.txt`, `compose.yaml`, application code, templates, and tests inside `stack/` (NEVER add `.env*` or secrets, and NEVER delete `compose.yaml` or core modules).",
        "3. In `vault/`, NEVER edit user study notes (`00_Inbox/`..`05_Priklady/`, `99_Prilohy/`) -- only system tooling, validators, templates, skills, and docs.",
        "4. Write all code, docstrings, and comments in ASCII-safe technical English (Czech allowed only in Czech HTML UI labels).",
        "5. Keep FastAPI Pydantic `BaseModel` request classes at module scope (never inside `create_app()`).",
        "6. Every feature or bugfix MUST include automated unit tests in `stack/tests/` (or `vault/scripts/`).",
        "7. Run and pass all relevant test commands before finishing:",
    ]
    if sb_ctx.stack_sandbox_dir is not None and (sb_ctx.stack_sandbox_dir / "tests").is_dir():
        lines.append("   - `PYTHONPATH=stack pytest stack/tests -q`")
    if sb_ctx.vault_sandbox_dir is not None:
        lines.append("   - `python3 vault/scripts/validate_notes.py --root vault --verify-calc`")
    lines.extend(
        [
            "8. Write `PROPOSAL.json` in the sandbox root (`./PROPOSAL.json`) with UTF-8 JSON:",
            '   `{"title": "Strucny cesky nazev vylepseni", "rationale": "2-4 vety cesky: jaky konkretni problem to resi, co se zmenilo a jak to bylo otestovano.", "commit_message": "feat(scope): imperative ASCII Conventional Commit summary\\n\\nOptional short English body explaining why."}`',
            "   - `commit_message` MUST be ASCII-safe English in Conventional Commits format (`feat|fix|refactor|docs|test|chore|perf|ci|build`, header <= 72 chars).",
            "9. NEVER run `git commit`, `git checkout`, or `git push` yourself -- GitOps Evolver manages branches, commits, Forgejo push, and Docker Compose rollout automatically after all 5 gates pass.",
        ]
    )

    if history_lines:
        lines.append("\nPrevious proposals (DO NOT duplicate existing or rejected ideas):")
        lines.extend(history_lines)

    if sb_ctx.rework_proposal is not None:
        rp = sb_ctx.rework_proposal
        lines.extend(
            [
                f"\nREWORK MODE FOR PROPOSAL #{rp['id']}: {rp['title']}",
                f"Previous rationale: {rp.get('rationale', '')}",
                f"User rework instructions (MUST address strictly):\n{sb_ctx.job['prompt']}",
                "The sandbox is pre-seeded with the previous proposed files. Refine them, run all tests, and update `./PROPOSAL.json`.",
            ]
        )
    else:
        user_hint = (sb_ctx.job.get("prompt") or "").strip()
        lines.extend(
            [
                f"\nTASK: Inspect the `{sb_ctx.target.name}` codebase and tooling inside this sandbox.",
                "Identify ONE high-leverage, self-contained bugfix, UX improvement, reliability hardening, or workflow upgrade.",
                "Implement it cleanly, add thorough tests, verify 0 failures, and write `./PROPOSAL.json`.",
            ]
        )
        if user_hint and not user_hint.startswith("Autonomous "):
            lines.append(f"\nUser focus hint:\n{user_hint}")

    return "\n".join(lines)


class AgyCliProvider:
    """Runs headless `agy -p ... --dangerously-skip-permissions --output-format stream-json` inside sandbox."""

    name = "agy"

    def __init__(self, model: str = "auto", preferred_pool: str | None = None):
        self.model = (model or "auto").strip()
        self.preferred_pool = preferred_pool

    def run_sandbox(self, sb_ctx: "SandboxContext", on_log: LogCallback) -> dict[str, str]:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            raise QuotaOrAuthError("Antigravity CLI ('agy') is not installed or not in PATH inside evolver-worker.")
        chosen_model = select_agy_model(self.model, preferred_pool=self.preferred_pool)
        on_log(f"[agy:sandbox] Selected model: {chosen_model} (preferred_pool={self.preferred_pool or 'auto'})")
        prompt = build_sandbox_instructions(sb_ctx)
        tmp_dir = sb_ctx.sandbox_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        summary = self._exec_agy(
            agy_bin,
            prompt,
            sb_ctx.sandbox_dir,
            chosen_model,
            on_log,
            extra_dirs=[tmp_dir],
            env_overrides={"TMPDIR": str(tmp_dir)},
        )
        return {"summary": summary}

    def _exec_agy(
        self,
        agy_bin: str,
        prompt: str,
        cwd: Path,
        chosen_model: str,
        on_log: LogCallback,
        extra_dirs: list[Path] | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> str:
        clean_prompt = sanitize_cli_text(prompt)
        if len(clean_prompt.encode("utf-8")) > 90_000 and extra_dirs:
            overflow_path = extra_dirs[0] / "prompt_overflow.txt"
            overflow_path.write_text(clean_prompt, encoding="utf-8")
            clean_prompt = (
                f"Read the complete sandbox task instructions from `{overflow_path}` via `read_file`, "
                "then execute all requirements strictly."
            )

        cmd = [
            agy_bin,
            "-p",
            clean_prompt,
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
        ]
        for extra_dir in extra_dirs or []:
            cmd.extend(["--add-dir", str(extra_dir)])
        if chosen_model:
            cmd.extend(["--model", chosen_model])

        env = os.environ.copy()
        for var in _AGENT_STRIP_ENV_VARS:
            env.pop(var, None)
        if env_overrides:
            env.update(env_overrides)

        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        collected_text: list[str] = []
        raw_lines: list[str] = []
        final_response = ""
        result_failed = False

        assert proc.stdout is not None
        for line in proc.stdout:
            clean = line.rstrip("\n")
            if not clean:
                continue
            raw_lines.append(clean)
            try:
                evt = json.loads(clean)
            except json.JSONDecodeError:
                collected_text.append(clean)
                on_log(f"[agy:out] {clean[:240]}")
                continue

            event_name = evt.get("event") or evt.get("type") or ""
            if event_name == "result":
                res_obj = evt.get("result") or {}
                status = str(res_obj.get("status", ""))
                resp_text = res_obj.get("response")
                if isinstance(resp_text, str) and resp_text.strip():
                    final_response = resp_text.strip()
                on_log(f"[agy:result] status={status} turns={res_obj.get('num_turns')}")
                if status and status.upper() != "SUCCESS":
                    result_failed = True
            elif event_name == "step_update":
                su = evt.get("step_update") or {}
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    collected_text.append(delta)
            else:
                msg = evt.get("text") or evt.get("delta") or evt.get("message") or ""
                if isinstance(msg, str) and msg:
                    collected_text.append(msg)
                    on_log(f"[agy:{event_name or 'event'}] {msg[:240]}")

        rc = proc.wait()
        combined = "\n".join(raw_lines)
        if QUOTA_OR_AUTH_RE.search(combined) and (rc != 0 or result_failed):
            raise QuotaOrAuthError(f"agy CLI reported quota/auth failure (rc={rc}): {combined[-400:]}")
        if rc != 0 or result_failed:
            raise ProviderError(f"agy CLI failed (rc={rc}): {combined[-400:]}")

        text_out = final_response or "".join(collected_text).strip()
        return text_out[-1500:]


class _JsonSandboxProviderBase:
    name = "api"

    def _call_model(self, system_prompt: str, user_prompt: str) -> str:
        raise NotImplementedError

    def run_sandbox(self, sb_ctx: "SandboxContext", on_log: LogCallback) -> dict[str, str]:
        schema = (
            "Respond ONLY with valid JSON matching:\n"
            '{"title": "Czech title", "rationale": "Czech rationale", '
            '"commit_message": "feat(scope): imperative ASCII Conventional Commit summary", '
            '"vault_files": [{"path": "98_Sablony/...", "content": "full file"}], '
            '"stack_files": [{"path": "app/...", "content": "full file"}]}'
        )
        raw = self._call_model(
            "You improve homelab stacks and study vault tooling cleanly and return strict JSON.",
            sanitize_cli_text(build_sandbox_instructions(sb_ctx) + "\n\n" + schema),
        )
        try:
            payload = json.loads(_strip_json_fences(raw))
        except json.JSONDecodeError as exc:
            raise ProviderError(f"{self.name} sandbox returned invalid JSON: {exc}") from exc

        if sb_ctx.vault_sandbox_dir is not None:
            for entry in payload.get("vault_files") or []:
                rel = str(entry.get("path") or "").strip().lstrip("/")
                if rel:
                    dst = sb_ctx.vault_sandbox_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(str(entry.get("content") or ""), encoding="utf-8")
                    on_log(f"[{self.name}:sandbox] wrote vault/{rel}")

        if sb_ctx.stack_sandbox_dir is not None:
            for entry in (payload.get("stack_files") or payload.get("hub_files") or []):
                rel = str(entry.get("path") or "").strip().lstrip("/")
                if rel:
                    dst = sb_ctx.stack_sandbox_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(str(entry.get("content") or ""), encoding="utf-8")
                    on_log(f"[{self.name}:sandbox] wrote stack/{rel}")

        return {
            "title": str(payload.get("title") or "").strip(),
            "rationale": str(payload.get("rationale") or "").strip(),
            "commit_message": str(payload.get("commit_message") or "").strip(),
        }


class GeminiApiProvider(_JsonSandboxProviderBase):
    name = "gemini-api"

    def __init__(self, api_key: str, model: str = "gemini-2.5-pro"):
        self.api_key = api_key.strip()
        self.model = model.strip() or "gemini-2.5-pro"

    def _call_model(self, system_prompt: str, user_prompt: str) -> str:
        if not self.api_key:
            raise QuotaOrAuthError("GEMINI_API_KEY is not configured.")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        body = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        }
        with httpx.Client(timeout=180.0) as client:
            resp = client.post(url, json=body)
        if resp.status_code in (401, 403, 429):
            raise QuotaOrAuthError(f"Gemini API HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise ProviderError(f"Gemini API HTTP {resp.status_code}: {resp.text[:400]}")
        data = resp.json()
        return str(data["candidates"][0]["content"]["parts"][0]["text"])


class ClaudeApiProvider(_JsonSandboxProviderBase):
    name = "claude-api"

    def __init__(self, api_key: str, model: str = "claude-3-7-sonnet-latest"):
        self.api_key = api_key.strip()
        self.model = model.strip() or "claude-3-7-sonnet-latest"

    def _call_model(self, system_prompt: str, user_prompt: str) -> str:
        if not self.api_key:
            raise QuotaOrAuthError("ANTHROPIC_API_KEY is not configured.")
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        body = {
            "model": self.model,
            "max_tokens": 8192,
            "temperature": 0.2,
            "system": system_prompt,
            "messages": [{"role": "user", "content": [{"type": "text", "text": user_prompt}]}],
        }
        with httpx.Client(timeout=180.0) as client:
            resp = client.post("https://api.anthropic.com/v1/messages", headers=headers, json=body)
        if resp.status_code in (401, 403, 429):
            raise QuotaOrAuthError(f"Claude API HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise ProviderError(f"Claude API HTTP {resp.status_code}: {resp.text[:400]}")
        data = resp.json()
        return "\n".join(b["text"] for b in data["content"] if b.get("type") == "text")
