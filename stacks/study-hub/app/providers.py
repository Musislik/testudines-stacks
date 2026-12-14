"""Pluggable LLM providers (agy CLI, Gemini API, Claude API) with 2-pass Anti-Balast & Sandbox support."""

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
from typing import TYPE_CHECKING, Any, Callable

import httpx

if TYPE_CHECKING:
    from app.sandbox import SandboxContext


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
) -> str:
    """Resolve agy model automatically from quota pools (or scheduler's preferred drain pool)."""
    req = (requested_model or "").strip()
    if req and req.lower() != "auto":
        return req

    g_5h = usage.get("gemini_5h_pct")
    g_wk = usage.get("gemini_weekly_pct")
    c_5h = usage.get("claude_5h_pct")
    c_wk = usage.get("claude_weekly_pct")

    if preferred_pool == "claude":
        c_viable = (c_5h is None or c_5h >= 2) and (c_wk is None or c_wk >= 2)
        if c_viable:
            return "claude-sonnet-5-5-high"
    elif preferred_pool == "gemini":
        g_viable = (g_5h is None or g_5h >= 2) and (g_wk is None or g_wk >= 2)
        if g_viable:
            return "gemini-4-neon-high"

    gemini_low = (g_5h is not None and g_5h < 5) or (g_wk is not None and g_wk < 5)
    claude_ok = (c_5h is None or c_5h >= 5) and (c_wk is None or c_wk >= 5)
    if gemini_low and claude_ok:
        return "claude-sonnet-5-5-high"
    return "gemini-4-neon-high"


def check_agy_status(home_dir: Path | str | None = None, include_usage: bool = True) -> dict[str, Any]:
    """Check whether the agy binary is installed, inspect credentials, and optionally query usage."""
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
    usage = parse_agy_usage() if (include_usage and agy_bin and has_auth_state) else parse_agy_usage("")
    return {
        "installed": bool(agy_bin),
        "binary_path": agy_bin or "",
        "version": version,
        "home_dir": str(home),
        "has_auth_state": has_auth_state,
        "usage": usage,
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


def build_sandbox_instructions(sb_ctx: "SandboxContext") -> str:
    """Build prompt instructions for isolated note-system improvement or rework inside `/work/dev-sandboxes/`."""
    history_lines: list[str] = []
    for p in sb_ctx.proposal_history[:20]:
        fb = f" | user_feedback: {p['feedback']}" if p.get("feedback") else ""
        history_lines.append(f"- #{p['id']} [{p['status']}] ({p['scope']}): {p['title']}{fb}")

    lines = [
        "You are an autonomous Staff Engineer improving the Study Hub & Study Vault note-taking system.",
        "You are running inside a 100% ISOLATED DEVELOPMENT SANDBOX directory containing two trees:",
        "- `vault/` — disposable worktree copy of study-vault (`scripts/*.py`, `.agents/skills/**`, `98_Sablony/*.md`, `AGENTS.md`, `LaTeX Makra.md`).",
        "- `study-hub/` — disposable copy of Study Hub (`app/*.py`, `app/templates/index.html`, `tests/test_study_hub.py`).",
        "",
        "STRICT PRODUCTION-SAFETY & SCOPE RULES:",
        "1. NEVER modify files outside the current sandbox directory.",
        "2. NEVER modify `study-hub/app/supervisor.py`, `Dockerfile`, `compose.yaml`, or `requirements.txt` (forbidden by Gate 1).",
        "3. NEVER edit user study notes (`00_Inbox/`..`05_Priklady/`, `99_Prilohy/`) in this sandbox — only system tooling, validators, templates, skills, Study Hub backend/UI, and tests!",
        "4. Write all Python code, docstrings, and comments in ASCII-safe technical English (Czech only in Czech HTML UI labels).",
        "5. Keep FastAPI Pydantic `BaseModel` request classes at module scope in `study-hub/app/main.py` (never inside `create_app()`).",
        "6. Every feature or bugfix MUST include automated unit tests in `study-hub/tests/test_study_hub.py` (or `vault/scripts/`).",
        "7. Run and pass BOTH test commands before finishing:",
        "   - `PYTHONPATH=study-hub STUDY_VAULT_DIR=$PWD/vault pytest study-hub/tests -q` (or `python3 -m unittest discover -s study-hub/tests`)",
        "   - `python3 vault/scripts/validate_notes.py --root vault --verify-calc`",
        "8. Write `PROPOSAL.json` in the sandbox root (`./PROPOSAL.json`) with UTF-8 JSON:",
        '   `{"title": "Strucny cesky nazev vylepseni", "rationale": "2-4 vety cesky: jaky konkretni problem to resi, co se zmenilo a jak to bylo otestovano.", "commit_message": "feat(scope): imperative ASCII Conventional Commit summary\\n\\nOptional short English body explaining why."}`',
        "   - `commit_message` MUST be ASCII-safe English in Conventional Commits format (`feat|fix|refactor|docs|test|chore|perf|ci|build`, header <= 72 chars).",
        "9. NEVER run `git commit`, `git checkout`, or `git push` yourself — Study Hub creates the `agent/proposal-<id>` branch, commits with your Conventional Commit message, and pushes to Forgejo automatically after all 5 gates pass.",
    ]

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
                "The sandbox is already pre-seeded with the previous proposed files. Refine them, run all tests, and update `./PROPOSAL.json` (including a Conventional Commit `commit_message` such as `fix(scope): address review feedback ...`).",
            ]
        )
    else:
        user_hint = (sb_ctx.job.get("prompt") or "").strip()
        lines.extend(
            [
                "\nTASK: Inspect `vault/scripts/`, `vault/98_Sablony/`, `vault/.agents/skills/`, and `study-hub/app/` + `study-hub/tests/`.",
                "Identify ONE high-leverage, self-contained bugfix, UX improvement, validator rule, Anki export enhancement, or study workflow feature.",
                "Implement it cleanly, add thorough tests, verify 0 failures, and write `./PROPOSAL.json`.",
            ]
        )
        if user_hint and not user_hint.startswith("Autonomous "):
            lines.append(f"\nUser focus hint:\n{user_hint}")

    return "\n".join(lines)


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

    def __init__(self, model: str = "auto", preferred_pool: str | None = None):
        self.model = (model or "auto").strip()
        self.preferred_pool = preferred_pool

    def run(self, ctx: ProviderContext, on_log: LogCallback) -> ProviderResult:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            raise QuotaOrAuthError(
                "Antigravity CLI ('agy') is not installed or not in PATH inside Study Hub container."
            )

        usage = parse_agy_usage()
        chosen_model = select_agy_model(self.model, usage, preferred_pool=self.preferred_pool)
        on_log(
            f"[agy] Selected model: {chosen_model} (preferred_pool={self.preferred_pool or 'auto'}, "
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

    def run_sandbox(self, sb_ctx: "SandboxContext", on_log: LogCallback) -> dict[str, str]:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            raise QuotaOrAuthError(
                "Antigravity CLI ('agy') is not installed or not in PATH inside Study Hub container."
            )
        usage = parse_agy_usage()
        chosen_model = select_agy_model(self.model, usage, preferred_pool=self.preferred_pool)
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
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "bufsize": 1,
            "env": env,
        }

        proc = subprocess.Popen(cmd, **popen_kwargs)
        collected_text: list[str] = []
        raw_lines: list[str] = []
        step_buffers: dict[int, str] = {}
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

        rc = proc.wait()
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

    def run_sandbox(self, sb_ctx: "SandboxContext", on_log: LogCallback) -> dict[str, str]:
        schema = (
            "Respond ONLY with valid JSON matching:\n"
            '{"title": "Czech title", "rationale": "Czech rationale", '
            '"commit_message": "feat(scope): imperative ASCII Conventional Commit summary", '
            '"vault_files": [{"path": "98_Sablony/...", "content": "full file"}], '
            '"hub_files": [{"path": "app/...", "content": "full file"}]}'
        )
        raw = self._call_model(
            "You improve Study Vault & Study Hub tooling cleanly and return strict JSON.",
            sanitize_cli_text(build_sandbox_instructions(sb_ctx) + "\n\n" + schema),
            [],
        )
        try:
            payload = json.loads(_strip_json_fences(raw))
        except json.JSONDecodeError as exc:
            raise ProviderError(f"{self.name} sandbox returned invalid JSON: {exc}") from exc

        for entry in payload.get("vault_files") or []:
            rel = str(entry.get("path") or "").strip().lstrip("/")
            if rel:
                dst = sb_ctx.vault_sandbox_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(str(entry.get("content") or ""), encoding="utf-8")
                on_log(f"[{self.name}:sandbox] wrote vault/{rel}")
        for entry in payload.get("hub_files") or []:
            rel = str(entry.get("path") or "").strip().lstrip("/")
            if rel:
                dst = sb_ctx.hub_sandbox_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(str(entry.get("content") or ""), encoding="utf-8")
                on_log(f"[{self.name}:sandbox] wrote study-hub/{rel}")
        return {
            "title": str(payload.get("title") or "").strip(),
            "rationale": str(payload.get("rationale") or "").strip(),
            "commit_message": str(payload.get("commit_message") or "").strip(),
        }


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
