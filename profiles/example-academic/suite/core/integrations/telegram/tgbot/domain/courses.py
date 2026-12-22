"""Course detection in free text (earliest course code wins; no default course, TG-013)."""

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

logger = logging.getLogger("ake.telegram.router")

_SAFE_COURSE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _detect_course_in_text(text: str, courses: Sequence[str], *, allow_bare_digits: bool = True) -> str:
    if not text:
        return ""
    low = text.lower()
    # 1) Explicit course code matches (e.g. "XX_101", "XX 101", "XX101") — pick earliest occurrence in text
    explicit_matches: List[Tuple[int, str]] = []
    for c in courses:
        cl = c.lower()
        for variant in (cl, cl.replace("_", " "), cl.replace("_", "-")):
            pos = low.find(variant)
            if pos != -1:
                explicit_matches.append((pos, c))
        # Match compact form like "xx101" with word boundary
        compact = cl.replace("_", "")
        m_compact = re.search(rf"(?<![a-z0-9]){re.escape(compact)}(?![0-9])", low)
        if m_compact:
            explicit_matches.append((m_compact.start(), c))
    if explicit_matches:
        explicit_matches.sort(key=lambda x: x[0])
        return explicit_matches[0][1]

    # Generic department + 3-digit code (e.g. "ABC 101")
    m_code = re.search(r"\b(ME|ENG|EE|CS|MATH)[\s_\-]?(\d{3})\b", text, re.IGNORECASE)
    if m_code:
        return f"{m_code.group(1).upper()}_{m_code.group(2)}"

    # 2) Bare 3-digit course numbers (e.g. "101", "101f26phase1.pdf") — only when allowed and not a physical quantity!
    if allow_bare_digits:
        _unit_after_re = r"(?!\s*(?:k|°c|°f|pa|kpa|mpa|gpa|bar|n|kn|mn|m|mm|cm|km|kg|g|mg|s|ms|hz|khz|mhz|w|kw|mw|j|kj|mj|v|mv|a|ma|rpm|rad|deg|%)\b)"
        digit_matches: List[Tuple[int, str]] = []
        for c in courses:
            digits = re.sub(r"[^0-9]", "", c)
            if digits and len(digits) >= 3:
                m_dig = re.search(rf"(?<!\d){re.escape(digits)}(?!\d){_unit_after_re}", low)
                if m_dig:
                    digit_matches.append((m_dig.start(), c))
        if digit_matches:
            digit_matches.sort(key=lambda x: x[0])
            return digit_matches[0][1]

    return ""
