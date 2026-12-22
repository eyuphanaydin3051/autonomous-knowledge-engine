"""Pending button actions (dispatch cards, file-send picks, stale commands)."""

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

from tgbot.state.store import PersistentDict

logger = logging.getLogger("ake.telegram.router")

_STATE_LOCK = threading.Lock()


_PENDING_DISPATCH_LOCK = threading.Lock()


# Survives restarts (24 h): buttons on cards sent before a restart keep working.
_PENDING_DISPATCH_MAP: Dict[str, Dict[str, Any]] = PersistentDict("telegram-state/pending-dispatch.json", ttl_sec=24 * 3600, max_items=128)


_PENDING_FILE_SEND_LOCK = threading.Lock()


_PENDING_FILE_SEND_MAP: Dict[str, str] = PersistentDict("telegram-state/pending-file-send.json", ttl_sec=24 * 3600, max_items=256)


_STALE_ACTION_LOCK = threading.Lock()


_STALE_ACTION_MAP: Dict[str, Dict[str, Any]] = PersistentDict("telegram-state/stale-actions.json", ttl_sec=24 * 3600, max_items=128)
