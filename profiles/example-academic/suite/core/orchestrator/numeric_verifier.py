#!/usr/bin/env python3
"""Numerical and Dimensional Verification CLI (`pint` + `sympy` + `numpy`).

Provides two subcommands:
- `verify-script`: Executes a companion `dogrulama.py` script in a clean UTF-8
  subprocess, parses optional `VERIFICATION_JSON: {...}` lines or error output,
  and classifies the result as `verified`, `unit_warning`, or `mismatch`.
- `eval-json`: Evaluates a JSON check specification using `pint` dimensional
  compatibility/conversion and `sympy` symbolic/numeric equivalence.

Optionally records results to `<state-dir>/sayisal-dogrulama.json` (retaining
the latest 200 entries) and annotates `<cozum.md>` with a non-duplicating
`<!-- DOGRULAMA_UYARISI: ... -->` tag when discrepancies are found.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np  # noqa: F401  (available for verification environments)
import pint
import sympy

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

WARNING_TAG_RE = re.compile(r"\s*<!--\s*DOGRULAMA_UYARISI:.*?-->\s*", re.DOTALL)
DONE_TAG_RE = re.compile(r"(<!--\s*TAMAMLANDI\s*-->)\s*$")
VERIFICATION_JSON_PREFIX = "VERIFICATION_JSON:"

UNIT_ERROR_MARKERS = (
    "DimensionalityError",
    "UNIT_WARNING",
    "UndefinedUnitError",
    "OffsetUnitCalculusError",
    "pint.errors",
)
MISMATCH_MARKERS = (
    "MISMATCH",
    "AssertionError",
)

SYMPY_LOCALS: Dict[str, Any] = {
    "pi": sympy.pi,
    "e": sympy.E,
    "E": sympy.E,
    "I": sympy.I,
    "oo": sympy.oo,
}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _truncate(text: str, limit: int = 2000) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _sanitize_comment_text(text: str, max_len: int = 180) -> str:
    cleaned = " ".join(text.replace("-->", "->").replace("<!--", "<-").split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned or "Sayisal veya birim dogrulamasinda tutarsizlik tespit edildi."


def _contains_any(text: str, markers: Tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


def _extract_verification_json(stdout_text: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    last_payload: Optional[Dict[str, Any]] = None
    parse_error: Optional[str] = None
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if stripped.startswith(VERIFICATION_JSON_PREFIX):
            raw_json = stripped[len(VERIFICATION_JSON_PREFIX) :].strip()
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    last_payload = parsed
                elif isinstance(parsed, list):
                    last_payload = {"checks": parsed}
                else:
                    parse_error = "VERIFICATION_JSON must be a JSON object or array."
            except json.JSONDecodeError as exc:
                parse_error = f"Invalid VERIFICATION_JSON: {exc}"
    return last_payload, parse_error


def _classify_script_result(
    returncode: int,
    stdout_text: str,
    stderr_text: str,
    timed_out: bool,
    payload: Optional[Dict[str, Any]],
    parse_error: Optional[str],
) -> Tuple[str, List[Dict[str, Any]], str]:
    combined = f"{stdout_text}\n{stderr_text}".strip()
    checks: List[Dict[str, Any]] = []
    if payload and isinstance(payload.get("checks"), list):
        checks = [c for c in payload["checks"] if isinstance(c, dict)]

    has_unit_marker = _contains_any(combined, UNIT_ERROR_MARKERS)
    has_mismatch_marker = _contains_any(combined, MISMATCH_MARKERS)

    payload_status = str(payload.get("status", "")).strip().lower() if payload else ""
    payload_ok = payload.get("ok") if payload else None

    check_has_unit_warn = any(
        str(c.get("status", "")).lower() == "unit_warning" for c in checks
    )
    check_has_mismatch = any(
        str(c.get("status", "")).lower() == "mismatch" or c.get("ok") is False
        for c in checks
    )

    if has_unit_marker or payload_status == "unit_warning" or check_has_unit_warn:
        status = "unit_warning"
    elif (
        timed_out
        or returncode != 0
        or has_mismatch_marker
        or payload_status == "mismatch"
        or payload_ok is False
        or check_has_mismatch
        or parse_error is not None
    ):
        status = "mismatch"
    else:
        status = "verified"

    if not checks:
        detail = ""
        if timed_out:
            detail = "Script timed out."
        elif parse_error:
            detail = parse_error
        elif status != "verified":
            lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
            detail = lines[-1] if lines else f"Exited with code {returncode}."
        checks.append(
            {
                "name": "script_execution",
                "status": status,
                "returncode": returncode,
                "detail": detail,
            }
        )

    if status == "verified":
        summary = "Tum sayisal ve birim kontrolleri gecti."
    else:
        summary_parts: List[str] = []
        if payload and payload.get("summary"):
            summary_parts.append(str(payload["summary"]))
        elif timed_out:
            summary_parts.append("Dogrulama betigi zaman asimina ugradi")
        else:
            for c in checks:
                if c.get("status") in ("unit_warning", "mismatch") or c.get("ok") is False:
                    name = c.get("name", "check")
                    detail = c.get("detail") or c.get("error") or c.get("status")
                    summary_parts.append(f"{name}: {detail}")
                    break
            if not summary_parts:
                lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
                summary_parts.append(lines[-1] if lines else f"returncode={returncode}")
        summary = f"[{status}] " + "; ".join(summary_parts)

    return status, checks, summary


def cmd_verify_script(args: argparse.Namespace) -> Dict[str, Any]:
    script_path = Path(args.script).resolve()
    target = args.target or (Path(args.md).name if args.md else script_path.name)

    if not script_path.is_file():
        summary = f"[mismatch] Dogrulama betigi bulunamadi: {script_path.name}"
        return {
            "target": target,
            "status": "mismatch",
            "checks": [
                {
                    "name": "script_exists",
                    "status": "mismatch",
                    "detail": f"File not found: {script_path}",
                }
            ],
            "output": f"File not found: {script_path}",
            "summary": summary,
            "md_path": str(Path(args.md).resolve()) if args.md else "",
            "timestamp": _now_str(),
        }

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    timed_out = False
    stdout_text = ""
    stderr_text = ""
    returncode = 0

    try:
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            cwd=str(script_path.parent),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
        )
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
        returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        returncode = -1
        stdout_text = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr_text = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        stderr_text = (stderr_text + f"\nTimeoutExpired after {args.timeout}s").strip()

    payload, parse_error = _extract_verification_json(stdout_text)
    status, checks, summary = _classify_script_result(
        returncode=returncode,
        stdout_text=stdout_text,
        stderr_text=stderr_text,
        timed_out=timed_out,
        payload=payload,
        parse_error=parse_error,
    )

    combined_output = "\n".join(part for part in (stdout_text.strip(), stderr_text.strip()) if part)
    return {
        "target": target,
        "status": status,
        "checks": checks,
        "output": _truncate(combined_output),
        "summary": summary,
        "md_path": str(Path(args.md).resolve()) if args.md else "",
        "timestamp": _now_str(),
    }


def _load_spec(spec_arg: str) -> Any:
    raw = spec_arg.strip()
    is_json_literal = raw.startswith("{") or raw.startswith("[")
    if not is_json_literal:
        try:
            candidate = Path(spec_arg)
            if candidate.is_file():
                raw = candidate.read_text(encoding="utf-8-sig")
        except OSError:
            pass
    return json.loads(raw)


def _eval_single_check(ureg: pint.UnitRegistry, item: Dict[str, Any], idx: int) -> Dict[str, Any]:
    name = str(item.get("name") or f"check_{idx + 1}")
    lhs_raw = item.get("lhs")
    rhs_raw = item.get("rhs")
    unit_lhs_str = str(item.get("unit_lhs") or "dimensionless").strip() or "dimensionless"
    unit_rhs_str = str(item.get("unit_rhs") or "dimensionless").strip() or "dimensionless"
    tol = float(item.get("tol", 1e-6))

    result: Dict[str, Any] = {
        "name": name,
        "lhs": str(lhs_raw),
        "rhs": str(rhs_raw),
        "unit_lhs": unit_lhs_str,
        "unit_rhs": unit_rhs_str,
        "tol": tol,
    }

    if lhs_raw is None or rhs_raw is None:
        result["status"] = "mismatch"
        result["detail"] = "Missing 'lhs' or 'rhs' expression."
        return result

    try:
        u_lhs = ureg.Unit(unit_lhs_str)
        u_rhs = ureg.Unit(unit_rhs_str)
    except Exception as exc:
        result["status"] = "unit_warning"
        result["detail"] = f"Undefined or invalid unit ({type(exc).__name__}): {exc}"
        return result

    if not u_lhs.is_compatible_with(u_rhs):
        result["status"] = "unit_warning"
        result["detail"] = (
            f"Incompatible dimensions: '{unit_lhs_str}' ({u_lhs.dimensionality}) "
            f"vs '{unit_rhs_str}' ({u_rhs.dimensionality})."
        )
        return result

    try:
        lhs_expr = sympy.sympify(str(lhs_raw), locals=SYMPY_LOCALS)
        rhs_expr = sympy.sympify(str(rhs_raw), locals=SYMPY_LOCALS)
    except Exception as exc:
        result["status"] = "mismatch"
        result["detail"] = f"SymPy parse error: {exc}"
        return result

    has_symbols = bool(lhs_expr.free_symbols or rhs_expr.free_symbols)

    if has_symbols:
        try:
            factor = float(ureg.Quantity(1.0, u_lhs).to(u_rhs).magnitude)
            result["conversion_factor"] = factor
            diff_expr = sympy.simplify(lhs_expr * sympy.Float(factor) - rhs_expr)
            if diff_expr == 0 or sympy.simplify(lhs_expr * sympy.nsimplify(factor) - rhs_expr) == 0:
                result["status"] = "verified"
                result["detail"] = "Symbolic and dimensional check passed."
                return result
            result["status"] = "mismatch"
            result["detail"] = f"Symbolic difference non-zero: {diff_expr}"
            return result
        except pint.errors.PintError as exc:
            result["status"] = "unit_warning"
            result["detail"] = f"Pint unit conversion error: {exc}"
            return result
        except Exception as exc:
            result["status"] = "mismatch"
            result["detail"] = f"Symbolic evaluation error: {exc}"
            return result

    try:
        lhs_num = sympy.N(lhs_expr)
        rhs_num = sympy.N(rhs_expr)

        lhs_complex = complex(lhs_num)
        rhs_complex = complex(rhs_num)
        if abs(lhs_complex.imag) > 1e-12 or abs(rhs_complex.imag) > 1e-12:
            factor = float(ureg.Quantity(1.0, u_lhs).to(u_rhs).magnitude)
            diff_val = abs(lhs_complex * factor - rhs_complex)
            result["conversion_factor"] = factor
            result["abs_diff"] = diff_val
            if diff_val <= tol:
                result["status"] = "verified"
                result["detail"] = "Complex numeric and dimensional check passed."
            else:
                result["status"] = "mismatch"
                result["detail"] = f"Complex numeric mismatch: |lhs - rhs| = {diff_val:.6g} > {tol}"
            return result

        lhs_real = float(lhs_complex.real)
        rhs_real = float(rhs_complex.real)
        converted_qty = ureg.Quantity(lhs_real, u_lhs).to(u_rhs)
        lhs_converted = float(converted_qty.magnitude)

        try:
            result["conversion_factor"] = float(ureg.Quantity(1.0, u_lhs).to(u_rhs).magnitude)
        except pint.errors.OffsetUnitCalculusError:
            result["conversion_factor"] = None

        abs_diff = abs(lhs_converted - rhs_real)
        result["lhs_converted"] = lhs_converted
        result["rhs_value"] = rhs_real
        result["abs_diff"] = abs_diff

        if np.isfinite(abs_diff) and abs_diff <= tol:
            result["status"] = "verified"
            result["detail"] = "Numeric and dimensional check passed."
        else:
            result["status"] = "mismatch"
            result["detail"] = (
                f"Numeric mismatch: {lhs_converted:.8g} {unit_rhs_str} "
                f"vs {rhs_real:.8g} {unit_rhs_str} (|diff|={abs_diff:.6g} > tol={tol})"
            )
        return result
    except pint.errors.PintError as exc:
        result["status"] = "unit_warning"
        result["detail"] = f"Pint unit error: {exc}"
        return result
    except Exception as exc:
        result["status"] = "mismatch"
        result["detail"] = f"Numeric evaluation error: {exc}"
        return result


def cmd_eval_json(args: argparse.Namespace) -> Dict[str, Any]:
    target = args.target or (Path(args.md).name if args.md else "eval-json")
    try:
        spec_data = _load_spec(args.spec)
    except Exception as exc:
        return {
            "target": target,
            "status": "mismatch",
            "checks": [{"name": "spec_parse", "status": "mismatch", "detail": str(exc)}],
            "output": f"Spec parse error: {exc}",
            "summary": f"[mismatch] Spec JSON okunamadi: {exc}",
            "md_path": str(Path(args.md).resolve()) if args.md else "",
            "timestamp": _now_str(),
        }

    if isinstance(spec_data, list):
        raw_checks = spec_data
    elif isinstance(spec_data, dict):
        raw_checks = spec_data.get("checks", [])
    else:
        raw_checks = []

    if not isinstance(raw_checks, list) or not raw_checks:
        return {
            "target": target,
            "status": "mismatch",
            "checks": [
                {
                    "name": "spec_checks",
                    "status": "mismatch",
                    "detail": "Spec must contain a non-empty 'checks' list.",
                }
            ],
            "output": "No checks found in spec.",
            "summary": "[mismatch] Kontrol listesi bos veya gecersiz.",
            "md_path": str(Path(args.md).resolve()) if args.md else "",
            "timestamp": _now_str(),
        }

    ureg = pint.UnitRegistry()
    checks: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_checks):
        if not isinstance(item, dict):
            checks.append(
                {
                    "name": f"check_{idx + 1}",
                    "status": "mismatch",
                    "detail": "Check entry must be a JSON object.",
                }
            )
            continue
        checks.append(_eval_single_check(ureg, item, idx))

    if any(c.get("status") == "unit_warning" for c in checks):
        status = "unit_warning"
    elif any(c.get("status") == "mismatch" for c in checks):
        status = "mismatch"
    else:
        status = "verified"

    failed = [c for c in checks if c.get("status") != "verified"]
    if not failed:
        summary = f"Tum {len(checks)} kontrol basariyla dogrulandi."
    else:
        first = failed[0]
        summary = f"[{status}] {first.get('name')}: {first.get('detail')}"

    return {
        "target": target,
        "status": status,
        "checks": checks,
        "output": summary,
        "summary": summary,
        "md_path": str(Path(args.md).resolve()) if args.md else "",
        "timestamp": _now_str(),
    }


def _update_state_file(state_dir: str, record: Dict[str, Any]) -> None:
    state_path = Path(state_dir)
    state_path.mkdir(parents=True, exist_ok=True)
    log_file = state_path / "sayisal-dogrulama.json"

    records: List[Dict[str, Any]] = []
    if log_file.is_file():
        try:
            raw = log_file.read_text(encoding="utf-8-sig").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    records = [r for r in parsed if isinstance(r, dict)]
                elif isinstance(parsed, dict):
                    records = [parsed]
        except Exception:
            records = []

    target = record.get("target", "")
    md_path = record.get("md_path", "")
    if target:
        records = [
            r
            for r in records
            if not (r.get("target") == target and r.get("md_path", "") == md_path)
        ]

    stored_entry = {
        "target": target,
        "status": record.get("status"),
        "checks": record.get("checks", []),
        "output": record.get("output", ""),
        "md_path": md_path,
        "timestamp": record.get("timestamp", _now_str()),
    }
    records.append(stored_entry)
    records = records[-200:]

    log_file.write_text(
        json.dumps(records, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _annotate_markdown(md_path_str: str, summary: str) -> None:
    md_path = Path(md_path_str)
    md_path.parent.mkdir(parents=True, exist_ok=True)

    existing = ""
    if md_path.is_file():
        existing = md_path.read_text(encoding="utf-8-sig")

    cleaned = WARNING_TAG_RE.sub("\n\n", existing).strip()
    tag = f"<!-- DOGRULAMA_UYARISI: {_sanitize_comment_text(summary)} -->"

    done_match = DONE_TAG_RE.search(cleaned)
    if done_match:
        body = cleaned[: done_match.start()].rstrip()
        done_tag = done_match.group(1)
        if body:
            new_content = f"{body}\n\n{tag}\n\n{done_tag}\n"
        else:
            new_content = f"{tag}\n\n{done_tag}\n"
    else:
        if cleaned:
            new_content = f"{cleaned}\n\n{tag}\n"
        else:
            new_content = f"{tag}\n"

    md_path.write_text(new_content, encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Numerical and unit verification CLI using pint, sympy, and numpy."
    )
    parser.add_argument(
        "--allow-warn",
        action="store_true",
        default=False,
        help="Exit with code 0 even on unit_warning or mismatch.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_script = subparsers.add_parser(
        "verify-script",
        help="Execute a companion dogrulama.py script and inspect verification output.",
    )
    p_script.add_argument("--script", required=True, help="Path to dogrulama.py script.")
    p_script.add_argument("--md", default="", help="Optional solution .md path to annotate on failure.")
    p_script.add_argument("--state-dir", default="", help="Optional directory for sayisal-dogrulama.json.")
    p_script.add_argument("--target", default="", help="Optional target label for state tracking.")
    p_script.add_argument("--timeout", type=int, default=20, help="Subprocess timeout in seconds.")
    p_script.add_argument(
        "--allow-warn",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Exit with code 0 even on unit_warning or mismatch.",
    )

    p_eval = subparsers.add_parser(
        "eval-json",
        help="Evaluate a JSON list/object of pint + sympy verification checks.",
    )
    p_eval.add_argument("--spec", required=True, help="JSON string or path to JSON spec file.")
    p_eval.add_argument("--md", default="", help="Optional solution .md path to annotate on failure.")
    p_eval.add_argument("--state-dir", default="", help="Optional directory for sayisal-dogrulama.json.")
    p_eval.add_argument("--target", default="", help="Optional target label for state tracking.")
    p_eval.add_argument(
        "--allow-warn",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Exit with code 0 even on unit_warning or mismatch.",
    )

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "verify-script":
        result = cmd_verify_script(args)
    elif args.command == "eval-json":
        result = cmd_eval_json(args)
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    if args.state_dir:
        _update_state_file(args.state_dir, result)

    if args.md and result.get("status") != "verified":
        _annotate_markdown(args.md, result.get("summary", ""))

    print(json.dumps(result, ensure_ascii=False, indent=2))

    if result.get("status") == "verified" or getattr(args, "allow_warn", False):
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
