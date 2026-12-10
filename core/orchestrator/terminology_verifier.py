"""Zero-token terminology scanner, queue builder, and surgical applier for AKE.

Implements the 3-step TerminologyAudit pipeline:
1. `scan`: Deterministically scans `.md` and `.tex` files for:
   - Active rule violations (`BARE_TR`, `REVERSE_PARENTHETICAL`,
     `REPEAT_PARENTHETICAL`, `CODE_FONT`)
   - New term translation candidates from `Kavramlar ve Terimler` bullet headers
   Outputs:
   - Internal queue JSON with exact file/line/span coordinates (never sent to LLM)
   - Compact prompt items JSON (`id`, `course`, `section`, `issue_type`,
     `matched_phrase`, `suggested_en`, `sentence`) for `gemini-4-hydrogen-low`
2. `apply`: Consumes the LLM's compact JSON decisions:
   - Updates `terminology-rules.json` (`course_rules` and `ignore_phrases`)
   - Applies surgical line-level replacements in `.md`/`.tex` files without touching
     math blocks, labels/refs, code listings, or comments
   - Updates `terminology-registry.json` with SHA-256 hashes
   - Emits optional Markdown report and list of modified `.tex` files to recompile
3. `status`: Returns compact registry & rule counts for dashboard/CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_AUDIT_EXTS = frozenset({".md", ".tex"})
_AUDIT_SUBDIRS = (
    "01_Konu_Anlatimlari",
    "02_Odev_Cozumleri",
    "03_LaTeX_Kaynaklari",
)
_EXAM_PACK_PATH_RE = re.compile(r"(?:^|[\\/])Sinav_Paketleri(?:[\\/]|$)", re.IGNORECASE)
_EXAM_PACK_MARKER = "% [OTOMATIK_SINAV_PAKETI]"

# Turkish vowel/consonant suffix letters allowed immediately after a banned Turkish phrase
_TR_WORD_CHARS = r"A-Za-zÇĞİÖŞÜçğıöşü"
_TR_SUFFIX_RE = r"(?:['’]?[a-zçğıöşü]{1,10})?"

# Patterns for protected spans (math, latex commands, code)
_MD_FENCE_RE = re.compile(r"^\s*```")
_TEX_ENV_SKIP_START = re.compile(
    r"\\begin\{(equation\*?|align\*?|gather\*?|multline\*?|eqnarray\*?|lstlisting|verbatim|minted|tabular\*?|array)\}"
)
_TEX_ENV_SKIP_END = re.compile(
    r"\\end\{(equation\*?|align\*?|gather\*?|multline\*?|eqnarray\*?|lstlisting|verbatim|minted|tabular\*?|array)\}"
)
_INLINE_SKIP_RE = re.compile(
    r"(\$\$[^$]*\$\$|\$[^$\n]+\$|\\\([^\n]*?\\\)|\\\[[^\n]*?\\\]"
    r"|\\(?:label|ref|eqref|pageref|cite|includegraphics|url|href)\{[^}]*\}"
    r"|\\(?:usepackage|documentclass|newcommand|renewcommand)(?:\[[^\]]*\])?\{[^}]*\})"
)

# Section heading matchers
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_TEX_HEADING_RE = re.compile(r"\\(?:chapter|section|subsection|subsubsection)\*?\{([^}]+)\}")

# Generic reverse-parenthetical detector anywhere in document:
# Matches "Türkçe İfade (English Term)" even when not yet in terminology-rules.json,
# e.g. "Tek Çözüm (Unique Solution)", "Gereksiz Denklem (Redundancy)".
_GENERIC_REVERSE_PAREN_RE = re.compile(
    r"(?:^|(?<=[\s\*\.\:\;\,\-\—\{\[]))"
    r"([A-Za-zÇĞİÖŞÜçğıöşü][A-Za-zÇĞİÖŞÜçğıöşü\-']*(?:\s+[A-Za-zÇĞİÖŞÜçğıöşü][A-Za-zÇĞİÖŞÜçğıöşü\-']*){0,3})"
    r"\s*\(\s*([A-Z][A-Za-z\-']*(?:\s+[A-Za-z][A-Za-z\-']*){0,4})\s*\)"
)
_HAS_TR_SPECIFIC_RE = re.compile(r"[çğıöşüÇĞİÖŞÜ]")
_SKIP_EN_PAREN_WORDS = frozenset({
    "fig", "figure", "table", "eq", "equation", "section", "sec", "chapter", "ch",
    "part", "step", "case", "example", "note", "see", "ref", "page", "p", "pp",
    "si", "matlab", "python", "excel", "vba", "pdf", "tex", "md", "tr", "en",
    "me", "mt1", "mt2", "hw", "ps",
})
# Profile-specific extra words (e.g. institution abbreviations) come from
# `skip_paren_words` in the workspace terminology-rules.json, not from core.
#   - **English Term (kısa Türkçe karşılık):** ...
#   \item \textbf{English Term (kısa Türkçe karşılık):} ...
_CANDIDATE_BULLET_RE = re.compile(
    r"(?:^\s*[-*]\s+\*\*|\\item\s+\\textbf\{)"
    r"([A-Za-z][A-Za-z0-9\-\s/]{2,48}?)\s*\(([^()]{3,42})\)"
)

_DISQUALIFY_CANDIDATE_RE = re.compile(
    r"(?:[0-9=<>±×÷,;:]|\b(?:örneğin|bkz|şekil|tablo|bölüm|denklem|sayfa|için|olarak|olan|olur|yapar|edilir|verir|gösterir|kullanılır|dır|dir|dur|dür|tır|tir|tur|tür)\b)",
    re.IGNORECASE,
)

# Everyday single Turkish words that should never be auto-banned alone
_TR_STOPWORDS = frozenset({
    "hata", "hız", "alan", "güç", "değer", "yük", "akış", "basınç", "sıcaklık",
    "zaman", "adım", "nokta", "doğru", "eğri", "yüzey", "hacim", "kütle", "kuvvet",
    "enerji", "verim", "sistem", "model", "çözüm", "soru", "örnek", "yöntem",
    "matris", "vektör", "fonksiyon", "denklem", "değişken", "sabit", "katsayı",
    "sınır", "aralık", "bölge", "oran", "fark", "toplam", "çarpım", "türev",
    "integral", "kök", "grafik", "tablo", "şekil", "not", "özet", "amaç", "kısıt",
})


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            raw = path.read_text(encoding=enc).strip()
            if not raw:
                return default
            return json.loads(raw)
        except Exception:
            continue
    return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _norm_rel(root: Path, fp: Path) -> str:
    try:
        return str(fp.resolve().relative_to(root.resolve())).replace("\\", "/")
    except Exception:
        return str(fp).replace("\\", "/")


def _is_exam_pack(fp: Path) -> bool:
    if _EXAM_PACK_PATH_RE.search(str(fp)):
        return True
    if fp.suffix.lower() == ".tex":
        if fp.name.lower().endswith("_paket.tex"):
            return True
        try:
            with fp.open("r", encoding="utf-8", errors="ignore") as fh:
                for _ in range(10):
                    line = fh.readline()
                    if not line:
                        break
                    if _EXAM_PACK_MARKER in line:
                        return True
        except OSError:
            pass
    return False


def _discover_courses(workspace: Path, course_filter: str = "") -> List[str]:
    if course_filter:
        return [course_filter]
    courses: List[str] = []
    ws_json = workspace / ".agent" / "config" / "workspace.json"
    if ws_json.is_file():
        data = _read_json(ws_json, {})
        if isinstance(data, dict) and isinstance(data.get("courses"), list):
            courses = [str(c) for c in data["courses"] if str(c).strip()]
    if not courses:
        for child in sorted(workspace.iterdir()):
            if child.is_dir() and re.match(r"^[A-Z]{2,5}_\d{3}$", child.name):
                courses.append(child.name)
    return courses


def _discover_files(
    workspace: Path,
    courses: Sequence[str],
    explicit_files: Sequence[str] = (),
) -> List[Tuple[str, Path]]:
    results: List[Tuple[str, Path]] = []
    seen = set()

    if explicit_files:
        for raw in explicit_files:
            for part in str(raw).split(";"):
                p_str = part.strip()
                if not p_str:
                    continue
                cand = Path(p_str)
                if not cand.is_absolute():
                    cand = workspace / p_str
                if not cand.is_file() or cand.suffix.lower() not in _AUDIT_EXTS:
                    continue
                if _is_exam_pack(cand):
                    continue
                rel = _norm_rel(workspace, cand)
                course = rel.split("/")[0] if "/" in rel else "Genel"
                key = str(cand.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    results.append((course, cand.resolve()))
        return results

    for course in courses:
        for sub in _AUDIT_SUBDIRS:
            base = workspace / course / sub
            if not base.is_dir():
                continue
            for fp in sorted(base.rglob("*")):
                if not fp.is_file() or fp.suffix.lower() not in _AUDIT_EXTS:
                    continue
                if "_Eski_Versiyonlar" in fp.parts or "graphify-out" in fp.parts:
                    continue
                if _is_exam_pack(fp):
                    continue
                key = str(fp.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    results.append((course, fp.resolve()))
    return results


def _mask_protected_spans(line: str, is_tex: bool) -> List[Tuple[int, int]]:
    """Return sorted list of [start, end) character spans that must NOT be edited."""
    spans: List[Tuple[int, int]] = []
    # For TeX, unescaped % starts a comment to end of line
    if is_tex:
        idx = 0
        while idx < len(line):
            pos = line.find("%", idx)
            if pos == -1:
                break
            # Check preceding backslashes
            bs = 0
            k = pos - 1
            while k >= 0 and line[k] == "\\":
                bs += 1
                k -= 1
            if bs % 2 == 0:
                spans.append((pos, len(line)))
                break
            idx = pos + 1

    for m in _INLINE_SKIP_RE.finditer(line):
        spans.append((m.start(), m.end()))

    spans.sort()
    return spans


def _overlaps(start: int, end: int, masked: Sequence[Tuple[int, int]]) -> bool:
    for ms, me in masked:
        if start < me and end > ms:
            return True
    return False


def _extract_sentence(line: str, start: int, end: int) -> str:
    """Extract a clean local sentence snippet around [start, end) without full file text."""
    left = max(0, start - 140)
    right = min(len(line), end + 140)
    snippet = line[left:right].strip()
    if left > 0:
        snippet = "..." + snippet
    if right < len(line):
        snippet = snippet + "..."
    return snippet


def _match_case_style(source: str, target: str) -> str:
    """Preserve basic capitalization style of source phrase when replacing."""
    if not source or not target:
        return target
    if source.isupper() and len(source) > 1:
        return target.upper()
    words = source.split()
    if len(words) > 1 and all(w[0].isupper() for w in words if w and w[0].isalpha()):
        # Title Case if source was Title Case and target has no custom internal caps
        if target == target.lower():
            return " ".join(w[:1].upper() + w[1:] for w in target.split())
    if source[0].isupper() and target[0].islower():
        return target[0].upper() + target[1:]
    return target


def _strip_code_font(matched: str) -> str:
    m = matched.strip()
    if m.startswith("`") and m.endswith("`") and len(m) >= 2:
        return m[1:-1]
    tm = re.match(r"^\\texttt\{(.*)\}$", m)
    if tm:
        return tm.group(1)
    return m


def _extract_paren_en(matched: str) -> str:
    pm = re.search(r"\(\s*([^()]+?)\s*\)\s*$", matched)
    return pm.group(1).strip() if pm else ""
def _tr_lower(text: str) -> str:
    return text.replace("I", "ı").replace("İ", "i").lower()


def _load_rules_for_course(rules_data: Dict[str, Any], course: str) -> Tuple[List[Dict[str, Any]], set]:
    merged: List[Dict[str, Any]] = []
    seen_en = set()
    for item in rules_data.get("global_rules", []) or []:
        en = str(item.get("en", "")).strip()
        if en and en.lower() not in seen_en:
            seen_en.add(en.lower())
            merged.append(item)
    course_map = rules_data.get("course_rules", {}) or {}
    for item in course_map.get(course, []) or []:
        en = str(item.get("en", "")).strip()
        if en and en.lower() not in seen_en:
            seen_en.add(en.lower())
            merged.append(item)
        elif en:
            # Merge extra banned_tr variants into existing entry
            for existing in merged:
                if existing.get("en", "").lower() == en.lower():
                    bset = list(existing.get("banned_tr", []))
                    for b in item.get("banned_tr", []) or []:
                        if b not in bset:
                            bset.append(b)
                    existing["banned_tr"] = bset
                    break
    ignores = {_tr_lower(str(x).strip()) for x in (rules_data.get("ignore_phrases", []) or []) if str(x).strip()}
    return merged, ignores


def _compile_rule_patterns(rules: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    compiled: List[Dict[str, Any]] = []
    for r in rules:
        en = str(r.get("en", "")).strip()
        banned_list = [str(b).strip() for b in (r.get("banned_tr", []) or []) if str(b).strip()]
        if not en or not banned_list:
            continue
        # Longest banned variants first to avoid partial matches
        banned_sorted = sorted(banned_list, key=len, reverse=True)
        alt = "|".join(re.escape(b) for b in banned_sorted)
        tr_re = re.compile(
            rf"(?<![{_TR_WORD_CHARS}])(?:{alt}){_TR_SUFFIX_RE}(?![{_TR_WORD_CHARS}])",
            re.IGNORECASE,
        )
        en_esc = re.escape(en)
        # First-pass allowed pattern: English Term (banned_tr...)
        en_before_paren_re = re.compile(
            rf"{en_esc}(?:s|es)?\s*\(\s*$",
            re.IGNORECASE,
        )
        # Reverse parenthetical: banned_tr (English Term)
        en_after_paren_re = re.compile(
            rf"^\s*\(\s*{en_esc}(?:s|es)?\s*\)",
            re.IGNORECASE,
        )
        # Code font misuse: `English Term` or \texttt{English Term}
        code_font_re = re.compile(
            rf"(?:`{en_esc}(?:s|es)?`|\\texttt\{{{en_esc}(?:s|es)?\}})",
            re.IGNORECASE,
        )
        compiled.append({
            "en": en,
            "banned_tr": banned_sorted,
            "allow_first_parenthetical": bool(r.get("allow_first_parenthetical", True)),
            "tr_re": tr_re,
            "en_before_paren_re": en_before_paren_re,
            "en_after_paren_re": en_after_paren_re,
            "code_font_re": code_font_re,
        })
    return compiled


def scan_files(
    workspace: Path,
    rules_path: Path,
    state_path: Path,
    queue_path: Path,
    prompt_items_path: Path,
    course_filter: str = "",
    explicit_files: Sequence[str] = (),
    only_unaudited: bool = False,
    max_files: int = 0,
    mark_clean: bool = False,
) -> Dict[str, Any]:
    rules_data = _read_json(rules_path, {"version": 1, "global_rules": [], "course_rules": {}, "ignore_phrases": []})
    skip_paren_words = _SKIP_EN_PAREN_WORDS | {
        str(w).strip().lower() for w in (rules_data.get("skip_paren_words") or []) if str(w).strip()
    }
    registry = _read_json(state_path, {"updated_at": None, "files": {}})
    if not isinstance(registry.get("files"), dict):
        registry["files"] = {}

    courses = _discover_courses(workspace, course_filter)
    discovered = _discover_files(workspace, courses, explicit_files)

    # Case-insensitive lookup for registry keys
    ci_reg = {k.lower(): k for k in registry["files"].keys()}

    target_files: List[Tuple[str, Path, str, str]] = []
    skipped_audited = 0
    for course, fp in discovered:
        rel = _norm_rel(workspace, fp)
        cur_hash = _sha256(fp)
        existing_key = ci_reg.get(rel.lower())
        if only_unaudited and existing_key:
            entry = registry["files"][existing_key]
            if (
                entry.get("status") == "audited"
                and entry.get("file_hash")
                and entry.get("file_hash") == cur_hash
            ):
                skipped_audited += 1
                continue
        target_files.append((course, fp, rel, cur_hash))

    if max_files > 0 and len(target_files) > max_files:
        target_files = target_files[:max_files]

    queue_items: List[Dict[str, Any]] = []
    auto_decisions: List[Dict[str, Any]] = []
    prompt_items: List[Dict[str, Any]] = []
    seen_prompt_dedup: Dict[str, str] = {}  # dedup_key -> representative item_id
    clean_files: List[Tuple[str, str]] = []
    scanned_meta: List[Dict[str, Any]] = []

    def _enqueue_for_llm(q_item: Dict[str, Any]) -> None:
        dedup_key = "|".join([
            str(q_item["course"]).lower(),
            str(q_item["issue_type"]),
            _tr_lower(str(q_item["matched_phrase"]).strip()),
            str(q_item["suggested_en"]).strip().lower(),
        ])
        q_item["dedup_key"] = dedup_key
        if dedup_key not in seen_prompt_dedup:
            seen_prompt_dedup[dedup_key] = q_item["id"]
            prompt_items.append({
                "id": q_item["id"],
                "course": q_item["course"],
                "section": q_item["section"],
                "issue_type": q_item["issue_type"],
                "matched_phrase": q_item["matched_phrase"],
                "suggested_en": q_item["suggested_en"],
                "sentence": q_item["sentence"],
            })
        else:
            q_item["dedup_rep_id"] = seen_prompt_dedup[dedup_key]

    next_id = 1
    for course, fp, rel, cur_hash in target_files:
        is_tex = fp.suffix.lower() == ".tex"
        course_rules, ignores = _load_rules_for_course(rules_data, course)
        compiled_rules = _compile_rule_patterns(course_rules)
        known_tr_lower = set()
        for r in course_rules:
            for b in r.get("banned_tr", []) or []:
                known_tr_lower.add(_tr_lower(str(b).strip()))

        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        file_issue_count = 0
        in_md_fence = False
        in_tex_skip_env = 0
        current_section = "(Genel)"
        in_terms_section = False
        seen_first_paren: Dict[str, int] = {}
        seen_candidates_in_file = set()

        for line_idx, line in enumerate(lines, start=1):
            # Track fenced code blocks / skipped LaTeX environments
            if not is_tex and _MD_FENCE_RE.match(line):
                in_md_fence = not in_md_fence
                continue
            if in_md_fence:
                continue

            if is_tex:
                if _TEX_ENV_SKIP_START.search(line):
                    in_tex_skip_env += 1
                if in_tex_skip_env > 0:
                    if _TEX_ENV_SKIP_END.search(line):
                        in_tex_skip_env = max(0, in_tex_skip_env - 1)
                    continue

            # Track section heading
            if not is_tex:
                hm = _MD_HEADING_RE.match(line)
                if hm:
                    current_section = hm.group(2).strip()
                    in_terms_section = bool(re.search(r"kavramlar\s+ve\s+terimler", current_section, re.IGNORECASE))
            else:
                hm = _TEX_HEADING_RE.search(line)
                if hm:
                    current_section = hm.group(1).strip()
                    in_terms_section = bool(re.search(r"kavramlar\s+ve\s+terimler", current_section, re.IGNORECASE))

            masked = _mask_protected_spans(line, is_tex)

            # 1) Active rule checks
            for cr in compiled_rules:
                en_term = cr["en"]
                en_key = en_term.lower()

                for m in cr["tr_re"].finditer(line):
                    s, e = m.start(), m.end()
                    if _overlaps(s, e, masked):
                        continue
                    prefix = line[:s]
                    suffix = line[e:]
                    matched_text = m.group(0)

                    # Check if this is `English Term (banned_tr...)`
                    after_m = cr["en_after_paren_re"].search(suffix)
                    if cr["en_before_paren_re"].search(prefix):
                        count_so_far = seen_first_paren.get(en_key, 0) + 1
                        seen_first_paren[en_key] = count_so_far
                        if cr["allow_first_parenthetical"] and count_so_far == 1:
                            continue
                        issue_type = "REPEAT_PARENTHETICAL"
                    elif after_m:
                        issue_type = "REVERSE_PARENTHETICAL"
                        e = e + after_m.end()
                        matched_text = line[s:e]
                    else:
                        issue_type = "BARE_TR"

                    item_id = f"T{next_id:04d}"
                    next_id += 1
                    file_issue_count += 1
                    sentence = _extract_sentence(line, s, e)
                    q_obj = {
                        "id": item_id,
                        "file": str(fp),
                        "rel_path": rel,
                        "course": course,
                        "section": current_section,
                        "line": line_idx,
                        "start": s,
                        "end": e,
                        "issue_type": issue_type,
                        "matched_phrase": matched_text,
                        "suggested_en": en_term,
                        "sentence": sentence,
                    }
                    # 0-token deterministic fast-path:
                    # 1) Exact unsuffixed BARE_TR match from active_rules
                    # 2) Active-rule REVERSE_PARENTHETICAL (e.g. "Tek Çözüm (Unique Solution)")
                    banned_low_set = {_tr_lower(b) for b in cr["banned_tr"]}
                    if issue_type == "BARE_TR" and _tr_lower(matched_text.strip()) in banned_low_set:
                        repl = _match_case_style(matched_text.strip(), en_term)
                        q_obj["auto_mode"] = "0-token-exact-rule"
                        queue_items.append(q_obj)
                        auto_decisions.append({
                            "id": item_id,
                            "is_term": True,
                            "canonical_en": en_term,
                            "action": "replace",
                            "replacement": repl,
                            "source": "0-token-mechanical",
                            "rule_reason": "exact_active_rule_match",
                        })
                    elif issue_type == "REVERSE_PARENTHETICAL":
                        paren_en = _extract_paren_en(matched_text) or en_term
                        q_obj["auto_mode"] = "0-token-reverse-rule"
                        queue_items.append(q_obj)
                        auto_decisions.append({
                            "id": item_id,
                            "is_term": True,
                            "canonical_en": en_term,
                            "action": "replace",
                            "replacement": paren_en,
                            "source": "0-token-mechanical",
                            "rule_reason": "active_rule_reverse_parenthetical",
                        })
                    else:
                        queue_items.append(q_obj)
                        _enqueue_for_llm(q_obj)

                # Code font misuse (`forward elimination` or \texttt{forward elimination}) -> 0-token deterministic
                for cm in cr["code_font_re"].finditer(line):
                    cs, ce = cm.start(), cm.end()
                    if _overlaps(cs, ce, masked):
                        continue
                    item_id = f"T{next_id:04d}"
                    next_id += 1
                    file_issue_count += 1
                    sentence = _extract_sentence(line, cs, ce)
                    plain_en = _strip_code_font(cm.group(0))
                    q_obj = {
                        "id": item_id,
                        "file": str(fp),
                        "rel_path": rel,
                        "course": course,
                        "section": current_section,
                        "line": line_idx,
                        "start": cs,
                        "end": ce,
                        "issue_type": "CODE_FONT",
                        "matched_phrase": cm.group(0),
                        "suggested_en": en_term,
                        "sentence": sentence,
                        "auto_mode": "0-token-code-font",
                    }
                    queue_items.append(q_obj)
                    auto_decisions.append({
                        "id": item_id,
                        "is_term": True,
                        "canonical_en": en_term,
                        "action": "replace",
                        "replacement": plain_en,
                        "source": "0-token-mechanical",
                        "rule_reason": "strip_code_font",
                    })

            # 2) Generic reverse-parenthetical detector anywhere in the document:
            # Catches "Tek Çözüm (Unique Solution)" or "Gereksiz Denklem (Redundancy)"
            # even when not yet present in terminology-rules.json!
            existing_line_spans = [
                (q["start"], q["end"])
                for q in queue_items
                if q["file"] == str(fp) and q["line"] == line_idx
            ]
            for rm in _GENERIC_REVERSE_PAREN_RE.finditer(line):
                rs, re_ = rm.start(), rm.end()
                if _overlaps(rs, re_, masked) or _overlaps(rs, re_, existing_line_spans):
                    continue
                left_tr = rm.group(1).strip()
                right_en = rm.group(2).strip()
                # Right side must be pure ASCII English (no Turkish chars) and not a trivial tag/acronym
                if _HAS_TR_SPECIFIC_RE.search(right_en):
                    continue
                if right_en.lower() in skip_paren_words or len(right_en) < 4:
                    continue
                if left_tr.lower() == right_en.lower():
                    continue
                # Left side should look Turkish (either has Turkish chars, or is a bold/numbered heading phrase,
                # and not purely an English abbreviation like "LU (Lower Upper)")
                left_words = [w for w in re.split(r"\s+", left_tr) if w]
                if len(left_words) == 1 and left_tr.isupper() and len(left_tr) <= 4:
                    continue
                if _tr_lower(left_tr) in ignores:
                    continue
                # Avoid catching pure English phrases on the left unless right side is clearly a multi-word EN term
                # and left side has Turkish characters or common Turkish endings/words
                has_tr_hint = bool(_HAS_TR_SPECIFIC_RE.search(left_tr)) or bool(
                    re.search(r"\b(?:tek|çok|yok|boş|tam|kısmi|sonlu|sonsuz|temel|genel|yerel|kapalı|açık|doğru|yanlış|gereksiz|tutarsız|tutarlı|tekil|baskın|basamak|satır|sütun|denklem|sistem|matris|vektör|yöntem|kural|form|alan|bölge|hata|oran|sayı|nokta|adım|çözüm|kök|türev|eğri|sınır|koşul|değişken|katsayı|fonksiyon|model|döngü|çevrim)\b", _tr_lower(left_tr))
                )
                if not has_tr_hint:
                    continue

                item_id = f"T{next_id:04d}"
                next_id += 1
                file_issue_count += 1
                existing_line_spans.append((rs, re_))
                sentence = _extract_sentence(line, rs, re_)
                q_obj = {
                    "id": item_id,
                    "file": str(fp),
                    "rel_path": rel,
                    "course": course,
                    "section": current_section,
                    "line": line_idx,
                    "start": rs,
                    "end": re_,
                    "issue_type": "REVERSE_PARENTHETICAL",
                    "matched_phrase": rm.group(0).strip(),
                    "suggested_en": right_en,
                    "sentence": sentence,
                }
                queue_items.append(q_obj)
                _enqueue_for_llm(q_obj)

            # 3) New candidate discovery inside "Kavramlar ve Terimler" bullet headers only
            if in_terms_section:
                bm = _CANDIDATE_BULLET_RE.search(line)
                if bm:
                    cand_en = bm.group(1).strip()
                    cand_tr = bm.group(2).strip()
                    cand_tr_low = _tr_lower(cand_tr)
                    words = [w for w in re.split(r"\s+", cand_tr) if w]
                    if (
                        1 <= len(words) <= 4
                        and not _DISQUALIFY_CANDIDATE_RE.search(cand_tr)
                        and cand_tr_low not in ignores
                        and cand_tr_low not in known_tr_lower
                        and not (len(words) == 1 and cand_tr_low in _TR_STOPWORDS)
                        and cand_tr_low not in seen_candidates_in_file
                        and cand_en.lower() != cand_tr.lower()
                    ):
                        seen_candidates_in_file.add(cand_tr_low)
                        item_id = f"T{next_id:04d}"
                        next_id += 1
                        sentence = _extract_sentence(line, bm.start(), bm.end())
                        q_obj = {
                            "id": item_id,
                            "file": str(fp),
                            "rel_path": rel,
                            "course": course,
                            "section": current_section,
                            "line": line_idx,
                            "start": bm.start(2),
                            "end": bm.end(2),
                            "issue_type": "NEW_CANDIDATE",
                            "matched_phrase": cand_tr,
                            "suggested_en": cand_en,
                            "sentence": sentence,
                        }
                        queue_items.append(q_obj)
                        _enqueue_for_llm(q_obj)

        scanned_meta.append({
            "rel_path": rel,
            "file": str(fp),
            "course": course,
            "file_hash": cur_hash,
            "issue_count": file_issue_count,
        })
        if file_issue_count == 0:
            clean_files.append((rel, cur_hash))

    now_iso = _now_iso()
    if mark_clean and clean_files:
        for rel, hval in clean_files:
            existing_key = ci_reg.get(rel.lower())
            if existing_key and existing_key != rel:
                registry["files"].pop(existing_key, None)
            registry["files"][rel] = {
                "status": "audited",
                "last_audited_at": now_iso,
                "file_hash": hval,
                "model": "0-token-scan",
                "fixed_count": 0,
            }
        registry["updated_at"] = now_iso
        _write_json_atomic(state_path, registry)

    queue_payload = {
        "generated_at": now_iso,
        "workspace": str(workspace),
        "scanned_files_count": len(scanned_meta),
        "skipped_audited_count": skipped_audited,
        "total_items": len(queue_items),
        "auto_items_count": len(auto_decisions),
        "llm_items_count": len(prompt_items),
        "scanned_files": scanned_meta,
        "auto_decisions": auto_decisions,
        "items": queue_items,
    }
    _write_json_atomic(queue_path, queue_payload)
    _write_json_atomic(prompt_items_path, prompt_items)

    return {
        "ok": True,
        "scanned_files": len(scanned_meta),
        "skipped_audited": skipped_audited,
        "clean_files": len(clean_files),
        "total_items": len(queue_items),
        "auto_items": len(auto_decisions),
        "llm_items": len(prompt_items),
        "violation_items": sum(1 for x in queue_items if x["issue_type"] != "NEW_CANDIDATE"),
        "candidate_items": sum(1 for x in queue_items if x["issue_type"] == "NEW_CANDIDATE"),
        "queue_path": str(queue_path),
        "prompt_items_path": str(prompt_items_path),
    }


def _parse_decisions_json(path: Path) -> List[Dict[str, Any]]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if not raw:
        return []
    # Strip optional ```json ... ``` wrapper
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw, re.IGNORECASE)
    if fence:
        raw = fence.group(1).strip()
    # Extract array if surrounded by prose
    if not raw.startswith("["):
        lb = raw.find("[")
        rb = raw.rfind("]")
        if lb != -1 and rb != -1 and rb > lb:
            raw = raw[lb : rb + 1]
    data = json.loads(raw)
    if isinstance(data, dict) and isinstance(data.get("decisions"), list):
        return data["decisions"]
    if isinstance(data, list):
        return data
    return []


def apply_decisions(
    rules_path: Path,
    state_path: Path,
    queue_path: Path,
    decisions_path: Path,
    report_path: Optional[Path] = None,
    model_name: str = "gemini-4-hydrogen-low",
) -> Dict[str, Any]:
    queue_data = _read_json(queue_path, {})
    items_by_id = {str(it["id"]): it for it in (queue_data.get("items") or [])}
    rules_data = _read_json(rules_path, {"version": 1, "global_rules": [], "course_rules": {}, "ignore_phrases": []})
    registry = _read_json(state_path, {"updated_at": None, "files": {}})
    if not isinstance(registry.get("files"), dict):
        registry["files"] = {}

    decisions_raw = _parse_decisions_json(decisions_path) if (decisions_path and decisions_path.is_file()) else []
    auto_decs = list(queue_data.get("auto_decisions") or [])

    # Expand deduplicated LLM representative decisions to all items sharing dedup_rep_id
    llm_by_id = {str(d.get("id", "")).strip(): d for d in decisions_raw if str(d.get("id", "")).strip()}
    expanded_llm: List[Dict[str, Any]] = []
    for d in decisions_raw:
        dd = dict(d)
        dd.setdefault("source", model_name)
        expanded_llm.append(dd)
    for it in (queue_data.get("items") or []):
        rep_id = str(it.get("dedup_rep_id") or "").strip()
        if rep_id and rep_id in llm_by_id and str(it["id"]) not in llm_by_id:
            cloned = dict(llm_by_id[rep_id])
            cloned["id"] = str(it["id"])
            cloned["source"] = f"{model_name} (dedup:{rep_id})"
            expanded_llm.append(cloned)

    decisions = auto_decs + expanded_llm
    mechanical_audit_entries: List[Dict[str, Any]] = []

    added_rules: List[str] = []
    added_ignores: List[str] = []
    edits_by_file: Dict[str, List[Tuple[int, int, int, str, str, str]]] = {}
    report_rows: List[Dict[str, Any]] = []

    course_rules_map = rules_data.setdefault("course_rules", {})
    ignore_list = rules_data.setdefault("ignore_phrases", [])
    ignore_lower = {_tr_lower(str(x).strip()) for x in ignore_list}

    for dec in decisions:
        item_id = str(dec.get("id", "")).strip()
        if item_id not in items_by_id:
            continue
        item = items_by_id[item_id]
        is_term = bool(dec.get("is_term", False))
        action = str(dec.get("action", "ignore")).strip().lower()
        canonical_en = str(dec.get("canonical_en") or item.get("suggested_en") or "").strip()
        replacement = str(dec.get("replacement") or "").strip()
        matched_phrase = str(item.get("matched_phrase") or "").strip()
        course = str(item.get("course") or "Genel")
        issue_type = str(item.get("issue_type") or "")

        # 1) Update dictionary rules or ignore list
        if is_term and canonical_en and matched_phrase and issue_type != "CODE_FONT":
            base_tr = matched_phrase.strip()
            if issue_type == "REVERSE_PARENTHETICAL" and "(" in base_tr:
                base_tr = base_tr.split("(", 1)[0].strip()
            base_low = _tr_lower(base_tr)
            base_words = [w for w in re.split(r"\s+", base_low) if w]
            # Guard: never add pure English phrases, self-matches, or single everyday Turkish stopwords
            if (
                not base_tr
                or base_low == canonical_en.lower()
                or (len(base_words) == 1 and base_low in _TR_STOPWORDS)
                or (not _HAS_TR_SPECIFIC_RE.search(base_tr) and re.fullmatch(r"[A-Za-z0-9\s\-/']+", base_tr))
            ):
                base_tr = ""
            if base_tr:
                # Only add base Turkish phrase if not already present
                c_list = course_rules_map.setdefault(course, [])
                existing_entry = None
                for r in c_list:
                    if str(r.get("en", "")).strip().lower() == canonical_en.lower():
                        existing_entry = r
                        break
                if existing_entry is None:
                    c_list.append({
                        "en": canonical_en,
                        "banned_tr": [base_tr],
                        "allow_first_parenthetical": True,
                    })
                    added_rules.append(f"{course}: {base_tr} -> {canonical_en}")
                else:
                    existing_tr_low = {_tr_lower(str(x)) for x in existing_entry.get("banned_tr", [])}
                    if base_low not in existing_tr_low:
                        existing_entry.setdefault("banned_tr", []).append(base_tr)
                        added_rules.append(f"{course}: +{base_tr} -> {canonical_en}")
        elif (not is_term) and action == "ignore" and matched_phrase:
            ign_key = matched_phrase.strip()
            if issue_type == "REVERSE_PARENTHETICAL" and "(" in ign_key:
                ign_key = ign_key.split("(", 1)[0].strip()
            low = _tr_lower(ign_key)
            if ign_key and low not in ignore_lower and issue_type in ("NEW_CANDIDATE", "REVERSE_PARENTHETICAL"):
                ignore_list.append(ign_key)
                ignore_lower.add(low)
                added_ignores.append(ign_key)

        # 2) Queue surgical text replacement (never replace NEW_CANDIDATE first-pass definition)
        if action == "replace" and replacement and issue_type != "NEW_CANDIDATE":
            fpath = str(item["file"])
            edits_by_file.setdefault(fpath, []).append((
                int(item["line"]),
                int(item["start"]),
                int(item["end"]),
                matched_phrase,
                replacement,
                item_id,
            ))

        report_rows.append({
            "id": item_id,
            "rel_path": item["rel_path"],
            "line": item["line"],
            "issue_type": issue_type,
            "matched": matched_phrase,
            "is_term": is_term,
            "action": action,
            "replacement": replacement if action == "replace" else "",
            "canonical_en": canonical_en,
            "source": str(dec.get("source") or model_name),
        })
        if str(dec.get("source") or "") == "0-token-mechanical" and action == "replace" and replacement:
            mechanical_audit_entries.append({
                "timestamp": _now_iso(),
                "id": item_id,
                "course": course,
                "rel_path": item["rel_path"],
                "line": item["line"],
                "issue_type": issue_type,
                "rule_reason": str(dec.get("rule_reason") or ""),
                "old_phrase": matched_phrase,
                "new_phrase": replacement,
                "canonical_en": canonical_en,
                "sentence_before": item.get("sentence", ""),
                "verified_by_llm": False,
            })

    # Apply file edits safely (right-to-left per line so column spans stay valid)
    modified_files: List[str] = []
    modified_tex_files: List[str] = []
    total_replacements = 0
    per_file_fix_count: Dict[str, int] = {}

    for fpath_str, file_edits in edits_by_file.items():
        fp = Path(fpath_str)
        if not fp.is_file():
            continue
        raw_text = fp.read_text(encoding="utf-8", errors="replace")
        had_trailing_nl = raw_text.endswith("\n")
        lines = raw_text.splitlines()

        # Group by line number, sort spans descending
        by_line: Dict[int, List[Tuple[int, int, str, str, str]]] = {}
        for ln, st, en, expected, repl, iid in file_edits:
            by_line.setdefault(ln, []).append((st, en, expected, repl, iid))

        file_changed = 0
        suspect_ids = set()
        rollback_count = 0
        double_paren_re = re.compile(r"([A-Za-z][A-Za-z\s\-]{2,35})\s*\(\s*\1\s*\)", re.IGNORECASE)
        suspect_suffix_re = re.compile(r"[A-Za-z]+'(?:[a-zçğıöşü]+)'[a-zçğıöşü]+")

        for ln, spans in by_line.items():
            if ln < 1 or ln > len(lines):
                continue
            orig_line = lines[ln - 1]
            line_text = orig_line
            spans.sort(key=lambda x: x[0], reverse=True)
            line_edits_applied = 0
            line_iids: List[str] = []
            for st, en, expected, repl, iid in spans:
                if 0 <= st < en <= len(line_text) and line_text[st:en] == expected:
                    line_text = line_text[:st] + repl + line_text[en:]
                    line_edits_applied += 1
                    line_iids.append(iid)
            if line_edits_applied > 0:
                # Layer 1 Guard A: Auto-collapse accidental duplicate EN parens like "Norm (Norm)" -> "Norm"
                line_text = double_paren_re.sub(r"\1", line_text)
                # Layer 1 Guard B: Rollback line if brace or $ math parity broke
                orig_brace_bal = orig_line.count("{") - orig_line.count("}")
                new_brace_bal = line_text.count("{") - line_text.count("}")
                orig_dollar_par = (orig_line.count("$") - orig_line.count(r"\$")) % 2
                new_dollar_par = (line_text.count("$") - line_text.count(r"\$")) % 2
                if (orig_brace_bal != new_brace_bal) or (orig_dollar_par != new_dollar_par):
                    lines[ln - 1] = orig_line
                    rollback_count += line_edits_applied
                    continue
                # Layer 1 Guard C: Flag suspicious apostrophe/suffix patterns for Layer 2 verification
                if suspect_suffix_re.search(line_text):
                    for iid in line_iids:
                        suspect_ids.add(iid)
                lines[ln - 1] = line_text
                file_changed += line_edits_applied

        if suspect_ids:
            for me in mechanical_audit_entries:
                if me.get("id") in suspect_ids:
                    me["suspect"] = True

        if file_changed > 0:
            new_text = "\n".join(lines) + ("\n" if had_trailing_nl else "")
            tmp = fp.with_suffix(fp.suffix + ".term.tmp")
            tmp.write_text(new_text, encoding="utf-8")
            os.replace(str(tmp), str(fp))
            modified_files.append(str(fp))
            per_file_fix_count[str(fp).lower()] = file_changed
            total_replacements += file_changed
            if fp.suffix.lower() == ".tex":
                modified_tex_files.append(str(fp))

    now_iso = _now_iso()
    if added_rules or added_ignores:
        rules_data["updated_at"] = now_iso
        _write_json_atomic(rules_path, rules_data)

    # Update terminology-registry.json with latest SHA-256 hashes
    ci_reg = {k.lower(): k for k in registry["files"].keys()}
    for meta in queue_data.get("scanned_files", []) or []:
        rel = str(meta["rel_path"])
        fp = Path(meta["file"])
        if not fp.is_file():
            continue
        existing_key = ci_reg.get(rel.lower())
        if existing_key and existing_key != rel:
            registry["files"].pop(existing_key, None)
        registry["files"][rel] = {
            "status": "audited",
            "last_audited_at": now_iso,
            "file_hash": _sha256(fp),
            "model": model_name,
            "fixed_count": per_file_fix_count.get(str(fp).lower(), 0),
        }
    registry["updated_at"] = now_iso
    _write_json_atomic(state_path, registry)

    # Persist cumulative 0-token mechanical audit trail for optional night verification
    mech_log_path = state_path.parent / "terminoloji-mekanik-kayit.json"
    if mechanical_audit_entries:
        existing_mech = _read_json(mech_log_path, {"updated_at": None, "entries": []})
        if not isinstance(existing_mech.get("entries"), list):
            existing_mech["entries"] = []
        existing_mech["entries"].extend(mechanical_audit_entries)
        # Keep latest 2000 entries to prevent unbounded growth
        if len(existing_mech["entries"]) > 2000:
            existing_mech["entries"] = existing_mech["entries"][-2000:]
        existing_mech["updated_at"] = now_iso
        _write_json_atomic(mech_log_path, existing_mech)

    if report_path is not None:
        mech_cnt = len(mechanical_audit_entries)
        llm_cnt = sum(1 for r in report_rows if r.get("source") != "0-token-mechanical")
        rep_lines = [
            f"# Terminoloji Denetim Raporu ({now_iso[:10]})",
            "",
            f"- **Model:** `{model_name}` + `0-token-mechanical`",
            f"- **Taranan Dosya:** {queue_data.get('scanned_files_count', 0)}",
            f"- **Uygulanan Toplam Düzeltme:** {total_replacements} ({len(modified_files)} dosya)",
            f"- **0-Token Mekanik Düzeltme (Kayıtlı):** {mech_cnt} *(kayıt: `terminoloji-mekanik-kayit.json`)*",
            f"- **LLM Karar Sayısı (Tekilleştirilmiş + Yayılan):** {llm_cnt}",
            f"- **Sözlüğe Eklenen Yeni Kural:** {len(added_rules)}",
            f"- **Yok Sayılanlara Eklenen:** {len(added_ignores)}",
            "",
        ]
        if added_rules:
            rep_lines.append("## Sözlüğe Eklenen Yeni Terim Kuralları")
            for ar in added_rules:
                rep_lines.append(f"- {ar}")
            rep_lines.append("")
        if report_rows:
            rep_lines.append("## Karar Detayları")
            rep_lines.append("| ID | Kaynak | Dosya | Satır | Tür | Eşleşen | Karar | Uygulanan |")
            rep_lines.append("| :--- | :--- | :--- | :---: | :--- | :--- | :--- | :--- |")
            for rr in report_rows:
                rep_lines.append(
                    f"| {rr['id']} | `{rr['source']}` | `{rr['rel_path']}` | {rr['line']} | `{rr['issue_type']}` "
                    f"| `{rr['matched']}` | `{rr['action']}` | `{rr['replacement'] or '-'}` |"
                )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text("\n".join(rep_lines) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "total_decisions": len(decisions),
        "mechanical_count": len(mechanical_audit_entries),
        "llm_decision_count": len(expanded_llm),
        "total_replacements": total_replacements,
        "modified_files": modified_files,
        "modified_tex_files": modified_tex_files,
        "added_rules_count": len(added_rules),
        "added_ignores_count": len(added_ignores),
        "mechanical_log_path": str(mech_log_path),
        "report_path": str(report_path) if report_path else "",
    }


def get_status(workspace: Path, rules_path: Path, state_path: Path) -> Dict[str, Any]:
    rules_data = _read_json(rules_path, {"global_rules": [], "course_rules": {}, "ignore_phrases": []})
    registry = _read_json(state_path, {"updated_at": None, "files": {}})
    reg_files = registry.get("files", {}) if isinstance(registry.get("files"), dict) else {}
    ci_reg = {k.lower(): k for k in reg_files.keys()}

    courses = _discover_courses(workspace)
    discovered = _discover_files(workspace, courses)
    counts = {"total": 0, "audited": 0, "pending": 0, "modified": 0}
    for _course, fp in discovered:
        rel = _norm_rel(workspace, fp)
        counts["total"] += 1
        ek = ci_reg.get(rel.lower())
        if not ek:
            counts["pending"] += 1
            continue
        entry = reg_files[ek]
        cur_hash = _sha256(fp)
        if entry.get("status") == "audited" and entry.get("file_hash") == cur_hash:
            counts["audited"] += 1
        elif entry.get("status") == "audited":
            counts["modified"] += 1
        else:
            counts["pending"] += 1

    global_count = len(rules_data.get("global_rules", []) or [])
    course_count = sum(len(v or []) for v in (rules_data.get("course_rules", {}) or {}).values())
    ignore_count = len(rules_data.get("ignore_phrases", []) or [])

    return {
        "ok": True,
        "updatedAt": registry.get("updated_at"),
        "rulesUpdatedAt": rules_data.get("updated_at"),
        "activeRulesCount": global_count + course_count,
        "globalRulesCount": global_count,
        "courseRulesCount": course_count,
        "ignoreCount": ignore_count,
        "files": counts,
    }


def build_mechanical_verify_plan(
    rules_path: Path,
    state_path: Path,
    out_plan_path: Path,
    max_items: int = 60,
) -> Dict[str, Any]:
    """Layer 2 & 3: Select 1 representative per untrusted rule + any suspect rows for single-batch LLM verification."""
    rules_data = _read_json(rules_path, {"global_rules": [], "course_rules": {}, "ignore_phrases": []})
    mech_log_path = state_path.parent / "terminoloji-mekanik-kayit.json"
    mech_data = _read_json(mech_log_path, {"updated_at": None, "entries": []})
    entries = mech_data.get("entries") if isinstance(mech_data, dict) else []
    if not isinstance(entries, list):
        entries = []

    # Build lookup of trusted rules: (course_or_global, en_lower) -> bool
    trusted_en: Dict[str, set] = {"__global__": set()}
    for r in rules_data.get("global_rules", []) or []:
        if r.get("trusted"):
            trusted_en["__global__"].add(str(r.get("en", "")).strip().lower())
    for c_name, r_list in (rules_data.get("course_rules", {}) or {}).items():
        tset = trusted_en.setdefault(c_name, set())
        for r in r_list or []:
            if r.get("trusted"):
                tset.add(str(r.get("en", "")).strip().lower())

    auto_verified = 0
    verify_items: List[Dict[str, Any]] = []
    seen_rule_keys = set()
    vid = 1

    for idx, entry in enumerate(entries):
        if entry.get("verified_by_llm"):
            continue
        course = str(entry.get("course") or "")
        en_low = str(entry.get("canonical_en") or "").strip().lower()
        is_suspect = bool(entry.get("suspect", False))
        is_trusted = (en_low in trusted_en["__global__"]) or (en_low in trusted_en.get(course, set()))

        if is_trusted and not is_suspect:
            entry["verified_by_llm"] = True
            auto_verified += 1
            continue

        r_key = f"{course.lower()}|{_tr_lower(str(entry.get('old_phrase', '')))}|{en_low}"
        if (not is_suspect) and (r_key in seen_rule_keys):
            continue
        seen_rule_keys.add(r_key)
        if len(verify_items) >= max_items:
            continue

        verify_items.append({
            "vid": f"V{vid:03d}",
            "entry_index": idx,
            "course": course,
            "rel_path": entry.get("rel_path", ""),
            "line": entry.get("line", 0),
            "rule_key": r_key,
            "old_phrase": entry.get("old_phrase", ""),
            "new_phrase": entry.get("new_phrase", ""),
            "canonical_en": entry.get("canonical_en", ""),
            "suspect": is_suspect,
            "sentence_before": entry.get("sentence_before", ""),
        })
        vid += 1

    if auto_verified > 0:
        mech_data["updated_at"] = _now_iso()
        _write_json_atomic(mech_log_path, mech_data)

    # Compact payload for Hydrogen Low (no full file paths)
    prompt_payload = [
        {
            "vid": v["vid"],
            "course": v["course"],
            "old_phrase": v["old_phrase"],
            "new_phrase": v["new_phrase"],
            "canonical_en": v["canonical_en"],
            "suspect": v["suspect"],
            "sentence_before": v["sentence_before"],
        }
        for v in verify_items
    ]
    _write_json_atomic(out_plan_path, {"items": verify_items, "prompt_items": prompt_payload})
    return {
        "ok": True,
        "auto_verified_trusted": auto_verified,
        "verify_items_count": len(verify_items),
        "plan_path": str(out_plan_path),
    }


def apply_mechanical_verification(
    workspace: Path,
    rules_path: Path,
    state_path: Path,
    plan_path: Path,
    decisions_path: Path,
) -> Dict[str, Any]:
    """Apply single-batch Hydrogen Low verification decisions: approve (mark trusted), fix_row, or revert_rule."""
    plan_data = _read_json(plan_path, {})
    plan_by_vid = {str(x["vid"]): x for x in (plan_data.get("items") or [])}
    decisions = _parse_decisions_json(decisions_path) if decisions_path.is_file() else []

    rules_data = _read_json(rules_path, {"global_rules": [], "course_rules": {}, "ignore_phrases": []})
    mech_log_path = state_path.parent / "terminoloji-mekanik-kayit.json"
    mech_data = _read_json(mech_log_path, {"updated_at": None, "entries": []})
    entries = mech_data.get("entries") if isinstance(mech_data, dict) else []

    approved_rules = 0
    reverted_rules = 0
    reverted_edits = 0
    fixed_rows = 0
    modified_tex_files: List[str] = []

    def _set_rule_trusted(course: str, en_name: str) -> None:
        en_l = en_name.strip().lower()
        for r in rules_data.get("global_rules", []) or []:
            if str(r.get("en", "")).strip().lower() == en_l:
                r["trusted"] = True
        for r in (rules_data.get("course_rules", {}) or {}).get(course, []) or []:
            if str(r.get("en", "")).strip().lower() == en_l:
                r["trusted"] = True

    def _remove_bad_rule(course: str, old_tr: str, en_name: str) -> None:
        old_l = _tr_lower(old_tr.strip())
        en_l = en_name.strip().lower()
        for bucket in (rules_data.get("global_rules", []), (rules_data.get("course_rules", {}) or {}).get(course, [])):
            for r in list(bucket):
                if str(r.get("en", "")).strip().lower() == en_l:
                    r["banned_tr"] = [b for b in (r.get("banned_tr") or []) if _tr_lower(str(b).strip()) != old_l]
                    if not r["banned_tr"]:
                        bucket.remove(r)
        ign = rules_data.setdefault("ignore_phrases", [])
        if old_l and old_l not in {_tr_lower(str(x)) for x in ign}:
            ign.append(old_tr.strip())

    for dec in decisions:
        vid = str(dec.get("vid", "")).strip()
        if vid not in plan_by_vid:
            continue
        item = plan_by_vid[vid]
        verdict = str(dec.get("verdict", "approve")).strip().lower()
        course = str(item.get("course") or "")
        old_p = str(item.get("old_phrase") or "")
        new_p = str(item.get("new_phrase") or "")
        en_name = str(item.get("canonical_en") or "")
        r_key = str(item.get("rule_key") or "")

        if verdict == "approve":
            _set_rule_trusted(course, en_name)
            approved_rules += 1
            for e in entries:
                ek = f"{str(e.get('course','')).lower()}|{_tr_lower(str(e.get('old_phrase','')))}|{str(e.get('canonical_en','')).strip().lower()}"
                if ek == r_key:
                    e["verified_by_llm"] = True
        elif verdict == "fix_row":
            fixed_text = str(dec.get("replacement") or "").strip()
            rel = str(item.get("rel_path") or "")
            ln = int(item.get("line") or 0)
            fp = workspace / rel
            if fixed_text and fp.is_file() and ln > 0:
                lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                if 1 <= ln <= len(lines) and new_p in lines[ln - 1]:
                    lines[ln - 1] = lines[ln - 1].replace(new_p, fixed_text, 1)
                    fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    fixed_rows += 1
                    if fp.suffix.lower() == ".tex" and str(fp) not in modified_tex_files:
                        modified_tex_files.append(str(fp))
            idx = int(item.get("entry_index", -1))
            if 0 <= idx < len(entries):
                entries[idx]["verified_by_llm"] = True
        elif verdict == "revert_rule":
            _remove_bad_rule(course, old_p, en_name)
            reverted_rules += 1
            for e in entries:
                ek = f"{str(e.get('course','')).lower()}|{_tr_lower(str(e.get('old_phrase','')))}|{str(e.get('canonical_en','')).strip().lower()}"
                if ek == r_key and not e.get("reverted"):
                    rel = str(e.get("rel_path") or "")
                    ln = int(e.get("line") or 0)
                    fp = workspace / rel
                    if fp.is_file() and ln > 0:
                        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                        if 1 <= ln <= len(lines) and str(e.get("new_phrase", "")) in lines[ln - 1]:
                            lines[ln - 1] = lines[ln - 1].replace(str(e.get("new_phrase", "")), str(e.get("old_phrase", "")), 1)
                            fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                            reverted_edits += 1
                            if fp.suffix.lower() == ".tex" and str(fp) not in modified_tex_files:
                                modified_tex_files.append(str(fp))
                    e["reverted"] = True
                    e["verified_by_llm"] = True

    now_iso = _now_iso()
    rules_data["updated_at"] = now_iso
    _write_json_atomic(rules_path, rules_data)
    mech_data["updated_at"] = now_iso
    _write_json_atomic(mech_log_path, mech_data)

    return {
        "ok": True,
        "approved_rules": approved_rules,
        "reverted_rules": reverted_rules,
        "reverted_edits": reverted_edits,
        "fixed_rows": fixed_rows,
        "modified_tex_files": modified_tex_files,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="AKE Zero-Token Terminology Verifier")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Scan files and build terminology queue")
    p_scan.add_argument("--workspace", required=True)
    p_scan.add_argument("--rules", required=True)
    p_scan.add_argument("--state", required=True)
    p_scan.add_argument("--queue", required=True)
    p_scan.add_argument("--prompt-items", required=True)
    p_scan.add_argument("--course", default="")
    p_scan.add_argument("--files", nargs="*", default=[])
    p_scan.add_argument("--only-unaudited", action="store_true")
    p_scan.add_argument("--max-files", type=int, default=0)
    p_scan.add_argument("--mark-clean", action="store_true")

    p_apply = sub.add_parser("apply", help="Apply Hydrogen Low JSON decisions")
    p_apply.add_argument("--rules", required=True)
    p_apply.add_argument("--state", required=True)
    p_apply.add_argument("--queue", required=True)
    p_apply.add_argument("--decisions", required=True)
    p_apply.add_argument("--report", default="")
    p_apply.add_argument("--model", default="gemini-4-hydrogen-low")

    p_stat = sub.add_parser("status", help="Show terminology audit registry & rule summary")
    p_stat.add_argument("--workspace", required=True)
    p_stat.add_argument("--rules", required=True)
    p_stat.add_argument("--state", required=True)

    p_vp = sub.add_parser("verify-plan", help="Build compact single-batch verification plan for untrusted mechanical rules")
    p_vp.add_argument("--rules", required=True)
    p_vp.add_argument("--state", required=True)
    p_vp.add_argument("--out", required=True)
    p_vp.add_argument("--max-items", type=int, default=60)

    p_va = sub.add_parser("verify-apply", help="Apply mechanical verification verdicts (approve/fix_row/revert_rule)")
    p_va.add_argument("--workspace", required=True)
    p_va.add_argument("--rules", required=True)
    p_va.add_argument("--state", required=True)
    p_va.add_argument("--plan", required=True)
    p_va.add_argument("--decisions", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "scan":
        res = scan_files(
            workspace=Path(args.workspace),
            rules_path=Path(args.rules),
            state_path=Path(args.state),
            queue_path=Path(args.queue),
            prompt_items_path=Path(args.prompt_items),
            course_filter=args.course,
            explicit_files=args.files,
            only_unaudited=args.only_unaudited,
            max_files=args.max_files,
            mark_clean=args.mark_clean,
        )
    elif args.cmd == "apply":
        res = apply_decisions(
            rules_path=Path(args.rules),
            state_path=Path(args.state),
            queue_path=Path(args.queue),
            decisions_path=Path(args.decisions),
            report_path=Path(args.report) if args.report else None,
            model_name=args.model,
        )
    elif args.cmd == "verify-plan":
        res = build_mechanical_verify_plan(
            rules_path=Path(args.rules),
            state_path=Path(args.state),
            out_plan_path=Path(args.out),
            max_items=args.max_items,
        )
    elif args.cmd == "verify-apply":
        res = apply_mechanical_verification(
            workspace=Path(args.workspace),
            rules_path=Path(args.rules),
            state_path=Path(args.state),
            plan_path=Path(args.plan),
            decisions_path=Path(args.decisions),
        )
    else:
        res = get_status(
            workspace=Path(args.workspace),
            rules_path=Path(args.rules),
            state_path=Path(args.state),
        )

    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
