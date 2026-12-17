"""Maintenance notifications. No transport may reach DNS or a socket."""
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from railwatch_bridge import RailWatchBridge
from railwatch_config_contract import NOTIFICATION_CHANNELS, NOTIFICATION_REQUIRED_FIELDS, NOTIFICATION_SECRET_FIELDS
from railwatch_notify import NotificationService
from railwatch_orders import OrderIntent, OrderResult
from scripts.keychain_isolation import isolate_system_keychain

setUpModule = isolate_system_keychain

FIELDS = {
    "server_chan_key": "fake-key", "email_smtp_host": "smtp.invalid", "email_password": "fake-password",
    "email_user": "from@example.invalid", "email_to": "to@example.invalid",
    "wecom_webhook_url": "https://wecom.invalid/test", "bark_server": "https://bark.invalid", "bark_key": "fake-bark",
    "ntfy_topic_url": "https://ntfy.invalid/topic", "ntfy_token": "fake-token",
    "dingtalk_webhook_url": "https://ding.invalid/hook", "dingtalk_secret": "fake-sign",
    "feishu_webhook_url": "https://fei.invalid/hook", "feishu_secret": "fake-sign",
    "pushplus_token": "fake-push", "custom_webhook_url": "https://custom.invalid/hook",
    "custom_webhook_token": "fake-bearer",
}
DESTINATIONS = {
    "server_chan": "https://sctapi.ftqq.com/fake-key.send", "email": "smtp.invalid",
    "wecom_webhook": "https://wecom.invalid/test", "bark": "https://bark.invalid/push",
    "ntfy": "https://ntfy.invalid/", "dingtalk": "https://ding.invalid/hook",
    "feishu": "https://fei.invalid/hook", "pushplus": "https://www.pushplus.plus/send",
    "custom_webhook": "https://custom.invalid/hook",
}


def drain(service):
    for executor in service._executors.values():
        executor.submit(lambda: None).result(timeout=3)


class NotificationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / "railwatch-12306"
        for name in ("socket.getaddrinfo", "socket.socket.connect"):
            blocked = self.enterContext(patch(name, side_effect=AssertionError("external network")))
            self.addCleanup(blocked.assert_not_called)
        self.release = threading.Event()
        self.entered = threading.Event()

    def bridge(self, **kwargs):
        bridge = RailWatchBridge(str(self.directory), **kwargs)
        self.addCleanup(bridge.notification_service.close)
        self.addCleanup(self.release.set)
        return bridge

    def test_nine_routes(self):
        self.assertEqual(set(DESTINATIONS), set(NOTIFICATION_CHANNELS))
        for channel, destination in DESTINATIONS.items():
            with self.subTest(channel=channel), patch("railwatch_notify._PUSH_OPENER.open") as http, \
                    patch("railwatch_notify.smtplib.SMTP_SSL") as smtp:
                response = http.return_value.__enter__.return_value
                response.status = 204
                response.read.return_value = b'{"errcode":0,"id":"ok","code":0}'
                if channel in ("bark", "pushplus"):
                    response.read.return_value = b'{"code":200}'
                bridge = self.bridge()
                enabled = {f"{name}_enabled": name == channel for name in NOTIFICATION_CHANNELS}
                bridge.save_preferences(notification_settings={**FIELDS, **enabled, "event_channels": {"payment": [channel], "hit": []}})
                service = bridge.notification_service
                def route(event, key):
                    status = service.enqueue("title", "body", event_type=event, event_key=key)
                    drain(service)
                    return status[channel]["status"]
                self.assertEqual(route("hit", "filtered"), "disabled")
                self.assertEqual(route("payment", "one"), "queued")
                self.assertEqual(service.status()[channel]["status"], "success")
                self.assertEqual(route("payment", "one"), "duplicate")
                self.assertEqual(bridge.test_notification()[channel]["status"], "success")
                if channel == "email":
                    self.assertEqual(smtp.call_count, 2)
                    self.assertTrue(all(call.args[0] == destination for call in smtp.call_args_list))
                    sent = smtp.return_value.__enter__.return_value.sendmail.call_args_list
                    self.assertEqual([c.args[1] for c in sent], [[FIELDS["email_to"]]] * 2)
                else:
                    self.assertEqual(http.call_count, 2)
                    first, test = [c.args[0] for c in http.call_args_list]
                    self.assertEqual(first.full_url.split("?")[0], destination)
                    self.assertEqual(test.full_url.split("?")[0], destination)
                    self.assertNotIn(b"body", test.data if channel != "bark" else json.loads(test.data)["body"].encode())
                    for request in (first, test):
                        self.assertNotIn(b"fake-password", request.data)
                        self.assertNotIn(b"passenger", request.data)
                bridge.save_preferences(notification_settings={f"{channel}_enabled": False})
                self.assertEqual(route("payment", "off"), "disabled")
                self.assertEqual(bridge.test_notification()[channel]["status"], "disabled")
                secret = next(k for k in NOTIFICATION_REQUIRED_FIELDS[channel] if k in NOTIFICATION_SECRET_FIELDS)
                bridge.save_preferences(notification_settings={f"{channel}_enabled": True, secret: None})
                self.assertEqual(route("payment", "missing"), "not_configured")
                self.assertEqual(bridge.test_notification()[channel]["status"], "not_configured")
                self.assertEqual(http.call_count + smtp.call_count, 2)
                self.assertNotIn("fake-", json.dumps(bridge.load_preferences()))

    def test_event_type_and_active_test_have_distinct_keys(self):
        service = NotificationService({"server_chan_enabled": True, "server_chan_key": "fake"})
        self.addCleanup(service.close)
        service._send_server_chan = Mock(side_effect=TimeoutError("fake"))
        for event in ["payment", "payment", "verification", "verification"]:
            service.enqueue("title", "message", event_type=event, event_key="same")
            drain(service)
        self.assertEqual(service._send_server_chan.call_count, 2)
        self.assertEqual(service.status()["server_chan"]["status"], "unknown")
        for key in ("same", "same", "other"):
            service.test_notification(key)
        self.assertEqual(service._send_server_chan.call_count, 4)

    def test_inflight_result_and_queued_work_are_discarded_on_revoke(self):
        bridge = self.bridge()
        bridge.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})
        service = bridge.notification_service
        service._send_server_chan = Mock(side_effect=lambda *_: self.entered.set() or self.release.wait(5))
        for key in ("a", "b"):
            service.enqueue("title", "message", event_type="hit", event_key=key)
        self.assertTrue(self.entered.wait(2))
        bridge.save_preferences(notification_settings={"server_chan_enabled": False})
        self.release.set()
        drain(service)
        self.assertEqual(service._send_server_chan.call_count, 1)
        self.assertNotEqual(service.status().get("server_chan", {}).get("status"), "success")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_dpapi_only_for_one_selected_channel(self):
        self.bridge().save_preferences(notification_settings={**FIELDS, "server_chan_enabled": True})
        import win32crypt
        with patch.object(win32crypt, "CryptUnprotectData", wraps=win32crypt.CryptUnprotectData) as decrypt:
            bridge = self.bridge()
            with patch.object(bridge, "_start_connectivity_probe"):
                bridge.get_runtime_info(probe=False)
            bridge.notification_status()
            bridge.save_preferences(theme="light", notification_settings={"sound_loop": False})
            bridge.load_preferences()
            decrypt.assert_not_called()
            service = bridge.notification_service
            self.assertNotIn("fake-", json.dumps(service.settings))
            service._send_server_chan = Mock(return_value=True)
            bridge.test_notification()
            self.assertEqual(decrypt.call_count, 1)
            service._send_server_chan.assert_called_once()
            self.assertNotIn("fake-", json.dumps(service.settings))

    def test_order_snapshot_and_urgent_claim_survive_restart(self):
        intent = OrderIntent("regular", "G1", "2026-10-20", "北京南", "上海虹桥", "二等座", ("测试",))
        result = OrderResult("pending_payment", order_id="SYNTHETIC", evidence={"matched": True})
        bridge = self.bridge()
        bridge.order_journal.begin("run", intent, {})
        bridge.order_journal.record(intent, result)
        since = bridge.order_journal.pending_payment_since(intent.intent_id)
        bridge.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})
        sender = Mock(side_effect=TimeoutError())
        for current in (bridge, None):
            current = current or self.bridge()
            service = current.notification_service
            service._send_server_chan = sender
            for _ in range(2):
                current._handle_order(intent, result)
                current._maybe_remind_pending_payment(intent, result, 3600)
                drain(service)
            self.assertTrue(current.order_journal.pending())
            self.assertEqual(since, current.order_journal.pending_payment_since(intent.intent_id))
        self.assertEqual(sender.call_count, 2)

    def test_delayed_reply_after_shutdown_cannot_log_or_replace_status(self):
        bridge = self.bridge()
        bridge.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})
        service = bridge.notification_service

        def delayed(*_):
            self.entered.set()
            self.release.wait(5)
            service.log("late delivery")
            return True

        service._send_server_chan = Mock(side_effect=delayed)
        with ThreadPoolExecutor(1) as pool:
            sending = pool.submit(bridge.test_notification)
            try:
                self.assertTrue(self.entered.wait(2))
                self.assertTrue(bridge.prepare_shutdown("quit")["ready"])
                bridge.cancel_shutdown()
            finally:
                self.release.set()
            self.assertEqual(sending.result(3)["server_chan"]["status"], "cancelled")
        self.assertNotIn("late delivery", str(bridge.log_entries))
        self.assertEqual(service.status()["server_chan"]["status"], "cancelled")

    def test_runtime_test_ids_and_stale_command_generation(self):
        from railwatch_runtime import RailWatchRuntime
        bridge = self.bridge()
        bridge.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})
        sender = bridge.notification_service._send_server_chan = Mock(return_value=True)
        responses = []
        runtime = RailWatchRuntime(bridge=bridge, writer=responses.append, max_workers=1)
        self.addCleanup(runtime.shutdown)

        def submit(key):
            return runtime.handle_line(json.dumps({"id": key, "command": "testNotification"}))

        for key in ("test-1", "test-1", "test-2"):
            submit(key).result(3)
        self.assertEqual(sender.call_count, 2)
        runtime._executor.submit(self.release.wait, 4)
        waiting = submit("stale")
        try:
            bridge.save_preferences(notification_settings={"server_chan_key": "new"})
        finally:
            self.release.set()
        waiting.result(3)
        self.assertEqual(responses[-1]["result"]["server_chan"]["status"], "cancelled")
        self.assertEqual(sender.call_count, 2)

    def test_transport_refusal_and_local_alert_are_independent(self):
        events = []
        bridge = self.bridge(event_callback=events.append)
        bridge.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})

        def blocked(*_):
            self.entered.set()
            self.release.wait(3)
            raise PermissionError("sensitive value")

        service = bridge.notification_service
        service._credentials = blocked
        service._send_server_chan = Mock()
        bridge._handle_human_action({"title": "verify", "message": "offline"})
        self.assertTrue(self.entered.wait(1))
        self.assertEqual([e["event"] for e in events].count("humanAction"), 1)
        self.release.set()
        drain(service)
        self.assertEqual(bridge.notification_status()["server_chan"]["status"], "denied")
        service._send_server_chan.assert_not_called()
        self.assertNotIn("sensitive value", json.dumps(events))

    def test_shutdown_invalidates_jobs_before_waiting_for_an_accepted_test(self):
        from railwatch_runtime import RailWatchRuntime
        bridge = self.bridge()
        bridge.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})
        sender = bridge.notification_service._send_server_chan = Mock(return_value=True)
        runtime = RailWatchRuntime(bridge=bridge, writer=lambda _: None, max_workers=1)
        self.addCleanup(runtime.shutdown)
        runtime._executor.submit(self.release.wait, 5)
        waiting = runtime.handle_line(json.dumps({"id": "test", "command": "testNotification"}))
        real_wait = runtime._guard.wait

        def drain_wait(*args):
            self.entered.set()
            return real_wait(*args)

        with patch.object(runtime._guard, "wait", side_effect=drain_wait):
            prepare = runtime.handle_line(json.dumps({"id": "quit", "command": "prepareShutdown",
                                                       "payload": {"purpose": "quit"}}))
            try:
                self.assertTrue(self.entered.wait(3))
            finally:
                self.release.set()
            waiting.result(3)
            prepare.result(3)
        sender.assert_not_called()

    def test_hit_identity_uses_effective_state_instead_of_presentation_text(self):
        events = []
        bridge = self.bridge(event_callback=events.append)
        bridge.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})
        sender = bridge.notification_service._send_server_chan = Mock(return_value=True)
        for title, status in (("命中", "有"), ("重复观察", "有"), ("重复观察", "候补")):
            bridge._handle_hit({"train_code": "G1", "seat_type": "二等座", "title": title, "status": status})
        drain(bridge.notification_service)
        self.assertEqual([call.args[0] for call in sender.call_args_list], ["命中", "重复观察"])
        ids = [e["payload"]["event_id"] for e in events if e["event"] == "notify"]
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[0], ids[2])

    def test_replaying_a_claimed_order_never_prompts_for_credentials(self):
        intent = OrderIntent("regular", "G1", "2026-10-20", "北京南", "上海虹桥", "二等座", ("测试",))
        result = OrderResult("pending_payment", order_id="SYNTHETIC", evidence={"matched": True})
        original = self.bridge()
        original.order_journal.begin("run", intent, {})
        original.order_journal.record(intent, result)
        revision = original.order_journal.pending()["order_revision"]
        original.save_preferences(notification_settings={"server_chan_enabled": True, "server_chan_key": "fake"})
        self.assertTrue(original.order_journal.claim_notification(intent.intent_id, "pending_payment",
                                                                 "payment", "server_chan"))
        restored = self.bridge()
        service = restored.notification_service
        service._credentials = Mock(side_effect=PermissionError("denied"))
        restored._handle_order(intent, result)
        drain(service)
        service._credentials.assert_not_called()
        self.assertEqual(restored.order_journal.pending()["order_revision"], revision)
