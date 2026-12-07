"""macOS notification secrets: one keychain read per version, off the startup path."""
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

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
from scripts.keychain_isolation import in_memory_keychain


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
        self.release = threading.Event()
        self.release.set()
        self.calls = []

    def read_all(self, version=""):
        self.calls.append("read_all")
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

    def test_a_restart_reads_every_saved_secret_back_from_the_keychain(self, _):
        store = FakeStore()
        secrets = every_secret()
        saved, _, _ = self.bridge(store)
        saved.save_preferences(notification_settings={"server_chan_enabled": True, **secrets})
        self.assertNotIn("secret-", json.dumps(self.read_settings()))  # The file cannot be where they come back from.

        restored, finished, events = self.bridge(store)
        self.assertTrue(finished.wait(5))
        loaded = restored.load_preferences()["notification_settings"]
        for field, value in secrets.items():
            with self.subTest(field=field):
                self.assertEqual(restored.notification_service.settings[field], value)
                self.assertEqual(loaded[field], "")
                self.assertTrue(loaded[f"{field}_configured"])
        self.assertTrue(restored.notification_service.settings["server_chan_enabled"])
        self.assertEqual([event["payload"]["status"] for event in events if event["event"] == "notificationCredentials"], ["ready"])
        self.assertEqual(store.calls.count("read_all"), 1)  # One item, so one authorization prompt.

    def test_construction_never_touches_the_keychain(self, _):
        self.write_settings({"email_enabled": True, "email_password": "keychain:email_password"})
        store = FakeStore({"email_password": "mail"})
        with patch.object(RailWatchBridge, "_start_keychain_preload"):
            bridge = RailWatchBridge(data_dir=self.data_dir, secret_store=store)
        self.assertEqual(store.calls, [])
        self.assertTrue(bridge.notification_credentials_pending)
        self.assertEqual(bridge.notification_service.settings["email_password"], "")
        self.assertTrue(bridge.load_preferences()["notification_settings"]["email_password_configured"])

    def test_background_read_waits_for_authorization_without_blocking_commands(self, _):
        self.write_settings({"email_enabled": True, "email_password": "keychain:email_password", "email_user": "me"})
        store = FakeStore({"email_password": "mail"})
        store.release.clear()  # The authorization prompt is still open.
        bridge, finished, events = self.bridge(store)
        self.assertTrue(bridge.notification_credentials_pending)
        self.assertEqual(check_alerts(bridge.notification_service.settings, {}, True)["status"], "warn")
        self.assertEqual(bridge.save_preferences("light")["theme"], "light")
        with self.assertRaisesRegex(RuntimeError, "钥匙串授权尚未完成"):
            bridge.save_preferences(notification_settings={"email_password": "new"})
        store.release.set()
        self.assertTrue(finished.wait(5))
        self.assertFalse(bridge.notification_credentials_pending)
        self.assertEqual(bridge.notification_service.settings["email_password"], "mail")
        self.assertTrue(bridge.notification_service.settings["email_enabled"])
        self.assertEqual([event["payload"]["status"] for event in events if event["event"] == "notificationCredentials"], ["ready"])
        writes = store.calls.count("write_all")
        bridge.save_preferences(notification_settings={"desktop_urgent": False})
        self.assertEqual(store.calls.count("write_all"), writes)

    def test_denied_or_missing_credentials_disable_external_channels(self, _):
        for name, store, status in (
            ("denied", FakeStore(read_error=KeyringLocked("user denied")), "denied"),
            ("missing", FakeStore(None), "missing"),
        ):
            with self.subTest(name):
                self.write_settings({"email_enabled": True, "server_chan_enabled": True,
                                     "email_password": "keychain:email_password", "email_user": "me"})
                bridge, finished, events = self.bridge(store)
                self.assertTrue(finished.wait(5))
                settings = bridge.notification_service.settings
                self.assertFalse(settings["email_enabled"] or settings["server_chan_enabled"])
                self.assertEqual(settings["email_password"], "")
                self.assertEqual(settings["email_user"], "me")
                self.assertEqual(events[-1]["payload"]["status"], status)
                self.assertTrue(any(entry["level"] == "WARN" and "通知设置无法读取" in entry["message"]
                                    for entry in bridge.log_entries))
                self.assertFalse(bridge.load_preferences()["notification_settings"]["email_password_configured"])
                self.assertEqual(self.read_settings()["email_password"], "keychain:email_password")

    def test_denied_read_preserves_secrets_and_retries_on_an_explicit_edit(self, _):
        self.write_settings({"email_password": "keychain:email_password", "email_enabled": True})
        store = FakeStore({"email_password": "original"}, read_error=KeyringLocked("denied"))
        bridge, finished, _ = self.bridge(store)
        self.assertTrue(finished.wait(5))
        bridge.save_preferences(notification_settings={"sound_loop": False})
        self.assertEqual(store.calls, ["read_all"])
        self.assertEqual(self.read_settings()["email_password"], "keychain:email_password")
        self.assertTrue(self.read_settings()["email_enabled"])
        self.assertFalse(self.read_settings()["sound_loop"])
        store.read_error = None
        finished.clear()
        with self.assertRaisesRegex(RuntimeError, "重新读取"):
            bridge.save_preferences(notification_settings={"server_chan_key": "new"})
        self.assertTrue(finished.wait(5))
        bridge.save_preferences(notification_settings={"server_chan_key": "new"})
        self.assertEqual(store.read_all(self.read_settings()["keychain_version"]),
                         {"email_password": "original", "server_chan_key": "new"})

    def test_denied_read_handles_corrupt_or_markerless_settings_file(self, _):
        self.write_settings({"email_password": "keychain:email_password", "email_enabled": True})
        store = FakeStore({"email_password": "original"}, read_error=KeyringLocked("denied"))
        bridge, finished, _ = self.bridge(store)
        self.assertTrue(finished.wait(5))
        with open(bridge._notification_settings_path(), "w", encoding="utf-8") as handle:
            handle.write("[]")
        with self.assertRaisesRegex(RuntimeError, "格式无效"):
            bridge.save_preferences(notification_settings={"sound_loop": False})
        self.assertEqual(store.calls, ["read_all"])
        self.write_settings({"sound_loop": True})
        bridge.save_preferences(notification_settings={"server_chan_key": "new"})
        store.read_error = None
        self.assertEqual(store.read_all(self.read_settings()["keychain_version"]), {"server_chan_key": "new"})
        self.assertEqual(self.read_settings()["server_chan_key"], "keychain:server_chan_key")

    def test_legacy_plaintext_is_migrated_in_the_background(self, _):
        self.write_settings({"server_chan_enabled": True, "server_chan_key": "plain-key"})
        store = FakeStore()
        bridge, finished, _ = self.bridge(store)
        self.assertEqual(bridge.notification_service.settings["server_chan_key"], "plain-key")
        self.assertTrue(finished.wait(5))
        self.assertNotIn("read_all", store.calls)  # Nothing stored yet, so no read prompt.
        self.assertEqual(store.read_all(self.read_settings()["keychain_version"]), {"server_chan_key": "plain-key"})
        self.assertEqual(self.read_settings()["server_chan_key"], "keychain:server_chan_key")
        self.assertTrue(bridge.notification_service.settings["server_chan_enabled"])

    def test_windows_blob_on_macos_is_rejected_at_startup_without_keychain_access(self, _):
        self.write_settings({"email_enabled": True, "email_password": "dpapi:YWJj"})
        store = FakeStore()
        bridge, _, _ = self.bridge(store)
        self.assertFalse(bridge.notification_service.settings["email_enabled"])
        self.assertFalse(bridge.notification_credentials_pending)
        self.assertEqual(store.calls, [])
        self.assertTrue(any("通知设置无法读取" in entry["message"] for entry in bridge.log_entries))

    def test_clearing_data_skips_keychain_deletion_while_authorization_is_open(self, _):
        self.write_settings({"email_password": "keychain:email_password"})
        store = FakeStore({"email_password": "mail"})
        store.release.clear()
        bridge, _, events = self.bridge(store)
        with patch("railwatch_bridge.release_orphan_browsers"):
            result = bridge.clear_local_data(confirmed=True)
        self.assertNotIn("delete", store.calls)
        self.assertIn("钥匙串授权尚未完成", result["warning"])
        self.assertFalse(result["cleanup_pending"])
        store.release.set()
        bridge_thread = [thread for thread in threading.enumerate() if thread.name == "railwatch-keychain"]
        for thread in bridge_thread:
            thread.join(5)
        self.assertFalse([event for event in events if event["event"] == "notificationCredentials"])
        self.assertEqual(bridge.notification_service.settings["email_password"], "")
        with patch("railwatch_bridge.release_orphan_browsers"):
            result = bridge.clear_local_data(confirmed=True)
        self.assertIn("delete", store.calls)
        self.assertEqual(result["warning"], "")

    def test_clear_invalidates_preload_before_releasing_the_settings_lock(self, _):
        self.write_settings({"email_password": "keychain:email_password", "server_chan_key": "legacy"})
        store = FakeStore({"email_password": "old"})
        with patch.object(RailWatchBridge, "_start_keychain_preload"):
            bridge, finished, _ = self.bridge(store)
        generation = bridge._keychain_generation
        lock = bridge._settings_lock

        @contextmanager
        def finish_on_unlock():
            with lock:
                yield
            # Reproduce the exact window between resetting the service and deleting the item.
            bridge._settings_lock = lock
            bridge._finish_keychain_preload(generation, {"email_password": "old"}, "ready", "")

        bridge._settings_lock = finish_on_unlock()
        with patch("railwatch_bridge.release_orphan_browsers"):
            bridge.clear_local_data(confirmed=True)
        self.assertFalse(finished.is_set())
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(bridge.notification_service.settings["email_password"], "")
        self.assertIsNone(bridge._keychain_written)

    def test_clear_during_migration_discards_the_uncommitted_write(self, _):
        self.write_settings({"email_password": "legacy"})
        store = FakeStore()
        with patch.object(RailWatchBridge, "_start_keychain_preload"):
            bridge, finished, _ = self.bridge(store)
        entered, release = threading.Event(), threading.Event()
        write = store.write_all

        def delayed_write(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            write(*args)

        with patch.object(store, "write_all", side_effect=delayed_write), ThreadPoolExecutor(1) as pool:
            worker = pool.submit(bridge._preload_keychain_secrets, bridge._keychain_generation)
            try:
                self.assertTrue(entered.wait(5))
                with patch("railwatch_bridge.release_orphan_browsers"):
                    bridge.clear_local_data(confirmed=True)
            finally:
                release.set()
            worker.result(timeout=5)
        self.assertFalse(finished.is_set())
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(store._backend.items, {})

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
            self.assertTrue(finished.wait(5))
            with patch("railwatch_notify.smtplib.SMTP_SSL") as smtp:
                self.assertEqual(restored.test_notification()["email"]["status"], "success")
                self.assertEqual(smtp.call_args.args[0], host)
                smtp.return_value.__enter__.return_value.login.assert_called_once_with("me@example.org", password)

        with patch("railwatch_preferences.os.replace", side_effect=fail_replace):
            with self.assertRaisesRegex(PermissionError, "replace failed"):
                bridge.save_preferences(notification_settings=change)
        self.assertEqual(self.read_settings(), before)
        self.assertEqual(len(store._backend.items), 1)
        self.assertEqual(bridge.notification_service.settings["email_password"], "old-password")
        check_restart("old.example.org", "old-password")

        bridge.save_preferences(notification_settings=change)
        self.assertNotEqual(self.read_settings()["keychain_version"], old)
        self.assertIsNone(store.read_all(old))
        check_restart("new.example.org", "new-password")

    def test_failed_cleanup_keeps_committed_version_and_clear_removes_both_items(self, _):
        self.write_settings({"email_password": "keychain:email_password"})
        store = FakeStore({"email_password": "legacy"})
        bridge, finished, _ = self.bridge(store)
        self.assertTrue(finished.wait(5))
        with patch.object(store, "delete", side_effect=KeyringLocked("denied")):
            bridge.save_preferences(notification_settings={"email_password": "new"})
        self.assertEqual(bridge.notification_service.settings["email_password"], "new")
        self.assertTrue(any("未能清理" in entry["message"] for entry in bridge.log_entries))
        self.assertEqual(len(store._backend.items), 2)
        restored, finished, _ = self.bridge(store)
        self.assertTrue(finished.wait(5))
        self.assertEqual(restored.notification_service.settings["email_password"], "new")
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
        self.assertTrue(finished.wait(5))
        self.assertEqual(events[-1]["payload"]["status"], "missing")
        self.assertFalse(restored.notification_service.settings["email_enabled"])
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
        self.assertEqual(bridge.notification_service.settings["email_password"], "old")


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
        bridge = RailWatchBridge(data_dir=self.data_dir)
        with self.assertRaisesRegex(RuntimeError, "login keychain"):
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
