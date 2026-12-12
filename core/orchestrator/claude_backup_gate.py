"""Claude Code backup gate for PowerShell callers (watcher.ps1).

The Python router already runs `claude:` models that follow agy models in a chain only through
`_claude_backup_gate` (real `/usage` floors + the backup's own booked share). This CLI exposes the
same gate and booking so the watcher applies identical rules.

    python claude_backup_gate.py check --config <config.yaml> --ctx-out <file>
        -> prints {"allowed": bool, "reason": str}; when allowed, writes the booking context
    python claude_backup_gate.py book --config <config.yaml> --ctx <file>
        -> books the before/after `/usage` delta into the backup ledger, deletes <file>
    python claude_backup_gate.py exam --config <config.yaml>
        -> prints the active exam mode {"ders": ..., "bitis": ...} or {}

`--course` on `check` lets the active exam course use the relaxed limits.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

CORE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CORE_ROOT / "core" / "integrations" / "telegram"))


def _claude_exe_cfg() -> str:
    import action_router as ar  # noqa: E402

    cfg_path = ar.resolve_config_path(None)
    cfg = ar.load_yaml_file(cfg_path) if cfg_path else {}
    paths = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    return str(paths.get("claude_exe") or "auto").strip() or "auto"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("check", "book", "exam"))
    parser.add_argument("--course", default="")
    parser.add_argument("--config", default="")
    parser.add_argument("--ctx-out", default="")
    parser.add_argument("--ctx", default="")
    args = parser.parse_args()
    if args.config:
        os.environ["AKE_CONFIG"] = args.config

    import action_router as ar  # noqa: E402

    if args.action == "exam":
        bk, _state = ar._backup_settings()
        print(json.dumps(ar._active_exam_mode(bk), ensure_ascii=False))
        return 0

    exe_cfg = _claude_exe_cfg()
    if args.action == "check":
        try:
            allowed, reason, ctx = ar._claude_backup_gate(exe_cfg, course=args.course)
        except Exception as exc:  # a broken gate must block, never allow
            allowed, reason, ctx = False, f"kapi hatasi: {exc}", {}
        if allowed and args.ctx_out:
            ser = dict(ctx)
            ser["ledger"] = str(ser["ledger"]) if ser.get("ledger") else ""
            Path(args.ctx_out).write_text(json.dumps(ser, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"allowed": bool(allowed), "reason": reason}, ensure_ascii=False))
        return 0

    ctx_p = Path(args.ctx) if args.ctx else None
    if ctx_p is None or not ctx_p.is_file():
        print(json.dumps({"booked": False, "reason": "ctx yok"}))
        return 0
    try:
        ctx = json.loads(ctx_p.read_text(encoding="utf-8"))
        if ctx.get("ledger"):
            ctx["ledger"] = Path(ctx["ledger"])
        ar._claude_backup_book(exe_cfg, ctx)
        print(json.dumps({"booked": True}))
    finally:
        try:
            ctx_p.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
