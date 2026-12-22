"""Core tests with a fake model: no network, no quota. Run: python -m unittest discover -s core/tests"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))

from ake import cli, models, notify  # noqa: E402
from ake.config import ConfigError, load_config  # noqa: E402
from ake.engine import ActionError, Engine, WorkerLock, safe_name  # noqa: E402
from ake.profile import ProfileError, load_profile  # noqa: E402
from ake.server import make_server  # noqa: E402
from ake.telegram import TelegramBot  # noqa: E402

FAKE = r'''
import json, pathlib, sys, time
mode, prompt = sys.argv[1], sys.stdin.buffer.read().decode("utf-8")
if mode == "quota":
    sys.exit("You have hit your limit")
if mode == "broken":
    sys.exit("boom")
if mode == "slow":
    time.sleep(60)
if mode != "lazy":
    out = pathlib.Path("taslak.md" if "# Görev: Taslak" in prompt else "son.md")
    note = prompt.split("reddedildi.")[1] if "reddedildi." in prompt else "ilk"
    out.write_text(f"{mode} {note}", encoding="utf-8")
print(json.dumps({"result": "ok", "session_id": "s1"}))
'''

PROFILE = """
name: deneme
job_types:
  - id: yazi
    watch: gelen
    extensions: [.txt]
    output: sonuc/{job}
    stages:
      - {id: taslak, title: Taslak, prompt: yaz, outputs: [taslak.md], approval: true}
      - {id: ek, title: Ek, type: manual, prompt: ek dosyasini koy, outputs: ["ek/*"]}
      - {id: son, title: Son, prompt: bitir, outputs: [son.md]}
      - id: say
        title: Say
        type: command
        command: ["{python}", "-c", "open('sayi.txt','w').write('{job}')"]
        outputs: [sayi.txt]
"""


class Base(unittest.TestCase):
    chain = ["fake:good"]
    extra = ""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve()
        (self.ws / "fake.py").write_text(FAKE, encoding="utf-8")
        self.write_profile(PROFILE)
        config = {"profile": "deneme", "stability_sec": 0, "models": {
            "chains": {"standard": self.chain},
            "providers": {"fake": {"command": [sys.executable, str(self.ws / "fake.py"), "{model}"]}}}}
        (self.ws / "config.yaml").write_text(json.dumps(config), encoding="utf-8")  # JSON is valid YAML
        (self.ws / "gelen").mkdir()
        self.engine = Engine(load_config(self.ws / "config.yaml"))

    def write_profile(self, text):
        root = self.ws / "profiles" / "deneme"
        root.mkdir(parents=True, exist_ok=True)
        (root / "profile.yaml").write_text(text, encoding="utf-8")

    def drop(self, name="fikir.txt", text="merhaba"):
        (self.ws / "gelen" / name).write_text(text, encoding="utf-8")
        return self.engine.scan()

    def job(self, job_id=1):
        return self.engine.store.job(job_id)


class Flow(Base):
    def test_full_run_with_revision(self):
        self.assertEqual(self.drop(), [1])
        self.engine.run_ready()
        self.assertEqual(self.job()["status"], "waiting")

        self.engine.reject(1, "daha kısa ş")
        self.engine.run_ready()
        self.assertIn("daha kısa ş", (self.ws / "_jobs/1/taslak.md").read_text(encoding="utf-8"))
        self.assertEqual(self.engine.store.stages(1)["taslak"]["attempts"], 2)

        self.engine.approve(1)
        self.engine.run_ready()
        self.assertEqual(self.engine.current_stage(self.job()).id, "ek")
        with self.assertRaises(ActionError):  # the manual files are not there yet
            self.engine.approve(1)
        (self.ws / "_jobs/1/ek").mkdir()
        (self.ws / "_jobs/1/ek/a.bin").write_bytes(b"x")
        self.engine.approve(1)
        self.engine.run_ready()

        self.assertEqual(self.job()["status"], "done", self.job()["error"])
        out = self.ws / "sonuc/fikir"
        self.assertEqual({p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()},
                         {"taslak.md", "son.md", "sayi.txt", "ek/a.bin"})
        self.assertEqual((self.ws / "gelen/fikir.txt").read_text(encoding="utf-8"), "merhaba")

    def test_same_content_and_partial_files_are_skipped(self):
        self.drop()
        self.assertEqual(self.drop("kopya.txt"), [])
        self.assertEqual(self.drop("video.txt.crdownload", "yeni"), [])
        self.assertEqual(self.drop("bos.txt", "farklı"), [2])

    def test_unknown_type_waits_for_choice(self):
        self.drop("resim.png")
        self.assertEqual(self.job()["status"], "unassigned")
        self.engine.assign(1, "yazi")
        self.assertEqual(self.job()["status"], "queued")

    def test_existing_result_is_never_overwritten(self):
        (self.ws / "sonuc/fikir").mkdir(parents=True)
        self.drop()
        job = self.job()
        work = self.engine._prepare(job)
        (work / "x.md").write_text("x", encoding="utf-8")
        final = self.engine._publish(job, self.engine._type(job), work)
        self.assertEqual(final.name, "fikir (2)")

    def test_old_button_cannot_approve_a_later_stage(self):
        self.drop()
        self.engine.run_ready()
        self.engine.approve(1, 0)
        self.engine.run_ready()
        with self.assertRaises(ActionError):
            self.engine.approve(1, 0)

    def test_send_back_to_earlier_stage(self):
        self.drop()
        self.engine.run_ready()
        self.engine.approve(1)
        self.engine.run_ready()
        with self.assertRaises(ActionError):  # a manual stage cannot process notes
            self.engine.reject(1, "olmadı")
        self.engine.reject(1, "baştan", "taslak")
        self.assertEqual(self.job()["stage_index"], 0)

    def test_pause_and_recover(self):
        self.drop()
        self.engine.set_paused(True)
        self.assertEqual(self.engine.run_ready(), 0)
        self.engine.set_paused(False)
        self.engine.store.claim_next()  # as if the worker died here
        self.assertEqual(self.engine.store.recover(), 1)
        self.engine.run_ready()
        self.assertEqual(self.job()["status"], "waiting")

    def test_one_worker_per_workspace(self):
        first, second = (WorkerLock(self.ws / ".ake/worker.lock") for _ in range(2))
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()


class Fallback(Base):
    chain = ["fake:quota", "fake2:x", "fake:good"]

    def test_quota_pauses_provider(self):
        self.drop()
        self.engine.run_ready()
        self.assertGreater(self.engine.models.paused_until("fake"), time.time())
        self.assertEqual(self.job()["status"], "failed")  # fake2 is not defined: waiting would not help
        self.assertIn("fake2", self.job()["error"])


class Broken(Base):
    chain = ["fake:broken", "fake:good"]

    def test_next_model_takes_over(self):
        self.drop()
        self.engine.run_ready()
        self.assertEqual(self.engine.store.stages(1)["taslak"]["model"], "fake:good")


class OnlyQuota(Base):
    chain = ["fake:quota"]

    def test_job_waits_for_quota(self):
        self.drop()
        self.engine.run_ready()
        self.assertEqual(self.job()["status"], "queued")
        self.assertGreater(self.job()["not_before"], time.time())


class Lazy(Base):
    chain = ["fake:lazy"]

    def test_missing_output_is_a_failure(self):
        self.drop()
        self.engine.run_ready()
        self.assertEqual(self.job()["status"], "failed")
        self.engine.retry(1)
        self.assertEqual(self.job()["status"], "queued")


class Slow(Base):
    chain = ["fake:slow"]

    def test_cancel_kills_the_model(self):
        self.drop()
        worker = threading.Thread(target=self.engine.run_ready)
        started = time.monotonic()
        worker.start()
        while self.job()["status"] != "running":
            time.sleep(0.05)
        self.engine.cancel(1)
        worker.join(20)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(self.job()["status"], "cancelled")


class Panel(Base):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.engine, "127.0.0.1", 0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def request(self, path, body=None, **headers):
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        data = None if body is None else json.dumps(body).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers)) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read()

    def test_state_files_and_approval(self):
        self.drop()
        self.engine.run_ready()
        self.assertEqual(json.loads(self.request("/api/state")[1])["jobs"][0]["status"], "waiting")
        self.assertEqual(json.loads(self.request("/api/job?id=1")[1])["review"], ["taslak.md"])
        self.assertEqual(self.request("/file?job=1&path=taslak.md")[0], 200)
        self.assertEqual(self.request("/file?job=1&path=taslak.md", Range="bytes=0-1")[1], b"go")
        self.assertEqual(self.request("/api/approve", {"job": 1, "stage": 0}, **{"X-AKE": "1"})[0], 200)
        self.assertEqual(self.job()["status"], "queued")

    def test_foreign_requests_are_refused(self):
        self.assertEqual(self.request("/api/pause", {"paused": True})[0], 403)
        self.assertEqual(self.request("/api/state", Host="evil.example")[0], 403)
        self.assertEqual(self.request("/file?job=1&path=../../config.yaml")[0], 404)
        with self.assertRaises(ValueError):
            make_server(self.engine, "0.0.0.0", 0)


class Telegram(Base):
    def setUp(self):
        super().setUp()
        self.engine.cfg.env.update(TELEGRAM_BOT_TOKEN="t", TELEGRAM_ALLOWED_USER_ID="7")
        self.sent = []
        self.bot = TelegramBot(self.engine, lambda token, method, params, **kw: self.sent.append((method, params)))

    def message(self, text, user=7, chat="private", date=None):
        self.bot.handle({"message": {"from": {"id": user}, "chat": {"type": chat}, "text": text,
                                     "date": date or time.time()}})

    def press(self, data, user=7):
        self.bot.handle({"callback_query": {"id": "q", "from": {"id": user}, "data": data,
                                            "message": {"chat": {"type": "private"}}}})

    def test_only_the_owner_is_answered(self):
        self.message("/durum", user=8)
        self.message("/durum", chat="group")
        self.press("ok:1:0", user=8)
        self.assertEqual(self.sent, [])

    def test_revise_then_approve(self):
        self.drop()
        self.engine.run_ready()
        self.press("no:1:0")
        self.message("kısalt")
        self.engine.run_ready()
        self.assertIn("kısalt", (self.ws / "_jobs/1/taslak.md").read_text(encoding="utf-8"))
        self.press("ok:1:0")
        self.assertEqual(self.job()["stage_index"], 1)

    def test_stale_pause_is_not_applied(self):
        self.message("/duraklat", date=time.time() - 3600)
        self.assertEqual(self.engine.store.get("paused"), "")
        self.message("/duraklat")
        self.assertEqual(self.engine.store.get("paused"), "1")


class Units(Base):
    def test_profile_mistakes_are_explained(self):
        for old, new, expected in (("prompt: yaz,", "promt: yaz,", "promt"), ("watch: gelen", "watch: ../x", "göreli"),
                                   ("{job}\n    stages", "x\n    stages", "{job}"),
                                   ("outputs: [taslak.md]", "outputs: []", "outputs")):
            self.assertIn(old, PROFILE)
            self.write_profile(PROFILE.replace(old, new))
            with self.assertRaisesRegex(ProfileError, expected):
                load_profile(self.ws / "profiles/deneme")

    def test_full_permission_needs_consent(self):
        self.write_profile(PROFILE.replace("prompt: yaz,", "prompt: yaz, permissions: full,"))
        with self.assertRaisesRegex(ConfigError, "allow_full_permissions"):
            load_config(self.ws / "config.yaml")

    def test_shipped_profiles_load(self):
        for path in (CORE.parent / "profiles").glob("*/profile.yaml"):
            with self.subTest(path.parent.name), tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(cli.main(["init", "--workspace", tmp, "--profile", path.parent.name]), 0)
                self.assertEqual(load_config(Path(tmp) / "config.yaml").profile.root, path.parent)

    def test_small_helpers(self):
        self.assertEqual(safe_name("a/b: c?."), "a_b_ c_")
        self.assertEqual(safe_name("CON"), "_CON")
        self.assertEqual(safe_name(".."), "_")
        self.assertTrue(notify.in_quiet_hours("23:00", "08:00", datetime(2026, 1, 1, 2)))
        self.assertFalse(notify.in_quiet_hours("23:00", "08:00", datetime(2026, 1, 1, 12)))
        usage = "Current session: 26% used · resets 5pm\nCurrent week (all models): 40% used"
        self.assertEqual(models.parse_usage(usage), {"session": 74, "weekly": 60})
        self.assertEqual(models.parse_output('{"result":"x","session_id":"1","is_error":true}'), ("x", "1", True))


if __name__ == "__main__":
    os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    unittest.main()
