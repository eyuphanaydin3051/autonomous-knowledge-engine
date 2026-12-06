#!/usr/bin/env python3
"""4-Stage Visual TikZ & Figure Locator / Proof Renderer (`PyMuPDF` + `Pillow`).

Stage 1 (0-Token .tex Locator):
    Scans `.tex` source files for `% [FIG-ID: <id> | BASLIK: <baslik>]` markers,
    `figure` / `figure*` / `tikzpicture` / `axis` environments, `\caption`,
    `\label`, nearest `\section` / `\subsection`, and `\node` labels with exact
    1-based `(start_line, end_line)` spans and lexical query scoring.

Stage 2 (0-Token PyMuPDF Visual Scanner):
    Inspects compiled `.pdf` pages with `fitz` for margin overflows (text or
    drawings outside `[margin_pt, width - margin_pt]` or `[0, height]`),
    pairwise text-bbox intersections (catching colliding TikZ node labels), and
    vector drawing clusters.

Stage 3 (Numbered Cropped Collage):
    Crops candidate figure/issue regions with `fitz` and stitches them with
    `PIL` into a numbered collage (`#1`, `#2`, `#3`, ...) ready for lightweight
    model (`standard_primary` / `hydrogen-medium`) pre-selection or human
    disambiguation.

Stage 4 (Before/After PNG Proof & Pipeline):
    Provides `locate_figures_pipeline(...)` and `render_before_after_png(...)`
    generating side-by-side `ONCE / BEFORE` (red) vs `SONRA / AFTER` (green)
    visual proof PNGs, plus `locate` and `compare` CLI subcommands.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import fitz
from PIL import Image, ImageDraw, ImageFont

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

_TURKISH_FOLD = str.maketrans(
    {
        "ç": "c",
        "Ç": "c",
        "ğ": "g",
        "Ğ": "g",
        "ı": "i",
        "İ": "i",
        "ö": "o",
        "Ö": "o",
        "ş": "s",
        "Ş": "s",
        "ü": "u",
        "Ü": "u",
    }
)

_FIG_MARKER_RE = re.compile(
    r"^\s*%\s*\[\s*FIG-ID\s*:\s*([^|\]]+?)\s*\|\s*BA[SŞ]LIK\s*:\s*([^\]]+?)\s*\]\s*$",
    re.IGNORECASE,
)
_SECTION_CMD_RE = re.compile(r"\\(section|subsection|subsubsection)\*?\{")
_BEGIN_ENV_RE = re.compile(r"\\begin\{(figure\*?|tikzpicture|axis)\}")
_END_ENV_RE = re.compile(r"\\end\{(figure\*?|tikzpicture|axis)\}")
_CAPTION_CMD_RE = re.compile(r"\\caption(?:\[[^\]]*\])?\{")
_LABEL_CMD_RE = re.compile(r"\\label\{([^}]*)\}")
_INCLUDEGRAPHICS_RE = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]*)\}")
_NODE_CMD_RE = re.compile(r"\\node\b")
_LEGEND_CMD_RE = re.compile(r"\\addlegendentry\{")


def _normalize_text(text: str) -> str:
    """Normalize Turkish/Unicode diacritics and whitespace for lexical matching."""
    folded = text.translate(_TURKISH_FOLD)
    decomposed = unicodedata.normalize("NFKD", folded)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", ascii_only.lower()).strip()


def _tokenize(text: str) -> List[str]:
    """Extract normalized alphanumeric tokens from text."""
    norm = _normalize_text(text)
    tokens = re.findall(r"[a-z0-9_-]+", norm)
    return [t for t in tokens if len(t) >= 2 or t.isdigit()]


def _extract_braced_arg(text: str, open_brace_idx: int) -> Tuple[str, int]:
    """Extract balanced `{...}` content starting at `open_brace_idx`."""
    if open_brace_idx < 0 or open_brace_idx >= len(text) or text[open_brace_idx] != "{":
        return "", open_brace_idx
    depth = 0
    idx = open_brace_idx
    n = len(text)
    while idx < n:
        ch = text[idx]
        if ch == "\\" and idx + 1 < n:
            idx += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : idx], idx + 1
        idx += 1
    return text[open_brace_idx + 1 :], n


def _strip_latex_commands(text: str) -> str:
    """Produce a compact human-readable label by unwrapping common LaTeX macros."""
    cleaned = text.replace("\\\\", " ")
    # Unwrap simple formatting commands while keeping argument text
    for _ in range(3):
        cleaned = re.sub(
            r"\\(?:textbf|textit|textrm|textsf|texttt|emph|mathrm|mathbf|mathit|text)\{([^{}]*)\}",
            r"\1",
            cleaned,
        )
    cleaned = cleaned.replace("$", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_node_texts(block_text: str) -> List[str]:
    """Extract readable label texts from TikZ `\\node` and PGFPlots legend entries."""
    labels: List[str] = []
    seen = set()

    for match in _NODE_CMD_RE.finditer(block_text):
        idx = match.end()
        n = len(block_text)
        brace_content: Optional[str] = None
        while idx < n:
            ch = block_text[idx]
            if ch == ";" or ch == "\n" and idx > match.end() + 400:
                break
            if ch == "[":
                # Skip bracketed TikZ options [...] balancing brackets and nested braces
                b_depth = 0
                while idx < n:
                    if block_text[idx] == "\\" and idx + 1 < n:
                        idx += 2
                        continue
                    if block_text[idx] == "[":
                        b_depth += 1
                    elif block_text[idx] == "]":
                        b_depth -= 1
                        if b_depth == 0:
                            idx += 1
                            break
                    idx += 1
                continue
            if ch == "(":
                # Skip coordinate / node name (...)
                p_depth = 0
                while idx < n:
                    if block_text[idx] == "(":
                        p_depth += 1
                    elif block_text[idx] == ")":
                        p_depth -= 1
                        if p_depth == 0:
                            idx += 1
                            break
                    idx += 1
                continue
            if ch == "{":
                brace_content, idx = _extract_braced_arg(block_text, idx)
                break
            idx += 1

        if brace_content is not None:
            cleaned = _strip_latex_commands(brace_content)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                labels.append(cleaned)

    for match in _LEGEND_CMD_RE.finditer(block_text):
        content, _ = _extract_braced_arg(block_text, match.end() - 1)
        cleaned = _strip_latex_commands(content)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            labels.append(cleaned)

    return labels


def _find_preceding_marker(lines: Sequence[str], start_idx_0: int, lookback: int = 6) -> Optional[Tuple[str, str]]:
    """Search up to `lookback` lines above `start_idx_0` for a `% [FIG-ID: ... | BASLIK: ...]` marker."""
    low = max(0, start_idx_0 - lookback)
    for idx in range(start_idx_0 - 1, low - 1, -1):
        line = lines[idx]
        m = _FIG_MARKER_RE.match(line)
        if m:
            return m.group(1).strip(), m.group(2).strip()
        stripped = line.strip()
        if stripped and not stripped.startswith("%") and stripped not in {r"\begin{center}", r"\centering"}:
            break
    return None


def _find_internal_marker(block_lines: Sequence[str]) -> Optional[Tuple[str, str]]:
    """Search early lines inside a `figure` block for an embedded `% [FIG-ID: ...]` marker."""
    for line in block_lines[:10]:
        m = _FIG_MARKER_RE.match(line)
        if m:
            return m.group(1).strip(), m.group(2).strip()
    return None


def _score_tex_figure(entry: Dict[str, Any], query: str) -> float:
    """Compute a deterministic 0-token lexical match score against `query`."""
    q_norm = _normalize_text(query)
    if not q_norm:
        return 0.0
    q_tokens = _tokenize(query)

    fig_id_norm = _normalize_text(entry.get("fig_id", ""))
    baslik_norm = _normalize_text(entry.get("baslik", ""))
    caption_norm = _normalize_text(entry.get("caption", ""))
    label_norm = _normalize_text(entry.get("label", ""))
    section_norm = _normalize_text(
        f"{entry.get('section', '')} {entry.get('subsection', '')}"
    )
    nodes_norm = _normalize_text(" ".join(entry.get("node_texts", [])))

    score = 0.0
    if fig_id_norm and q_norm == fig_id_norm:
        score += 120.0
    elif fig_id_norm and q_norm in fig_id_norm:
        score += 65.0

    if baslik_norm and q_norm in baslik_norm:
        score += 55.0
    if caption_norm and q_norm in caption_norm:
        score += 45.0
    if label_norm and q_norm in label_norm:
        score += 40.0
    if nodes_norm and q_norm in nodes_norm:
        score += 30.0
    if section_norm and q_norm in section_norm:
        score += 20.0

    for tok in q_tokens:
        if fig_id_norm and tok in fig_id_norm:
            score += 25.0
        if baslik_norm and tok in baslik_norm:
            score += 18.0
        if caption_norm and tok in caption_norm:
            score += 14.0
        if label_norm and tok in label_norm:
            score += 12.0
        if nodes_norm and tok in nodes_norm:
            score += 10.0
        if section_norm and tok in section_norm:
            score += 6.0

    return round(score, 2)


def scan_tex_figures(tex_path: str | Path, query: str = "") -> List[Dict[str, Any]]:
    """Stage 1: Locate figures, TikZ diagrams, captions, and node labels in a `.tex` file.

    Args:
        tex_path: Path to the `.tex` source file.
        query: Optional search query (Turkish or ASCII) to rank candidate figures.

    Returns:
        List of figure metadata dictionaries with exact 1-based `(start_line, end_line)`.
    """
    path = Path(tex_path)
    if not path.is_file():
        raise FileNotFoundError(f"TeX file not found: {path}")

    raw_text = path.read_text(encoding="utf-8", errors="replace")
    lines = raw_text.splitlines()
    n_lines = len(lines)

    current_section = ""
    current_subsection = ""
    current_subsubsection = ""

    # Track section state per line so each block gets its nearest preceding heading
    line_sections: List[Tuple[str, str, str]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("%"):
            for m in _SECTION_CMD_RE.finditer(line):
                level = m.group(1)
                title_raw, _ = _extract_braced_arg(line, m.end() - 1)
                title = _strip_latex_commands(title_raw)
                if level == "section":
                    current_section = title
                    current_subsection = ""
                    current_subsubsection = ""
                elif level == "subsection":
                    current_subsection = title
                    current_subsubsection = ""
                elif level == "subsubsection":
                    current_subsubsection = title
        line_sections.append((current_section, current_subsection, current_subsubsection))

    figures: List[Dict[str, Any]] = []
    idx = 0
    while idx < n_lines:
        line = lines[idx]
        if line.lstrip().startswith("%"):
            idx += 1
            continue

        m_begin = _BEGIN_ENV_RE.search(line)
        if not m_begin:
            idx += 1
            continue

        env_name = m_begin.group(1)
        start_idx = idx
        depth = 0
        end_idx = idx

        # Walk forward until matching \end{env_name} closes
        scan_idx = idx
        while scan_idx < n_lines:
            scan_line = lines[scan_idx]
            if not scan_line.lstrip().startswith("%"):
                for bm in _BEGIN_ENV_RE.finditer(scan_line):
                    if bm.group(1) == env_name:
                        depth += 1
                for em in _END_ENV_RE.finditer(scan_line):
                    if em.group(1) == env_name:
                        depth -= 1
                if depth <= 0:
                    end_idx = scan_idx
                    break
            scan_idx += 1
        else:
            end_idx = n_lines - 1

        block_lines = lines[start_idx : end_idx + 1]
        block_text = "\n".join(block_lines)

        marker = _find_preceding_marker(lines, start_idx)
        if marker is None and env_name in {"figure", "figure*"}:
            marker = _find_internal_marker(block_lines)

        caption = ""
        cap_match = _CAPTION_CMD_RE.search(block_text)
        if cap_match:
            cap_raw, _ = _extract_braced_arg(block_text, cap_match.end() - 1)
            caption = _strip_latex_commands(cap_raw)

        label = ""
        lbl_match = _LABEL_CMD_RE.search(block_text)
        if lbl_match:
            label = lbl_match.group(1).strip()

        includegraphics = [m.group(1).strip() for m in _INCLUDEGRAPHICS_RE.finditer(block_text)]
        node_texts = _extract_node_texts(block_text)
        has_tikz = "tikzpicture" in block_text
        has_axis = r"\begin{axis}" in block_text

        start_line = start_idx + 1
        end_line = end_idx + 1
        sec, subsec, subsubsec = line_sections[start_idx]

        fig_id = marker[0] if marker else (label or f"fig-L{start_line}")
        baslik = marker[1] if marker else caption

        entry: Dict[str, Any] = {
            "index": len(figures) + 1,
            "fig_id": fig_id,
            "has_fig_marker": marker is not None,
            "baslik": baslik,
            "env_type": env_name,
            "start_line": start_line,
            "end_line": end_line,
            "line_range": [start_line, end_line],
            "section": sec,
            "subsection": subsec,
            "subsubsection": subsubsec,
            "caption": caption,
            "label": label,
            "node_texts": node_texts,
            "has_tikz": has_tikz,
            "has_axis": has_axis,
            "includegraphics": includegraphics,
            "score": 0.0,
        }
        entry["score"] = _score_tex_figure(entry, query)
        figures.append(entry)

        idx = end_idx + 1

    if query.strip():
        figures.sort(key=lambda item: (-float(item["score"]), int(item["start_line"])))

    return figures


def _rect_to_list(rect: fitz.Rect) -> List[float]:
    return [round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2)]


def _normalize_bbox(rect: fitz.Rect, width: float, height: float) -> List[float]:
    if width <= 0 or height <= 0:
        return [0.0, 0.0, 1.0, 1.0]
    x0 = max(0.0, min(1.0, rect.x0 / width))
    y0 = max(0.0, min(1.0, rect.y0 / height))
    x1 = max(0.0, min(1.0, rect.x1 / width))
    y1 = max(0.0, min(1.0, rect.y1 / height))
    return [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]


def _expand_rect(rect: fitz.Rect, pad: float) -> fitz.Rect:
    return fitz.Rect(rect.x0 - pad, rect.y0 - pad, rect.x1 + pad, rect.y1 + pad)


def _cluster_rects(rects: Sequence[fitz.Rect], pad: float = 18.0) -> List[Tuple[fitz.Rect, List[int]]]:
    """Group nearby bounding boxes into connected spatial clusters."""
    n = len(rects)
    if n == 0:
        return []

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    expanded = [_expand_rect(r, pad) for r in rects]
    for i in range(n):
        ei = expanded[i]
        for j in range(i + 1, n):
            if ei.intersects(expanded[j]):
                union(i, j)

    groups: Dict[int, List[int]] = {}
    for i in range(n):
        root = find(i)
        groups.setdefault(root, []).append(i)

    clusters: List[Tuple[fitz.Rect, List[int]]] = []
    for indices in groups.values():
        merged = fitz.Rect(rects[indices[0]])
        for idx in indices[1:]:
            merged.include_rect(rects[idx])
        clusters.append((merged, indices))

    clusters.sort(key=lambda item: (round(item[0].y0, 1), round(item[0].x0, 1)))
    return clusters


def _check_margin_overflow(
    rect: fitz.Rect, page_rect: fitz.Rect, margin_pt: float, tol: float = 0.5
) -> List[str]:
    """Return list of overflowing sides if `rect` extends outside safe bounds."""
    sides: List[str] = []
    if rect.x0 < (margin_pt - tol):
        sides.append("left")
    if rect.x1 > (page_rect.width - margin_pt + tol):
        sides.append("right")
    if rect.y0 < -tol:
        sides.append("top")
    if rect.y1 > (page_rect.height + tol):
        sides.append("bottom")
    return sides


def scan_pdf_visual_issues(
    pdf_path: str | Path,
    margin_pt: float = 36.0,
    overlap_area_tol: float = 2.0,
) -> Dict[str, Any]:
    """Stage 2: Scan a compiled PDF with PyMuPDF for overlaps, overflows, and figure clusters.

    Args:
        pdf_path: Path to compiled `.pdf`.
        margin_pt: Horizontal safe margin in points (default 36 pt = 0.5 in).
        overlap_area_tol: Minimum pairwise text intersection area in pt^2.

    Returns:
        Dictionary summarizing page-level findings and flattened figure/issue `candidates`.
    """
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF file not found: {path}")

    pages_out: List[Dict[str, Any]] = []
    all_candidates: List[Dict[str, Any]] = []
    total_overlaps = 0
    total_overflows = 0
    issue_pages: List[int] = []

    with fitz.open(str(path)) as doc:
        page_count = len(doc)
        for page_idx in range(page_count):
            page = doc[page_idx]
            page_num = page_idx + 1
            page_rect = page.rect

            # 1. Extract non-empty text spans with block/line identity
            text_dict = page.get_text("dict")
            spans: List[Dict[str, Any]] = []
            for b_idx, block in enumerate(text_dict.get("blocks", [])):
                if block.get("type") != 0:
                    continue
                for l_idx, line in enumerate(block.get("lines", [])):
                    line_id = (b_idx, l_idx)
                    for span in line.get("spans", []):
                        txt = (span.get("text") or "").strip()
                        if not txt:
                            continue
                        bbox = span.get("bbox")
                        if not bbox or len(bbox) != 4:
                            continue
                        rect = fitz.Rect(bbox)
                        if rect.width <= 0.1 or rect.height <= 0.1:
                            continue
                        spans.append(
                            {
                                "text": txt,
                                "rect": rect,
                                "block_idx": b_idx,
                                "line_id": line_id,
                            }
                        )

            # 2. Extract vector drawings, skipping full-page background frames
            drawing_rects: List[fitz.Rect] = []
            for d in page.get_drawings():
                d_rect_raw = d.get("rect")
                if d_rect_raw is None:
                    continue
                d_rect = fitz.Rect(d_rect_raw)
                if d_rect.width <= 0.0 and d_rect.height <= 0.0:
                    continue
                if (
                    d_rect.width >= page_rect.width * 0.97
                    and d_rect.height >= page_rect.height * 0.97
                ):
                    continue
                drawing_rects.append(d_rect)

            # 3. Check margin overflows on text spans and vector drawings
            overflow_items: List[Dict[str, Any]] = []
            for sp in spans:
                sides = _check_margin_overflow(sp["rect"], page_rect, margin_pt)
                if sides:
                    overflow_items.append(
                        {
                            "kind": "text",
                            "text": sp["text"],
                            "bbox": _rect_to_list(sp["rect"]),
                            "sides": sides,
                        }
                    )
            for dr in drawing_rects:
                sides = _check_margin_overflow(dr, page_rect, margin_pt)
                if sides:
                    overflow_items.append(
                        {
                            "kind": "drawing",
                            "text": "",
                            "bbox": _rect_to_list(dr),
                            "sides": sides,
                        }
                    )

            # 4. Pairwise text-bbox intersection check
            overlap_pairs: List[Dict[str, Any]] = []
            num_spans = len(spans)
            for i in range(num_spans):
                sa = spans[i]
                ra = sa["rect"]
                area_a = ra.width * ra.height
                for j in range(i + 1, num_spans):
                    sb = spans[j]
                    rb = sb["rect"]
                    if not ra.intersects(rb):
                        continue
                    inter = ra & rb
                    if inter.is_empty:
                        continue
                    inter_area = inter.width * inter.height
                    if inter_area <= overlap_area_tol:
                        continue

                    # Guard against normal math sub/superscript kerning on the same text line
                    # unless intersection is substantial relative to the smaller span.
                    if sa["line_id"] == sb["line_id"]:
                        min_area = max(0.1, min(area_a, rb.width * rb.height))
                        if (inter_area / min_area) < 0.30 and min(inter.width, inter.height) <= 2.5:
                            continue

                    overlap_pairs.append(
                        {
                            "text_a": sa["text"],
                            "text_b": sb["text"],
                            "bbox_a": _rect_to_list(ra),
                            "bbox_b": _rect_to_list(rb),
                            "inter_bbox": _rect_to_list(inter),
                            "inter_area": round(inter_area, 2),
                        }
                    )

            # 5. Cluster drawings and issue regions into candidate bounding boxes
            raw_clusters = _cluster_rects(drawing_rects, pad=20.0)
            page_clusters: List[Dict[str, Any]] = []
            covered_overlaps = set()

            for c_rect, d_indices in raw_clusters:
                expanded = _expand_rect(c_rect, 16.0)
                region_rect = fitz.Rect(c_rect)
                region_texts: List[str] = []

                for sp in spans:
                    if expanded.intersects(sp["rect"]):
                        region_rect.include_rect(sp["rect"])
                        region_texts.append(sp["text"])

                c_overlaps: List[Dict[str, Any]] = []
                for o_idx, ov in enumerate(overlap_pairs):
                    ov_rect = fitz.Rect(ov["inter_bbox"])
                    if _expand_rect(region_rect, 12.0).intersects(ov_rect):
                        c_overlaps.append(ov)
                        covered_overlaps.add(o_idx)

                c_overflows: List[Dict[str, Any]] = []
                for ovf in overflow_items:
                    ovf_rect = fitz.Rect(ovf["bbox"])
                    if _expand_rect(region_rect, 12.0).intersects(ovf_rect):
                        c_overflows.append(ovf)

                d_count = len(d_indices)
                if d_count >= 2 or c_overlaps or c_overflows:
                    # Clamp region to reasonable display bounds while keeping overflow visible
                    page_clusters.append(
                        {
                            "page": page_num,
                            "bbox": _rect_to_list(region_rect),
                            "norm_bbox": _normalize_bbox(
                                region_rect, page_rect.width, page_rect.height
                            ),
                            "drawings_count": d_count,
                            "overlap_pairs": c_overlaps,
                            "overlap_count": len(c_overlaps),
                            "overflow_count": len(c_overflows),
                            "text_preview": " ".join(region_texts[:25]),
                        }
                    )

            # Fallback: if the page has >= 2 drawings scattered across >20pt that didn't form
            # a >=2 cluster, group all page drawings when no cluster was captured yet.
            if not page_clusters and len(drawing_rects) >= 2:
                merged = fitz.Rect(drawing_rects[0])
                for dr in drawing_rects[1:]:
                    merged.include_rect(dr)
                expanded = _expand_rect(merged, 16.0)
                region_texts = []
                for sp in spans:
                    if expanded.intersects(sp["rect"]):
                        merged.include_rect(sp["rect"])
                        region_texts.append(sp["text"])
                for o_idx, ov in enumerate(overlap_pairs):
                    if _expand_rect(merged, 12.0).intersects(fitz.Rect(ov["inter_bbox"])):
                        covered_overlaps.add(o_idx)
                page_clusters.append(
                    {
                        "page": page_num,
                        "bbox": _rect_to_list(merged),
                        "norm_bbox": _normalize_bbox(
                            merged, page_rect.width, page_rect.height
                        ),
                        "drawings_count": len(drawing_rects),
                        "overlap_pairs": overlap_pairs,
                        "overlap_count": len(overlap_pairs),
                        "overflow_count": len(overflow_items),
                        "text_preview": " ".join(region_texts[:25]),
                    }
                )

            # Also emit standalone clusters for any uncovered text overlaps
            uncovered_rects: List[fitz.Rect] = []
            uncovered_map: List[int] = []
            for o_idx, ov in enumerate(overlap_pairs):
                if o_idx not in covered_overlaps:
                    r = fitz.Rect(ov["bbox_a"])
                    r.include_rect(fitz.Rect(ov["bbox_b"]))
                    uncovered_rects.append(r)
                    uncovered_map.append(o_idx)

            if uncovered_rects:
                for u_rect, u_indices in _cluster_rects(uncovered_rects, pad=24.0):
                    u_overlaps = [overlap_pairs[uncovered_map[i]] for i in u_indices]
                    u_texts = []
                    for ov in u_overlaps:
                        u_texts.extend([ov["text_a"], ov["text_b"]])
                    page_clusters.append(
                        {
                            "page": page_num,
                            "bbox": _rect_to_list(u_rect),
                            "norm_bbox": _normalize_bbox(
                                u_rect, page_rect.width, page_rect.height
                            ),
                            "drawings_count": 0,
                            "overlap_pairs": u_overlaps,
                            "overlap_count": len(u_overlaps),
                            "overflow_count": 0,
                            "text_preview": " ".join(u_texts[:20]),
                        }
                    )

            # If overflow exists on a page without any cluster yet, emit a page-level candidate
            if not page_clusters and overflow_items:
                ovf_union = fitz.Rect(overflow_items[0]["bbox"])
                for ovf in overflow_items[1:]:
                    ovf_union.include_rect(fitz.Rect(ovf["bbox"]))
                page_clusters.append(
                    {
                        "page": page_num,
                        "bbox": _rect_to_list(ovf_union),
                        "norm_bbox": _normalize_bbox(
                            ovf_union, page_rect.width, page_rect.height
                        ),
                        "drawings_count": len(drawing_rects),
                        "overlap_pairs": [],
                        "overlap_count": 0,
                        "overflow_count": len(overflow_items),
                        "text_preview": " ".join(
                            ovf["text"] for ovf in overflow_items if ovf["text"]
                        )[:160],
                    }
                )

            has_issue = bool(overlap_pairs or overflow_items)
            if has_issue:
                issue_pages.append(page_num)
            total_overlaps += len(overlap_pairs)
            total_overflows += len(overflow_items)

            pages_out.append(
                {
                    "page": page_num,
                    "width": round(page_rect.width, 2),
                    "height": round(page_rect.height, 2),
                    "drawings_count": len(drawing_rects),
                    "overlap_pairs": overlap_pairs,
                    "overflow_items": overflow_items,
                    "overflow_count": len(overflow_items),
                    "has_issue": has_issue,
                    "clusters": page_clusters,
                }
            )
            all_candidates.extend(page_clusters)

    return {
        "pdf_path": str(path.resolve()),
        "page_count": page_count,
        "margin_pt": float(margin_pt),
        "total_overlaps": total_overlaps,
        "total_overflows": total_overflows,
        "issue_pages": issue_pages,
        "pages": pages_out,
        "candidates": all_candidates,
    }


def _load_ui_font(size: int) -> ImageFont.ImageFont:
    """Load a crisp sans-serif font with safe fallback across platforms."""
    candidates = [
        "arialbd.ttf",
        "arial.ttf",
        "DejaVuSans-Bold.ttf",
        "DejaVuSans.ttf",
    ]
    for name in candidates:
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _render_pdf_crop(
    page: fitz.Page,
    bbox: Optional[Sequence[float]],
    dpi: int,
    pad_pt: float = 28.0,
) -> Tuple[Image.Image, List[float]]:
    """Render a PDF page or padded bounding box region into an RGB PIL Image."""
    page_rect = page.rect
    if bbox and len(bbox) == 4:
        clip = fitz.Rect(bbox[0] - pad_pt, bbox[1] - pad_pt, bbox[2] + pad_pt, bbox[3] + pad_pt)
        clip = clip & page_rect
        if clip.is_empty or clip.width < 20 or clip.height < 20:
            clip = page_rect
    else:
        clip = page_rect

    zoom = max(72, int(dpi)) / 72.0
    mat = fitz.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=mat, clip=clip, alpha=False)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    return img, _rect_to_list(clip)


def render_numbered_collage(
    pdf_path: str | Path,
    candidates: Sequence[Dict[str, Any]],
    out_png: str | Path,
    dpi: int = 160,
) -> Dict[str, Any]:
    """Stage 3: Stitch cropped PDF candidate regions into a numbered badge collage (`#1`, `#2`, ...).

    Args:
        pdf_path: Path to compiled `.pdf`.
        candidates: Candidate dicts containing at least `page` (1-based) and optional `bbox`.
        out_png: Destination path for the output collage PNG.
        dpi: Rasterization DPI (default 160).

    Returns:
        Dictionary with `out_png`, dimensions, and enriched candidate metadata.
    """
    pdf_file = Path(pdf_path)
    if not pdf_file.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_file}")

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if not candidates:
        placeholder = Image.new("RGB", (640, 140), (248, 250, 252))
        draw = ImageDraw.Draw(placeholder)
        font = _load_ui_font(18)
        draw.text((24, 56), "No figure candidates detected in PDF.", fill=(51, 65, 85), font=font)
        placeholder.save(out_path, format="PNG")
        return {
            "out_png": str(out_path.resolve()),
            "count": 0,
            "width": placeholder.width,
            "height": placeholder.height,
            "candidates": [],
        }

    panels: List[Tuple[Image.Image, Dict[str, Any]]] = []
    badge_font = _load_ui_font(22)
    meta_font = _load_ui_font(15)

    with fitz.open(str(pdf_file)) as doc:
        for idx, cand in enumerate(candidates, start=1):
            page_num = int(cand.get("page", 1))
            if page_num < 1 or page_num > len(doc):
                continue
            page = doc[page_num - 1]
            crop_img, used_clip = _render_pdf_crop(page, cand.get("bbox"), dpi=dpi, pad_pt=28.0)

            # Cap excessively wide single crops so grid layout stays crisp
            max_panel_w = 880
            if crop_img.width > max_panel_w:
                ratio = max_panel_w / float(crop_img.width)
                new_h = max(60, int(crop_img.height * ratio))
                crop_img = crop_img.resize((max_panel_w, new_h), Image.Resampling.LANCZOS)

            header_h = 40
            panel = Image.new("RGB", (crop_img.width + 4, crop_img.height + header_h + 4), (255, 255, 255))
            panel.paste(crop_img, (2, header_h + 2))
            draw = ImageDraw.Draw(panel)

            has_issues = int(cand.get("overlap_count", 0)) > 0 or int(cand.get("overflow_count", 0)) > 0
            bar_color = (185, 28, 28) if has_issues else (30, 41, 59)
            draw.rectangle([2, 2, panel.width - 3, header_h + 1], fill=bar_color)
            draw.rectangle([0, 0, panel.width - 1, panel.height - 1], outline=(100, 116, 139), width=2)

            badge_text = f"#{idx}"
            # High-contrast pill on the left of header bar
            draw.rounded_rectangle([8, 6, 62, header_h - 4], radius=6, fill=(250, 204, 21))
            draw.text((16, 9), badge_text, fill=(15, 23, 42), font=badge_font)

            details: List[str] = [f"p.{page_num}"]
            if int(cand.get("overlap_count", 0)) > 0:
                details.append(f"overlap:{cand['overlap_count']}")
            if int(cand.get("overflow_count", 0)) > 0:
                details.append(f"overflow:{cand['overflow_count']}")
            if int(cand.get("drawings_count", 0)) > 0:
                details.append(f"vec:{cand['drawings_count']}")
            if cand.get("tex_fig_id"):
                details.append(str(cand["tex_fig_id"]))
            info_str = " | ".join(details)
            draw.text((74, 12), info_str, fill=(255, 255, 255), font=meta_font)

            enriched = dict(cand)
            enriched["index"] = idx
            enriched["badge"] = badge_text
            enriched["rendered_clip"] = used_clip
            panels.append((panel, enriched))

    if not panels:
        return render_numbered_collage(pdf_file, [], out_path, dpi=dpi)

    pad_outer = 20
    gap = 18
    cols = 1 if len(panels) <= 2 else 2

    rows_panels: List[List[Tuple[Image.Image, Dict[str, Any]]]] = [
        panels[i : i + cols] for i in range(0, len(panels), cols)
    ]
    row_heights = [max(p.height for p, _ in row) for row in rows_panels]
    col_widths = [0] * cols
    for row in rows_panels:
        for c_idx, (p, _) in enumerate(row):
            col_widths[c_idx] = max(col_widths[c_idx], p.width)

    canvas_w = pad_outer * 2 + sum(col_widths) + gap * (cols - 1)
    canvas_h = pad_outer * 2 + sum(row_heights) + gap * (len(rows_panels) - 1)

    canvas = Image.new("RGB", (canvas_w, canvas_h), (241, 245, 249))
    collage_meta: List[Dict[str, Any]] = []

    y_cursor = pad_outer
    for r_idx, row in enumerate(rows_panels):
        x_cursor = pad_outer
        for c_idx, (panel, enriched) in enumerate(row):
            canvas.paste(panel, (x_cursor, y_cursor))
            enriched["collage_box"] = [
                x_cursor,
                y_cursor,
                x_cursor + panel.width,
                y_cursor + panel.height,
            ]
            collage_meta.append(enriched)
            x_cursor += col_widths[c_idx] + gap
        y_cursor += row_heights[r_idx] + gap

    canvas.save(out_path, format="PNG")
    return {
        "out_png": str(out_path.resolve()),
        "count": len(collage_meta),
        "width": canvas_w,
        "height": canvas_h,
        "candidates": collage_meta,
    }


def _match_tex_to_pdf_candidate(
    tex_fig: Dict[str, Any], pdf_cand: Dict[str, Any]
) -> float:
    """Estimate lexical correlation between a `.tex` figure entry and a PDF cluster."""
    tex_tokens = set(
        _tokenize(
            " ".join(
                [
                    tex_fig.get("caption", ""),
                    tex_fig.get("baslik", ""),
                    " ".join(tex_fig.get("node_texts", [])),
                ]
            )
        )
    )
    pdf_tokens = set(_tokenize(pdf_cand.get("text_preview", "")))
    if not tex_tokens or not pdf_tokens:
        return 0.0
    overlap = len(tex_tokens & pdf_tokens)
    return round(overlap / max(1.0, float(len(tex_tokens))), 3)


def locate_figures_pipeline(
    tex_path: str | Path,
    pdf_path: Optional[str | Path] = None,
    query: str = "",
    work_dir: Optional[str | Path] = None,
    collage_out: Optional[str | Path] = None,
    dpi: int = 160,
    margin_pt: float = 36.0,
) -> Dict[str, Any]:
    """Run Stages 1 -> 3 end-to-end and return unified locator + disambiguation JSON.

    Args:
        tex_path: Path to the target `.tex` source file.
        pdf_path: Optional compiled `.pdf` path; auto-detects `<tex_stem>.pdf` if omitted.
        query: Optional user query for 0-token `.tex` lexical matching.
        work_dir: Optional scratch/staging directory for generated collage PNGs.
        collage_out: Explicit output PNG path for the numbered collage.
        dpi: Collage rasterization DPI.
        margin_pt: PDF safe horizontal margin in points.
    """
    tex_file = Path(tex_path).resolve()
    stage1_figures = scan_tex_figures(tex_file, query=query)

    resolved_pdf: Optional[Path] = None
    if pdf_path:
        candidate_pdf = Path(pdf_path).resolve()
        if candidate_pdf.is_file():
            resolved_pdf = candidate_pdf
    else:
        sibling_pdf = tex_file.with_suffix(".pdf")
        if sibling_pdf.is_file():
            resolved_pdf = sibling_pdf

    stage2_issues: Optional[Dict[str, Any]] = None
    collage_png: Optional[str] = None
    collage_candidates: List[Dict[str, Any]] = []

    if resolved_pdf is not None:
        stage2_issues = scan_pdf_visual_issues(resolved_pdf, margin_pt=margin_pt)
        pdf_candidates = stage2_issues.get("candidates", [])

        # Attach best `.tex` figure hint to each PDF candidate for lightweight model selection
        enriched_candidates: List[Dict[str, Any]] = []
        for cand in pdf_candidates:
            c_copy = dict(cand)
            best_fig = None
            best_corr = 0.0
            for tf in stage1_figures:
                corr = _match_tex_to_pdf_candidate(tf, c_copy)
                if corr > best_corr:
                    best_corr = corr
                    best_fig = tf
            if best_fig is not None:
                c_copy["tex_fig_id"] = best_fig["fig_id"]
                c_copy["tex_line_range"] = best_fig["line_range"]
                c_copy["tex_correlation"] = best_corr
            enriched_candidates.append(c_copy)

        if enriched_candidates:
            if collage_out:
                target_collage = Path(collage_out).resolve()
            elif work_dir:
                target_collage = Path(work_dir).resolve() / f"{tex_file.stem}_collage.png"
            else:
                target_collage = tex_file.parent / f"{tex_file.stem}_collage.png"

            collage_res = render_numbered_collage(
                resolved_pdf, enriched_candidates, target_collage, dpi=dpi
            )
            collage_png = collage_res["out_png"]
            collage_candidates = collage_res["candidates"]

    # Determine disambiguation & selected figure
    selected_figure: Optional[Dict[str, Any]] = None
    needs_disambiguation = False

    if query.strip() and stage1_figures:
        top = stage1_figures[0]
        second_score = float(stage1_figures[1]["score"]) if len(stage1_figures) > 1 else -1.0
        if float(top["score"]) > 0.0 and float(top["score"]) > second_score:
            selected_figure = top
            needs_disambiguation = False
        elif len(stage1_figures) == 1:
            selected_figure = top
            needs_disambiguation = False
        else:
            needs_disambiguation = len(stage1_figures) > 1 or len(collage_candidates) > 1
    else:
        if len(stage1_figures) == 1 and len(collage_candidates) <= 1:
            selected_figure = stage1_figures[0]
            needs_disambiguation = False
        elif len(stage1_figures) > 1 or len(collage_candidates) > 1:
            needs_disambiguation = True
        elif len(stage1_figures) == 1:
            selected_figure = stage1_figures[0]

    return {
        "tex_path": str(tex_file),
        "pdf_path": str(resolved_pdf) if resolved_pdf else None,
        "query": query,
        "stage1_figures": stage1_figures,
        "stage2_issues": stage2_issues,
        "needs_disambiguation": needs_disambiguation,
        "collage_png": collage_png,
        "collage_candidates": collage_candidates,
        "selected_figure": selected_figure,
    }


def render_before_after_png(
    before_pdf: str | Path,
    after_pdf: str | Path,
    page_num: int,
    out_png: str | Path,
    bbox: Optional[Sequence[float]] = None,
    dpi: int = 180,
) -> Dict[str, Any]:
    """Stage 4: Render side-by-side `ONCE / BEFORE` (red) vs `SONRA / AFTER` (green) PNG proof.

    Args:
        before_pdf: Path to the pre-fix `.pdf`.
        after_pdf: Path to the post-fix `.pdf`.
        page_num: 1-based page number to compare.
        out_png: Destination PNG file path.
        bbox: Optional `(x0, y0, x1, y1)` PDF point crop region.
        dpi: Rasterization DPI (default 180).

    Returns:
        Metadata dictionary describing the generated proof PNG.
    """
    b_path = Path(before_pdf)
    a_path = Path(after_pdf)
    if not b_path.is_file():
        raise FileNotFoundError(f"Before PDF not found: {b_path}")
    if not a_path.is_file():
        raise FileNotFoundError(f"After PDF not found: {a_path}")
    if page_num < 1:
        raise ValueError(f"page_num must be >= 1, got {page_num}")

    with fitz.open(str(b_path)) as doc_b, fitz.open(str(a_path)) as doc_a:
        if page_num > len(doc_b) or page_num > len(doc_a):
            raise IndexError(
                f"Requested page {page_num} exceeds PDF bounds "
                f"(before={len(doc_b)}, after={len(doc_a)})."
            )
        img_before, clip_b = _render_pdf_crop(doc_b[page_num - 1], bbox=bbox, dpi=dpi, pad_pt=24.0)
        img_after, clip_a = _render_pdf_crop(doc_a[page_num - 1], bbox=bbox, dpi=dpi, pad_pt=24.0)

    # Normalize heights cleanly if they differ slightly
    target_h = max(img_before.height, img_after.height)
    if img_before.height != target_h:
        padded_b = Image.new("RGB", (img_before.width, target_h), (255, 255, 255))
        padded_b.paste(img_before, (0, 0))
        img_before = padded_b
    if img_after.height != target_h:
        padded_a = Image.new("RGB", (img_after.width, target_h), (255, 255, 255))
        padded_a.paste(img_after, (0, 0))
        img_after = padded_a

    banner_h = 46
    gap = 16
    pad = 16
    total_w = pad * 2 + img_before.width + gap + img_after.width
    total_h = pad * 2 + banner_h + target_h

    canvas = Image.new("RGB", (total_w, total_h), (241, 245, 249))
    draw = ImageDraw.Draw(canvas)
    banner_font = _load_ui_font(22)

    left_x = pad
    right_x = pad + img_before.width + gap
    top_y = pad

    # Left red banner: ONCE / BEFORE
    draw.rectangle([left_x, top_y, left_x + img_before.width - 1, top_y + banner_h - 1], fill=(198, 40, 40))
    draw.text((left_x + 14, top_y + 11), f"ONCE / BEFORE (p.{page_num})", fill=(255, 255, 255), font=banner_font)
    canvas.paste(img_before, (left_x, top_y + banner_h))
    draw.rectangle(
        [left_x, top_y, left_x + img_before.width - 1, top_y + banner_h + target_h - 1],
        outline=(185, 28, 28),
        width=2,
    )

    # Right green banner: SONRA / AFTER
    draw.rectangle([right_x, top_y, right_x + img_after.width - 1, top_y + banner_h - 1], fill=(46, 125, 50))
    draw.text((right_x + 14, top_y + 11), f"SONRA / AFTER (p.{page_num})", fill=(255, 255, 255), font=banner_font)
    canvas.paste(img_after, (right_x, top_y + banner_h))
    draw.rectangle(
        [right_x, top_y, right_x + img_after.width - 1, top_y + banner_h + target_h - 1],
        outline=(21, 128, 61),
        width=2,
    )

    out_path = Path(out_png)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG")

    return {
        "out_png": str(out_path.resolve()),
        "page": page_num,
        "bbox": list(bbox) if bbox else None,
        "rendered_clip_before": clip_b,
        "rendered_clip_after": clip_a,
        "width": total_w,
        "height": total_h,
    }


def _parse_bbox_arg(raw: str) -> Optional[List[float]]:
    if not raw or not raw.strip():
        return None
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"--bbox must have 4 comma-separated floats (x0,y0,x1,y1), got: {raw}")
    return [float(p) for p in parts]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="4-Stage Visual TikZ & Figure Locator and Before/After Proof Renderer."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_locate = subparsers.add_parser(
        "locate",
        help="Run Stage 1 (.tex) + Stage 2 (PDF bbox) + Stage 3 (numbered collage) pipeline.",
    )
    p_locate.add_argument("--tex", required=True, help="Path to .tex source file.")
    p_locate.add_argument("--pdf", default="", help="Optional path to compiled .pdf file.")
    p_locate.add_argument("--query", default="", help="Optional lexical query to locate a specific figure.")
    p_locate.add_argument("--collage-out", default="", help="Output PNG path for numbered collage.")
    p_locate.add_argument("--work-dir", default="", help="Working directory for intermediate artifacts.")
    p_locate.add_argument("--margin-pt", type=float, default=36.0, help="Safe horizontal margin in points.")
    p_locate.add_argument("--dpi", type=int, default=160, help="Rasterization DPI for collage.")
    p_locate.add_argument("--json", action="store_true", help="Emit full JSON output.")

    p_compare = subparsers.add_parser(
        "compare",
        help="Stage 4: Render side-by-side ONCE / BEFORE vs SONRA / AFTER PNG proof.",
    )
    p_compare.add_argument("--before-pdf", required=True, help="Path to pre-fix PDF.")
    p_compare.add_argument("--after-pdf", required=True, help="Path to post-fix PDF.")
    p_compare.add_argument("--page", required=True, type=int, help="1-based page number to render.")
    p_compare.add_argument("--out", required=True, help="Output PNG path.")
    p_compare.add_argument("--bbox", default="", help="Optional crop bbox 'x0,y0,x1,y1' in PDF points.")
    p_compare.add_argument("--dpi", type=int, default=180, help="Rasterization DPI.")
    p_compare.add_argument("--json", action="store_true", help="Emit JSON metadata.")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "locate":
        result = locate_figures_pipeline(
            tex_path=args.tex,
            pdf_path=args.pdf or None,
            query=args.query,
            work_dir=args.work_dir or None,
            collage_out=args.collage_out or None,
            dpi=args.dpi,
            margin_pt=args.margin_pt,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            s1 = result["stage1_figures"]
            s2 = result["stage2_issues"] or {}
            print(
                f"TeX figures: {len(s1)} | PDF overlaps: {s2.get('total_overlaps', 0)} | "
                f"PDF overflows: {s2.get('total_overflows', 0)} | "
                f"Disambiguation: {result['needs_disambiguation']}"
            )
            if result["collage_png"]:
                print(f"Collage PNG: {result['collage_png']}")
        return 0

    if args.command == "compare":
        bbox = _parse_bbox_arg(args.bbox)
        result = render_before_after_png(
            before_pdf=args.before_pdf,
            after_pdf=args.after_pdf,
            page_num=args.page,
            out_png=args.out,
            bbox=bbox,
            dpi=args.dpi,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"Before/After PNG saved: {result['out_png']}")
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
