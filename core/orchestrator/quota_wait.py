"""Quota waits for PowerShell callers (watcher.ps1); the rules live in tgbot/services/quota_wait.py.

    python quota_wait.py record --provider gemini|claude --config <config.yaml> --error-file <file>
        -> writes the pause file if the text is a quota error
    python quota_wait.py check --provider gemini|claude --config <config.yaml>
        -> re-checks a running wait against real usage, removes it if the quota is back

Both print {"waiting": bool, "until": iso | "", "source": str}.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

CORE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CORE_ROOT / "core" / "integrations" / "telegram"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("record", "check"))
    parser.add_argument("--provider", required=True, choices=("gemini", "claude"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--error-file", default="")
    args = parser.parse_args()
    os.environ["AKE_CONFIG"] = args.config

    import action_router as ar
    from tgbot.services import quota_wait as qw

    _bk, state_dir = ar._backup_settings()
    paths = ar.load_yaml_file(Path(args.config)).get("paths") or {}
    exes = {k: str(paths.get(k) or "auto") for k in ("agy_exe", "claude_exe")}

    if args.action == "record":
        text = Path(args.error_file).read_text(encoding="utf-8-sig", errors="replace")
        wait = qw.record_wait(args.provider, text, state_dir, **exes)
        until, source = wait if wait else (None, "")
    else:
        until, source = qw.waiting_until(args.provider, state_dir, **exes), ""
    print(json.dumps({"waiting": until is not None, "until": until.isoformat() if until else "", "source": source}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
