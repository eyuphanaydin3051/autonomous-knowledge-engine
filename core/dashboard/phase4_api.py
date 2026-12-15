"""Phase 4 API module for Autonomous Knowledge Engine (AKE) Dashboard.

Provides pure-stdlib backend handlers for:
- Numeric verification ledger inspection (`sayisal-dogrulama.json`)
- Triage & manual review queue inspection (`_Inceleme_Gerekli/`, `triyaj-kayitlari.json`)
- Review approval (move to course raw inbox + FastLane queue upsert) & discard
- Full-text / semantic knowledge search via `knowledge_index.py`
- Deadline calendar listing, adding, and deletion via `deadline_manager.py`
- Study-aid generation (formula sheets / Anki decks) via `knowledge_index.py`
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CORE_ROOT = Path(__file__).resolve().parent.parent.parent
ORCHESTRATOR_DIR = CORE_ROOT / "core" / "orchestrator"

_STATE_LOCK = threading.Lock()
_SAFE_COURSE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
_PDF_EXTS = {".pdf"}
_TEXT_EXTS = {".md", ".txt", ".tex", ".py", ".csv"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_text_safe(path: Path) -> str:
    if not path.is_file():
        return ""
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return ""


def _read_json_safe(path: Path, default: Any) -> Any:
    raw = _read_text_safe(path).strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp_path), str(path))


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


def _norm_path_key(path: Path) -> str:
    s = str(path.resolve())
    return s.lower() if os.name == "nt" else s


def _parse_iso_timestamp(value: Any, fallback_mtime: float = 0.0) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if s:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                pass
            try:
                dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                pass
    return fallback_mtime


def _preview_type_for_path(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _PDF_EXTS:
        return "pdf"
    if ext in _TEXT_EXTS:
        return "text"
    return "other"


def _resolve_course_name(raw_course: str, courses: List[str]) -> Optional[str]:
    cleaned = str(raw_course or "").strip()
    if not cleaned or cleaned in (".", "..") or not _SAFE_COURSE_RE.fullmatch(cleaned):
        return None
    if courses:
        for c in courses:
            if c == cleaned:
                return c
        lowered = cleaned.lower()
        for c in courses:
            if c.lower() == lowered:
                return c
        return None
    return cleaned


def _move_unique(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / src.name
    if dest_path.exists():
        counter = 1
        while True:
            cand = dest_dir / f"{src.stem}_{counter}{src.suffix}"
            if not cand.exists():
                dest_path = cand
                break
            counter += 1
    shutil.move(str(src), str(dest_path))
    return dest_path


def _load_orchestrator_module(script_name: str) -> Optional[Any]:
    script_path = ORCHESTRATOR_DIR / script_name
    if not script_path.is_file():
        return None
    mod_name = f"ake_orch_{script_path.stem}"
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(script_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _run_orchestrator_cli(
    script_name: str, args: List[str], timeout: int = 120
) -> Tuple[int, str, str]:
    script_path = ORCHESTRATOR_DIR / script_name
    if not script_path.is_file():
        return 127, "", f"{script_name} modülü bulunamadı: {script_path}"
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "cwd": str(ORCHESTRATOR_DIR),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [sys.executable, str(script_path)] + args
    try:
        proc = subprocess.run(cmd, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"{script_name} zaman aşımına uğradı ({timeout}s)."
    except OSError as exc:
        return 1, "", str(exc)


def _parse_json_stdout(stdout: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s:
            continue
        if s.startswith("{") or s.startswith("["):
            try:
                return json.loads(s)
            except Exception:
                continue
    return None


def _find_knowledge_db(root_dir: Path) -> Optional[Path]:
    candidates = [
        root_dir / ".agent" / "scripts" / "knowledge.db",
        root_dir / ".agent" / "knowledge.db",
        root_dir / "knowledge.db",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _ensure_knowledge_index_ready(root_dir: Path) -> Optional[str]:
    if _find_knowledge_db(root_dir) is not None:
        return None
    rc, _out, err = _run_orchestrator_cli(
        "knowledge_index.py",
        ["sync", "--workspace", str(root_dir)],
        timeout=180,
    )
    if rc != 0:
        return err.strip() or "Bilgi indeksi oluşturulamadı."
    return None


# ---------------------------------------------------------------------------
# 1. Numeric Verification Ledger API
# ---------------------------------------------------------------------------


def list_verifications(state_dir: Path) -> List[Dict[str, Any]]:
    """Read <state_dir>/sayisal-dogrulama.json safely, newest first (max 100)."""
    state_dir = Path(state_dir).resolve()
    ledger_path = state_dir / "sayisal-dogrulama.json"
    with _STATE_LOCK:
        raw = _read_json_safe(ledger_path, [])

    if isinstance(raw, dict):
        for key in ("items", "entries", "records", "verifications"):
            if isinstance(raw.get(key), list):
                raw = raw[key]
                break
        else:
            raw = [raw] if raw else []

    if not isinstance(raw, list):
        return []

    sortable: List[Tuple[float, int, Dict[str, Any]]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            continue
        ts = _parse_iso_timestamp(
            entry.get("timestamp")
            or entry.get("Timestamp")
            or entry.get("verified_at")
            or entry.get("created_at")
            or entry.get("date"),
            0.0,
        )
        sortable.append((ts, idx, dict(entry)))

    sortable.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return [row[2] for row in sortable[:100]]


# ---------------------------------------------------------------------------
# 2. Review Queue API
# ---------------------------------------------------------------------------


def _load_triage_records_unlocked(triage_path: Path) -> List[Dict[str, Any]]:
    raw = _read_json_safe(triage_path, [])
    if isinstance(raw, dict):
        if isinstance(raw.get("items"), list):
            raw = raw["items"]
        elif isinstance(raw.get("records"), list):
            raw = raw["records"]
        else:
            raw = [raw] if raw else []
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _resolve_triage_entry_path(
    root_dir: Path, review_dir: Path, rec: Dict[str, Any]
) -> Optional[Path]:
    raw_path = str(
        rec.get("path")
        or rec.get("Path")
        or rec.get("reviewPath")
        or rec.get("relPath")
        or ""
    ).strip()
    if raw_path:
        p = Path(raw_path)
        cand = p.resolve() if p.is_absolute() else (root_dir / p).resolve()
        if cand.is_file() and _is_inside(root_dir, cand):
            return cand

    fname = str(rec.get("fileName") or rec.get("FileName") or rec.get("filename") or "").strip()
    if fname:
        cand = (review_dir / fname).resolve()
        if cand.is_file() and _is_inside(review_dir, cand):
            return cand
    return None


def _build_review_item(
    root_dir: Path, file_path: Path, rec: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    rec = rec or {}
    resolved = file_path.resolve()
    try:
        st = resolved.stat()
        size_bytes = st.st_size
        mtime = st.st_mtime
    except OSError:
        size_bytes = 0
        mtime = 0.0

    try:
        rel_path = resolved.relative_to(root_dir).as_posix()
    except ValueError:
        rel_path = resolved.name

    preview_type = _preview_type_for_path(resolved)
    raw_ts = (
        rec.get("timestamp")
        or rec.get("Timestamp")
        or rec.get("created_at")
        or rec.get("updated_at")
    )
    if isinstance(raw_ts, str) and raw_ts.strip():
        ts_str = raw_ts.strip()
    else:
        ts_str = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    raw_conf = rec.get("confidence", rec.get("Confidence"))
    confidence: Optional[float]
    if isinstance(raw_conf, (int, float)):
        confidence = float(raw_conf)
    elif isinstance(raw_conf, str):
        try:
            confidence = float(raw_conf.strip())
        except ValueError:
            confidence = None
    else:
        confidence = None

    predicted = str(
        rec.get("predictedCourse")
        or rec.get("predicted_course")
        or rec.get("Course")
        or rec.get("course")
        or ""
    ).strip()

    reason = str(
        rec.get("reason")
        or rec.get("Reason")
        or rec.get("note")
        or rec.get("Status")
        or "Manuel inceleme gerekli"
    ).strip()

    return {
        "fileName": resolved.name,
        "path": str(resolved),
        "relPath": rel_path,
        "reviewType": preview_type,
        "previewType": preview_type,
        "predictedCourse": predicted,
        "confidence": confidence,
        "reason": reason,
        "sizeKB": round(size_bytes / 1024.0, 1),
        "timestamp": ts_str,
    }


def list_reviews(root_dir: Path, state_dir: Path) -> Dict[str, Any]:
    """List pending review items from triyaj-kayitlari.json and _Inceleme_Gerekli/."""
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()
    review_dir = (root_dir / "_Inceleme_Gerekli").resolve()
    triage_path = state_dir / "triyaj-kayitlari.json"

    with _STATE_LOCK:
        records = _load_triage_records_unlocked(triage_path)

    seen_keys = set()
    by_name: Dict[str, Dict[str, Any]] = {}
    sortable: List[Tuple[float, str, Dict[str, Any]]] = []

    for rec in records:
        fname_hint = str(
            rec.get("fileName") or rec.get("FileName") or rec.get("filename") or ""
        ).strip()
        if fname_hint:
            by_name[fname_hint.lower()] = rec

        needs_rev = rec.get("needs_review")
        if needs_rev is None:
            needs_rev = rec.get("needsReview")
        if needs_rev is not True:
            continue

        resolved = _resolve_triage_entry_path(root_dir, review_dir, rec)
        if resolved is None or not resolved.is_file():
            continue

        key = _norm_path_key(resolved)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        item = _build_review_item(root_dir, resolved, rec)
        try:
            mtime = resolved.stat().st_mtime
        except OSError:
            mtime = 0.0
        sort_ts = _parse_iso_timestamp(item.get("timestamp"), mtime)
        sortable.append((sort_ts, resolved.name.lower(), item))

    if review_dir.is_dir():
        for entry in sorted(review_dir.rglob("*"), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            resolved = entry.resolve()
            key = _norm_path_key(resolved)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            matched_rec = by_name.get(resolved.name.lower())
            if matched_rec is not None and matched_rec.get("needs_review") is False:
                # File is still physically present in _Inceleme_Gerekli; surface it with clean reason.
                matched_rec = {
                    "predictedCourse": matched_rec.get("predictedCourse") or matched_rec.get("Course") or "",
                    "confidence": matched_rec.get("confidence"),
                    "reason": "İnceleme klasöründe bekliyor",
                }
            item = _build_review_item(root_dir, resolved, matched_rec)
            try:
                mtime = resolved.stat().st_mtime
            except OSError:
                mtime = 0.0
            sort_ts = _parse_iso_timestamp(item.get("timestamp"), mtime)
            sortable.append((sort_ts, resolved.name.lower(), item))

    sortable.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return {"ok": True, "items": [row[2] for row in sortable]}


# ---------------------------------------------------------------------------
# 3. Review Approval / Discard API
# ---------------------------------------------------------------------------


def _resolve_review_target(
    root_dir: Path, review_dir: Path, body: Dict[str, Any]
) -> Tuple[Optional[Path], Optional[str]]:
    raw = str(
        body.get("path")
        or body.get("relPath")
        or body.get("fileName")
        or body.get("filename")
        or ""
    ).strip()
    if not raw:
        return None, "İnceleme dosya yolu belirtilmedi."

    p = Path(raw)
    if p.is_absolute():
        target = p.resolve()
    elif p.parts and p.parts[0] == "_Inceleme_Gerekli":
        target = (root_dir / p).resolve()
    else:
        target = (review_dir / p).resolve()

    if not _is_inside(review_dir, target, allow_equal=False):
        return None, "Geçersiz inceleme yolu: dosya _Inceleme_Gerekli dizini içinde olmalıdır."
    return target, None


def _update_triage_log(
    triage_path: Path,
    root_dir: Path,
    target: Path,
    file_size: int,
    updates: Dict[str, Any],
) -> None:
    target_key = _norm_path_key(target)
    try:
        target_rel = target.relative_to(root_dir).as_posix().lower()
    except ValueError:
        target_rel = ""
    sig = f"{target.name}|{file_size}"
    name_lower = target.name.lower()

    with _STATE_LOCK:
        records = _load_triage_records_unlocked(triage_path)
        matched_idx: Optional[int] = None

        for idx, rec in enumerate(records):
            rec_path_raw = str(rec.get("path") or rec.get("Path") or "").strip()
            if rec_path_raw:
                try:
                    p = Path(rec_path_raw)
                    cand = p.resolve() if p.is_absolute() else (root_dir / p).resolve()
                    if _norm_path_key(cand) == target_key:
                        matched_idx = idx
                        break
                except Exception:
                    pass
            rec_rel = str(rec.get("relPath") or "").strip().lower()
            if target_rel and rec_rel == target_rel:
                matched_idx = idx
                break
            if str(rec.get("Signature") or "") == sig:
                matched_idx = idx
                break

        if matched_idx is None:
            for idx in range(len(records) - 1, -1, -1):
                rec = records[idx]
                rec_name = str(
                    rec.get("FileName") or rec.get("fileName") or rec.get("filename") or ""
                ).strip()
                if rec_name.lower() == name_lower:
                    matched_idx = idx
                    break

        if matched_idx is None:
            entry: Dict[str, Any] = {
                "Timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "Signature": sig,
                "FileName": target.name,
                "path": str(target),
            }
            entry.update(updates)
            records.append(entry)
        else:
            records[matched_idx].update(updates)

        if len(records) > 300:
            records = records[-300:]
        _write_json_atomic(triage_path, records)


def _upsert_fastlane_queue(
    queue_path: Path, course: str, file_name: str, mtime: float
) -> None:
    last_write = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
    new_entry: Dict[str, Any] = {
        "Tier": "1_Yeni_Konu",
        "Lane": "FastLane",
        "Course": course,
        "IsNew": True,
        "IsUrgent": False,
        "IsPinned": False,
        "IsDeferred": False,
        "Category": "Konu",
        "FileName": file_name,
        "LastWrite": last_write,
    }

    course_low = course.lower()
    fname_low = file_name.lower()

    with _STATE_LOCK:
        raw = _read_json_safe(queue_path, [])
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            raw = []

        filtered: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            ic = str(item.get("Course") or item.get("course") or "").strip().lower()
            fn = str(item.get("FileName") or item.get("fileName") or "").strip().lower()
            if ic == course_low and fn == fname_low:
                continue
            filtered.append(item)

        updated = [new_entry] + filtered
        _write_json_atomic(queue_path, updated)


def approve_or_discard_review(
    root_dir: Path, state_dir: Path, courses: List[str], body: Dict[str, Any]
) -> Tuple[int, Dict[str, Any]]:
    """Approve (route to course inbox + FastLane queue) or discard a review file."""
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()
    if not isinstance(body, dict):
        return 400, {"ok": False, "message": "Geçersiz istek gövdesi."}

    review_dir = (root_dir / "_Inceleme_Gerekli").resolve()
    target, err = _resolve_review_target(root_dir, review_dir, body)
    if err or target is None:
        return 400, {"ok": False, "message": err or "Geçersiz inceleme yolu."}

    if not target.exists() or not target.is_file():
        return 404, {"ok": False, "message": f"İnceleme dosyası bulunamadı: {target.name}"}

    try:
        st = target.stat()
        file_size = st.st_size
        file_mtime = st.st_mtime
    except OSError:
        file_size = 0
        file_mtime = datetime.now().timestamp()

    action = str(body.get("action") or "approve").strip().lower()
    triage_path = state_dir / "triyaj-kayitlari.json"
    queue_path = state_dir / "oncelik-kuyrugu.json"

    if action == "discard":
        delete_flag = bool(body.get("delete", False))
        raw_course = str(body.get("course") or "").strip()
        course = _resolve_course_name(raw_course, courses) if raw_course else None

        if delete_flag:
            target.unlink()
            _update_triage_log(
                triage_path,
                root_dir,
                target,
                file_size,
                {
                    "needs_review": False,
                    "Status": "Discarded",
                    "deleted": True,
                    "updated_at": _utc_now_iso(),
                },
            )
            return 200, {
                "ok": True,
                "action": "discard",
                "deleted": True,
                "fileName": target.name,
                "message": f"İnceleme dosyası silindi: {target.name}",
            }

        if course is None:
            return 400, {
                "ok": False,
                "message": "Reddetmek için geçerli bir ders belirtin veya kalıcı silme (delete=true) seçin.",
            }

        dest_dir = (root_dir / course / "00_Ham_Materyaller" / "_Diger_Dosyalar").resolve()
        if not _is_inside(root_dir, dest_dir):
            return 400, {"ok": False, "message": "Geçersiz hedef dizin."}

        dest_path = _move_unique(target, dest_dir)
        _update_triage_log(
            triage_path,
            root_dir,
            target,
            file_size,
            {
                "needs_review": False,
                "Status": "Discarded",
                "Course": course,
                "destPath": str(dest_path),
                "updated_at": _utc_now_iso(),
            },
        )
        return 200, {
            "ok": True,
            "action": "discard",
            "deleted": False,
            "course": course,
            "fileName": dest_path.name,
            "destPath": str(dest_path),
            "message": f"Dosya _Diger_Dosyalar klasörüne taşındı: {course}/{dest_path.name}",
        }

    if action != "approve":
        return 400, {"ok": False, "message": f"Bilinmeyen inceleme işlemi: {action}"}

    raw_course = str(body.get("course") or "").strip()
    course = _resolve_course_name(raw_course, courses)
    if course is None:
        return 400, {"ok": False, "message": f"Geçersiz veya boş ders adı: {raw_course or '(boş)'}"}

    chosen_type = str(body.get("tur") or "").strip()
    if chosen_type:
        # Siniflandirma kapisi (siniflandirma-kapisi.py) karari uygular: dosya FastLane'e
        # atilmaz, aksi halde kapi calismadan dosya adina gore islenebilir.
        if chosen_type not in ("Odev", "DersNotu", "ProjeBelgesi", "Feedback", "Cozum", "Diger"):
            return 400, {"ok": False, "message": f"Geçersiz tür: {chosen_type}"}
        user_path = state_dir / "siniflandirma-kullanici.json"
        try:
            secimler = json.loads(user_path.read_text(encoding="utf-8-sig")) if user_path.is_file() else {}
            if not isinstance(secimler, dict):
                secimler = {}
        except Exception:
            secimler = {}
        secimler[f"{course}|{target.name.lower()}"] = chosen_type
        _write_json_atomic(user_path, secimler)
        _update_triage_log(
            triage_path,
            root_dir,
            target,
            file_size,
            {
                "needs_review": False,
                "Status": "TypeChosen",
                "Course": course,
                "chosenType": chosen_type,
                "updated_at": _utc_now_iso(),
            },
        )
        return 200, {
            "ok": True,
            "action": "approve",
            "course": course,
            "tur": chosen_type,
            "fileName": target.name,
            "message": f"Tür kaydedildi: {course}/{target.name} → {chosen_type}. İzleyici bir sonraki turda uygular ve kuralı öğrenir.",
        }

    dest_dir = (root_dir / course / "00_Ham_Materyaller" / "Islenmeyi_Bekleyenler").resolve()
    if not _is_inside(root_dir, dest_dir):
        return 400, {"ok": False, "message": "Geçersiz hedef dizin."}

    dest_path = _move_unique(target, dest_dir)
    _update_triage_log(
        triage_path,
        root_dir,
        target,
        file_size,
        {
            "needs_review": False,
            "Status": "Approved",
            "Course": course,
            "destPath": str(dest_path),
            "updated_at": _utc_now_iso(),
        },
    )
    _upsert_fastlane_queue(queue_path, course, dest_path.name, file_mtime)

    return 200, {
        "ok": True,
        "action": "approve",
        "course": course,
        "fileName": dest_path.name,
        "destPath": str(dest_path),
        "message": f"Onaylandı ve FastLane kuyruğuna eklendi: {course}/{dest_path.name}",
    }


# ---------------------------------------------------------------------------
# 4. Knowledge Search API
# ---------------------------------------------------------------------------


def search_knowledge(
    root_dir: Path, query: str, course: str = "", top: int = 8
) -> Tuple[int, Dict[str, Any]]:
    """Query the workspace knowledge index via knowledge_index.py (auto-syncing if needed)."""
    root_dir = Path(root_dir).resolve()
    cleaned_query = str(query or "").strip()
    if not cleaned_query:
        return 400, {
            "ok": False,
            "query": "",
            "results": [],
            "message": "Arama sorgusu (q) boş olamaz.",
        }

    cleaned_course = str(course or "").strip()
    if cleaned_course and (
        cleaned_course in (".", "..") or not _SAFE_COURSE_RE.fullmatch(cleaned_course)
    ):
        return 400, {
            "ok": False,
            "query": cleaned_query,
            "results": [],
            "message": f"Geçersiz ders filtresi: {cleaned_course}",
        }

    try:
        top_n = max(1, min(50, int(top)))
    except (TypeError, ValueError):
        top_n = 8

    sync_err = _ensure_knowledge_index_ready(root_dir)
    if sync_err is not None:
        code = 503 if "bulunamadı" in sync_err else 500
        return code, {
            "ok": False,
            "query": cleaned_query,
            "results": [],
            "message": sync_err,
        }

    cli_args = [
        "query",
        "--workspace",
        str(root_dir),
        "--q",
        cleaned_query,
        "--top",
        str(top_n),
        "--json",
    ]
    if cleaned_course:
        cli_args.extend(["--course", cleaned_course])

    rc, stdout, stderr = _run_orchestrator_cli("knowledge_index.py", cli_args, timeout=60)
    if rc != 0:
        code = 503 if rc == 127 else 500
        return code, {
            "ok": False,
            "query": cleaned_query,
            "results": [],
            "message": stderr.strip() or stdout.strip() or "Bilgi arama komutu başarısız oldu.",
        }

    parsed = _parse_json_stdout(stdout)
    if isinstance(parsed, dict):
        if parsed.get("ok") is False:
            return 500, {
                "ok": False,
                "query": cleaned_query,
                "results": [],
                "message": str(parsed.get("message") or "Arama hatası."),
            }
        results = parsed.get("results")
        if not isinstance(results, list):
            results = parsed.get("items") if isinstance(parsed.get("items"), list) else []
        return 200, {"ok": True, "query": cleaned_query, "results": results}

    if isinstance(parsed, list):
        return 200, {"ok": True, "query": cleaned_query, "results": parsed}

    return 500, {
        "ok": False,
        "query": cleaned_query,
        "results": [],
        "message": "knowledge_index.py çıktısı JSON olarak ayrıştırılamadı.",
    }


# ---------------------------------------------------------------------------
# 5. Deadline Calendar API
# ---------------------------------------------------------------------------


def _call_deadline_module_fn(
    fn_names: Tuple[str, ...], kwargs_pool: Dict[str, Any]
) -> Optional[Any]:
    mod = _load_orchestrator_module("deadline_manager.py")
    if mod is None:
        return None
    for fn_name in fn_names:
        fn = getattr(mod, fn_name, None)
        if not callable(fn):
            continue
        try:
            sig = inspect.signature(fn)
            call_kwargs: Dict[str, Any] = {}
            for param_name, param in sig.parameters.items():
                if param_name in kwargs_pool:
                    call_kwargs[param_name] = kwargs_pool[param_name]
                elif param.default is inspect.Parameter.empty:
                    call_kwargs = {}
                    break
            else:
                return fn(**call_kwargs)
        except Exception:
            continue
    return None


def _normalize_deadline_list_response(payload: Any) -> Tuple[int, Dict[str, Any]]:
    if isinstance(payload, dict):
        if payload.get("ok") is False:
            return 400, payload
        items = payload.get("items")
        if not isinstance(items, list):
            items = payload.get("deadlines") if isinstance(payload.get("deadlines"), list) else []
        resp = dict(payload)
        resp["ok"] = True
        resp["items"] = items
        return 200, resp
    if isinstance(payload, list):
        return 200, {"ok": True, "items": payload}
    return 500, {"ok": False, "items": [], "message": "Teslim tarihi verisi ayrıştırılamadı."}


def get_or_update_deadlines(
    root_dir: Path, state_dir: Path, body: Optional[Dict[str, Any]] = None
) -> Tuple[int, Dict[str, Any]]:
    """List, add, or delete deadline entries via deadline_manager.py."""
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()

    if body is None:
        rc, stdout, stderr = _run_orchestrator_cli(
            "deadline_manager.py",
            ["list", "--workspace", str(root_dir), "--state-dir", str(state_dir), "--json"],
            timeout=60,
        )
        if rc == 0:
            parsed = _parse_json_stdout(stdout)
            if parsed is not None:
                return _normalize_deadline_list_response(parsed)

        mod_res = _call_deadline_module_fn(
            ("list_deadlines",),
            {"root_dir": root_dir, "workspace": root_dir, "state_dir": state_dir},
        )
        if mod_res is not None:
            return _normalize_deadline_list_response(mod_res)

        code = 503 if rc == 127 else 500
        return code, {
            "ok": False,
            "items": [],
            "message": stderr.strip() or stdout.strip() or "Teslim tarihleri okunamadı.",
        }

    if not isinstance(body, dict):
        return 400, {"ok": False, "message": "Geçersiz istek gövdesi."}

    action = str(body.get("action") or "").strip().lower()
    if action == "add":
        course = str(body.get("course") or "").strip()
        title = str(body.get("title") or "").strip()
        due_iso = str(
            body.get("due_iso") or body.get("dueIso") or body.get("due") or ""
        ).strip()
        notes = str(body.get("notes") or "").strip()

        if not title or not due_iso:
            return 400, {
                "ok": False,
                "message": "Teslim tarihi eklemek için 'title' ve 'due_iso' zorunludur.",
            }
        if course and (course in (".", "..") or not _SAFE_COURSE_RE.fullmatch(course)):
            return 400, {"ok": False, "message": f"Geçersiz ders adı: {course}"}

        mod_res = _call_deadline_module_fn(
            ("add_deadline", "upsert_deadline"),
            {
                "root_dir": root_dir,
                "workspace": root_dir,
                "state_dir": state_dir,
                "course": course,
                "title": title,
                "due_iso": due_iso,
                "due_raw": due_iso,
                "due": due_iso,
                "notes": notes,
            },
        )
        if mod_res is not None:
            if isinstance(mod_res, dict):
                resp = dict(mod_res)
                resp.setdefault("ok", True)
                return (200 if resp.get("ok") else 400), resp
            return 200, {"ok": True, "item": mod_res}

        # Fallback to CLI inspection
        _h_rc, help_out, _h_err = _run_orchestrator_cli(
            "deadline_manager.py", ["add", "--help"], timeout=15
        )
        due_flag = "--due-iso" if "--due-iso" in help_out else "--due"
        cli_args = [
            "add",
            "--workspace",
            str(root_dir),
            "--state-dir",
            str(state_dir),
            "--course",
            course,
            "--title",
            title,
            due_flag,
            due_iso,
        ]
        if notes:
            cli_args.extend(["--notes", notes])
        if "--json" in help_out:
            cli_args.append("--json")

        rc, stdout, stderr = _run_orchestrator_cli("deadline_manager.py", cli_args, timeout=60)
        if rc != 0:
            code = 503 if rc == 127 else 400
            return code, {
                "ok": False,
                "message": stderr.strip() or stdout.strip() or "Teslim tarihi eklenemedi.",
            }
        parsed = _parse_json_stdout(stdout)
        if isinstance(parsed, dict):
            parsed.setdefault("ok", True)
            return 200, parsed
        return 200, {"ok": True, "message": f"Teslim tarihi eklendi: {title}"}

    if action == "delete":
        entry_id = str(body.get("id") or "").strip()
        if not entry_id or not _SAFE_ID_RE.fullmatch(entry_id):
            return 400, {"ok": False, "message": "Geçerli bir teslim tarihi kimliği (id) belirtin."}

        mod_res = _call_deadline_module_fn(
            ("delete_deadline", "remove_deadline"),
            {
                "root_dir": root_dir,
                "workspace": root_dir,
                "state_dir": state_dir,
                "deadline_id": entry_id,
                "entry_id": entry_id,
                "id": entry_id,
            },
        )
        if mod_res is not None:
            if isinstance(mod_res, dict):
                resp = dict(mod_res)
                resp.setdefault("ok", True)
                return (200 if resp.get("ok") else 404), resp
            if isinstance(mod_res, bool):
                return (200 if mod_res else 404), {
                    "ok": mod_res,
                    "message": "Teslim tarihi silindi." if mod_res else "Teslim tarihi bulunamadı.",
                }
            return 200, {"ok": True, "deleted": entry_id}

        _h_rc, help_out, _h_err = _run_orchestrator_cli(
            "deadline_manager.py", ["--help"], timeout=15
        )
        subcmd = "remove" if "remove" in help_out and "delete" not in help_out else "delete"
        cli_args = [
            subcmd,
            "--workspace",
            str(root_dir),
            "--state-dir",
            str(state_dir),
            "--id",
            entry_id,
        ]
        rc, stdout, stderr = _run_orchestrator_cli("deadline_manager.py", cli_args, timeout=60)
        if rc != 0:
            code = 503 if rc == 127 else 400
            return code, {
                "ok": False,
                "message": stderr.strip() or stdout.strip() or "Teslim tarihi silinemedi.",
            }
        parsed = _parse_json_stdout(stdout)
        if isinstance(parsed, dict):
            parsed.setdefault("ok", True)
            return 200, parsed
        return 200, {"ok": True, "deleted": entry_id, "message": f"Teslim tarihi silindi: {entry_id}"}

    return 400, {"ok": False, "message": f"Bilinmeyen teslim tarihi işlemi: {action}"}


# ---------------------------------------------------------------------------
# 6. Study-Aid Generation API
# ---------------------------------------------------------------------------


def generate_study_aid(
    root_dir: Path, course: str, kind: str
) -> Tuple[int, Dict[str, Any]]:
    """Generate formula sheets or Anki decks for a course via knowledge_index.py."""
    root_dir = Path(root_dir).resolve()
    cleaned_course = str(course or "").strip()
    if (
        not cleaned_course
        or cleaned_course in (".", "..")
        or not _SAFE_COURSE_RE.fullmatch(cleaned_course)
    ):
        return 400, {"ok": False, "message": f"Geçersiz veya boş ders adı: {cleaned_course or '(boş)'}"}

    cleaned_kind = str(kind or "").strip().lower()
    if cleaned_kind not in ("formula", "anki"):
        return 400, {
            "ok": False,
            "message": "Geçersiz çalışma materyali türü ('formula' veya 'anki' olmalı).",
        }

    sync_err = _ensure_knowledge_index_ready(root_dir)
    if sync_err is not None:
        code = 503 if "bulunamadı" in sync_err else 500
        return code, {"ok": False, "message": sync_err}

    cli_args = [
        "study-aid",
        "--workspace",
        str(root_dir),
        "--course",
        cleaned_course,
        "--kind",
        cleaned_kind,
    ]
    _h_rc, help_out, _h_err = _run_orchestrator_cli(
        "knowledge_index.py", ["study-aid", "--help"], timeout=15
    )
    if "--json" in help_out:
        cli_args.append("--json")

    rc, stdout, stderr = _run_orchestrator_cli("knowledge_index.py", cli_args, timeout=120)
    if rc != 0:
        code = 503 if rc == 127 else 500
        return code, {
            "ok": False,
            "message": stderr.strip() or stdout.strip() or "Çalışma materyali üretilemedi.",
        }

    parsed = _parse_json_stdout(stdout)
    if isinstance(parsed, dict):
        resp = dict(parsed)
        resp.setdefault("ok", True)
        resp.setdefault("course", cleaned_course)
        resp.setdefault("kind", cleaned_kind)
        return (200 if resp.get("ok") else 500), resp

    return 200, {
        "ok": True,
        "course": cleaned_course,
        "kind": cleaned_kind,
        "output": stdout.strip(),
        "message": f"Çalışma materyali üretildi: {cleaned_course} ({cleaned_kind})",
    }
