"""Write-approval cards: approval buttons, course guessing from content, agent dispatch card."""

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
    _PENDING_DISPATCH_LOCK,
    _PENDING_DISPATCH_MAP,
)
from tgbot.state.memory import (  # noqa: F401
    _get_chat_memory,
    _update_chat_memory,
)
from tgbot.services.panel_client import (  # noqa: F401
    _http_json,
    _normalize_dashboard_url,
)
from tgbot.services.config import (  # noqa: F401
    _profile_course_skill,
)
from tgbot.domain.intents import (  # noqa: F401
    _STOPWORDS_TR,
    _extract_search_keywords,
)
from tgbot.domain.courses import (  # noqa: F401
    _detect_course_in_text,
)
from tgbot.domain.callbacks import (  # noqa: F401
    _KIND_ALIASES,
    _decode_callback_data,
    _encode_callback_data,
)
from tgbot.services.files import (  # noqa: F401
    claim_inbox_file_for_agent,
)

logger = logging.getLogger("ake.telegram.router")

def build_approval_buttons(kind: str, item_id: str) -> List[List[Dict[str, str]]]:
    """Build inline approval button rows (`text` + <=64B `callback_data`) by kind."""
    norm_kind = _KIND_ALIASES.get(str(kind or "").strip().lower(), "")
    clean_id = str(item_id or "").strip()
    if not clean_id:
        raise ValueError("item_id must be non-empty.")

    if norm_kind == "review":
        rows = build_approval_buttons("staging", clean_id)
        for row in rows:
            for btn in row:
                btn["callback_data"] = _encode_callback_data("review", _decode_callback_data(btn["callback_data"])[1], clean_id)
        rows.insert(1, [{
            "text": "🏷️ Türü Seç",
            "callback_data": _encode_callback_data("review", "change_type", clean_id),
        }])
        return rows

    if norm_kind in ("staging", "review", "quarantine"):
        return [
            [
                {
                    "text": "✅ Onayla ve Taşı",
                    "callback_data": _encode_callback_data(norm_kind, "approve", clean_id),
                },
                {
                    "text": "📂 Dersi Değiştir",
                    "callback_data": _encode_callback_data(norm_kind, "change_course", clean_id),
                },
            ],
            [
                {
                    "text": "🔄 Tekrar Dene",
                    "callback_data": _encode_callback_data(norm_kind, "retry", clean_id),
                },
                {
                    "text": "❌ Reddet",
                    "callback_data": _encode_callback_data(norm_kind, "reject", clean_id),
                },
            ],
        ]

    if norm_kind == "tikz":
        return [
            [
                {
                    "text": "✅ Drive'a Uygula",
                    "callback_data": _encode_callback_data("tikz", "approve", clean_id),
                },
                {
                    "text": "↩️ Geri Al",
                    "callback_data": _encode_callback_data("tikz", "revert", clean_id),
                },
            ]
        ]

    if norm_kind == "excel":
        return [
            [
                {
                    "text": "✅ Dosyayı Güncelle",
                    "callback_data": _encode_callback_data("excel", "approve", clean_id),
                },
                {
                    "text": "❌ İptal",
                    "callback_data": _encode_callback_data("excel", "reject", clean_id),
                },
            ]
        ]

    raise ValueError(f"Unsupported approval button kind: {kind!r}")


def _lookup_review_course(base_url: str, item_id: str, timeout: int) -> str:
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/review", timeout=timeout)
    if not ok or not isinstance(data, dict):
        return ""
    for entry in data.get("items", []):
        if not isinstance(entry, dict):
            continue
        fname = str(entry.get("fileName") or "").strip()
        if fname == item_id:
            return str(entry.get("predictedCourse") or "").strip()
    return ""


def _local_search_workspace_files(
    workspace_root: Path,
    query: str,
    course: str = "",
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Fallback local keyword search across `.md` and `.tex` files when FTS5 API is unavailable or empty."""
    keywords = [k.lower() for k in _extract_search_keywords(query)]
    if not keywords:
        return []
    root_res = Path(workspace_root).resolve()
    search_roots = [root_res / course] if (course and (root_res / course).is_dir()) else [root_res]
    scored: List[Tuple[int, Dict[str, Any]]] = []

    for sr in search_roots:
        for p in sr.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in (".md", ".tex"):
                continue
            if any(part.startswith(".") for part in p.parts):
                continue
            try:
                if p.stat().st_size > 1_500_000:
                    continue
                content = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            low_content = content.lower()
            low_name = p.name.lower()
            score = 0
            first_pos = -1
            for kw in keywords:
                if kw in low_name:
                    score += 4
                pos = low_content.find(kw)
                if pos != -1:
                    score += 2
                    if first_pos == -1 or pos < first_pos:
                        first_pos = pos
            if score <= 0:
                continue
            start = max(0, first_pos - 220) if first_pos >= 0 else 0
            end = min(len(content), start + 900)
            excerpt = content[start:end].strip()
            try:
                rel = str(p.resolve().relative_to(root_res)).replace("\\", "/")
            except Exception:
                rel = p.name
            inferred_course = rel.split("/", 1)[0] if "/" in rel else course
            scored.append(
                (
                    score,
                    {
                        "course": inferred_course,
                        "fileName": p.name,
                        "relPath": rel,
                        "absPath": str(p.resolve()),
                        "snippet": excerpt,
                        "score": score,
                    },
                )
            )

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:limit]]


def _search_content_context(
    query: str,
    *,
    course: str,
    dashboard_url: Optional[str],
    workspace_root: Optional[Union[str, Path]],
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Query FTS5 `/api/search` first, then augment with local `.md`/`.tex` file search."""
    base_url = _normalize_dashboard_url(dashboard_url)
    keywords = _extract_search_keywords(query)
    fts_query = " ".join(keywords[:5]) if keywords else query.strip()

    results: List[Dict[str, Any]] = []
    seen_paths: set = set()

    if fts_query:
        params: Dict[str, Any] = {"q": fts_query, "top": limit}
        if course:
            params["course"] = course
        ok, _code, data, _err = _http_json(
            "GET",
            f"{base_url}/api/search?{urllib.parse.urlencode(params)}",
            timeout=6,
        )
        if ok and isinstance(data, dict):
            raw_hits = data.get("results") or data.get("hits") or data.get("items") or []
            for h in raw_hits:
                if not isinstance(h, dict):
                    continue
                rp = str(h.get("relPath") or h.get("path") or h.get("fileName") or "").strip()
                if rp and rp.lower() not in seen_paths:
                    seen_paths.add(rp.lower())
                    results.append(h)

    if len(results) < 3 and workspace_root is not None:
        local_hits = _local_search_workspace_files(
            Path(workspace_root), query, course=course, limit=limit
        )
        for lh in local_hits:
            rp = str(lh.get("relPath") or "").lower()
            if rp not in seen_paths:
                seen_paths.add(rp)
                results.append(lh)
            if len(results) >= limit:
                break

    return results[:limit]


def _build_agent_dispatch_card(
    user_text: str,
    *,
    courses: Sequence[str],
    dashboard_url: Optional[str],
    workspace_root: Optional[Union[str, Path]],
    config: Optional[Dict[str, Any]] = None,
    chat_key: Any = None,
) -> Dict[str, Any]:
    """Build structured Path B agent task card + model selection buttons with chat memory."""
    mem = _get_chat_memory(chat_key)
    # If user just uploaded a file into Telegram inbox and immediately ran /ajan, claim it automatically!
    claimed_inbox: Optional[Dict[str, Any]] = None
    pending_inbox_tok = str(mem.get("last_inbox_token") or "").strip()
    if pending_inbox_tok:
        claimed_inbox = claim_inbox_file_for_agent(workspace_root, pending_inbox_tok)
        if claimed_inbox:
            _update_chat_memory(chat_key, inbox_token="", inbox_file_name="")
    if claimed_inbox is None:
        # File set aside earlier with "🤖 Ajan" (ib:ag): it sits in telegram_agent_files (TG-031).
        for lf in mem.get("last_files") or []:
            lf_s = str(lf or "").strip()
            if "telegram_agent_files" in lf_s.replace("\\", "/"):
                claimed_inbox = {
                    "relPath": lf_s,
                    "fileName": Path(lf_s).name,
                    "selectedCourse": str(mem.get("last_course") or "").strip(),
                }
                break

    explicit_course = _detect_course_in_text(user_text, courses)
    if not explicit_course and claimed_inbox:
        explicit_course = claimed_inbox.get("selectedCourse") or _detect_course_in_text(claimed_inbox["fileName"], courses)
    last_course = str(mem.get("last_course") or "").strip()
    last_reply_ctx = str(mem.get("last_reply") or "").strip()
    reply_marked_ambiguous = bool(re.search(r"\[DERS:\s*BEL[İI]RS[İI]Z\]", last_reply_ctx, re.IGNORECASE))
    if not explicit_course and last_reply_ctx and not reply_marked_ambiguous:
        explicit_course = _detect_course_in_text(last_reply_ctx, courses, allow_bare_digits=False)
    low = user_text.lower()
    refers_to_chat = bool(
        re.search(r"(?i)(bu\s+sohbet|az\s+[oö]nce|[çc][oö]zd[uü][gğ][uü]n|yukar[ıi]da|[çc][oö]z[uü]m[uü]|bu\s+soru)", user_text)
    )

    def _pick_course_from_hits(hit_list: Sequence[Dict[str, Any]]) -> str:
        votes: Dict[str, int] = {}
        first_seen: Dict[str, int] = {}
        for idx, h in enumerate(hit_list):
            hc = str(h.get("course") or "").strip()
            if not hc:
                rp = str(h.get("relPath") or h.get("path") or "").replace("\\", "/")
                first_part = rp.split("/", 1)[0] if "/" in rp else ""
                if first_part in courses:
                    hc = first_part
            if hc and hc in courses:
                votes[hc] = votes.get(hc, 0) + 1
                first_seen.setdefault(hc, idx)
        if not votes:
            return ""
        return max(votes.keys(), key=lambda c_key: (votes[c_key], -first_seen[c_key]))

    _generic_dispatch_words = _STOPWORDS_TR | {
        "soru", "soruyu", "sorular", "soruları", "çöz", "coz", "çözüp", "cozup",
        "çözüm", "cozum", "çözümü", "cozumu", "çözdüğün", "cozdugun",
        "pdf", "latex", "tex", "olarak", "gönder", "gonder", "at", "yolla",
        "bana", "sohbet", "sohbetteki", "kullan", "hazırla", "hazirla",
        "oluştur", "olustur", "üret", "uret", "derle", "düzenle", "duzenle",
        "dosya", "dosyayı", "dosyayi", "ödev", "odev", "ödevi", "odevi",
    }

    # Smart course & target file resolution (NO silent default fallback to courses[0]!):
    # 1) Explicit course mentioned in user_text, inbox file, or previous assistant reply
    # 2) FTS5/local search using technical content of last_reply_ctx (when reply isn't marked ambiguous)
    # 3) Global FTS5 search using non-generic keywords of user_text
    # 4) Previous chat turn's active course ONLY when user explicitly refers to previous chat and reply wasn't ambiguous
    # 5) If still unknown -> course = "" (ask user to choose via inline buttons!)
    if explicit_course:
        course = explicit_course
        hits = _search_content_context(
            user_text, course=course, dashboard_url=dashboard_url, workspace_root=workspace_root, limit=3
        )
    else:
        hits = []
        inferred_from_hits = ""
        if last_reply_ctx and not reply_marked_ambiguous:
            reply_hits = _search_content_context(
                last_reply_ctx[:900], course="", dashboard_url=dashboard_url, workspace_root=workspace_root, limit=5
            )
            inferred_from_hits = _pick_course_from_hits(reply_hits)
            if reply_hits:
                hits = reply_hits

        non_generic_user_kw = [
            tok for tok in _extract_search_keywords(user_text)
            if tok.lower() not in _generic_dispatch_words
        ]
        if not inferred_from_hits and non_generic_user_kw:
            user_hits = _search_content_context(
                " ".join(non_generic_user_kw), course="", dashboard_url=dashboard_url, workspace_root=workspace_root, limit=4
            )
            inferred_from_hits = _pick_course_from_hits(user_hits)
            if not hits and user_hits:
                hits = user_hits

        if inferred_from_hits:
            course = inferred_from_hits
        elif last_course and refers_to_chat and not reply_marked_ambiguous:
            course = last_course
            scoped_hits = _search_content_context(
                user_text, course=last_course, dashboard_url=dashboard_url, workspace_root=workspace_root, limit=3
            )
            if scoped_hits:
                hits = scoped_hits
        else:
            course = ""

    # Infer skill. The follow-up card appends "(bu sohbetteki çözümü kullan)"; its "çöz" must not
    # turn every approved task into homework, so keyword checks run on the text without it.
    low = low.replace("(bu sohbetteki çözümü kullan)", "").strip()
    has_pdf_kw = any(k in low for k in ("latex", "pdflatex", "pdf olarak", "pdf oluştur", "pdf olustur", "pdf üret", "pdf uret", "pdf at", "pdf gönder", "pdf gonder", "pdf iste"))
    has_hw_kw = any(k in low for k in ("ödev", "odev", "soru", "hw", "homework", "problem", "çöz", "coz"))
    project_file_rel = ""
    if course and workspace_root is not None:
        _pf = Path(workspace_root) / course / "04_Proje" / "proje_kisitlari.json"
        _proj_ctx = f"{low}\n{str(last_reply_ctx or '').lower()}"
        if _pf.is_file() and re.search(r"\bfaz\s*\d|04_proje|proje_kisitlari|\bproje", _proj_ctx):
            project_file_rel = f"{course}/04_Proje/proje_kisitlari.json"
    if project_file_rel:
        # Project phase work: route as a project job so the dashboard applies the progress
        # watchdog, hard cap and kaldigi_yer checkpoint instead of the 900 s homework limit.
        skill = f"{course.lower()}-proje"
    elif has_pdf_kw and has_hw_kw:
        skill = "soru-cozucu + latex-asistan-v2"
    elif has_pdf_kw:
        skill = "latex-asistan-v2"
    elif any(k in low for k in ("paket", "mt1", "mt2", "syllabus", "kapsam", "sınav", "sinav")):
        skill = "sinav-paketi"
    elif _profile_course_skill(course, low):
        skill = _profile_course_skill(course, low)
    elif has_hw_kw:
        skill = "soru-cozucu"
    elif any(k in low for k in ("sunum", "slayt", "pptx")):
        skill = "pptx-sunum-asistani"
    else:
        skill = "konu-anlatimi"

    # Resolve model from config
    cfg_models = config.get("models") if isinstance(config, dict) and isinstance(config.get("models"), dict) else {}
    model = str(cfg_models.get("audit_primary") or "gemini-4-neon-medium").strip()
    if any(k in low for k in ("derin", "detaylı", "karşılaştır", "syllabus", "kontrol")):
        model = "gemini-4-neon-high"

    last_media_ctx = [p for p in (mem.get("last_media_files") or []) if p and Path(str(p)).is_file()]

    target_files: List[str] = []
    if project_file_rel:
        target_files.append(project_file_rel)
    if claimed_inbox and claimed_inbox.get("relPath"):
        target_files.append(claimed_inbox["relPath"])
    if refers_to_chat and last_media_ctx:
        for mp in last_media_ctx:
            if mp not in target_files:
                target_files.append(mp)
    if not (refers_to_chat and last_reply_ctx):
        for h in hits:
            rp = str(h.get("relPath") or h.get("path") or "").strip()
            if project_file_rel and "/04_proje/" not in rp.replace("\\", "/").lower():
                continue
            if rp and rp not in target_files:
                target_files.append(rp)
    if not target_files and mem.get("last_files") and (not explicit_course or explicit_course == last_course):
        target_files = list(mem["last_files"])[:3]

    # Attach previous conversation context (including last assistant reply so agent never loses the solved content!)
    prompt_to_send = user_text.strip()
    prev_turns = [t for t in (mem.get("recent_turns") or []) if t and t != prompt_to_send]
    ctx_parts: List[str] = []
    if prev_turns and (not explicit_course or explicit_course == last_course or refers_to_chat):
        ctx_parts.append("Önceki kullanıcı mesajları:\n" + "\n".join(f"- {t}" for t in prev_turns[-2:]))
    if last_reply_ctx and (refers_to_chat or not explicit_course or explicit_course == last_course):
        ctx_parts.append("Önceki sohbette üretilen yanıt/çözüm (bunu esas al):\n" + last_reply_ctx[:5000])
    if ctx_parts:
        prompt_to_send = f"{prompt_to_send}\n\n" + "\n\n".join(ctx_parts)

    _update_chat_memory(chat_key, course=course, files=target_files, user_text=user_text.strip())

    token = uuid.uuid4().hex[:10]
    spec = {
        "course": course,
        "skill": skill,
        "model": model,
        "targetFiles": target_files,
        "prompt": prompt_to_send,
        "userText": user_text.replace("(bu sohbetteki çözümü kullan)", "").strip(),
        "notifyTelegram": True,
        "source": "telegram",
    }
    with _PENDING_DISPATCH_LOCK:
        if len(_PENDING_DISPATCH_MAP) >= 128:
            oldest = next(iter(_PENDING_DISPATCH_MAP))
            _PENDING_DISPATCH_MAP.pop(oldest, None)
        _PENDING_DISPATCH_MAP[token] = spec

    inbox_note = (
        f"\n📎 Az önce attığınız `{claimed_inbox['fileName']}` dosyası otomatik olarak göreve eklendi ve kuyruğa alınması iptal edildi."
        if claimed_inbox
        else ""
    )
    files_desc = ", ".join(Path(f).name for f in target_files) if target_files else "(Ders klasörü geneli)"

    if not course:
        c_rows: List[List[Dict[str, str]]] = []
        row_buf: List[Dict[str, str]] = []
        for c_name in list(courses)[:9]:
            row_buf.append({"text": f"📂 {c_name}", "callback_data": f"dp:sc:{c_name}:{token}"})
            if len(row_buf) == 3:
                c_rows.append(row_buf)
                row_buf = []
        if row_buf:
            c_rows.append(row_buf)
        c_rows.append([
            {"text": "🛠️ Sistem (ders yok)", "callback_data": f"dp:sys:{token}"},
            {"text": "❌ İptal", "callback_data": f"dp:cn:{token}"},
        ])
        ask_text = (
            "❓ Ajan Görev Devri — Hedef Ders Belirlenemedi:\n"
            f"• Beceri: {skill}\n"
            f"• Görev: {user_text.strip()[:280]}"
            f"{inbox_note}\n\n"
            "Varsayılan ders ataması kapalıdır. Yanlış derse dosya yazmamak için önce aşağıdan doğru dersi seçin (ardından model seçimi açılacak). Görev otomasyon sistemiyle ilgiliyse '🛠️ Sistem (ders yok)' seçin:"
        )
        return {
            "ok": True,
            "mode": "agent_dispatch_course_prompt",
            "intent": "agent_dispatch",
            "requires_approval": True,
            "needs_course": True,
            "dispatch_token": token,
            "spec": spec,
            "buttons": c_rows,
            "text": ask_text,
            "message": ask_text,
        }

    card_text = (
        "🤖 Ajan Görev Devri — Model Seçin:\n"
        f"• Ders: {course}\n"
        f"• Hedef Dosya(lar): {files_desc}\n"
        f"• Beceri: {skill}\n"
        f"• Görev: {user_text.strip()[:280]}"
        f"{inbox_note}\n\n"
        "Hangi modelle başlatılsın? (Claude Opus: projeler / Helium: hızlı / Neon: derin analiz)"
    )
    buttons = [
        [
            {"text": "🟣 Claude Opus (Proje)", "callback_data": f"dp:rm:co:{token}"},
            {"text": "⚡ Helium (Hızlı)", "callback_data": f"dp:rm:h:{token}"},
        ],
        [
            {"text": "🧠 Neon (Derin)", "callback_data": f"dp:rm:n:{token}"},
            {"text": "🔥 Neon High", "callback_data": f"dp:rm:nh:{token}"},
        ],
        [
            {"text": f"📂 Ders: {course}", "callback_data": f"dp:crs:{token}"},
            {"text": "🛠️ Sistem (ders yok)", "callback_data": f"dp:sys:{token}"},
        ],
        [{"text": "❌ İptal", "callback_data": f"dp:cn:{token}"}],
    ]
    return {
        "ok": True,
        "mode": "agent_dispatch_proposal",
        "intent": "agent_dispatch",
        "requires_approval": True,
        "needs_course": False,
        "dispatch_token": token,
        "spec": spec,
        "buttons": buttons,
        "text": card_text,
        "message": card_text,
    }
