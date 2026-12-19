"""/model selection persisted in telegram-chat-model.json (schema: model, label, updatedAt)."""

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

from tgbot.domain.models import (  # noqa: F401
    _CHAT_MODEL_LABEL_BY_ID,
)
from tgbot.domain.models import normalize_model_id
from tgbot.services.config import (  # noqa: F401
    _read_json_safe,
    _write_json_atomic,
)

logger = logging.getLogger("ake.telegram.router")

def _get_selected_chat_model(state_dir: Optional[Union[str, Path]], fallback_default: str = "gemini-helium-medium") -> str:
    if state_dir is not None:
        cfg_file = Path(str(state_dir)).resolve() / "telegram-chat-model.json"
        data = _read_json_safe(cfg_file, {})
        if isinstance(data, dict):
            m = normalize_model_id(str(data.get("model") or ""))
            if m:
                return m
    return fallback_default


def _set_selected_chat_model(state_dir: Optional[Union[str, Path]], model_id: str) -> None:
    if state_dir is not None:
        cfg_file = Path(str(state_dir)).resolve() / "telegram-chat-model.json"
        _write_json_atomic(
            cfg_file,
            {
                "model": model_id,
                "label": _CHAT_MODEL_LABEL_BY_ID.get(model_id, model_id),
                "updatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            },
        )
