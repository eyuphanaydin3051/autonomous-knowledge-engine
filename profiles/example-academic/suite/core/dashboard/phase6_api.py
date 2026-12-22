"""Phase 6 API module for Autonomous Knowledge Engine (AKE) Dashboard.

Provides backend handlers for:
- `POST /api/actions/fix-latex`: 4-stage visual TikZ locator (`figure_locator.py`),
  staging-isolated LaTeX repair & compilation, Before/After PNG proof, and
  approval button payload.
- `POST /api/actions/audit-excel`: 0-token Excel X-Ray and Audit-First staging
  verification (`excel_xray.py`) returning mandatory 3 verdicts
  (`BUG_CONFIRMED`, `NO_BUG_FOUND`, `AMBIGUOUS`).
- `POST /api/telegram/ingest`: <= 50 MB Telegram document/photo ingestion into
  the workspace with `urgent_telegram` FastLane scope lock.
- `get_telegram_status`: Read-only readiness check for the Dashboard UI.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CORE_ROOT = Path(__file__).resolve().parent.parent.parent
ORCHESTRATOR_DIR = CORE_ROOT / "core" / "orchestrator"
TELEGRAM_DIR = CORE_ROOT / "core" / "integrations" / "telegram"

for _p in (str(ORCHESTRATOR_DIR), str(TELEGRAM_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import action_router  # type: ignore
import excel_xray  # type: ignore
import figure_locator  # type: ignore

_SAFE_COURSE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.\-]")
_NODE_AT_RE = re.compile(
    r"(\\node\b[^;]*?\bat\s*\(\s*)(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)(\s*\))"
)
_PDFLATEX_CLEAN_EXTS = (".aux", ".log", ".out", ".toc")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_inside(parent: Path, child: Path, allow_equal: bool = False) -> bool:
    try:
        p_res = parent.resolve()
        c_res = child.resolve()
        p_str = str(p_res)
        c_str = str(c_res)
        if os.name == "nt":
            p_str = p_str.lower()
            c_str = c_str.lower()
        if not allow_equal and p_str == c_str:
            return False
        return os.path.commonpath([p_str, c_str]) == p_str
    except Exception:
        return False


def _sanitize_filename(name: str, fallback: str = "telegram_upload.bin") -> str:
    base = Path(str(name or "").strip()).name
    if not base:
        base = fallback
    tr_map = str.maketrans(
        {
            "ç": "c",
            "Ç": "C",
            "ğ": "g",
            "Ğ": "G",
            "ı": "i",
            "İ": "I",
            "ö": "o",
            "Ö": "O",
            "ş": "s",
            "Ş": "S",
            "ü": "u",
            "Ü": "U",
        }
    )
    base = base.translate(tr_map)
    stem = _SAFE_FILENAME_RE.sub("_", Path(base).stem).strip("_") or "dosya"
    ext = _SAFE_FILENAME_RE.sub("", Path(base).suffix.lower())
    return f"{stem}{ext}"


def _resolve_pdflatex(config_path: Optional[Path]) -> str:
    if config_path and config_path.is_file():
        cfg = action_router.load_yaml_file(config_path)
        paths = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
        cand = str(paths.get("pdflatex_exe") or "").strip()
        if cand and cand.lower() != "auto":
            expanded = os.path.expandvars(cand)
            if Path(expanded).is_file():
                return expanded
            found = shutil.which(expanded)
            if found:
                return found

    found_sys = shutil.which("pdflatex") or shutil.which("pdflatex.exe")
    if found_sys:
        return found_sys

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    cands = [
        Path(local_app) / "Programs" / "MiKTeX" / "miktex" / "bin" / "x64" / "pdflatex.exe"
        if local_app
        else None,
        Path(r"C:\Program Files\MiKTeX\miktex\bin\x64\pdflatex.exe"),
    ]
    for c in cands:
        if c is not None and c.is_file():
            return str(c)
    return "pdflatex"


def _compile_tex_staging(pdflatex_exe: str, tex_file: Path, passes: int = 2) -> Tuple[bool, Optional[Path], str]:
    work_dir = tex_file.parent
    pdf_path = work_dir / f"{tex_file.stem}.pdf"
    last_out = ""
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 90,
        "cwd": str(work_dir),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    for _ in range(max(1, passes)):
        try:
            proc = subprocess.run(
                [
                    pdflatex_exe,
                    "-interaction=nonstopmode",
                    "-halt-on-error",
                    f"-output-directory={work_dir}",
                    str(tex_file),
                ],
                **kwargs,
            )
            last_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
            if proc.returncode != 0:
                return False, None, "\n".join(last_out.splitlines()[-25:])
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, None, str(exc)

    for ext in _PDFLATEX_CLEAN_EXTS:
        aux_f = work_dir / f"{tex_file.stem}{ext}"
        if aux_f.is_file():
            try:
                aux_f.unlink()
            except OSError:
                pass

    return pdf_path.is_file(), (pdf_path if pdf_path.is_file() else None), ""


def _auto_separate_tikz_nodes(tex_text: str) -> Tuple[str, bool]:
    """Deterministic surgical spacing repair when TikZ nodes sit too close together."""
    lines = tex_text.splitlines(keepends=True)
    node_entries: List[Tuple[int, re.Match[str], float, float]] = []
    for idx, line in enumerate(lines):
        m = _NODE_AT_RE.search(line)
        if m:
            try:
                x = float(m.group(2))
                y = float(m.group(3))
                node_entries.append((idx, m, x, y))
            except ValueError:
                continue

    changed = False
    if len(node_entries) >= 2:
        min_dx = 3.8
        # Group near-same-y nodes and spread horizontally when too close
        placed: List[Tuple[float, float]] = []
        for line_idx, m, x, y in node_entries:
            new_x, new_y = x, y
            while any(abs(new_x - px) < min_dx and abs(new_y - py) < 1.2 for px, py in placed):
                new_x = round(new_x + min_dx, 2)
                changed = True
            placed.append((new_x, new_y))
            if new_x != x or new_y != y:
                old_line = lines[line_idx]
                rep = f"{m.group(1)}{new_x:g},{new_y:g}{m.group(4)}"
                lines[line_idx] = old_line[: m.start()] + rep + old_line[m.end() :]

    result = "".join(lines)
    if not changed and "\\begin{tikzpicture}[" not in result and "\\begin{tikzpicture}" in result:
        result = result.replace("\\begin{tikzpicture}", "\\begin{tikzpicture}[node distance=3.2cm]", 1)
        changed = True
    return result, changed


def _resolve_workspace_course_file(
    root_dir: Path, raw_path: str, allowed_exts: Sequence[str]
) -> Tuple[Optional[Path], Optional[str]]:
    raw = str(raw_path or "").strip()
    if not raw:
        return None, "Dosya yolu boş olamaz."
    p = Path(raw)
    cand = p.resolve() if p.is_absolute() else (root_dir / p).resolve()
    if not _is_inside(root_dir, cand, allow_equal=False):
        return None, "Güvenlik engeli: Yol çalışma dizini dışına çıkamaz."
    if not cand.is_file():
        return None, f"Dosya bulunamadı: {raw}"
    if cand.suffix.lower() not in allowed_exts:
        return None, f"Desteklenmeyen dosya uzantısı ({cand.suffix}); beklenen: {', '.join(allowed_exts)}"
    return cand, None


def _infer_course_from_rel(root_dir: Path, file_path: Path) -> str:
    try:
        rel = file_path.resolve().relative_to(root_dir.resolve())
        if rel.parts and not rel.parts[0].startswith("."):
            return rel.parts[0]
    except Exception:
        pass
    return "General"


def _discover_matching_pdf(root_dir: Path, tex_path: Path, explicit_pdf: str = "") -> Optional[Path]:
    if explicit_pdf.strip():
        cand, err = _resolve_workspace_course_file(root_dir, explicit_pdf, (".pdf",))
        if err is None and cand is not None:
            return cand
    sibling = tex_path.with_suffix(".pdf")
    if sibling.is_file():
        return sibling.resolve()
    # Look under neighboring PDF folders
    parent = tex_path.parent
    for check_dir in (
        parent.parent / "PDF",
        parent / "PDF",
        parent.parent,
    ):
        if check_dir.is_dir():
            for hit in check_dir.rglob(f"{tex_path.stem}.pdf"):
                if hit.is_file():
                    return hit.resolve()
    return None


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def get_telegram_status(config_path: Optional[Path], state_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Return non-secret Telegram bot readiness + live process status for Dashboard."""
    cfg = action_router.load_telegram_runtime_config(config_arg=config_path, core_root=CORE_ROOT)
    tg = cfg["telegram"]
    env = cfg["env"]
    has_token = not action_router.is_missing_or_placeholder(env.get("bot_token", ""))
    allowed_int = action_router._parse_strict_int(env.get("allowed_user_id_raw", ""))
    has_user = bool(allowed_int is not None and allowed_int > 0)

    sdir = Path(state_dir).resolve() if state_dir else Path(cfg.get("state_dir", CORE_ROOT)).resolve()
    lock_file = sdir / ".telegram-bot.lock"
    log_file = sdir / "telegram-bot.log"
    bot_pid: Optional[int] = None
    bot_running = False
    if lock_file.is_file():
        try:
            raw_txt = lock_file.read_text(encoding="utf-8", errors="ignore").strip()
            m_pid = re.search(r"(\d+)", raw_txt)
            if m_pid:
                cand_pid = int(m_pid.group(1))
                if _is_pid_running(cand_pid):
                    bot_pid = cand_pid
                    bot_running = True
        except Exception:
            pass

    last_log_at = ""
    if log_file.is_file():
        try:
            last_log_at = datetime.fromtimestamp(log_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            last_log_at = ""

    return {
        "enabled": bool(tg["enabled"]),
        "hasToken": has_token,
        "hasAllowedUser": has_user,
        "configured": bool(has_token and has_user),
        "ready": bool(tg["enabled"] and has_token and has_user),
        "running": bot_running,
        "pid": bot_pid,
        "lastLogAt": last_log_at,
        "pollIntervalSec": tg["poll_interval_sec"],
        "staleCommandMinutes": tg["stale_command_minutes"],
    }


def handle_fix_latex(
    root_dir: Path,
    state_dir: Path,
    config_path: Optional[Path],
    body: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    """Run 4-stage visual TikZ locator and staging-isolated repair/proof."""
    root_dir = Path(root_dir).resolve()
    _ = Path(state_dir).resolve()

    raw_tex = str(body.get("texPath") or body.get("tex_path") or body.get("path") or "").strip()
    tex_path, err = _resolve_workspace_course_file(root_dir, raw_tex, (".tex",))
    if err or tex_path is None:
        return 400, {"ok": False, "message": err or "Geçersiz .tex yolu."}

    query = str(body.get("query") or "").strip()
    fix_mode = str(body.get("fixMode") or body.get("fix_mode") or "auto").strip().lower()
    patched_content = body.get("patchedContent") or body.get("replacement_tex")
    raw_pdf = str(body.get("pdfPath") or body.get("pdf_path") or "").strip()
    before_pdf = _discover_matching_pdf(root_dir, tex_path, raw_pdf)
    conversation_id = str(body.get("conversationId") or body.get("conversation_id") or "").strip()

    ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    short_hash = hashlib.sha1(f"{tex_path}|{ts_tag}".encode("utf-8")).hexdigest()[:6]
    job_id = f"tikz_{ts_tag}_{short_hash}"
    staging_dir = (root_dir / ".agent" / "staging" / job_id).resolve()
    staging_dir.mkdir(parents=True, exist_ok=True)
    collage_out = staging_dir / f"{tex_path.stem}_collage.png"

    locate_res = figure_locator.locate_figures_pipeline(
        tex_path=tex_path,
        pdf_path=before_pdf,
        query=query,
        work_dir=staging_dir,
        collage_out=collage_out,
    )

    stage2 = locate_res.get("stage2_issues") or {}
    overlaps = int(stage2.get("total_overlaps") or 0)
    overflows = int(stage2.get("total_overflows") or 0)

    if fix_mode == "locate":
        return 200, {
            "ok": True,
            "mode": "locate",
            "job_id": job_id,
            "texPath": str(tex_path),
            "beforePdf": str(before_pdf) if before_pdf else None,
            "locate": locate_res,
            "collagePng": locate_res.get("collage_png"),
            "beforeAfterPng": None,
            "needsDisambiguation": bool(locate_res.get("needs_disambiguation")),
            "message": (
                f"Kademe 1-3 tamamlandı: {len(locate_res.get('stage1_figures', []))} figür, "
                f"{overlaps} çakışma, {overflows} taşma."
            ),
        }

    orig_tex_text = tex_path.read_text(encoding="utf-8", errors="replace")
    staged_tex = staging_dir / tex_path.name
    repaired_applied = False

    if isinstance(patched_content, str) and patched_content.strip():
        new_tex_text = patched_content
        repaired_applied = True
    else:
        new_tex_text, repaired_applied = _auto_separate_tikz_nodes(orig_tex_text)

    staged_tex.write_text(new_tex_text, encoding="utf-8")

    pdflatex_exe = _resolve_pdflatex(config_path)
    compile_ok, staged_pdf, compile_err = _compile_tex_staging(pdflatex_exe, staged_tex, passes=2)
    if not compile_ok or staged_pdf is None:
        manifest = {
            "job_id": job_id,
            "course": _infer_course_from_rel(root_dir, tex_path),
            "job_type": "TikZ",
            "target_name": tex_path.name,
            "created_at": _utc_now_iso(),
            "require_approval": True,
            "status": "failed_validation",
            "error": compile_err or "pdflatex derlemesi başarısız.",
            "outputs": [],
        }
        (staging_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return 422, {
            "ok": False,
            "job_id": job_id,
            "locate": locate_res,
            "compileError": compile_err,
            "message": f"Staging pdflatex derlemesi başarısız: {compile_err[:200]}",
        }

    after_issues = figure_locator.scan_pdf_visual_issues(staged_pdf)
    before_after_png: Optional[str] = None
    compare_page = 1
    compare_bbox: Optional[List[float]] = None
    cands = stage2.get("candidates") or []
    if cands:
        compare_page = int(cands[0].get("page") or 1)
        compare_bbox = cands[0].get("bbox")
    elif locate_res.get("collage_candidates"):
        compare_page = int(locate_res["collage_candidates"][0].get("page") or 1)

    if before_pdf is not None and before_pdf.is_file():
        ba_out = staging_dir / f"{tex_path.stem}_before_after.png"
        try:
            ba_meta = figure_locator.render_before_after_png(
                before_pdf=before_pdf,
                after_pdf=staged_pdf,
                page_num=compare_page,
                out_png=ba_out,
                bbox=compare_bbox,
            )
            before_after_png = ba_meta.get("out_png")
        except Exception:
            before_after_png = None

    outputs: List[Dict[str, str]] = [
        {"staged_path": str(staged_tex), "final_path": str(tex_path)}
    ]
    if before_pdf is not None:
        outputs.append({"staged_path": str(staged_pdf), "final_path": str(before_pdf)})
    else:
        outputs.append({"staged_path": str(staged_pdf), "final_path": str(tex_path.with_suffix(".pdf"))})

    manifest = {
        "job_id": job_id,
        "course": _infer_course_from_rel(root_dir, tex_path),
        "job_type": "TikZ",
        "target_name": tex_path.name,
        "created_at": _utc_now_iso(),
        "is_deliverable": True,
        "require_approval": True,
        "status": "ready_for_approval",
        "collage_png": locate_res.get("collage_png"),
        "before_after_png": before_after_png,
        "outputs": outputs,
    }
    if conversation_id:
        manifest["conversation_id"] = conversation_id
        manifest["resume_cmd"] = f"agy --conversation {conversation_id}"

    (staging_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    buttons = action_router.build_approval_buttons("tikz", job_id)
    after_overlaps = int(after_issues.get("total_overlaps") or 0)
    return 200, {
        "ok": True,
        "mode": fix_mode,
        "job_id": job_id,
        "repaired": repaired_applied,
        "texPath": str(tex_path),
        "beforePdf": str(before_pdf) if before_pdf else None,
        "stagedTex": str(staged_tex),
        "stagedPdf": str(staged_pdf),
        "beforeOverlaps": overlaps,
        "afterOverlaps": after_overlaps,
        "locate": locate_res,
        "afterIssues": after_issues,
        "collagePng": locate_res.get("collage_png"),
        "beforeAfterPng": before_after_png,
        "needsDisambiguation": bool(locate_res.get("needs_disambiguation")),
        "approval_buttons": buttons,
        "resume_cmd": f"agy --conversation {conversation_id}" if conversation_id else None,
        "message": (
            f"TikZ staging onarımı hazır ({job_id}): önce {overlaps} çakışma -> sonra {after_overlaps} çakışma."
        ),
    }


def handle_audit_excel(
    root_dir: Path,
    state_dir: Path,
    body: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    """Run 0-token X-Ray and mandatory 3-verdict Audit-First Excel check."""
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()

    raw_file = str(body.get("filePath") or body.get("file_path") or body.get("path") or "").strip()
    xlsx_path, err = _resolve_workspace_course_file(root_dir, raw_file, (".xlsx", ".xlsm"))
    if err or xlsx_path is None:
        return 400, {"ok": False, "message": err or "Geçersiz Excel dosya yolu."}

    sheet = str(body.get("sheet") or "").strip()
    cell = str(body.get("cell") or "").strip()
    expected_formula = body.get("expectedFormula") or body.get("expected_formula")
    if expected_formula is not None:
        expected_formula = str(expected_formula).strip() or None
    apply_fix = bool(body.get("applyStagingFix", True))
    use_com = bool(body.get("useCom", False))

    xray = excel_xray.extract_xray(xlsx_path=xlsx_path, sheet=sheet, cell=cell)
    audit = excel_xray.audit_workbook(
        xlsx_path=xlsx_path,
        workspace_root=root_dir,
        state_dir=state_dir,
        sheet=sheet,
        cell=cell,
        expected_formula=expected_formula,
        apply_staging_fix=apply_fix,
        use_com=use_com,
    )
    if not audit.get("ok"):
        return 500, {
            "ok": False,
            "verdict": audit.get("verdict", "ERROR"),
            "xray": xray,
            "audit": audit,
            "message": audit.get("error", "Excel denetimi başarısız."),
        }

    verdict = audit.get("verdict", "NO_BUG_FOUND")
    if verdict == "BUG_CONFIRMED":
        msg = (
            f"BUG_CONFIRMED: {audit.get('bug_count', 0)} formül hatası tespit edildi "
            "ve düzeltme staging alanına alındı (orijinal dosya korundu)."
        )
    elif verdict == "AMBIGUOUS":
        msg = "AMBIGUOUS: Birden fazla yorum bulundu; orijinal dosyaya dokunulmadı, kararınız bekleniyor."
    else:
        msg = f"NO_BUG_FOUND: {audit.get('checked_cells_count', 0)} hücre doğrulandı, hata yok (dosyaya dokunulmadı)."

    return 200, {
        "ok": True,
        "verdict": verdict,
        "file": str(xlsx_path),
        "original_modified": bool(audit.get("original_modified", False)),
        "xray": xray,
        "audit": audit,
        "staging": audit.get("staging"),
        "approval_buttons": audit.get("approval_buttons", []),
        "message": msg,
    }


def _match_course_from_hints(courses: Sequence[str], explicit_course: str, *texts: str) -> str:
    clean_exp = str(explicit_course or "").strip()
    if clean_exp:
        for c in courses:
            if c.lower() == clean_exp.lower():
                return c
        if _SAFE_COURSE_RE.fullmatch(clean_exp) and clean_exp not in (".", ".."):
            return clean_exp

    haystack = " ".join(t for t in texts if t).lower()
    for c in courses:
        tokens = [c.lower(), c.lower().replace("_", ""), c.lower().replace("_", " ")]
        if any(tok and tok in haystack for tok in tokens):
            return c
    # Also match 3-digit course numbers (e.g. "101f26phase1.pdf" -> "XX_101")
    for c in courses:
        digits = re.sub(r"[^0-9]", "", c)
        if len(digits) >= 3 and re.search(rf"(?<!\d){re.escape(digits)}(?!\d)", haystack):
            return c

    return ""


def handle_telegram_ingest(
    root_dir: Path,
    state_dir: Path,
    courses: Sequence[str],
    body: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    """Ingest a <= 50 MB Telegram file and enqueue as scoped `urgent_telegram` FastLane job."""
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()

    raw_name = str(body.get("fileName") or body.get("file_name") or "").strip()
    caption = str(body.get("caption") or "").strip()
    explicit_course = str(body.get("course") or "").strip()
    kind = str(body.get("kind") or "document").strip().lower()
    reported_size = body.get("fileSize") if "fileSize" in body else body.get("file_size")

    raw_b64 = body.get("contentBase64") or body.get("content_base64")
    local_path_raw = str(body.get("localPath") or body.get("local_path") or "").strip()

    raw_bytes: Optional[bytes] = None
    if isinstance(raw_b64, str) and raw_b64.strip():
        try:
            raw_bytes = base64.b64decode(raw_b64.strip(), validate=True)
        except Exception:
            return 400, {"ok": False, "message": "Geçersiz contentBase64 verisi."}

    valid_sz, sz_err = action_router.validate_telegram_file_size(
        int(reported_size) if reported_size is not None else None,
        file_bytes=raw_bytes,
    )
    if not valid_sz:
        return 413, {"ok": False, "rejected": True, "reason": "file_too_large", "message": sz_err}

    safe_name = _sanitize_filename(
        raw_name or (Path(local_path_raw).name if local_path_raw else "telegram_upload.pdf")
    )
    course = _match_course_from_hints(courses, explicit_course, caption, safe_name)
    if not course:
        return 400, {
            "ok": False,
            "needs_course": True,
            "message": "Hedef ders belirlenemedi (varsayılan ders ataması kapalı). Lütfen önce doğru dersi seçin.",
        }

    if course and (course in courses or _SAFE_COURSE_RE.fullmatch(course)):
        dest_dir = (root_dir / course / "00_Ham_Materyaller" / "Islenmeyi_Bekleyenler").resolve()
    else:
        dest_dir = root_dir
    if not _is_inside(root_dir, dest_dir, allow_equal=True):
        return 400, {"ok": False, "message": "Geçersiz hedef klasör."}
    dest_dir.mkdir(parents=True, exist_ok=True)

    dest_path = (dest_dir / safe_name).resolve()
    if dest_path.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest_path = (dest_dir / f"{dest_path.stem}_{stamp}{dest_path.suffix}").resolve()

    if raw_bytes is not None:
        dest_path.write_bytes(raw_bytes)
    elif local_path_raw:
        src_p = Path(local_path_raw).resolve()
        if not src_p.is_file() or not _is_inside(root_dir, src_p, allow_equal=False):
            return 400, {"ok": False, "message": "Geçersiz veya erişilemeyen localPath."}
        if src_p.stat().st_size > action_router.MAX_TELEGRAM_FILE_BYTES:
            return 413, {"ok": False, "rejected": True, "reason": "file_too_large", "message": "50 MB sınırı aşıldı."}
        shutil.copy2(src_p, dest_path)
    else:
        return 400, {"ok": False, "message": "contentBase64 veya localPath sağlanmalıdır."}

    job_type = "Gorsel" if kind == "photo" else "TelegramDosya"
    enqueue_res = action_router.enqueue_scoped_telegram_job(
        state_dir=state_dir,
        workspace_root=root_dir,
        course=course,
        allowed_target=dest_path,
        job_type=job_type,
        prompt_context=caption,
    )

    return 200, {
        "ok": True,
        "course": course,
        "fileName": dest_path.name,
        "destPath": str(dest_path),
        "lane": "FastLane",
        "source": "urgent_telegram",
        "allowedTarget": str(dest_path),
        "queue": enqueue_res,
        "message": f"Telegram dosyası FastLane kuyruğuna alındı: {course}/{dest_path.name}",
    }
