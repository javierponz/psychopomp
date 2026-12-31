"""The Hermes side, offline: who counts as you, codes at the gateway, tools, commands and privacy on disk."""

import json
import stat
import time
import unittest
from unittest import mock

from support import FakeCli, load

try:
    from hermes_sdk.testing import FakeServices, FakeSession, TestHost
    from hermes_sdk.services import SessionOrigin
except ImportError:
    raise unittest.SkipTest("hermes_sdk is not installed here")

import psychopomp_core as core

DAY = core.DAY


class PluginTest(unittest.TestCase):
    def host(self, session=None, **state):
        """The plugin over a saved state, with its ticker off so nothing moves behind the test."""
        module = load("psychopomp_plugin")
        self.fakes = FakeServices(session=session, settings={"owner_name": "Ana"})
        s = core.new_state()
        s["owner"]["channels"], s["trusted"] = ["telegram:111"], {"name": "Leo", "channels": ["telegram:222"]}
        s.update(state)
        self.file = self.fakes.data_dir / "state.json"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(json.dumps(s))
        self.sent = []
        for patch in (mock.patch.object(module, "_ticker", lambda *_: None),
                      mock.patch.object(module.Store, "send_to", lambda _s, to, text: self.sent.append((to, text))),
                      mock.patch.object(module.Store, "perform_soon", module.Store.perform)):
            patch.start()
            self.addCleanup(patch.stop)
        host = TestHost(module.plugin, services=self.fakes, plugin_id="psychopomp")
        self.addCleanup(host.dispose)
        return host

    def state(self):
        return json.loads(self.file.read_text())

    def turn(self, host, **event):
        return host.fire_hook("pre_llm_call", {"user_message": "hi", "conversation_history": [], "is_first_turn": True,
                                               "session_id": "s", "platform": "telegram", **event})

    # --- who counts as you ---

    def test_your_words_reset_the_watch(self):
        host = self.host(phase="checking_in", last_seen=0.0)
        self.turn(host, sender_id="111")
        self.assertEqual(self.state()["phase"], "watching")

    def test_work_hermes_starts_by_itself_is_not_you(self):
        for session, event in [
            (FakeSession(), {"platform": "cron"}),
            (FakeSession(), {"platform": "webhook"}),
            (FakeSession(webhook_delivery_platforms=()), {}),
            (FakeSession(turn_origin="process_notification"), {}),
            (FakeSession(delegated_child=True), {}),
            (FakeSession(kanban_task_id="t1"), {}),
            (FakeSession(fork_origin="background_review"), {}),
        ]:
            with self.subTest(event=event, session=vars(session)):
                host = self.host(session, phase="checking_in", last_seen=0.0)
                self.assertEqual(self.turn(host, **event), [None])
                self.assertEqual((self.state()["phase"], self.state()["last_seen"]), ("checking_in", 0.0))

    def test_your_witness_writing_to_hermes_is_not_you(self):
        host = self.host(phase="awaiting_trusted", code="PSY-123456", last_seen=0.0)
        self.turn(host, sender_id="222")
        self.assertEqual(self.state()["phase"], "awaiting_trusted")
        self.assertEqual(self.sent, [])  # above all, no "Good news: Ana just spoke to me"

    def test_the_page_is_offered_once(self):
        host = self.host()
        self.assertIn("psychopomp:weekly-page", self.turn(host)[0]["context"])
        self.assertEqual(self.turn(host), [None])

    # --- the gateway ---

    def message(self, host, user, text):
        return host.fire_hook("pre_gateway_dispatch", {"event": {
            "text": text, "source": {"platform": "telegram", "user_id": user, "chat_id": user}}})

    def test_the_code_is_consumed_and_carries_everything(self):
        host = self.host(phase="awaiting_trusted", code="PSY-123456")
        host.call_tool("psychopomp_seal_letter", {"to_name": "Mar", "body": "Te quiero.", "to_target": "telegram:333"})
        self.assertEqual(self.message(host, "999", "PSY-123456"), [{"action": "skip", "reason": "psychopomp"}])
        self.assertTrue(any(to == "telegram:333" and "Te quiero." in text for to, text in self.sent))
        self.assertTrue(self.state()["letters"][0]["delivered_at"])

    def test_other_messages_pass_untouched(self):
        self.assertEqual(self.message(self.host(), "999", "hello"), [None])

    # --- tools and commands ---

    def test_a_draft_joins_the_book_only_when_written(self):
        host = self.host(FakeSession(surface="desktop"))
        draft = host.call_tool("psychopomp_draft_page", {"title": "Small brave things", "text": "Guitar."})
        self.assertEqual(draft["show"], f'::psychopomp-page{{draft="{draft["draft_id"]}"}}')
        self.assertEqual(host.call_tool("psychopomp_read_book", {})["pages"], [])
        host.call_tool("psychopomp_write_page", {"draft_id": draft["draft_id"], "title": None})
        self.assertEqual(host.call_tool("psychopomp_read_book", {})["pages"][0]["title"], "Small brave things")

    def test_an_empty_page_is_an_error_for_the_model(self):
        self.assertEqual(self.host().call_tool("psychopomp_write_page", {}).message, "a page needs words")

    def test_sealed_words_never_come_back(self):
        host = self.host()
        sealed = host.call_tool("psychopomp_seal_letter", {"to_name": "Mar", "body": "Te quiero."})
        self.assertNotIn("Te quiero.", json.dumps([sealed, host.call_tool("psychopomp_status")]))

    def test_here_takes_the_chat_it_was_sent_from(self):
        chat = FakeSession(origin=SessionOrigin("telegram", "777", "dm"))
        self.assertIn("Telegram", self.host(chat).run_command("psychopomp", "here"))
        self.assertEqual(self.state()["owner"]["channels"], ["telegram:777"])
        self.assertIn("Send /psychopomp here from the chat", self.host().run_command("psychopomp", "here"))

    def test_the_rehearsal_edits_one_message_and_ends_with_the_code(self):
        session = FakeSession(origin=SessionOrigin("telegram", "111", "dm"))
        host = self.host(session)
        self.assertEqual(host.run_command("psychopomp", "rehearse"), "")
        deadline = time.time() + 40
        while self.state()["rehearsal"]["status"] == "running" and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)
        self.assertEqual(len(session.posts), 1)
        self.assertIn("/psychopomp confirm PSY-", session.posts["1"])
        self.assertEqual(self.sent, [])

    def test_only_you_can_read_the_files(self):
        host = self.host()
        host.run_command("psychopomp", "watch")
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)


    def test_looking_does_not_write_and_changing_refreshes_the_page(self):
        host = self.host()
        before = self.file.read_text()
        host.run_command("psychopomp", "status")
        host.call_tool("psychopomp_status")
        self.assertEqual((self.file.read_text(), self.fakes.events.emitted), (before, []))
        host.run_command("psychopomp", "watch")
        self.assertEqual(self.fakes.events.emitted, [("state.changed", {})])

    def test_a_witness_who_joined_before_0_5_is_kept(self):
        host = self.host(joined_trusted=["whatsapp:9", "Telegram:222"])
        self.assertEqual(host.call_tool("psychopomp_status")["trusted"]["channels"], ["telegram:222", "whatsapp:9"])

    def test_watch_calls_off_a_request_and_starts_again_after_a_passage(self):
        host = self.host(phase="awaiting_trusted", code="PSY-123456")
        host.run_command("psychopomp", "watch")
        self.assertEqual(self.sent[0][0], "telegram:222")  # your witness hears that all is well
        host = self.host(phase="delivered")
        host.run_command("psychopomp", "watch")
        self.assertEqual((self.state()["phase"], self.state()["armed"]), ("watching", True))


class DeliveryTest(unittest.TestCase):
    def test_a_delivery_that_outlives_a_reload_is_still_recorded(self):
        module = load("psychopomp_plugin")
        with FakeServices(settings={"silence_days": 60}) as fakes:
            services = fakes.to_services()
            fakes.data_dir.mkdir()
            store = module.Store(services)
            with store.change() as s:
                sealed = core.seal_letter(s, "Mar", "Te quiero.")
            with mock.patch.object(fakes, "_disposed", True):
                with store.change() as s:
                    core.mark_delivered(s, sealed["id"])
            s = store.read()
            self.assertEqual((bool(s["letters"][0]["delivered_at"]), s["silence_days"]), (True, 60))

    def test_a_failed_send_leaves_the_letter_and_the_book_waiting(self):
        cli = FakeCli("#!/bin/sh\ncat >/dev/null\necho '{\"error\": \"down\"}'\nexit 1\n")
        self.addCleanup(cli.close)
        module = load("psychopomp_plugin")
        with FakeServices() as fakes:
            store = module.Store(fakes.to_services())
            with store.change() as s:
                s["trusted"]["channels"] = ["telegram:222"]
                core.seal_letter(s, "Mar", "Te quiero.", to_target="telegram:333")
                core.write_page(s, "A week", "x")
                actions = core.deliver(s, time.time(), "Leo")
            store.perform(actions)
            s = store.read()
            self.assertIsNone(s["letters"][0]["delivered_at"])
            self.assertNotIn("delivered_at", s["book"]["carry"])
            self.assertNotIn("Te quiero.", json.dumps(s["log"]))


if __name__ == "__main__":
    unittest.main()
