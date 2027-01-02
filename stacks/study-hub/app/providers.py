"""Pluggable LLM providers (agy CLI, Gemini API, Claude API) with 2-pass Anti-Balast study workflow."""

from __future__ import annotations

import base64
import inspect
import json
import math
import mimetypes
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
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
    attachment_files: list[Path] = field(default_factory=list)
    tmp_job_dir: Path | None = None
    cheat_sheet_path: str = ""
    cheat_sheet_content: str = ""
    archived_pdf_refs: list[str] = field(default_factory=list)


@dataclass
class ProviderResult:
    summary: str
    auditor_notes: str


LogCallback = Callable[[str], None]
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_cli_text(text: str) -> str:
    """Strip NUL bytes and non-whitespace ASCII control chars before CLI/API calls."""
    return CONTROL_CHARS_RE.sub("", text or "")


QUOTA_OR_AUTH_RE = re.compile(
    r"(quota|rate[ _-]?limit|resource[ _-]?exhausted|429|authentication required|"
    r"not authenticated|login required|re-?authenticate|unauthorized)",
    re.IGNORECASE,
)

DEFAULT_AGY_PASS_TIMEOUT_SEC = 1200.0
DEFAULT_AGY_IDLE_TIMEOUT_SEC = 300.0
DEFAULT_AGY_TERMINATE_GRACE_SEC = 5.0
_STDOUT_EOF = object()
_REAL_POPEN_CLS = subprocess.Popen


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if (math.isfinite(val) and val > 0) else default


def _wait_process(proc: Any, timeout: float | None = None) -> int:
    """Wait for a process or test mock, passing timeout only when supported."""
    if timeout is not None:
        try:
            sig = inspect.signature(proc.wait)
            params = sig.parameters
            accepts_timeout = "timeout" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_timeout = False
        if accepts_timeout:
            return int(proc.wait(timeout=timeout))
    return int(proc.wait())


def _process_group_alive(pgid: int) -> bool:
    """Return True if any process in the given POSIX process group is still alive."""
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _is_safe_pgid(pgid: int | None) -> bool:
    if pgid is None or pgid <= 0 or pgid == os.getpid():
        return False
    if hasattr(os, "getpgrp") and pgid == os.getpgrp():
        return False
    return True


def _terminate_process_group(
    proc: Any,
    *,
    pgid: int | None,
    grace_sec: float = DEFAULT_AGY_TERMINATE_GRACE_SEC,
) -> None:
    """Gracefully terminate a subprocess group via SIGTERM, escalating to SIGKILL."""
    safe_pgid = pgid if (_is_safe_pgid(pgid) and hasattr(os, "killpg")) else None
    has_poll = callable(getattr(proc, "poll", None))
    has_term = callable(getattr(proc, "terminate", None))
    has_kill = callable(getattr(proc, "kill", None))

    # Step A: Send SIGTERM to the isolated process group (or terminate fallback).
    if safe_pgid is not None:
        try:
            os.killpg(safe_pgid, signal.SIGTERM)
        except OSError:
            pass
    elif has_term:
        try:
            proc.terminate()
        except OSError:
            pass

    # Step B: Wait up to grace_sec for both parent exit and full group exit.
    deadline = time.monotonic() + max(0.05, grace_sec)
    while True:
        remaining = deadline - time.monotonic()
        if has_poll and proc.poll() is None:
            if remaining <= 0:
                break
            try:
                _wait_process(proc, timeout=min(remaining, 0.05))
            except subprocess.TimeoutExpired:
                continue
        if safe_pgid is not None and _process_group_alive(safe_pgid):
            if remaining <= 0:
                break
            time.sleep(min(remaining, 0.05))
            continue
        break

    # Step C: Escalate to SIGKILL if parent or any grandchild is still alive.
    still_alive = (has_poll and proc.poll() is None) or (
        safe_pgid is not None and _process_group_alive(safe_pgid)
    )
    if still_alive:
        if safe_pgid is not None:
            try:
                os.killpg(safe_pgid, signal.SIGKILL)
            except OSError:
                pass
        if has_kill:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            _wait_process(proc, timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
    elif has_poll and proc.poll() is None:
        try:
            _wait_process(proc, timeout=1.0)
        except subprocess.TimeoutExpired:
            pass

# Never expose Study Hub's privileged Git/SSH credentials or live repo pointers to headless agents.
_AGENT_STRIP_ENV_VARS = (
    "GIT_SSH_COMMAND",
    "STUDY_HUB_GIT_SSH_KEY",
    "STUDY_HUB_GIT_KNOWN_HOSTS",
    "STUDY_HUB_GIT_REPO_DIR",
    "STUDY_HUB_FORGEJO_REMOTE",
)


def parse_agy_usage(raw_text: str | None = None) -> dict[str, Any]:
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
        try:
            proc = subprocess.run(
                [agy_bin, "usage"], capture_output=True, text=True, timeout=10, check=False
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
        result["raw_rows"].append(
            {"pool": pool, "metric": metric, "pct": pct, "reset": reset}
        )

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


def select_agy_model(
    requested_model: str,
    usage: dict[str, Any],
    preferred_pool: str | None = None,
    *,
    default_gemini_model: str = "gemini-helium-high",
    default_claude_model: str = "claude-sonnet-5-5-high",
) -> str:
    """Offline fallback model resolver (SSOT routing lives in agy-quota)."""
    req = (requested_model or "").strip()
    if req and req.lower() != "auto":
        return req

    g_5h = usage.get("gemini_5h_pct")
    g_wk = usage.get("gemini_weekly_pct")
    c_5h = usage.get("claude_5h_pct")
    c_wk = usage.get("claude_weekly_pct")

    if preferred_pool == "claude":
        c_viable = (c_5h is None or c_5h >= 5) and (c_wk is None or c_wk >= 5)
        if c_viable:
            return default_claude_model
    elif preferred_pool == "gemini":
        g_viable = (g_5h is None or g_5h >= 5) and (g_wk is None or g_wk >= 5)
        if g_viable:
            return default_gemini_model

    gemini_low = (g_5h is not None and g_5h < 5) or (g_wk is not None and g_wk < 5)
    claude_ok = (c_5h is None or c_5h >= 5) and (c_wk is None or c_wk >= 5)
    if gemini_low and claude_ok:
        return default_claude_model
    return default_gemini_model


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


def _pass1_instructions(ctx: ProviderContext, *, max_extracted_chars: int = 45000) -> str:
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
    ]
    if jtype == "auto_note_audit":
        base.append(
            "8. AUTONOMOUS NOTE/SECTION AUDIT MODE: Critically verify formulas, boundary conditions, Python calc "
            "scripts, wikilinks/MOC links, and Anki flashcards on the target note/section. If the note/section is "
            "ALREADY accurate, complete, and clean, DO NOT make cosmetic or stylistic edits — leave the file untouched!"
        )
    elif jtype == "auto_inbox":
        base.append(
            "8. AUTONOMOUS 00_Inbox TRIAGE MODE: Convert the incoming `00_Inbox/` item into structured notes in "
            "`01_Zdroje/`, `02_Koncepty/`, or `05_Priklady/` (linking from `03_MOC/`). If the inbox source is a `.md` "
            "file inside `00_Inbox/`, delete that raw `00_Inbox/*.md` file in the worktree once its content is "
            "integrated (Study Hub will stage the deletion safely in Diff Review for user confirmation)."
        )

    base.extend(
        [
            "",
            f"Job type: {jtype}",
            f"Subject: {subject}",
            f"Task title: {job['title']}",
            f"Target path hint: {target_path or '(auto)'}",
            f"User instruction:\n{prompt}",
        ]
    )
    if ctx.target_existing_content:
        base.append(f"\nExisting target file content:\n```markdown\n{ctx.target_existing_content}\n```")
    if ctx.archived_pdf_refs:
        refs_md = "\n".join(f"- `{ref}`" for ref in ctx.archived_pdf_refs)
        base.append(
            "\nArchived source PDF reference(s) (backed up in Study Hub archive, selectively synced via Syncthing):\n"
            f"{refs_md}\n"
            "- In source notes under `01_Zdroje/<Subject>/`, link each source PDF with a relative Markdown link "
            "`[<filename>](../../99_Prilohy/<Subject>_PDFs/<filename>)` (never `[[...pdf]]` wikilinks). "
            "Do NOT worry if the PDF is absent from the Git worktree."
        )
    if ctx.extracted_text:
        clean_extracted = sanitize_cli_text(ctx.extracted_text)
        base.append(f"\nExtracted input material (PDF/text):\n{clean_extracted[:max_extracted_chars]}")
        if (
            len(clean_extracted) > max_extracted_chars
            and ctx.tmp_job_dir is not None
            and (ctx.tmp_job_dir / "extracted_input.txt").is_file()
        ):
            base.append(
                f"(Truncated inline at {max_extracted_chars} chars; read full extracted input via "
                f"read_file at `{ctx.tmp_job_dir / 'extracted_input.txt'}`.)"
            )
    if ctx.cheat_sheet_content.strip():
        cs_path = ctx.cheat_sheet_path or f"04_Zkouska/{subject} - Tahák.md"
        cs_text = sanitize_cli_text(ctx.cheat_sheet_content.strip())[:16000]
        base.append(
            f"\nActive Exam Cheat Sheet for {subject} ({cs_path}):\n"
            "This subject allows an exam cheat sheet. Follow these content rules strictly (do NOT restrict length):\n"
            "- Keep complete, exact formulas in the concept/source note body (`## 2. ...`) as canonical reference.\n"
            "- In `## Kartičky (Anki)`, DO NOT create rote-memorization cards asking to recite formulas, PMFs/PDFs, "
            "moments, test statistics, critical regions, or tables already covered by this cheat sheet.\n"
            "- Instead, focus Anki cards on: step-by-step solving procedures/workflows, model/distribution/test selection, "
            "assumptions and boundary conditions, exam traps, and interpretation of results.\n"
            f"- If a concept is shared with another closed-book subject (`predmet: [{subject}, ...]`), you may keep a "
            f"formula card for the other subject by adding `| skip-for: {subject}` inside its `<!-- anki-id: ... -->` comment.\n"
            f"- If the input introduces an important new formula, distribution, or test statistic missing from `{cs_path}` "
            "that fits its allowed content (no worked calculation steps), propose adding it to "
            f"`{cs_path}` (it will be staged in Diff Review for user approval).\n\n"
            f"Current cheat sheet content (`{cs_path}`):\n```markdown\n{cs_text}\n```"
        )
    if ctx.vault_catalog:
        base.append(f"\nVault Catalog (prevent duplicates):\n{ctx.vault_catalog}")
    if ctx.latex_macros:
        base.append(f"\nAvailable global LaTeX macros (do NOT insert ![[LaTeX Makra]]):\n{ctx.latex_macros}")
    return "\n".join(base)


def _pass2_auditor_instructions(ctx: ProviderContext, draft_summary: str = "") -> str:
    cheat_sheet_rule = ""
    if ctx.cheat_sheet_content.strip():
        cs_path = ctx.cheat_sheet_path or f"04_Zkouska/{ctx.job.get('subject', '')} - Tahák.md"
        subj = ctx.job.get("subject", "")
        cheat_sheet_rule = (
            f"7. CHEAT SHEET ANKI AUDIT (`{cs_path}` is active for {subj}): "
            "Verify NO Anki flashcard asks for rote memorization of formulas/tables already covered by "
            f"`{cs_path}`; rewrite any such card to test calculation procedures, model/test selection, "
            f"assumptions, or traps (or add `| skip-for: {subj}` ONLY if the note is shared with another closed-book subject).\n"
        )
    audit_noop_rule = ""
    if ctx.job.get("job_type") == "auto_note_audit":
        audit_noop_rule = (
            "8. ZERO-NOISE RULE: If Pass 1 left the audited note untouched because it was already accurate and clean, "
            "confirm `python3 scripts/validate_notes.py --verify-calc` passes and keep 0 file modifications.\n"
        )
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
        f"{cheat_sheet_rule}"
        f"{audit_noop_rule}"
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
    """Runs headless `agy -p ... --dangerously-skip-permissions --output-format stream-json` inside an isolated workspace."""

    name = "agy"

    def __init__(
        self,
        model: str = "gemini-helium-high",
        preferred_pool: str | None = None,
        pass_timeout_sec: float | None = None,
        idle_timeout_sec: float | None = None,
        terminate_grace_sec: float = DEFAULT_AGY_TERMINATE_GRACE_SEC,
    ):
        self.model = (model or "gemini-helium-high").strip()
        self.preferred_pool = preferred_pool
        if pass_timeout_sec is not None and math.isfinite(float(pass_timeout_sec)) and float(pass_timeout_sec) > 0:
            self.pass_timeout_sec = float(pass_timeout_sec)
        else:
            self.pass_timeout_sec = _env_positive_float("STUDY_HUB_AGY_PASS_TIMEOUT_SEC", DEFAULT_AGY_PASS_TIMEOUT_SEC)
        if idle_timeout_sec is not None and math.isfinite(float(idle_timeout_sec)) and float(idle_timeout_sec) > 0:
            self.idle_timeout_sec = float(idle_timeout_sec)
        else:
            self.idle_timeout_sec = _env_positive_float("STUDY_HUB_AGY_IDLE_TIMEOUT_SEC", DEFAULT_AGY_IDLE_TIMEOUT_SEC)
        try:
            grace_val = float(terminate_grace_sec)
            self.terminate_grace_sec = max(0.05, grace_val) if math.isfinite(grace_val) else DEFAULT_AGY_TERMINATE_GRACE_SEC
        except (TypeError, ValueError):
            self.terminate_grace_sec = DEFAULT_AGY_TERMINATE_GRACE_SEC

    def run(self, ctx: ProviderContext, on_log: LogCallback) -> ProviderResult:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            raise QuotaOrAuthError(
                "Antigravity CLI ('agy') is not installed or not in PATH inside Study Hub container."
            )

        if self.model and self.model.lower() != "auto":
            chosen_model = self.model
            on_log(f"[agy] Selected model: {chosen_model} (pool={self.preferred_pool or 'direct'})")
        else:
            usage = parse_agy_usage()
            chosen_model = select_agy_model(self.model, usage, preferred_pool=self.preferred_pool)
            on_log(
                f"[agy] Selected model: {chosen_model} (pool={self.preferred_pool or 'auto'}, offline fallback, "
                f"gemini 5h={usage.get('gemini_5h_pct')}%/wk={usage.get('gemini_weekly_pct')}%, "
                f"claude 5h={usage.get('claude_5h_pct')}%/wk={usage.get('claude_weekly_pct')}%)"
            )

        pass1_prompt = _pass1_instructions(ctx, max_extracted_chars=24000)
        pdf_files = [p for p in ctx.attachment_files if p.suffix.lower() == ".pdf"]
        if pdf_files:
            pdf_list = ", ".join(str(p) for p in pdf_files)
            pass1_prompt += (
                f"\nAttached original PDF files (inspect visually via read_file if extracted text has "
                f"missing math symbols/fractions/diagrams): {pdf_list}\n"
            )
        if ctx.image_paths:
            img_list = ", ".join(str(p) for p in ctx.image_paths)
            pass1_prompt += f"\nAttached input images (inspect via read_file): {img_list}\n"
        other_files = [
            p for p in ctx.attachment_files if p.suffix.lower() != ".pdf" and p not in ctx.image_paths
        ]
        if other_files:
            other_list = ", ".join(str(p) for p in other_files)
            pass1_prompt += f"\nAttached additional input files (inspect via read_file): {other_list}\n"

        extra_dirs = [ctx.tmp_job_dir] if (ctx.tmp_job_dir and ctx.tmp_job_dir.is_dir()) else []

        on_log("[agy] Starting Pass 1 (Generator)...")
        summary1 = self._exec_agy(agy_bin, pass1_prompt, ctx.wt_path, chosen_model, on_log, extra_dirs=extra_dirs)

        on_log("[agy] Starting Pass 2 (Anti-Balast Auditor)...")
        pass2_prompt = _pass2_auditor_instructions(ctx, summary1)
        summary2 = self._exec_agy(agy_bin, pass2_prompt, ctx.wt_path, chosen_model, on_log, extra_dirs=extra_dirs)

        return ProviderResult(
            summary=summary1 or "Completed via agy CLI",
            auditor_notes=summary2 or "Audited via agy CLI Pass 2",
        )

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
        if len(clean_prompt.encode("utf-8")) > 90_000:
            if extra_dirs:
                overflow_path = extra_dirs[0] / "prompt_overflow.txt"
                overflow_path.write_text(clean_prompt, encoding="utf-8")
                on_log(f"[agy] Prompt exceeded CLI arg budget; staged to {overflow_path}")
                clean_prompt = (
                    f"Read the complete study task instructions and extracted material from "
                    f"`{overflow_path}` via `read_file`, then execute all requirements strictly."
                )
            else:
                clean_prompt = clean_prompt[:60000]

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

        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "bufsize": 1,
            "env": env,
            "start_new_session": True,
        }

        proc = subprocess.Popen(cmd, **popen_kwargs)
        pgid: int | None = None
        if isinstance(proc, _REAL_POPEN_CLS) and getattr(proc, "pid", None):
            pid_val = int(proc.pid)
            if _is_safe_pgid(pid_val):
                pgid = pid_val

        collected_text: list[str] = []
        raw_lines: list[str] = []
        step_buffers: dict[int, str] = {}
        final_response = ""
        result_failed = False

        assert proc.stdout is not None
        line_queue: queue.Queue[Any] = queue.Queue()
        reader_error: list[BaseException] = []

        def _read_stdout() -> None:
            try:
                for raw_line in proc.stdout:  # type: ignore[union-attr]
                    line_queue.put(raw_line)
            except BaseException as exc:  # pragma: no cover - defensive forwarding
                reader_error.append(exc)
            finally:
                line_queue.put(_STDOUT_EOF)

        reader = threading.Thread(target=_read_stdout, daemon=True)
        reader.start()

        started_at = time.monotonic()
        last_activity_at = started_at
        pass_deadline = started_at + self.pass_timeout_sec
        rc: int | None = None

        try:
            while True:
                now = time.monotonic()
                pass_remaining = pass_deadline - now
                idle_remaining = (last_activity_at + self.idle_timeout_sec) - now
                if pass_remaining <= 0 or idle_remaining <= 0:
                    kind = "pass limit" if pass_remaining <= idle_remaining else "idle limit"
                    limit = self.pass_timeout_sec if kind == "pass limit" else self.idle_timeout_sec
                    elapsed = now - started_at
                    on_log(
                        f"[agy:timeout] Exceeded {kind} ({limit:.2f}s) after {elapsed:.2f}s; "
                        "terminating subprocess group."
                    )
                    _terminate_process_group(proc, pgid=pgid, grace_sec=self.terminate_grace_sec)
                    combined = "\n".join(raw_lines)
                    tail = f": {combined[-400:]}" if combined else ""
                    msg = f"agy CLI timed out ({kind} {limit:.2f}s, elapsed {elapsed:.2f}s){tail}"
                    if QUOTA_OR_AUTH_RE.search(combined):
                        raise QuotaOrAuthError(msg)
                    raise ProviderError(msg)

                wait_slice = min(pass_remaining, idle_remaining)
                try:
                    item = line_queue.get(timeout=wait_slice)
                except queue.Empty:
                    continue

                if item is _STDOUT_EOF:
                    break

                last_activity_at = time.monotonic()
                clean = item.rstrip("\n")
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
                if event_name == "init":
                    init_info = evt.get("init") or {}
                    on_log(
                        f"[agy:init] cwd={init_info.get('cwd', '')} "
                        f"mode={init_info.get('permission_mode', '')}"
                    )
                elif event_name == "step_update":
                    su = evt.get("step_update") or {}
                    idx = int(su.get("step_index", -1))
                    stype = str(su.get("step_type", "step"))
                    state = str(su.get("state", ""))
                    delta = su.get("text_delta")
                    if isinstance(delta, str) and delta:
                        step_buffers[idx] = step_buffers.get(idx, "") + delta
                        collected_text.append(delta)
                    if state == "DONE":
                        buffered = step_buffers.pop(idx, "").strip()
                        if buffered:
                            on_log(f"[agy:{stype}] {buffered[:400]}")
                        elif stype != "user_input":
                            on_log(f"[agy:{stype}] state=DONE")
                        usage_info = su.get("usage")
                        if isinstance(usage_info, dict):
                            on_log(
                                f"[agy:tokens] in={usage_info.get('input_tokens', 0)} "
                                f"out={usage_info.get('output_tokens', 0)} "
                                f"total={usage_info.get('total_tokens', 0)}"
                            )
                    elif stype not in ("user_input", "agent_response"):
                        on_log(f"[agy:{stype}] state={state}")
                elif event_name == "result":
                    res_obj = evt.get("result") or {}
                    status = str(res_obj.get("status", ""))
                    dur = res_obj.get("duration_seconds")
                    turns = res_obj.get("num_turns")
                    resp_text = res_obj.get("response")
                    if isinstance(resp_text, str) and resp_text.strip():
                        final_response = resp_text.strip()
                    on_log(f"[agy:result] status={status} turns={turns} duration={dur}s")
                    if status and status.upper() != "SUCCESS":
                        result_failed = True
                else:
                    msg = evt.get("text") or evt.get("delta") or evt.get("message") or ""
                    if isinstance(msg, str) and msg:
                        collected_text.append(msg)
                        on_log(f"[agy:{event_name or 'event'}] {msg[:240]}")
                    elif evt.get("tool"):
                        on_log(f"[agy:tool] {evt.get('tool')}")
                    else:
                        on_log(f"[agy:{event_name or 'event'}] {clean[:200]}")

            if reader_error:
                raise reader_error[0]

            wait_remaining = max(0.05, pass_deadline - time.monotonic())
            try:
                rc = _wait_process(proc, timeout=wait_remaining)
            except subprocess.TimeoutExpired:
                elapsed = time.monotonic() - started_at
                on_log(
                    f"[agy:timeout] Process did not exit after stdout closed "
                    f"(pass limit {self.pass_timeout_sec:.2f}s, elapsed {elapsed:.2f}s); "
                    "terminating subprocess group."
                )
                _terminate_process_group(proc, pgid=pgid, grace_sec=self.terminate_grace_sec)
                combined = "\n".join(raw_lines)
                tail = f": {combined[-400:]}" if combined else ""
                err_msg = (
                    f"agy CLI did not exit after stdout closed "
                    f"(pass limit {self.pass_timeout_sec:.2f}s, elapsed {elapsed:.2f}s){tail}"
                )
                if QUOTA_OR_AUTH_RE.search(combined):
                    raise QuotaOrAuthError(err_msg)
                raise ProviderError(err_msg)
        finally:
            if callable(getattr(proc, "poll", None)) and proc.poll() is None:
                _terminate_process_group(proc, pgid=pgid, grace_sec=self.terminate_grace_sec)
            if hasattr(proc.stdout, "close"):
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            reader.join(timeout=1.0)

        combined = "\n".join(raw_lines)
        if QUOTA_OR_AUTH_RE.search(combined) and (rc != 0 or result_failed):
            raise QuotaOrAuthError(f"agy CLI reported quota/auth failure (rc={rc}): {combined[-400:]}")
        if rc != 0 or result_failed:
            raise ProviderError(f"agy CLI failed (rc={rc}): {combined[-400:]}")

        text_out = final_response or "".join(collected_text).strip()
        return text_out[-1500:]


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
        user_p1 = sanitize_cli_text(_pass1_instructions(ctx) + "\n\n" + json_schema_hint)

        on_log(f"[{self.name}] Running Pass 1 (Generator)...")
        raw1 = self._call_model(system_p1, user_p1, ctx.image_paths)
        try:
            data1 = json.loads(_strip_json_fences(raw1))
        except json.JSONDecodeError as exc:
            raise ProviderError(f"{self.name} Pass 1 returned invalid JSON: {exc}") from exc

        summary1, _ = _apply_structured_json(ctx.wt_path, data1, on_log)

        calc_logs: list[str] = []
        for entry in data1.get("calc_scripts") or []:
            rel = str(entry.get("path", "")).strip().lstrip("/")
            if rel and (ctx.wt_path / rel).is_file():
                try:
                    proc = subprocess.run(
                        [sys.executable, str(ctx.wt_path / rel)],
                        cwd=str(ctx.wt_path),
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    calc_logs.append(f"{rel} rc={proc.returncode}: {(proc.stdout + proc.stderr).strip()[:500]}")
                    on_log(f"[{self.name}] calc {rel} -> rc={proc.returncode}")
                except subprocess.TimeoutExpired:
                    calc_logs.append(f"{rel} TIMEOUT after 30s")
                    on_log(f"[{self.name}] calc {rel} -> TIMEOUT after 30s")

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
        for img in image_paths[:16]:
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
        for img in image_paths[:16]:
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
