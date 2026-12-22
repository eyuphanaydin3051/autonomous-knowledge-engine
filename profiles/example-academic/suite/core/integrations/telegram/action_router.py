"""Compatibility facade of the Telegram bot (kept for older imports).

The code lives in `tgbot/` (domain, state, services, handlers, runtime). This module only
re-exports the old names: the panel (`audit_api.py`, `phase6_api.py`) imports
`action_router._run_light_model_chain`, `fetch_claude_usage_status`, `load_yaml_file`,
`enqueue_scoped_telegram_job` ..., and `bot.py` / tests call `handle_command`,
`handle_callback`, `handle_health_chat`. Add new code to the `tgbot` modules, not here.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

_TG_DIR = str(Path(__file__).resolve().parent)
if _TG_DIR not in sys.path:
    sys.path.insert(0, _TG_DIR)

import dev_sessions  # type: ignore  # noqa: E402,F401

logger = logging.getLogger("ake.telegram.router")

from tgbot.domain.callbacks import (  # noqa: E402,F401
    _KIND_ALIASES,
    _KIND_SHORT,
    _ACTION_SHORT,
    _ACTION_LONG,
    _CALLBACK_REF_LOCK,
    _CALLBACK_REF_MAP,
    _CALLBACK_REF_MAX,
    _encode_callback_data,
    _decode_callback_data,
)
from tgbot.domain.courses import (  # noqa: E402,F401
    _SAFE_COURSE_RE,
    _detect_course_in_text,
)
from tgbot.domain.intents import (  # noqa: E402,F401
    _PATH_C_PATTERNS,
    _PATH_B_PATTERNS,
    _APPROVAL_BUTTON_CUE_RE,
    _STOPWORDS_TR,
    _CANCEL_PATTERNS,
    _FILE_SEND_VERB_RE,
    _FILE_SEND_NOUN_RE,
    _SENDABLE_EXTS,
    _EXT_HINT_PATTERNS,
    is_file_send_request,
    _SYSTEM_NOUN_RE,
    _SYSTEM_ACTION_RE,
    _TELEGRAM_DELIVERY_RE,
    is_system_scope_request,
    _dev_session_kind,
    classify_intent,
    _USAGE_QUERY_EXACT_RE,
    _USAGE_QUERY_CONTEXT_RE,
    is_usage_query,
    _extract_search_keywords,
    _normalize_match_key,
)
from tgbot.domain.models import (  # noqa: E402,F401
    DEFAULT_LIGHT_PRIMARY,
    DEFAULT_LIGHT_FALLBACKS,
    CHAT_MODEL_PRESETS,
    _CHAT_MODEL_BY_KEY,
    _CHAT_MODEL_LABEL_BY_ID,
    _match_model_preset_query,
    _parse_model_spec,
    _DEV_FALLBACK_MODELS,
    _dev_model_chain,
    _model_label,
    _short_model_badge,
    _session_provider,
    _resume_hint,
    _engine_icon,
)
from tgbot.state.chat_model import (  # noqa: E402,F401
    _get_selected_chat_model,
    _set_selected_chat_model,
)
from tgbot.state.memory import (  # noqa: E402,F401
    _CHAT_MEMORY_LOCK,
    _CHAT_MEMORY,
    _clear_chat_memory,
    _get_chat_memory,
    _update_chat_memory,
)
from tgbot.state.pending import (  # noqa: E402,F401
    _STATE_LOCK,
    _PENDING_DISPATCH_LOCK,
    _PENDING_DISPATCH_MAP,
    _PENDING_FILE_SEND_LOCK,
    _PENDING_FILE_SEND_MAP,
    _STALE_ACTION_LOCK,
    _STALE_ACTION_MAP,
)
from tgbot.services.claude_gate import (  # noqa: E402,F401
    _BACKUP_LOCK,
    _backup_settings,
    _backup_settings_ws,
    _PROJECT_OPEN_PHASE_STATES,
    _pending_project_work,
    _active_exam_mode,
    _backup_limits,
    _backup_num,
    _claude_backup_gate,
    _claude_backup_book,
)
from tgbot.services.cli import (  # noqa: E402,F401
    _CONV_CMD_RE,
    _CONV_FIELD_RE,
    _resolve_agy_executable,
    _resolve_claude_executable,
    _parse_agy_json_output,
    _count_claude_jobs,
)
from tgbot.services.config import (  # noqa: E402,F401
    CORE_ROOT,
    MAX_TELEGRAM_FILE_BYTES,
    DEFAULT_STALE_MINUTES,
    DEFAULT_POLL_INTERVAL_SEC,
    DEFAULT_DASHBOARD_HOST,
    DEFAULT_DASHBOARD_PORT,
    EXEMPT_STALE_KINDS,
    _PLACEHOLDER_EXACT,
    _strip_quotes,
    _strip_inline_yaml_comment,
    _parse_simple_yaml,
    load_yaml_file,
    _read_text_safe,
    _read_json_safe,
    _write_json_atomic,
    _is_inside,
    is_missing_or_placeholder,
    resolve_config_path,
    _parse_dotenv_file,
    load_env_map,
    _coerce_bool,
    _coerce_positive_number,
    load_telegram_runtime_config,
    _parse_strict_int,
    is_authorized_user,
    _log_unauthorized,
    _normalize_dt_pair,
    is_stale_command,
    _PROFILE_CACHE,
    _workspace_profile,
    _profile_courses,
    _profile_course_skill,
)
from tgbot.services.dev import (  # noqa: E402,F401
    _dev_turn_chain,
    _DEV_SESSION_IMPLICIT_MAX_IDLE_SEC,
    _dev_session_is_fresh,
    _start_dev_session,
    _build_system_task_card,
    _clean_one_line,
    _format_short_dur,
    _parse_agent_target,
    _short_agent_btn_label,
    _render_sessions_text,
    _build_dev_sessions_list_response,
)
from tgbot.services.dispatch import (  # noqa: E402,F401
    build_approval_buttons,
    _lookup_review_course,
    _local_search_workspace_files,
    _search_content_context,
    _build_agent_dispatch_card,
)
from tgbot.services.files import (  # noqa: E402,F401
    validate_telegram_file_size,
    ingest_telegram_file,
    _INBOX_LOCK,
    _inbox_dir,
    _build_inbox_keyboard,
    cancel_telegram_inbox_file,
    claim_inbox_file_for_agent,
    stage_telegram_inbox_file,
    finalize_telegram_inbox_file,
    _handle_inbox_callback,
    find_workspace_files_for_send,
    _handle_file_send_request,
)
from tgbot.services.jobs import (  # noqa: E402,F401
    resolve_workspace_target,
    _override_key,
    _override_entry_key,
    enqueue_scoped_telegram_job,
    extract_conversation_id,
    _collect_health_snapshot,
    _lookup_session_metadata,
)
from tgbot.services.menus import (  # noqa: E402,F401
    _build_cancel_menu,
)
from tgbot.services.panel_client import (  # noqa: E402,F401
    _normalize_dashboard_url,
    _http_json,
    _STATUS_CACHE,
    _STATUS_CACHE_LOCK,
    _STATUS_CACHE_TTL,
    _get_status_cached,
    _fetch_courses,
    _read_local_lock,
    _read_local_quota,
    _read_local_staging_pending,
    _read_local_reviews,
    _read_local_quarantine,
)
from tgbot.services.runners import (  # noqa: E402,F401
    _kill_process_tree,
    _KILL_EXIT_CODES,
    _bot_child_model_pids,
    request_chain_cancel,
    _attempt_was_cancelled,
    _run_watched_process,
    _model_fallback_note,
    _with_model_fallback_note,
    _run_light_model_chain,
)
from tgbot.services.stale import (  # noqa: E402,F401
    _format_wake_prefix,
    _register_stale_action,
)
from tgbot.services.usage import (  # noqa: E402,F401
    _parse_usage_tsv_fallback,
    fetch_agy_usage,
    _format_turkish_duration,
    _format_reset_local,
    format_agy_usage,
    _CLAUDE_MONTHS,
    _parse_claude_reset_text,
    fetch_claude_usage_status,
    format_claude_usage_block,
    _agy_usage_durum_lines,
)
from tgbot.services.views import (  # noqa: E402,F401
    COMMAND_CATALOG_TEXT,
    _short_target,
    _claude_side_status,
    _format_durum,
    _format_son,
    _format_kuyruk,
    _format_onaylar,
    _handle_usage_command,
    _build_model_picker_response,
    build_read_only_health_prompt,
)
from tgbot.handlers.callbacks import (  # noqa: E402,F401
    handle_callback,
)
from tgbot.handlers.chat import (  # noqa: E402,F401
    handle_file_message,
    handle_health_chat,
)
from tgbot.handlers.commands import (  # noqa: E402,F401
    EXEMPT_STALE_COMMANDS,
    TIER1_COMMANDS,
    handle_command,
)
