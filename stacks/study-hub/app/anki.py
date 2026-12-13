"""Markdown-to-Anki SSOT parser and deterministic .apkg exporter."""

from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

try:
    import genanki  # type: ignore
except ImportError:
    genanki = None

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None

ANKI_SCAN_DIRS = ("02_Koncepty", "04_Zkouska", "01_Zdroje", "05_Priklady")
ANKI_COMMENT_RE = re.compile(r"<!--\s*anki-id:\s*([^|\s>]+)(.*?)-->", re.DOTALL)
ANKI_VALID_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")
NEXT_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+")
FENCED_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

BASE91_TABLE = (
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "!#$%&()*+,-./:;<=>?@[]^_`{|}~"
)

CARD_CSS = """
.card {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  font-size: 18px;
  line-height: 1.5;
  text-align: left;
  color: #1f2937;
  background-color: #ffffff;
  padding: 16px;
}
.nightMode .card {
  color: #e5e7eb;
  background-color: #111827;
}
code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  background: rgba(148, 163, 184, 0.2);
  padding: 1px 4px;
  border-radius: 4px;
}
.source-ref {
  margin-top: 14px;
  font-size: 12px;
  color: #6b7280;
}
.cloze {
  font-weight: 700;
  color: #2563eb;
}
.nightMode .cloze {
  color: #60a5fa;
}
"""


@dataclass
class AnkiCard:
    anki_id: str
    card_type: str  # "basic" | "cloze"
    subjects: list[str]
    tags: list[str]
    source_path: str
    question: str = ""
    answer: str = ""
    cloze_text: str = ""
    skipped: bool = False
    skip_subjects: list[str] = field(default_factory=list)
    guid: str = field(default="")

    def __post_init__(self) -> None:
        if not self.guid:
            self.guid = deterministic_guid(self.anki_id)


def deterministic_int(seed: str) -> int:
    """Return a deterministic positive 31-bit integer ID for Anki models/decks."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    val = int.from_bytes(digest[:4], "big") & 0x7FFFFFFF
    return val if val >= (1 << 30) else (val | (1 << 30))


def deterministic_guid(anki_id: str) -> str:
    """Return a stable Anki GUID across re-imports so flags and FSRS/SM-2 history persist."""
    if genanki is not None:
        return str(genanki.guid_for(anki_id))
    digest = hashlib.sha256(anki_id.encode("utf-8")).digest()
    num = int.from_bytes(digest[:8], "big")
    out: list[str] = []
    base = len(BASE91_TABLE)
    while num > 0:
        out.append(BASE91_TABLE[num % base])
        num //= base
    return "".join(reversed(out))[:10] or "a"


def _parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, text
    raw = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :])
    if yaml is not None:
        try:
            data = yaml.safe_load(raw) or {}
            if isinstance(data, dict):
                return data, body
        except Exception:
            pass
    parsed: dict[str, object] = {}
    for line in raw.splitlines():
        if ":" in line and not line.strip().startswith("#"):
            k, v = line.split(":", 1)
            v = v.strip()
            if v.startswith("[") and v.endswith("]"):
                parsed[k.strip()] = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
            else:
                parsed[k.strip()] = v.strip("\"'")
    return parsed, body


def markdown_math_to_anki_html(text: str) -> str:
    """Convert Markdown text with $...$/$$...$$ math into Anki-safe HTML + MathJax."""
    # Protect inline/fenced code while transforming math delimiters.
    placeholders: dict[str, str] = {}

    def _stash_code(pattern: re.Pattern[str], raw_str: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            key = f"@@CODE_{len(placeholders)}@@"
            code_raw = m.group(0)
            if code_raw.startswith("```"):
                inner = code_raw.strip("`").strip()
                placeholders[key] = f"<pre><code>{html.escape(inner)}</code></pre>"
            else:
                placeholders[key] = f"<code>{html.escape(code_raw[1:-1])}</code>"
            return key

        return pattern.sub(_repl, raw_str)

    s = _stash_code(FENCED_BLOCK_RE, text.strip())
    s = _stash_code(INLINE_CODE_RE, s)

    # Protect escaped currency/literal dollar signs temporarily.
    s = s.replace(r"\$", "@@LITERAL_DOLLAR@@")

    # Convert display math $$...$$ -> \[...\]
    s = re.sub(
        r"\$\$(.+?)\$\$",
        lambda m: f"\\[{html.escape(m.group(1).strip(), quote=False)}\\]",
        s,
        flags=re.DOTALL,
    )
    # Convert inline math $...$ -> \(...\)
    s = re.sub(
        r"(?<!\\)\$([^\n$]+?)(?<!\\)\$",
        lambda m: f"\\({html.escape(m.group(1).strip(), quote=False)}\\)",
        s,
    )
    s = s.replace("@@LITERAL_DOLLAR@@", "$")

    # Escape remaining plain HTML outside MathJax spans? Careful not to double-escape inside \(...\)/\[...\].
    math_slots: dict[str, str] = {}

    def _stash_math(m: re.Match[str]) -> str:
        key = f"@@MATH_{len(math_slots)}@@"
        math_slots[key] = m.group(0)
        return key

    s = re.sub(r"\\\[.+?\\\]|\\\(.+?\\\)", _stash_math, s, flags=re.DOTALL)
    s = html.escape(s, quote=False)

    # Basic inline Markdown formatting on escaped text.
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^\*\n]+?)\*(?!\*)", r"<em>\1</em>", s)
    s = s.replace("\n", "<br>")

    for key, val in math_slots.items():
        s = s.replace(key, val)
    for key, val in placeholders.items():
        s = s.replace(key, val)

    return s


def _parse_card_metadata(meta_str: str) -> tuple[str, list[str], list[str]]:
    card_type = "cloze" if re.search(r"\btype\s*:\s*cloze\b", meta_str, re.IGNORECASE) else "basic"
    tags: list[str] = []
    tags_match = re.search(r"\btags?\s*:\s*([^|>]+)", meta_str, re.IGNORECASE)
    if tags_match:
        for raw_tag in tags_match.group(1).split(","):
            cleaned = re.sub(r"[^a-zA-Z0-9_:/-]+", "_", raw_tag.strip().lstrip("#"))
            if cleaned:
                tags.append(cleaned)
    skip_subjects: list[str] = []
    skip_match = re.search(r"\bskip-for\s*:\s*([^|>]+)", meta_str, re.IGNORECASE)
    if skip_match:
        skip_subjects = [s.strip() for s in skip_match.group(1).split(",") if s.strip()]
    return card_type, tags, skip_subjects


def _extract_subjects(fm: dict[str, object], tags: list[str], rel_path: str) -> list[str]:
    predmet = fm.get("predmet")
    subjects: list[str] = []
    if isinstance(predmet, list):
        subjects = [str(s).strip() for s in predmet if str(s).strip()]
    elif isinstance(predmet, str) and predmet.strip():
        subjects = [predmet.strip()]
    if not subjects and tags:
        subjects = [tags[0].split(":")[0]]
    if not subjects:
        parts = Path(rel_path).parts
        subjects = [parts[1] if len(parts) > 2 else "Obecne"]
    return subjects


def parse_vault_anki_cards(vault_dir: Path, subject_filter: str | None = None) -> list[AnkiCard]:
    """Scan vault Markdown files for <!-- anki-id: ... --> blocks and return parsed cards."""
    cards: list[AnkiCard] = []
    seen_ids: dict[str, str] = {}

    for folder in ANKI_SCAN_DIRS:
        base = vault_dir / folder
        if not base.is_dir():
            continue
        for md_path in sorted(base.rglob("*.md")):
            rel = md_path.relative_to(vault_dir).as_posix()
            raw_text = md_path.read_text(encoding="utf-8")
            fm, body = _parse_frontmatter(raw_text)

            # Strip fenced code blocks before finding cards.
            clean_body = FENCED_BLOCK_RE.sub("", body)
            matches = list(ANKI_COMMENT_RE.finditer(clean_body))
            for idx, match in enumerate(matches):
                anki_id = match.group(1).strip()
                if not ANKI_VALID_ID_RE.match(anki_id):
                    raise ValueError(f"{rel}: invalid anki-id '{anki_id}'")
                if anki_id in seen_ids:
                    raise ValueError(
                        f"{rel}: duplicate anki-id '{anki_id}' (already in {seen_ids[anki_id]})"
                    )
                seen_ids[anki_id] = rel

                end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(clean_body)
                chunk = clean_body[match.end() : end_pos]
                heading_m = NEXT_HEADING_RE.search(chunk)
                if heading_m:
                    chunk = chunk[: heading_m.start()]

                skipped = bool(re.search(r"<!--\s*anki-skip(?:\s*:[^>]*)?\s*-->", chunk, re.IGNORECASE))
                if skipped:
                    continue

                card_type, tags, skip_subjects = _parse_card_metadata(match.group(2))
                subjects = _extract_subjects(fm, tags, rel)
                skip_lower = {s.lower() for s in skip_subjects}
                if subject_filter:
                    target_subj = subject_filter.strip().lower()
                    if target_subj in skip_lower or not any(
                        s.lower() == target_subj for s in subjects
                    ):
                        continue

                chunk_clean = re.sub(r"<!--.*?-->", "", chunk, flags=re.DOTALL)
                if card_type == "cloze":
                    c_match = re.search(r"(?m)^\s*\*\*C:\*\*(.*)$", chunk_clean, re.DOTALL)
                    cloze_body = c_match.group(1).strip() if c_match else ""
                    if not cloze_body or "{{c1::" not in cloze_body:
                        raise ValueError(f"{rel}: invalid cloze body for '{anki_id}'")
                    cards.append(
                        AnkiCard(
                            anki_id=anki_id,
                            card_type="cloze",
                            subjects=subjects,
                            tags=tags,
                            source_path=rel,
                            cloze_text=cloze_body,
                            skip_subjects=skip_subjects,
                        )
                    )
                else:
                    q_hdr = re.search(r"(?m)^\s*\*\*Q:\*\*", chunk_clean)
                    a_hdr = re.search(r"(?m)^\s*\*\*A:\*\*", chunk_clean)
                    if not q_hdr or not a_hdr or a_hdr.start() <= q_hdr.end():
                        raise ValueError(f"{rel}: invalid basic Q/A body for '{anki_id}'")
                    q_body = chunk_clean[q_hdr.end() : a_hdr.start()].strip()
                    a_body = chunk_clean[a_hdr.end() :].strip()
                    if not q_body or not a_body:
                        raise ValueError(f"{rel}: empty Q or A in '{anki_id}'")
                    cards.append(
                        AnkiCard(
                            anki_id=anki_id,
                            card_type="basic",
                            subjects=subjects,
                            tags=tags,
                            source_path=rel,
                            question=q_body,
                            answer=a_body,
                            skip_subjects=skip_subjects,
                        )
                    )

    return cards


def summarize_anki_subjects(vault_dir: Path) -> dict[str, int]:
    """Return {subject: card_count} across the vault."""
    counts: dict[str, int] = {}
    for card in parse_vault_anki_cards(vault_dir):
        skip_lower = {s.lower() for s in card.skip_subjects}
        for subj in card.subjects:
            if subj.lower() in skip_lower:
                continue
            counts[subj] = counts.get(subj, 0) + 1
    return dict(sorted(counts.items()))


def _load_latex_macros_html(vault_dir: Path) -> str:
    macros_file = vault_dir / "LaTeX Makra.md"
    if not macros_file.is_file():
        return ""
    raw = macros_file.read_text(encoding="utf-8")
    m = re.search(r"\$\$(.+?)\$\$", raw, re.DOTALL)
    if not m:
        return ""
    macros = m.group(1).strip()
    return f'<div style="display:none">\\({html.escape(macros, quote=False)}\\)</div>'


def _write_apkg_with_genanki(
    cards: list[AnkiCard],
    deck_name: str,
    out_path: Path,
    macros_html: str,
) -> None:
    assert genanki is not None
    basic_model = genanki.Model(
        deterministic_int("study-hub-basic-v1"),
        "Study Hub Basic (MathJax)",
        fields=[{"name": "Front"}, {"name": "Back"}, {"name": "Source"}],
        templates=[
            {
                "name": "Card 1",
                "qfmt": "{{Front}}",
                "afmt": '{{FrontSide}}<hr id="answer">{{Back}}<div class="source-ref">{{Source}}</div>',
            }
        ],
        css=CARD_CSS,
    )
    cloze_model = genanki.Model(
        deterministic_int("study-hub-cloze-v1"),
        "Study Hub Cloze (MathJax)",
        model_type=genanki.Model.CLOZE,
        fields=[{"name": "Text"}, {"name": "Source"}],
        templates=[
            {
                "name": "Cloze",
                "qfmt": "{{cloze:Text}}",
                "afmt": '{{cloze:Text}}<div class="source-ref">{{Source}}</div>',
            }
        ],
        css=CARD_CSS,
    )
    deck = genanki.Deck(deterministic_int(f"deck::{deck_name}"), deck_name)

    for card in cards:
        if card.card_type == "cloze":
            text_html = markdown_math_to_anki_html(card.cloze_text) + macros_html
            note = genanki.Note(
                model=cloze_model,
                fields=[text_html, html.escape(card.source_path)],
                tags=card.tags,
                guid=card.guid,
            )
        else:
            q_html = markdown_math_to_anki_html(card.question) + macros_html
            a_html = markdown_math_to_anki_html(card.answer)
            note = genanki.Note(
                model=basic_model,
                fields=[q_html, a_html, html.escape(card.source_path)],
                tags=card.tags,
                guid=card.guid,
            )
        deck.add_note(note)

    pkg = genanki.Package(deck)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pkg.write_to_file(str(out_path))


def _write_apkg_stdlib(
    cards: list[AnkiCard],
    deck_name: str,
    out_path: Path,
    macros_html: str,
) -> None:
    """Pure-Python Anki2 SQLite + ZIP .apkg writer fallback when genanki is not installed."""
    now_s = int(time.time())
    now_ms = now_s * 1000
    deck_id = deterministic_int(f"deck::{deck_name}")
    basic_mid = deterministic_int("study-hub-basic-v1")
    cloze_mid = deterministic_int("study-hub-cloze-v1")

    models = {
        str(basic_mid): {
            "id": basic_mid,
            "name": "Study Hub Basic (MathJax)",
            "type": 0,
            "mod": now_s,
            "usn": 0,
            "sortf": 0,
            "did": deck_id,
            "tmpls": [
                {
                    "name": "Card 1",
                    "ord": 0,
                    "qfmt": "{{Front}}",
                    "afmt": '{{FrontSide}}<hr id="answer">{{Back}}<div class="source-ref">{{Source}}</div>',
                    "bqfmt": "",
                    "bafmt": "",
                    "did": None,
                }
            ],
            "flds": [
                {"name": "Front", "ord": 0, "sticky": False, "rtl": False, "font": "Arial", "size": 20},
                {"name": "Back", "ord": 1, "sticky": False, "rtl": False, "font": "Arial", "size": 20},
                {"name": "Source", "ord": 2, "sticky": False, "rtl": False, "font": "Arial", "size": 12},
            ],
            "css": CARD_CSS,
            "latexPre": "",
            "latexPost": "",
        },
        str(cloze_mid): {
            "id": cloze_mid,
            "name": "Study Hub Cloze (MathJax)",
            "type": 1,
            "mod": now_s,
            "usn": 0,
            "sortf": 0,
            "did": deck_id,
            "tmpls": [
                {
                    "name": "Cloze",
                    "ord": 0,
                    "qfmt": "{{cloze:Text}}",
                    "afmt": '{{cloze:Text}}<div class="source-ref">{{Source}}</div>',
                    "bqfmt": "",
                    "bafmt": "",
                    "did": None,
                }
            ],
            "flds": [
                {"name": "Text", "ord": 0, "sticky": False, "rtl": False, "font": "Arial", "size": 20},
                {"name": "Source", "ord": 1, "sticky": False, "rtl": False, "font": "Arial", "size": 12},
            ],
            "css": CARD_CSS,
            "latexPre": "",
            "latexPost": "",
        },
    }
    decks = {
        str(deck_id): {
            "id": deck_id,
            "name": deck_name,
            "mod": now_s,
            "usn": 0,
            "lrnToday": [0, 0],
            "revToday": [0, 0],
            "newToday": [0, 0],
            "timeToday": [0, 0],
            "collapsed": False,
            "desc": "",
            "dyn": 0,
            "conf": 1,
        }
    }
    dconf = {
        "1": {
            "id": 1,
            "name": "Default",
            "mod": 0,
            "usn": 0,
            "maxTaken": 60,
            "autoplay": True,
            "timer": 0,
            "replayq": True,
        }
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "collection.anki2"
        conn = sqlite3.connect(str(db_file))
        try:
            conn.executescript(
                """
                CREATE TABLE col (
                    id integer primary key, crt integer not null, mod integer not null,
                    scm integer not null, ver integer not null, dty integer not null,
                    usn integer not null, ls integer not null, conf text not null,
                    models text not null, decks text not null, dconf text not null,
                    tags text not null
                );
                CREATE TABLE notes (
                    id integer primary key, guid text not null, mid integer not null,
                    mod integer not null, usn integer not null, tags text not null,
                    flds text not null, sfld integer not null, csum integer not null,
                    flags integer not null, data text not null
                );
                CREATE TABLE cards (
                    id integer primary key, nid integer not null, did integer not null,
                    ord integer not null, mod integer not null, usn integer not null,
                    type integer not null, queue integer not null, due integer not null,
                    ivl integer not null, factor integer not null, reps integer not null,
                    lapses integer not null, left integer not null, odue integer not null,
                    odid integer not null, flags integer not null, data text not null
                );
                CREATE TABLE revlog (
                    id integer primary key, cid integer not null, usn integer not null,
                    ease integer not null, ivl integer not null, lastIvl integer not null,
                    factor integer not null, time integer not null, type integer not null
                );
                CREATE TABLE graves (
                    usn integer not null, oid integer not null, type integer not null
                );
                """
            )
            conn.execute(
                "INSERT INTO col VALUES (1, ?, ?, ?, 11, 0, 0, 0, '{}', ?, ?, ?, '{}')",
                (now_s, now_ms, now_ms, json.dumps(models), json.dumps(decks), json.dumps(dconf)),
            )

            for idx, card in enumerate(cards, start=1):
                nid = deterministic_int(f"note::{card.guid}") + idx
                if card.card_type == "cloze":
                    flds_list = [
                        markdown_math_to_anki_html(card.cloze_text) + macros_html,
                        html.escape(card.source_path),
                    ]
                    mid = cloze_mid
                    ords = sorted(
                        {
                            int(m.group(1)) - 1
                            for m in re.finditer(r"\{\{c(\d+)::", card.cloze_text)
                        }
                        or {0}
                    )
                else:
                    flds_list = [
                        markdown_math_to_anki_html(card.question) + macros_html,
                        markdown_math_to_anki_html(card.answer),
                        html.escape(card.source_path),
                    ]
                    mid = basic_mid
                    ords = [0]

                flds = "\x1f".join(flds_list)
                sfld = re.sub(r"<[^>]+>", "", flds_list[0])[:64]
                csum = int(hashlib.sha1(sfld.encode("utf-8")).hexdigest()[:8], 16)
                tags_str = f" {' '.join(card.tags)} " if card.tags else ""
                conn.execute(
                    "INSERT INTO notes VALUES (?, ?, ?, ?, -1, ?, ?, ?, ?, 0, '')",
                    (nid, card.guid, mid, now_s, tags_str, flds, sfld, csum),
                )
                for ord_idx in ords:
                    cid = nid * 10 + ord_idx
                    conn.execute(
                        "INSERT INTO cards VALUES (?, ?, ?, ?, ?, -1, 0, 0, ?, 0, 0, 0, 0, 0, 0, 0, 0, '')",
                        (cid, nid, deck_id, ord_idx, now_s, idx),
                    )
            conn.commit()
        finally:
            conn.close()

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(db_file, arcname="collection.anki2")
            zf.writestr("media", "{}")


def export_subject_apkg(vault_dir: Path, subject: str, out_dir: Path) -> tuple[Path, int]:
    """Export all Anki cards for the given subject into out_dir/<subject>.apkg."""
    cards = parse_vault_anki_cards(vault_dir, subject_filter=subject)
    if not cards:
        raise ValueError(f"No Anki cards found for subject '{subject}'")

    safe_slug = re.sub(r"[^a-zA-Z0-9_.-]+", "_", subject.strip()) or "subject"
    out_path = out_dir / f"{safe_slug}.apkg"
    deck_name = f"Skola::{subject.strip()}"
    macros_html = _load_latex_macros_html(vault_dir)

    if genanki is not None:
        _write_apkg_with_genanki(cards, deck_name, out_path, macros_html)
    else:
        _write_apkg_stdlib(cards, deck_name, out_path, macros_html)

    return out_path, len(cards)
