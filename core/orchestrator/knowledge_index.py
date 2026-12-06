#!/usr/bin/env python3
"""SQLite FTS5 Knowledge Index and Study-Aid Generator for AKE.

Provides incremental Markdown indexing (`sync`), safe BM25 full-text search
(`query`), and automatic formula sheet / Anki flashcard generation (`study-aid`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

EMPTY_SCANNED_MARKER = "<!-- MARKITDOWN_EMPTY_OR_SCANNED"
COMPLETED_MARKER = "<!-- TAMAMLANDI -->"
MAX_CHUNK_CHARS = 2500

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

_DISPLAY_MATH_RE = re.compile(r"\$\$(.+?)\$\$", re.DOTALL)
_INLINE_MATH_RE = re.compile(r"\$([^$\n]+?)\$")
_BULLET_BOLD_RE = re.compile(
    r"^\s*(?:[-*+]|\d+\.)\s+\*\*(.+?)\*\*\s*(?:[:\u2014\u2013\-]\s*)?(.+)$"
)
_BOLD_COLON_RE = re.compile(r"^\s*\*\*(.+?):\*\*\s+(.+)$")
_PLAIN_KV_BULLET_RE = re.compile(r"^\s*[-*+]\s+([^:\n]{2,80}?)\s*:\s+(.+)$")

_FORMULA_HEADING_RE = re.compile(
    r"(?:form[uü]l|denklem|model|equation|formula)", re.IGNORECASE
)
_TERM_HEADING_RE = re.compile(
    r"(?:kavram|terim|tan[ıi]m|term|concept|definition|glossary)", re.IGNORECASE
)


def _read_text_safe(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return ""


def _read_workspace_config(workspace: Path) -> Dict[str, Any]:
    for ws_file in (workspace / ".agent" / "config" / "workspace.json", workspace / "workspace.json"):
        if ws_file.is_file():
            try:
                data = json.loads(_read_text_safe(ws_file))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
    return {}


def _is_excluded_path(path: Path, workspace: Path) -> bool:
    try:
        rel_parts = path.resolve().relative_to(workspace.resolve()).parts
    except Exception:
        rel_parts = path.parts
    for part in rel_parts:
        if part.lower() == "sinav_paketleri":
            return True
    return False


def _starts_with_empty_marker(text: str) -> bool:
    return text.lstrip("\ufeff \t\r\n").startswith(EMPTY_SCANNED_MARKER)


def _detect_course_from_alias(text: str, ws_cfg: Dict[str, Any]) -> str:
    aliases = ws_cfg.get("course_aliases")
    if isinstance(aliases, dict):
        for course_name, pattern in aliases.items():
            if not isinstance(pattern, str) or not pattern:
                continue
            try:
                if re.search(pattern, text):
                    return str(course_name)
            except re.error:
                continue
    return "General"


def _discover_courses(workspace: Path, ws_cfg: Dict[str, Any]) -> List[str]:
    courses: List[str] = []
    seen = set()

    for key in ("courses", "triage_extra_targets"):
        items = ws_cfg.get(key)
        if isinstance(items, list):
            for item in items:
                c = str(item).strip()
                if c and c not in seen and (workspace / c).is_dir():
                    courses.append(c)
                    seen.add(c)

    skip_names = {
        str(x).lower()
        for x in (ws_cfg.get("skip_names") or [])
        if isinstance(x, str)
    }
    skip_names.update({".agent", ".git", "__pycache__", "node_modules", "sinav_paketleri"})

    try:
        for child in sorted(workspace.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir():
                continue
            if child.name.startswith(".") or child.name.lower() in skip_names:
                continue
            if child.name in seen:
                continue
            if (child / "01_Konu_Anlatimlari").is_dir() or (child / "02_Odev_Cozumleri").is_dir():
                courses.append(child.name)
                seen.add(child.name)
    except OSError:
        pass

    return courses


def _discover_markdown_files(workspace: Path) -> List[Tuple[Path, str]]:
    """Return list of (resolved_path, course) for all eligible Markdown files."""
    ws_cfg = _read_workspace_config(workspace)
    courses = _discover_courses(workspace, ws_cfg)
    discovered: Dict[str, Tuple[Path, str]] = {}

    def _add_file(md_path: Path, course: str) -> None:
        if not md_path.is_file() or md_path.is_symlink():
            return
        if _is_excluded_path(md_path, workspace):
            return
        try:
            resolved = md_path.resolve()
        except OSError:
            resolved = md_path
        key = str(resolved)
        if key not in discovered:
            discovered[key] = (resolved, course)

    # 1. Course notes and homework solutions
    for course in courses:
        for subdir in ("01_Konu_Anlatimlari", "02_Odev_Cozumleri"):
            base_dir = workspace / course / subdir
            if not base_dir.is_dir():
                continue
            for md_file in sorted(base_dir.rglob("*.md")):
                _add_file(md_file, course)

    # 2. Cached Markdown files in .agent/md-cache
    md_cache = workspace / ".agent" / "md-cache"
    if md_cache.is_dir():
        for md_file in sorted(md_cache.rglob("*.md")):
            try:
                rel_parts = md_file.resolve().relative_to(md_cache.resolve()).parts
            except Exception:
                rel_parts = ()
            if len(rel_parts) >= 2:
                course = rel_parts[0]
            else:
                course = _detect_course_from_alias(md_file.name, ws_cfg)
            _add_file(md_file, course)

    return list(discovered.values())


def _split_oversized_text(text: str, limit: int = MAX_CHUNK_CHARS) -> List[str]:
    """Split a long section cleanly on paragraph/line boundaries up to `limit` chars."""
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= limit:
        return [stripped]

    chunks: List[str] = []
    paragraphs = re.split(r"\n{2,}", stripped)
    current: List[str] = []
    current_len = 0

    def _flush() -> None:
        nonlocal current, current_len
        if current:
            joined = "\n\n".join(current).strip()
            if joined:
                chunks.append(joined)
            current = []
            current_len = 0

    for para in paragraphs:
        p = para.strip()
        if not p:
            continue
        if len(p) <= limit:
            added = len(p) + (2 if current else 0)
            if current_len + added > limit:
                _flush()
            current.append(p)
            current_len += len(p) + (2 if len(current) > 1 else 0)
            continue

        _flush()
        # Paragraph itself exceeds limit: split by single lines
        line_buf: List[str] = []
        line_len = 0
        for line in p.splitlines():
            if len(line) > limit:
                if line_buf:
                    chunks.append("\n".join(line_buf).strip())
                    line_buf = []
                    line_len = 0
                for idx in range(0, len(line), limit):
                    part = line[idx : idx + limit].strip()
                    if part:
                        chunks.append(part)
                continue
            added = len(line) + (1 if line_buf else 0)
            if line_len + added > limit:
                chunks.append("\n".join(line_buf).strip())
                line_buf = [line]
                line_len = len(line)
            else:
                line_buf.append(line)
                line_len += added
        if line_buf:
            joined_lines = "\n".join(line_buf).strip()
            if joined_lines:
                chunks.append(joined_lines)

    _flush()
    return chunks


def chunk_markdown(text: str, fallback_title: str) -> List[Tuple[str, str]]:
    """Split Markdown text into `(section_title, content)` chunks."""
    lines = text.splitlines()
    sections: List[Tuple[str, List[str]]] = []
    heading_levels: Dict[int, str] = {}
    current_title = fallback_title
    current_lines: List[str] = []
    in_fence = False
    fence_marker = ""

    def _build_title() -> str:
        parts = [heading_levels[lvl] for lvl in sorted(heading_levels) if heading_levels[lvl]]
        return " > ".join(parts) if parts else fallback_title

    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            current_lines.append(line)
            continue

        if not in_fence:
            h_match = _HEADING_RE.match(line)
            if h_match:
                body = "\n".join(current_lines).strip()
                if body:
                    sections.append((current_title, current_lines))
                level = len(h_match.group(1))
                title_text = h_match.group(2).strip()
                heading_levels[level] = title_text
                for deeper in list(heading_levels.keys()):
                    if deeper > level:
                        del heading_levels[deeper]
                current_title = _build_title()
                current_lines = [line]
                continue

        current_lines.append(line)

    if current_lines and "\n".join(current_lines).strip():
        sections.append((current_title, current_lines))

    result: List[Tuple[str, str]] = []
    for sec_title, sec_lines in sections:
        raw_body = "\n".join(sec_lines).strip()
        if not raw_body:
            continue
        for piece in _split_oversized_text(raw_body, MAX_CHUNK_CHARS):
            result.append((sec_title, piece))

    return result


def _db_path(workspace: Path) -> Path:
    return workspace / ".agent" / "knowledge.db"


def _connect_db(workspace: Path) -> sqlite3.Connection:
    db_file = _db_path(workspace)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS files_meta ("
        "path TEXT PRIMARY KEY, "
        "course TEXT, "
        "mtime REAL, "
        "size INTEGER)"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
        "course, source_path, rel_path, section_title, content, "
        "tokenize='unicode61 remove_diacritics 2')"
    )
    conn.commit()
    return conn


def sync_workspace(workspace: Path) -> Dict[str, Any]:
    """Incrementally synchronize Markdown files into `<workspace>/.agent/knowledge.db`."""
    ws = workspace.resolve()
    conn = _connect_db(ws)
    try:
        existing_meta: Dict[str, Tuple[float, int]] = {}
        for row in conn.execute("SELECT path, mtime, size FROM files_meta"):
            existing_meta[str(row["path"])] = (float(row["mtime"]), int(row["size"]))

        discovered = _discover_markdown_files(ws)
        discovered_keys = {str(p): (p, c) for p, c in discovered}

        indexed_files = 0
        with conn:
            # Prune deleted or newly excluded paths
            for old_path in list(existing_meta.keys()):
                if old_path not in discovered_keys:
                    conn.execute("DELETE FROM chunks_fts WHERE source_path = ?", (old_path,))
                    conn.execute("DELETE FROM files_meta WHERE path = ?", (old_path,))

            for path_str, (file_path, course) in discovered_keys.items():
                try:
                    st = file_path.stat()
                except OSError:
                    continue
                mtime = float(st.st_mtime)
                size = int(st.st_size)

                prev = existing_meta.get(path_str)
                if prev is not None and abs(prev[0] - mtime) < 1e-6 and prev[1] == size:
                    continue

                text = _read_text_safe(file_path)
                if _starts_with_empty_marker(text):
                    conn.execute("DELETE FROM chunks_fts WHERE source_path = ?", (path_str,))
                    conn.execute("DELETE FROM files_meta WHERE path = ?", (path_str,))
                    continue

                try:
                    rel_path = file_path.relative_to(ws).as_posix()
                except ValueError:
                    rel_path = file_path.name

                chunks = chunk_markdown(text, file_path.stem)
                conn.execute("DELETE FROM chunks_fts WHERE source_path = ?", (path_str,))
                if chunks:
                    conn.executemany(
                        "INSERT INTO chunks_fts (course, source_path, rel_path, section_title, content) "
                        "VALUES (?, ?, ?, ?, ?)",
                        [(course, path_str, rel_path, title, body) for title, body in chunks],
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO files_meta (path, course, mtime, size) "
                    "VALUES (?, ?, ?, ?)",
                    (path_str, course, mtime, size),
                )
                indexed_files += 1

        total_files = int(conn.execute("SELECT COUNT(*) FROM files_meta").fetchone()[0])
        total_chunks = int(conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0])
        return {
            "ok": True,
            "indexed_files": indexed_files,
            "total_files": total_files,
            "total_chunks": total_chunks,
        }
    finally:
        conn.close()


def sanitize_fts_tokens(query: str) -> List[str]:
    """Extract safe alphanumeric/Unicode tokens for FTS5 MATCH queries."""
    tokens: List[str] = []
    seen = set()
    for tok in _TOKEN_RE.findall(query or ""):
        clean = tok.replace('"', "").strip()
        if clean and clean.lower() not in seen:
            tokens.append(clean)
            seen.add(clean.lower())
    return tokens


def _run_fts_search(
    conn: sqlite3.Connection,
    match_expr: str,
    course: Optional[str],
    top: int,
) -> List[Dict[str, Any]]:
    sql = (
        "SELECT course, source_path, rel_path, section_title, "
        "snippet(chunks_fts, 4, '**', '**', '...', 24) AS snippet, "
        "content, bm25(chunks_fts) AS raw_score "
        "FROM chunks_fts "
        "WHERE chunks_fts MATCH ? "
    )
    params: List[Any] = [match_expr]
    if course:
        sql += "AND course = ? "
        params.append(course)
    sql += "ORDER BY raw_score ASC LIMIT ?"
    params.append(max(1, top))

    rows = conn.execute(sql, params).fetchall()
    results: List[Dict[str, Any]] = []
    for row in rows:
        raw_score = float(row["raw_score"]) if row["raw_score"] is not None else 0.0
        results.append(
            {
                "course": row["course"],
                "source_path": row["source_path"],
                "rel_path": row["rel_path"],
                "section_title": row["section_title"],
                "snippet": row["snippet"],
                "content": row["content"],
                "score": round(-raw_score, 4),
            }
        )
    return results


def query_index(
    workspace: Path,
    query: str,
    course: Optional[str] = None,
    top: int = 5,
) -> Dict[str, Any]:
    """Search indexed chunks using sanitized FTS5 AND/OR token expressions and BM25."""
    ws = workspace.resolve()
    tokens = sanitize_fts_tokens(query)
    if not tokens:
        return {"ok": True, "query": query, "count": 0, "results": []}

    conn = _connect_db(ws)
    try:
        quoted = [f'"{tok}"' for tok in tokens]
        results: List[Dict[str, Any]] = []
        try:
            if len(quoted) > 1:
                results = _run_fts_search(conn, " AND ".join(quoted), course, top)
            if not results:
                results = _run_fts_search(conn, " OR ".join(quoted), course, top)
        except sqlite3.OperationalError:
            results = []
        return {
            "ok": True,
            "query": query,
            "count": len(results),
            "results": results,
        }
    finally:
        conn.close()


def _clean_label(raw: str) -> str:
    text = re.sub(r"[`*_#]", "", raw).strip()
    text = text.rstrip(":").strip()
    text = re.sub(r"\s+", " ", text)
    return text


def _extract_study_items(
    chunks: Sequence[Tuple[str, str, str]],
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Extract (terms, formulas) from `(rel_path, section_title, content)` records."""
    terms: List[Dict[str, str]] = []
    formulas: List[Dict[str, str]] = []
    seen_terms = set()
    seen_formulas = set()

    for rel_path, section_title, content in chunks:
        if rel_path.endswith("_Formul_Ozeti.md"):
            continue

        is_formula_sec = bool(_FORMULA_HEADING_RE.search(section_title))
        is_term_sec = bool(_TERM_HEADING_RE.search(section_title))

        # 1. Extract display math blocks $$...$$ with preceding context label
        for match in _DISPLAY_MATH_RE.finditer(content):
            expr = re.sub(r"\s+", " ", match.group(1)).strip()
            if not expr:
                continue
            prefix = content[: match.start()].rstrip()
            label = section_title
            if prefix:
                prev_lines = [ln.strip() for ln in prefix.splitlines() if ln.strip()]
                if prev_lines:
                    candidate = _clean_label(prev_lines[-1])
                    if candidate and len(candidate) <= 120 and "$$" not in candidate:
                        label = candidate

            norm_key = re.sub(r"\s+", "", expr)
            if norm_key not in seen_formulas:
                seen_formulas.add(norm_key)
                formulas.append(
                    {
                        "label": label,
                        "formula": f"$$ {expr} $$",
                        "section": section_title,
                        "source": rel_path,
                    }
                )

        # 2. Line-by-line scan for bolded terms and formula-section equations
        lines = content.splitlines()
        in_fence = False
        for idx, line in enumerate(lines):
            if _FENCE_RE.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue

            stripped = line.strip()
            if not stripped:
                continue

            # Bolded term definitions
            term_match = _BULLET_BOLD_RE.match(stripped) or _BOLD_COLON_RE.match(stripped)
            if term_match:
                term_name = _clean_label(term_match.group(1))
                term_def = re.sub(r"\s+", " ", term_match.group(2)).strip()
                if term_name and term_def and term_name.lower() not in seen_terms:
                    seen_terms.add(term_name.lower())
                    terms.append(
                        {
                            "term": term_name,
                            "definition": term_def,
                            "section": section_title,
                            "source": rel_path,
                        }
                    )
            elif is_term_sec:
                kv_match = _PLAIN_KV_BULLET_RE.match(stripped)
                if kv_match:
                    term_name = _clean_label(kv_match.group(1))
                    term_def = re.sub(r"\s+", " ", kv_match.group(2)).strip()
                    if term_name and term_def and term_name.lower() not in seen_terms:
                        seen_terms.add(term_name.lower())
                        terms.append(
                            {
                                "term": term_name,
                                "definition": term_def,
                                "section": section_title,
                                "source": rel_path,
                            }
                        )

            # Inline equations inside formula-oriented sections
            if is_formula_sec and "$$" not in stripped:
                inline_matches = _INLINE_MATH_RE.findall(stripped)
                if inline_matches and any("=" in m for m in inline_matches):
                    eq_expr = "; ".join(f"${m.strip()}$" for m in inline_matches if "=" in m)
                    norm_key = re.sub(r"\s+", "", eq_expr)
                    if norm_key not in seen_formulas:
                        seen_formulas.add(norm_key)
                        lbl = _clean_label(re.sub(r"\$[^$]+\$", "", stripped)) or section_title
                        formulas.append(
                            {
                                "label": lbl[:120],
                                "formula": eq_expr,
                                "section": section_title,
                                "source": rel_path,
                            }
                        )

            # Subheading term fallback (### Term followed by definition paragraph)
            if is_term_sec and stripped.startswith("### "):
                h_term = _clean_label(stripped[4:])
                if h_term and idx + 1 < len(lines):
                    next_lines: List[str] = []
                    for nxt in lines[idx + 1 :]:
                        ns = nxt.strip()
                        if not ns:
                            if next_lines:
                                break
                            continue
                        if ns.startswith("#"):
                            break
                        next_lines.append(ns)
                    desc = re.sub(r"\s+", " ", " ".join(next_lines)).strip()
                    if desc and h_term.lower() not in seen_terms:
                        seen_terms.add(h_term.lower())
                        terms.append(
                            {
                                "term": h_term,
                                "definition": desc,
                                "section": section_title,
                                "source": rel_path,
                            }
                        )

    return terms, formulas


def _load_course_chunks(workspace: Path, course: str) -> List[Tuple[str, str, str]]:
    """Load `(rel_path, section_title, content)` from DB, falling back to disk."""
    ws = workspace.resolve()
    chunks: List[Tuple[str, str, str]] = []
    db_file = _db_path(ws)
    if db_file.is_file():
        conn = _connect_db(ws)
        try:
            rows = conn.execute(
                "SELECT rel_path, section_title, content FROM chunks_fts WHERE course = ? ORDER BY rowid ASC",
                (course,),
            ).fetchall()
            for r in rows:
                chunks.append((str(r["rel_path"]), str(r["section_title"]), str(r["content"])))
        finally:
            conn.close()

    if chunks:
        return chunks

    # Fallback: read `<Course>/01_Konu_Anlatimlari/**/*.md` directly
    notes_dir = ws / course / "01_Konu_Anlatimlari"
    if notes_dir.is_dir():
        for md_file in sorted(notes_dir.rglob("*.md")):
            if md_file.name.endswith("_Formul_Ozeti.md"):
                continue
            text = _read_text_safe(md_file)
            if _starts_with_empty_marker(text):
                continue
            try:
                rel = md_file.resolve().relative_to(ws).as_posix()
            except ValueError:
                rel = md_file.name
            for sec_title, body in chunk_markdown(text, md_file.stem):
                chunks.append((rel, sec_title, body))

    return chunks


def _sanitize_tsv_field(value: str) -> str:
    return re.sub(r"[\t\r\n]+", " ", value).strip()


def generate_study_aid(
    workspace: Path,
    course: str,
    kind: str,
    out_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Generate a formula summary sheet or Anki TSV flashcards for `course`."""
    ws = workspace.resolve()
    chunks = _load_course_chunks(ws, course)
    terms, formulas = _extract_study_items(chunks)

    default_dir = ws / course / "01_Konu_Anlatimlari"
    if kind == "formula":
        target = out_path.resolve() if out_path else (default_dir / f"{course}_Formul_Ozeti.md")
        target.parent.mkdir(parents=True, exist_ok=True)
        lines: List[str] = [
            COMPLETED_MARKER,
            f"# {course} — Formül ve Model Özeti",
            "",
        ]
        if formulas:
            lines.append("## Formüller ve Modeller")
            lines.append("")
            for item in formulas:
                lines.append(f"### {item['label']}")
                lines.append(f"- **Kaynak:** `{item['source']}` ({item['section']})")
                lines.append("")
                lines.append(item["formula"])
                lines.append("")
        if terms:
            lines.append("## Temel Kavramlar ve Terimler")
            lines.append("")
            for item in terms:
                lines.append(f"- **{item['term']}:** {item['definition']}")
            lines.append("")
        if not formulas and not terms:
            lines.append("_Bu ders için henüz çıkarılabilir formül veya terim bulunamadı._")
            lines.append("")

        target.write_text("\n".join(lines), encoding="utf-8")
        return {
            "ok": True,
            "kind": "formula",
            "out_path": str(target),
            "items_count": len(formulas) + len(terms),
        }

    if kind == "anki":
        target = out_path.resolve() if out_path else (default_dir / f"{course}_Anki_Flashcards.tsv")
        target.parent.mkdir(parents=True, exist_ok=True)
        cards: List[Tuple[str, str]] = []
        seen_fronts = set()

        for item in terms:
            front = _sanitize_tsv_field(f"[{course}] {item['term']}")
            back = _sanitize_tsv_field(item["definition"])
            if front and back and front.lower() not in seen_fronts:
                seen_fronts.add(front.lower())
                cards.append((front, back))

        for item in formulas:
            front = _sanitize_tsv_field(f"[{course}] Formül: {item['label']}")
            back = _sanitize_tsv_field(item["formula"])
            if front and back and front.lower() not in seen_fronts:
                seen_fronts.add(front.lower())
                cards.append((front, back))

        tsv_content = "".join(f"{f}\t{b}\n" for f, b in cards)
        target.write_text(tsv_content, encoding="utf-8")
        return {
            "ok": True,
            "kind": "anki",
            "out_path": str(target),
            "items_count": len(cards),
        }

    raise ValueError(f"Unsupported study-aid kind: {kind}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SQLite FTS5 Knowledge Index and Study-Aid CLI."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Incrementally index workspace Markdown files.")
    p_sync.add_argument("--workspace", required=True, help="Workspace root directory.")

    p_query = sub.add_parser("query", help="Search indexed chunks using BM25 FTS5.")
    p_query.add_argument("--workspace", required=True, help="Workspace root directory.")
    p_query.add_argument("--q", required=True, help="Search query text.")
    p_query.add_argument("--course", default=None, help="Optional course filter.")
    p_query.add_argument("--top", type=int, default=5, help="Max results to return.")
    p_query.add_argument("--json", action="store_true", help="Output JSON.")

    p_aid = sub.add_parser("study-aid", help="Generate formula summary or Anki TSV.")
    p_aid.add_argument("--workspace", required=True, help="Workspace root directory.")
    p_aid.add_argument("--course", required=True, help="Target course name.")
    p_aid.add_argument(
        "--kind", required=True, choices=["formula", "anki"], help="Study-aid type."
    )
    p_aid.add_argument("--out", default=None, help="Optional output file path.")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    workspace = Path(args.workspace)

    if args.command == "sync":
        res = sync_workspace(workspace)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.command == "query":
        res = query_index(workspace, args.q, course=args.course, top=args.top)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            if not res["results"]:
                print("No matching chunks found.")
            for i, item in enumerate(res["results"], start=1):
                print(
                    f"[{i}] ({item['course']}) {item['rel_path']} | "
                    f"{item['section_title']} (score={item['score']})"
                )
                print(f"    {item['snippet']}")
        return 0

    if args.command == "study-aid":
        out_p = Path(args.out) if args.out else None
        res = generate_study_aid(workspace, args.course, args.kind, out_path=out_p)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
