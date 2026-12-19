"""Pure intent classification for free text (no I/O). Order: cancel -> system task -> help -> write/produce -> content -> help."""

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

from tgbot.domain.courses import (  # noqa: F401
    _detect_course_in_text,
)

logger = logging.getLogger("ake.telegram.router")

_USAGE_QUERY_EXACT_RE = re.compile(
    r"^\s*(?:kota|kotam|limitim|limitlerim|usage|agy\s+usage)\s*\??\s*$",
    re.IGNORECASE,
)


_USAGE_QUERY_CONTEXT_RE = re.compile(
    r"(?:"
    r"(?:haftal[ıi]k|5\s*saat(?:lik)?|be[şs]\s*saat(?:lik)?|agy|model|hesap|token)\s+(?:limit|kota)"
    r"|(?:limit|kota)(?:[ıi]?m[ıi]?|lar[ıi]m[ıi]?|lerim[ıi]?)?\s+(?:ne\s*durumda|ne\s*kadar|ka[çc]|g[oö]ster|nedir|kald[ıi]|reset|yenilen)"
    r"|kalan\s+(?:limit|kota)"
    r"|\b(?:agy\s+usage|kota\s+durumu|kota\s+g[oö]ster|limit\s+durumu|limitleri\s+g[oö]ster)\b"
    r")",
    re.IGNORECASE,
)


def is_usage_query(text: str) -> bool:
    """Detect natural-language quota/usage questions without catching math/engineering 'limit' queries."""
    s = str(text or "").strip()
    if not s or len(s) > 90:
        return False
    return bool(_USAGE_QUERY_EXACT_RE.match(s) or _USAGE_QUERY_CONTEXT_RE.search(s))


_PATH_C_PATTERNS = re.compile(
    r"(?i)\b("
    r"komutlar[ıi]|komut\s+listesi|ne\s+yapabilirsin|neler\s+yapabilirsin|yard[ıi]m|"
    r"sistem\s+durumu|[sş]u\s*an\s+ne\s+[çc]al[ıi][sş][ıi]yor|kuyrukta\s+ne\s+var|"
    r"kota\s+durumu|son\s+oturum|kilit\s+durumu|bot\s+komut"
    r")\b"
)


_PATH_B_PATTERNS = re.compile(
    r"(?i)("
    r"ajanlara\s+devret|ajana\s+devret|ajan[ıi]\s+ba[sş]lat|bu\s+istemi\s+ajan|"
    r"kontrol\s+ettir|denetlet|incelet|kar[sş][ıi]la[sş]t[ıi]rt|d[uü]zelttir|d[uü]zelt|d[uü]zenle|"
    r"[oö]ne\s+al|kuyru[gğ]a\s+ekle|derle|sil\b|ta[sş][ıi]\b|rollback|geri\s+al|"
    r"\bekle(?:y(?:ip|ince|erek|in)|nsin|\b)|\b[çc][ıi]kart(?:[ıi]p|[ıi]nca|[ıi]n|\b)|"
    r"\bkald[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|\bde[gğ]i[sş]tir(?:ip|ince|in|\b)|"
    r"\bs[ıi]k[ıi][sş]t[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|revize\s+et|"
    r"g[uü]ncelle|yeniden\s+yaz|haz[ıi]rla|olu[sş]tur|[uü]ret|latex\s+ile|latex'?te|latexde|[çc]evir|d[oö]n[uü][sş]t[uü]r|"
    r"(?:pdf|word|excel|pptx|sunum|rapor|tex|latex|dosya)\s+(?:olarak|yap|halinde|[sş]eklinde|[çc][ıi]kar)|"
    r"[çc][oö]z[uü]p\s+[^\n]{0,40}?(?:pdf|latex|tex|dosya|rapor|excel|word)"
    r")"
)


_APPROVAL_BUTTON_CUE_RE = re.compile(
    r"(?i)(a[sş]a[gğ][ıi]daki\s+onay\s+buton|onay\s+butonundan\s+model\s+se[çc])"
)


_STOPWORDS_TR = frozenset(
    {
        "ve", "veya", "ile", "bir", "bu", "şu", "o", "mi", "mı", "mu", "mü",
        "ne", "nasıl", "neden", "var", "yok", "için", "göre", "de", "da", "ki",
        "paketinde", "dosyasında", "notlarımda", "hakkında", "yanlış", "doğru",
        "uygun", "nedir", "özetle", "kontrol", "et", "ettir", "misin", "mısın",
    }
)


_CANCEL_PATTERNS = re.compile(
    r"(?i)(^|\b)(iptal\s+et|i[sş]lemi\s+iptal|kuyruktan\s+[çc][ıi]kar|dosyas[ıi]n[ıi]\s+iptal|durdur|s[ıi]ra\s+almay[ıi]\s+iptal|s[ıi]radan\s+[çc][ıi]kar)(\b|$)"
)


_FILE_SEND_VERB_RE = re.compile(
    r"(?i)(g[oö]nder|yolla|payla[sş]|indir|\bat\b|atar\s*m[ıi]s[ıi]n|verir\s*misin|getir)"
)


_FILE_SEND_NOUN_RE = re.compile(
    r"(?i)(pdf|xlsm|xlsx|excel|pptx|sunum|docx|word|rapor|[çc][oö]z[uü]m|dosya|kod|script|hw\s*\d+|p\d+\.\d+|paket|[oö]dev|proje)"
)


_SENDABLE_EXTS = frozenset(
    {".pdf", ".xlsm", ".xlsx", ".pptx", ".docx", ".md", ".tex", ".m", ".py", ".zip", ".png", ".jpg", ".jpeg", ".csv", ".txt"}
)


_EXT_HINT_PATTERNS = (
    (re.compile(r"(?i)\bpdf"), {".pdf"}),
    (re.compile(r"(?i)(excel|xlsm|xlsx|tablo)"), {".xlsm", ".xlsx"}),
    (re.compile(r"(?i)(pptx|sunum|slayt)"), {".pptx"}),
    (re.compile(r"(?i)(docx|word)"), {".docx"}),
    (re.compile(r"(?i)(latex|\.tex\b|tex\b)"), {".tex"}),
    (re.compile(r"(?i)(matlab|\.m\b|m\s*dosya)"), {".m"}),
    (re.compile(r"(?i)(markdown|\.md\b)"), {".md"}),
)


def is_file_send_request(text: str) -> bool:
    clean = str(text or "").strip()
    if not clean:
        return False
    # Exclude explicit write/mutation/creation verbs that must go to write-approval dispatch
    if re.search(
        r"(?i)(derle|d[uü]zelt|d[uü]zenle|g[uü]ncelle|sil\b|olu[sş]tur|yaz\b|yaz[ıi]p|haz[ıi]rla|[çc]evir|d[oö]n[uü][sş]t[uü]r|[uü]ret|[çc][oö]z[uü]p|\bekle(?:y(?:ip|ince|erek|in)|nsin|\b)|\b[çc][ıi]kart(?:[ıi]p|[ıi]nca|[ıi]n|\b)|\bkald[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|\bde[gğ]i[sş]tir(?:ip|ince|in|\b)|\bs[ıi]k[ıi][sş]t[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|revize\s+et|\bd[ae]\s+olsun\b|pdf\s+(?:olarak|yap|[çc][ıi]kar|halinde|[sş]eklinde)|latex\s+ile|latex'?te|latexde|bu\s+sohbet|[çc][oö]zd[uü][gğ][uü]n)",
        clean,
    ):
        return False
    return bool(_FILE_SEND_VERB_RE.search(clean) and _FILE_SEND_NOUN_RE.search(clean))


def _normalize_match_key(s: str) -> str:
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    return re.sub(r"[^a-z0-9]", "", s.translate(tr_map).lower())


# System / automation scope (no course): the message is about the engine itself, not course content.
# "sistem" is excluded when it is the engineering term (system-dynamics courses: "sistem dinamiği", "sistem modeli" ...).
_SYSTEM_NOUN_RE = re.compile(
    r"(?i)("
    r"\bsistem(?!\s*(?:dinami|model|matris|denklem|yan[ıi]t|cevab|tepki|parametre|tanımlama|tanimlama|kimli|fonksiyon|transfer|blok|[çc]izge|grafi))|"
    r"otomasyon|izleyici|watcher|\bbot(?:u|un|a|ta|tan|lar|daki)?\b|telegram|zamanlay[ıi]c[ıi]|zamanlanm[ıi][sş]\s+g[oö]rev|"
    r"g[oö]rev\s+zamanlay|scheduler|\bpanel(?:i|e|de|den|in)?\b|dashboard|\blog(?:u|lar|da|lara)?\b|k[oö]k\s+neden|"
    r"\bbetik|\bscript|\bskill|beceri(?:si|ler|yi)?\b|model\s+zinciri|sa[gğ]l[ıi]k\s+bek[çc]isi|\bagy\b|claude\s+code|"
    r"son\s+\d+\s+g[oö]rev|g[oö]revler(?:i)?\s+ba[sş]ar[ıi]s[ıi]z|ba[sş]ar[ıi]s[ıi]z\s+mesaj"
    r")"
)


_SYSTEM_ACTION_RE = re.compile(
    r"(?i)("
    r"d[uü]zelt|[çc][oö]z\b|[çc][oö]z[uü]n|[çc][oö]zs|de[gğ]i[sş]tir|geli[sş]tir|iyile[sş]tir|onar|ekle\b|ekleyin|kald[ıi]r|"
    r"g[uü]ncelle|yeniden\s+ba[sş]lat|ayarla|belirle|incele\s+ve|analiz\s+et|"
    r"izin\s+veriyorum|yetki\s+veriyorum|sistem\s+y[oö]netimi"
    r")"
)


_TELEGRAM_DELIVERY_RE = re.compile(
    r"(?i)\btelegram'?d[ae]n\s+(?:\S+\s+){0,3}(?:at|g[oö]nder|yolla|ilet|payla[sş]|ver)\w*|"
    r"(?i)\btelegram'?[ae]\s+(?:\S+\s+){0,3}(?:at|g[oö]nder|yolla|ilet|payla[sş]|ver)\w*"
)


def is_system_scope_request(text: str) -> bool:
    """True when the user asks to fix/change/develop the automation system itself (bot, watcher,
    scheduler, panel, logs ...) rather than course content. Course numbers inside such a message
    (e.g. "310 projesini bitirip 414'e geçiyor") describe the subject, not the target course."""
    clean = str(text or "").strip()
    if not clean:
        return False
    # Delivery phrases like "telegramdan at pdfi" / "telegrama gönder" specify the delivery channel,
    # not a request to modify the Telegram bot itself.
    cleaned_for_scope = _TELEGRAM_DELIVERY_RE.sub(" ", clean)
    return bool(_SYSTEM_NOUN_RE.search(cleaned_for_scope) and _SYSTEM_ACTION_RE.search(cleaned_for_scope))


def _dev_session_kind(text: str) -> str:
    return "bakim" if re.search(
        r"(?i)(hata|ba[sş]ar[ıi]s[ıi]z|k[oö]k\s+neden|d[uü]zelt|onar|[çc][oö]k|[çc]al[ıi][sş]m[ıi]yor|tak[ıi]l)", str(text or "")
    ) else "gelistir"


def classify_intent(text: str, courses: Sequence[str] = ()) -> str:
    """Classify free-text message into `cancel_action`, Path A (`content_query`), Path B (`agent_dispatch`), or Path C (`system_status_help`)."""
    clean = str(text or "").strip()
    if not clean:
        return "system_status_help"
    if _CANCEL_PATTERNS.search(clean):
        return "cancel_action"
    # Automation-system work (bot / watcher / scheduler / panel) -> dev session, never a course job
    if is_system_scope_request(clean):
        return "system_task"
    # Explicit system / command help queries -> Path C
    if _PATH_C_PATTERNS.search(clean) and not _PATH_B_PATTERNS.search(clean):
        return "system_status_help"
    # Action / delegation / mutation requests -> Path B (requires inline approval)
    if _PATH_B_PATTERNS.search(clean):
        return "agent_dispatch"
    # Course/content/exam/homework/formula questions -> Path A (FTS5 + file read)
    detected_course = _detect_course_in_text(clean, courses)
    content_hints = re.search(
        r"(?i)(paket|[oö]rnek|syllabus|notlar|form[uü]l|teorem|[çc][oö]z[uü]m|[oö]dev|soru|b[oö]l[uü]m|konu|mt1|mt2|final|midterm|vize|lecture|lect|chapter|yerine\s+koyma|termodinamik|matris|lu\s+ayr)",
        clean,
    )
    if detected_course or content_hints:
        return "content_query"
    # Default to Path A if it looks like a technical question (>3 words), else Path C
    if len(clean.split()) >= 4 and "?" in clean:
        return "content_query"
    return "system_status_help"


def _extract_search_keywords(text: str) -> List[str]:
    tokens = re.findall(r"[A-Za-z0-9çğıöşüÇĞİÖŞÜ._\-]{2,}", text)
    out: List[str] = []
    for tok in tokens:
        tl = tok.lower()
        if tl in _STOPWORDS_TR:
            continue
        if tl not in [x.lower() for x in out]:
            out.append(tok)
    return out[:8]
