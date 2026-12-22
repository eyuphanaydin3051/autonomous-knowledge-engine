"""Append-only chat log `telegram-messages.jsonl` (/temizle never deletes it).

Events: `received` (written on arrival, before any work: Telegram send time, queued flag),
`command` / `text` / `callback` / `media_qa` (request + response, written when the answer is
ready), `delivery` (what reached Telegram: bot message ids, or the outbox key when it did not),
`queued_notice`. Older rows only have the request/response events (TG-002 schema)."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

TRANSCRIPT_FILENAME = "telegram-messages.jsonl"
RESPONSE_META_KEYS = (
    "route",
    "intent",
    "action",
    "model",
    "course",
    "clear_chat",
    "staged",
    "inbox_token",
    "send_document_path",
    "error",
)

_LOCK = threading.Lock()
logger = logging.getLogger("ake.telegram.bot")


def compact_buttons(buttons: Optional[List[List[Dict[str, str]]]]) -> Optional[List[List[str]]]:
    if not buttons:
        return None
    out: List[List[str]] = []
    for row in buttons:
        labels = [str(b.get("text") or "").strip() for b in row if str(b.get("text") or "").strip()]
        if labels:
            out.append(labels)
    return out or None


def build_record(
    *,
    event: str,
    user_id: Optional[int],
    chat_id: Any,
    message_id: Optional[int],
    request: Dict[str, Any],
    res: Optional[Dict[str, Any]],
    elapsed_ms: Optional[int] = None,
    now: Optional[datetime] = None,
    delivery: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    resp_payload: Optional[Dict[str, Any]] = None
    if isinstance(res, dict):
        meta = {k: res[k] for k in RESPONSE_META_KEYS if k in res and res[k] is not None}
        resp_payload = {"ok": res.get("ok"), "text": str(res.get("text") or res.get("message") or "")}
        labels = compact_buttons(res.get("buttons"))
        if labels:
            resp_payload["buttons"] = labels
        if meta:
            resp_payload["meta"] = meta
    record = {
        "ts": (now or datetime.now()).astimezone().isoformat(timespec="seconds"),
        "event": event,
        "user_id": user_id,
        "chat_id": chat_id,
        "message_id": message_id,
        "elapsed_ms": elapsed_ms,
        "request": request,
        "response": resp_payload,
    }
    if delivery is not None:
        record["delivery"] = delivery
    return record


def append(state_dir: Any, **kwargs: Any) -> None:
    """Persist one request/response pair; never raises."""
    try:
        sd = Path(str(state_dir)).resolve()
        sd.mkdir(parents=True, exist_ok=True)
        line = json.dumps(build_record(**kwargs), ensure_ascii=False) + "\n"
        with _LOCK:
            with (sd / TRANSCRIPT_FILENAME).open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception as exc:
        logger.warning("Failed to append Telegram transcript: %s", exc)
