"""Runtime layer: supervisor, network wait, lock, concurrency, transport, PTB handlers."""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import harness as H  # noqa: E402,F401  (puts the telegram folder on sys.path)

import action_router  # noqa: E402
from tgbot.runtime import concurrency, lockfile, logging_setup, network, supervisor  # noqa: E402
from tgbot.runtime.transport import Delivery, chunk_text  # noqa: E402


class NetworkError(Exception):
    pass


class InvalidToken(Exception):
    pass


class SupervisorTest(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)

    def tearDown(self) -> None:
        logging.disable(logging.NOTSET)

    def test_startup_dns_failure_is_retried_not_fatal(self) -> None:
        runs: List[str] = []
        sleeps: List[float] = []

        class App:
            def run_polling(self, **kw: Any) -> None:
                runs.append("x")
                self.kw = kw
                if len(runs) < 3:
                    raise NetworkError("httpx.ConnectError: [Errno 11001] getaddrinfo failed")

        apps: List[App] = []

        def build() -> App:
            apps.append(App())
            return apps[-1]

        rc = supervisor.run_forever(build_app=build, poll_interval=2, wait_network=lambda: True, sleep=sleeps.append)
        self.assertEqual(rc, 0)
        self.assertEqual(len(runs), 3)
        self.assertEqual(sleeps, [5.0, 10.0])
        self.assertEqual(apps[-1].kw["bootstrap_retries"], -1)

    def test_invalid_token_stops(self) -> None:
        class App:
            def run_polling(self, **kw: Any) -> None:
                raise InvalidToken("bad")

        rc = supervisor.run_forever(build_app=App, poll_interval=2, wait_network=lambda: True, sleep=lambda s: None)
        self.assertEqual(rc, 1)

    def test_network_wait_backs_off_until_reachable(self) -> None:
        answers = ["DNS: getaddrinfo failed"] * 3 + [None]
        sleeps: List[float] = []
        ok = network.wait_until_reachable(probe_fn=lambda: answers.pop(0), sleep=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(sleeps, [5.0, 10.0, 20.0])

    def test_backoff_caps(self) -> None:
        gen = network.backoff_delays(first=5, cap=300)
        vals = [next(gen) for _ in range(10)]
        self.assertEqual(vals[-1], 300)
        self.assertEqual(max(vals), 300)


class RealPtbDnsFailureTest(unittest.TestCase):
    """19.12.2026: start-up `getaddrinfo failed` killed the bot. With a real PTB app whose API
    host does not resolve, the supervised process must stay alive (keeps retrying)."""

    SCRIPT = (
        "import sys, logging\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "logging.basicConfig(level=logging.WARNING)\n"
        "import socket\n"
        "def _fail(*a, **k):\n"
        "    raise socket.gaierror(11001, 'getaddrinfo failed')\n"
        "socket.getaddrinfo = _fail\n"
        "from telegram.ext import Application\n"
        "from tgbot.runtime import supervisor\n"
        "def build():\n"
        "    return (Application.builder().token('123456:TESTTOKENTESTTOKENTESTTOKEN')\n"
        "            .base_url('https://api.telegram.invalid/bot').connect_timeout(2).build())\n"
        "sys.exit(supervisor.run_forever(build_app=build, poll_interval=1, wait_network=lambda: True))\n"
    )

    def test_unresolvable_api_host_does_not_end_process(self) -> None:
        import subprocess as sp

        proc = sp.Popen([sys.executable, "-c", self.SCRIPT, str(Path(__file__).resolve().parents[1])], stdout=sp.DEVNULL, stderr=sp.PIPE)
        try:
            time.sleep(10)
            self.assertIsNone(proc.poll(), "bot process exited on a DNS failure")
        finally:
            proc.kill()
            proc.communicate(timeout=10)

    def test_probe_reports_dns_failure(self) -> None:
        import socket

        def _fail(*_a: Any, **_k: Any) -> Any:
            raise socket.gaierror(11001, "getaddrinfo failed")

        with mock.patch.object(network.socket, "getaddrinfo", _fail):
            self.assertTrue(str(network.probe("api.telegram.org", 443, timeout=2)).startswith("DNS"))


class LockTest(unittest.TestCase):
    def test_lock_format_and_stale_pid(self) -> None:
        d = Path(tempfile.mkdtemp())
        p = lockfile.acquire(d, pid=111, alive=lambda pid: False)
        self.assertEqual(p.read_text(), "PID=111")
        self.assertIsNone(lockfile.acquire(d, pid=222, alive=lambda pid: True))
        p2 = lockfile.acquire(d, pid=222, alive=lambda pid: False)  # recycled / dead PID
        self.assertEqual(p2.read_text(), "PID=222")
        lockfile.release(p2, pid=111)  # not ours: kept
        self.assertTrue(p2.exists())
        lockfile.release(p2, pid=222)
        self.assertFalse(p2.exists())

    def test_current_process_is_bot_process(self) -> None:
        import os

        self.assertTrue(lockfile.is_bot_process(os.getpid()))
        self.assertFalse(lockfile.is_bot_process(0))


class ConcurrencyTest(unittest.TestCase):
    def test_classification(self) -> None:
        self.assertTrue(concurrency.is_work_command("gelistir", True))
        self.assertFalse(concurrency.is_work_command("gelistir", False))
        for c in ("iptal", "durum", "kota", "model", "oturumlar", "temizle"):
            self.assertFalse(concurrency.is_work_command(c, True), c)
        self.assertTrue(concurrency.is_work_callback("dv:rp:1:abc"))
        self.assertTrue(concurrency.is_work_callback("dp:sys:abc"))
        for cb in ("sy:stp:bot", "us:rf:now", "md:st:n_med", "dv:rf:all", "dp:cn:abc"):
            self.assertFalse(concurrency.is_work_callback(cb), cb)
        self.assertTrue(concurrency.is_control_text("iptal"))
        self.assertTrue(concurrency.is_control_text("kota ne kadar"))
        self.assertFalse(concurrency.is_control_text("bu soruyu çöz"))

    def test_gate_queues_and_notifies(self) -> None:
        async def scenario() -> List[str]:
            gate = concurrency.ChatGate()
            log: List[str] = []

            async def job(name: str, hold: float) -> None:
                async def notice() -> None:
                    log.append(f"notice:{name}")

                async with gate.work(1, on_queued=notice):
                    log.append(f"start:{name}")
                    await asyncio.sleep(hold)
                    log.append(f"end:{name}")

            t1 = asyncio.ensure_future(job("a", 0.05))
            await asyncio.sleep(0.01)
            self.assertTrue(gate.busy(1))
            t2 = asyncio.ensure_future(job("b", 0))
            await asyncio.gather(t1, t2)
            self.assertFalse(gate.busy(1))
            self.assertEqual(gate.queued(1), 0)
            return log

        log = asyncio.run(scenario())
        self.assertEqual(log, ["start:a", "notice:b", "end:a", "start:b", "end:b"])


# ---------------------------------------------------------------- fake Telegram objects


class FakeSent(SimpleNamespace):
    pass


class FakeBot:
    def __init__(self) -> None:
        self.sent: List[Any] = []
        self.actions: List[Any] = []
        self.deleted: List[Any] = []
        self._next = 1000
        self.fail_sends = 0
        self.fail_with: BaseException = RuntimeError("unset")
        self.send_kwargs: List[Any] = []

    async def send_message(self, chat_id: Any, text: str, reply_markup: Any = None, **kw: Any) -> FakeSent:
        if self.fail_sends > 0:
            self.fail_sends -= 1
            raise self.fail_with
        self._next += 1
        self.sent.append(("send", chat_id, text, reply_markup))
        self.send_kwargs.append(kw)
        return FakeSent(message_id=self._next)

    async def send_chat_action(self, chat_id: Any, action: str) -> None:
        self.actions.append(action)

    async def delete_messages(self, chat_id: Any, message_ids: List[int]) -> None:
        self.deleted.extend(message_ids)


class FakeMsg:
    def __init__(self, bot: FakeBot, text: str = "", message_id: int = 50) -> None:
        self.bot = bot
        self.text = text
        self.message_id = message_id
        self.date = None
        self.reply_to_message = None
        self.docs: List[str] = []

    async def reply_text(self, text: str, reply_markup: Any = None) -> FakeSent:
        if self.bot.fail_sends > 0:
            self.bot.fail_sends -= 1
            raise self.bot.fail_with
        self.bot._next += 1
        self.bot.sent.append(("reply", self.message_id, text, reply_markup))
        return FakeSent(message_id=self.bot._next)

    async def reply_document(self, document: Any, filename: str) -> None:
        self.docs.append(filename)


class FakeQuery:
    def __init__(self, data: str, msg: FakeMsg) -> None:
        self.data = data
        self.message = msg
        self.answers: List[Any] = []
        self.edits: List[Any] = []

    async def answer(self, text: Any = None) -> None:
        self.answers.append(text)

    async def edit_message_text(self, text: str, reply_markup: Any = None) -> None:
        self.edits.append((text, reply_markup))


def _update(msg: Any = None, query: Any = None, uid: int = H.USER_ID, chat_type: str = "private") -> Any:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=uid, type=chat_type),
        effective_user=SimpleNamespace(id=uid),
        effective_message=msg,
        callback_query=query,
    )


class TransportTest(unittest.TestCase):
    def _delivery(self, calls: List[Any]) -> Delivery:
        return Delivery(
            "unused",
            register_dev_msg=lambda sd, sid, mid: calls.append(("dev", sid, mid)),
            register_agent_msg=lambda sd, cid, mid: calls.append(("agent", cid, mid)),
            schedule_restart=lambda **kw: calls.append(("restart", kw)),
            markup=lambda b: ("MARKUP", len(b)) if b else None,
        )

    def test_long_text_markup_only_on_last_chunk_and_hooks(self) -> None:
        calls: List[Any] = []
        bot = FakeBot()
        msg = FakeMsg(bot)
        res = {"text": ("satır\n" * 1500), "buttons": [[{"text": "A", "callback_data": "x"}]], "dev_session_id": "dev_1", "restart_bot": True}
        asyncio.run(self._delivery(calls).deliver(res, bot=bot, chat_id=1, reply_to=msg))
        self.assertGreater(len(bot.sent), 1)
        self.assertTrue(all(s[3] is None for s in bot.sent[:-1]))
        self.assertEqual(bot.sent[-1][3], ("MARKUP", 1))
        self.assertEqual(sum(1 for c in calls if c[0] == "dev"), len(bot.sent))
        self.assertIn(("restart", {"restart_bot": True, "restart_dashboard": False, "delay_sec": 3}), calls)

    def test_clear_chat_deletes_then_sends(self) -> None:
        bot = FakeBot()
        msg = FakeMsg(bot, message_id=150)
        asyncio.run(self._delivery([]).deliver({"text": "temiz", "clear_chat": True}, bot=bot, chat_id=7, reply_to=msg))
        self.assertEqual(bot.deleted[0], 51)
        self.assertEqual(bot.deleted[-1], 150)
        self.assertEqual(bot.sent[0][0], "send")

    def test_edit_in_place(self) -> None:
        bot = FakeBot()
        msg = FakeMsg(bot)
        q = FakeQuery("us:rf:now", msg)
        asyncio.run(self._delivery([]).deliver({"text": "kota", "edit_message": True}, bot=bot, chat_id=1, reply_to=msg, query=q))
        self.assertEqual(len(q.edits), 1)
        self.assertEqual(bot.sent, [])

    def test_document_sent(self) -> None:
        bot = FakeBot()
        msg = FakeMsg(bot)
        f = Path(tempfile.mkdtemp()) / "cozum.pdf"
        f.write_bytes(b"%PDF")
        asyncio.run(self._delivery([]).deliver({"text": "ok", "send_document_path": str(f)}, bot=bot, chat_id=1, reply_to=msg))
        self.assertEqual(msg.docs, ["cozum.pdf"])

    def test_chunk_text_empty(self) -> None:
        self.assertEqual(chunk_text(""), ["(Boş yanıt)"])


class HandlersTest(unittest.TestCase):
    """Behaviour of the PTB handlers with fake updates and a patched router."""

    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.sb = H.Sandbox()
        self.cfg = {
            "telegram": {"stale_command_minutes": 15, "poll_interval_sec": 2},
            "dashboard": {"base_url": H.CLOSED_PANEL},
            "state_dir": self.sb.state,
            "workspace_root": self.sb.ws,
            "env": {"allowed_user_id_raw": H.ALLOWED, "bot_token": "000000:TEST"},
        }
        from tgbot.runtime.ptb_app import BotHandlers

        self.h = BotHandlers(self.cfg)
        self.undo: List[Any] = []

    def tearDown(self) -> None:
        for u in self.undo:
            u()
        self.sb.cleanup()
        logging.disable(logging.NOTSET)

    def _patch(self, name: str, fn: Any) -> None:
        old = getattr(action_router, name)
        setattr(action_router, name, fn)
        self.undo.append(lambda: setattr(action_router, name, old))

    def test_unauthorized_and_group_updates_are_ignored(self) -> None:
        called: List[Any] = []
        self._patch("handle_health_chat", lambda *a, **k: called.append(1) or {"text": "x"})
        bot = FakeBot()
        ctx = SimpleNamespace(bot=bot, args=[])
        asyncio.run(self.h.on_text_chat(_update(FakeMsg(bot, "merhaba"), uid=5), ctx))
        asyncio.run(self.h.on_text_chat(_update(FakeMsg(bot, "merhaba"), chat_type="group"), ctx))
        self.assertEqual(called, [])
        self.assertEqual(bot.sent, [])

    def test_cancel_command_runs_while_model_job_is_busy(self) -> None:
        release = threading.Event()
        order: List[str] = []

        def slow_chat(text: str, **kw: Any) -> Any:
            order.append("chat-start")
            release.wait(5)
            order.append("chat-end")
            return {"ok": True, "text": "uzun yanıt"}

        def command(cmd: str, **kw: Any) -> Any:
            order.append(f"cmd:{cmd}")
            release.set()
            return {"ok": True, "text": "iptal menüsü"}

        self._patch("handle_health_chat", slow_chat)
        self._patch("handle_command", command)

        async def scenario() -> None:
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, args=[])
            t = asyncio.ensure_future(self.h.on_text_chat(_update(FakeMsg(bot, "bu soruyu çöz")), ctx))
            await asyncio.sleep(0.2)
            m = FakeMsg(bot, "/iptal")
            await asyncio.wait_for(self.h.on_command(_update(m), ctx), timeout=3)
            await asyncio.wait_for(t, timeout=5)

        asyncio.run(scenario())
        self.assertEqual(order, ["chat-start", "cmd:iptal", "chat-end"])

    def test_second_text_is_queued_with_notice(self) -> None:
        release = threading.Event()
        seen: List[str] = []

        def chat(text: str, **kw: Any) -> Any:
            seen.append(text)
            if text == "birinci":
                release.wait(5)
            return {"ok": True, "text": f"yanıt {text}"}

        self._patch("handle_health_chat", chat)

        async def scenario() -> FakeBot:
            bot = FakeBot()
            ctx = SimpleNamespace(bot=bot, args=[])
            t1 = asyncio.ensure_future(self.h.on_text_chat(_update(FakeMsg(bot, "birinci")), ctx))
            await asyncio.sleep(0.2)
            t2 = asyncio.ensure_future(self.h.on_text_chat(_update(FakeMsg(bot, "ikinci")), ctx))
            await asyncio.sleep(0.2)
            self.assertEqual(seen, ["birinci"])
            release.set()
            await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5)
            return bot

        bot = asyncio.run(scenario())
        self.assertEqual(seen, ["birinci", "ikinci"])
        texts = [s[2] for s in bot.sent]
        self.assertIn(concurrency.BUSY_NOTICE, texts)
        self.assertLess(texts.index(concurrency.BUSY_NOTICE), texts.index("yanıt ikinci"))

    def test_transcript_written(self) -> None:
        self._patch("handle_command", lambda cmd, **kw: {"ok": True, "text": "durum", "intent": "x"})
        bot = FakeBot()
        asyncio.run(self.h.on_command(_update(FakeMsg(bot, "/durum")), SimpleNamespace(bot=bot, args=[])))
        import json

        rows = [json.loads(l) for l in (self.sb.state / "telegram-messages.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["event"] for r in rows[-3:]], ["received", "command", "delivery"])
        self.assertEqual(rows[-3]["request"]["kind"], "command")
        self.assertEqual(rows[-2]["request"]["command"], "durum")
        self.assertEqual(rows[-2]["response"]["meta"]["intent"], "x")
        self.assertEqual(rows[-1]["delivery"]["outcome"], "sent")
        self.assertEqual(rows[-1]["message_id"], 50)

    def test_callback_answer_and_edit(self) -> None:
        self._patch("handle_callback", lambda data, **kw: {"ok": True, "text": "yenilendi", "message": "ok", "edit_message": True})
        bot = FakeBot()
        msg = FakeMsg(bot)
        q = FakeQuery("us:rf:now", msg)
        asyncio.run(self.h.on_callback(_update(msg, query=q), SimpleNamespace(bot=bot, args=[])))
        self.assertEqual(q.answers, ["ok"])
        self.assertEqual(len(q.edits), 1)

    def test_build_application_has_concurrency_and_handlers(self) -> None:
        from tgbot.runtime.ptb_app import build_application

        asyncio.set_event_loop(asyncio.new_event_loop())  # the supervisor does this before building
        app = build_application(self.cfg)
        self.assertTrue(app.concurrent_updates)
        commands = set()
        for group in app.handlers.values():
            for hd in group:
                commands |= set(getattr(hd, "commands", ()) or ())
        self.assertTrue(set(action_router.TIER1_COMMANDS) <= commands)
        self.assertTrue(app.error_handlers)


class SendingTest(unittest.TestCase):
    """19.12.2026: replies and the queued notice were lost silently during connection drops."""

    def setUp(self) -> None:
        from tgbot.runtime import sending

        self.sending = sending
        self._delays = sending.RETRY_DELAYS
        self._ndelays = sending.NOTICE_RETRY_DELAYS
        sending.RETRY_DELAYS = (0.0, 0.0, 0.0)
        sending.NOTICE_RETRY_DELAYS = (0.0,)
        sending.OUTBOX.clear()
        logging.disable(logging.CRITICAL)
        self.sb = H.Sandbox()
        self.delivery = Delivery(
            self.sb.state, register_dev_msg=lambda *a: None, register_agent_msg=lambda *a: None,
            schedule_restart=lambda **k: None, markup=lambda b: ("MARKUP", b) if b else None,
        )

    def tearDown(self) -> None:
        self.sending.RETRY_DELAYS = self._delays
        self.sending.NOTICE_RETRY_DELAYS = self._ndelays
        self.sending.OUTBOX.clear()
        logging.disable(logging.NOTSET)
        self.sb.cleanup()

    @staticmethod
    def _net_error() -> BaseException:
        from telegram.error import NetworkError  # type: ignore

        return NetworkError("httpx.ConnectError: [Errno 11001] getaddrinfo failed")

    def test_transient_error_is_retried(self) -> None:
        bot = FakeBot()
        bot.fail_sends, bot.fail_with = 2, self._net_error()
        msg = FakeMsg(bot, "soru", message_id=813)
        rep = asyncio.run(self.delivery.deliver({"ok": True, "text": "yanıt"}, bot=bot, chat_id=7, reply_to=msg))
        self.assertEqual(len(rep["sent"]), 1)
        self.assertIsNone(rep["parked"])
        self.assertEqual(bot.sent[-1][2], "yanıt")

    def test_rejected_request_is_not_retried(self) -> None:
        from telegram.error import BadRequest  # type: ignore

        calls: List[int] = []

        async def call() -> None:
            calls.append(1)
            raise BadRequest("message is too long")

        with self.assertRaises(BadRequest):
            asyncio.run(self.sending.with_retry(call, "x"))
        self.assertEqual(len(calls), 1)

    def test_lost_reply_is_parked_and_sent_late(self) -> None:
        bot = FakeBot()
        bot.fail_sends, bot.fail_with = 99, self._net_error()
        msg = FakeMsg(bot, "XE 303 projesi ne durumda", message_id=813)
        res = {"ok": True, "text": "XE 303 durumu", "buttons": [[{"text": "A", "callback_data": "x"}]]}
        rep = asyncio.run(self.delivery.deliver(res, bot=bot, chat_id=7, reply_to=msg))
        self.assertEqual(rep["sent"], [])
        self.assertIn(rep["parked"], self.sending.OUTBOX)
        item = self.sending.OUTBOX[rep["parked"]]
        self.assertEqual((item["chat_id"], item["reply_to"], item["chunks"]), (7, 813, ["XE 303 durumu"]))

        # still offline: stays parked
        self.assertEqual(asyncio.run(self.sending.flush_outbox(bot, lambda b: b)), 0)
        self.assertEqual(len(self.sending.OUTBOX), 1)
        # back online: sent once, marked late, as a reply, with its buttons
        bot.fail_sends = 0
        self.assertEqual(asyncio.run(self.sending.flush_outbox(bot, lambda b: ("MARKUP", b))), 1)
        self.assertEqual(len(self.sending.OUTBOX), 0)
        _, chat, text, markup = bot.sent[-1]
        self.assertEqual(chat, 7)
        self.assertTrue(text.startswith(self.sending.LATE_PREFIX) and text.endswith("XE 303 durumu"))
        self.assertEqual(markup[0], "MARKUP")
        self.assertEqual(bot.send_kwargs[-1]["reply_parameters"].message_id, 813)

        import json

        rows = [json.loads(l) for l in (self.sb.state / "telegram-messages.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["delivery"]["outcome"], "parked")

    def test_queued_notice_failure_is_logged_not_fatal(self) -> None:
        from tgbot.runtime.ptb_app import BotHandlers

        h = BotHandlers(self._cfg())
        bot = FakeBot()
        bot.fail_sends, bot.fail_with = 99, self._net_error()

        async def scenario() -> None:
            async with h.gate.work(7):
                waiter = asyncio.ensure_future(h._as_work(7, bot, lambda: asyncio.sleep(0)))
                await asyncio.sleep(0.05)
            await asyncio.wait_for(waiter, timeout=5)

        asyncio.run(scenario())
        import json

        rows = [json.loads(l) for l in (self.sb.state / "telegram-messages.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["event"], "queued_notice")
        self.assertEqual(rows[-1]["delivery"]["outcome"], "failed")

    def _cfg(self) -> Any:
        return {
            "telegram": {"stale_command_minutes": 15},
            "dashboard": {"base_url": "http://127.0.0.1:9"},
            "state_dir": self.sb.state,
            "workspace_root": self.sb.ws,
            "env": {"allowed_user_id_raw": str(H.USER_ID), "bot_token": "000000:TEST"},
        }

    def test_outbox_survives_restart(self) -> None:
        from tgbot.state import store

        store.configure(self.sb.state)
        try:
            key = self.sending.park(7, 813, ["a", "b"], None, "NetworkError")
            store.unconfigure()
            self.sending.OUTBOX.clear()
            store.configure(self.sb.state)
            self.assertEqual(self.sending.OUTBOX[key]["chunks"], ["a", "b"])
        finally:
            self.sending.OUTBOX.clear()
            store.unconfigure()


class LoggingTest(unittest.TestCase):
    def test_rotation_and_redaction(self) -> None:
        d = Path(tempfile.mkdtemp())
        root = logging.getLogger()
        before = list(root.handlers)
        path = logging_setup.attach_file_logger(d, max_bytes=2000, backups=2)
        try:
            lg = logging.getLogger("ake.test.rot")
            lg.setLevel(logging.INFO)
            for i in range(200):
                lg.info("line %d https://api.telegram.org/bot123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ/getUpdates", i)
            self.assertTrue((d / "telegram-bot.log.1").exists())
            self.assertNotIn("ABCDEFGHIJ", path.read_text(encoding="utf-8"))
        finally:
            for h in list(root.handlers):
                if h not in before:
                    root.removeHandler(h)
                    h.close()

    def test_heartbeat_writes(self) -> None:
        with self.assertLogs("ake.telegram.runtime", level="INFO") as cm:
            hb = logging_setup.Heartbeat(lambda: "busy=False", interval=0.05)
            hb.start()
            time.sleep(0.2)
            hb.stop()
        self.assertTrue(any("heartbeat" in m for m in cm.output))


if __name__ == "__main__":
    unittest.main()
