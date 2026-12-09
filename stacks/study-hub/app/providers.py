"""Pluggable LLM providers (agy CLI, Gemini API, Claude API) with 2-pass Anti-Balast workflow."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx


class QuotaOrAuthError(RuntimeError):
    """Raised when agy CLI or API hits quota exhaustion or requires re-authentication."""


class ProviderError(RuntimeError):
    """Raised on non-recoverable provider execution failures."""


@dataclass
class ProviderContext:
    job: dict[str, Any]
    wt_path: Path
    extracted_text: str = ""
    image_paths: list[Path] = field(default_factory=list)
    vault_catalog: str = ""
    latex_macros: str = ""
    target_existing_content: str = ""


@dataclass
class ProviderResult:
    summary: str
    auditor_notes: str


LogCallback = Callable[[str], None]

QUOTA_OR_AUTH_RE = re.compile(
    r"(quota|rate[ _-]?limit|resource[ _-]?exhausted|429|authentication required|"
    r"not authenticated|login required|re-?authenticate|unauthorized)",
    re.IGNORECASE,
)


def check_agy_status(home_dir: Path | str | None = None) -> dict[str, Any]:
    """Check whether the agy binary is installed and inspect cached credential presence."""
    agy_bin = shutil.which("agy")
    version = ""
    if agy_bin:
        try:
            proc = subprocess.run(
                [agy_bin, "--version"], capture_output=True, text=True, timeout=5, check=False
            )
            version = (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr).strip() else ""
        except Exception:
            version = ""

    home = Path(home_dir) if home_dir else Path(os.environ.get("HOME", "/data/home"))
    auth_dirs = [
        home / ".gemini" / "antigravity-cli",
        home / ".gemini" / "antigravity",
        home / ".config" / "Antigravity",
    ]
    has_auth_state = any(p.exists() and any(p.iterdir()) for p in auth_dirs if p.is_dir())
    return {
        "installed": bool(agy_bin),
        "binary_path": agy_bin or "",
        "version": version,
        "home_dir": str(home),
        "has_auth_state": has_auth_state,
    }


def build_vault_catalog(wt_path: Path) -> str:
    """Build a compact list of existing MOCs, concepts, and sources to prevent duplicates."""
    lines: list[str] = []
    for folder, label in (
        ("03_MOC", "MOCs"),
        ("02_Koncepty", "Existing Concepts (02_Koncepty)"),
        ("01_Zdroje", "Existing Sources (01_Zdroje)"),
        ("04_Zkouska", "Exam Summaries (04_Zkouska)"),
    ):
        d = wt_path / folder
        if not d.is_dir():
            continue
        files = sorted(p.relative_to(wt_path).as_posix() for p in d.rglob("*.md"))
        lines.append(f"### {label} ({len(files)})")
        for f in files[:160]:
            lines.append(f"- {f}")
    return "\n".join(lines)


def _pass1_instructions(ctx: ProviderContext) -> str:
    job = ctx.job
    jtype = job["job_type"]
    subject = job["subject"]
    prompt = job["prompt"]
    target_path = job.get("target_path", "")

    base = [
        "You are an expert VUT FEKT study assistant generating high-signal Czech Obsidian/Markdown notes.",
        "Strictly follow AGENTS.md and .agents/skills/ (note-ingest / note-qa-calc / chat-distill).",
        "Core rules:",
        "1. Write all notes in precise technical Czech (first mention of English terms in parentheses in italics).",
        "2. Zero fluff: NO introductory filler ('V teto kapitole...'), NO textbook repetition, NO summary padding.",
        "3. Check Existing Concepts list below first. Do NOT duplicate an existing concept file; edit it instead.",
        "4. Every new Markdown note must use valid YAML frontmatter (typ, predmet, status: rozpracovano, tags, posledni_revize).",
        "5. Persist every non-trivial math/numeric Python verification script in `99_Prilohy/<Subject>_Calc/<snake_case>.py` with `assert` checks and `print(...)`, and link it from the note (`> Ověřeno skriptem: ...`).",
        "6. For exam-subject concepts (`02_Koncepty/`), add `## Kartičky (Anki)` with 2-4 cards using `<!-- anki-id: <predmet>-<slug>-01 | tags: <Predmet>, <tag> -->` and `**Q:**` / `**A:**` (or `| type: cloze` with `**C:**` and `{{c1::...}}`).",
        "7. Run `python3 scripts/validate_notes.py --verify-calc` if working directly in the workspace, and ensure 0 ERRORs.",
        "",
        f"Job type: {jtype}",
        f"Subject: {subject}",
        f"Task title: {job['title']}",
        f"Target path hint: {target_path or '(auto)'}",
        f"User instruction:\n{prompt}",
    ]
    if ctx.target_existing_content:
        base.append(f"\nExisting target file content:\n```markdown\n{ctx.target_existing_content}\n```")
    if ctx.extracted_text:
        base.append(f"\nExtracted input material (PDF/text):\n{ctx.extracted_text[:45000]}")
    if ctx.vault_catalog:
        base.append(f"\nVault Catalog (prevent duplicates):\n{ctx.vault_catalog}")
    if ctx.latex_macros:
        base.append(f"\nAvailable global LaTeX macros (do NOT insert ![[LaTeX Makra]]):\n{ctx.latex_macros}")
    return "\n".join(base)


def _pass2_auditor_instructions(ctx: ProviderContext, draft_summary: str = "") -> str:
    return (
        "PASS 2 — ANTI-BALAST AUDITOR.\n"
        "Inspect all newly created or modified Markdown notes and Python calculation scripts in the worktree.\n"
        "Enforce these strict fixes:\n"
        "1. Delete all conversational filler, meta-sentences, and redundant textbook padding.\n"
        "2. Verify no duplicate concept was created when an existing concept in 02_Koncepty/ matches.\n"
        "3. Verify every calculation has a saved executable `99_Prilohy/*_Calc/*.py` script with `assert`s and is linked from the note.\n"
        "4. Verify exam concepts include crisp `## Kartičky (Anki)` cards with valid ASCII `anki-id`s and `**Q:**`/`**A:**` or `**C:**`.\n"
        "5. Verify `status: rozpracovano` on brand-new notes and valid YAML frontmatter.\n"
        "6. Fix any issues found by `python3 scripts/validate_notes.py --verify-calc`.\n"
        f"Pass 1 context: {draft_summary}\n"
    )


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    return m.group(1).strip() if m else text


def _apply_structured_json(wt_path: Path, payload: dict[str, Any], on_log: LogCallback) -> tuple[str, str]:
    files = payload.get("files") or []
    calc_scripts = payload.get("calc_scripts") or []
    for entry in calc_scripts:
        rel = str(entry.get("path", "")).strip().lstrip("/")
        content = str(entry.get("content", ""))
        if not rel:
            continue
        dst = wt_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
        on_log(f"[file] wrote calc script {rel}")

    for entry in files:
        rel = str(entry.get("path", "")).strip().lstrip("/")
        content = str(entry.get("content", ""))
        if not rel:
            continue
        dst = wt_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
        on_log(f"[file] wrote note {rel}")

    summary = str(payload.get("summary", "Generated study notes")).strip()
    auditor_notes = str(payload.get("auditor_notes", "")).strip()
    return summary, auditor_notes


class AgyCliProvider:
    """Runs headless `agy -p ... --output-format stream-json` inside an isolated worktree."""

    name = "agy"

    def run(self, ctx: ProviderContext, on_log: LogCallback) -> ProviderResult:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            raise QuotaOrAuthError(
                "Antigravity CLI ('agy') is not installed or not in PATH inside Study Hub container."
            )

        pass1_prompt = _pass1_instructions(ctx)
        if ctx.image_paths:
            img_list = ", ".join(str(p) for p in ctx.image_paths)
            pass1_prompt += f"\nAttached input images (inspect via read_file): {img_list}\n"

        on_log("[agy] Starting Pass 1 (Generator)...")
        summary1 = self._exec_agy(agy_bin, pass1_prompt, ctx.wt_path, on_log)

        on_log("[agy] Starting Pass 2 (Anti-Balast Auditor)...")
        pass2_prompt = _pass2_auditor_instructions(ctx, summary1)
        summary2 = self._exec_agy(agy_bin, pass2_prompt, ctx.wt_path, on_log)

        return ProviderResult(
            summary=summary1 or "Completed via agy CLI",
            auditor_notes=summary2 or "Audited via agy CLI Pass 2",
        )

    def _exec_agy(
        self,
        agy_bin: str,
        prompt: str,
        cwd: Path,
        on_log: LogCallback,
    ) -> str:
        cmd = [agy_bin, "-p", prompt, "--output-format", "stream-json"]
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        collected_text: list[str] = []
        raw_lines: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            clean = line.rstrip("\n")
            if not clean:
                continue
            raw_lines.append(clean)
            try:
                evt = json.loads(clean)
                etype = evt.get("type") or evt.get("event") or "event"
                msg = evt.get("text") or evt.get("delta") or evt.get("message") or ""
                if isinstance(msg, str) and msg:
                    collected_text.append(msg)
                    on_log(f"[agy:{etype}] {msg[:240]}")
                elif evt.get("tool"):
                    on_log(f"[agy:tool] {evt.get('tool')}")
                else:
                    on_log(f"[agy:{etype}] {clean[:200]}")
            except json.JSONDecodeError:
                collected_text.append(clean)
                on_log(f"[agy:out] {clean[:240]}")

        rc = proc.wait()
        combined = "\n".join(raw_lines)
        if QUOTA_OR_AUTH_RE.search(combined) and rc != 0:
            raise QuotaOrAuthError(f"agy CLI reported quota/auth failure (rc={rc}): {combined[-400:]}")
        if rc != 0:
            raise ProviderError(f"agy CLI failed with exit code {rc}: {combined[-400:]}")

        return "\n".join(collected_text).strip()[-1500:]


class _JsonApiProviderBase:
    """Shared 2-pass JSON API workflow for Gemini and Claude."""

    name = "api"

    def _call_model(
        self,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
    ) -> str:
        raise NotImplementedError

    def run(self, ctx: ProviderContext, on_log: LogCallback) -> ProviderResult:
        json_schema_hint = (
            "Respond ONLY with valid JSON (no markdown commentary outside JSON) matching:\n"
            '{"summary": "short Czech summary", "auditor_notes": "concise change notes", '
            '"files": [{"path": "relative/path.md", "content": "full markdown file"}], '
            '"calc_scripts": [{"path": "99_Prilohy/<Subj>_Calc/<slug>.py", "content": "python code"}]}'
        )
        system_p1 = (
            "You generate concise, rigorous Czech VUT FEKT study notes in Obsidian Markdown format. "
            "Always obey the requested JSON output schema."
        )
        user_p1 = _pass1_instructions(ctx) + "\n\n" + json_schema_hint

        on_log(f"[{self.name}] Running Pass 1 (Generator)...")
        raw1 = self._call_model(system_p1, user_p1, ctx.image_paths)
        try:
            data1 = json.loads(_strip_json_fences(raw1))
        except json.JSONDecodeError as exc:
            raise ProviderError(f"{self.name} Pass 1 returned invalid JSON: {exc}") from exc

        summary1, _ = _apply_structured_json(ctx.wt_path, data1, on_log)

        # Execute generated calc scripts locally inside worktree before Pass 2 audit.
        calc_logs: list[str] = []
        for entry in data1.get("calc_scripts") or []:
            rel = str(entry.get("path", "")).strip().lstrip("/")
            if rel and (ctx.wt_path / rel).is_file():
                proc = subprocess.run(
                    ["python3", str(ctx.wt_path / rel)],
                    cwd=str(ctx.wt_path),
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                calc_logs.append(f"{rel} rc={proc.returncode}: {(proc.stdout + proc.stderr).strip()[:500]}")
                on_log(f"[{self.name}] calc {rel} -> rc={proc.returncode}")

        on_log(f"[{self.name}] Running Pass 2 (Anti-Balast Auditor)...")
        system_p2 = (
            "You are a strict Anti-Balast Auditor for Czech engineering study notes. "
            "Remove filler, verify equations against Python outputs, and output ONLY valid JSON matching the same schema."
        )
        user_p2 = (
            _pass2_auditor_instructions(ctx, summary1)
            + f"\nCalc execution logs:\n{chr(10).join(calc_logs) or '(none)'}\n\n"
            + f"Pass 1 JSON draft:\n{json.dumps(data1, ensure_ascii=False)}\n\n"
            + json_schema_hint
        )
        raw2 = self._call_model(system_p2, user_p2, [])
        try:
            data2 = json.loads(_strip_json_fences(raw2))
        except json.JSONDecodeError as exc:
            raise ProviderError(f"{self.name} Pass 2 returned invalid JSON: {exc}") from exc

        summary2, auditor_notes = _apply_structured_json(ctx.wt_path, data2, on_log)
        return ProviderResult(
            summary=summary2 or summary1,
            auditor_notes=auditor_notes or "Verified by Anti-Balast Auditor.",
        )


class GeminiApiProvider(_JsonApiProviderBase):
    """Google Gemini API provider via httpx."""

    name = "gemini-api"

    def __init__(self, api_key: str, model: str = "gemini-2.5-pro"):
        self.api_key = api_key.strip()
        self.model = model.strip() or "gemini-2.5-pro"

    def _call_model(
        self,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
    ) -> str:
        if not self.api_key:
            raise QuotaOrAuthError("GEMINI_API_KEY is not configured.")

        parts: list[dict[str, Any]] = [{"text": user_prompt}]
        for img in image_paths[:8]:
            if not img.is_file():
                continue
            mime, _ = mimetypes.guess_type(str(img))
            b64 = base64.b64encode(img.read_bytes()).decode("ascii")
            parts.append({"inline_data": {"mime_type": mime or "image/png", "data": b64}})

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        body = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        with httpx.Client(timeout=180.0) as client:
            resp = client.post(url, json=body)
        if resp.status_code in (401, 403, 429):
            raise QuotaOrAuthError(f"Gemini API HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise ProviderError(f"Gemini API HTTP {resp.status_code}: {resp.text[:400]}")

        data = resp.json()
        try:
            return str(data["candidates"][0]["content"]["parts"][0]["text"])
        except (KeyError, IndexError) as exc:
            raise ProviderError(f"Unexpected Gemini response format: {data}") from exc


class ClaudeApiProvider(_JsonApiProviderBase):
    """Anthropic Claude Messages API provider via httpx."""

    name = "claude-api"

    def __init__(self, api_key: str, model: str = "claude-3-7-sonnet-latest"):
        self.api_key = api_key.strip()
        self.model = model.strip() or "claude-3-7-sonnet-latest"

    def _call_model(
        self,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path],
    ) -> str:
        if not self.api_key:
            raise QuotaOrAuthError("ANTHROPIC_API_KEY is not configured.")

        content: list[dict[str, Any]] = []
        for img in image_paths[:8]:
            if not img.is_file():
                continue
            mime, _ = mimetypes.guess_type(str(img))
            b64 = base64.b64encode(img.read_bytes()).decode("ascii")
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": mime or "image/png",
                        "data": b64,
                    },
                }
            )
        content.append({"type": "text", "text": user_prompt})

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
            "messages": [{"role": "user", "content": content}],
        }
        with httpx.Client(timeout=180.0) as client:
            resp = client.post("https://api.anthropic.com/v1/messages", headers=headers, json=body)
        if resp.status_code in (401, 403, 429):
            raise QuotaOrAuthError(f"Claude API HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code >= 400:
            raise ProviderError(f"Claude API HTTP {resp.status_code}: {resp.text[:400]}")

        data = resp.json()
        try:
            text_blocks = [b["text"] for b in data["content"] if b.get("type") == "text"]
            return "\n".join(text_blocks)
        except (KeyError, TypeError) as exc:
            raise ProviderError(f"Unexpected Claude response format: {data}") from exc
