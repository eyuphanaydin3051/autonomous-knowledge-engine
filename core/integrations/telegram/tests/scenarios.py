"""Characterization scenarios: the same inputs are replayed before and after refactors.

`run_all()` returns {scenario_id: summarized result}. `make_golden.py` stores it once on
the pre-refactor code; `test_characterization.py` compares the current code against it.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Tuple

import harness as H

COMMANDS: List[Tuple[str, List[str]]] = [
    ("help", []),
    ("start", []),
    ("kota", []),
    ("usage", []),
    ("limit", []),
    ("model", []),
    ("model", ["neon"]),
    ("model", ["hydrogen"]),
    ("model", ["opus"]),
    ("oturumlar", []),
    ("bitir", []),
    ("iptal", []),
    ("durdur", []),
    ("temizle", []),
    ("sifirla", []),
    ("reset", []),
    ("ajan", []),
    ("devret", []),
    ("ajan", ["XE", "101", "paket", "notlarini", "derle"]),
    ("ara", []),
    ("ara", ["fourier"]),
    ("takvim", []),
    ("paket", []),
    ("paket", ["XE_101"]),
    ("denetim", []),
    ("geri_al", []),
    ("durum", []),
    ("status", []),
    ("son", []),
    ("kuyruk", []),
    ("onaylar", []),
    ("gece_baslat", []),
    ("bilinmeyen", []),
    ("gelistir", []),
    ("bakim", []),
]

CALLBACKS: List[str] = [
    "md:st:h_med",
    "md:st:h_high",
    "md:st:n_med",
    "md:st:cc_s",
    "md:st:cc_o",
    "us:rf:now",
    "dv:ls:all",
    "dv:rf:all",
    "dv:cl:_active",
    "sy:stp:bot",
    "s:ok:job-1",
    "s:rej:job-1",
    "s:crs:job-1",
    "x:ok:job-2",
    "r:ok:dosya.pdf:XE_101",
    "r:crs:dosya.pdf",
    "r:cty:dosya.pdf",
    "r:sty:Odev:dosya.pdf",
    "q:ok:qitem",
    "g:rev:abc123",
    "au:ad:XE_101",
    "pk:bd:XE_101",
    "dp:rm:n:deadbeef00",
    "dp:cn:deadbeef00",
    "fs:dl:deadbeef00",
    "ib:cn:deadbeef00",
    "sl:rn:deadbeef00",
    "qu:ug:job-3",
    "zz:ok:x",
    "bozuk",
]

# Free-text chat: (id, text, runner responses)
CHATS: List[Tuple[str, str, List[Any]]] = [
    ("hello", "merhaba nasılsın", ["Merhaba! İyiyim."]),
    ("cancel", "iptal et", []),
    ("usage_nl", "kota ne kadar kaldı", []),
    ("file_send", "XE 101 paket notları pdfini gönder", []),
    ("file_send_none", "olmayan dosyanin pdfini gönder", []),
    ("dispatch", "XE 101 paket notlarını düzenleyip pdf olarak derle", ["XE_101 için plan hazır."]),
    ("system", "telegram botu çöküyor kök nedeni bul ve düzelt, izin veriyorum", []),
    ("question", "XE 101 dersinde fourier serisi nedir?", ["XE 101: Fourier serisi periyodik..."]),
    ("question_fail", "laplace dönüşümü nasıl yapılır?", [(1, "", "quota exceeded 429")] * 3 + ["yedek yanıt"]),
]


def _reset_module_state() -> None:
    for name in (
        "_PENDING_DISPATCH_MAP",
        "_PENDING_FILE_SEND_MAP",
        "_STALE_ACTION_MAP",
        "_CHAT_MEMORY",
        "_CALLBACK_REF_MAP",
        "_PROFILE_CACHE",
        "_STATUS_CACHE",
    ):
        for mod_name, mod in list(sys.modules.items()):
            if mod is None or not (mod_name in ("action_router", "dev_sessions") or mod_name.startswith("tgbot")):
                continue
            obj = getattr(mod, "__dict__", {}).get(name)
            if isinstance(obj, dict):
                obj.clear()


def _with_sandbox(fn: Callable[[H.Sandbox, str], Any], panel: str) -> Any:
    import action_router as ar

    sb = H.Sandbox()
    old_env = {k: os.environ.get(k) for k in ("AKE_CONFIG", "AKE_WORKSPACE_ROOT")}
    os.environ["AKE_CONFIG"] = str(sb.config_path)
    os.environ["AKE_WORKSPACE_ROOT"] = str(sb.ws)
    undos = [
        H.patch_everywhere("fetch_agy_usage", H.fake_agy_usage),
        H.patch_everywhere("fetch_claude_usage_status", H.fake_claude_usage),
    ]
    _reset_module_state()
    try:
        with H.no_processes():
            if panel == "up":
                with H.fake_panel() as (url, _calls):
                    return fn(sb, url)
            return fn(sb, H.CLOSED_PANEL)
    except Exception as exc:  # a crash is a recorded behaviour too
        return {"exception": type(exc).__name__, "msg": H.norm_text(str(exc))[:200]}
    finally:
        for u in undos:
            u()
        _reset_module_state()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sb.cleanup()


def run_all() -> Dict[str, Any]:
    import action_router as ar

    out: Dict[str, Any] = {}
    now = datetime.now(timezone.utc)
    for panel in ("up", "down"):
        for cmd, args in COMMANDS:
            sid = f"cmd/{panel}/{cmd}/{'_'.join(args)}"

            def _f(sb: H.Sandbox, url: str, cmd: str = cmd, args: List[str] = args) -> Any:
                return H.summarize(
                    ar.handle_command(
                        cmd,
                        user_id=H.USER_ID,
                        allowed_user_id_raw=H.ALLOWED,
                        args=args,
                        dashboard_url=url,
                        state_dir=sb.state,
                        workspace_root=sb.ws,
                        chat_id=H.USER_ID,
                        msg_dt=now,
                        now_dt=now,
                        timeout=3,
                    )
                )

            out[sid] = _with_sandbox(_f, panel)
        for data in CALLBACKS:
            sid = f"cb/{panel}/{data}"

            def _g(sb: H.Sandbox, url: str, data: str = data) -> Any:
                return H.summarize(
                    ar.handle_callback(
                        data,
                        user_id=H.USER_ID,
                        allowed_user_id_raw=H.ALLOWED,
                        dashboard_url=url,
                        state_dir=sb.state,
                        workspace_root=sb.ws,
                        chat_id=H.USER_ID,
                        msg_dt=now,
                        now_dt=now,
                        timeout=3,
                    )
                )

            out[sid] = _with_sandbox(_g, panel)
    for cid, text, responses in CHATS:
        sid = f"chat/{cid}"

        def _h(sb: H.Sandbox, url: str, text: str = text, responses: List[Any] = responses) -> Any:
            calls: List[List[str]] = []
            res = ar.handle_health_chat(
                text,
                user_id=H.USER_ID,
                allowed_user_id_raw=H.ALLOWED,
                dashboard_url=url,
                state_dir=sb.state,
                workspace_root=sb.ws,
                chat_id=H.USER_ID,
                msg_dt=now,
                now_dt=now,
                runner=H.make_runner(responses, calls),
                timeout=5,
            )
            summ = H.summarize(res)
            if isinstance(summ, dict):
                summ["model_calls"] = len(calls)
            return summ

        out[sid] = _with_sandbox(_h, "up")
    # Unauthorized users never get an answer.
    out["auth/command"] = ar.handle_command("durum", user_id=1, allowed_user_id_raw=H.ALLOWED)
    out["auth/callback"] = ar.handle_callback("md:st:n_med", user_id=1, allowed_user_id_raw=H.ALLOWED)
    out["auth/chat"] = ar.handle_health_chat("merhaba", user_id=1, allowed_user_id_raw=H.ALLOWED)
    # Stale (slept) action command -> retry card instead of running.
    old = now - timedelta(minutes=60)

    def _stale(sb: H.Sandbox, url: str) -> Any:
        return H.summarize(
            ar.handle_command(
                "gece_baslat", user_id=H.USER_ID, allowed_user_id_raw=H.ALLOWED, dashboard_url=url,
                state_dir=sb.state, workspace_root=sb.ws, msg_dt=old, now_dt=now, stale_minutes=15,
            )
        )

    out["stale/gece_baslat"] = _with_sandbox(_stale, "down")
    return out
