#!/usr/bin/env python3
"""Exam Study Pack Planner and Combiner (scan & build).

Scans `.tex` sources under `<course>/03_LaTeX_Kaynaklari/TeX/` using a balanced-brace
parser, produces a selective Markdown plan (`scan`), and slices checked `[x]` sections
byte-for-byte into a unified `report`-class LaTeX study pack compiled 2x with `pdflatex` (`build`).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


AUTO_MARKER = "% [OTOMATIK_SINAV_PAKETI]"
DEFAULT_PDFLATEX_FALLBACK = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Programs"
    / "MiKTeX"
    / "miktex"
    / "bin"
    / "x64"
    / "pdflatex.exe"
)

BASE_SKIP_PACKAGES = {
    "inputenc",
    "fontenc",
    "babel",
    "lmodern",
    "geometry",
    "amsmath",
    "amssymb",
    "mathtools",
    "booktabs",
    "array",
    "tabularx",
    "colortbl",
    "multicol",
    "float",
    "graphicx",
    "enumitem",
    "xcolor",
    "tcolorbox",
    "tikz",
    "pgfplots",
    "listings",
    "upquote",
    "hyperref",
    "fancyhdr",
    "parskip",
}

SKIP_ENVIRONMENTS = ("lstlisting", "verbatim")


@dataclass
class SubsectionNode:
    index: int
    starred: bool
    title_raw: str
    start: int
    end: int = 0


@dataclass
class SectionNode:
    index: int
    starred: bool
    title_raw: str
    start: int
    end: int = 0
    subsections: List[SubsectionNode] = field(default_factory=list)


@dataclass
class PlanItem:
    kind: str  # "TAM_BELGE", "SECTION", "SUBSECTION"
    sec_index: int
    sub_index: Optional[int]
    checked: bool
    title: str
    uyari: Optional[str] = None


@dataclass
class PlanFileBlock:
    order_num: int
    filename: str
    chapter_title: str
    items: List[PlanItem] = field(default_factory=list)

    @property
    def is_active(self) -> bool:
        return any(item.checked for item in self.items)


@dataclass
class PlanData:
    ders: str
    paket_adi: str
    paket_basligi: str
    tex_cikti: str
    pdf_cikti: str
    file_blocks: List[PlanFileBlock] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Config resolution helpers
# ---------------------------------------------------------------------------


def _load_workspace_root_from_config(config_path: Optional[str]) -> Optional[Path]:
    if not config_path:
        return None
    p = Path(config_path).resolve()
    if not p.is_file():
        return None
    raw_text = p.read_text(encoding="utf-8-sig")
    ws_val = None
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(raw_text) or {}
        if isinstance(data, dict) and data.get("workspace_root"):
            ws_val = str(data["workspace_root"])
    except ImportError:
        m = re.search(r"^\s*workspace_root\s*:\s*['\"]?([^'\"\r\n#]+)", raw_text, re.M)
        if m:
            ws_val = m.group(1).strip()
    if not ws_val:
        return None
    ws_path = Path(os.path.expandvars(ws_val))
    if not ws_path.is_absolute():
        ws_path = (p.parent / ws_path).resolve()
    return ws_path


def _resolve_root_dir(args: argparse.Namespace) -> Path:
    if getattr(args, "kok", None):
        return Path(args.kok).resolve()
    cfg_ws = _load_workspace_root_from_config(getattr(args, "config", None))
    if cfg_ws is not None:
        return cfg_ws
    return Path.cwd().resolve()


# ---------------------------------------------------------------------------
# Balanced-brace LaTeX lexer & parser
# ---------------------------------------------------------------------------


def _skip_comment(text: str, pos: int) -> int:
    """Skip from `%` up to (but not including) the trailing newline or EOF."""
    nl = text.find("\n", pos)
    return len(text) if nl == -1 else nl


def _skip_ws_and_comments(text: str, pos: int) -> int:
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch.isspace():
            pos += 1
        elif ch == "%":
            pos = _skip_comment(text, pos)
        else:
            break
    return pos


def parse_braced_arg(text: str, pos: int) -> Tuple[str, int]:
    """Parse a balanced `{...}` argument starting at or after whitespace at `pos`."""
    n = len(text)
    i = _skip_ws_and_comments(text, pos)
    if i >= n or text[i] != "{":
        raise ValueError(f"Expected '{{' at position {i}")
    depth = 1
    i += 1
    content_start = i
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2 if i + 1 < n else 1
            continue
        if ch == "%":
            i = _skip_comment(text, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[content_start:i], i + 1
        i += 1
    raise ValueError(f"Unbalanced '{{' starting at position {content_start - 1}")


def parse_optional_bracket_arg(text: str, pos: int) -> Tuple[Optional[str], int]:
    """Parse an optional `[...]` argument if present at `pos` (after ws/comments)."""
    n = len(text)
    i = _skip_ws_and_comments(text, pos)
    if i >= n or text[i] != "[":
        return None, pos
    depth = 1
    i += 1
    content_start = i
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2 if i + 1 < n else 1
            continue
        if ch == "%":
            i = _skip_comment(text, i)
            continue
        if ch == "{":
            _, i = parse_braced_arg(text, i)
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[content_start:i], i + 1
        i += 1
    raise ValueError(f"Unbalanced '[' starting at position {content_start - 1}")


def _find_env_end(text: str, pos: int, env_name: str) -> int:
    """Find the index immediately after `\\end{<env_name>}` starting from `pos`."""
    target = f"\\end{{{env_name}}}"
    idx = text.find(target, pos)
    if idx == -1:
        return len(text)
    return idx + len(target)


def split_document(text: str) -> Tuple[str, str]:
    """Split LaTeX source into `(preamble, body)` ignoring `%` comments."""
    n = len(text)
    i = 0
    begin_start: Optional[int] = None
    begin_end: Optional[int] = None
    end_start: Optional[int] = None

    while i < n:
        ch = text[i]
        if ch == "%":
            i = _skip_comment(text, i)
            continue
        if ch == "\\":
            if i + 1 < n and not text[i + 1].isalpha():
                i += 2
                continue
            m = re.match(r"\\([a-zA-Z]+)", text[i:])
            if not m:
                i += 1
                continue
            cmd = m.group(1)
            cmd_end = i + len(m.group(0))
            if cmd in ("begin", "end"):
                try:
                    env, arg_end = parse_braced_arg(text, cmd_end)
                except ValueError:
                    i = cmd_end
                    continue
                env_clean = env.strip()
                if cmd == "begin" and env_clean == "document" and begin_start is None:
                    begin_start = i
                    begin_end = arg_end
                    i = arg_end
                    continue
                if cmd == "begin" and env_clean in SKIP_ENVIRONMENTS:
                    i = _find_env_end(text, arg_end, env_clean)
                    continue
                if cmd == "end" and env_clean == "document" and begin_start is not None:
                    end_start = i
                    break
                i = arg_end
                continue
            i = cmd_end
            continue
        i += 1

    if begin_start is None or begin_end is None:
        return text, ""
    preamble = text[:begin_start]
    body = text[begin_end:end_start] if end_start is not None else text[begin_end:]
    return preamble, body


def parse_sections(body: str) -> List[SectionNode]:
    """Parse `\\section*?/\\subsection*?` in `body` using balanced braces."""
    sections: List[SectionNode] = []
    n = len(body)
    i = 0

    while i < n:
        ch = body[i]
        if ch == "%":
            i = _skip_comment(body, i)
            continue
        if ch == "\\":
            if i + 1 < n and not body[i + 1].isalpha():
                i += 2
                continue
            m = re.match(r"\\([a-zA-Z]+)", body[i:])
            if not m:
                i += 1
                continue
            cmd = m.group(1)
            cmd_end = i + len(m.group(0))

            if cmd == "begin":
                try:
                    env, arg_end = parse_braced_arg(body, cmd_end)
                except ValueError:
                    i = cmd_end
                    continue
                if env.strip() in SKIP_ENVIRONMENTS:
                    i = _find_env_end(body, arg_end, env.strip())
                    continue
                i = arg_end
                continue

            if cmd == "verb":
                j = cmd_end
                if j < n and body[j] == "*":
                    j += 1
                if j < n:
                    delim = body[j]
                    end_v = body.find(delim, j + 1)
                    i = n if end_v == -1 else end_v + 1
                    continue

            if cmd in ("section", "subsection"):
                cmd_start = i
                j = cmd_end
                starred = False
                if j < n and body[j] == "*":
                    starred = True
                    j += 1
                try:
                    _, j = parse_optional_bracket_arg(body, j)
                    title_raw, arg_end = parse_braced_arg(body, j)
                except ValueError:
                    i = cmd_end
                    continue

                if cmd == "section":
                    sec_node = SectionNode(
                        index=len(sections) + 1,
                        starred=starred,
                        title_raw=title_raw,
                        start=cmd_start,
                    )
                    sections.append(sec_node)
                else:
                    if not sections:
                        sections.append(
                            SectionNode(
                                index=0,
                                starred=True,
                                title_raw="(Giriş Bölümü)",
                                start=cmd_start,
                            )
                        )
                    parent = sections[-1]
                    sub_node = SubsectionNode(
                        index=len(parent.subsections) + 1,
                        starred=starred,
                        title_raw=title_raw,
                        start=cmd_start,
                    )
                    parent.subsections.append(sub_node)

                i = arg_end
                continue

            i = cmd_end
            continue
        i += 1

    for idx, sec in enumerate(sections):
        sec.end = sections[idx + 1].start if idx + 1 < len(sections) else len(body)
        for s_idx, sub in enumerate(sec.subsections):
            sub.end = (
                sec.subsections[s_idx + 1].start
                if s_idx + 1 < len(sec.subsections)
                else sec.end
            )

    return sections


def extract_preamble_title(preamble: str) -> Optional[str]:
    """Find `\\title{...}` in preamble (skipping `%` comments) using balanced braces."""
    n = len(preamble)
    i = 0
    while i < n:
        ch = preamble[i]
        if ch == "%":
            i = _skip_comment(preamble, i)
            continue
        if ch == "\\":
            if i + 1 < n and not preamble[i + 1].isalpha():
                i += 2
                continue
            m = re.match(r"\\([a-zA-Z]+)", preamble[i:])
            if not m:
                i += 1
                continue
            cmd = m.group(1)
            cmd_end = i + len(m.group(0))
            if cmd == "title":
                try:
                    raw, _ = parse_braced_arg(preamble, cmd_end)
                    return raw
                except ValueError:
                    return None
            i = cmd_end
            continue
        i += 1
    return None


def _unwrap_text_commands(text: str) -> str:
    """Unwrap common LaTeX text styling commands like `\\textbf{...}`."""
    unwrap_cmds = {
        "textbf",
        "textit",
        "emph",
        "textrm",
        "textsf",
        "texttt",
        "textsc",
        "underline",
        "mbox",
    }
    changed = True
    current = text
    while changed:
        changed = False
        out: List[str] = []
        i = 0
        n = len(current)
        while i < n:
            if current[i] == "\\":
                if i + 1 < n and not current[i + 1].isalpha():
                    out.append(current[i : i + 2])
                    i += 2
                    continue
                m = re.match(r"\\([a-zA-Z]+)", current[i:])
                if m and m.group(1) in unwrap_cmds:
                    cmd_end = i + len(m.group(0))
                    try:
                        inner, end_pos = parse_braced_arg(current, cmd_end)
                        out.append(inner)
                        i = end_pos
                        changed = True
                        continue
                    except ValueError:
                        pass
            out.append(current[i])
            i += 1
        current = "".join(out)
    return current


def clean_chapter_title(raw_title: Optional[str], fallback_stem: str) -> str:
    """Turn a preamble `\\title{...}` into a clean single-line chapter title."""
    fallback = re.sub(r"\s+", " ", fallback_stem.replace("_", " ")).strip()
    if not raw_title:
        return fallback

    cleaned_lines: List[str] = []
    for line in raw_title.splitlines():
        line_out: List[str] = []
        j = 0
        while j < len(line):
            if line[j] == "\\":
                line_out.append(line[j : j + 2])
                j += 2
                continue
            if line[j] == "%":
                break
            line_out.append(line[j])
            j += 1
        cleaned_lines.append("".join(line_out))
    s = "\n".join(cleaned_lines)

    s = _unwrap_text_commands(s)
    s = re.sub(r"\\\\(?:\s*\[[^\]]*\])?", " — ", s)
    s = re.sub(
        r"\\(?:Huge|huge|LARGE|Large|large|normalsize|small|footnotesize|scriptsize|tiny|bfseries|sffamily|ttfamily|rmfamily|itshape|centering)\b",
        " ",
        s,
    )
    s = s.replace(r"\&", "&").replace(r"\%", "%").replace(r"\#", "#").replace(r"\_", "_")
    s = re.sub(r"\\\s+", " ", s)
    s = s.replace("-->", "-- >")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^(?:—|-)+\s*", "", s)
    s = re.sub(r"\s*(?:—|-)+$", "", s).strip()
    return s if s else fallback


def make_single_line(raw: str) -> str:
    """Collapse internal newlines/whitespace in a raw heading while preserving LaTeX."""
    lines = []
    for line in raw.splitlines():
        buf: List[str] = []
        j = 0
        while j < len(line):
            if line[j] == "\\":
                buf.append(line[j : j + 2])
                j += 2
                continue
            if line[j] == "%":
                break
            buf.append(line[j])
            j += 1
        lines.append("".join(buf))
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


# ---------------------------------------------------------------------------
# Subcommand: scan
# ---------------------------------------------------------------------------


def is_auto_generated_tex(path: Path) -> bool:
    """Return True if filename ends with `_Paket.tex` or top 10 lines contain marker."""
    if path.name.endswith("_Paket.tex"):
        return True
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for _ in range(10):
                line = fh.readline()
                if not line:
                    break
                if AUTO_MARKER in line:
                    return True
    except OSError:
        return False
    return False


def cmd_scan(args: argparse.Namespace) -> int:
    root_dir = _resolve_root_dir(args)
    ders = args.ders.strip()
    tex_dir = root_dir / ders / "03_LaTeX_Kaynaklari" / "TeX"

    if not tex_dir.is_dir():
        print(f"HATA: TeX kaynak klasörü bulunamadı: {tex_dir}", file=sys.stderr)
        return 1

    ders_no_underscore = ders.replace("_", "")
    paket_adi = args.paket_adi.strip() if args.paket_adi else f"{ders_no_underscore}_Sinav_Paketi"
    plan_title = args.baslik.strip() if args.baslik else f"{ders} Sınav Paketi Planı"
    paket_basligi = args.baslik.strip() if args.baslik else f"{ders} Sınav Çalışma Paketi"
    tex_cikti = f"{ders}/03_LaTeX_Kaynaklari/TeX/{paket_adi}.tex"
    pdf_cikti = f"{ders}/03_LaTeX_Kaynaklari/PDF/Sinav_Paketleri/{paket_adi}.pdf"

    tex_files = sorted(
        (p for p in tex_dir.glob("*.tex") if p.is_file() and not is_auto_generated_tex(p)),
        key=lambda p: p.name,
    )

    if not tex_files:
        print(f"UYARI: {tex_dir} içinde taranacak uygun .tex dosyası bulunamadı.", file=sys.stderr)

    lines: List[str] = [
        f"# {plan_title}",
        "",
        f"- **Ders:** {ders}",
        f"- **Paket_Adi:** {paket_adi}",
        f"- **Paket_Basligi:** {paket_basligi}",
        f"- **Tex_Cikti:** {tex_cikti}",
        f"- **Pdf_Cikti:** {pdf_cikti}",
        "",
    ]

    for idx, tex_path in enumerate(tex_files, start=1):
        raw_text = tex_path.read_text(encoding="utf-8-sig")
        preamble, body = split_document(raw_text)
        raw_title = extract_preamble_title(preamble)
        chapter_title = clean_chapter_title(raw_title, tex_path.stem)
        sections = parse_sections(body)

        lines.append(f"## {idx}. {tex_path.name} <!-- BASLIK: {chapter_title} -->")
        lines.append("")

        if not sections:
            lines.append("- [ ] [TAM_BELGE] Tüm Gövde (Bölüm başlığı yok)")
        else:
            for sec in sections:
                sec_title = make_single_line(sec.title_raw)
                lines.append(f"- [ ] [S{sec.index}] {sec_title}")
                for sub in sec.subsections:
                    sub_title = make_single_line(sub.title_raw)
                    lines.append(f"  - [ ] [S{sec.index}.{sub.index}] {sub_title}")
        lines.append("")

    lines.extend(
        [
            "## Eksik Konular",
            "",
            "<!-- Kaynak .tex dosyalarında hiç bulunmayan sınav kapsamı konularını buraya ekleyin. -->",
            "",
        ]
    )

    out_path = Path(args.cikti)
    if not out_path.is_absolute():
        out_path = Path.cwd() / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")

    print(f"[scan] {len(tex_files)} kaynak .tex tarandı -> plan yazıldı: {out_path}")
    return 0


# ---------------------------------------------------------------------------
# Plan Markdown parser (for build)
# ---------------------------------------------------------------------------

META_RE = re.compile(r"^\s*-\s+\*\*([A-Za-z0-9_]+):\*\*\s*(.+?)\s*$")
FILE_HEADING_RE = re.compile(
    r"^##\s+(\d+)\.\s+(.+?\.tex)\s*(?:<!--\s*BASLIK:\s*(.*?)\s*-->)?\s*$"
)
UYARI_RE = re.compile(r"<!--\s*UYARI:\s*(.*?)\s*-->")
ITEM_RE = re.compile(
    r"^(\s*)-\s+\[([xX ])\]\s+\[(TAM_BELGE|S\d+(?:\.\d+)?)\]\s*(.*)$"
)


def parse_plan_markdown(plan_path: Path) -> PlanData:
    text = plan_path.read_text(encoding="utf-8-sig")
    meta: Dict[str, str] = {}
    blocks: List[PlanFileBlock] = []
    current_block: Optional[PlanFileBlock] = None
    in_eksik_konular = False

    for raw_line in text.splitlines():
        stripped = raw_line.strip()

        if re.match(r"^##\s+Eksik\s+Konular\b", stripped, re.IGNORECASE):
            in_eksik_konular = True
            current_block = None
            continue

        if in_eksik_konular:
            if re.match(r"^##\s+\d+\.\s+.+?\.tex", stripped):
                in_eksik_konular = False
            else:
                continue

        if current_block is None:
            m_meta = META_RE.match(raw_line)
            if m_meta:
                meta[m_meta.group(1)] = m_meta.group(2).strip()
                continue

        m_heading = FILE_HEADING_RE.match(stripped)
        if m_heading:
            order_num = int(m_heading.group(1))
            filename = m_heading.group(2).strip()
            baslik = (m_heading.group(3) or "").strip()
            if not baslik:
                baslik = clean_chapter_title(None, Path(filename).stem)
            current_block = PlanFileBlock(
                order_num=order_num,
                filename=filename,
                chapter_title=baslik,
            )
            blocks.append(current_block)
            continue

        if current_block is not None:
            m_item = ITEM_RE.match(raw_line)
            if m_item:
                _ = m_item.group(1)
                checked = m_item.group(2).lower() == "x"
                tag = m_item.group(3)
                rest = m_item.group(4).strip()

                uyari_match = UYARI_RE.search(rest)
                uyari_msg: Optional[str] = None
                if uyari_match:
                    uyari_msg = uyari_match.group(1).strip()
                    rest = UYARI_RE.sub("", rest).strip()

                if tag == "TAM_BELGE":
                    current_block.items.append(
                        PlanItem(
                            kind="TAM_BELGE",
                            sec_index=0,
                            sub_index=None,
                            checked=checked,
                            title=rest,
                            uyari=uyari_msg,
                        )
                    )
                elif "." in tag:
                    sec_str, sub_str = tag[1:].split(".", 1)
                    current_block.items.append(
                        PlanItem(
                            kind="SUBSECTION",
                            sec_index=int(sec_str),
                            sub_index=int(sub_str),
                            checked=checked,
                            title=rest,
                            uyari=uyari_msg,
                        )
                    )
                else:
                    current_block.items.append(
                        PlanItem(
                            kind="SECTION",
                            sec_index=int(tag[1:]),
                            sub_index=None,
                            checked=checked,
                            title=rest,
                            uyari=uyari_msg,
                        )
                    )

    required_keys = ("Ders", "Paket_Adi", "Tex_Cikti", "Pdf_Cikti")
    missing = [k for k in required_keys if not meta.get(k)]
    if missing:
        raise ValueError(f"Plan dosyasında eksik metadata alanları: {', '.join(missing)}")

    return PlanData(
        ders=meta["Ders"],
        paket_adi=meta["Paket_Adi"],
        paket_basligi=meta.get("Paket_Basligi") or f"{meta['Ders']} Sınav Çalışma Paketi",
        tex_cikti=meta["Tex_Cikti"],
        pdf_cikti=meta["Pdf_Cikti"],
        file_blocks=blocks,
    )


# ---------------------------------------------------------------------------
# LaTeX Safety Helpers (Preamble Merging, Slicing, Escaping, Label Prefixing)
# ---------------------------------------------------------------------------


def escape_latex_outside_math(text: str) -> str:
    """Escape `%`, `&`, `#`, `_` outside `$...$` / `$$...$$` math spans."""
    out: List[str] = []
    i = 0
    n = len(text)
    in_math = False
    math_delim = ""

    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 < n:
                out.append(text[i : i + 2])
                i += 2
            else:
                out.append(ch)
                i += 1
            continue

        if ch == "$":
            if text.startswith("$$", i):
                if not in_math:
                    in_math = True
                    math_delim = "$$"
                elif math_delim == "$$":
                    in_math = False
                    math_delim = ""
                out.append("$$")
                i += 2
                continue
            else:
                if not in_math:
                    in_math = True
                    math_delim = "$"
                elif math_delim == "$":
                    in_math = False
                    math_delim = ""
                out.append("$")
                i += 1
                continue

        if not in_math and ch in ("%", "&", "#", "_"):
            out.append("\\" + ch)
            i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def strip_comments_preserving_newlines(text: str) -> str:
    """Remove unescaped `%` comments from LaTeX text while keeping line structure."""
    lines: List[str] = []
    for line in text.splitlines():
        buf: List[str] = []
        i = 0
        n = len(line)
        while i < n:
            if line[i] == "\\":
                buf.append(line[i : i + 2])
                i += 2
                continue
            if line[i] == "%":
                break
            buf.append(line[i])
            i += 1
        lines.append("".join(buf))
    return "\n".join(lines)


@dataclass
class MergedPreambleExtras:
    extra_packages: List[Tuple[str, Optional[str]]] = field(default_factory=list)
    seen_packages: set = field(default_factory=set)
    tikz_libraries: List[str] = field(default_factory=list)
    seen_tikz_libs: set = field(default_factory=set)
    tcb_libraries: List[str] = field(default_factory=list)
    seen_tcb_libs: set = field(default_factory=set)
    tcb_sets: List[str] = field(default_factory=list)
    seen_tcb_sets: set = field(default_factory=set)
    colors: Dict[str, str] = field(default_factory=dict)
    lstsets: List[str] = field(default_factory=list)
    macros: Dict[str, str] = field(default_factory=dict)


def collect_preamble_extras(preamble: str, acc: MergedPreambleExtras) -> None:
    """Scan a single active file's preamble and merge safe extra definitions."""
    clean = strip_comments_preserving_newlines(preamble)
    n = len(clean)
    i = 0

    while i < n:
        if clean[i] != "\\":
            i += 1
            continue
        if i + 1 < n and not clean[i + 1].isalpha():
            i += 2
            continue
        m = re.match(r"\\([a-zA-Z]+)", clean[i:])
        if not m:
            i += 1
            continue

        cmd = m.group(1)
        cmd_start = i
        cmd_end = i + len(m.group(0))

        if cmd in (
            "documentclass",
            "title",
            "author",
            "date",
            "hypersetup",
            "pagestyle",
            "thispagestyle",
        ):
            i = cmd_end
            continue

        if cmd == "usepackage":
            try:
                opts, j = parse_optional_bracket_arg(clean, cmd_end)
                pkgs_raw, arg_end = parse_braced_arg(clean, j)
            except ValueError:
                i = cmd_end
                continue
            for pkg in pkgs_raw.split(","):
                pkg_name = pkg.strip()
                if not pkg_name or pkg_name in BASE_SKIP_PACKAGES:
                    continue
                if pkg_name not in acc.seen_packages:
                    acc.seen_packages.add(pkg_name)
                    acc.extra_packages.append((pkg_name, opts.strip() if opts else None))
            i = arg_end
            continue

        if cmd == "usetikzlibrary":
            try:
                libs_raw, arg_end = parse_braced_arg(clean, cmd_end)
            except ValueError:
                i = cmd_end
                continue
            for lib in libs_raw.split(","):
                lib_name = lib.strip()
                if lib_name and lib_name not in acc.seen_tikz_libs:
                    acc.seen_tikz_libs.add(lib_name)
                    acc.tikz_libraries.append(lib_name)
            i = arg_end
            continue

        if cmd == "tcbuselibrary":
            try:
                libs_raw, arg_end = parse_braced_arg(clean, cmd_end)
            except ValueError:
                i = cmd_end
                continue
            for lib in libs_raw.split(","):
                lib_name = lib.strip()
                if lib_name and lib_name not in acc.seen_tcb_libs:
                    acc.seen_tcb_libs.add(lib_name)
                    acc.tcb_libraries.append(lib_name)
            i = arg_end
            continue

        if cmd == "tcbset":
            try:
                _, arg_end = parse_braced_arg(clean, cmd_end)
            except ValueError:
                i = cmd_end
                continue
            snippet = clean[cmd_start:arg_end].strip()
            norm = re.sub(r"\s+", " ", snippet)
            if norm not in acc.seen_tcb_sets:
                acc.seen_tcb_sets.add(norm)
                acc.tcb_sets.append(snippet)
            i = arg_end
            continue

        if cmd == "definecolor":
            try:
                cname, j = parse_braced_arg(clean, cmd_end)
                _, j = parse_braced_arg(clean, j)
                _, arg_end = parse_braced_arg(clean, j)
            except ValueError:
                i = cmd_end
                continue
            cname_clean = cname.strip()
            if (
                cname_clean
                and cname_clean not in ("sinavuyaribg", "sinavuyariframe")
                and cname_clean not in acc.colors
            ):
                acc.colors[cname_clean] = clean[cmd_start:arg_end].strip()
            i = arg_end
            continue

        if cmd == "lstset":
            try:
                _, arg_end = parse_braced_arg(clean, cmd_end)
            except ValueError:
                i = cmd_end
                continue
            acc.lstsets.append(clean[cmd_start:arg_end].strip())
            i = arg_end
            continue

        if cmd in ("newcommand", "providecommand", "DeclareMathOperator"):
            j = cmd_end
            if j < n and clean[j] == "*":
                j += 1
            try:
                macro_name_raw, j = parse_braced_arg(clean, j)
                if cmd in ("newcommand", "providecommand"):
                    _, j = parse_optional_bracket_arg(clean, j)
                    _, j = parse_optional_bracket_arg(clean, j)
                _, arg_end = parse_braced_arg(clean, j)
            except ValueError:
                i = cmd_end
                continue
            mkey = macro_name_raw.strip()
            if mkey and mkey not in acc.macros:
                acc.macros[mkey] = clean[cmd_start:arg_end].strip()
            i = arg_end
            continue

        if cmd in ("newtcolorbox", "newenvironment"):
            # \newtcolorbox[init]{name}[n][default]{options}
            # \newenvironment{name}[n][default]{begin}{end}
            j = cmd_end
            try:
                if cmd == "newtcolorbox":
                    _, j = parse_optional_bracket_arg(clean, j)
                env_name_raw, j = parse_braced_arg(clean, j)
                _, j = parse_optional_bracket_arg(clean, j)
                _, j = parse_optional_bracket_arg(clean, j)
                _, arg_end = parse_braced_arg(clean, j)
                if cmd == "newenvironment":
                    _, arg_end = parse_braced_arg(clean, arg_end)
            except ValueError:
                i = cmd_end
                continue
            ekey = "env:" + env_name_raw.strip()
            if env_name_raw.strip() and ekey not in acc.macros:
                acc.macros[ekey] = clean[cmd_start:arg_end].strip()
            i = arg_end
            continue

        i = cmd_end


def render_merged_preamble(paket_basligi: str, ders: str, acc: MergedPreambleExtras) -> str:
    """Assemble the canonical report-class preamble with merged active extras."""
    lines: List[str] = [
        AUTO_MARKER,
        r"\documentclass[11pt,a4paper,oneside]{report}",
        "",
        "% --- Canonical Base Preamble ---",
        r"\usepackage[utf8]{inputenc}",
        r"\usepackage[T1]{fontenc}",
        r"\usepackage[turkish,shorthands=off]{babel}",
        r"\usepackage{lmodern}",
        r"\renewcommand{\familydefault}{\sfdefault}",
        r"\usepackage[a4paper,margin=2.2cm]{geometry}",
        r"\usepackage{amsmath,amssymb,mathtools}",
        r"\usepackage{booktabs,array,tabularx,colortbl,multicol}",
        r"\usepackage{float,graphicx,enumitem}",
        r"\usepackage{xcolor}",
        r"\usepackage[most]{tcolorbox}",
        r"\usepackage{tikz}",
        r"\usepackage{pgfplots}",
        r"\pgfplotsset{compat=1.18}",
        r"\usepackage{listings}",
        r"\usepackage{upquote}",
        "",
        r"\providecommand{\shorthandoff}[1]{}",
        r"\providecommand{\shorthandon}[1]{}",
        r"\setlength{\emergencystretch}{3em}",
    ]

    if acc.extra_packages:
        lines.append("")
        lines.append("% --- Extra Packages (Active Files) ---")
        for pkg_name, opts in acc.extra_packages:
            if opts:
                lines.append(f"\\usepackage[{opts}]{{{pkg_name}}}")
            else:
                lines.append(f"\\usepackage{{{pkg_name}}}")

    if acc.tikz_libraries:
        lines.append("")
        lines.append(f"\\usetikzlibrary{{{', '.join(acc.tikz_libraries)}}}")

    if acc.tcb_libraries:
        lines.append(f"\\tcbuselibrary{{{', '.join(acc.tcb_libraries)}}}")

    if acc.tcb_sets:
        lines.append("")
        lines.extend(acc.tcb_sets)

    if acc.colors:
        lines.append("")
        lines.append("% --- Merged Colors ---")
        lines.extend(acc.colors.values())

    if acc.lstsets:
        lines.append("")
        lines.append("% --- Merged Listings Configuration ---")
        matlab_lst = next(
            (ls for ls in acc.lstsets if "Matlab-editor" in ls),
            acc.lstsets[0],
        )
        lines.append(matlab_lst)

    if acc.macros:
        lines.append("")
        lines.append("% --- Merged Custom Macros ---")
        lines.extend(acc.macros.values())

    lines.extend(
        [
            "",
            "% --- Warning Box Colors ---",
            r"\definecolor{sinavuyaribg}{HTML}{FDF6EC}",
            r"\definecolor{sinavuyariframe}{HTML}{B45309}",
            "",
            "% --- Document Title Metadata ---",
            f"\\title{{\\textbf{{{escape_latex_outside_math(paket_basligi)}}}}}",
            f"\\author{{{escape_latex_outside_math(ders.replace('_', ' '))} --- Otomatik Sınav Paketi Derleyici}}",
            r"\date{\today}",
            "",
            "% --- Hyperref (Must Be Loaded Last) ---",
            r"\usepackage[colorlinks=true,linkcolor=blue!60!black,urlcolor=blue!60!black,citecolor=blue!60!black,unicode]{hyperref}",
            "\\hypersetup{",
            f"    pdftitle={{{paket_basligi.replace('{', '').replace('}', '')}}},",
            "    pdfauthor={Autonomous Knowledge Engine}",
            "}",
        ]
    )

    return "\n".join(lines)


_STRAY_PAGESTYLE_LINE_RE = re.compile(
    r"^\s*(?:\\(?:this)?pagestyle\{empty\}\s*)+$"
)


def _is_boilerplate_lead_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if re.match(r"^%\s*[=\-*]{3,}\s*$", s):
        return True
    no_comment = strip_comments_preserving_newlines(s).strip()
    if not no_comment:
        return False
    pos = 0
    while pos < len(no_comment):
        if no_comment[pos].isspace():
            pos += 1
            continue
        m = re.match(
            r"(?:\\sffamily|\\sloppy|\\maketitle|\\tableofcontents|\\newpage|\\clearpage|\\cleardoublepage"
            r"|\\thispagestyle\{[^}]*\}|\\pagestyle\{[^}]*\}"
            r"|\\shorthandoff\{[^}]*\}|\\shorthandon\{[^}]*\})",
            no_comment[pos:],
        )
        if not m:
            return False
        pos += len(m.group(0))
    return True


def strip_lead_boilerplate(lead: str) -> str:
    """Remove standalone-article boilerplate from pre-first-section lead while preserving prose."""
    kept: List[str] = []
    started_content = False
    for line in lead.splitlines():
        if _is_boilerplate_lead_line(line):
            if not line.strip() and started_content:
                kept.append(line)
            continue
        started_content = True
        kept.append(line)
    return "\n".join(kept).strip()


def strip_stray_pagestyle_empty(body_slice: str) -> str:
    """Remove standalone `\\pagestyle{empty}` / `\\thispagestyle{empty}` lines inside slices."""
    out = [
        line
        for line in body_slice.splitlines()
        if not _STRAY_PAGESTYLE_LINE_RE.match(line)
    ]
    return "\n".join(out)


def build_uyari_box(msg: str) -> str:
    escaped = escape_latex_outside_math(msg)
    return (
        "\\begin{tcolorbox}[colback=sinavuyaribg,colframe=sinavuyariframe,"
        "boxrule=0.7pt,arc=2pt,title={\\textbf{Kapsam Uyarısı (Sınav Dışı Alt İçerik)}}]\n"
        f"{escaped}\n"
        "\\end{tcolorbox}\n"
    )


def prefix_labels_in_body(text: str, prefix: str) -> str:
    """Prefix `\\label`, `\\ref`, `\\eqref`, `\\pageref`, `\\hyperref[...]` outside listings."""
    label_cmd_re = re.compile(
        r"\\(label|ref|eqref|pageref)\{([a-zA-Z0-9_.:-]+(?:\s*,\s*[a-zA-Z0-9_.:-]+)*)\}"
    )
    hyperref_re = re.compile(r"\\hyperref\[([a-zA-Z0-9_.:-]+)\]")

    def _rewrite_chunk(chunk: str) -> str:
        def _repl_labels(m: re.Match[str]) -> str:
            cmd = m.group(1)
            raw_keys = m.group(2)
            prefixed = ", ".join(
                f"{prefix}{k.strip()}" for k in raw_keys.split(",") if k.strip()
            )
            return f"\\{cmd}{{{prefixed}}}"

        chunk = label_cmd_re.sub(_repl_labels, chunk)
        chunk = hyperref_re.sub(lambda m: f"\\hyperref[{prefix}{m.group(1)}]", chunk)
        return chunk

    out: List[str] = []
    n = len(text)
    i = 0
    chunk_start = 0

    while i < n:
        if text[i] == "\\":
            if i + 1 < n and not text[i + 1].isalpha():
                i += 2
                continue
            m = re.match(r"\\begin\s*\{(lstlisting|verbatim)\}", text[i:])
            if m:
                env_name = m.group(1)
                if i > chunk_start:
                    out.append(_rewrite_chunk(text[chunk_start:i]))
                end_pos = _find_env_end(text, i + len(m.group(0)), env_name)
                out.append(text[i:end_pos])
                i = end_pos
                chunk_start = end_pos
                continue
        i += 1

    if chunk_start < n:
        out.append(_rewrite_chunk(text[chunk_start:]))

    return "".join(out)


def slice_active_file_body(
    block: PlanFileBlock, raw_text: str, file_idx: int
) -> str:
    """Slice active file's body according to checked plan items and apply safety steps."""
    _, body = split_document(raw_text)
    sections = parse_sections(body)
    prefix = f"D{file_idx}_"

    tam_items = [it for it in block.items if it.kind == "TAM_BELGE"]
    if tam_items:
        pieces: List[str] = []
        if tam_items[0].uyari:
            pieces.append(build_uyari_box(tam_items[0].uyari))
        cleaned = strip_lead_boilerplate(body)
        cleaned = strip_stray_pagestyle_empty(cleaned)
        pieces.append(cleaned)
        return prefix_labels_in_body("\n".join(pieces), prefix)

    plan_secs: Dict[int, PlanItem] = {}
    plan_subs: Dict[Tuple[int, int], PlanItem] = {}
    for it in block.items:
        if it.kind == "SECTION":
            plan_secs[it.sec_index] = it
        elif it.kind == "SUBSECTION" and it.sub_index is not None:
            plan_subs[(it.sec_index, it.sub_index)] = it

    pieces: List[str] = []
    if sections:
        lead = strip_lead_boilerplate(body[: sections[0].start])
        if lead:
            pieces.append(lead)

    for sec in sections:
        p_sec = plan_secs.get(sec.index)
        sec_checked = bool(p_sec and p_sec.checked)
        child_checked = any(
            plan_subs.get((sec.index, sub.index))
            and plan_subs[(sec.index, sub.index)].checked
            for sub in sec.subsections
        )
        if not sec_checked and not child_checked:
            continue

        if p_sec and p_sec.uyari:
            pieces.append(build_uyari_box(p_sec.uyari))

        if not sec.subsections:
            pieces.append(strip_stray_pagestyle_empty(body[sec.start : sec.end]))
        else:
            pieces.append(
                strip_stray_pagestyle_empty(body[sec.start : sec.subsections[0].start])
            )
            for sub in sec.subsections:
                p_sub = plan_subs.get((sec.index, sub.index))
                if p_sub and p_sub.checked:
                    if p_sub.uyari:
                        pieces.append(build_uyari_box(p_sub.uyari))
                    pieces.append(
                        strip_stray_pagestyle_empty(body[sub.start : sub.end])
                    )

    combined = "\n".join(p.strip("\n") for p in pieces if p.strip())
    return prefix_labels_in_body(combined, prefix)


# ---------------------------------------------------------------------------
# Subcommand: build
# ---------------------------------------------------------------------------


def find_pdflatex() -> Optional[str]:
    found = shutil.which("pdflatex")
    if found:
        return found
    if DEFAULT_PDFLATEX_FALLBACK.is_file():
        return str(DEFAULT_PDFLATEX_FALLBACK)
    return None


def resolve_path(path_str: str, root_dir: Path) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else (root_dir / p)


def summarize_pdflatex_log(log_path: Path) -> None:
    if not log_path.is_file():
        return
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    undef_refs = "There were undefined references" in log_text
    rerun_warn = "Rerun to get" in log_text
    overfull_count = len(re.findall(r"Overfull \\hbox", log_text))
    output_match = re.search(
        r"Output written on .*?\((\d+\s+pages?)",
        log_text.replace("\r", "").replace("\n", ""),
    )
    pages_info = output_match.group(1) if output_match else "bilinmiyor"
    print(
        f"[build] Log özeti: sayfa={pages_info}, "
        f"overfull_hbox={overfull_count}, "
        f"undefined_refs={'EVET' if undef_refs else 'yok'}, "
        f"rerun_needed={'EVET' if rerun_warn else 'yok'}"
    )


def _resolve_config_for_map(args: argparse.Namespace, root_dir: Path) -> Optional[Path]:
    if getattr(args, "config", None):
        p = Path(args.config).resolve()
        if p.is_file():
            return p
    for cand in (
        root_dir / ".agent" / "config" / "config.yaml",
        root_dir / "config.yaml",
        Path(__file__).resolve().parents[2] / "config.yaml",
    ):
        if cand.is_file():
            return cand
    return None


def cmd_build(args: argparse.Namespace) -> int:
    root_dir = _resolve_root_dir(args)
    plan_path = Path(args.plan)
    if not plan_path.is_absolute():
        plan_path = Path.cwd() / plan_path
    plan_path = plan_path.resolve()

    if not plan_path.is_file():
        print(f"HATA: Plan dosyası bulunamadı: {plan_path}", file=sys.stderr)
        return 1

    try:
        plan = parse_plan_markdown(plan_path)
    except ValueError as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 1

    active_blocks = [b for b in plan.file_blocks if b.is_active]
    if not active_blocks:
        print(
            "HATA: Planda işaretli ([x]) hiçbir bölüm bulunamadı; paket oluşturulmadı.",
            file=sys.stderr,
        )
        return 1

    source_tex_dir = root_dir / plan.ders / "03_LaTeX_Kaynaklari" / "TeX"
    preamble_acc = MergedPreambleExtras()
    chapter_sections: List[str] = []

    for active_idx, block in enumerate(active_blocks, start=1):
        src_path = source_tex_dir / block.filename
        if not src_path.is_file():
            print(f"HATA: Kaynak .tex dosyası bulunamadı: {src_path}", file=sys.stderr)
            return 1

        raw_text = src_path.read_text(encoding="utf-8-sig")
        preamble, _ = split_document(raw_text)
        collect_preamble_extras(preamble, preamble_acc)

        sliced_body = slice_active_file_body(block, raw_text, active_idx)
        escaped_chap = escape_latex_outside_math(block.chapter_title)
        is_formula_sheet = r"\newtcolorbox{fsbox}" in preamble
        if is_formula_sheet:
            chapter_sections.append(
                "\\newgeometry{left=0.8cm,right=0.8cm,top=0.75cm,bottom=0.9cm,footskip=0.4cm}\n"
                "\\begingroup\n"
                "\\makeatletter\n"
                "\\def\\@makechapterhead#1{\\noindent{\\large\\bfseries\\thechapter.\\ #1}\\par\\vspace{2pt}\\hrule\\vspace{3pt}}\n"
                "\\renewcommand\\section{\\@startsection{section}{1}{\\z@}{4pt \\@plus 1pt \\@minus 1pt}{2pt \\@plus 1pt}{\\normalfont\\normalsize\\bfseries}}\n"
                "\\makeatother\n"
                "\\setlength{\\parindent}{0pt}\n"
                "\\setlength{\\parskip}{0.15em}\n"
                "\\setlength{\\columnsep}{0.35cm}\n"
                "\\setlength{\\abovedisplayskip}{2pt}\n"
                "\\setlength{\\belowdisplayskip}{2pt}\n"
                "\\setlength{\\abovedisplayshortskip}{1pt}\n"
                "\\setlength{\\belowdisplayshortskip}{1pt}\n"
                f"\\chapter{{{escaped_chap}}}\n\n{sliced_body}\n"
                "\\endgroup\n"
                "\\restoregeometry"
            )
        else:
            chapter_sections.append(f"\\chapter{{{escaped_chap}}}\n\n{sliced_body}")

    merged_preamble = render_merged_preamble(
        plan.paket_basligi, plan.ders, preamble_acc
    )
    document_parts = [
        merged_preamble,
        "",
        r"\begin{document}",
        r"\sffamily",
        r"\sloppy",
        r"\maketitle",
        r"\thispagestyle{empty}",
        r"\tableofcontents",
        r"\clearpage",
        "",
        "\n\n".join(chapter_sections),
        "",
        r"\end{document}",
        "",
    ]

    tex_out_path = resolve_path(plan.tex_cikti, root_dir)
    pdf_out_path = resolve_path(plan.pdf_cikti, root_dir)
    tex_out_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_out_path.parent.mkdir(parents=True, exist_ok=True)

    tex_out_path.write_text("\n".join(document_parts), encoding="utf-8")
    print(f"[build] Birleştirilmiş .tex yazıldı ({len(active_blocks)} aktif dosya): {tex_out_path}")

    pdflatex = find_pdflatex()
    if not pdflatex:
        print(
            "HATA: pdflatex bulunamadı (PATH ve MiKTeX varsayılan yolu kontrol edildi).",
            file=sys.stderr,
        )
        return 1

    job_stem = pdf_out_path.stem
    cmd = [
        pdflatex,
        "-interaction=nonstopmode",
        "-halt-on-error",
        f"-output-directory={pdf_out_path.parent}",
    ]
    if job_stem != tex_out_path.stem:
        cmd.append(f"-jobname={job_stem}")
    cmd.append(str(tex_out_path))

    log_path = pdf_out_path.parent / f"{job_stem}.log"

    for pass_num in (1, 2, 3):
        if pass_num == 3:
            if not log_path.is_file():
                break
            log_text_p2 = log_path.read_text(encoding="utf-8", errors="replace")
            if "Rerun to get" not in log_text_p2:
                break
            print("[build] İçindekiler/referans kayması nedeniyle pdflatex ek geçiş (3/3)...")
        else:
            print(f"[build] pdflatex çalıştırılıyor (geçiş {pass_num}/2)...")
        proc = subprocess.run(
            cmd,
            cwd=str(tex_out_path.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            print(
                f"HATA: pdflatex geçiş {pass_num} başarısız (kod={proc.returncode}).",
                file=sys.stderr,
            )
            if log_path.is_file():
                log_lines = log_path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                print(f"--- {log_path} (son 40 satır) ---", file=sys.stderr)
                for l in log_lines[-40:]:
                    print(l, file=sys.stderr)
            else:
                print(proc.stdout[-2000:], file=sys.stderr)
                print(proc.stderr[-2000:], file=sys.stderr)
            return proc.returncode

    summarize_pdflatex_log(log_path)

    for ext in (".aux", ".log", ".out", ".toc", ".synctex.gz"):
        aux_file = pdf_out_path.parent / f"{job_stem}{ext}"
        if aux_file.is_file():
            try:
                aux_file.unlink()
            except OSError as exc:
                print(f"UYARI: Geçici dosya silinemedi ({aux_file}): {exc}", file=sys.stderr)

    print(f"[build] PDF başarıyla üretildi: {pdf_out_path}")

    if not args.no_map:
        cfg_file = _resolve_config_for_map(args, root_dir)
        core_map_script = Path(__file__).resolve().parent / "map-generator.ps1"
        legacy_map_script = root_dir / ".agent" / "scripts" / "harita-guncelle.ps1"
        ps_cmd: Optional[List[str]] = None
        if cfg_file is not None and core_map_script.is_file():
            ps_cmd = [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(core_map_script),
                "-ConfigPath",
                str(cfg_file),
            ]
        elif legacy_map_script.is_file():
            ps_cmd = [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(legacy_map_script),
            ]
        elif core_map_script.is_file():
            ps_cmd = [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(core_map_script),
            ]

        if ps_cmd is not None:
            print("[build] Dosya haritası güncelleniyor...")
            ps_proc = subprocess.run(
                ps_cmd,
                cwd=str(root_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if ps_proc.returncode != 0:
                print(
                    f"HATA: Harita güncelleme betiği başarısız (kod={ps_proc.returncode}):\n{ps_proc.stderr}",
                    file=sys.stderr,
                )
                return ps_proc.returncode
            print("[build] Dosya haritası güncellendi.")

    return 0


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exam-pack.py",
        description="Ders .tex kaynaklarından seçmeli sınav paketi planlama ve derleme aracı.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_scan = subparsers.add_parser(
        "scan", help="Dersin .tex dosyalarını tarayıp seçim planı (.md) üretir."
    )
    p_scan.add_argument("--ders", required=True, help="Ders kodu (ör. MATH_201)")
    p_scan.add_argument("--cikti", required=True, help="Üretilecek plan .md yolu")
    p_scan.add_argument("--kok", default=None, help="Çalışma alanı kökü")
    p_scan.add_argument("--config", default=None, help="Opsiyonel config.yaml yolu")
    p_scan.add_argument("--paket-adi", default=None, help="Çıktı paket dosya adı (uzantısız)")
    p_scan.add_argument("--baslik", default=None, help="Plan ve PDF başlığı")
    p_scan.set_defaults(func=cmd_scan)

    p_build = subparsers.add_parser(
        "build", help="Onaylanmış plandaki [x] bölümleri birleştirip PDF üretir."
    )
    p_build.add_argument("--plan", required=True, help="Plan .md dosya yolu")
    p_build.add_argument("--kok", default=None, help="Çalışma alanı kökü")
    p_build.add_argument("--config", default=None, help="Opsiyonel config.yaml yolu")
    p_build.add_argument(
        "--no-map",
        action="store_true",
        help="Derleme sonrası dosya haritası güncellemeyi atla.",
    )
    p_build.set_defaults(func=cmd_build)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
