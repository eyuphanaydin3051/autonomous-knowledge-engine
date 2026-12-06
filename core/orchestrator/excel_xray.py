#!/usr/bin/env python3
"""Evidence-Based Excel X-Ray, Audit & Staging Repair CLI (Faz 6C).

Provides a 0-token openpyxl structural X-Ray (`extract_xray`) and an
audit-first, staging-isolated repair pipeline (`audit_workbook`) with an
independent Python formula evaluator and optional Windows Excel COM
`CalculateFull` verification.

Subcommands:
- `xray`: Inspect workbook sheets, formulas, cached values, error tokens,
  precedents, and reverse dependents graph without modifying any file.
- `audit`: Verify formula cells against Python evaluation, error tokens,
  missing-range heuristics, column/row formula consistency, and optional
  expected formula. Enforces a strict 3-verdict output:
    1. `BUG_CONFIRMED` -> stages a surgical fix under
       `<workspace>/.agent/staging/excel_<ts>/`, runs optional Excel COM
       recalculation, writes `_Excel_Diff_Raporu.md` + `manifest.json`
       (`ready_for_approval`), and returns approval buttons. Never modifies
       the original file.
    2. `NO_BUG_FOUND` -> returns verification evidence without touching or
       staging any file.
    3. `AMBIGUOUS` -> returns candidate options for user decision without
       modifying or staging any file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import openpyxl
from openpyxl.utils import column_index_from_string, get_column_letter

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

EXCEL_EXTENSIONS = {".xlsx", ".xlsm"}
ERROR_TOKENS: Tuple[str, ...] = (
    "#REF!",
    "#DIV/0!",
    "#VALUE!",
    "#NAME?",
    "#N/A",
    "#NUM!",
    "#NULL!",
    "#SPILL!",
    "#CALC!",
)
AGGREGATE_FUNCTIONS = ("SUM", "AVERAGE", "MIN", "MAX", "COUNT", "PRODUCT")
NUMERIC_TOLERANCE = 1e-6
MAX_RANGE_EXPANSION = 10000

APPROVAL_BUTTONS = ["[✅ Dosyayı Güncelle]", "[❌ İptal]"]

_CELL_COORD_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d{1,7})$")
_REF_TOKEN_RE = re.compile(
    r"(?:(?:'((?:[^']|'')+)'|([A-Za-z0-9_.\u0080-\uffff]+))!)?"
    r"(\$?[A-Za-z]{1,3}\$?\d{1,7}(?::\$?[A-Za-z]{1,3}\$?\d{1,7})?)"
    r"(?!\s*\()"
)
_STRING_LITERAL_RE = re.compile(r'"(?:[^"]|"")*"')
_ERROR_TOKEN_RE = re.compile(
    r"#(?:REF!|DIV/0!|VALUE!|NAME\?|N/A|NUM!|NULL!|SPILL!|CALC!)",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts_slug() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and not math.isnan(float(val))


def _is_formula(val: Any) -> bool:
    return isinstance(val, str) and val.startswith("=")


def _strip_string_literals(formula: str) -> str:
    """Replace double-quoted string literals with equal-length spaces."""
    return _STRING_LITERAL_RE.sub(lambda m: " " * len(m.group(0)), formula)


def _detect_error_tokens(val: Any, check_formula_strings: bool = True) -> List[str]:
    """Return canonical Excel error tokens found in a cell value or formula."""
    if not isinstance(val, str):
        return []
    text = _strip_string_literals(val) if (check_formula_strings and val.startswith("=")) else val
    found: List[str] = []
    for match in _ERROR_TOKEN_RE.finditer(text):
        tok = match.group(0).upper()
        if tok not in found:
            found.append(tok)
    return found


def _valid_col_row(col_letters: str, row_num: int) -> bool:
    if row_num < 1 or row_num > 1048576:
        return False
    try:
        col_idx = column_index_from_string(col_letters.upper())
    except ValueError:
        return False
    return 1 <= col_idx <= 16384


def _parse_single_coord(coord: str) -> Optional[Tuple[int, int, str, bool, bool]]:
    """Parse `$A$1` -> `(row, col_idx, 'A1', col_abs, row_abs)`."""
    s = coord.strip()
    m = _CELL_COORD_RE.fullmatch(s)
    if not m:
        return None
    col_letters = m.group(1).upper()
    row_num = int(m.group(2))
    if not _valid_col_row(col_letters, row_num):
        return None
    col_abs = s.startswith("$")
    dollar_after_col = "$" in s[len(col_letters) + (1 if col_abs else 0) :]
    col_idx = column_index_from_string(col_letters)
    return row_num, col_idx, f"{col_letters}{row_num}", col_abs, dollar_after_col


def _resolve_sheet_name(raw_sheet: Optional[str], default_sheet: str, sheet_names: Sequence[str]) -> Optional[str]:
    if not raw_sheet:
        return default_sheet
    if raw_sheet in sheet_names:
        return raw_sheet
    lower_map = {name.lower(): name for name in sheet_names}
    return lower_map.get(raw_sheet.lower())


def _split_sheet_and_cell(cell_spec: str, default_sheet: str, sheet_names: Sequence[str]) -> Tuple[Optional[str], str]:
    spec = cell_spec.strip()
    if "!" in spec:
        sheet_part, coord_part = spec.rsplit("!", 1)
        sheet_part = sheet_part.strip()
        if sheet_part.startswith("'") and sheet_part.endswith("'") and len(sheet_part) >= 2:
            sheet_part = sheet_part[1:-1].replace("''", "'")
        resolved = _resolve_sheet_name(sheet_part, default_sheet, sheet_names)
        return resolved, coord_part.strip()
    return _resolve_sheet_name(default_sheet, default_sheet, sheet_names), spec


def _cell_key(sheet: str, coord: str) -> str:
    return f"{sheet}!{coord}"


def _format_sheet_prefix(sheet: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_.]+", sheet):
        return f"{sheet}!"
    escaped = sheet.replace("'", "''")
    return f"'{escaped}'!"


def _expand_range_coords(start_coord: str, end_coord: str) -> Optional[List[str]]:
    p1 = _parse_single_coord(start_coord)
    p2 = _parse_single_coord(end_coord)
    if not p1 or not p2:
        return None
    r1, c1, _, _, _ = p1
    r2, c2, _, _, _ = p2
    r_lo, r_hi = min(r1, r2), max(r1, r2)
    c_lo, c_hi = min(c1, c2), max(c1, c2)
    total = (r_hi - r_lo + 1) * (c_hi - c_lo + 1)
    if total > MAX_RANGE_EXPANSION:
        return None
    coords: List[str] = []
    for r in range(r_lo, r_hi + 1):
        for c in range(c_lo, c_hi + 1):
            coords.append(f"{get_column_letter(c)}{r}")
    return coords


def _parse_formula_precedents(
    formula: str,
    current_sheet: str,
    sheet_names: Sequence[str],
    wb_val: openpyxl.Workbook,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Extract structured precedents and expanded cell keys from a formula."""
    masked = _strip_string_literals(formula)
    precedents: List[Dict[str, Any]] = []
    expanded_keys: List[str] = []
    seen_refs: Set[str] = set()
    seen_keys: Set[str] = set()

    for match in _REF_TOKEN_RE.finditer(masked):
        quoted_sheet, plain_sheet, ref_body = match.group(1), match.group(2), match.group(3)
        raw_sheet = quoted_sheet.replace("''", "'") if quoted_sheet is not None else plain_sheet
        target_sheet = _resolve_sheet_name(raw_sheet, current_sheet, sheet_names)

        if ":" in ref_body:
            left_raw, right_raw = ref_body.split(":", 1)
            p_left = _parse_single_coord(left_raw)
            p_right = _parse_single_coord(right_raw)
            if not p_left or not p_right:
                continue
            norm_ref = f"{p_left[2]}:{p_right[2]}"
            display_ref = f"{target_sheet}!{norm_ref}" if (raw_sheet and target_sheet) else norm_ref
            if display_ref in seen_refs:
                continue
            seen_refs.add(display_ref)

            entry: Dict[str, Any] = {
                "ref": display_ref,
                "sheet": target_sheet or raw_sheet or current_sheet,
                "kind": "range",
                "range": norm_ref,
            }
            if target_sheet and target_sheet in wb_val.sheetnames:
                coords = _expand_range_coords(p_left[2], p_right[2])
                if coords is not None:
                    ws_val = wb_val[target_sheet]
                    vals = [ws_val[c].value for c in coords]
                    entry["cell_count"] = len(coords)
                    entry["values"] = vals[:50]
                    if len(vals) > 50:
                        entry["values_truncated"] = True
                    for c in coords:
                        k = _cell_key(target_sheet, c)
                        if k not in seen_keys:
                            seen_keys.add(k)
                            expanded_keys.append(k)
                else:
                    entry["range_truncated"] = True
            precedents.append(entry)
        else:
            p_cell = _parse_single_coord(ref_body)
            if not p_cell:
                continue
            norm_coord = p_cell[2]
            display_ref = f"{target_sheet}!{norm_coord}" if (raw_sheet and target_sheet) else norm_coord
            if display_ref in seen_refs:
                continue
            seen_refs.add(display_ref)

            val = None
            if target_sheet and target_sheet in wb_val.sheetnames:
                val = wb_val[target_sheet][norm_coord].value
                k = _cell_key(target_sheet, norm_coord)
                if k not in seen_keys:
                    seen_keys.add(k)
                    expanded_keys.append(k)

            precedents.append(
                {
                    "ref": display_ref,
                    "sheet": target_sheet or raw_sheet or current_sheet,
                    "kind": "cell",
                    "cell": norm_coord,
                    "cached_value": val,
                }
            )

    return precedents, expanded_keys


def _build_workbook_graph(
    wb_formula: openpyxl.Workbook,
    wb_val: openpyxl.Workbook,
) -> Dict[str, Any]:
    """Scan all sheets once to collect formulas, errors, precedents, and reverse dependents."""
    sheet_names = list(wb_formula.sheetnames)
    cells_by_key: Dict[str, Dict[str, Any]] = {}
    dependents_map: Dict[str, List[str]] = {}
    error_cells: List[str] = []
    formula_keys: List[str] = []

    for sname in sheet_names:
        ws_f = wb_formula[sname]
        ws_v = wb_val[sname] if sname in wb_val.sheetnames else ws_f

        max_r = ws_f.max_row or 0
        max_c = ws_f.max_column or 0
        for r in range(1, max_r + 1):
            for c in range(1, max_c + 1):
                cell_f = ws_f.cell(row=r, column=c)
                raw_val = cell_f.value
                cached_val = ws_v.cell(row=r, column=c).value
                is_f = _is_formula(raw_val)

                err_tokens: List[str] = []
                for tok in _detect_error_tokens(raw_val, check_formula_strings=True):
                    if tok not in err_tokens:
                        err_tokens.append(tok)
                for tok in _detect_error_tokens(cached_val, check_formula_strings=False):
                    if tok not in err_tokens:
                        err_tokens.append(tok)

                if not is_f and not err_tokens:
                    continue

                coord = f"{get_column_letter(c)}{r}"
                key = _cell_key(sname, coord)

                if is_f:
                    precedents, expanded_keys = _parse_formula_precedents(
                        str(raw_val), sname, sheet_names, wb_val
                    )
                    formula_keys.append(key)
                else:
                    precedents, expanded_keys = [], []

                for dep_target in expanded_keys:
                    dependents_map.setdefault(dep_target, []).append(key)

                if err_tokens:
                    error_cells.append(key)

                cells_by_key[key] = {
                    "address": key,
                    "sheet": sname,
                    "cell": coord,
                    "row": r,
                    "col": c,
                    "is_formula": is_f,
                    "formula": str(raw_val) if is_f else None,
                    "raw_value": raw_val,
                    "cached_value": cached_val,
                    "data_type": cell_f.data_type,
                    "error_tokens": err_tokens,
                    "precedents": precedents,
                    "precedent_cells": expanded_keys,
                }

    for k in list(dependents_map.keys()):
        dependents_map[k] = sorted(set(dependents_map[k]))

    for info in cells_by_key.values():
        info["dependents"] = dependents_map.get(info["address"], [])

    return {
        "sheet_names": sheet_names,
        "cells_by_key": cells_by_key,
        "dependents_map": dependents_map,
        "error_cells": error_cells,
        "formula_keys": formula_keys,
    }


def _describe_single_cell(
    wb_formula: openpyxl.Workbook,
    wb_val: openpyxl.Workbook,
    graph: Dict[str, Any],
    sheet_name: str,
    coord: str,
) -> Dict[str, Any]:
    """Return full X-ray record for a specific cell, even if non-formula."""
    key = _cell_key(sheet_name, coord)
    if key in graph["cells_by_key"]:
        return dict(graph["cells_by_key"][key])

    ws_f = wb_formula[sheet_name]
    ws_v = wb_val[sheet_name] if sheet_name in wb_val.sheetnames else ws_f
    parsed = _parse_single_coord(coord)
    if not parsed:
        raise ValueError(f"Invalid cell coordinate: {coord}")
    row_num, col_idx, norm_coord, _, _ = parsed
    cell_f = ws_f.cell(row=row_num, column=col_idx)
    raw_val = cell_f.value
    cached_val = ws_v.cell(row=row_num, column=col_idx).value
    return {
        "address": _cell_key(sheet_name, norm_coord),
        "sheet": sheet_name,
        "cell": norm_coord,
        "row": row_num,
        "col": col_idx,
        "is_formula": False,
        "formula": None,
        "raw_value": raw_val,
        "cached_value": cached_val,
        "data_type": cell_f.data_type,
        "error_tokens": _detect_error_tokens(cached_val, check_formula_strings=False),
        "precedents": [],
        "precedent_cells": [],
        "dependents": graph["dependents_map"].get(_cell_key(sheet_name, norm_coord), []),
    }


def extract_xray(
    xlsx_path: str | Path,
    sheet: str = "",
    cell: str = "",
    limit: int = 80,
) -> Dict[str, Any]:
    """0-token openpyxl structural X-Ray of formulas, cached values, precedents & dependents."""
    path = Path(xlsx_path).resolve()
    if not path.is_file():
        return {"ok": False, "error": f"File not found: {path}"}
    if path.suffix.lower() not in EXCEL_EXTENSIONS:
        return {"ok": False, "error": f"Unsupported Excel extension: {path.suffix}"}

    wb_formula = None
    wb_val = None
    try:
        wb_formula = openpyxl.load_workbook(str(path), data_only=False)
        wb_val = openpyxl.load_workbook(str(path), data_only=True)
        sheet_names = list(wb_formula.sheetnames)
        active_sheet = wb_formula.active.title if wb_formula.active else (sheet_names[0] if sheet_names else "")

        resolved_sheet: Optional[str] = None
        if sheet:
            resolved_sheet = _resolve_sheet_name(sheet, active_sheet, sheet_names)
            if not resolved_sheet:
                return {
                    "ok": False,
                    "error": f"Sheet not found: {sheet}",
                    "sheet_names": sheet_names,
                }

        graph = _build_workbook_graph(wb_formula, wb_val)
        returned_cells: List[Dict[str, Any]] = []
        total_matching = 0
        truncated = False
        norm_target_cell: Optional[str] = None

        if cell:
            target_sheet_name, raw_coord = _split_sheet_and_cell(
                cell, resolved_sheet or active_sheet, sheet_names
            )
            if not target_sheet_name or target_sheet_name not in sheet_names:
                return {
                    "ok": False,
                    "error": f"Target sheet not found for cell '{cell}'",
                    "sheet_names": sheet_names,
                }
            parsed = _parse_single_coord(raw_coord)
            if not parsed:
                return {"ok": False, "error": f"Invalid cell coordinate: {cell}"}
            norm_target_cell = parsed[2]
            resolved_sheet = target_sheet_name
            info = _describe_single_cell(wb_formula, wb_val, graph, target_sheet_name, norm_target_cell)
            returned_cells = [info]
            total_matching = 1
        else:
            all_items = list(graph["cells_by_key"].values())
            if resolved_sheet:
                all_items = [item for item in all_items if item["sheet"] == resolved_sheet]
            total_matching = len(all_items)
            safe_limit = max(1, int(limit)) if limit else 80
            if total_matching > safe_limit:
                truncated = True
                returned_cells = all_items[:safe_limit]
            else:
                returned_cells = all_items

        dep_graph_subset = {
            c["address"]: c["dependents"]
            for c in returned_cells
            if c.get("dependents")
        }

        return {
            "ok": True,
            "file": str(path),
            "file_name": path.name,
            "sheet_names": sheet_names,
            "active_sheet": active_sheet,
            "target_sheet": resolved_sheet,
            "target_cell": norm_target_cell,
            "total_formula_or_error_cells": total_matching,
            "returned_count": len(returned_cells),
            "truncated": truncated,
            "error_cells": graph["error_cells"],
            "cells": returned_cells,
            "dependents_graph": dep_graph_subset,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to inspect workbook: {exc}"}
    finally:
        if wb_formula is not None:
            try:
                wb_formula.close()
            except Exception:
                pass
        if wb_val is not None:
            try:
                wb_val.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Independent Pure-Python Excel Formula Evaluator
# ---------------------------------------------------------------------------


class _FormulaEvalError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class _FormulaUnsupported(Exception):
    pass


_EXPR_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(?P<ERR>#(?:REF!|DIV/0!|VALUE!|NAME\?|N/A|NUM!|NULL!|SPILL!|CALC!))"
    r"|(?P<STR>\"(?:[^\"]|\"\")*\")"
    r"|(?P<SHEET_REF>(?:'(?:[^']|'')+'|[A-Za-z0-9_.\u0080-\uffff]+)!\$?[A-Za-z]{1,3}\$?\d{1,7}(?::\$?[A-Za-z]{1,3}\$?\d{1,7})?)"
    r"|(?P<RANGE>\$?[A-Za-z]{1,3}\$?\d{1,7}:\$?[A-Za-z]{1,3}\$?\d{1,7})"
    r"|(?P<FUNC>[A-Za-z_][A-Za-z0-9_.]*(?=\s*\())"
    r"|(?P<CELL>\$?[A-Za-z]{1,3}\$?\d{1,7})"
    r"|(?P<NUM>(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?%?)"
    r"|(?P<BOOL>TRUE|FALSE)\b"
    r"|(?P<OP>[+\-*/^(),])"
    r"|(?P<IDENT>[A-Za-z_][A-Za-z0-9_.]*)"
    r")",
    re.IGNORECASE,
)


def _tokenize_formula(expr: str) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    pos = 0
    n = len(expr)
    while pos < n:
        if expr[pos].isspace():
            pos += 1
            continue
        m = _EXPR_TOKEN_RE.match(expr, pos)
        if not m:
            raise _FormulaUnsupported(f"Unsupported syntax near: {expr[pos : pos + 16]}")
        kind = m.lastgroup or ""
        val = m.group(kind)
        tokens.append((kind, val))
        pos = m.end()
    return tokens


class _ExcelEvaluator:
    """Deterministic pure-Python evaluator for standard Excel formulas."""

    def __init__(self, wb_formula: openpyxl.Workbook, wb_val: openpyxl.Workbook) -> None:
        self.wb_formula = wb_formula
        self.wb_val = wb_val
        self.sheet_names = list(wb_formula.sheetnames)
        self._visiting: Set[str] = set()

    def _get_cell_numeric_or_value(self, sheet: str, coord: str, prefer_cached: bool = True) -> Any:
        if sheet not in self.wb_formula.sheetnames:
            raise _FormulaEvalError("#REF!", f"Missing sheet: {sheet}")
        parsed = _parse_single_coord(coord)
        if not parsed:
            raise _FormulaEvalError("#REF!", f"Invalid cell: {coord}")
        norm_coord = parsed[2]
        key = _cell_key(sheet, norm_coord)

        ws_v = self.wb_val[sheet] if sheet in self.wb_val.sheetnames else self.wb_formula[sheet]
        ws_f = self.wb_formula[sheet]
        cached = ws_v[norm_coord].value
        raw = ws_f[norm_coord].value

        errs = _detect_error_tokens(cached, check_formula_strings=False)
        if errs:
            raise _FormulaEvalError(errs[0], f"Precedent {key} holds error {errs[0]}")

        if prefer_cached and cached is not None:
            return cached

        if _is_formula(raw):
            if key in self._visiting:
                raise _FormulaEvalError("#REF!", f"Circular reference at {key}")
            res = self.evaluate_cell(sheet, norm_coord)
            if res["status"] == "ok":
                return res["value"]
            if res["status"] == "error":
                raise _FormulaEvalError(res["error_token"], res.get("detail", ""))
            raise _FormulaUnsupported(res.get("detail", "Unsupported precedent formula"))

        return raw

    def _resolve_ref_values(self, ref_token: str, current_sheet: str) -> List[Any]:
        if "!" in ref_token:
            sheet_part, body = ref_token.rsplit("!", 1)
            if sheet_part.startswith("'") and sheet_part.endswith("'") and len(sheet_part) >= 2:
                sheet_part = sheet_part[1:-1].replace("''", "'")
            target_sheet = _resolve_sheet_name(sheet_part, current_sheet, self.sheet_names)
            if not target_sheet:
                raise _FormulaEvalError("#REF!", f"Unknown sheet: {sheet_part}")
        else:
            target_sheet = current_sheet
            body = ref_token

        if ":" in body:
            left, right = body.split(":", 1)
            p_l = _parse_single_coord(left)
            p_r = _parse_single_coord(right)
            if not p_l or not p_r:
                raise _FormulaEvalError("#REF!", f"Invalid range: {ref_token}")
            coords = _expand_range_coords(p_l[2], p_r[2])
            if coords is None:
                raise _FormulaUnsupported("Range exceeds evaluation cap")
            return [self._get_cell_numeric_or_value(target_sheet, c, prefer_cached=True) for c in coords]
        p_c = _parse_single_coord(body)
        if not p_c:
            raise _FormulaEvalError("#REF!", f"Invalid cell ref: {ref_token}")
        return [self._get_cell_numeric_or_value(target_sheet, p_c[2], prefer_cached=True)]

    @staticmethod
    def _to_float(val: Any) -> float:
        if val is None or val == "":
            return 0.0
        if isinstance(val, bool):
            return 1.0 if val else 0.0
        if _is_number(val):
            return float(val)
        if isinstance(val, str):
            errs = _detect_error_tokens(val, check_formula_strings=False)
            if errs:
                raise _FormulaEvalError(errs[0], f"Error token in cell: {errs[0]}")
            try:
                return float(val.strip())
            except ValueError as exc:
                raise _FormulaEvalError("#VALUE!", f"Non-numeric string '{val}' in arithmetic") from exc
        raise _FormulaEvalError("#VALUE!", f"Unsupported operand type: {type(val).__name__}")

    def evaluate_formula(self, formula: str, sheet: str) -> Dict[str, Any]:
        """Evaluate an Excel formula string in the context of `sheet`."""
        if not _is_formula(formula):
            return {"status": "not_formula", "value": formula}

        errs = _detect_error_tokens(formula, check_formula_strings=True)
        if errs:
            return {"status": "error", "error_token": errs[0], "detail": f"Error token {errs[0]} in formula"}

        expr = formula[1:].strip()
        if not expr:
            return {"status": "error", "error_token": "#VALUE!", "detail": "Empty formula"}

        try:
            tokens = _tokenize_formula(expr)
        except _FormulaUnsupported as exc:
            return {"status": "unsupported", "detail": str(exc)}

        idx = 0
        n = len(tokens)

        def peek() -> Optional[Tuple[str, str]]:
            return tokens[idx] if idx < n else None

        def consume() -> Tuple[str, str]:
            nonlocal idx
            tok = tokens[idx]
            idx += 1
            return tok

        def parse_expr() -> Any:
            left = parse_term()
            while (tok := peek()) is not None and tok[0] == "OP" and tok[1] in ("+", "-"):
                op = consume()[1]
                right = parse_term()
                lv = self._to_float(left)
                rv = self._to_float(right)
                left = (lv + rv) if op == "+" else (lv - rv)
            return left

        def parse_term() -> Any:
            left = parse_power()
            while (tok := peek()) is not None and tok[0] == "OP" and tok[1] in ("*", "/"):
                op = consume()[1]
                right = parse_power()
                lv = self._to_float(left)
                rv = self._to_float(right)
                if op == "*":
                    left = lv * rv
                else:
                    if rv == 0.0:
                        raise _FormulaEvalError("#DIV/0!", "Division by zero evaluated in Python")
                    left = lv / rv
            return left

        def parse_power() -> Any:
            base = parse_unary()
            if (tok := peek()) is not None and tok[0] == "OP" and tok[1] == "^":
                consume()
                exp = parse_power()
                bv = self._to_float(base)
                ev = self._to_float(exp)
                try:
                    res = math.pow(bv, ev)
                except ValueError as exc:
                    raise _FormulaEvalError("#NUM!", f"Invalid power {bv}^{ev}") from exc
                except OverflowError as exc:
                    raise _FormulaEvalError("#NUM!", "Numeric overflow") from exc
                if not math.isfinite(res):
                    raise _FormulaEvalError("#NUM!", "Non-finite power result")
                return res
            return base

        def parse_unary() -> Any:
            tok = peek()
            if tok is not None and tok[0] == "OP" and tok[1] in ("+", "-"):
                op = consume()[1]
                val = parse_unary()
                fv = self._to_float(val)
                return fv if op == "+" else -fv
            return parse_primary()

        def parse_func_arg_values() -> List[Any]:
            tok = peek()
            if tok is not None and tok[0] in ("RANGE", "SHEET_REF") and ":" in tok[1]:
                # If followed immediately by ',', ')', it's a pure range argument.
                if idx + 1 >= n or (tokens[idx + 1][0] == "OP" and tokens[idx + 1][1] in (",", ")")):
                    ref_tok = consume()[1]
                    return self._resolve_ref_values(ref_tok, sheet)
                raise _FormulaUnsupported("Range inside compound expression")
            return [parse_expr()]

        def collect_numeric_args(args_lists: List[List[Any]]) -> List[float]:
            nums: List[float] = []
            for lst in args_lists:
                for item in lst:
                    if item is None or isinstance(item, bool):
                        continue
                    if isinstance(item, str):
                        item_errs = _detect_error_tokens(item, check_formula_strings=False)
                        if item_errs:
                            raise _FormulaEvalError(item_errs[0], f"Error in range: {item_errs[0]}")
                        continue
                    if _is_number(item):
                        nums.append(float(item))
            return nums

        def parse_primary() -> Any:
            tok = peek()
            if tok is None:
                raise _FormulaUnsupported("Unexpected end of formula")
            kind, val = tok

            if kind == "ERR":
                consume()
                raise _FormulaEvalError(val.upper(), f"Error literal {val}")
            if kind == "NUM":
                consume()
                if val.endswith("%"):
                    return float(val[:-1]) / 100.0
                return float(val)
            if kind == "BOOL":
                consume()
                return 1.0 if val.upper() == "TRUE" else 0.0
            if kind == "STR":
                consume()
                inner = val[1:-1].replace('""', '"')
                return inner
            if kind in ("CELL", "SHEET_REF"):
                if ":" in val:
                    raise _FormulaUnsupported("Standalone range outside function")
                consume()
                vals = self._resolve_ref_values(val, sheet)
                return vals[0]
            if kind == "RANGE":
                raise _FormulaUnsupported("Standalone range outside function")
            if kind == "OP" and val == "(":
                consume()
                inner = parse_expr()
                closing = peek()
                if closing is None or closing != ("OP", ")"):
                    raise _FormulaUnsupported("Missing closing parenthesis")
                consume()
                return inner
            if kind == "FUNC":
                fname = consume()[1].upper()
                if peek() != ("OP", "("):
                    raise _FormulaUnsupported(f"Expected '(' after function {fname}")
                consume()

                if fname == "IFERROR":
                    if peek() == ("OP", ")"):
                        raise _FormulaUnsupported("IFERROR requires 2 arguments")
                    try:
                        primary_val = parse_expr()
                        has_err = False
                    except _FormulaEvalError:
                        primary_val = None
                        has_err = True
                        # Skip remaining tokens of first arg if error occurred mid-parse
                        depth = 0
                        while (t := peek()) is not None:
                            if t == ("OP", "("):
                                depth += 1
                            elif t == ("OP", ")"):
                                if depth == 0:
                                    break
                                depth -= 1
                            elif t == ("OP", ",") and depth == 0:
                                break
                            consume()
                    if peek() != ("OP", ","):
                        raise _FormulaUnsupported("IFERROR requires 2 arguments")
                    consume()
                    fallback_val = parse_expr()
                    if peek() != ("OP", ")"):
                        raise _FormulaUnsupported("Expected ')' after IFERROR")
                    consume()
                    return fallback_val if has_err else primary_val

                arg_lists: List[List[Any]] = []
                if peek() != ("OP", ")"):
                    while True:
                        arg_lists.append(parse_func_arg_values())
                        if peek() == ("OP", ","):
                            consume()
                            continue
                        break
                if peek() != ("OP", ")"):
                    raise _FormulaUnsupported(f"Expected ')' after {fname} arguments")
                consume()

                if fname == "SUM":
                    return float(sum(collect_numeric_args(arg_lists)))
                if fname == "AVERAGE":
                    nums = collect_numeric_args(arg_lists)
                    if not nums:
                        raise _FormulaEvalError("#DIV/0!", "AVERAGE over empty numeric set")
                    return float(sum(nums) / len(nums))
                if fname == "MIN":
                    nums = collect_numeric_args(arg_lists)
                    return float(min(nums)) if nums else 0.0
                if fname == "MAX":
                    nums = collect_numeric_args(arg_lists)
                    return float(max(nums)) if nums else 0.0
                if fname == "COUNT":
                    return float(len(collect_numeric_args(arg_lists)))
                if fname == "PRODUCT":
                    nums = collect_numeric_args(arg_lists)
                    if not nums:
                        return 0.0
                    prod = 1.0
                    for x in nums:
                        prod *= x
                    return prod
                if fname == "ABS":
                    if len(arg_lists) != 1 or len(arg_lists[0]) != 1:
                        raise _FormulaUnsupported("ABS expects 1 scalar argument")
                    return abs(self._to_float(arg_lists[0][0]))
                if fname == "SQRT":
                    if len(arg_lists) != 1 or len(arg_lists[0]) != 1:
                        raise _FormulaUnsupported("SQRT expects 1 scalar argument")
                    x = self._to_float(arg_lists[0][0])
                    if x < 0.0:
                        raise _FormulaEvalError("#NUM!", "SQRT of negative number")
                    return math.sqrt(x)
                if fname == "ROUND":
                    if len(arg_lists) != 2 or len(arg_lists[0]) != 1 or len(arg_lists[1]) != 1:
                        raise _FormulaUnsupported("ROUND expects 2 scalar arguments")
                    x = self._to_float(arg_lists[0][0])
                    digits = int(round(self._to_float(arg_lists[1][0])))
                    return round(x, digits)
                if fname == "POWER":
                    if len(arg_lists) != 2 or len(arg_lists[0]) != 1 or len(arg_lists[1]) != 1:
                        raise _FormulaUnsupported("POWER expects 2 scalar arguments")
                    b = self._to_float(arg_lists[0][0])
                    p = self._to_float(arg_lists[1][0])
                    try:
                        return math.pow(b, p)
                    except ValueError as exc:
                        raise _FormulaEvalError("#NUM!", f"Invalid POWER({b}, {p})") from exc
                raise _FormulaUnsupported(f"Unsupported function: {fname}")

            if kind == "IDENT":
                raise _FormulaUnsupported(f"Unsupported identifier/named range: {val}")
            raise _FormulaUnsupported(f"Unexpected token: {kind}={val}")

        try:
            result = parse_expr()
            if idx != n:
                raise _FormulaUnsupported(f"Trailing tokens starting at {tokens[idx]}")
            if isinstance(result, str):
                return {"status": "ok", "value": result}
            return {"status": "ok", "value": float(result)}
        except _FormulaEvalError as exc:
            return {"status": "error", "error_token": exc.code, "detail": exc.message}
        except _FormulaUnsupported as exc:
            return {"status": "unsupported", "detail": str(exc)}

    def evaluate_cell(self, sheet: str, coord: str) -> Dict[str, Any]:
        key = _cell_key(sheet, coord)
        if key in self._visiting:
            return {"status": "error", "error_token": "#REF!", "detail": f"Circular reference at {key}"}
        self._visiting.add(key)
        try:
            raw = self.wb_formula[sheet][coord].value
            if not _is_formula(raw):
                return {"status": "not_formula", "value": raw}
            return self.evaluate_formula(str(raw), sheet)
        finally:
            self._visiting.discard(key)


# ---------------------------------------------------------------------------
# Pattern, Range & Consistency Analyzers
# ---------------------------------------------------------------------------


def _normalize_formula_text(formula: str) -> str:
    """Normalize formula whitespace and case outside string literals for comparison."""
    parts: List[str] = []
    pos = 0
    for m in _STRING_LITERAL_RE.finditer(formula):
        segment = formula[pos : m.start()]
        parts.append(re.sub(r"\s+", "", segment).upper())
        parts.append(m.group(0))
        pos = m.end()
    parts.append(re.sub(r"\s+", "", formula[pos:]).upper())
    return "".join(parts)


def _formula_pattern_key(formula: str, base_row: int, base_col: int, axis: str) -> str:
    """Encode relative row (or col) offsets so sibling formulas can be compared."""
    masked = _strip_string_literals(formula)
    out: List[str] = []
    last = 0

    def encode_coord(coord_str: str) -> str:
        parsed = _parse_single_coord(coord_str)
        if not parsed:
            return coord_str.upper()
        r, c, _, col_abs, row_abs = parsed
        col_str = ("$" if col_abs else "") + get_column_letter(c)
        row_str = ("$" if row_abs else "") + str(r)
        if axis == "row" and not row_abs:
            row_str = f"R[{r - base_row:+d}]"
        elif axis == "col" and not col_abs:
            col_str = f"C[{c - base_col:+d}]"
        return f"{col_str}{row_str}"

    for m in _REF_TOKEN_RE.finditer(masked):
        out.append(re.sub(r"\s+", "", formula[last : m.start()]).upper())
        quoted_s, plain_s, body = m.group(1), m.group(2), m.group(3)
        sheet_prefix = ""
        if quoted_s is not None:
            sheet_prefix = f"'{quoted_s}'!"
        elif plain_s is not None:
            sheet_prefix = f"{plain_s}!"
        if ":" in body:
            l_raw, r_raw = body.split(":", 1)
            encoded = f"{sheet_prefix}{encode_coord(l_raw)}:{encode_coord(r_raw)}"
        else:
            encoded = f"{sheet_prefix}{encode_coord(body)}"
        out.append(encoded)
        last = m.end()

    out.append(re.sub(r"\s+", "", formula[last:]).upper())
    return "".join(out)


def _instantiate_pattern(pattern_formula: str, target_row: int, target_col: int, axis: str) -> Optional[str]:
    """Instantiate a template formula from `base_row`/`base_col` pattern at `(target_row, target_col)`."""
    # Pattern tokens have C[+d] or R[+d] markers emitted by _formula_pattern_key.
    def repl_col(m: re.Match[str]) -> str:
        delta = int(m.group(1))
        c_idx = target_col + delta
        if c_idx < 1 or c_idx > 16384:
            raise ValueError("Column out of bounds")
        return get_column_letter(c_idx)

    def repl_row(m: re.Match[str]) -> str:
        delta = int(m.group(1))
        r_idx = target_row + delta
        if r_idx < 1 or r_idx > 1048576:
            raise ValueError("Row out of bounds")
        return str(r_idx)

    try:
        res = pattern_formula
        if axis == "row":
            res = re.sub(r"R\[([+-]\d+)\]", repl_row, res)
        else:
            res = re.sub(r"C\[([+-]\d+)\]", repl_col, res)
        return res
    except ValueError:
        return None


def _is_summary_aggregate_formula(formula: str, row: int, col: int) -> bool:
    """Return True if formula aggregates cells directly above or left of itself."""
    if not _is_formula(formula):
        return False
    m = re.fullmatch(
        r"=\s*(" + "|".join(AGGREGATE_FUNCTIONS) + r")\s*\(\s*([^)]+?)\s*\)\s*",
        formula.strip(),
        re.IGNORECASE,
    )
    if not m:
        return False
    arg = m.group(2).strip()
    if ":" not in arg or "," in arg:
        return False
    body = arg.rsplit("!", 1)[-1]
    l_raw, r_raw = body.split(":", 1)
    pl = _parse_single_coord(l_raw)
    pr = _parse_single_coord(r_raw)
    if not pl or not pr:
        return False
    r_lo, r_hi = min(pl[0], pr[0]), max(pl[0], pr[0])
    c_lo, c_hi = min(pl[1], pr[1]), max(pl[1], pr[1])
    if c_lo == c_hi == col and r_hi < row:
        return True
    if r_lo == r_hi == row and c_hi < col:
        return True
    return False


def _check_missing_range(
    wb_formula: openpyxl.Workbook,
    wb_val: openpyxl.Workbook,
    sheet: str,
    row: int,
    col: int,
    formula: str,
) -> Optional[Dict[str, Any]]:
    """Detect truncated contiguous SUM/AVERAGE/MIN/MAX/COUNT/PRODUCT ranges."""
    m = re.fullmatch(
        r"=\s*(" + "|".join(AGGREGATE_FUNCTIONS) + r")\s*\(\s*([^),]+)\s*\)\s*",
        formula.strip(),
        re.IGNORECASE,
    )
    if not m:
        return None
    func_name = m.group(1).upper()
    arg = m.group(2).strip()
    if ":" not in arg:
        return None

    sheet_prefix = ""
    target_sheet = sheet
    body = arg
    if "!" in arg:
        sp, body = arg.rsplit("!", 1)
        sheet_prefix = sp.strip() + "!"
        clean_sp = sp.strip()
        if clean_sp.startswith("'") and clean_sp.endswith("'") and len(clean_sp) >= 2:
            clean_sp = clean_sp[1:-1].replace("''", "'")
        resolved = _resolve_sheet_name(clean_sp, sheet, list(wb_formula.sheetnames))
        if not resolved:
            return None
        target_sheet = resolved

    l_raw, r_raw = body.split(":", 1)
    pl = _parse_single_coord(l_raw)
    pr = _parse_single_coord(r_raw)
    if not pl or not pr:
        return None
    r_lo, r_hi = min(pl[0], pr[0]), max(pl[0], pr[0])
    c_lo, c_hi = min(pl[1], pr[1]), max(pl[1], pr[1])

    ws_f = wb_formula[target_sheet]
    ws_v = wb_val[target_sheet] if target_sheet in wb_val.sheetnames else ws_f

    def cell_is_plain_numeric(r_idx: int, c_idx: int) -> bool:
        rv = ws_f.cell(row=r_idx, column=c_idx).value
        cv = ws_v.cell(row=r_idx, column=c_idx).value
        if _is_formula(rv):
            return _is_number(cv) and not _is_summary_aggregate_formula(str(rv), r_idx, c_idx)
        return _is_number(rv)

    # Vertical range directly above the summary cell on the same sheet
    if target_sheet == sheet and c_lo == c_hi == col and row > r_hi:
        # Check omitted numeric cells between r_hi and row
        if row - r_hi > 1:
            omitted: List[str] = []
            all_numeric = True
            for rr in range(r_hi + 1, row):
                if cell_is_plain_numeric(rr, col):
                    omitted.append(f"{get_column_letter(col)}{rr}")
                else:
                    all_numeric = False
                    break
            if all_numeric and omitted:
                col_ltr = get_column_letter(col)
                fixed = f"={func_name}({sheet_prefix}{col_ltr}{r_lo}:{col_ltr}{row - 1})"
                return {
                    "kind": "confirmed",
                    "bug_type": "missing_range",
                    "detail": (
                        f"Range {col_ltr}{r_lo}:{col_ltr}{r_hi} omits contiguous numeric cell(s) "
                        f"{', '.join(omitted)} directly before total cell {col_ltr}{row}."
                    ),
                    "fixed_formula": fixed,
                    "omitted_cells": omitted,
                }

        # Check top-cell omission: neighbor column confirms full range, or header directly above r_lo - 1
        if r_lo >= 2 and cell_is_plain_numeric(r_lo - 1, col):
            above_raw = ws_f.cell(row=r_lo - 2, column=col).value if r_lo >= 3 else None
            # Check if a neighboring column in the same row `row` has the same function starting at `r_lo - 1`
            col_ltr = get_column_letter(col)
            neighbor_confirms = False
            for dc in (-1, 1, -2, 2):
                nc = col + dc
                if nc < 1 or nc > (ws_f.max_column or 0):
                    continue
                nf = ws_f.cell(row=row, column=nc).value
                if _is_formula(nf):
                    nm = re.fullmatch(
                        r"=\s*" + func_name + r"\s*\(\s*\$?([A-Za-z]{1,3})\$?(\d+):\$?([A-Za-z]{1,3})\$?(\d+)\s*\)",
                        str(nf).strip(),
                        re.IGNORECASE,
                    )
                    if nm:
                        nr1, nr2 = sorted((int(nm.group(2)), int(nm.group(4))))
                        if nr1 == r_lo - 1 and nr2 >= r_hi:
                            neighbor_confirms = True
                            break
            candidate = f"={func_name}({sheet_prefix}{col_ltr}{r_lo - 1}:{col_ltr}{r_hi})"
            if neighbor_confirms:
                return {
                    "kind": "confirmed",
                    "bug_type": "missing_range",
                    "detail": (
                        f"Range {col_ltr}{r_lo}:{col_ltr}{r_hi} omits top numeric cell "
                        f"{col_ltr}{r_lo - 1}, whereas sibling column starts at row {r_lo - 1}."
                    ),
                    "fixed_formula": candidate,
                    "omitted_cells": [f"{col_ltr}{r_lo - 1}"],
                }
            if r_lo == 2 or (isinstance(above_raw, str) and not _is_formula(above_raw)):
                return {
                    "kind": "ambiguous",
                    "detail": (
                        f"Numeric cell {col_ltr}{r_lo - 1} sits immediately above range "
                        f"{col_ltr}{r_lo}:{col_ltr}{r_hi} under header; unclear whether intentionally excluded."
                    ),
                    "options": [candidate, formula],
                }

    # Horizontal range directly left of the summary cell on the same sheet
    if target_sheet == sheet and r_lo == r_hi == row and col > c_hi:
        if col - c_hi > 1:
            omitted_h: List[str] = []
            all_num_h = True
            for cc in range(c_hi + 1, col):
                if cell_is_plain_numeric(row, cc):
                    omitted_h.append(f"{get_column_letter(cc)}{row}")
                else:
                    all_num_h = False
                    break
            if all_num_h and omitted_h:
                c_start = get_column_letter(c_lo)
                c_end = get_column_letter(col - 1)
                fixed = f"={func_name}({sheet_prefix}{c_start}{row}:{c_end}{row})"
                return {
                    "kind": "confirmed",
                    "bug_type": "missing_range",
                    "detail": (
                        f"Range {c_start}{row}:{get_column_letter(c_hi)}{row} omits contiguous numeric cell(s) "
                        f"{', '.join(omitted_h)} directly before total cell {get_column_letter(col)}{row}."
                    ),
                    "fixed_formula": fixed,
                    "omitted_cells": omitted_h,
                }

    return None


def _check_axis_consistency(
    wb_formula: openpyxl.Workbook,
    sheet: str,
    row: int,
    col: int,
    raw_val: Any,
    explicit_target: bool,
) -> Optional[Dict[str, Any]]:
    """Compare a cell against contiguous sibling formulas in the same column or row."""
    ws_f = wb_formula[sheet]
    max_r = ws_f.max_row or 0
    max_c = ws_f.max_column or 0
    is_f = _is_formula(raw_val)

    # Never flag a bottom/right aggregate summary cell for differing from row/col item formulas
    if is_f and _is_summary_aggregate_formula(str(raw_val), row, col):
        return None

    # First check vertical column consistency, then horizontal row consistency
    for axis in ("row", "col"):
        neighbors: List[Tuple[int, str, str]] = []
        if axis == "row":
            # Scan contiguous non-empty block upward and downward in column `col`
            for step in (-1, 1):
                rr = row + step
                while 1 <= rr <= max_r:
                    nv = ws_f.cell(row=rr, column=col).value
                    if nv is None or (isinstance(nv, str) and not nv.strip()):
                        break
                    if _is_formula(nv) and not _is_summary_aggregate_formula(str(nv), rr, col):
                        pat = _formula_pattern_key(str(nv), rr, col, "row")
                        neighbors.append((rr, str(nv), pat))
                    elif isinstance(nv, str) and not _is_formula(nv):
                        # Hit text header / label boundary
                        break
                    rr += step
        else:
            for step in (-1, 1):
                cc = col + step
                while 1 <= cc <= max_c:
                    nv = ws_f.cell(row=row, column=cc).value
                    if nv is None or (isinstance(nv, str) and not nv.strip()):
                        break
                    if _is_formula(nv) and not _is_summary_aggregate_formula(str(nv), row, cc):
                        pat = _formula_pattern_key(str(nv), row, cc, "col")
                        neighbors.append((cc, str(nv), pat))
                    elif isinstance(nv, str) and not _is_formula(nv):
                        break
                    cc += step

        if not neighbors:
            continue

        pattern_counts: Dict[str, int] = {}
        for _, _, pat in neighbors:
            pattern_counts[pat] = pattern_counts.get(pat, 0) + 1

        sorted_patterns = sorted(pattern_counts.items(), key=lambda kv: kv[1], reverse=True)
        top_pat, top_count = sorted_patterns[0]
        total_formula_neighbors = sum(pattern_counts.values())

        # Check if cell already matches the dominant pattern
        if is_f:
            own_pat = _formula_pattern_key(str(raw_val), row, col, axis)
            if own_pat == top_pat:
                continue

            # Multiple competing patterns with no clear consensus
            if len(sorted_patterns) > 1 and sorted_patterns[1][1] == top_count:
                opts = [
                    cand
                    for pat, _ in sorted_patterns
                    if (cand := _instantiate_pattern(pat, row, col, axis)) is not None
                ]
                return {
                    "kind": "ambiguous",
                    "detail": (
                        f"Formula {raw_val} differs from neighbors, which have competing patterns."
                    ),
                    "options": opts + [str(raw_val)],
                }

            if top_count >= 2 and top_count == total_formula_neighbors:
                fixed = _instantiate_pattern(top_pat, row, col, axis)
                if fixed and _normalize_formula_text(fixed) != _normalize_formula_text(str(raw_val)):
                    return {
                        "kind": "confirmed",
                        "bug_type": "formula_pattern_mismatch",
                        "detail": (
                            f"Formula {raw_val} breaks unanimous sibling {axis}-pattern ({top_count} neighbors)."
                        ),
                        "fixed_formula": fixed,
                    }
            elif explicit_target and top_count >= 1:
                cand = _instantiate_pattern(top_pat, row, col, axis)
                if cand:
                    return {
                        "kind": "ambiguous",
                        "detail": (
                            f"Formula {raw_val} differs from neighbor formula pattern; insufficient consensus to auto-rewrite."
                        ),
                        "options": [cand, str(raw_val)],
                    }

        else:
            # Target cell is NOT a formula (e.g. hardcoded number inside a formula column/row)
            if not _is_number(raw_val):
                continue
            if len(sorted_patterns) > 1 and sorted_patterns[1][1] == top_count:
                opts = [
                    cand
                    for pat, _ in sorted_patterns
                    if (cand := _instantiate_pattern(pat, row, col, axis)) is not None
                ]
                return {
                    "kind": "ambiguous",
                    "detail": (
                        f"Hardcoded value {raw_val} sits in a calculated {axis} with competing neighbor formulas."
                    ),
                    "options": opts + [f"Keep hardcoded value ({raw_val})"],
                }

            # Confirm if >=2 neighbors share unanimous pattern (or >=2 majority with adjacent sandwich)
            if top_count >= 2 and (top_count == total_formula_neighbors or top_count >= total_formula_neighbors - 1):
                fixed = _instantiate_pattern(top_pat, row, col, axis)
                if fixed:
                    return {
                        "kind": "confirmed",
                        "bug_type": "hardcoded_in_formula_column" if axis == "row" else "hardcoded_in_formula_row",
                        "detail": (
                            f"Hardcoded constant {raw_val} replaces expected formula pattern shared by "
                            f"{top_count} sibling cells."
                        ),
                        "fixed_formula": fixed,
                    }
            elif explicit_target and top_count == 1:
                cand = _instantiate_pattern(top_pat, row, col, axis)
                if cand:
                    return {
                        "kind": "ambiguous",
                        "detail": (
                            f"Hardcoded constant {raw_val} has only 1 formula neighbor; ambiguous whether intentional input or missing formula."
                        ),
                        "options": [cand, f"Keep hardcoded value ({raw_val})"],
                    }

    return None


# ---------------------------------------------------------------------------
# Staging, COM Recalculation & Diff Report
# ---------------------------------------------------------------------------


def _recalculate_via_excel_com(staged_path: Path) -> Tuple[bool, Optional[str]]:
    """Attempt Excel COM CalculateFull + Save on a staged workbook."""
    try:
        import win32com.client  # type: ignore
    except Exception as exc:
        return False, f"win32com unavailable: {exc}"

    pythoncom = None
    try:
        import pythoncom as _pythoncom  # type: ignore

        pythoncom = _pythoncom
        pythoncom.CoInitialize()
    except Exception:
        pythoncom = None

    excel = None
    wb = None
    try:
        excel = win32com.client.DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        excel.AskToUpdateLinks = False
        try:
            excel.EnableEvents = False
        except Exception:
            pass

        wb = excel.Workbooks.Open(str(staged_path.resolve()), UpdateLinks=0, ReadOnly=False)
        wb.CalculateFull()
        wb.Save()
        return True, None
    except Exception as exc:
        return False, f"Excel COM CalculateFull failed: {exc}"
    finally:
        if wb is not None:
            try:
                wb.Close(SaveChanges=False)
            except Exception:
                pass
        if excel is not None:
            try:
                excel.Quit()
            except Exception:
                pass
        if pythoncom is not None:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


def _verify_staged_workbook(
    staged_path: Path,
    fixed_cells: Sequence[Dict[str, Any]],
) -> Tuple[bool, List[str], Dict[str, Any]]:
    """Verify staged workbook loads cleanly in Python and check remaining error tokens."""
    wb_f = None
    wb_v = None
    remaining_errors: List[str] = []
    recalculated_values: Dict[str, Any] = {}
    try:
        wb_f = openpyxl.load_workbook(str(staged_path), data_only=False)
        wb_v = openpyxl.load_workbook(str(staged_path), data_only=True)
        evaluator = _ExcelEvaluator(wb_f, wb_v)

        for item in fixed_cells:
            sname = item["sheet"]
            coord = item["cell"]
            key = item["address"]
            if sname not in wb_f.sheetnames:
                remaining_errors.append(f"{key}: missing sheet")
                continue
            raw_after = wb_f[sname][coord].value
            cached_after = wb_v[sname][coord].value

            for tok in _detect_error_tokens(raw_after, check_formula_strings=True):
                remaining_errors.append(f"{key}:{tok}")
            for tok in _detect_error_tokens(cached_after, check_formula_strings=False):
                remaining_errors.append(f"{key}:{tok}")

            if _is_formula(raw_after):
                ev = evaluator.evaluate_cell(sname, coord)
                if ev["status"] == "error":
                    remaining_errors.append(f"{key}:{ev['error_token']}")
                elif ev["status"] == "ok":
                    recalculated_values[key] = ev["value"]
                else:
                    recalculated_values[key] = cached_after
            else:
                recalculated_values[key] = cached_after

        return len(remaining_errors) == 0, remaining_errors, recalculated_values
    except Exception as exc:
        return False, [f"Staged verification load error: {exc}"], {}
    finally:
        if wb_f is not None:
            try:
                wb_f.close()
            except Exception:
                pass
        if wb_v is not None:
            try:
                wb_v.close()
            except Exception:
                pass


def _write_diff_report(
    report_path: Path,
    orig_path: Path,
    staged_path: Path,
    bugs: Sequence[Dict[str, Any]],
    recalculated_values: Dict[str, Any],
    com_verified: bool,
    com_note: Optional[str],
    python_verified: bool,
) -> None:
    lines: List[str] = [
        "# Excel Denetim ve Cerrahi Düzeltme Raporu",
        "",
        f"- **Tarih:** {_utc_now_iso()}",
        f"- **Orijinal Dosya (Değiştirilmedi):** `{orig_path}`",
        f"- **Staging Kopyası:** `{staged_path}`",
        f"- **Karar (`verdict`):** `BUG_CONFIRMED`",
        f"- **Excel COM Doğrulaması (`com_verified`):** `{com_verified}`" + (f" ({com_note})" if com_note else ""),
        f"- **Python Doğrulaması (`python_verified`):** `{python_verified}`",
        "",
        "## Tespit Edilen Hatalar ve Uygulanan Değişiklikler",
        "",
        "| Hücre | Hata Türü | Önceki İçerik | Önbellek Değer | Python Kontrolü | Önerilen / Uygulanan Düzeltme | Yeni Hesaplanan Değer |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]

    for b in bugs:
        addr = b["address"]
        btype = b.get("bug_type", "")
        orig_raw = str(b.get("original_raw", ""))
        cached_v = str(b.get("cached_value", ""))
        py_v = str(b.get("python_check_value", ""))
        fixed = str(b.get("fixed_formula") or "(Manuel inceleme gerekli)")
        new_v = str(recalculated_values.get(addr, b.get("expected_fixed_value", "")))
        lines.append(
            f"| `{addr}` | `{btype}` | `{orig_raw}` | `{cached_v}` | `{py_v}` | `{fixed}` | `{new_v}` |"
        )

    lines.extend(
        [
            "",
            "## Kanıt ve Bağımlılık İzleri",
            "",
        ]
    )
    for b in bugs:
        lines.append(f"### `{b['address']}`")
        lines.append(f"- **Açıklama:** {b.get('detail', '')}")
        if b.get("precedents"):
            pre_str = ", ".join(p.get("ref", "") for p in b["precedents"])
            lines.append(f"- **Öncüller (`precedents`):** {pre_str}")
        if b.get("dependents"):
            lines.append(f"- **Bağımlılar (`dependents`):** {', '.join(b['dependents'])}")
        lines.append("")

    lines.extend(
        [
            "## Onay Kapısı",
            "",
            "- `[✅ Dosyayı Güncelle]` — Staging kopyasını orijinal konumuna taşır.",
            "- `[❌ İptal]` — Staging değişikliğini reddeder; orijinal dosya korunur.",
            "",
            "<!-- EXCEL_TAMAMLANDI -->",
            "",
        ]
    )
    report_path.write_text("\n".join(lines), encoding="utf-8")


def _record_audit_state(state_dir: Path, summary_record: Dict[str, Any]) -> None:
    if not str(state_dir):
        return
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        log_path = state_dir / "excel-denetim-kayitlari.json"
        records: List[Dict[str, Any]] = []
        if log_path.is_file():
            try:
                parsed = json.loads(log_path.read_text(encoding="utf-8-sig"))
                if isinstance(parsed, list):
                    records = [r for r in parsed if isinstance(r, dict)]
            except Exception:
                records = []
        records.append(summary_record)
        records = records[-200:]
        tmp = log_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(log_path))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Public Audit Pipeline
# ---------------------------------------------------------------------------


def audit_workbook(
    xlsx_path: str | Path,
    workspace_root: str | Path = "",
    state_dir: str | Path = "",
    sheet: str = "",
    cell: str = "",
    expected_formula: Optional[str] = None,
    apply_staging_fix: bool = True,
    use_com: bool = True,
) -> Dict[str, Any]:
    """Audit workbook formulas and optionally stage surgical fixes under strict 3-verdict protocol."""
    orig_path = Path(xlsx_path).resolve()
    if not orig_path.is_file():
        return {"ok": False, "verdict": "ERROR", "error": f"File not found: {orig_path}"}
    if orig_path.suffix.lower() not in EXCEL_EXTENSIONS:
        return {"ok": False, "verdict": "ERROR", "error": f"Unsupported Excel extension: {orig_path.suffix}"}

    ws_root = Path(workspace_root).resolve() if str(workspace_root).strip() else orig_path.parent
    st_dir = Path(state_dir).resolve() if str(state_dir).strip() else None

    wb_formula = None
    wb_val = None
    try:
        wb_formula = openpyxl.load_workbook(str(orig_path), data_only=False)
        wb_val = openpyxl.load_workbook(str(orig_path), data_only=True)
        sheet_names = list(wb_formula.sheetnames)
        active_sheet = wb_formula.active.title if wb_formula.active else (sheet_names[0] if sheet_names else "")

        resolved_sheet: Optional[str] = None
        if sheet:
            resolved_sheet = _resolve_sheet_name(sheet, active_sheet, sheet_names)
            if not resolved_sheet:
                return {
                    "ok": False,
                    "verdict": "ERROR",
                    "error": f"Sheet not found: {sheet}",
                    "sheet_names": sheet_names,
                }

        graph = _build_workbook_graph(wb_formula, wb_val)
        evaluator = _ExcelEvaluator(wb_formula, wb_val)

        # Build list of candidate cells to audit
        targets: List[Tuple[str, str, int, int]] = []
        explicit_target = bool(cell)

        if cell:
            target_sheet_name, raw_coord = _split_sheet_and_cell(
                cell, resolved_sheet or active_sheet, sheet_names
            )
            if not target_sheet_name or target_sheet_name not in sheet_names:
                return {
                    "ok": False,
                    "verdict": "ERROR",
                    "error": f"Target sheet not found for cell '{cell}'",
                    "sheet_names": sheet_names,
                }
            parsed = _parse_single_coord(raw_coord)
            if not parsed:
                return {"ok": False, "verdict": "ERROR", "error": f"Invalid cell coordinate: {cell}"}
            targets.append((target_sheet_name, parsed[2], parsed[0], parsed[1]))
            resolved_sheet = target_sheet_name
        else:
            target_sheets = [resolved_sheet] if resolved_sheet else sheet_names
            seen_coords: Set[str] = set()
            for sname in target_sheets:
                ws_f = wb_formula[sname]
                max_r = ws_f.max_row or 0
                max_c = ws_f.max_column or 0
                for r in range(1, max_r + 1):
                    for c in range(1, max_c + 1):
                        val = ws_f.cell(row=r, column=c).value
                        if val is None:
                            continue
                        coord = f"{get_column_letter(c)}{r}"
                        key = _cell_key(sname, coord)
                        if key in seen_coords:
                            continue
                        # Audit all formulas, error cells, and numeric cells in sheets that contain formulas
                        if _is_formula(val) or _detect_error_tokens(val) or _is_number(val):
                            seen_coords.add(key)
                            targets.append((sname, coord, r, c))

        bugs: List[Dict[str, Any]] = []
        ambiguous_items: List[Dict[str, Any]] = []
        evidence_traces: List[Dict[str, Any]] = []

        for sname, coord, row_num, col_idx in targets:
            info = _describe_single_cell(wb_formula, wb_val, graph, sname, coord)
            raw_val = info["raw_value"]
            cached_val = info["cached_value"]
            is_f = info["is_formula"]
            err_tokens = info["error_tokens"]

            eval_res = evaluator.evaluate_cell(sname, coord) if is_f else {"status": "not_formula", "value": raw_val}
            py_val = eval_res.get("value") if eval_res.get("status") == "ok" else None

            trace_entry: Dict[str, Any] = {
                "address": info["address"],
                "sheet": sname,
                "cell": coord,
                "is_formula": is_f,
                "formula": info["formula"],
                "cached_value": cached_val,
                "python_check_value": py_val,
                "python_eval_status": eval_res.get("status"),
                "precedents": [p.get("ref") for p in info.get("precedents", [])],
                "dependents": info.get("dependents", []),
            }
            if is_f or err_tokens or explicit_target:
                evidence_traces.append(trace_entry)

            # 1. Explicit expected_formula check (only applies when single target cell is audited)
            if explicit_target and expected_formula:
                exp_clean = expected_formula.strip()
                if not exp_clean.startswith("="):
                    exp_clean = "=" + exp_clean
                actual_norm = _normalize_formula_text(str(raw_val)) if is_f else ""
                exp_norm = _normalize_formula_text(exp_clean)
                if actual_norm != exp_norm:
                    exp_eval = evaluator.evaluate_formula(exp_clean, sname)
                    bugs.append(
                        {
                            "address": info["address"],
                            "sheet": sname,
                            "cell": coord,
                            "bug_type": "expected_formula_mismatch",
                            "detail": f"Expected formula '{exp_clean}' does not match cell content '{raw_val}'.",
                            "original_raw": raw_val,
                            "cached_value": cached_val,
                            "python_check_value": py_val,
                            "fixed_formula": exp_clean,
                            "expected_fixed_value": exp_eval.get("value"),
                            "precedents": info["precedents"],
                            "dependents": info["dependents"],
                        }
                    )
                    continue

            # 2. Excel error tokens or Python-detected runtime error (#DIV/0!, #NUM!, #REF!, etc.)
            if err_tokens or eval_res.get("status") == "error":
                tok = err_tokens[0] if err_tokens else eval_res.get("error_token", "#VALUE!")
                detail = eval_res.get("detail") or f"Excel error token {tok} detected in {info['address']}."
                # Check if neighbor pattern offers a clean repair formula
                cons = _check_axis_consistency(wb_formula, sname, row_num, col_idx, raw_val, explicit_target)
                suggested_fix = cons["fixed_formula"] if (cons and cons.get("kind") == "confirmed") else None
                bugs.append(
                    {
                        "address": info["address"],
                        "sheet": sname,
                        "cell": coord,
                        "bug_type": "division_by_zero" if tok == "#DIV/0!" else "excel_error_token",
                        "error_token": tok,
                        "detail": detail,
                        "original_raw": raw_val,
                        "cached_value": cached_val,
                        "python_check_value": tok,
                        "fixed_formula": suggested_fix,
                        "precedents": info["precedents"],
                        "dependents": info["dependents"],
                    }
                )
                continue

            # 3. Arithmetic discrepancy vs Python evaluation (> 1e-6)
            if is_f and eval_res.get("status") == "ok" and _is_number(py_val):
                if _is_number(cached_val):
                    diff = abs(float(py_val) - float(cached_val))
                    if diff > NUMERIC_TOLERANCE:
                        # Check if missing range or pattern mismatch explains it; otherwise keep formula & refresh cache
                        mr = _check_missing_range(wb_formula, wb_val, sname, row_num, col_idx, str(raw_val))
                        cons = _check_axis_consistency(wb_formula, sname, row_num, col_idx, raw_val, explicit_target)
                        fixed_f = str(raw_val)
                        if mr and mr.get("kind") == "confirmed" and mr.get("fixed_formula"):
                            fixed_f = mr["fixed_formula"]
                        elif cons and cons.get("kind") == "confirmed" and cons.get("fixed_formula"):
                            fixed_f = cons["fixed_formula"]
                        bugs.append(
                            {
                                "address": info["address"],
                                "sheet": sname,
                                "cell": coord,
                                "bug_type": "arithmetic_discrepancy",
                                "detail": (
                                    f"Cached value {cached_val} disagrees with Python check {py_val} "
                                    f"(|diff| = {diff:.6g} > {NUMERIC_TOLERANCE})."
                                ),
                                "original_raw": raw_val,
                                "cached_value": cached_val,
                                "python_check_value": py_val,
                                "discrepancy": diff,
                                "fixed_formula": fixed_f,
                                "expected_fixed_value": py_val,
                                "precedents": info["precedents"],
                                "dependents": info["dependents"],
                            }
                        )
                        continue
                elif cached_val is not None and isinstance(cached_val, str):
                    bugs.append(
                        {
                            "address": info["address"],
                            "sheet": sname,
                            "cell": coord,
                            "bug_type": "arithmetic_discrepancy",
                            "detail": f"Cached string '{cached_val}' disagrees with numeric Python check {py_val}.",
                            "original_raw": raw_val,
                            "cached_value": cached_val,
                            "python_check_value": py_val,
                            "fixed_formula": str(raw_val),
                            "expected_fixed_value": py_val,
                            "precedents": info["precedents"],
                            "dependents": info["dependents"],
                        }
                    )
                    continue

            # 4. Missing / omitted range check
            if is_f:
                mr = _check_missing_range(wb_formula, wb_val, sname, row_num, col_idx, str(raw_val))
                if mr:
                    if mr["kind"] == "confirmed":
                        fix_eval = evaluator.evaluate_formula(mr["fixed_formula"], sname)
                        bugs.append(
                            {
                                "address": info["address"],
                                "sheet": sname,
                                "cell": coord,
                                "bug_type": mr["bug_type"],
                                "detail": mr["detail"],
                                "original_raw": raw_val,
                                "cached_value": cached_val,
                                "python_check_value": py_val,
                                "fixed_formula": mr["fixed_formula"],
                                "expected_fixed_value": fix_eval.get("value"),
                                "omitted_cells": mr.get("omitted_cells", []),
                                "precedents": info["precedents"],
                                "dependents": info["dependents"],
                            }
                        )
                        continue
                    if mr["kind"] == "ambiguous":
                        ambiguous_items.append(
                            {
                                "address": info["address"],
                                "sheet": sname,
                                "cell": coord,
                                "detail": mr["detail"],
                                "options": mr["options"],
                                "precedents": info["precedents"],
                                "dependents": info["dependents"],
                            }
                        )
                        continue

            # 5. Column / Row formula consistency check
            cons = _check_axis_consistency(wb_formula, sname, row_num, col_idx, raw_val, explicit_target)
            if cons:
                if cons["kind"] == "confirmed":
                    fix_eval = evaluator.evaluate_formula(cons["fixed_formula"], sname)
                    bugs.append(
                        {
                            "address": info["address"],
                            "sheet": sname,
                            "cell": coord,
                            "bug_type": cons["bug_type"],
                            "detail": cons["detail"],
                            "original_raw": raw_val,
                            "cached_value": cached_val,
                            "python_check_value": py_val,
                            "fixed_formula": cons["fixed_formula"],
                            "expected_fixed_value": fix_eval.get("value"),
                            "precedents": info["precedents"],
                            "dependents": info["dependents"],
                        }
                    )
                    continue
                if cons["kind"] == "ambiguous":
                    ambiguous_items.append(
                        {
                            "address": info["address"],
                            "sheet": sname,
                            "cell": coord,
                            "detail": cons["detail"],
                            "options": cons["options"],
                            "precedents": info["precedents"],
                            "dependents": info["dependents"],
                        }
                    )
                    continue

        # Close read workbooks before any staging write
        wb_formula.close()
        wb_formula = None
        wb_val.close()
        wb_val = None

        # Verdict 1: BUG_CONFIRMED
        if bugs:
            staging_info: Optional[Dict[str, Any]] = None
            com_verified = False
            com_note: Optional[str] = None
            python_verified = False

            if apply_staging_fix:
                job_id = f"excel_{_ts_slug()}_{uuid.uuid4().hex[:6]}"
                staging_dir = ws_root / ".agent" / "staging" / job_id
                staging_dir.mkdir(parents=True, exist_ok=True)
                staged_xlsx = staging_dir / orig_path.name
                shutil.copy2(str(orig_path), str(staged_xlsx))

                is_xlsm = orig_path.suffix.lower() == ".xlsm"
                wb_stage = openpyxl.load_workbook(str(staged_xlsx), keep_vba=is_xlsm)
                applied_count = 0
                try:
                    for b in bugs:
                        fixed_f = b.get("fixed_formula")
                        if fixed_f:
                            wb_stage[b["sheet"]][b["cell"]].value = fixed_f
                            b["fix_applied"] = True
                            applied_count += 1
                        else:
                            b["fix_applied"] = False
                    wb_stage.save(str(staged_xlsx))
                finally:
                    wb_stage.close()

                if use_com and applied_count > 0:
                    com_verified, com_note = _recalculate_via_excel_com(staged_xlsx)
                else:
                    com_note = "COM disabled via --no-com" if not use_com else "No formula rewrite applied"

                py_ok, rem_errors, recalc_vals = _verify_staged_workbook(staged_xlsx, bugs)
                python_verified = py_ok
                if not py_ok and com_verified:
                    com_verified = False

                diff_report_path = staging_dir / "_Excel_Diff_Raporu.md"
                _write_diff_report(
                    report_path=diff_report_path,
                    orig_path=orig_path,
                    staged_path=staged_xlsx,
                    bugs=bugs,
                    recalculated_values=recalc_vals,
                    com_verified=com_verified,
                    com_note=com_note,
                    python_verified=python_verified,
                )

                manifest_path = staging_dir / "manifest.json"
                manifest = {
                    "job_id": job_id,
                    "created_at": _utc_now_iso(),
                    "course": orig_path.parent.name or "Excel",
                    "job_type": "ExcelAudit",
                    "target_name": orig_path.name,
                    "is_deliverable": True,
                    "require_approval": True,
                    "status": "ready_for_approval",
                    "verdict": "BUG_CONFIRMED",
                    "com_verified": com_verified,
                    "python_verified": python_verified,
                    "diff_report": str(diff_report_path),
                    "approval_buttons": APPROVAL_BUTTONS,
                    "outputs": [
                        {
                            "staged_path": str(staged_xlsx),
                            "final_path": str(orig_path),
                        }
                    ],
                }
                manifest_path.write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )

                staging_info = {
                    "job_id": job_id,
                    "staging_dir": str(staging_dir),
                    "staged_file": str(staged_xlsx),
                    "diff_report": str(diff_report_path),
                    "manifest_path": str(manifest_path),
                    "manifest_status": "ready_for_approval",
                    "recalculated_values": recalc_vals,
                    "remaining_errors": rem_errors,
                }

            result: Dict[str, Any] = {
                "ok": True,
                "verdict": "BUG_CONFIRMED",
                "file": str(orig_path),
                "original_modified": False,
                "original_sha256": _file_sha256(orig_path),
                "target_sheet": resolved_sheet,
                "target_cell": cell or None,
                "bug_count": len(bugs),
                "bugs": bugs,
                "ambiguous_items": ambiguous_items,
                "com_verified": com_verified,
                "com_note": com_note,
                "python_verified": python_verified,
                "staging": staging_info,
                "approval_buttons": APPROVAL_BUTTONS if apply_staging_fix else [],
            }
            if st_dir is not None:
                _record_audit_state(
                    st_dir,
                    {
                        "timestamp": _utc_now_iso(),
                        "file": orig_path.name,
                        "verdict": "BUG_CONFIRMED",
                        "bug_count": len(bugs),
                        "com_verified": com_verified,
                        "python_verified": python_verified,
                        "job_id": staging_info["job_id"] if staging_info else None,
                    },
                )
            return result

        # Verdict 2: AMBIGUOUS
        if ambiguous_items:
            all_options: List[str] = []
            for item in ambiguous_items:
                for opt in item.get("options", []):
                    if opt not in all_options:
                        all_options.append(opt)
            result = {
                "ok": True,
                "verdict": "AMBIGUOUS",
                "file": str(orig_path),
                "original_modified": False,
                "target_sheet": resolved_sheet,
                "target_cell": cell or None,
                "ambiguous_count": len(ambiguous_items),
                "ambiguous_items": ambiguous_items,
                "options": all_options,
                "evidence": evidence_traces,
                "approval_buttons": [],
            }
            if st_dir is not None:
                _record_audit_state(
                    st_dir,
                    {
                        "timestamp": _utc_now_iso(),
                        "file": orig_path.name,
                        "verdict": "AMBIGUOUS",
                        "ambiguous_count": len(ambiguous_items),
                    },
                )
            return result

        # Verdict 3: NO_BUG_FOUND
        precedents_summary = {
            t["address"]: t["precedents"]
            for t in evidence_traces
            if t.get("precedents")
        }
        dependents_summary = {
            t["address"]: t["dependents"]
            for t in evidence_traces
            if t.get("dependents")
        }
        result = {
            "ok": True,
            "verdict": "NO_BUG_FOUND",
            "file": str(orig_path),
            "original_modified": False,
            "target_sheet": resolved_sheet,
            "target_cell": cell or None,
            "checked_cells_count": len(evidence_traces),
            "evidence": evidence_traces,
            "precedents_summary": precedents_summary,
            "dependents_summary": dependents_summary,
            "approval_buttons": [],
        }
        if st_dir is not None:
            _record_audit_state(
                st_dir,
                {
                    "timestamp": _utc_now_iso(),
                    "file": orig_path.name,
                    "verdict": "NO_BUG_FOUND",
                    "checked_cells_count": len(evidence_traces),
                },
            )
        return result
    except Exception as exc:
        return {"ok": False, "verdict": "ERROR", "error": f"Audit failed: {exc}"}
    finally:
        if wb_formula is not None:
            try:
                wb_formula.close()
            except Exception:
                pass
        if wb_val is not None:
            try:
                wb_val.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _format_human_xray(res: Dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"[ERROR] {res.get('error', 'Unknown error')}"
    lines = [
        f"Excel X-Ray: {res.get('file_name')}",
        f"Sheets: {', '.join(res.get('sheet_names', []))}",
        f"Matched formula/error cells: {res.get('total_formula_or_error_cells')} (showing {res.get('returned_count')})",
    ]
    if res.get("error_cells"):
        lines.append(f"Error cells: {', '.join(res['error_cells'])}")
    for c in res.get("cells", []):
        lines.append(
            f"  - {c['address']}: formula={c.get('formula')} | cached={c.get('cached_value')} | "
            f"errors={c.get('error_tokens')} | precedents={[p['ref'] for p in c.get('precedents', [])]} | "
            f"dependents={c.get('dependents', [])}"
        )
    return "\n".join(lines)


def _format_human_audit(res: Dict[str, Any]) -> str:
    verdict = res.get("verdict", "ERROR")
    if not res.get("ok"):
        return f"[ERROR] {res.get('error', 'Unknown error')}"
    lines = [f"Verdict: {verdict}", f"File: {res.get('file')}", f"Original modified: {res.get('original_modified')}"]
    if verdict == "BUG_CONFIRMED":
        for b in res.get("bugs", []):
            lines.append(
                f"  [BUG] {b['address']} ({b['bug_type']}): {b['detail']} | fix={b.get('fixed_formula')}"
            )
        if res.get("staging"):
            lines.append(f"  Staged: {res['staging']['staged_file']}")
            lines.append(f"  Diff report: {res['staging']['diff_report']}")
            lines.append(f"  COM verified: {res.get('com_verified')} | Python verified: {res.get('python_verified')}")
        if res.get("approval_buttons"):
            lines.append(f"  Actions: {' '.join(res['approval_buttons'])}")
    elif verdict == "AMBIGUOUS":
        for item in res.get("ambiguous_items", []):
            lines.append(f"  [AMBIGUOUS] {item['address']}: {item['detail']} | options={item['options']}")
    else:
        lines.append(f"  Checked {res.get('checked_cells_count', 0)} formula/target cell(s); 0 bugs found.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evidence-based Excel X-Ray and audit-first staging repair tool."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_xray = subparsers.add_parser("xray", help="Run 0-token openpyxl structural X-Ray.")
    p_xray.add_argument("--file", required=True, help="Path to .xlsx or .xlsm workbook.")
    p_xray.add_argument("--sheet", default="", help="Optional sheet name filter.")
    p_xray.add_argument("--cell", default="", help="Optional target cell (e.g. C5 or Sheet2!C5).")
    p_xray.add_argument("--limit", type=int, default=80, help="Maximum formula/error cells to return.")
    p_xray.add_argument("--json", action="store_true", help="Output JSON.")

    p_audit = subparsers.add_parser("audit", help="Run audit-first verification and optional staging repair.")
    p_audit.add_argument("--file", required=True, help="Path to .xlsx or .xlsm workbook.")
    p_audit.add_argument("--workspace", default="", help="Workspace root directory for .agent/staging.")
    p_audit.add_argument("--state-dir", default="", help="Optional orchestrator state directory.")
    p_audit.add_argument("--sheet", default="", help="Optional sheet name filter.")
    p_audit.add_argument("--cell", default="", help="Optional target cell (e.g. C5 or Sheet2!C5).")
    p_audit.add_argument("--expected-formula", default=None, help="Optional expected formula string.")
    p_audit.add_argument("--no-com", action="store_true", help="Skip Excel COM CalculateFull step.")
    p_audit.add_argument("--no-staging", action="store_true", help="Audit only without creating staging repair.")
    p_audit.add_argument("--json", action="store_true", help="Output JSON.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "xray":
        res = extract_xray(
            xlsx_path=args.file,
            sheet=args.sheet,
            cell=args.cell,
            limit=args.limit,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        else:
            print(_format_human_xray(res))
        return 0 if res.get("ok") else 1

    if args.command == "audit":
        res = audit_workbook(
            xlsx_path=args.file,
            workspace_root=args.workspace,
            state_dir=args.state_dir,
            sheet=args.sheet,
            cell=args.cell,
            expected_formula=args.expected_formula,
            apply_staging_fix=not args.no_staging,
            use_com=not args.no_com,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        else:
            print(_format_human_audit(res))
        return 0 if res.get("ok") else 1

    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
