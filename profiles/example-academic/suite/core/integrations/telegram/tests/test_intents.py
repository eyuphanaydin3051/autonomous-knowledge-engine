"""Intent routing regression corpus (synthetic in repo + real messages kept in the workspace).

Adding a routing rule = adding a sentence here (or to EXPECTED_INTENT_CHANGES with the reason).
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import harness as H  # noqa: E402
import make_golden  # noqa: E402
import intent_cases  # noqa: E402

# text -> {field: new value} for deliberate routing changes.
EXPECTED_INTENT_CHANGES = {}


def _apply_changes(row):
    row = dict(row)
    row.update(EXPECTED_INTENT_CHANGES.get(row["text"], {}))
    return row


class IntentCorpusTest(unittest.TestCase):
    maxDiff = None

    def _check(self, rows, courses):
        current = {r["text"]: r for r in make_golden.classify_all([r["text"] for r in rows], courses)}
        for row in rows:
            with self.subTest(text=row["text"][:60]):
                self.assertEqual(current[row["text"]], _apply_changes(row))

    def test_synthetic_corpus(self) -> None:
        rows = json.loads((HERE / "golden" / "intents.json").read_text(encoding="utf-8"))
        self.assertEqual(len(rows), len(intent_cases.SENTENCES))
        self._check(rows, H.FAKE_COURSES)

    def test_workspace_corpus(self) -> None:
        ws = os.environ.get("AKE_WORKSPACE_ROOT", "").strip()
        path = Path(ws) / ".agent" / "scripts" / "telegram-intent-corpus.json" if ws else None
        if path is None or not path.is_file():
            self.skipTest("no workspace corpus (set AKE_WORKSPACE_ROOT)")
        data = json.loads(path.read_text(encoding="utf-8"))
        self._check(data["rows"], data["courses"])


if __name__ == "__main__":
    unittest.main()
