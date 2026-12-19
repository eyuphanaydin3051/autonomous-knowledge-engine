"""Model rules, legacy ids, callback codes and restart-safe state."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import harness as H  # noqa: E402,F401

import action_router  # noqa: E402
from tgbot.domain import models  # noqa: E402
from tgbot.domain.callbacks import _decode_callback_data, _encode_callback_data  # noqa: E402
from tgbot.state import store  # noqa: E402
from tgbot.state.chat_model import _get_selected_chat_model  # noqa: E402


class ModelRulesTest(unittest.TestCase):
    def test_agy_runs_only_gemini(self) -> None:
        self.assertIsNone(models.model_rule_violation("gemini-helium-medium"))
        self.assertIsNone(models.model_rule_violation("gemini-4-neon-medium"))
        self.assertIsNone(models.model_rule_violation("claude:opus:medium"))
        self.assertIsNotNone(models.model_rule_violation("agy:claude-opus-5-5-medium"))
        self.assertIsNotNone(models.model_rule_violation("gpt-5"))

    def test_legacy_ids(self) -> None:
        self.assertEqual(models.normalize_model_id("gemini-4-hydrogen-medium"), "gemini-helium-medium")
        self.assertEqual(models.normalize_model_id("claude-opus-5-5-medium"), "claude:opus:medium")
        self.assertEqual(models.normalize_model_id("claude-sonnet-5-5-low"), "claude:sonnet:low")
        self.assertEqual(models.normalize_model_id("claude:sonnet:high"), "claude:sonnet:high")
        self.assertEqual(models.normalize_model_id("gemini-helium-high"), "gemini-helium-high")

    def test_presets_are_valid_and_keys_kept(self) -> None:
        keys = [k for k, _, _ in models.CHAT_MODEL_PRESETS]
        self.assertEqual(keys, ["h_med", "h_high", "n_med", "cc_s", "cc_o"])
        for _, mid, _ in models.CHAT_MODEL_PRESETS:
            self.assertIsNone(models.model_rule_violation(mid), mid)
        for mid in list(models.DEFAULT_LIGHT_FALLBACKS) + [models.DEFAULT_LIGHT_PRIMARY] + list(models._DEV_FALLBACK_MODELS):
            self.assertIsNone(models.model_rule_violation(mid), mid)
        self.assertFalse(any(m.startswith("claude") for m in models.DEFAULT_LIGHT_FALLBACKS))

    def test_preset_queries(self) -> None:
        self.assertEqual(models._match_model_preset_query("opus")[0], "claude:opus:medium")
        self.assertEqual(models._match_model_preset_query("sonnet")[0], "claude:sonnet:high")
        self.assertEqual(models._match_model_preset_query("hydrogen")[0], "gemini-helium-medium")
        self.assertEqual(models._match_model_preset_query("helium high")[0], "gemini-helium-high")
        self.assertEqual(models._match_model_preset_query("neon")[0], "gemini-4-neon-medium")

    def test_chain_refuses_agy_claude_and_falls_back(self) -> None:
        calls = []
        res = action_router._run_light_model_chain(
            prompt="x", models=["agy:claude-opus-5-5-medium", "gemini-helium-medium"],
            runner=H.make_runner(["tamam"], calls), timeout=5,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 1)
        self.assertIn("gemini-helium-medium", calls[0])

    def test_chain_maps_legacy_claude_to_claude_code(self) -> None:
        calls = []
        action_router._run_light_model_chain(prompt="x", models=["claude-opus-5-5-medium"], runner=H.make_runner(["ok"], calls), timeout=5)
        self.assertEqual(calls[0][0], "claude")

    def test_stored_legacy_chat_model_is_normalized(self) -> None:
        d = Path(tempfile.mkdtemp())
        (d / "telegram-chat-model.json").write_text(json.dumps({"model": "gemini-4-hydrogen-medium"}), encoding="utf-8")
        self.assertEqual(_get_selected_chat_model(d), "gemini-helium-medium")


class CallbackCodesTest(unittest.TestCase):
    KINDS = ["staging", "review", "quarantine", "tikz", "excel", "git", "audit", "pack", "inbox", "dispatch", "stale", "queue", "sys", "file_send", "model", "dev", "usage"]

    def test_round_trip_and_64_bytes(self) -> None:
        for kind in self.KINDS:
            for action in ("approve", "reject", "change_course", "run_model", "cancel", "refresh"):
                for item in ("job-1", "Çok_uzun_bir_dosya_adı_ödev_çözümü_" + "x" * 60 + ".pdf"):
                    data = _encode_callback_data(kind, action, item)
                    self.assertLessEqual(len(data.encode("utf-8")), 64, data)
                    k, a, i, _c = _decode_callback_data(data)
                    self.assertEqual((k, a, i), (kind, action, item))

    def test_known_short_codes_decode(self) -> None:
        for data, kind, action in [
            ("dp:rm:n:abc", "dispatch", "run_model"),
            ("md:st:n_med", "model", "set"),
            ("dv:rf:all", "dev", "refresh"),
            ("us:rf:now", "usage", "refresh"),
            ("sy:stp:bot", "sys", "stop"),
            ("ib:ag:tok", "inbox", "agent"),
            ("fs:dl:tok", "file_send", "download"),
        ]:
            k, a, _i, _c = _decode_callback_data(data)
            self.assertEqual((k, a), (kind, action), data)


class PersistentStateTest(unittest.TestCase):
    def tearDown(self) -> None:
        store.unconfigure()

    def test_survives_restart_and_expires(self) -> None:
        d = Path(tempfile.mkdtemp())
        pd = store.PersistentDict("telegram-state/test.json", ttl_sec=60)
        pd.bind(d)
        pd["tok1"] = {"course": "XE_101", "targetFiles": ["a.pdf"]}
        pd["tok2"] = {"x": 1}
        pd.pop("tok2")
        again = store.PersistentDict("telegram-state/test.json", ttl_sec=60)
        again.bind(d)
        self.assertEqual(dict(again), {"tok1": {"course": "XE_101", "targetFiles": ["a.pdf"]}})
        later = store.PersistentDict("telegram-state/test.json", ttl_sec=60)
        later.bind(d, now=time.time() + 3600)
        self.assertEqual(dict(later), {})

    def test_unbound_is_plain_dict(self) -> None:
        pd = store.PersistentDict("telegram-state/never.json", ttl_sec=60)
        pd["a"] = 1
        self.assertEqual(pd.pop("a"), 1)
        self.assertEqual(pd.pop("missing", None), None)
        with self.assertRaises(KeyError):
            pd.pop("missing")

    def test_dispatch_card_button_works_after_restart(self) -> None:
        """A dispatch token created before a restart is still found afterwards."""
        from tgbot.state import pending

        d = Path(tempfile.mkdtemp())
        store.configure(d)
        pending._PENDING_DISPATCH_MAP["abc123def0"] = {"course": "XE_101", "prompt": "p"}
        # simulate restart: drop RAM, reload from disk
        dict.clear(pending._PENDING_DISPATCH_MAP)
        store.configure(d)
        self.assertEqual(pending._PENDING_DISPATCH_MAP.get("abc123def0", {}).get("course"), "XE_101")
        self.assertTrue((d / "telegram-state" / "pending-dispatch.json").is_file())


if __name__ == "__main__":
    unittest.main()
