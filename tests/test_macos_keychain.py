"""macOS notification secrets: read on authorized dispatch, verify rotations before committing."""
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from railwatch_bridge import RailWatchBridge
from railwatch_config_contract import NOTIFICATION_FIELDS, NOTIFICATION_SECRET_FIELDS
from railwatch_preferences import (
    KEYCHAIN_ACCOUNT,
    KEYCHAIN_SERVICE,
    MacSecretStore,
    keychain_access_denied,
    protect_local_secret,
    unprotect_local_secret,
)
from railwatch_rehearsal_checks import check_alerts
from scripts.keychain_isolation import in_memory_keychain, isolate_system_keychain

setUpModule = isolate_system_keychain


def every_secret():
    """A value for each secret of the channel table, so a channel added later is covered without editing the tests."""
    return {field: f"https://secret-{field}.example/hook" if NOTIFICATION_FIELDS[field].get("type") == "url"
            else f"secret-{field}" for field in NOTIFICATION_SECRET_FIELDS}


class NotFound(Exception):
    """Same class name as keyring's macOS api.NotFound."""


class KeyringLocked(Exception):
    """Same class name as keyring.errors.KeyringLocked."""


class FakeBackend:
    def __init__(self):
        self.items = {}
        self.calls = []

    def get_password(self, service, account):
        self.calls.append(("get", service, account))
        return self.items.get((service, account))

    def set_password(self, service, account, value):
        self.calls.append(("set", service, account))
        self.items[(service, account)] = value

    def delete_password(self, service, account):
        self.calls.append(("delete", service, account))
        if (service, account) not in self.items:
            try:
                raise NotFound("item not found")
            except NotFound as cause:
                raise RuntimeError("Can't delete password in keychain") from cause
        del self.items[(service, account)]


class FakeStore(MacSecretStore):
    """Use the real version selection with an in-memory backend and a controllable prompt."""

    def __init__(self, values=None, read_error=None):
        super().__init__(backend=FakeBackend())
        if values:
            super().write_all(values)
        self.read_error = read_error
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.calls = []

    def read_all(self, version=""):
        self.calls.append("read_all")
        self.entered.set()
        self.release.wait(5)
        if self.read_error:
            raise self.read_error
        return super().read_all(version)

    def write_all(self, secrets, version=""):
        self.calls.append("write_all")
        super().write_all(secrets, version)

    def delete(self, version=None):
        self.calls.append("delete")
        super().delete(version)


class MacSecretStoreTests(unittest.TestCase):
    def test_all_secrets_share_one_keychain_item(self):
        backend = FakeBackend()
        store = MacSecretStore(backend=backend)
        self.assertIsNone(store.read_all())
        store.write_all({"email_password": "mail", "server_chan_key": "send", "wecom_webhook_url": ""})
        self.assertEqual(list(backend.items), [(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)])
        self.assertEqual(store.read_all(), {"email_password": "mail", "server_chan_key": "send"})

    def test_writing_no_secrets_deletes_the_item_and_missing_items_are_not_errors(self):
        backend = FakeBackend()
        store = MacSecretStore(backend=backend)
        store.write_all({"email_password": "mail"})
        store.write_all({"email_password": ""})
        self.assertEqual(backend.items, {})
        store.delete()  # Already absent.

    def test_other_delete_failures_propagate(self):
        backend = FakeBackend()
        backend.delete_password = lambda *_: (_ for _ in ()).throw(KeyringLocked("denied"))
        with self.assertRaises(KeyringLocked):
            MacSecretStore(backend=backend).delete()

    def test_malformed_item_is_rejected(self):
        backend = FakeBackend()
        backend.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = "not json"
        with self.assertRaisesRegex(ValueError, "格式无效"):
            MacSecretStore(backend=backend).read_all()

    def test_denied_access_is_recognised_through_wrapped_errors(self):
        try:
            try:
                raise KeyringLocked("user denied")
            except KeyringLocked as cause:
                raise RuntimeError("wrapped") from cause
        except RuntimeError as exc:
            self.assertTrue(keychain_access_denied(exc))
        self.assertFalse(keychain_access_denied(RuntimeError("other")))


@patch("railwatch_preferences.uses_system_keychain", return_value=True)
class KeychainMarkerTests(unittest.TestCase):
    def test_protect_writes_only_a_slot_marker(self, _):
        self.assertEqual(protect_local_secret("mail", "email_password"), "keychain:email_password")
        self.assertEqual(protect_local_secret("", "email_password"), "")
        with self.assertRaises(RuntimeError):
            protect_local_secret("mail")

    def test_windows_blobs_and_wrong_markers_are_rejected(self, _):
        with self.assertRaisesRegex(ValueError, "来自 Windows"):
            unprotect_local_secret("dpapi:YWJj", "email_password")
        with self.assertRaisesRegex(ValueError, "标记无效"):
            unprotect_local_secret("keychain:server_chan_key", "email_password")
        with self.assertRaisesRegex(ValueError, "后台读取"):
            unprotect_local_secret("keychain:email_password", "email_password")

    def test_other_platforms_cannot_read_keychain_markers(self, mocked):
        mocked.return_value = False
        with self.assertRaisesRegex(ValueError, "macOS 钥匙串"):
            unprotect_local_secret("keychain:email_password", "email_password")


@patch("railwatch_preferences.uses_system_keychain", return_value=True)
class KeychainBridgeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # clear_local_data only accepts the real, canonical app data directory name.
        self.data_dir = os.path.join(os.path.realpath(directory.name), "railwatch-12306")
        os.makedirs(self.data_dir)
        self.path = os.path.join(self.data_dir, "notification_settings.json")

    def write_settings(self, payload):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def read_settings(self):
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)

    def bridge(self, store):
        finished = threading.Event()
        events = []

        def callback(event):
            events.append(event)
            if event["event"] == "notificationCredentials":
                finished.set()

        bridge = RailWatchBridge(data_dir=self.data_dir, event_callback=callback, secret_store=store)
        self.addCleanup(bridge.notification_service.close)
        self.addCleanup(store.release.set)
        return bridge, finished, events

    def test_saved_secrets_live_in_the_keychain_and_the_file_keeps_markers(self, _):
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        bridge.save_preferences("dark", {"email_enabled": True, "email_password": "mail-secret", "server_chan_key": "send"})
        persisted = self.read_settings()
        self.assertEqual(persisted["email_password"], "keychain:email_password")
        self.assertEqual(persisted["server_chan_key"], "keychain:server_chan_key")
        self.assertEqual(persisted["wecom_webhook_url"], "")
        self.assertNotIn("mail-secret", json.dumps(persisted))
        self.assertEqual(store.read_all(persisted["keychain_version"]),
                         {"email_password": "mail-secret", "server_chan_key": "send"})

        secrets = every_secret()
        self.assertLessEqual({"bark_key", "ntfy_topic_url", "ntfy_token"}, set(secrets))
        result = bridge.save_preferences(notification_settings=secrets)
        persisted = self.read_settings()
        for field, value in secrets.items():
            with self.subTest(field=field):
                self.assertEqual(persisted[field], f"keychain:{field}")
                self.assertNotIn(value, json.dumps(persisted))
                self.assertEqual(result["notification_settings"][field], "")
                self.assertTrue(result["notification_settings"][f"{field}_configured"])
        self.assertEqual(store.read_all(persisted["keychain_version"]), secrets)
        writes = store.calls.count("write_all")
        bridge.save_preferences(notification_settings={"sound_loop": False})
        self.assertEqual(store.calls.count("write_all"), writes)  # Unchanged secrets skip the keychain.

    def test_restart_status_and_unrelated_edits_never_access_saved_items(self, _):
        store = FakeStore()
        secrets = every_secret()
        saved, _, _ = self.bridge(store)
        saved.save_preferences(notification_settings={"server_chan_enabled": True, **secrets})
        store.calls.clear()
        bridge, finished, _ = self.bridge(store)
        loaded = bridge.load_preferences()["notification_settings"]
        bridge.save_preferences("light", {"sound_loop": False})
        bridge.notification_status()
        for field in secrets:
            self.assertEqual(bridge.notification_service.settings[field], "")
            self.assertEqual(loaded[field], "")
            self.assertTrue(loaded[f"{field}_configured"])
        self.assertEqual(store.calls, [])
        self.assertFalse(finished.is_set())
        captured = []
        bridge.notification_service._send_server_chan = lambda t, m, data, urgent: captured.append(dict(data)) or True
        self.assertEqual(bridge.test_notification()["server_chan"]["status"], "success")
        self.assertEqual(captured, [{"server_chan_key": secrets["server_chan_key"]}])
        self.assertEqual(store.calls, ["read_all"])
        self.assertNotIn("secret-", json.dumps(bridge.notification_service.settings))

    def test_unversioned_item_denial_and_missing_do_not_change_authorization(self, _):
        for error, values, status in ((KeyringLocked("private"), {"server_chan_key": "old"}, "denied"),
                                      (None, {}, "not_configured")):
            with self.subTest(status=status):
                self.write_settings({"server_chan_enabled": True, "server_chan_key": "keychain:server_chan_key"})
                store = FakeStore(values, read_error=error)
                bridge, _, events = self.bridge(store)
                bridge.notification_service._send_server_chan = Mock(return_value=True)
                self.assertEqual(bridge.test_notification()["server_chan"]["status"], status)
                bridge.notification_service._send_server_chan.assert_not_called()
                bridge.save_preferences(notification_settings={"sound_loop": False})
                self.assertEqual(store.calls, ["read_all"])
                self.assertTrue(self.read_settings()["server_chan_enabled"])
                self.assertNotIn("private", json.dumps(events))
                self.assertEqual(self.read_settings()["server_chan_key"], "keychain:server_chan_key")
                if error:
                    with self.assertRaisesRegex(RuntimeError, "钥匙串写入失败"):
                        bridge.save_preferences(notification_settings={"email_password": "new"})
                    store.read_error = None
                    self.assertEqual(bridge.test_notification()["server_chan"]["status"], "success")
                    bridge.save_preferences(notification_settings={"email_password": "new"})
                    self.assertEqual(store.read_all(self.read_settings()["keychain_version"]),
                                     {"server_chan_key": "old", "email_password": "new"})

    def test_legacy_plaintext_migrates_before_authorized_use(self, _):
        self.write_settings({"server_chan_enabled": True, "server_chan_key": "plain-key"})
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        self.assertEqual(store.calls, [])
        self.assertEqual(bridge.notification_service.settings["server_chan_key"], "")
        bridge.notification_service._send_server_chan = Mock(return_value=True)
        self.assertEqual(bridge.test_notification()["server_chan"]["status"], "success")
        self.assertEqual(store.read_all(self.read_settings()["keychain_version"]), {"server_chan_key": "plain-key"})
        self.assertEqual(self.read_settings()["server_chan_key"], "keychain:server_chan_key")

    def test_windows_blob_on_macos_is_rejected_at_startup_without_keychain_access(self, _):
        self.write_settings({"email_enabled": True, "email_password": "dpapi:YWJj"})
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        self.assertFalse(bridge.notification_service.settings["email_enabled"])
        self.assertFalse(bridge.notification_credentials_pending)
        self.assertEqual(store.calls, [])
        self.assertTrue(any("通知设置无法读取" in entry["message"] for entry in bridge.log_entries))

    def test_clear_revoke_delete_and_shutdown_drop_late_keychain_reads(self, _):
        for action in ("clear", "revoke", "delete", "quit", "change"):
            with self.subTest(action=action), ThreadPoolExecutor(1) as pool:
                self.write_settings({"server_chan_enabled": True, "server_chan_key": "keychain:server_chan_key"})
                store = FakeStore({"server_chan_key": "old"})
                store.release.clear()
                bridge, finished, _ = self.bridge(store)
                service = bridge.notification_service
                service._send_server_chan = Mock(return_value=True)
                worker = pool.submit(bridge.test_notification)
                try:
                    self.assertTrue(store.entered.wait(3))
                    self.assertTrue(bridge.notification_credentials_pending)
                    self.assertEqual(check_alerts(service.settings, {}, True)["status"], "warn")
                    self.assertEqual(bridge.save_preferences("light")["theme"], "light")
                    if action == "clear":
                        with patch("railwatch_bridge.release_orphan_browsers"):
                            result = bridge.clear_local_data(confirmed=True)
                        self.assertIn("钥匙串授权尚未完成", result["warning"])
                        self.assertTrue(result["cleanup_pending"])
                        self.assertNotIn("delete", store.calls)
                    elif action == "quit":
                        self.assertTrue(bridge.prepare_shutdown("quit")["ready"])
                    else:
                        edits = {"revoke": {"server_chan_enabled": False}, "delete": {"server_chan_key": None},
                                 "change": {"event_channels": {"hit": []}}}
                        bridge.save_preferences(notification_settings=edits[action])
                finally:
                    store.release.set()
                self.assertEqual(worker.result(3)["server_chan"]["status"], "cancelled")
                service._send_server_chan.assert_not_called()
                self.assertFalse(finished.is_set())
                self.assertEqual(service.settings["server_chan_key"], "")
                if action == "clear":
                    self.assertFalse(os.path.exists(self.path))
                    with patch("railwatch_bridge.release_orphan_browsers"):
                        self.assertEqual(bridge.clear_local_data(confirmed=True)["warning"], "")
                    self.assertFalse(store._backend.items)

    def test_clear_during_legacy_migration_cannot_recreate_the_file(self, _):
        self.write_settings({"server_chan_enabled": True, "server_chan_key": "legacy"})
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        service = bridge.notification_service
        service._send_server_chan = Mock(return_value=True)
        entered, release = threading.Event(), threading.Event()
        write = store.write_all

        def slow(*args):
            entered.set()
            release.wait(5)
            write(*args)

        with patch.object(store, "write_all", slow), patch("railwatch_bridge.release_orphan_browsers"), ThreadPoolExecutor(2) as pool:
            worker = pool.submit(bridge.test_notification)
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(pool.submit(bridge.clear_local_data, True).result(2)["cleared"])
            finally:
                release.set()
            self.assertEqual(worker.result(3)["server_chan"]["status"], "cancelled")
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(store._backend.items)
        service._send_server_chan.assert_not_called()

    def test_unverified_slot_never_replaces_the_active_item(self, _):
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        bridge.save_preferences(notification_settings={"email_password": "old"})
        before = self.read_settings()
        with patch.object(store, "read_all", return_value={"email_password": "wrong"}):
            with self.assertRaisesRegex(RuntimeError, "钥匙串写入失败"):
                bridge.save_preferences(notification_settings={"email_password": "new"})
        self.assertEqual(self.read_settings(), before)
        self.assertEqual(store.read_all(before["keychain_version"]), {"email_password": "old"})
        self.assertEqual(len(store._backend.items), 1)

    def test_clear_deletes_outside_settings_lock_without_erasing_a_concurrent_save(self, _):
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        bridge.save_preferences(notification_settings={"email_password": "old"})
        entered, release = threading.Event(), threading.Event()
        delete = store.delete

        def delayed_delete():
            entered.set()
            self.assertTrue(release.wait(5))
            delete()

        with patch("railwatch_bridge.release_orphan_browsers"), patch.object(store, "delete", delayed_delete), \
                ThreadPoolExecutor(1) as pool:
            clearing = pool.submit(bridge.clear_local_data, confirmed=True)
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(bridge.load_preferences()["notification_settings"]["email_password_configured"])
                with self.assertRaisesRegex(RuntimeError, "稍后重试"):
                    bridge.save_preferences(notification_settings={"email_password": "new"})
            finally:
                release.set()
            self.assertEqual(clearing.result(timeout=5)["warning"], "")
        bridge.save_preferences(notification_settings={"email_password": "new"})
        self.assertEqual(store.read_all(self.read_settings()["keychain_version"]), {"email_password": "new"})

    def test_smtp_rotation_selects_the_matching_password_across_failed_and_successful_commits(self, _):
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        bridge.save_preferences(notification_settings={
            "email_enabled": True, "email_user": "me@example.org", "email_to": "to@example.org",
            "email_smtp_host": "old.example.org", "email_password": "old-password",
        })
        before = self.read_settings()
        old = before["keychain_version"]
        change = {"email_smtp_host": "new.example.org", "email_password": "new-password"}

        def fail_replace(temporary, _destination):
            with open(temporary, encoding="utf-8") as handle:
                staged = json.load(handle)["keychain_version"]
            self.assertNotEqual(staged, old)
            self.assertEqual(self.read_settings(), before)
            self.assertEqual(store.read_all(old)["email_password"], "old-password")
            self.assertEqual(store.read_all(staged)["email_password"], "new-password")
            raise PermissionError("replace failed")

        def check_restart(host, password):
            restored, finished, _ = self.bridge(store)
            self.addCleanup(restored.notification_service.close)
            self.assertFalse(finished.is_set())
            with patch("railwatch_notify.smtplib.SMTP_SSL") as smtp:
                self.assertEqual(restored.test_notification()["email"]["status"], "success")
                self.assertEqual(smtp.call_args.args[0], host)
                smtp.return_value.__enter__.return_value.login.assert_called_once_with("me@example.org", password)

        with patch("railwatch_preferences.os.replace", side_effect=fail_replace):
            with self.assertRaisesRegex(PermissionError, "replace failed"):
                bridge.save_preferences(notification_settings=change)
        self.assertEqual(self.read_settings(), before)
        self.assertEqual(len(store._backend.items), 1)
        self.assertEqual(bridge._notification_credentials(["email_password"])["email_password"], "old-password")
        check_restart("old.example.org", "old-password")

        bridge.save_preferences(notification_settings=change)
        self.assertNotEqual(self.read_settings()["keychain_version"], old)
        self.assertIsNone(store.read_all(old))
        check_restart("new.example.org", "new-password")

    def test_failed_cleanup_keeps_committed_version_and_clear_removes_both_items(self, _):
        self.write_settings({"email_password": "keychain:email_password"})
        store = FakeStore({"email_password": "legacy"})
        bridge, finished, _ = self.bridge(store)
        self.assertFalse(finished.is_set())
        with patch.object(store, "delete", side_effect=KeyringLocked("denied")):
            bridge.save_preferences(notification_settings={"email_password": "new"})
        self.assertEqual(bridge._notification_credentials(["email_password"])["email_password"], "new")
        self.assertTrue(any("未能清理" in entry["message"] for entry in bridge.log_entries))
        self.assertEqual(len(store._backend.items), 2)
        restored, finished, _ = self.bridge(store)
        self.assertFalse(finished.is_set())
        self.assertEqual(restored._notification_credentials(["email_password"])["email_password"], "new")
        with patch("railwatch_bridge.release_orphan_browsers"):
            restored.clear_local_data(confirmed=True)
        self.assertEqual(store._backend.items, {})

    def test_stale_config_cannot_read_a_newer_password_after_account_reuse(self, _):
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        bridge.save_preferences(notification_settings={"email_enabled": True, "email_password": "first"})
        stale = self.read_settings()
        bridge.save_preferences(notification_settings={"email_password": "second"})
        bridge.save_preferences(notification_settings={"email_password": "third"})
        self.write_settings(stale)
        restored, finished, events = self.bridge(store)
        self.assertFalse(finished.is_set())
        self.assertEqual(restored._notification_credentials(["email_password"]), {"email_password": ""})
        self.assertTrue(restored.notification_service.settings["email_enabled"])
        self.assertEqual(restored.notification_service.settings["email_password"], "")

    def test_removing_last_secret_waits_for_the_file_commit(self, _):
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        bridge.save_preferences(notification_settings={"email_password": "old"})
        before = self.read_settings()
        with patch("railwatch_preferences.os.replace", side_effect=PermissionError("busy")):
            with self.assertRaises(PermissionError):
                bridge.save_preferences(notification_settings={"email_password": None})
        self.assertEqual(self.read_settings(), before)
        self.assertEqual(store.read_all(before["keychain_version"]), {"email_password": "old"})
        bridge.save_preferences(notification_settings={"email_password": None})
        self.assertNotIn("keychain_version", self.read_settings())
        self.assertEqual(store._backend.items, {})

    def test_keychain_write_failure_keeps_the_previous_file_and_service(self, _):
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        bridge.save_preferences(notification_settings={"email_password": "old"})
        before = self.read_settings()
        store.write_all = lambda *_: (_ for _ in ()).throw(KeyringLocked("denied"))
        with self.assertRaisesRegex(RuntimeError, "钥匙串写入失败"):
            bridge.save_preferences(notification_settings={"email_password": "new"})
        self.assertEqual(self.read_settings(), before)
        self.assertEqual(bridge._notification_credentials(["email_password"])["email_password"], "old")


class SystemKeychainIsolationTests(unittest.TestCase):
    """scripts.keychain_isolation: a bridge built without a secret store never opens the login keychain."""

    def setUp(self):
        # Only macOS gives such a bridge the system store; stand in for it on other systems.
        for module in ("railwatch_bridge", "railwatch_preferences"):
            patcher = patch(f"{module}.uses_system_keychain", return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = directory.name
        self.path = os.path.join(self.data_dir, "notification_settings.json")

    def test_a_store_without_an_injected_backend_is_refused(self):
        store = MacSecretStore()
        for use in (store.read_all, store.delete, lambda: store.write_all({"email_password": "mail"})):
            with self.assertRaisesRegex(AssertionError, "login keychain"):
                use()

    def test_a_bridge_without_isolation_cannot_save_secrets(self):
        # Exercise the injection guard itself, which refuses to open any login keychain.
        with patch("railwatch_bridge.MacSecretStore", MacSecretStore):
            bridge = RailWatchBridge(data_dir=self.data_dir)
        with self.assertRaisesRegex(RuntimeError, "钥匙串写入失败"):
            bridge.save_preferences(notification_settings={"email_password": "mail"})
        self.assertFalse(os.path.exists(self.path))

    def test_an_isolated_bridge_keeps_its_secrets_in_memory(self):
        with in_memory_keychain() as keyring:
            bridge = RailWatchBridge(data_dir=self.data_dir)
            bridge.save_preferences(notification_settings={"email_password": "mail"})
            with open(self.path, encoding="utf-8") as handle:
                saved = json.load(handle)
            self.assertEqual(saved["email_password"], "keychain:email_password")
            self.assertEqual(json.loads(keyring.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)]),
                             {"email_password": "mail", "keychain_version": saved["keychain_version"]})
            bridge.save_preferences(notification_settings={"email_password": None})
            self.assertEqual(keyring.items, {})


if __name__ == "__main__":
    unittest.main()
