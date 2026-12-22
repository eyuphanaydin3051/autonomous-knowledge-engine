"""Record golden outputs of the current code (run only on a known-good version).

    python make_golden.py                      # tests/golden/*.json (synthetic only)
    python make_golden.py --workspace-corpus   # also <state_dir>/telegram-intent-corpus.json
                                               # from real telegram-messages.jsonl (stays local)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import harness as H  # noqa: E402
import intent_cases  # noqa: E402
import scenarios  # noqa: E402

GOLDEN = HERE / "golden"


def classify_all(texts, courses):
    import action_router as ar

    rows = []
    for t in texts:
        rows.append(
            {
                "text": t,
                "intent": ar.classify_intent(t, courses),
                "file_send": bool(ar.is_file_send_request(t)),
                "system": bool(ar.is_system_scope_request(t)),
                "usage": bool(ar.is_usage_query(t)),
            }
        )
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace-corpus", action="store_true")
    args = ap.parse_args()
    GOLDEN.mkdir(exist_ok=True)
    data = scenarios.run_all()
    (GOLDEN / "scenarios.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    intents = classify_all(intent_cases.SENTENCES, H.FAKE_COURSES)
    (GOLDEN / "intents.json").write_text(json.dumps(intents, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"scenarios: {len(data)}  intents: {len(intents)}")
    if args.workspace_corpus:
        ws = os.environ.get("AKE_WORKSPACE_ROOT", "").strip()
        if not ws:
            print("AKE_WORKSPACE_ROOT is not set; skipping workspace corpus")
            return 0
        state = Path(ws) / ".agent" / "scripts"
        texts = []
        for line in (state / "telegram-messages.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("event") in ("text", "media_qa"):
                t = str((row.get("request") or {}).get("text") or (row.get("request") or {}).get("caption") or "").strip()
                if t and t not in texts:
                    texts.append(t)
        import action_router as ar

        courses = ar._profile_courses()
        rows = classify_all(texts, courses)
        out = state / "telegram-intent-corpus.json"
        out.write_text(json.dumps({"courses": courses, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"workspace corpus: {len(rows)} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
