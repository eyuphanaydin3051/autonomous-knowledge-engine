"""Files: size check, panel ingest, inbox staging, file search and 0-token sending, cancel menu."""

from __future__ import annotations

from __future__ import annotations
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import dev_sessions  # type: ignore  # noqa: F401

from tgbot.state.pending import (  # noqa: F401
    _PENDING_FILE_SEND_LOCK,
    _PENDING_FILE_SEND_MAP,
)
from tgbot.state.memory import (  # noqa: F401
    _get_chat_memory,
    _update_chat_memory,
)
from tgbot.services.panel_client import (  # noqa: F401
    _fetch_courses,
    _http_json,
    _normalize_dashboard_url,
)
from tgbot.services.config import (  # noqa: F401
    CORE_ROOT,
    MAX_TELEGRAM_FILE_BYTES,
    _log_unauthorized,
    _profile_courses,
    _read_json_safe,
    _write_json_atomic,
    is_authorized_user,
)
from tgbot.domain.intents import (  # noqa: F401
    _EXT_HINT_PATTERNS,
    _SENDABLE_EXTS,
    _STOPWORDS_TR,
    _normalize_match_key,
)
from tgbot.domain.courses import (  # noqa: F401
    _detect_course_in_text,
)

logger = logging.getLogger("ake.telegram.router")

def validate_telegram_file_size(
    file_size_bytes: Optional[int],
    file_bytes: Optional[bytes] = None,
    max_bytes: int = MAX_TELEGRAM_FILE_BYTES,
) -> Tuple[bool, Optional[str]]:
    """Enforce the <= 50 MB Telegram file ingestion size guard."""
    size_val: Optional[int] = None
    if file_bytes is not None:
        size_val = len(file_bytes)
    if file_size_bytes is not None:
        size_val = max(size_val or 0, int(file_size_bytes))

    if size_val is not None and size_val > max_bytes:
        size_mb = round(size_val / (1024 * 1024), 2)
        limit_mb = int(max_bytes / (1024 * 1024))
        return False, (
            f"Dosya boyutu {limit_mb} MB sınırını aşıyor ({size_mb} MB). "
            "Lütfen daha küçük bir PDF/fotoğraf gönderin."
        )
    return True, None


def ingest_telegram_file(
    *,
    file_name: str,
    file_size: Optional[int] = None,
    mime_type: str = "",
    kind: str = "document",
    caption: str = "",
    course: str = "",
    file_bytes: Optional[bytes] = None,
    local_path: Optional[Union[str, Path]] = None,
    file_id: str = "",
    dashboard_url: Optional[str] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """Validate <= 50 MB limit and forward PDF/photo payload to `POST /api/telegram/ingest`."""
    valid_size, size_err = validate_telegram_file_size(file_size, file_bytes=file_bytes)
    if not valid_size:
        return {
            "ok": False,
            "rejected": True,
            "reason": "file_too_large",
            "file_name": file_name,
            "file_size": file_size if file_size is not None else (len(file_bytes) if file_bytes else None),
            "text": f"❌ {size_err}",
            "message": size_err,
        }

    base_url = _normalize_dashboard_url(dashboard_url)
    effective_size = (
        int(file_size)
        if file_size is not None
        else (len(file_bytes) if file_bytes is not None else 0)
    )
    payload: Dict[str, Any] = {
        "source": "telegram",
        "kind": str(kind or "document").strip().lower(),
        "fileName": str(file_name or "telegram_upload").strip(),
        "fileSize": effective_size,
        "mimeType": str(mime_type or "").strip(),
        "caption": str(caption or "").strip(),
        "course": str(course or "").strip(),
        "fileId": str(file_id or "").strip(),
    }
    if local_path is not None:
        payload["localPath"] = str(local_path)
    if file_bytes is not None:
        payload["contentBase64"] = base64.b64encode(file_bytes).decode("ascii")

    ok, code, data, err = _http_json(
        "POST",
        f"{base_url}/api/telegram/ingest",
        payload=payload,
        timeout=timeout,
    )
    msg = (
        str(data.get("message"))
        if isinstance(data, dict) and data.get("message")
        else (err or ("Dosya işleme kuyruğuna alındı." if ok else "Dosya aktarılamadı."))
    )
    return {
        "ok": ok,
        "rejected": False,
        "endpoint": "/api/telegram/ingest",
        "status_code": code,
        "file_name": payload["fileName"],
        "file_size": effective_size,
        "response": data,
        "text": f"{'✅ ' if ok else '❌ '}{msg}",
        "message": msg,
    }


_INBOX_LOCK = threading.Lock()


def _inbox_dir(workspace_root: Optional[Union[str, Path]]) -> Path:
    ws = Path(workspace_root).resolve() if workspace_root else CORE_ROOT / "workspace"
    d = ws / ".agent" / "staging" / "telegram_inbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _build_inbox_keyboard(
    token: str,
    courses: Sequence[str],
    selected_course: str = "",
) -> List[List[Dict[str, str]]]:
    all_courses = [c for c in courses if c][:6]
    if not all_courses:
        all_courses = _profile_courses()

    rows: List[List[Dict[str, str]]] = []
    # Split courses into rows of 3 so ALL configured courses are visible
    for i in range(0, len(all_courses), 3):
        chunk = all_courses[i : i + 3]
        r_btns: List[Dict[str, str]] = []
        for c in chunk:
            lbl = f"✅ {c}" if selected_course.lower() == c.lower() else c
            r_btns.append({"text": lbl, "callback_data": f"ib:cr:{c}:{token}"})
        rows.append(r_btns)

    rows.append(
        [
            {"text": "📘 Konu Notu", "callback_data": f"ib:tp:Konu:{token}"},
            {"text": "📝 Ödev/Soru", "callback_data": f"ib:tp:Odev:{token}"},
            {"text": "⚡ Acil (FastLane)", "callback_data": f"ib:ug:{token}"},
        ]
    )
    rows.append(
        [
            {"text": "🤖 Sadece Ajanla İncele", "callback_data": f"ib:ag:{token}"},
            {"text": "❌ İptal Et (Kuyruğa Alma)", "callback_data": f"ib:cn:{token}"},
        ]
    )
    return rows


def cancel_telegram_inbox_file(
    workspace_root: Optional[Union[str, Path]],
    token: str,
) -> Tuple[bool, str]:
    """Cancel a pending staged inbox file and delete its temp copy so it won't auto-queue."""
    if not token:
        return False, ""
    inbox_path = _inbox_dir(workspace_root)
    meta_file = inbox_path / f"{token}.meta.json"
    with _INBOX_LOCK:
        meta = _read_json_safe(meta_file, None)
        if not isinstance(meta, dict) or meta.get("finalized"):
            return False, ""
        fname = str(meta.get("fileName") or token)
        staged_p = Path(str(meta.get("stagedPath") or ""))
        meta["finalized"] = True
        meta["cancelled"] = True
        _write_json_atomic(meta_file, meta)
    try:
        if staged_p.is_file():
            staged_p.unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
    except OSError:
        pass
    return True, fname


def claim_inbox_file_for_agent(
    workspace_root: Optional[Union[str, Path]],
    token: str,
) -> Optional[Dict[str, Any]]:
    """Move a pending inbox file out of auto-queue and into `.agent/staging/telegram_agent_files/` for `/ajan`."""
    if not token:
        return None
    inbox_path = _inbox_dir(workspace_root)
    meta_file = inbox_path / f"{token}.meta.json"
    with _INBOX_LOCK:
        meta = _read_json_safe(meta_file, None)
        if not isinstance(meta, dict) or meta.get("finalized"):
            return None
        staged_p = Path(str(meta.get("stagedPath") or ""))
        if not staged_p.is_file():
            return None
        meta["finalized"] = True
        meta["claimed_by_agent"] = True
        _write_json_atomic(meta_file, meta)

    ws = Path(workspace_root).resolve() if workspace_root else CORE_ROOT / "workspace"
    agent_dir = ws / ".agent" / "staging" / "telegram_agent_files"
    agent_dir.mkdir(parents=True, exist_ok=True)
    dest_p = agent_dir / staged_p.name
    try:
        shutil.move(str(staged_p), str(dest_p))
        meta_file.unlink(missing_ok=True)
    except OSError:
        dest_p = staged_p
    try:
        rel_p = str(dest_p.resolve().relative_to(ws)).replace("\\", "/")
    except Exception:
        rel_p = str(dest_p)
    return {
        "fileName": str(meta.get("fileName") or dest_p.name),
        "relPath": rel_p,
        "absPath": str(dest_p),
        "selectedCourse": str(meta.get("selectedCourse") or ""),
    }


def stage_telegram_inbox_file(
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    workspace_root: Optional[Union[str, Path]],
    dashboard_url: Optional[str] = None,
    file_name: str,
    file_size: Optional[int] = None,
    mime_type: str = "",
    kind: str = "document",
    caption: str = "",
    file_bytes: bytes,
    file_id: str = "",
    chat_id: Any = None,
) -> Optional[Dict[str, Any]]:
    """Stage incoming file into `.agent/staging/telegram_inbox/` and return interactive keyboard."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("file_upload", user_id, chat_id=chat_id)
        return None

    valid_sz, sz_err = validate_telegram_file_size(file_size, file_bytes=file_bytes)
    if not valid_sz:
        return {"ok": False, "rejected": True, "text": f"❌ {sz_err}", "message": sz_err}

    token = uuid.uuid4().hex[:8]
    inbox_path = _inbox_dir(workspace_root)
    safe_base = re.sub(r"[^A-Za-z0-9_.\-]", "_", Path(file_name or "upload.bin").name) or "upload.bin"
    staged_file = inbox_path / f"{token}_{safe_base}"
    meta_file = inbox_path / f"{token}.meta.json"

    with _INBOX_LOCK:
        staged_file.write_bytes(file_bytes)
        meta = {
            "token": token,
            "fileName": file_name or safe_base,
            "stagedPath": str(staged_file),
            "fileSize": len(file_bytes),
            "mimeType": mime_type,
            "kind": kind,
            "caption": caption,
            "fileId": file_id,
            "selectedCourse": "",
            "docType": "",
            "urgent": False,
            "finalized": False,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        _write_json_atomic(meta_file, meta)

    base_url = _normalize_dashboard_url(dashboard_url)
    courses = _fetch_courses(base_url, timeout=4)
    if not courses:
        courses = _profile_courses()

    detected_course = _detect_course_in_text(f"{file_name} {caption}", courses)
    if detected_course:
        with _INBOX_LOCK:
            meta["selectedCourse"] = detected_course
            _write_json_atomic(meta_file, meta)

    _update_chat_memory(
        chat_id or user_id,
        course=detected_course,
        inbox_token=token,
        inbox_file_name=file_name or safe_base,
    )

    size_kb = round(len(file_bytes) / 1024.0, 1)
    course_hint = f"\nAlgılanan ders: {detected_course}" if detected_course else ""
    text = (
        f"📥 Dosya alındı: {file_name or safe_base} ({size_kb} KB){course_hint}\n"
        "• Kuyruğa almak için önce dersi, sonra türü seçin (varsayılan ders ataması kapalıdır)\n"
        "• Ajanla incelemek için doğrudan /ajan <sorunuz> yazın (otomatik bağlanır, kuyruğa alınmaz)\n"
        "• Vazgeçmek için ❌ İptal Et'e basın:"
    )
    return {
        "ok": True,
        "staged": True,
        "inbox_token": token,
        "staged_path": str(staged_file),
        "buttons": _build_inbox_keyboard(token, courses, selected_course=detected_course),
        "text": text,
        "message": text,
    }


def finalize_telegram_inbox_file(
    *,
    workspace_root: Optional[Union[str, Path]],
    dashboard_url: Optional[str],
    token: str,
    course: Optional[str] = None,
    doc_type: Optional[str] = None,
    urgent: Optional[bool] = None,
    auto_timeout: bool = False,
    timeout: int = 30,
) -> Optional[Dict[str, Any]]:
    """Finalize a staged inbox file into the ingestion pipeline (idempotent)."""
    inbox_path = _inbox_dir(workspace_root)
    meta_file = inbox_path / f"{token}.meta.json"

    with _INBOX_LOCK:
        meta = _read_json_safe(meta_file, None)
        if not isinstance(meta, dict) or meta.get("finalized"):
            return None
        cand_course = str(course if course is not None else meta.get("selectedCourse") or "").strip()
        if cand_course == "__AUTO__":
            cand_course = ""
        if not cand_course:
            base_url = _normalize_dashboard_url(dashboard_url)
            courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
            fname_hint = str(meta.get("fileName") or "")
            cap_hint = str(meta.get("caption") or "")
            cand_course = _detect_course_in_text(f"{fname_hint} {cap_hint}", courses)
        if not cand_course:
            base_url = _normalize_dashboard_url(dashboard_url)
            courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
            fname_lbl = str(meta.get("fileName") or token)
            if auto_timeout:
                msg = (
                    f"❓ `{fname_lbl}` için ders belirlenemedi (varsayılan ders kapalı olduğu için kuyruğa alınmadı).\n"
                    "Lütfen aşağıdan doğru dersi seçin veya ❌ İptal Et'e basın:"
                )
            else:
                msg = (
                    f"❓ `{fname_lbl}` için önce hedef dersi seçmelisiniz (varsayılan ders kapalı).\n"
                    "Aşağıdan dersi seçtikten sonra türü/acil seçeneğini seçin:"
                )
            return {
                "ok": False,
                "needs_course": True,
                "buttons": _build_inbox_keyboard(token, courses, selected_course=""),
                "text": msg,
                "message": msg,
            }
        meta["selectedCourse"] = cand_course
        if doc_type is not None:
            meta["docType"] = doc_type
        if urgent is not None:
            meta["urgent"] = bool(urgent)
        meta["finalized"] = True
        _write_json_atomic(meta_file, meta)

    staged_p = Path(str(meta.get("stagedPath") or ""))
    if not staged_p.is_file():
        return {"ok": False, "text": "⚠️ Geçici dosya artık bulunamadı.", "message": "Staged file missing"}

    raw_bytes = staged_p.read_bytes()
    eff_course = str(meta.get("selectedCourse") or "").strip()
    if eff_course == "__AUTO__":
        eff_course = ""
    eff_type = str(meta.get("docType") or "").strip()
    is_urgent = bool(meta.get("urgent"))

    extra_tags: List[str] = []
    if eff_type:
        extra_tags.append(f"[Tür: {eff_type}]")
    if is_urgent:
        extra_tags.append("[ACİL FastLane]")
    if auto_timeout:
        extra_tags.append("[Otomatik Triyaj]")
    base_caption = str(meta.get("caption") or "").strip()
    full_caption = " ".join(extra_tags + ([base_caption] if base_caption else [])).strip()

    res = ingest_telegram_file(
        file_name=str(meta.get("fileName") or staged_p.name),
        file_size=len(raw_bytes),
        mime_type=str(meta.get("mimeType") or ""),
        kind=str(meta.get("kind") or "document"),
        caption=full_caption,
        course=eff_course,
        file_bytes=raw_bytes,
        file_id=str(meta.get("fileId") or ""),
        dashboard_url=dashboard_url,
        timeout=timeout,
    )

    try:
        staged_p.unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
    except OSError:
        pass

    if auto_timeout:
        prefix = "⏱️ 2 dk içinde seçim yapılmadı; otomatik triyaj ile kuyruğa alındı.\n"
        res["text"] = prefix + str(res.get("text") or "")
    return res


def _handle_inbox_callback(
    *,
    action: str,
    raw_item: str,
    workspace_root: Optional[Union[str, Path]],
    state_dir: Optional[Union[str, Path]],
    dashboard_url: str,
    timeout: int = 15,
    chat_key: Any = None,
) -> Dict[str, Any]:
    _ = state_dir
    inbox_path = _inbox_dir(workspace_root)

    if action == "course":
        # raw_item = "<course>:<token>"
        if ":" not in raw_item:
            return {"ok": False, "text": "⚠️ Geçersiz ders seçimi.", "message": "Invalid course callback"}
        chosen_course, token = raw_item.split(":", 1)
        meta_file = inbox_path / f"{token}.meta.json"
        with _INBOX_LOCK:
            meta = _read_json_safe(meta_file, None)
            if not isinstance(meta, dict) or meta.get("finalized"):
                msg = "ℹ️ Bu dosya zaten işleme alındı."
                return {"ok": True, "text": msg, "message": msg}
            meta["selectedCourse"] = chosen_course
            _write_json_atomic(meta_file, meta)
        courses = _fetch_courses(dashboard_url, timeout=4) or _profile_courses()
        msg = f"📂 Ders seçildi: **{chosen_course}** (`{meta.get('fileName')}`).\nŞimdi alttaki satırdan türü veya ⚡ Acil seçeneğini seçin:"
        return {
            "ok": True,
            "kind": "inbox",
            "action": action,
            "buttons": _build_inbox_keyboard(token, courses, selected_course=chosen_course),
            "text": msg,
            "message": f"Ders seçildi: {chosen_course}",
        }

    if action == "auto":
        token = raw_item.strip()
        res = finalize_telegram_inbox_file(
            workspace_root=workspace_root,
            dashboard_url=dashboard_url,
            token=token,
            course="__AUTO__",
            timeout=timeout,
        )
        if res is None:
            msg = "ℹ️ Bu dosya zaten kuyruğa alınmış."
            return {"ok": True, "text": msg, "message": msg}
        return res

    if action == "type":
        if ":" not in raw_item:
            return {"ok": False, "text": "⚠️ Geçersiz tür seçimi.", "message": "Invalid type callback"}
        doc_type, token = raw_item.split(":", 1)
        res = finalize_telegram_inbox_file(
            workspace_root=workspace_root,
            dashboard_url=dashboard_url,
            token=token,
            doc_type=doc_type,
            timeout=timeout,
        )
        if res is None:
            msg = "ℹ️ Bu dosya zaten kuyruğa alınmış."
            return {"ok": True, "text": msg, "message": msg}
        return res

    if action == "urgent":
        token = raw_item.strip()
        res = finalize_telegram_inbox_file(
            workspace_root=workspace_root,
            dashboard_url=dashboard_url,
            token=token,
            urgent=True,
            timeout=timeout,
        )
        if res is None:
            msg = "ℹ️ Bu dosya zaten kuyruğa alınmış."
            return {"ok": True, "text": msg, "message": msg}
        return res

    if action == "cancel":
        token = raw_item.strip()
        ok_c, fname = cancel_telegram_inbox_file(workspace_root, token)
        msg = f"❌ Dosya iptal edildi ve silindi: {fname} (kuyruğa alınmayacak)." if ok_c else "ℹ️ Bu dosya zaten işlenmiş veya iptal edilmiş."
        return {"ok": True, "kind": "inbox", "action": action, "text": msg, "message": msg}

    if action == "agent":
        token = raw_item.strip()
        claimed = claim_inbox_file_for_agent(workspace_root, token)
        if not claimed:
            msg = "ℹ️ Bu dosya zaten işlenmiş veya iptal edilmiş."
            return {"ok": True, "kind": "inbox", "action": action, "text": msg, "message": msg}
        courses = _fetch_courses(dashboard_url, timeout=4) or _profile_courses()
        c_guess = claimed.get("selectedCourse") or _detect_course_in_text(claimed["fileName"], courses) or ""
        # The user's own chat memory, so the next /ajan sees this file and course (TG-031).
        _update_chat_memory(
            chat_key or "default",
            course=c_guess,
            files=[claimed["relPath"]],
            inbox_token="",
            inbox_file_name="",
        )
        c_note = f" ({c_guess})" if c_guess else " (ders henüz belirlenmedi — /ajan komutunda belirtebilir veya seçebilirsiniz)"
        msg = (
            f"🤖 Dosya kuyruğa alınmadan ajan incelemesine ayrıldı: {claimed['fileName']}{c_note}.\n"
            "Şimdi `/ajan <ne yapmak istediğinizi>` yazın — bu dosya otomatik olarak göreve eklenecektir."
        )
        return {"ok": True, "kind": "inbox", "action": action, "text": msg, "message": msg}

    return {"ok": False, "text": f"⚠️ Desteklenmeyen inbox işlemi: {action}", "message": action}


def find_workspace_files_for_send(
    workspace_root: Union[str, Path],
    query: str,
    course: str = "",
    limit: int = 5,
) -> List[Dict[str, Any]]:
    root_res = Path(workspace_root).resolve()
    if not root_res.is_dir():
        return []

    wanted_exts: set[str] = set()
    for rx, exts in _EXT_HINT_PATTERNS:
        if rx.search(query):
            wanted_exts.update(exts)

    wants_solution = bool(re.search(r"(?i)([çc][oö]z[uü]m|teslim|final|rapor|sonu[çc]|paket)", query))
    wants_raw = bool(re.search(r"(?i)(soru|f[oö]y|ham|orijinal|slayt|ders\s+not)", query))

    # Extract meaningful tokens (including compound ones like hw5, p3.1, 414, 415)
    stop_extra = _STOPWORDS_TR | {
        "bana", "gonder", "gönder", "yolla", "paylas", "paylaş", "indir", "at", "ver",
        "dosya", "dosyasini", "dosyasını", "pdfini", "pdfi", "pdf", "exceli", "excelini",
        "excel", "cozum", "çözüm", "cozumunu", "çözümünü", "lutfen", "lütfen", "hemen",
        "misin", "mısın", "atar", "verir", "getir",
    }
    raw_tokens = re.findall(r"[A-Za-z0-9çğıöşüÇĞİÖŞÜ._\-]{2,}", query)
    # Also combine adjacent letter+number tokens like "hw 5" -> "hw5", "p 3.1" -> "p3.1"
    combined = re.findall(r"(?i)\b(hw|p|mt|q|ch|lab)\s*([0-9]+(?:\.[0-9]+)?)\b", query)
    norm_tokens: List[str] = []
    for a, b in combined:
        k = _normalize_match_key(f"{a}{b}")
        if k and k not in norm_tokens:
            norm_tokens.append(k)
    for tok in raw_tokens:
        tl = tok.lower()
        if tl in stop_extra:
            continue
        nk = _normalize_match_key(tok)
        if len(nk) >= 2 and nk not in norm_tokens:
            norm_tokens.append(nk)

    search_roots = [root_res / course] if (course and (root_res / course).is_dir()) else [root_res]
    scored: List[Tuple[int, float, Dict[str, Any]]] = []
    max_bytes = 50 * 1024 * 1024

    for sr in search_roots:
        for p in sr.rglob("*"):
            if not p.is_file():
                continue
            if any(part.startswith(".") or part in ("node_modules", "__pycache__", "eski dersler") for part in p.parts):
                continue
            # Old versions ("<ad> (<tarih> <sebep> oncesi).ext") are backups, never the file to send (TG-029).
            if "_Eski_Versiyonlar" in p.parts or re.search(r"(?i)\boncesi\)\.\w+$", p.name):
                continue
            ext = p.suffix.lower()
            if ext not in _SENDABLE_EXTS:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size <= 0 or st.st_size > max_bytes:
                continue

            try:
                rel = str(p.resolve().relative_to(root_res)).replace("\\", "/")
            except Exception:
                rel = p.name
            norm_name = _normalize_match_key(p.stem)
            norm_rel = _normalize_match_key(rel)

            score = 0
            matched_tokens = 0
            for tk in norm_tokens:
                if tk in norm_name:
                    score += 8
                    matched_tokens += 1
                elif tk in norm_rel:
                    score += 4
                    matched_tokens += 1

            if norm_tokens and matched_tokens == 0:
                continue

            if wanted_exts:
                if ext in wanted_exts:
                    score += 12
                else:
                    score -= 6

            rel_low = rel.lower()
            if "01_odtuclass_teslim" in rel_low or "pdf/odev_ve_projeler" in rel_low or "pdf/konu_anlatimlari" in rel_low or "sinav_paketleri" in rel_low:
                score += 6
            if wants_solution and ("00_ham_materyaller" in rel_low or "resmi_sablon" in rel_low):
                score -= 7
            if wants_raw and "00_ham_materyaller" in rel_low:
                score += 4
            if "calisma" in norm_name or "tmp" in norm_name or "backup" in norm_name:
                score -= 5

            if score <= 0:
                continue
            scored.append(
                (
                    score,
                    st.st_mtime,
                    {
                        "name": p.name,
                        "relPath": rel,
                        "absPath": str(p.resolve()),
                        "sizeBytes": st.st_size,
                        "ext": ext,
                        "score": score,
                    },
                )
            )

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item for _, _, item in scored[:limit]]


def _handle_file_send_request(
    text: str,
    *,
    courses: Sequence[str],
    workspace_root: Optional[Union[str, Path]],
    chat_key: Any = None,
    wake_prefix: str = "",
) -> Dict[str, Any]:
    if not workspace_root or not Path(workspace_root).is_dir():
        return {
            "ok": False,
            "mode": "file_send",
            "intent": "file_send",
            "text": f"{wake_prefix}⚠️ Çalışma alanı bulunamadı.",
            "message": "Workspace not found.",
        }
    mem = _get_chat_memory(chat_key)
    detected_course = _detect_course_in_text(text, courses) or str(mem.get("last_course") or "")
    matches = find_workspace_files_for_send(workspace_root, text, course=detected_course, limit=5)
    if not matches and detected_course:
        matches = find_workspace_files_for_send(workspace_root, text, course="", limit=5)

    if not matches:
        return {
            "ok": False,
            "mode": "file_send",
            "intent": "file_send",
            "tokens_used": 0,
            "text": f"{wake_prefix}🔍 '{text.strip()[:80]}' ile eşleşen gönderilebilir dosya bulunamadı.",
            "message": "Dosya bulunamadı.",
        }

    # Direct send if unique or clearly best match
    top = matches[0]
    if len(matches) == 1 or (top["score"] >= matches[1]["score"] + 4):
        size_kb = top["sizeBytes"] / 1024.0
        size_txt = f"{size_kb/1024.0:.2f} MB" if size_kb >= 1024.0 else f"{size_kb:.1f} KB"
        if detected_course:
            _update_chat_memory(chat_key, course=detected_course, files=[top["relPath"]], user_text=text.strip())
        return {
            "ok": True,
            "mode": "file_send",
            "intent": "file_send",
            "tokens_used": 0,
            "course": detected_course or None,
            "send_document_path": top["absPath"],
            "text": f"{wake_prefix}📎 Gönderiliyor: {top['name']} ({size_txt})\n📂 {top['relPath']}",
            "message": f"Gönderiliyor: {top['name']}",
        }

    # Multiple close matches -> let user pick via inline buttons
    buttons: List[List[Dict[str, str]]] = []
    lines = [f"{wake_prefix}📂 Birden fazla eşleşen dosya bulundu. Göndermemi istediğinizi seçin:"]
    with _PENDING_FILE_SEND_LOCK:
        if len(_PENDING_FILE_SEND_MAP) > 60:
            for old_k in list(_PENDING_FILE_SEND_MAP.keys())[:30]:
                _PENDING_FILE_SEND_MAP.pop(old_k, None)
        for idx, m in enumerate(matches, start=1):
            tok = uuid.uuid4().hex[:8]
            _PENDING_FILE_SEND_MAP[tok] = m["absPath"]
            size_kb = m["sizeBytes"] / 1024.0
            size_txt = f"{size_kb/1024.0:.1f} MB" if size_kb >= 1024.0 else f"{size_kb:.0f} KB"
            lines.append(f"{idx}. {m['relPath']} ({size_txt})")
            buttons.append([{"text": f"📎 {idx}. {m['name'][:42]}", "callback_data": f"fs:dl:{tok}"}])

    return {
        "ok": True,
        "mode": "file_send",
        "intent": "file_send",
        "tokens_used": 0,
        "course": detected_course or None,
        "buttons": buttons,
        "text": "\n".join(lines),
        "message": "Dosya seçimi bekleniyor.",
    }
