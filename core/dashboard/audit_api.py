"""Audit Registry, Exam Pack, and Agent Dispatch API module for AKE Dashboard.

Implements:
- `GET  /api/audit/files`: List all processed `.md`/`.tex`/project report files per
  course with SHA-256 change detection (`audited`, `pending`,
  `modified_needs_reaudit`) and `force_next_audit` flags.
- `POST /api/audit/select`: Bulk set `force_next_audit` true/false in
  `.agent/scripts/audit-registry.json`.
- `POST /api/audit/run-selected`: Trigger immediate `DailyAudit -TargetFiles ...`
  detached watcher run for selected files.
- `GET  /api/exam-packs` & `POST /api/exam-packs/build`: List existing exam pack
  plans and compile a selected plan via `exam-pack.py build`.
- `POST /api/actions/dispatch-agent`: Enqueue an approved Telegram/Dashboard
  free-form agent task into `FastLane` (`urgent_telegram`) and run a scoped
  background `agy` worker that reports results back to Telegram.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CORE_ROOT = Path(__file__).resolve().parent.parent.parent
ORCHESTRATOR_DIR = CORE_ROOT / "core" / "orchestrator"
TELEGRAM_DIR = CORE_ROOT / "core" / "integrations" / "telegram"

for _p in (str(ORCHESTRATOR_DIR), str(TELEGRAM_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import action_router  # type: ignore

try:
    import notifier  # type: ignore
except Exception:
    notifier = None  # type: ignore

try:
    import figure_locator  # type: ignore
except Exception:
    figure_locator = None  # type: ignore

_REGISTRY_LOCK = threading.Lock()
_AUDIT_EXTS = frozenset({".md", ".tex"})
_AUDIT_SUBDIRS = (
    "01_Konu_Anlatimlari",
    "02_Odev_Cozumleri",
    "03_LaTeX_Kaynaklari",
    "04_Proje",
    "04_Projeler",
    "Projeler",
)
_AUDIT_SKIP_DIR_NAMES = frozenset({"05_eski_versiyonlar", "03_resmi_dokumanlar_ve_kilavuzlar", "__pycache__"})
_EXAM_PACK_RE = re.compile(r"(Sinav_Paketleri|_Sinav_Paketi|Sinav_Paketi_Plan)", re.IGNORECASE)
_SAFE_COURSE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _now_local_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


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


def _norm_rel_path(root_dir: Path, file_path: Path) -> str:
    rel = file_path.resolve().relative_to(root_dir.resolve())
    return str(rel).replace("\\", "/")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _read_json_safe(path: Path, default: Any) -> Any:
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


def load_audit_registry(state_dir: Path) -> Dict[str, Any]:
    reg_path = Path(state_dir).resolve() / "audit-registry.json"
    raw = _read_json_safe(reg_path, None)
    if not isinstance(raw, dict):
        return {"updated_at": None, "files": {}}
    files = raw.get("files")
    if not isinstance(files, dict):
        files = {}
    return {"updated_at": raw.get("updated_at"), "files": files}


def save_audit_registry(state_dir: Path, registry: Dict[str, Any]) -> None:
    reg_path = Path(state_dir).resolve() / "audit-registry.json"
    payload = {
        "updated_at": _now_local_iso(),
        "files": registry.get("files") if isinstance(registry.get("files"), dict) else {},
    }
    _write_json_atomic(reg_path, payload)


def _classify_category(rel_path: str) -> str:
    low = rel_path.lower()
    if "01_konu_anlatimlari" in low:
        return "Konu Anlatımı"
    if "02_odev_cozumleri" in low:
        return "Ödev / Çözüm"
    if "03_latex_kaynaklari" in low:
        return "LaTeX Kaynağı"
    if "proje" in low or "report" in low or "rapor" in low:
        return "Proje Raporu"
    return "Diğer"


def _discover_auditable_files(root_dir: Path, courses: Sequence[str]) -> List[Tuple[str, Path]]:
    discovered: List[Tuple[str, Path]] = []
    seen: set = set()
    root_res = Path(root_dir).resolve()

    for course in courses:
        c_dir = root_res / course
        if not c_dir.is_dir():
            continue
        for sub in _AUDIT_SUBDIRS:
            sub_dir = c_dir / sub
            if not sub_dir.is_dir():
                continue
            for p in sub_dir.rglob("*"):
                if not p.is_file():
                    continue
                if p.suffix.lower() not in _AUDIT_EXTS:
                    continue
                rel_str = _norm_rel_path(root_res, p)
                if _EXAM_PACK_RE.search(rel_str):
                    continue
                # Skip hidden / staging / cache / archive / official-guide directories
                if any(part.startswith(".") or part.lower() in _AUDIT_SKIP_DIR_NAMES for part in p.parts):
                    continue
                key = rel_str.lower() if os.name == "nt" else rel_str
                if key in seen:
                    continue
                seen.add(key)
                discovered.append((course, p))

    discovered.sort(key=lambda item: (item[0].lower(), item[1].name.lower()))
    return discovered


def list_audit_files(
    root_dir: Path,
    state_dir: Path,
    courses: Sequence[str],
    course_filter: str = "",
    status_filter: str = "",
) -> Dict[str, Any]:
    """Scan workspace files, detect SHA-256 drift, and return audit registry view."""
    root_res = Path(root_dir).resolve()
    state_res = Path(state_dir).resolve()

    with _REGISTRY_LOCK:
        reg = load_audit_registry(state_res)
        reg_files: Dict[str, Any] = dict(reg.get("files") or {})

    # Build case-insensitive lookup for Windows path safety
    ci_lookup: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for rk, rv in reg_files.items():
        if isinstance(rv, dict):
            norm_k = rk.replace("\\", "/")
            ci_lookup[norm_k.lower() if os.name == "nt" else norm_k] = (norm_k, rv)

    # Load terminology-registry.json for per-file terminology status column
    term_reg = _read_json_safe(state_res / "terminology-registry.json", {"files": {}})
    term_files = term_reg.get("files") if isinstance(term_reg, dict) else {}
    term_ci_lookup: Dict[str, Dict[str, Any]] = {}
    if isinstance(term_files, dict):
        for tk, tv in term_files.items():
            if isinstance(tv, dict):
                norm_tk = tk.replace("\\", "/")
                term_ci_lookup[norm_tk.lower() if os.name == "nt" else norm_tk] = tv

    discovered = _discover_auditable_files(root_res, courses)
    all_items: List[Dict[str, Any]] = []
    counts = {
        "total": 0,
        "audited": 0,
        "pending": 0,
        "modified": 0,
        "forced": 0,
    }

    for course, fpath in discovered:
        rel_path = _norm_rel_path(root_res, fpath)
        lk = rel_path.lower() if os.name == "nt" else rel_path
        entry_pair = ci_lookup.get(lk)
        entry = dict(entry_pair[1]) if entry_pair else {}

        cur_hash = _sha256_file(fpath)
        stored_hash = str(entry.get("file_hash") or "").strip()
        stored_status = str(entry.get("status") or "pending").strip().lower()
        last_audited = entry.get("last_audited_at")
        force_next = bool(entry.get("force_next_audit", False))
        model = str(entry.get("model") or "").strip()
        result = str(entry.get("result") or "").strip().lower()
        note = str(entry.get("note") or "").strip()

        if not last_audited or stored_status == "pending":
            eff_status = "pending"
            if not result:
                result = "pending"
        elif stored_hash and cur_hash and stored_hash != cur_hash:
            eff_status = "modified_needs_reaudit"
            if result == "passed":
                result = "modified"
        elif stored_status == "modified_needs_reaudit":
            eff_status = "modified_needs_reaudit"
        else:
            eff_status = "audited"
            if not result:
                result = "passed"

        try:
            st = fpath.stat()
            size_bytes = st.st_size
            mtime_iso = datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")
        except OSError:
            size_bytes = 0
            mtime_iso = ""

        counts["total"] += 1
        if eff_status == "audited":
            counts["audited"] += 1
        elif eff_status == "modified_needs_reaudit":
            counts["modified"] += 1
        else:
            counts["pending"] += 1
        if force_next:
            counts["forced"] += 1

        # Compute per-file terminology audit status
        t_entry = term_ci_lookup.get(lk) or {}
        t_stored_status = str(t_entry.get("status") or "").strip().lower()
        t_stored_hash = str(t_entry.get("file_hash") or "").strip()
        t_last = t_entry.get("last_audited_at")
        t_fixed = int(t_entry.get("fixed_count") or 0)
        if t_stored_status == "audited" and t_stored_hash and cur_hash and t_stored_hash == cur_hash:
            term_eff_status = "audited"
        elif t_stored_status == "audited" and t_stored_hash and cur_hash and t_stored_hash != cur_hash:
            term_eff_status = "modified"
        else:
            term_eff_status = "pending"

        all_items.append(
            {
                "relPath": rel_path,
                "absPath": str(fpath),
                "course": course,
                "category": _classify_category(rel_path),
                "fileName": fpath.name,
                "ext": fpath.suffix.lower(),
                "sizeBytes": size_bytes,
                "mtimeIso": mtime_iso,
                "status": eff_status,
                "lastAuditedAt": last_audited,
                "fileHash": cur_hash,
                "model": model,
                "result": result,
                "note": note,
                "forceNextAudit": force_next,
                "terminologyStatus": term_eff_status,
                "terminologyAuditedAt": t_last,
                "terminologyFixedCount": t_fixed,
            }
        )

    # Apply optional filters after computing global counts
    cf = course_filter.strip().lower()
    sf = status_filter.strip().lower()
    filtered = all_items
    if cf and cf != "all":
        filtered = [x for x in filtered if x["course"].lower() == cf]
    if sf and sf != "all":
        if sf == "forced":
            filtered = [x for x in filtered if x["forceNextAudit"]]
        elif sf in ("modified", "modified_needs_reaudit"):
            filtered = [x for x in filtered if x["status"] == "modified_needs_reaudit"]
        elif sf == "pending":
            filtered = [x for x in filtered if x["status"] == "pending"]
        elif sf == "audited":
            filtered = [x for x in filtered if x["status"] == "audited"]
        elif sf == "unaudited":
            filtered = [x for x in filtered if x["status"] in ("pending", "modified_needs_reaudit")]

    return {
        "ok": True,
        "updatedAt": reg.get("updated_at"),
        "courses": list(courses),
        "summary": counts,
        "files": filtered,
    }


def select_audit_files(
    root_dir: Path,
    state_dir: Path,
    body: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    """Set `force_next_audit` true/false for one or more workspace files."""
    root_res = Path(root_dir).resolve()
    state_res = Path(state_dir).resolve()

    raw_files = body.get("files")
    if raw_files is None:
        single = body.get("file") or body.get("path") or body.get("relPath")
        raw_files = [single] if single else []
    if isinstance(raw_files, str):
        raw_files = [raw_files]
    if not isinstance(raw_files, list) or not raw_files:
        return 400, {"ok": False, "message": "En az bir dosya yolu belirtilmelidir."}

    force_val = bool(body.get("force", True))
    updated_paths: List[str] = []
    skipped: List[str] = []

    with _REGISTRY_LOCK:
        reg = load_audit_registry(state_res)
        files_map: Dict[str, Any] = dict(reg.get("files") or {})

        for raw_p in raw_files:
            s = str(raw_p or "").strip()
            if not s:
                continue
            cand = Path(s)
            resolved = cand.resolve() if cand.is_absolute() else (root_res / cand).resolve()
            if not _is_inside(root_res, resolved, allow_equal=False) or not resolved.is_file():
                skipped.append(s)
                continue
            rel = _norm_rel_path(root_res, resolved)
            # Find existing key case-insensitively on Windows
            existing_key = rel
            if os.name == "nt":
                for k in list(files_map.keys()):
                    if k.replace("\\", "/").lower() == rel.lower():
                        existing_key = k
                        break
            cur_entry = dict(files_map.get(existing_key) or {})
            if existing_key != rel:
                files_map.pop(existing_key, None)
            cur_entry.setdefault("status", "pending")
            cur_entry.setdefault("last_audited_at", None)
            if not cur_entry.get("file_hash"):
                cur_entry["file_hash"] = _sha256_file(resolved)
            cur_entry["force_next_audit"] = force_val
            files_map[rel] = cur_entry
            updated_paths.append(rel)

        reg["files"] = files_map
        save_audit_registry(state_res, reg)

    if not updated_paths:
        return 400, {"ok": False, "message": "Geçerli dosya bulunamadı.", "skipped": skipped}

    verb = "Gece Denetimine eklendi" if force_val else "Gece Denetimi seçiminden çıkarıldı"
    return 200, {
        "ok": True,
        "force": force_val,
        "updated": updated_paths,
        "skipped": skipped,
        "count": len(updated_paths),
        "message": f"{len(updated_paths)} dosya {verb}.",
    }


def run_selected_audit(
    root_dir: Path,
    state_dir: Path,
    config_path: Optional[Path],
    body: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    """Launch immediate detached `DailyAudit -TargetFiles ...` for selected files."""
    root_res = Path(root_dir).resolve()
    state_res = Path(state_dir).resolve()

    raw_files = body.get("files")
    if isinstance(raw_files, str):
        raw_files = [raw_files]
    targets: List[str] = []

    if isinstance(raw_files, list) and raw_files:
        for raw_p in raw_files:
            s = str(raw_p or "").strip()
            if not s:
                continue
            cand = Path(s)
            resolved = cand.resolve() if cand.is_absolute() else (root_res / cand).resolve()
            if _is_inside(root_res, resolved, allow_equal=False) and resolved.is_file():
                targets.append(_norm_rel_path(root_res, resolved))
    else:
        # Fall back to all files currently marked force_next_audit=true
        with _REGISTRY_LOCK:
            reg = load_audit_registry(state_res)
            for rk, rv in (reg.get("files") or {}).items():
                if isinstance(rv, dict) and rv.get("force_next_audit"):
                    cand = (root_res / rk).resolve()
                    if _is_inside(root_res, cand, allow_equal=False) and cand.is_file():
                        targets.append(_norm_rel_path(root_res, cand))

    if not targets:
        return 400, {
            "ok": False,
            "message": "Denetlenecek geçerli dosya seçilmedi. Önce tablodan dosya seçin.",
        }

    # Ensure selected files are marked in registry
    select_audit_files(root_res, state_res, {"files": targets, "force": True})

    watcher_script = ORCHESTRATOR_DIR / "watcher.ps1"
    if not watcher_script.is_file():
        return 500, {"ok": False, "message": f"watcher.ps1 bulunamadı: {watcher_script}"}

    # Pass target files via manifest JSON to avoid Windows command-line length/escaping limits
    targets_manifest = state_res / ".audit-selected-targets.json"
    _write_json_atomic(targets_manifest, targets)

    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(watcher_script),
        "-Mode",
        "DailyAudit",
        "-TargetFiles",
        f"@{targets_manifest}",
    ]
    if config_path is not None and Path(config_path).is_file():
        cmd.extend(["-ConfigPath", str(config_path)])

    now_iso = _now_local_iso()
    hms = datetime.now().astimezone().strftime("%H:%M:%S")
    live_state_path = state_res / "canli-durum.json"
    init_state = {
        "state": "starting",
        "pid": None,
        "mode": "DailyAudit",
        "course": "",
        "startedAt": now_iso,
        "updatedAt": now_iso,
        "finishedAt": None,
        "durationSec": 0,
        "step": 0,
        "totalSteps": 5,
        "percent": 5,
        "stageTitle": "Hedefli Denetim Başlatılıyor",
        "stageDetail": f"{len(targets)} seçili dosya için DailyAudit hazırlanıyor...",
        "activeModel": "",
        "activeTarget": f"{len(targets)} seçili dosya",
        "agyPid": 0,
        "agyElapsedSec": 0,
        "summary": "",
        "recentEvents": [f"[{hms}] Panelden seçili {len(targets)} dosya için DailyAudit tetiklendi"],
    }
    _write_json_atomic(live_state_path, init_state)

    # The watcher writes canli-cikti.log / canli-hata.log itself (and truncates them per model run).
    # Redirecting its stdout there too left a stale handle offset that overwrote the middle of the
    # live log, so the raw process streams go to their own files.
    out_log = state_res / "panel-baslatici-cikti.log"
    err_log = state_res / "panel-baslatici-hata.log"
    out_fh = None
    err_fh = None
    try:
        out_fh = open(out_log, "a", encoding="utf-8", errors="replace")
        err_fh = open(err_log, "a", encoding="utf-8", errors="replace")
        kwargs: Dict[str, Any] = {
            "cwd": str(state_res),
            "stdin": subprocess.DEVNULL,
            "stdout": out_fh,
            "stderr": err_fh,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        init_state["state"] = "failed"
        init_state["stageTitle"] = "Başlatılamadı"
        init_state["stageDetail"] = str(exc)
        _write_json_atomic(live_state_path, init_state)
        return 500, {"ok": False, "message": f"DailyAudit başlatılamadı: {exc}"}
    finally:
        if out_fh:
            try:
                out_fh.close()
            except Exception:
                pass
        if err_fh:
            try:
                err_fh.close()
            except Exception:
                pass

    init_state["pid"] = proc.pid
    _write_json_atomic(live_state_path, init_state)

    return 200, {
        "ok": True,
        "pid": proc.pid,
        "targetFiles": targets,
        "count": len(targets),
        "message": f"Anlık denetim başlatıldı ({len(targets)} dosya, PID: {proc.pid}).",
    }


def get_terminology_status(root_dir: Path, state_dir: Path) -> Tuple[int, Dict[str, Any]]:
    """Return 0-token terminology audit status summary via terminology_verifier.py."""
    verifier = ORCHESTRATOR_DIR / "terminology_verifier.py"
    rules_path = Path(root_dir).resolve() / ".agent" / "config" / "terminology-rules.json"
    state_path = Path(state_dir).resolve() / "terminology-registry.json"
    if not verifier.is_file():
        return 500, {"ok": False, "message": f"terminology_verifier.py bulunamadı: {verifier}"}
    try:
        proc = subprocess.run(
            [
                sys.executable,
                str(verifier),
                "status",
                "--workspace",
                str(Path(root_dir).resolve()),
                "--rules",
                str(rules_path),
                "--state",
                str(state_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        if proc.returncode != 0:
            return 500, {"ok": False, "message": proc.stderr.strip() or "Terminoloji durum hatası"}
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        return 200, data
    except Exception as exc:
        return 500, {"ok": False, "message": f"Terminoloji durumu okunamadı: {exc}"}


def run_selected_terminology(
    root_dir: Path,
    state_dir: Path,
    config_path: Optional[Path],
    body: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    """Launch detached `TerminologyAudit` for selected files (or all unaudited if none)."""
    root_res = Path(root_dir).resolve()
    raw_files = body.get("files")
    if isinstance(raw_files, str):
        raw_files = [raw_files]
    targets: List[str] = []
    if isinstance(raw_files, list) and raw_files:
        for raw_p in raw_files:
            s = str(raw_p or "").strip()
            if not s:
                continue
            cand = Path(s)
            resolved = cand.resolve() if cand.is_absolute() else (root_res / cand).resolve()
            if _is_inside(root_res, resolved, allow_equal=False) and resolved.is_file():
                targets.append(_norm_rel_path(root_res, resolved))

    course_filter = str(body.get("course") or "").strip()
    if course_filter and not _SAFE_COURSE_RE.match(course_filter):
        course_filter = ""

    watcher_script = ORCHESTRATOR_DIR / "watcher.ps1"
    if not watcher_script.is_file():
        return 500, {"ok": False, "message": f"watcher.ps1 bulunamadı: {watcher_script}"}

    state_res = Path(state_dir).resolve()
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(watcher_script),
        "-Mode",
        "TerminologyAudit",
    ]
    if targets:
        manifest_path = state_res / ".terminology-selected-targets.json"
        _write_json_atomic(manifest_path, targets)
        cmd.extend(["-TargetFiles", f"@{manifest_path}"])
    elif course_filter:
        cmd.extend(["-Course", course_filter])
    if config_path is not None and Path(config_path).is_file():
        cmd.extend(["-ConfigPath", str(config_path)])

    scope_desc = (
        f"{len(targets)} seçili dosya"
        if targets
        else (f"{course_filter} dersi" if course_filter else "tüm denetlenmemiş dosyalar")
    )
    now_iso = _now_local_iso()
    hms = datetime.now().astimezone().strftime("%H:%M:%S")
    live_state_path = state_res / "canli-durum.json"
    init_state = {
        "state": "starting",
        "pid": None,
        "mode": "TerminologyAudit",
        "course": course_filter,
        "startedAt": now_iso,
        "updatedAt": now_iso,
        "finishedAt": None,
        "durationSec": 0,
        "step": 0,
        "totalSteps": 3,
        "percent": 5,
        "stageTitle": "Terminoloji Denetimi Başlatılıyor",
        "stageDetail": f"{scope_desc} için 0-token tarama hazırlanıyor...",
        "activeModel": "gemini-helium-low",
        "activeTarget": scope_desc,
        "agyPid": 0,
        "agyElapsedSec": 0,
        "summary": "",
        "recentEvents": [f"[{hms}] Panelden TerminologyAudit tetiklendi ({scope_desc})"],
    }
    _write_json_atomic(live_state_path, init_state)

    # The watcher writes canli-cikti.log / canli-hata.log itself (and truncates them per model run).
    # Redirecting its stdout there too left a stale handle offset that overwrote the middle of the
    # live log, so the raw process streams go to their own files.
    out_log = state_res / "panel-baslatici-cikti.log"
    err_log = state_res / "panel-baslatici-hata.log"
    out_fh = None
    err_fh = None
    try:
        out_fh = open(out_log, "a", encoding="utf-8", errors="replace")
        err_fh = open(err_log, "a", encoding="utf-8", errors="replace")
        kwargs: Dict[str, Any] = {
            "cwd": str(state_res),
            "stdin": subprocess.DEVNULL,
            "stdout": out_fh,
            "stderr": err_fh,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        init_state["state"] = "failed"
        init_state["stageTitle"] = "Başlatılamadı"
        init_state["stageDetail"] = str(exc)
        _write_json_atomic(live_state_path, init_state)
        return 500, {"ok": False, "message": f"TerminologyAudit başlatılamadı: {exc}"}
    finally:
        if out_fh:
            try:
                out_fh.close()
            except Exception:
                pass
        if err_fh:
            try:
                err_fh.close()
            except Exception:
                pass

    init_state["pid"] = proc.pid
    _write_json_atomic(live_state_path, init_state)

    return 200, {
        "ok": True,
        "pid": proc.pid,
        "targetFiles": targets,
        "count": len(targets),
        "message": f"Terminoloji denetimi başlatıldı ({scope_desc}, PID: {proc.pid}). Üstteki canlı ilerleme kartından aşamaları izleyebilirsiniz.",
    }


# ---------------------------------------------------------------------------
# Exam Pack Listing & Compilation (`exam-pack.py`)
# ---------------------------------------------------------------------------


def list_exam_packs(
    root_dir: Path,
    courses: Sequence[str],
    course_filter: str = "",
) -> Dict[str, Any]:
    """List existing exam pack plan (.md) and compiled (.pdf) files."""
    root_res = Path(root_dir).resolve()
    cf = course_filter.strip().lower()
    packs: List[Dict[str, Any]] = []

    for course in courses:
        if cf and cf != "all" and course.lower() != cf:
            continue
        c_dir = root_res / course
        if not c_dir.is_dir():
            continue
        pack_dirs = [
            c_dir / "03_LaTeX_Kaynaklari" / "Sinav_Paketleri",
            c_dir / "01_Konu_Anlatimlari" / "Sinav_Paketleri",
            c_dir / "Sinav_Paketleri",
        ]
        seen_plans: set = set()
        for pdir in pack_dirs:
            if not pdir.is_dir():
                continue
            for md in sorted(pdir.rglob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
                if not md.is_file():
                    continue
                key = str(md.resolve()).lower()
                if key in seen_plans:
                    continue
                seen_plans.add(key)
                raw = md.read_text(encoding="utf-8", errors="ignore")
                checked_cnt = len(re.findall(r"^\s*-\s*\[[xX]\]", raw, re.MULTILINE))
                unchecked_cnt = len(re.findall(r"^\s*-\s*\[\s\]", raw, re.MULTILINE))
                m_pdf = re.search(r"pdf_cikti\**\s*:\s*\**(.+)", raw, re.IGNORECASE)
                pdf_rel = m_pdf.group(1).strip().strip("*`\"' ") if m_pdf else ""
                pdf_path: Optional[Path] = None
                if pdf_rel:
                    try:
                        cand = (root_res / pdf_rel).resolve()
                        if cand.is_file():
                            pdf_path = cand
                    except OSError:
                        pass
                if pdf_path is None:
                    # Fallback: check sibling PDF with matching stem
                    stem_base = md.stem.replace("_Plan", "").replace("_plan", "")
                    for sib in pdir.rglob(f"*{stem_base}*.pdf"):
                        if sib.is_file():
                            pdf_path = sib.resolve()
                            break
                packs.append(
                    {
                        "course": course,
                        "name": md.stem,
                        "planRelPath": _norm_rel_path(root_res, md),
                        "planAbsPath": str(md.resolve()),
                        "pdfRelPath": _norm_rel_path(root_res, pdf_path) if pdf_path else None,
                        "pdfAbsPath": str(pdf_path) if pdf_path else None,
                        "hasPdf": bool(pdf_path and pdf_path.is_file()),
                        "checkedSections": checked_cnt,
                        "uncheckedSections": unchecked_cnt,
                    }
                )

    return {"ok": True, "packs": packs, "count": len(packs)}


def compile_exam_pack(
    root_dir: Path,
    config_path: Optional[Path],
    plan_path_raw: str,
) -> Tuple[int, Dict[str, Any]]:
    """Compile an existing exam pack plan `.md` using `exam-pack.py build`."""
    root_res = Path(root_dir).resolve()
    raw = str(plan_path_raw or "").strip()
    if not raw:
        return 400, {"ok": False, "message": "Plan dosya yolu (.md) belirtilmelidir."}
    cand = Path(raw)
    plan_p = cand.resolve() if cand.is_absolute() else (root_res / cand).resolve()
    if not _is_inside(root_res, plan_p, allow_equal=False) or not plan_p.is_file():
        return 404, {"ok": False, "message": f"Sınav paketi planı bulunamadı: {raw}"}

    exam_script = ORCHESTRATOR_DIR / "exam-pack.py"
    if not exam_script.is_file():
        return 500, {"ok": False, "message": f"exam-pack.py bulunamadı: {exam_script}"}

    cmd = [
        sys.executable,
        str(exam_script),
        "build",
        "--plan",
        str(plan_p),
        "--kok",
        str(root_res),
        "--no-map",
    ]
    if config_path is not None and Path(config_path).is_file():
        cmd.extend(["--config", str(config_path)])

    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 180,
        "cwd": str(root_res),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 500, {"ok": False, "message": f"Sınav paketi derleme hatası: {exc}"}

    out_txt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        tail = "\n".join(out_txt.splitlines()[-15:])
        return 500, {
            "ok": False,
            "returncode": proc.returncode,
            "message": f"Sınav paketi derlenemedi (Kod: {proc.returncode}).",
            "output": tail,
        }

    # Locate output PDF from plan metadata or stdout
    pdf_path: Optional[Path] = None
    m_out = re.search(r"([A-Za-z]:\\[^\r\n]+\.pdf|/[^\r\n]+\.pdf)", out_txt)
    if m_out:
        c_pdf = Path(m_out.group(1).strip())
        if c_pdf.is_file():
            pdf_path = c_pdf.resolve()
    if pdf_path is None:
        raw_md = plan_p.read_text(encoding="utf-8", errors="ignore")
        m_pdf = re.search(r"pdf_cikti\**\s*:\s*\**(.+)", raw_md, re.IGNORECASE)
        if m_pdf:
            try:
                c_pdf = (root_res / m_pdf.group(1).strip().strip("*`\"' ")).resolve()
                if c_pdf.is_file():
                    pdf_path = c_pdf
            except OSError:
                pass

    return 200, {
        "ok": True,
        "planPath": _norm_rel_path(root_res, plan_p),
        "pdfPath": str(pdf_path) if pdf_path else None,
        "pdfRelPath": _norm_rel_path(root_res, pdf_path) if pdf_path else None,
        "message": f"Sınav paketi derlendi: {pdf_path.name if pdf_path else plan_p.stem}",
        "output": "\n".join(out_txt.splitlines()[-10:]),
    }


# ---------------------------------------------------------------------------
# Approved Agent Dispatch (`POST /api/actions/dispatch-agent`)
# ---------------------------------------------------------------------------


def _record_dispatch_session(
    state_dir: Path,
    target_label: str,
    model: str,
    exit_code: int,
    duration_sec: int,
    conv_id: Optional[str],
    summary: Optional[str] = None,
    files: Optional[List[str]] = None,
) -> None:
    sessions_path = state_dir / "oturumlar.json"
    sessions = _read_json_safe(sessions_path, [])
    if not isinstance(sessions, list):
        sessions = []
    is_claude = str(model or "").strip().lower().startswith("claude:")
    resume_prefix = "claude --resume" if is_claude else "agy --conversation"
    entry: Dict[str, Any] = {
        "Timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "Target": target_label,
        "Provider": "claude" if is_claude else "agy",
        "Model": model,
        "ExitCode": exit_code,
        "DurationSec": duration_sec,
        "ConversationId": conv_id or "",
        "ResumeCmd": f"{resume_prefix} {conv_id}" if conv_id else "",
        "Source": "telegram_dispatch",
    }
    clean_sum = str(summary or "").strip()
    if clean_sum:
        entry["Summary"] = clean_sum[:260]
    clean_files = [str(f).strip() for f in (files or []) if str(f).strip()]
    if clean_files:
        entry["Files"] = clean_files[:4]
    sessions.append(entry)
    _write_json_atomic(sessions_path, sessions[-200:])


def _remove_queue_item_by_key(state_dir: Path, key_lower: str) -> None:
    queue_path = state_dir / "oncelik-kuyrugu.json"
    raw_q = _read_json_safe(queue_path, [])
    if not isinstance(raw_q, list):
        return
    kept = []
    for item in raw_q:
        if not isinstance(item, dict):
            continue
        ic = str(item.get("Course") or "").strip()
        ifn = str(item.get("FileName") or "").strip()
        if f"{ic}|{ifn}".lower() == key_lower:
            continue
        kept.append(item)
    _write_json_atomic(queue_path, kept)


def _resolve_pdflatex_exe(cfg: Dict[str, Any]) -> Optional[str]:
    paths_cfg = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    raw = str(paths_cfg.get("pdflatex_exe") or "").strip()
    if raw and raw.lower() != "auto":
        p = Path(raw)
        if p.is_file():
            return str(p)
    found = shutil.which("pdflatex")
    if found:
        return found
    for cand in (
        Path.home() / "AppData" / "Local" / "Programs" / "MiKTeX" / "miktex" / "bin" / "x64" / "pdflatex.exe",
        Path("C:/Program Files/MiKTeX/miktex/bin/x64/pdflatex.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _cleanup_latex_temp_files(tex_path: Path) -> List[str]:
    removed: List[str] = []
    work_dir = tex_path.parent
    stem = tex_path.stem
    for ext in (".aux", ".log", ".out", ".toc", ".fls", ".fdb_latexmk"):
        tmp = work_dir / f"{stem}{ext}"
        if tmp.is_file():
            try:
                tmp.unlink()
                removed.append(tmp.name)
            except OSError:
                pass
    return removed


def _run_zero_token_pdflatex(
    tex_path: Path,
    pdflatex_exe: Optional[str],
    timeout: int = 180,
) -> Dict[str, Any]:
    """Compile a .tex file twice with pdflatex (0-token) and return status + log warnings."""
    if not tex_path.is_file():
        return {"ok": False, "pdf_path": None, "warnings": [], "error": f".tex bulunamadı: {tex_path}"}
    if not pdflatex_exe:
        return {"ok": False, "pdf_path": None, "warnings": [], "error": "pdflatex.exe bulunamadı"}

    work_dir = tex_path.parent
    pdf_path = work_dir / f"{tex_path.stem}.pdf"
    log_path = work_dir / f"{tex_path.stem}.log"
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "cwd": str(work_dir),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    cmd = [
        pdflatex_exe,
        "-interaction=nonstopmode",
        "-halt-on-error",
        f"-output-directory={work_dir}",
        str(tex_path),
    ]
    ok = True
    err_tail = ""
    for _pass in range(2):
        try:
            proc = subprocess.run(cmd, **kwargs)
            if proc.returncode != 0:
                ok = False
                combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                err_tail = "\n".join(combined.splitlines()[-25:])
                break
        except (subprocess.TimeoutExpired, OSError) as exc:
            ok = False
            err_tail = str(exc)
            break

    warnings: List[str] = []
    if log_path.is_file():
        try:
            log_txt = log_path.read_text(encoding="utf-8", errors="ignore")
            for ln in log_txt.splitlines():
                if any(
                    k in ln
                    for k in (
                        "Overfull \\hbox",
                        "Overfull \\vbox",
                        "LaTeX Warning:",
                        "Undefined control sequence",
                        "Multiply defined labels",
                    )
                ):
                    s = ln.strip()
                    if s and s not in warnings:
                        warnings.append(s[:180])
                    if len(warnings) >= 12:
                        break
        except OSError:
            pass

    _cleanup_latex_temp_files(tex_path)
    final_ok = ok and pdf_path.is_file() and pdf_path.stat().st_size > 0
    return {
        "ok": final_ok,
        "pdf_path": pdf_path if final_ok else None,
        "warnings": warnings,
        "error": err_tail,
    }


def _scan_recent_files(
    root_dir: Path,
    since_ts: float,
    exts: Sequence[str],
    max_size_bytes: int = 50 * 1024 * 1024,
) -> List[Tuple[float, Path]]:
    found: List[Tuple[float, Path]] = []
    ext_set = {e.lower() for e in exts}
    if not root_dir.is_dir():
        return found
    try:
        for p in root_dir.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in ext_set:
                continue
            if any(part.startswith(".") or part in ("node_modules", "eski dersler", "__pycache__") for part in p.parts):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime >= since_ts - 1.5 and 0 < st.st_size <= max_size_bytes:
                found.append((st.st_mtime, p))
        found.sort(key=lambda x: x[0], reverse=True)
    except Exception:
        pass
    return found


def _render_pdf_pages_for_audit(
    pdf_path: Path,
    out_dir: Path,
    max_pages: int = 12,
    dpi: int = 140,
    priority_pages: Sequence[int] = (),
) -> Tuple[int, List[Path]]:
    """Render PDF pages to PNGs via PyMuPDF (fitz) so the audit agent can visually inspect layout."""
    page_count = 0
    rendered: List[Path] = []
    try:
        import fitz  # type: ignore

        out_dir.mkdir(parents=True, exist_ok=True)
        doc = fitz.open(str(pdf_path))
        try:
            page_count = len(doc)
            chosen_indices: List[int] = []
            seen_idx: set = set()
            for pno in priority_pages:
                idx = int(pno) - 1
                if 0 <= idx < page_count and idx not in seen_idx:
                    seen_idx.add(idx)
                    chosen_indices.append(idx)
            for idx in range(page_count):
                if len(chosen_indices) >= max_pages:
                    break
                if idx not in seen_idx:
                    seen_idx.add(idx)
                    chosen_indices.append(idx)
            chosen_indices = sorted(chosen_indices[:max_pages])

            zoom = dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            for idx in chosen_indices:
                pix = doc[idx].get_pixmap(matrix=mat, alpha=False)
                out_png = out_dir / f"page_{idx + 1:02d}.png"
                pix.save(str(out_png))
                rendered.append(out_png)
        finally:
            doc.close()
    except Exception:
        pass
    return page_count, rendered


def _check_terminology_hits(
    files: Sequence[Path],
    root_dir: Path,
    course: str,
    max_hits: int = 12,
) -> List[str]:
    """0-token terminology rule check against .agent/config/terminology-rules.json."""
    rules_path = root_dir / ".agent" / "config" / "terminology-rules.json"
    rules_data = _read_json_safe(rules_path, {})
    if not isinstance(rules_data, dict):
        return []
    rules: List[Dict[str, Any]] = []
    if isinstance(rules_data.get("global_rules"), list):
        rules.extend(r for r in rules_data["global_rules"] if isinstance(r, dict))
    course_rules = rules_data.get("course_rules")
    if isinstance(course_rules, dict) and isinstance(course_rules.get(course), list):
        rules.extend(r for r in course_rules[course] if isinstance(r, dict))
    if not rules:
        return []

    hits: List[str] = []
    seen: set = set()
    for fpath in files:
        if not fpath.is_file():
            continue
        try:
            txt = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        low = txt.lower()
        for rule in rules:
            en_term = str(rule.get("en") or "").strip()
            banned = rule.get("banned_tr")
            if not en_term or not isinstance(banned, list):
                continue
            for tr_phrase in banned:
                tr_s = str(tr_phrase or "").strip()
                if len(tr_s) < 4:
                    continue
                if re.search(rf"(?i)\b{re.escape(tr_s)}\b", low):
                    key = (fpath.name.lower(), tr_s.lower(), en_term.lower())
                    if key not in seen:
                        seen.add(key)
                        hits.append(f"TERMINOLOJI ({fpath.name}): '{tr_s}' yerine '{en_term}' kullanılmalı")
                    if len(hits) >= max_hits:
                        return hits
    return hits


def _is_homework_context(skill: str, prompt: str, paths: Sequence[Path]) -> bool:
    sk = (skill or "").lower()
    if any(k in sk for k in ("soru-cozucu", "odev", "homework")):
        return True
    for p in paths:
        if "02_odev_cozumleri" in str(p).lower():
            return True
    low = (prompt or "").lower()
    return bool(
        re.search(
            r"(?i)(ödev|odev|homework|\bhw\s*\d*\b|problem\s*set|\bps\s*\d+\b|study\s*set|assignment|quiz|soruyu\s+çöz|soru\s+çöz)",
            low,
        )
    )


def _mechanical_pdf_tex_precheck(
    *,
    root_dir: Path,
    course: str,
    tex_paths: Sequence[Path],
    md_paths: Sequence[Path],
    pdf_paths: Sequence[Path],
    is_homework: bool,
    render_dir: Path,
) -> Dict[str, Any]:
    """Run 0-token DailyAudit / latex-asistan-v2 / soru-cozucu mechanical checks + render PDF pages."""
    issues: List[str] = []

    for tf in tex_paths:
        if not tf.is_file():
            continue
        try:
            raw = tf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        is_two_col = bool(re.search(r"twocolumn", raw))
        has_matlab = bool(re.search(r"Matlab-editor|lstlisting", raw))
        req_patterns: List[Tuple[str, str]] = [
            (r"inputenc", "inputenc"),
            (r"fontenc", "fontenc"),
            (r"babel", "babel"),
            (r"lmodern", "lmodern"),
            (r"amsmath", "amsmath"),
            (r"booktabs", "booktabs"),
            (r"geometry", "geometry"),
            (r"hyperref", "hyperref"),
            (r"\\sffamily", "\\sffamily"),
            (r"\\sfdefault", "\\renewcommand{\\familydefault}{\\sfdefault}"),
        ]
        if not is_two_col:
            req_patterns.append((r"\\tableofcontents", "\\tableofcontents"))
        if is_homework or has_matlab:
            req_patterns.append((r"\\pagestyle\{empty\}", "\\pagestyle{empty}"))
        if has_matlab:
            req_patterns.extend(
                [
                    (r"matlab-prettifier", "matlab-prettifier"),
                    (r"upquote", "upquote"),
                ]
            )
        for pat, label in req_patterns:
            if not re.search(pat, raw):
                issues.append(f"EKSIK_LATEX_KURALI ({label}): {tf.name}")

        if has_matlab and re.search(r"frame\s*=\s*single", raw):
            issues.append(f"YASAK_MATLAB_CERCEVE (frame=single yerine frame=none olmalı): {tf.name}")
        if has_matlab and re.search(r"numbers\s*=\s*left", raw):
            issues.append(f"YASAK_MATLAB_SATIR_NO (numbers=left yerine numbers=none olmalı): {tf.name}")
        if re.search(r"\\section\*?\{[^}]*Ba[sş]l[iı]k Haritas[iı]", raw):
            issues.append(f"FAZLA_BASLIK_HARITASI (.tex içinde yalnızca \\tableofcontents olmalı): {tf.name}")
        if re.search(r"\([ŞS]ekil\s+\d+[^)]*g[oö]sterir", raw) and not re.search(r"\\begin\{tikzpicture\}|\\includegraphics", raw):
            issues.append(f"EKSIK_TIKZ_DIYAGRAMI (metin açıklaması yerine gerçek TikZ/grafik çizilmeli): {tf.name}")
        if (not is_two_col) and re.search(r"\\begin\{(figure|table)\}\[(h|ht|hb|htb|htbp|h!)\]", raw):
            issues.append(f"FLOAT_YERLESIM (tek sütun figure/table için [H] kullanılmalı): {tf.name}")
        if is_homework and re.search(r"Do[gğ]rulama\s*/?\s*D[uü]zeltme\s+Notu", raw, re.IGNORECASE):
            issues.append(f"YASAK_META_KUTU (ödev çözümlerinde Doğrulama/Düzeltme Notu kutusu kullanılmaz): {tf.name}")

        for ext in (".aux", ".log", ".out", ".toc"):
            lo = tf.parent / f"{tf.stem}{ext}"
            if lo.is_file():
                issues.append(f"ARTIK_GECICI_DOSYA: {lo.name}")

    for mf in md_paths:
        if not mf.is_file():
            continue
        try:
            raw_md = mf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not re.search(r"<!--\s*(TAMAMLANDI|PLAN_TAMAMLANDI|EXCEL_TAMAMLANDI)\s*-->", raw_md):
            issues.append(f"EKSIK_ETIKET (.md sonunda <!-- TAMAMLANDI --> yok): {mf.name}")
        if is_homework:
            for bad in ("ExitCode = 0", "Ödev Çözüm Raporu", "Yerel MATLAB çalıştırmasından elde edilen"):
                if bad in raw_md:
                    issues.append(f"AI_IZI_IFADE ('{bad}' öğrenci üslubu kuralına aykırı): {mf.name}")

    issues.extend(_check_terminology_hits(list(tex_paths) + list(md_paths), root_dir, course))

    page_count = 0
    rendered_pages: List[Path] = []
    visual_issue_pages: List[int] = []
    if pdf_paths:
        primary_pdf = pdf_paths[0]
        # 0-token PyMuPDF visual bbox overlap & margin overflow scan (visual-latex-fix Stage 2)
        if figure_locator is not None and hasattr(figure_locator, "scan_pdf_visual_issues"):
            try:
                vis = figure_locator.scan_pdf_visual_issues(primary_pdf)
                visual_issue_pages = [int(p) for p in (vis.get("issue_pages") or [])]
                for pinfo in vis.get("pages") or []:
                    pno = pinfo.get("page")
                    ov_cnt = len(pinfo.get("overlap_pairs") or [])
                    ovf_cnt = int(pinfo.get("overflow_count") or 0)
                    if ov_cnt > 0:
                        issues.append(f"GORSEL_CAKISMA (Sayfa {pno}): {ov_cnt} metin/etiket kutusu çakışması tespit edildi")
                    if ovf_cnt > 0:
                        issues.append(f"GORSEL_TASMA (Sayfa {pno}): {ovf_cnt} kenar taşması tespit edildi")
            except Exception:
                pass
        page_count, rendered_pages = _render_pdf_pages_for_audit(
            primary_pdf,
            render_dir,
            max_pages=12,
            dpi=140,
            priority_pages=visual_issue_pages,
        )
        if page_count == 0:
            issues.append(f"PDF_OKUNAMADI_VEYA_BOS: {primary_pdf.name}")

    return {
        "issues": issues,
        "page_count": page_count,
        "rendered_pages": rendered_pages,
    }


def _mark_files_audited_in_registry(
    state_dir: Path,
    root_dir: Path,
    files: Sequence[Path],
    model: str,
    result: str,
    note: str,
) -> None:
    if not files:
        return
    now_iso = _now_local_iso()
    with _REGISTRY_LOCK:
        reg = load_audit_registry(state_dir)
        files_map: Dict[str, Any] = dict(reg.get("files") or {})
        changed = False
        for fp in files:
            if not fp.is_file() or not _is_inside(root_dir, fp, allow_equal=False):
                continue
            if fp.suffix.lower() not in _AUDIT_EXTS:
                continue
            rel = _norm_rel_path(root_dir, fp)
            files_map[rel] = {
                "status": "audited",
                "last_audited_at": now_iso,
                "file_hash": _sha256_file(fp),
                "force_next_audit": False,
                "model": model,
                "result": result,
                "note": note[:300],
            }
            changed = True
        if changed:
            reg["files"] = files_map
            save_audit_registry(state_dir, reg)


def _run_post_pdf_audit_stage(
    *,
    job_id: str,
    root_dir: Path,
    state_dir: Path,
    config_path: Optional[Path],
    cfg: Dict[str, Any],
    agy_exe_cfg: str,
    course: str,
    skill: str,
    user_prompt: str,
    created_pdfs: List[Tuple[float, Path]],
    created_texs: List[Tuple[float, Path]],
    created_mds: List[Tuple[float, Path]],
    notify_telegram: bool,
) -> Dict[str, Any]:
    """Stage 2+3: 0-token mechanical check + dedicated timeout-safe AI PDF audit & recompile."""
    audit_started = time.time()
    pdflatex_exe = _resolve_pdflatex_exe(cfg)
    tex_paths = [p for _, p in created_texs]
    md_paths = [p for _, p in created_mds]
    pdf_paths = [p for _, p in created_pdfs]

    # 0-token safety net #1: if .tex was written/updated after .pdf (or .pdf missing), compile now
    pre_compile_warnings: List[str] = []
    for tf in tex_paths[:2]:
        expected_pdf = tf.parent / f"{tf.stem}.pdf"
        matching_pdfs = [ep for ep in pdf_paths if ep.is_file() and ep.stem.lower() == tf.stem.lower()]
        if expected_pdf.is_file() and all(expected_pdf.resolve() != mp.resolve() for mp in matching_pdfs):
            matching_pdfs.append(expected_pdf)
        newest_match_mtime = max((mp.stat().st_mtime for mp in matching_pdfs), default=0.0)
        needs_compile = (not matching_pdfs) or (tf.stat().st_mtime > newest_match_mtime + 0.5)
        if needs_compile:
            comp = _run_zero_token_pdflatex(tf, pdflatex_exe, timeout=180)
            pre_compile_warnings.extend(comp.get("warnings") or [])
            if comp.get("ok") and comp.get("pdf_path"):
                cp = Path(comp["pdf_path"])
                if all(cp.resolve() != ep.resolve() for ep in pdf_paths):
                    pdf_paths.insert(0, cp)

    if not pdf_paths and not tex_paths:
        return {"ran": False, "ok": True, "summary": "", "pdf_paths": []}

    is_hw = _is_homework_context(skill, user_prompt, tex_paths + md_paths + pdf_paths)
    render_dir = state_dir / "pdf_audit_tmp" / job_id
    precheck = _mechanical_pdf_tex_precheck(
        root_dir=root_dir,
        course=course,
        tex_paths=tex_paths,
        md_paths=md_paths,
        pdf_paths=pdf_paths,
        is_homework=is_hw,
        render_dir=render_dir,
    )
    mech_issues: List[str] = list(precheck.get("issues") or [])
    for w in pre_compile_warnings:
        mech_issues.append(f"PDFLATEX_UYARI: {w}")
    page_count = int(precheck.get("page_count") or 0)
    rendered_pages: List[Path] = list(precheck.get("rendered_pages") or [])

    primary_pdf_name = pdf_paths[0].name if pdf_paths else (tex_paths[0].stem + ".pdf")
    if notify_telegram and notifier is not None:
        page_hint = f", {page_count} sayfa" if page_count > 0 else ""
        mech_hint = f" ({len(mech_issues)} mekanik ön bulgu tespit edildi)" if mech_issues else ""
        try:
            notifier.dispatch_notification(
                config_path=str(config_path) if config_path else None,
                state_dir_override=str(state_dir),
                event="agent_dispatch_audit_started",
                title=f"🔍 PDF Kontrol Ediliyor ({course})",
                message=(
                    f"{primary_pdf_name}{page_hint} oluşturuldu{mech_hint}. "
                    "Mevcut kontrol kurallarına göre (LaTeX, TikZ/grafik, teknik terim, "
                    "öğrenci üslubu ve görsel sayfa mizanpajı) denetleniyor; kontrol tamamlanınca gönderilecek."
                ),
                force=True,
            )
        except Exception:
            pass

    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    audit_primary = str(models_cfg.get("audit_primary") or "gemini-4-neon-medium").strip()
    audit_fbs = models_cfg.get("audit_fallbacks")
    audit_fb_list = (
        [str(x).strip() for x in audit_fbs if str(x).strip()]
        if isinstance(audit_fbs, list) and audit_fbs
        else ["gemini-helium-high", "claude:sonnet:medium"]
    )
    audit_chain = [audit_primary] + [m for m in audit_fb_list if m != audit_primary]

    skill_latex = root_dir / ".agent" / "skills" / "latex-asistan-v2" / "SKILL.md"
    skill_solver = root_dir / ".agent" / "skills" / "soru-cozucu" / "SKILL.md"

    files_lines: List[str] = []
    for p in pdf_paths[:3]:
        files_lines.append(f"- PDF: {p}")
    for p in tex_paths[:3]:
        files_lines.append(f"- LaTeX: {p}")
    for p in md_paths[:3]:
        files_lines.append(f"- Markdown: {p}")
    pages_block = (
        "\n".join(f"- {rp}" for rp in rendered_pages)
        if rendered_pages
        else "(Sayfa PNG'leri üretilemedi; PDF ve .tex dosyasını doğrudan incele)"
    )
    mech_block = (
        "\n".join(f"- {mi}" for mi in mech_issues)
        if mech_issues
        else "- Mekanik ön taramada sorun tespit edilmedi (görsel, diyagram, hesap ve üslup denetimi yap)."
    )

    audit_prompt = (
        f"Çalışma alanı: {root_dir}\n"
        f"Hedef ders: {course}\n"
        f"Görev: Telegram üzerinden yeni üretilen PDF ve kaynak dosyaları, var olan kontrol kurallarına "
        f"('{skill_latex}'" + (f" ve '{skill_solver}'" if is_hw else "") + ") göre DENETLE, sorun varsa DÜZELT ve PDF'i yeniden derle.\n\n"
        f"Denetlenecek Dosyalar:\n" + "\n".join(files_lines) + "\n\n"
        f"Görsel İnceleme İçin Render Edilen PDF Sayfa Görüntüleri ({len(rendered_pages)}/{page_count or len(rendered_pages)} sayfa):\n"
        f"{pages_block}\n\n"
        f"0-Token Mekanik Ön Tarama Bulguları:\n{mech_block}\n\n"
        "Kontrol Listesi (ÖNCELİK SIRASIYLA):\n"
        "1. [GÖRSEL MİZANPAJ & DİYAGRAM/GRAFİK]: Yukarıdaki sayfa PNG'lerini read_file ile incele. "
        "TikZ/PGFPlots çizimlerinde üst üste binen etiketler, kopuk oklar, sayfa dışına taşma (\\resizebox eksiği), "
        "şekil/tabloların cümle ortasını bölmesi ([H] kuralı) veya okunaksız mizanpaj var mı? Fiziksel/matematiksel yönler ve etiketler metinle tutarlı mı?\n"
        "2. [LATEX & FORMAT KURALLARI]: \\renewcommand{\\familydefault}{\\sfdefault}, \\sffamily, lmodern, hyperref, \\tableofcontents "
        "(ödevlerde \\pagestyle{empty}, MATLAB kodlarında matlab-prettifier + upquote + frame=none + numbers=none), "
        "düzyazıda gereksiz \\texttt olmaması ve artık .aux/.log/.out/.toc dosyası kalmaması.\n"
        "3. [İÇERİK, HESAP & ÖĞRENCİ ÜSLUBU]: "
        + (
            "Soru soru bütünlüklü yapı korunmuş mu? Yapay zeka izi (meta kutular, 'Ödev Çözüm Raporu', dosya adı kaynak listesi, 'ExitCode = 0') yok mu? "
            "Teknik mühendislik terimleri İngilizce orijinaliyle korunmuş mu? Birim ve ara hesaplar tutarlı mı?\n"
            if is_hw
            else "İçerik, formüller, birimler ve teknik mühendislik terimlerinin İngilizce orijinaliyle kullanımı tutarlı mı?\n"
        )
        + "4. [DÜZELTME VE YENİDEN DERLEME]: Yukarıdaki 0-token bulgular veya kendi tespit ettiğin herhangi bir sorun varsa "
        ".tex (ve gerekiyorsa .md) dosyasını düzelt, pdflatex ile 2 kez derleyerek PDF'i güncelle ve geçici .aux/.log/.out/.toc dosyalarını sil. "
        "Hiçbir sorun yoksa dosyalara gereksiz dokunma.\n"
        "5. [TELEGRAM ÖZETİ]: Sonucu Türkçe düz metin (ham LaTeX ve file:/// linki olmadan) olarak 3–6 maddede özetle: "
        "sorunsuz geçtiyse bunu net belirt; düzeltme yaptıysan neleri düzelttiğini ve PDF'in yeniden derlendiğini yaz."
    )

    try:
        audit_res = action_router._run_light_model_chain(
            prompt=audit_prompt,
            models=audit_chain,
            conversation_id=None,
            agy_exe_cfg=agy_exe_cfg,
            timeout=600,
            cwd=root_dir,
            allow_tools=True,
            stop_on_timeout=True,
        )
    finally:
        # Clean temporary rendered PNGs
        try:
            if render_dir.is_dir():
                shutil.rmtree(render_dir, ignore_errors=True)
        except Exception:
            pass

    audit_elapsed = int(round(time.time() - audit_started))
    audit_ok = bool(audit_res.get("ok"))
    audit_model = str(audit_res.get("model") or (audit_chain[0] if audit_chain else "unknown"))
    audit_cid = audit_res.get("conversation_id")
    audit_text = str(audit_res.get("response") or "").strip()

    # 0-token safety net #2: if audit agent modified .tex after .pdf (e.g. timed out right before pdflatex), recompile now!
    recompiled_by_safety = False
    for tf in tex_paths[:2]:
        if not tf.is_file():
            continue
        expected_pdf = tf.parent / f"{tf.stem}.pdf"
        matching_pdfs = [ep for ep in pdf_paths if ep.is_file() and ep.stem.lower() == tf.stem.lower()]
        if expected_pdf.is_file() and all(expected_pdf.resolve() != mp.resolve() for mp in matching_pdfs):
            matching_pdfs.append(expected_pdf)
        newest_match_mtime = max((mp.stat().st_mtime for mp in matching_pdfs), default=0.0)
        if (not matching_pdfs) or (tf.stat().st_mtime > newest_match_mtime + 0.5):
            comp2 = _run_zero_token_pdflatex(tf, pdflatex_exe, timeout=180)
            if comp2.get("ok") and comp2.get("pdf_path"):
                recompiled_by_safety = True
                cp = Path(comp2["pdf_path"])
                if all(cp.resolve() != ep.resolve() for ep in pdf_paths):
                    pdf_paths.insert(0, cp)
        else:
            _cleanup_latex_temp_files(tf)

    # Refresh PDF list to pick up newest recompiled PDF
    fresh_pdfs = _scan_recent_files(root_dir, audit_started - 2.0, (".pdf",))
    merged_pdfs: List[Path] = []
    seen_pdf: set = set()
    for _, fp in fresh_pdfs:
        k = str(fp.resolve()).lower()
        if k not in seen_pdf:
            seen_pdf.add(k)
            merged_pdfs.append(fp)
    for fp in pdf_paths:
        if fp.is_file():
            k = str(fp.resolve()).lower()
            if k not in seen_pdf:
                seen_pdf.add(k)
                merged_pdfs.append(fp)

    _record_dispatch_session(
        state_dir=state_dir,
        target_label=f"Telegram PDF Denetim ({course}): {primary_pdf_name}",
        model=audit_model,
        exit_code=0 if audit_ok else 1,
        duration_sec=audit_elapsed,
        conv_id=audit_cid,
        summary=audit_text[:260] if audit_text else "",
        files=[primary_pdf_name] if primary_pdf_name else [],
    )

    if audit_ok:
        _mark_files_audited_in_registry(
            state_dir=state_dir,
            root_dir=root_dir,
            files=tex_paths + md_paths,
            model=audit_model,
            result="revised" if (fresh_pdfs or recompiled_by_safety) else "passed",
            note=audit_text[:280] if audit_text else "Telegram PDF denetimi tamamlandı",
        )
    elif recompiled_by_safety and not audit_text:
        audit_text = "Denetim ajanı düzeltmeleri uyguladı, PDF 0-token pdflatex güvenlik ağıyla yeniden derlendi."
        audit_ok = True

    return {
        "ran": True,
        "ok": audit_ok,
        "model": audit_model,
        "elapsed": audit_elapsed,
        "conv_id": audit_cid,
        "summary": audit_text,
        "mech_issues_count": len(mech_issues),
        "recompiled": bool(fresh_pdfs or recompiled_by_safety),
        "pdf_paths": merged_pdfs,
    }


DEFAULT_PROJECT_HARD_CAP_SEC = 10800      # absolute ceiling for a watched project job (3 h)
DEFAULT_PROJECT_WATCH_FIRST_SEC = 900     # first progress check after 15 min
DEFAULT_PROJECT_WATCH_INTERVAL_SEC = 600  # then every 10 min
DEFAULT_WATCH_JUDGE_MODELS = ["gemini-helium-high", "gemini-helium-medium"]


def _recover_claude_session_id(started_ts: float, task_prompt: str) -> Optional[str]:
    path = _find_claude_job_transcript(started_ts, task_prompt)
    return path.stem if path is not None else None


def _find_claude_job_transcript(started_ts: float, task_prompt: str) -> Optional[Path]:
    """Find the Claude Code session of a killed `claude -p` job from its `.jsonl` transcript.

    `--output-format json` prints `session_id` only at the very end, so a job killed by a
    timeout loses it. The transcript is written live under ~/.claude/projects/<proj>/<id>.jsonl;
    match the file whose first user message starts with this job's prompt.
    """
    base = Path.home() / ".claude" / "projects"
    if not base.is_dir():
        return None
    head = re.sub(r"\s+", " ", str(task_prompt or "")).strip()[:120]
    if not head:
        return None
    cands: List[Tuple[float, Path]] = []
    for p in base.glob("*/*.jsonl"):
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if mt >= started_ts - 5:
            cands.append((mt, p))
    for _mt, p in sorted(cands, reverse=True):
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for _i, line in zip(range(40), fh):
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("type") != "user":
                        continue
                    content = (rec.get("message") or {}).get("content")
                    if isinstance(content, list):
                        content = " ".join(
                            str(b.get("text") or "") for b in content if isinstance(b, dict)
                        )
                    text = re.sub(r"\s+", " ", str(content or "")).strip()
                    if text.startswith(head):
                        return p
                    break
        except OSError:
            continue
    return None


class _ProjectJobWatchdog:
    """Progress watchdog for a headless `claude -p` project job.

    Called by `_run_watched_process` at each check. 0-token signals first: live transcript growth,
    idle time, repeated identical tool calls, consecutive tool errors and the real `/usage` delta
    against the phase budget. Only when those are inconclusive it asks a cheap agy model (Helium)
    to read the recent steps. Returns None (keep running) or a short stop reason.
    """

    def __init__(
        self,
        *,
        started: float,
        task_prompt: str,
        state_dir: Path,
        claude_exe_cfg: str,
        agy_exe_cfg: str,
        project_file: Optional[Path],
        judge_models: Sequence[str],
        idle_stop_sec: int = 900,
        idle_doubt_sec: int = 420,
    ) -> None:
        self.started = started
        self.task_prompt = task_prompt
        self.state_dir = state_dir
        self.claude_exe_cfg = claude_exe_cfg
        self.agy_exe_cfg = agy_exe_cfg
        self.judge_models = [m for m in judge_models if m]
        self.idle_stop_sec = idle_stop_sec
        self.idle_doubt_sec = idle_doubt_sec
        self.path: Optional[Path] = None
        self.last_count = 0
        # Stop limit = the project's REMAINING weekly share (cap - already spent this week),
        # not the per-phase estimate: phases keep running until the project's share is used up.
        self.phase_budget: Optional[float] = None
        if project_file is not None and project_file.is_file():
            pdata = _read_json_safe(project_file, {})
            if isinstance(pdata, dict):
                kis = pdata.get("kisitlar") if isinstance(pdata.get("kisitlar"), dict) else {}
                try:
                    cap = float(kis.get("claude_proje_butce_esigi_yuzde") or 50)
                except (TypeError, ValueError):
                    cap = 50.0
                course = str(pdata.get("ders") or project_file.parent.parent.name).strip()
                tracker = _read_json_safe(state_dir / "proje-kota-takibi.json", {})
                projs = tracker.get("projects") if isinstance(tracker, dict) else None
                entry = projs.get(course) if isinstance(projs, dict) else None
                try:
                    used = float((entry or {}).get("weekly_used_pct") or 0)
                except (TypeError, ValueError):
                    used = 0.0
                self.phase_budget = max(0.0, cap - used)
        self.base_week, _ = self._usage()

    def _usage(self) -> Tuple[Optional[int], Optional[int]]:
        try:
            st = action_router.fetch_claude_usage_status(self.claude_exe_cfg, state_dir=self.state_dir, timeout=20)
            return st.get("weekly_used_pct"), st.get("session_used_pct")
        except Exception:
            return None, None

    def _log(self, elapsed: float, msg: str) -> None:
        try:
            line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [Bekci] {int(elapsed // 60)} dk | {msg}\n"
            with (self.state_dir / "proje-bekci.log").open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass

    def _records(self) -> List[Dict[str, Any]]:
        recs: List[Dict[str, Any]] = []
        if self.path is None:
            return recs
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get("type") in ("user", "assistant"):
                        recs.append(r)
        except OSError:
            pass
        return recs

    @staticmethod
    def _blocks(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
        c = (rec.get("message") or {}).get("content")
        return [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []

    def _loop_signals(self, recs: List[Dict[str, Any]]) -> Tuple[int, int]:
        """(max repeats of one identical tool call in the last 12 calls, trailing consecutive tool errors)."""
        calls: List[str] = []
        results: List[bool] = []
        for r in recs[-80:]:
            for b in self._blocks(r):
                if b.get("type") == "tool_use":
                    calls.append(f"{b.get('name')}|{json.dumps(b.get('input'), sort_keys=True, ensure_ascii=False)[:400]}")
                elif b.get("type") == "tool_result":
                    results.append(bool(b.get("is_error")))
        recent = calls[-12:]
        max_rep = max((recent.count(c) for c in set(recent)), default=0)
        trailing_err = 0
        for e in reversed(results):
            if not e:
                break
            trailing_err += 1
        return max_rep, trailing_err

    def _digest(self, recs: List[Dict[str, Any]], limit: int = 25) -> str:
        rows: List[str] = []
        for r in recs[-limit:]:
            for b in self._blocks(r):
                t = b.get("type")
                if t == "text" and r.get("type") == "assistant":
                    rows.append("AJAN: " + re.sub(r"\s+", " ", str(b.get("text") or ""))[:300])
                elif t == "tool_use":
                    rows.append(f"ARAC: {b.get('name')} {json.dumps(b.get('input'), ensure_ascii=False)[:200]}")
                elif t == "tool_result":
                    c = b.get("content")
                    c = " ".join(str(x.get("text") or "") for x in c if isinstance(x, dict)) if isinstance(c, list) else str(c or "")
                    rows.append(("HATA: " if b.get("is_error") else "SONUC: ") + re.sub(r"\s+", " ", c)[:200])
        return "\n".join(rows[-40:])

    def _judge(self, recs: List[Dict[str, Any]], elapsed: float) -> Optional[str]:
        if not self.judge_models:
            return None
        prompt = (
            "Bir yapay zeka ajaninin uzun suren bir muhendislik proje gorevindeki son adimlari asagida.\n"
            f"Is {int(elapsed // 60)} dakikadir suruyor. Ajan ilerliyor mu, yoksa takildi / ayni seyi tekrarliyor / "
            "cozemedigi bir hatada donuyor mu?\n"
            "YALNIZCA tek satir yaz: `DEVAM` ya da `DURDUR: <en fazla 12 kelimelik neden>`.\n\n"
            + self._digest(recs)
        )
        res = action_router._run_light_model_chain(
            prompt=prompt,
            models=self.judge_models,
            agy_exe_cfg=self.agy_exe_cfg,
            claude_exe_cfg=self.claude_exe_cfg,
            timeout=150,
            allow_tools=False,
        )
        ans = str(res.get("response") or "").strip()
        if not res.get("ok") or not ans:
            self._log(elapsed, "Helium yanit vermedi -> devam (ust sinir korur)")
            return None
        first = ans.splitlines()[0].strip().strip("`")
        self._log(elapsed, f"Helium: {first[:160]}")
        if first.upper().startswith("DURDUR"):
            return "Helium degerlendirmesi: " + (first.split(":", 1)[1].strip() if ":" in first else "ilerleme yok")
        return None

    def __call__(self, elapsed: float) -> Optional[str]:
        if self.path is None:
            self.path = _find_claude_job_transcript(self.started, self.task_prompt)
        if self.path is None:
            self._log(elapsed, "transkript bulunamadi -> devam")
            return None
        recs = self._records()
        new = len(recs) - self.last_count
        self.last_count = len(recs)
        try:
            idle = time.time() - self.path.stat().st_mtime
        except OSError:
            idle = 0.0
        max_rep, trailing_err = self._loop_signals(recs)

        week, session = self._usage()
        spent = (week - self.base_week) if (week is not None and self.base_week is not None) else None
        state = f"yeni adim {new}, bosta {int(idle)} sn, tekrar {max_rep}, ardisik hata {trailing_err}, harcanan %{spent if spent is not None else '?'}"

        if session is not None and session >= 97:
            reason = "5 saatlik Claude penceresi doldu"
        elif spent is not None and self.phase_budget is not None and spent > self.phase_budget + 2:
            reason = f"proje haftalik payi doldu (%{spent} > kalan %{self.phase_budget:g})"
        elif idle >= self.idle_stop_sec:
            reason = f"{int(idle // 60)} dakikadir ilerleme yok"
        elif max_rep >= 4 or trailing_err >= 5:
            reason = "ayni adim tekrarlaniyor (dongu)"
        else:
            reason = ""
        if reason:
            self._log(elapsed, f"DURDUR: {reason} | {state}")
            return reason

        doubtful = idle >= self.idle_doubt_sec or max_rep >= 3 or trailing_err >= 3 or new <= 2
        if doubtful:
            self._log(elapsed, f"suphe -> Helium'a soruluyor | {state}")
            return self._judge(recs, elapsed)
        self._log(elapsed, f"DEVAM (saglikli) | {state}")
        return None


def _running_phase_no(pdata: Dict[str, Any]) -> Optional[int]:
    """The phase a dispatched job works on: the first phase that is not `tamamlandi`."""
    fazlar = pdata.get("fazlar")
    if not isinstance(fazlar, list):
        return None
    for f in sorted((x for x in fazlar if isinstance(x, dict)), key=lambda x: int(x.get("faz_no") or 0)):
        if str(f.get("durum") or "").strip().lower() != "tamamlandi":
            try:
                return int(f.get("faz_no"))
            except (TypeError, ValueError):
                return None
    return None


def _save_project_checkpoint(
    *,
    project_file: Optional[Path],
    state_dir: Path,
    conv_id: Optional[str],
    ok: bool,
    is_rate_limit: bool,
    timed_out: bool,
    err_detail: str = "",
    stop_reason: str = "",
) -> bool:
    """Persist Claude session_id & pause state on 5h limit/timeout for autonomous --resume."""
    now_dt = datetime.now().astimezone()
    if (not ok) and is_rate_limit:
        pause_path = state_dir / ".claude-quota-pause.json"
        until_dt = now_dt + timedelta(minutes=30)
        _write_json_atomic(
            pause_path,
            {
                "paused_at": now_dt.isoformat(),
                "retry_after": until_dt.isoformat(),
                "provider": "claude",
                "reason": "CLAUDE_5H_LIMIT",
                "detail": str(err_detail or "")[:240],
            },
        )
    if project_file is None or not project_file.is_file():
        return False
    pdata = _read_json_safe(project_file, None)
    if not isinstance(pdata, dict):
        return False
    kaldigi = pdata.get("kaldigi_yer")
    if not isinstance(kaldigi, dict):
        kaldigi = {}
    if ok:
        kaldigi["aktif"] = False
        if conv_id:
            kaldigi["claude_session_id"] = conv_id
        kaldigi["kayit_zamani"] = now_dt.isoformat()
        pdata["kaldigi_yer"] = kaldigi
        _write_json_atomic(project_file, pdata)
        return False

    # Interrupted (rate-limit or timeout): save checkpoint so ProjectLoop auto-resumes via `claude --resume`
    kaldigi["aktif"] = True
    if conv_id:
        kaldigi["claude_session_id"] = conv_id
    running_no = _running_phase_no(pdata)
    if running_no is not None:
        # Always the phase that was running now; a stale faz_no from an earlier phase would
        # make ProjectLoop skip the resume and restart the phase from scratch every hour.
        kaldigi["faz_no"] = running_no
    elif not kaldigi.get("faz_no") and pdata.get("aktif_faz_no"):
        kaldigi["faz_no"] = pdata.get("aktif_faz_no")
    why = (
        "5 saatlik Claude limiti doldu" if is_rate_limit
        else (f"Bekci durdurdu: {stop_reason}" if stop_reason else ("Zaman asimi" if timed_out else "Oturum yarida kesildi"))
    )
    kaldigi["acik_notlar"] = f"{why}; limit/kuyruk acilinca ODTU_Proje_Zamanlayici claude --resume ile otomatik devam edecek."
    kaldigi["kayit_zamani"] = now_dt.isoformat()
    pdata["kaldigi_yer"] = kaldigi
    _write_json_atomic(project_file, pdata)
    return True


_PROJECT_LEDGER_LOCK = threading.Lock()


def _book_project_usage(state_dir: Path, course: str, base_week: Optional[int], claude_exe_cfg: str) -> Optional[int]:
    """Add a finished project job's weekly Claude % to `proje-kota-takibi.json`.

    Runs for every project job (scheduler or Telegram), so the per-project cap sees real spend.
    Clears the scheduler's matching `pending_run` so it is not counted twice.
    """
    if not course or base_week is None:
        return None
    try:
        st = action_router.fetch_claude_usage_status(claude_exe_cfg, state_dir=state_dir, timeout=40)
    except Exception:
        return None
    now_week = st.get("weekly_used_pct")
    if now_week is None:
        return None
    # A weekly reset during the job makes now < base; then everything used since reset is ours.
    delta = int(now_week) - int(base_week) if int(now_week) >= int(base_week) else int(now_week)
    path = state_dir / "proje-kota-takibi.json"
    with _PROJECT_LEDGER_LOCK:
        tracker = _read_json_safe(path, {})
        if not isinstance(tracker, dict):
            tracker = {}
        projects = tracker.get("projects") if isinstance(tracker.get("projects"), dict) else {}
        entry = projects.get(course) if isinstance(projects.get(course), dict) else {"weekly_used_pct": 0, "runs": 0}
        entry["weekly_used_pct"] = int(entry.get("weekly_used_pct") or 0) + max(0, delta)
        entry["runs"] = int(entry.get("runs") or 0) + 1
        entry["last_delta_pct"] = max(0, delta)
        entry["last_settled_at"] = datetime.now().isoformat()
        projects[course] = entry
        tracker["projects"] = projects
        pend = tracker.get("pending_run")
        if isinstance(pend, dict) and str(pend.get("course") or "").strip().lower() == course.lower():
            tracker["pending_run"] = None
        tracker["updated_at"] = datetime.now().isoformat()
        _write_json_atomic(path, tracker)
    return max(0, delta)


def _run_dispatched_agent_worker(
    *,
    job_id: str,
    root_dir: Path,
    state_dir: Path,
    config_path: Optional[Path],
    course: str,
    task_prompt: str,
    model_chain: List[str],
    target_label: str,
    queue_key_lower: str,
    notify_telegram: bool,
    skill: str = "",
    user_prompt: str = "",
    resume_conv_id: Optional[str] = None,
    project_file: Optional[Path] = None,
) -> None:
    started = time.time()
    cfg = action_router.load_yaml_file(config_path) if config_path else {}
    paths_cfg = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    agy_exe_cfg = str(paths_cfg.get("agy_exe") or "auto").strip() or "auto"
    claude_exe_cfg = str(paths_cfg.get("claude_exe") or "auto").strip() or "auto"

    # Stage 1 time budget. Homework/notes: fixed 900 s (solution + MATLAB + LaTeX + PDF).
    # Project phases (proje_kisitlari.json target) run under a progress watchdog instead: first
    # check after 15 min, then every 10 min; the job keeps running while it makes progress, up to
    # an absolute ceiling (scheduler.project_job_hard_cap_sec, default 3 h).
    sched_cfg = cfg.get("scheduler") if isinstance(cfg.get("scheduler"), dict) else {}

    def _cfg_int(key: str, default: int) -> int:
        try:
            return int(sched_cfg.get(key) or default)
        except (TypeError, ValueError):
            return default

    watchdog = None
    if project_file is not None:
        stage1_timeout = _cfg_int("project_job_hard_cap_sec", DEFAULT_PROJECT_HARD_CAP_SEC)
        judge = sched_cfg.get("project_watch_judge_models")
        watchdog = _ProjectJobWatchdog(
            started=started,
            task_prompt=task_prompt,
            state_dir=state_dir,
            claude_exe_cfg=claude_exe_cfg,
            agy_exe_cfg=agy_exe_cfg,
            project_file=project_file,
            judge_models=judge if isinstance(judge, list) and judge else DEFAULT_WATCH_JUDGE_MODELS,
            idle_stop_sec=_cfg_int("project_watch_idle_stop_sec", 900),
        )
    else:
        stage1_timeout = 900
    run_res = action_router._run_light_model_chain(
        prompt=task_prompt,
        models=model_chain,
        conversation_id=resume_conv_id,
        agy_exe_cfg=agy_exe_cfg,
        claude_exe_cfg=claude_exe_cfg,
        timeout=stage1_timeout,
        cwd=root_dir,
        allow_tools=True,
        stop_on_timeout=True,
        watchdog=watchdog,
        watch_first_sec=_cfg_int("project_watch_first_check_sec", DEFAULT_PROJECT_WATCH_FIRST_SEC),
        watch_interval_sec=_cfg_int("project_watch_interval_sec", DEFAULT_PROJECT_WATCH_INTERVAL_SEC),
    )
    watchdog_reason = str(run_res.get("watchdog_reason") or "").strip()
    stage1_elapsed = int(round(time.time() - started))
    ok = bool(run_res.get("ok"))
    used_model = str(run_res.get("model") or (model_chain[0] if model_chain else "unknown"))
    conv_id = run_res.get("conversation_id") or resume_conv_id
    response_txt = str(run_res.get("response") or "").strip()
    is_rate_limit = bool(run_res.get("is_rate_limit"))
    hit_timeout = bool(run_res.get("timed_out"))
    err_detail = str(run_res.get("stderr") or "").strip()
    if not conv_id and used_model.lower().startswith("claude:") and not ok:
        conv_id = _recover_claude_session_id(started, task_prompt)

    if watchdog is not None:
        try:
            booked = _book_project_usage(state_dir, course, watchdog.base_week, claude_exe_cfg)
            watchdog._log(time.time() - started, f"Proje harcamasi deftere yazildi: %{booked}")
        except Exception as exc:  # ledger must never break the job result
            watchdog._log(time.time() - started, f"Proje harcamasi yazilamadi: {exc}")

    checkpoint_saved = False
    if used_model.lower().startswith("claude:") or project_file is not None:
        checkpoint_saved = _save_project_checkpoint(
            project_file=project_file,
            state_dir=state_dir,
            conv_id=conv_id,
            ok=ok,
            is_rate_limit=is_rate_limit,
            timed_out=hit_timeout,
            err_detail=err_detail,
            stop_reason=watchdog_reason,
        )
        if checkpoint_saved and not response_txt:
            response_txt = (
                "⏳ 5 saatlik Claude limiti dolduğu için oturum güvenle duraklatıldı. "
                "Oturum ID proje_kisitlari.json (kaldigi_yer) içine kaydedildi; limit yenilendiğinde "
                "ODTU_Proje_Zamanlayici aynı oturumu claude --resume ile kaldığı yerden otomatik devam ettirecek."
                if is_rate_limit
                else (
                    f"⏸️ İlerleme bekçisi işi durdurdu: {watchdog_reason}. "
                    if watchdog_reason else "⏳ Oturum süre sınırında duraklatıldı. "
                ) + "Oturum proje_kisitlari.json içine kaydedildi; sonraki saatlik kontrolde kaldığı yerden otomatik devam edecek."
            )

    # Detect newly compiled/updated PDF, TeX, and Markdown files produced during Stage 1
    created_pdfs = _scan_recent_files(root_dir, started, (".pdf",))
    created_texs = _scan_recent_files(root_dir, started, (".tex",))
    created_mds = _scan_recent_files(root_dir, started, (".md",))

    # Stage 2 + 3: Automatic post-PDF audit pipeline (0-token precheck + separate 600s AI audit + recompile)
    audit_info: Dict[str, Any] = {"ran": False, "ok": True, "summary": "", "pdf_paths": [p for _, p in created_pdfs]}
    if created_pdfs or created_texs:
        audit_info = _run_post_pdf_audit_stage(
            job_id=job_id,
            root_dir=root_dir,
            state_dir=state_dir,
            config_path=config_path,
            cfg=cfg,
            agy_exe_cfg=agy_exe_cfg,
            course=course,
            skill=skill,
            user_prompt=user_prompt or task_prompt,
            created_pdfs=created_pdfs,
            created_texs=created_texs,
            created_mds=created_mds,
            notify_telegram=notify_telegram,
        )

    final_pdfs: List[Path] = list(audit_info.get("pdf_paths") or [])
    if (not ok) and final_pdfs:
        ok = True
        if not response_txt:
            response_txt = f"PDF derlendi ({final_pdfs[0].name}), ancak üretim aşamasının son özetinde zaman aşımına ulaşıldı."

    elapsed = int(round(time.time() - started))
    _record_dispatch_session(
        state_dir=state_dir,
        target_label=target_label,
        model=used_model,
        exit_code=0 if ok else 1,
        duration_sec=stage1_elapsed,
        conv_id=conv_id,
        summary=response_txt[:260] if response_txt else "",
        files=[p.name for p in final_pdfs[:3]],
    )
    _remove_queue_item_by_key(state_dir, queue_key_lower)

    # Save report artifact under state_dir for reference
    report_path = state_dir / f"agent-dispatch-{job_id}.md"
    audit_md_section = ""
    if audit_info.get("ran"):
        audit_md_section = (
            f"\n## PDF Kontrol Sonucu\n\n"
            f"- **Durum:** {'Başarılı' if audit_info.get('ok') else 'Uyarı / Tamamlanamadı'}\n"
            f"- **Denetim Modeli:** {audit_info.get('model') or '-'}\n"
            f"- **Denetim Süresi:** {audit_info.get('elapsed') or 0} sn\n"
            f"- **Yeniden Derlendi:** {'Evet' if audit_info.get('recompiled') else 'Hayır'}\n\n"
            f"{audit_info.get('summary') or '(Özet üretilmedi)'}\n"
        )
    used_resume_cmd = (
        f"claude --resume {conv_id}"
        if conv_id and str(used_model).strip().lower().startswith("claude:")
        else (f"agy --conversation {conv_id}" if conv_id else "")
    )
    try:
        report_content = (
            f"# Ajan Görev Raporu ({job_id})\n\n"
            f"- **Ders:** {course}\n"
            f"- **Model:** {used_model}\n"
            f"- **Toplam Süre:** {elapsed} sn (Üretim: {stage1_elapsed} sn)\n"
            f"- **Durum:** {'Başarılı' if ok else 'Hata'}\n"
            + (f"- **Oturum:** `{used_resume_cmd}`\n" if used_resume_cmd else "")
            + f"\n## Sonuç\n\n{response_txt or '(Çıktı üretilmedi)'}\n"
            + audit_md_section
        )
        report_path.write_text(report_content, encoding="utf-8")
    except OSError:
        pass

    if notify_telegram and notifier is not None:
        title = (
            f"✅ Ajan Görevi Tamamlandı ({course})"
            if ok
            else f"⚠️ Ajan Görevi Başarısız ({course})"
        )
        full_body = response_txt if response_txt else "Ajan çıktı üretemedi."
        if audit_info.get("ran"):
            if audit_info.get("ok"):
                audit_summary_txt = str(audit_info.get("summary") or "Kontrolden sorunsuz geçti.").strip()
                full_body += (
                    f"\n\n📋 PDF Kontrol Özeti ({audit_info.get('elapsed', 0)} sn):\n"
                    f"{audit_summary_txt}"
                )
            else:
                full_body += (
                    "\n\n⚠️ PDF Kontrol Uyarısı: Mekanik ön kontrol yapıldı ancak otomatik AI PDF denetim "
                    "turu tamamlanamadı (kota/zaman aşımı). Oluşturulan PDF yine de aşağıda gönderiliyor."
                )
        if used_resume_cmd:
            full_body += f"\n\nDevam: {used_resume_cmd}"
        # Split long responses cleanly on newline boundaries so math/equations never truncate mid-number
        chunks: List[str] = []
        rem = full_body
        max_chunk = 3600
        while rem:
            if len(rem) <= max_chunk:
                chunks.append(rem)
                break
            cut = rem.rfind("\n", 0, max_chunk)
            if cut <= 0:
                cut = max_chunk
            chunks.append(rem[:cut].rstrip())
            rem = rem[cut:].lstrip()
        try:
            for idx, part in enumerate(chunks, start=1):
                part_title = title if idx == 1 else f"{title} ({idx}/{len(chunks)})"
                notifier.dispatch_notification(
                    config_path=str(config_path) if config_path else None,
                    state_dir_override=str(state_dir),
                    event="agent_dispatch_completed",
                    title=part_title,
                    message=part,
                    force=True,
                )
            if final_pdfs and hasattr(notifier, "send_telegram_document"):
                newest_pdf = final_pdfs[0]
                pdf_caption = (
                    f"📄 Kontrol Edilmiş PDF ({course}): {newest_pdf.name}"
                    if (audit_info.get("ran") and audit_info.get("ok"))
                    else f"📄 Oluşturulan PDF ({course}): {newest_pdf.name}"
                )
                notifier.send_telegram_document(
                    newest_pdf,
                    caption=pdf_caption,
                    config_path=str(config_path) if config_path else None,
                    timeout=90,
                )
        except Exception as exc:
            try:
                with (state_dir / "telegram-bot.log").open("a", encoding="utf-8") as lf:
                    lf.write(f"[ERROR] dispatch_notification failed ({job_id}): {exc}\n")
            except OSError:
                pass


def _run_project_job_with_marker(**kw: Any) -> None:
    """Run a dispatched job; a project job leaves `.calisan-proje-<course>.json` while it runs
    so ProjectLoop and the panel can see it (the queue item is cleared by the watcher)."""
    marker: Optional[Path] = None
    if kw.get("project_file") is not None:
        marker = Path(kw["state_dir"]) / f".calisan-proje-{kw.get('course')}.json"
        try:
            marker.write_text(
                json.dumps({
                    "jobId": kw.get("job_id"),
                    "course": kw.get("course"),
                    "pid": os.getpid(),
                    "startedAt": datetime.now().isoformat(timespec="seconds"),
                }, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            marker = None
    try:
        _run_dispatched_agent_worker(**kw)
    finally:
        if marker is not None:
            try:
                marker.unlink()
            except OSError:
                pass


def dispatch_agent_job(
    root_dir: Path,
    state_dir: Path,
    config_path: Optional[Path],
    courses: Sequence[str],
    body: Dict[str, Any],
) -> Tuple[int, Dict[str, Any]]:
    """Enqueue an approved free-form agent task to FastLane and start background `agy`."""
    root_res = Path(root_dir).resolve()
    state_res = Path(state_dir).resolve()

    user_prompt = str(body.get("prompt") or body.get("instruction") or "").strip()
    if not user_prompt:
        return 400, {"ok": False, "message": "Ajan görevi için 'prompt' zorunludur."}

    course = str(body.get("course") or "").strip()
    if not course or not _SAFE_COURSE_RE.fullmatch(course):
        return 400, {
            "ok": False,
            "needs_course": True,
            "message": "Hedef ders belirtilmedi veya geçersiz (varsayılan ders ataması kapalı). Lütfen önce doğru dersi seçin.",
        }

    skill = str(body.get("skill") or "").strip()
    requested_model = str(body.get("model") or "").strip()
    notify_telegram = bool(body.get("notifyTelegram", True))
    raw_targets = body.get("targetFiles") or body.get("files") or []
    if isinstance(raw_targets, str):
        raw_targets = [raw_targets]

    validated_targets: List[Path] = []
    for t in raw_targets:
        ts = str(t or "").strip()
        if not ts:
            continue
        p = Path(ts)
        res = p.resolve() if p.is_absolute() else (root_res / p).resolve()
        if _is_inside(root_res, res, allow_equal=False) and res.exists():
            validated_targets.append(res)

    # Resolve model chain from config.yaml
    cfg = action_router.load_yaml_file(config_path) if config_path else {}
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    default_primary = str(models_cfg.get("audit_primary") or "gemini-4-neon-medium").strip()
    fallbacks = models_cfg.get("audit_fallbacks")
    fb_list = (
        [str(x).strip() for x in fallbacks if str(x).strip()]
        if isinstance(fallbacks, list) and fallbacks
        else ["gemini-helium-high", "claude:sonnet:medium"]
    )
    primary = requested_model or default_primary
    resume_conv_id = str(body.get("conversationId") or body.get("resumeSessionId") or "").strip() or None
    project_file = next(
        (p for p in validated_targets if p.name.lower() == "proje_kisitlari.json"),
        None,
    )
    no_fallback = bool(body.get("noFallback", False)) or (
        primary.lower().startswith("claude:") and project_file is not None
    )
    model_chain = [primary] if no_fallback else ([primary] + [m for m in fb_list if m != primary])

    job_id = uuid.uuid4().hex[:10]
    anchor_target = (
        validated_targets[0]
        if validated_targets
        else (root_res / course if (root_res / course).exists() else root_res / ".agent" / "scripts" / f"dispatch_{job_id}.txt")
    )
    # Ensure enqueue_scoped_telegram_job receives a valid path strictly inside root_dir
    if anchor_target.resolve() == root_res:
        anchor_target = state_res / f"dispatch_{job_id}.txt"

    target_label = f"Telegram Ajan ({course}): {user_prompt[:180]}"
    enqueue_res = action_router.enqueue_scoped_telegram_job(
        state_dir=state_res,
        workspace_root=root_res,
        course=course,
        allowed_target=anchor_target,
        job_type="AgentDispatch",
        prompt_context=user_prompt,
        model=model_chain[0] if model_chain else "",
        skill=skill,
    )

    files_block = (
        "\n".join(f"- {p}" for p in validated_targets)
        if validated_targets
        else f"- (Ders klasörü: {root_res / course})"
    )
    skill_line = f"İlgili beceri/kılavuz: {skill}\n" if skill else ""
    skill_guidance = ""
    if project_file is not None:
        skill_guidance = (
            f"- Bu bir PROJE işidir (ödev değil). Önce {project_file} ve aynı klasördeki README.md / "
            "önceki faz dokümanlarını oku; `proje_kisitlari.json` içindeki ders materyali sadakati ve kota/sınır kurallarına uy.\n"
            "- Bitirdiğinde ilgili fazın `durum` alanını `tamamlandi` yap; yarıda kalırsa `kaldigi_yer` alanına "
            "biten ve kalan işleri yaz ve `aktif=true` yap. İş sürerken ara kayıtta `aktif=true` yazma; zamanlayıcı onu yeniden başlatma sinyali sayar.\n"
        )
    elif _is_homework_context(skill, user_prompt, validated_targets) or any(
        k in (skill or "").lower() for k in ("latex", "soru-cozucu")
    ):
        skill_guidance = (
            f"- Ödev çözümü ve PDF üretimi için '{root_res / '.agent' / 'skills' / 'soru-cozucu' / 'SKILL.md'}' "
            f"ve '{root_res / '.agent' / 'skills' / 'latex-asistan-v2' / 'SKILL.md'}' kurallarına tam uy "
            "(preambülde \\renewcommand{\\familydefault}{\\sfdefault}, \\sffamily, lmodern, hyperref, \\tableofcontents, "
            "ödevlerde \\pagestyle{empty}, MATLAB kodlarında matlab-prettifier/upquote/frame=none/numbers=none, "
            "TikZ/PGFPlots çizimlerinde \\resizebox ve [H] yerleşimi, AI izi yasağı, teknik terimler İngilizce).\n"
            "- PDF derledikten sonra .aux/.log/.out/.toc geçici dosyalarını temizle.\n"
        )
    full_prompt = (
        f"Çalışma alanı: {root_res}\n"
        f"Hedef ders: {course}\n"
        f"{skill_line}"
        f"Hedef dosya(lar):\n{files_block}\n\n"
        f"Kullanıcı tarafından Telegram üzerinden onaylanan görev:\n{user_prompt}\n\n"
        "Kurallar:\n"
        "- Yalnızca hedef ders/dosyalar kapsamında çalış; ilgisiz dosyaları silme veya taşıma.\n"
        f"{skill_guidance}"
        "- Bulgularını ve yaptığın işlemleri Türkçe, net ve özet bir rapor halinde yanıtla.\n"
        "- ÖNEMLİ BİÇİM KURALI (Telegram): Yanıtın doğrudan Telegram'da okunacak! ASLA ham LaTeX ($...$, $$...$$, \\frac, \\begin{bmatrix}, \\implies) veya file:/// Markdown linki kullanma. Bunun yerine okunaklı Unicode matematik (d₁, d₂, d₃, ×, ≈, ⇒, ∑, √, ², ⁻⁶, ≤, ≥) ve sade düz metin kullan."
    )

    execute_now = bool(body.get("execute", True))
    if execute_now:
        worker = threading.Thread(
            target=_run_project_job_with_marker,
            kwargs={
                "job_id": job_id,
                "root_dir": root_res,
                "state_dir": state_res,
                "config_path": config_path,
                "course": course,
                "task_prompt": full_prompt,
                "model_chain": model_chain,
                "target_label": target_label,
                "queue_key_lower": str(enqueue_res.get("key") or "").lower(),
                "notify_telegram": notify_telegram,
                "skill": skill,
                "user_prompt": user_prompt,
                "resume_conv_id": resume_conv_id,
                "project_file": project_file,
            },
            daemon=True,
        )
        worker.start()

    return 200, {
        "ok": True,
        "jobId": job_id,
        "course": course,
        "model": primary,
        "skill": skill or None,
        "lane": "FastLane",
        "source": "urgent_telegram",
        "targetFiles": [_norm_rel_path(root_res, p) for p in validated_targets],
        "queue": enqueue_res,
        "message": f"Ajan görevi FastLane kuyruğuna eklendi ve başlatıldı ({course} / {primary}).",
    }
