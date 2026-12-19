"""Old behaviour must survive refactors: replay scenarios and compare with golden output.

Deliberate behaviour changes are listed in EXPECTED_CHANGES (scenario id -> reason); for
those the golden value is skipped and a dedicated test covers the new behaviour.
"""

from __future__ import annotations

import json
import logging
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import scenarios  # noqa: E402

EXPECTED_CHANGES = {
    # Pre-existing bug: "opus" matched the removed agy preset key `o_med` (KeyError).
    "cmd/up/model/opus": "fixed: /model opus selects Claude Code Opus",
    "cmd/down/model/opus": "fixed: /model opus selects Claude Code Opus",
}


class CharacterizationTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        logging.disable(logging.CRITICAL)
        cls.golden = json.loads((HERE / "golden" / "scenarios.json").read_text(encoding="utf-8"))
        cls.current = json.loads(json.dumps(scenarios.run_all(), ensure_ascii=False))
        cls.golden_extra = json.loads((HERE / "golden" / "scenarios_extra.json").read_text(encoding="utf-8"))
        cls.current_extra = json.loads(json.dumps(scenarios.run_extra(), ensure_ascii=False))

    @classmethod
    def tearDownClass(cls) -> None:
        logging.disable(logging.NOTSET)

    def test_every_scenario_matches_golden(self) -> None:
        for sid, expected in self.golden.items():
            if sid in EXPECTED_CHANGES:
                continue
            with self.subTest(sid=sid):
                self.assertEqual(self.current.get(sid), expected)

    def test_extra_paths_match_golden(self) -> None:
        for sid, expected in self.golden_extra.items():
            if sid in EXPECTED_CHANGES:
                continue
            with self.subTest(sid=sid):
                self.assertEqual(self.current_extra.get(sid), expected)

    def test_no_scenario_crashes(self) -> None:
        for sid, got in self.current.items():
            with self.subTest(sid=sid):
                self.assertFalse(isinstance(got, dict) and "exception" in got, got)


if __name__ == "__main__":
    unittest.main()
