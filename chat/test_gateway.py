"""Private-message and delivery behavior using synthetic events and fake services."""
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gateway
import recovery
from store import Store
from transports import RateLimit, Slack, Telegram


HASH = "c" * 40


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "chat.sqlite3")
        # No client is constructed; all traffic is synthetic.
        self.slack = Slack.__new__(Slack)
        self.slack.store, self.slack.users = self.store, {"UTEST"}
        self.telegram = Telegram(None, {"100001"}, self.store)
        self.adapters = {"slack": self.slack, "telegram": self.telegram}

    def slack_event(self, **fields):
        event = {"type": "message", "channel_type": "im", "channel": "DTEST",
                 "text": "Find a film", "user": "UTEST"}
        event.update(fields)
        return {"type": "event_callback", "event_id": "EvLocal", "event": event}

    def telegram_event(self, chat="private", user=100001):
        return {"update_id": 25, "message": {"chat": {"type": chat, "id": user},
                "from": {"id": user, "is_bot": False}, "text": "Find a film"}}

    def test_slack_accepts_only_authorized_human_ims_and_deduplicates(self):
        for event in (self.slack_event(user="UOTHER"), self.slack_event(channel_type="channel"),
                      self.slack_event(channel="GTEST"), self.slack_event(bot_id="BTEST"),
                      self.slack_event(subtype="message_changed")):
            self.slack.accept(event)
        self.assertIsNone(self.store.next_message())
        self.slack.accept(self.slack_event())
        self.slack.accept(self.slack_event())
        row = self.store.next_message()
        self.assertEqual(row[:2], ("slack/EvLocal", "slack:UTEST"))
        self.store.finish_message(*row[:2], None)
        self.assertIsNone(self.store.next_message())

    def test_telegram_poll_and_separate_requester(self):
        self.telegram.accept(self.telegram_event("supergroup"))
        self.telegram.accept(self.telegram_event(user=999999))
        self.assertIsNone(self.store.next_message())
        with patch.object(self.telegram, "call", return_value=[self.telegram_event()]) as call:
            self.telegram.poll()
            self.assertEqual(call.call_args.args[0], "getUpdates")
        self.assertEqual(self.store.cursor(), 26)
        self.slack.accept(self.slack_event())
        self.assertEqual(set(self.store.owners()), {"slack:UTEST", "telegram:100001"})

    @unittest.skipUnless(importlib.util.find_spec("slack_sdk"), "Slack SDK is provided by the gateway image")
    def test_real_slack_sdk_constructs_acks_and_posts_with_fake_transport(self):
        from slack_sdk.socket_mode.request import SocketModeRequest
        slack = Slack("fixture-bot-token", "fixture-app-token", {"UTEST"}, self.store)
        try:
            with patch.object(slack.socket, "connect"), patch.object(slack.socket, "send_socket_mode_response") as ack:
                slack.start()
                envelope = SocketModeRequest(type="events_api", envelope_id="fixture", payload=self.slack_event())
                for listener in slack.socket.socket_mode_request_listeners:
                    listener(slack.socket, envelope)
                self.assertEqual(ack.call_args.args[0].envelope_id, "fixture")
            self.assertEqual(self.store.next_message()[1], "slack:UTEST")
            with patch.object(slack.api, "api_call", return_value={"ok": True}) as api:
                slack.send("DTEST", "Film ready")
                self.assertEqual(api.call_args.args[0], "chat.postMessage")
                self.assertEqual(api.call_args.kwargs["json"]["channel"], "DTEST")
        finally:
            slack.socket.close()

    def test_telegram_poll_and_send_with_fake_http_response(self):
        telegram = Telegram("fixture-token", {"100001"}, self.store)
        calls = []
        def urlopen(req, timeout):
            operation = req.full_url.rsplit("/", 1)[-1]
            calls.append((operation, json.loads(req.data), timeout))
            result = [self.telegram_event()] if operation == "getUpdates" else {"message_id": 1}
            return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())
        with patch("transports.request.urlopen", side_effect=urlopen):
            telegram.poll()
            telegram.send("100001", "Film ready")
        self.assertEqual(self.store.next_message()[1], "telegram:100001")
        self.assertEqual(calls[0], ("getUpdates", {"offset": 0, "allowed_updates": ["message"], "limit": 25, "timeout": 20}, 30))
        self.assertEqual(calls[1][1]["chat_id"], "100001")
        self.assertEqual(calls[1][1]["text"], "Film ready")

    def test_missing_subtitles_and_eventual_index_are_reported_once(self):
        self.slack.accept(self.slack_event())
        owner, title = "slack:UTEST", "An Open Film"
        job = {"id": HASH, "title": title, "state": "published", "subtitles": ["en"], "jellyfin": "awaiting_index"}
        with patch("store.time.time", return_value=1000):
            self.store.discover(owner, [job])
            self.store.observe(owner, job, ["en", "pl"])
            _, _, _, body = self.store.claim_delivery()
            self.assertIn("your library folder", body)
            self.assertIn("Missing requested subtitles: pl.", body)
            self.assertIn("has not indexed", body)
            self.assertEqual(self.store.discover(owner, [job]), [])
        job["jellyfin"] = "indexed"
        with patch("store.time.time", return_value=1061):
            self.assertEqual(self.store.discover(owner, [job]), [HASH])
            self.store.observe(owner, job, ["en", "pl"])
            self.store.observe(owner, job, ["en", "pl"])
            self.assertIn("has indexed", self.store.claim_delivery()[3])
            self.assertIsNone(self.store.claim_delivery())
            self.assertEqual(self.store.discover(owner, [job]), [])

    def test_gateway_credentials_do_not_enter_child_environment(self):
        with patch.dict(os.environ, {"SLACK_APP_TOKEN": "fixture", "TELEGRAM_BOT_TOKEN": "fixture",
                                     "SOME_OTHER_SECRET": "fixture", "QUENTIN_MODEL": "local"}):
            env = gateway.agent_environment("slack:UTEST", [{"id": HASH, "title": "Open Movie"}])
        self.assertFalse({"SLACK_APP_TOKEN", "TELEGRAM_BOT_TOKEN", "SOME_OTHER_SECRET"} & env.keys())
        self.assertEqual(env["QUENTIN_REQUESTER"], "slack:UTEST")
        self.assertEqual(json.loads(env["QUENTIN_RECENT_JOBS"])[0]["id"], HASH)

    def test_agent_called_with_authenticated_identity_then_reply_delivered_once(self):
        self.telegram.accept(self.telegram_event())
        with patch.object(gateway, "owned_jobs", return_value=[]), \
             patch.object(gateway, "run_agent", return_value="Receipt") as agent, \
             patch.object(self.telegram, "send") as send:
            gateway.process_message(self.store, self.adapters)
            self.assertEqual(agent.call_args.args, ("telegram:100001", "Find a film", []))
            self.assertIn("QUENTIN_RECEIPT_PATH", agent.call_args.kwargs)
            gateway.deliver(self.store, self.adapters)
            gateway.deliver(self.store, self.adapters)
            send.assert_called_once_with("100001", "Receipt")

    def test_own_job_lifecycle_and_deduplication_across_restart(self):
        self.slack.accept(self.slack_event())
        owner = "slack:UTEST"
        states = ["transcoding", "transcoding", "failed", "transcoding", "published"]
        expected = ["being transcoded", None, "could not", "being transcoded", "published"]
        for state, expected_text in zip(states, expected):
            record = {"id": HASH, "state": state, "title": "An Open Film"}
            visited = []
            def lookup(requester, route):
                self.assertEqual(requester, owner)
                visited.append(route)
                return {"jobs": [record]} if route == "/jobs" else record
            with patch.object(gateway, "broker_get", side_effect=lookup):
                gateway.observe_owner(owner, self.store)
            self.assertEqual(visited, ["/jobs", "/status/" + HASH])
            with patch.object(self.slack, "send") as send:
                self.assertEqual(gateway.deliver(self.store, self.adapters), bool(expected_text))
                if expected_text:
                    self.assertIn(expected_text, send.call_args.args[1])
            self.store = Store(self.store.path)

    def test_timeout_not_blindly_retried_and_removed_user_is_skipped(self):
        self.slack.accept(self.slack_event())
        self.store.finish_message("slack/EvLocal", "slack:UTEST", "Reply")
        with patch.object(self.slack, "send", side_effect=TimeoutError) as send:
            gateway.deliver(self.store, self.adapters)
            gateway.deliver(self.store, self.adapters)
            self.assertEqual(send.call_count, 1)
        self.slack.accept({**self.slack_event(), "event_id": "EvNext"})
        self.slack.users = set()
        with patch.object(gateway, "run_agent") as agent:
            gateway.process_message(self.store, self.adapters)
            agent.assert_not_called()

    def record_initial_request(self, root=HASH):
        owner, title = "slack:UTEST", "Open Film (2025)"
        event = "slack/receipt-" + root
        self.store.receive(event, owner, "DTEST", "Find the director's cut with German audio")
        self.store.finish_message(event, owner, "queued", source={"id": root, "title": title}, languages="de,en")
        return {"id": root, "state": "failed", "title": title, "error_code": "source_media"}

    def test_recovery_requires_owned_trusted_receipt_and_typed_source_failure(self):
        for number, (state, code) in enumerate([("waiting_vpn", None), ("failed", "storage"),
                                                 ("failed", "source_unavailable"), ("failed", None)], 1):
            item = self.record_initial_request(root=f"{number:040x}")
            recovery.plan(self.store, "slack:UTEST", {**item, "state": state, "error_code": code})
            self.assertIsNone(recovery.next_attempt(self.store))
        item = self.record_initial_request(root="9" * 40)
        recovery.plan(self.store, "telegram:100001", item)
        recovery.plan(self.store, "slack:UTEST", {**item, "id": "e" * 40})
        self.assertIsNone(recovery.next_attempt(self.store))

    def test_malformed_alternate_and_same_hash_stopped(self):
        item = self.record_initial_request()
        owner = "slack:UTEST"
        for title, h in [("Different Film", "d" * 40), (item["title"], HASH)]:
            with self.assertRaises(ValueError):
                recovery.validate_candidate(json.dumps({"title": title, "magnet": "magnet:?xt=urn:btih:" + h}),
                                            item["title"], {HASH})
        recovery.plan(self.store, owner, item)
        with patch.object(gateway, "broker_get", return_value=item), \
             patch.object(gateway, "owned_jobs", return_value=[item]), \
             patch.object(gateway, "run_agent", return_value="invalid"), \
             patch.object(gateway, "broker_request") as post:
            self.assertTrue(gateway.process_recovery(self.store, self.adapters))
            self.assertFalse(gateway.process_recovery(self.store, self.adapters))
            post.assert_not_called()

    def test_bounded_alternates_and_reconciliation_after_interrupted_submit(self):
        owner, first, second = "slack:UTEST", "a" * 40, "b" * 40
        root = self.record_initial_request()
        library = {HASH: root}
        calls, posted = [], []
        def select(who, prompt, recent, **kwargs):
            self.assertEqual(who, owner)
            self.assertEqual(kwargs["QUENTIN_RECOVERY_MODE"], "select")
            self.assertEqual(kwargs["QUENTIN_RECOVERY_TITLE"], root["title"])
            self.assertEqual(kwargs["QUENTIN_SUBTITLE_LANGUAGES"], "de,en")
            self.assertIn("director's cut with German audio", prompt)
            self.assertIn(HASH, prompt)
            if calls:
                self.assertIn(first, prompt)
            calls.append(prompt)
            h = (first, second)[len(calls) - 1]
            return json.dumps({"magnet": "magnet:?xt=urn:btih:" + h, "title": root["title"]})
        def get(who, path):
            self.assertEqual(who, owner)
            h = path.removeprefix("/status/")
            if h not in library:
                raise gateway.BrokerError(404)
            return library[h]
        def post(who, method, path, candidate):
            self.assertEqual((who, method, path), (owner, "POST", "/submit"))
            h = candidate["magnet"].split(":")[-1]
            library[h] = {"id": h, "title": root["title"], "state": "queued"}
            posted.append(h)
            if h == first:
                raise TimeoutError("simulated lost acknowledgement")
            return {"id": h, "state": "queued"}
        with patch.object(gateway, "broker_get", side_effect=get), \
             patch.object(gateway, "owned_jobs", side_effect=lambda who: list(library.values())), \
             patch.object(gateway, "broker_request", side_effect=post), \
             patch.object(gateway, "run_agent", side_effect=select):
            recovery.plan(self.store, owner, root)
            self.assertTrue(gateway.process_recovery(self.store, self.adapters))
            self.assertTrue(gateway.process_recovery(self.store, self.adapters))
            self.store = Store(self.store.path)
            with self.store.db() as db:
                db.execute("UPDATE alternates SET after=0")
            self.assertTrue(gateway.process_recovery(self.store, self.adapters))
            library[first].update(state="failed", error_code="source_media")
            recovery.plan(self.store, owner, library[first])
            self.assertTrue(gateway.process_recovery(self.store, self.adapters))
            self.assertTrue(gateway.process_recovery(self.store, self.adapters))
            library[second].update(state="failed", error_code="source_media")
            for record in library.values():
                recovery.plan(self.store, owner, record)
            self.assertFalse(gateway.process_recovery(self.store, self.adapters))
        self.assertEqual(posted, [first, second])
        self.assertEqual(len(calls), 2)
        self.assertEqual(root, library[HASH])
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT request FROM origins").fetchone()[0], "")

    def test_confirmed_rate_limited_send_is_scheduled(self):
        self.slack.accept(self.slack_event())
        self.store.finish_message("slack/EvLocal", "slack:UTEST", "Reply")
        with patch.object(self.slack, "send", side_effect=RateLimit(5)):
            self.assertTrue(gateway.deliver(self.store, self.adapters))
        self.assertFalse(gateway.deliver(self.store, self.adapters))
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT status FROM outbox").fetchone()[0], "pending")


if __name__ == "__main__":
    unittest.main()
