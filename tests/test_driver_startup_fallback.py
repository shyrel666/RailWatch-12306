"""Exercise driver selection up through browser startup without launching a process."""

import os
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from selenium.common.exceptions import SessionNotCreatedException, WebDriverException
from selenium.webdriver.common.selenium_manager import SeleniumManager

import railwatch_bridge
from railwatch_bridge import CHROMEDRIVER_NAME, RailWatchBridge
from scripts.keychain_isolation import isolate_system_keychain

setUpModule = isolate_system_keychain


class DriverStartupFallbackTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True))
        self.root = Path(directory).resolve()
        self.bridge = RailWatchBridge(str(self.root / "app"))
        self.addCleanup(self.bridge.notification_service.close)
        self.versions = {}
        self.stale = self.fixture_driver("stale", "148.0.7778.178")
        self.bridge.chromedriver_path = self.stale
        self.start_browser = self.bridge._launch_chrome
        self.driver = Mock()
        self.launch = self.enterContext(patch.object(self.bridge, "_launch_chrome", return_value=self.driver))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("SE_CHROMEDRIVER", None)
        self.enterContext(patch("railwatch_bridge.detect_chrome_version", return_value="158"))
        self.enterContext(patch("railwatch_bridge.detect_chromedriver_version", side_effect=self.detect_fixture_version))
        self.install = self.enterContext(patch("railwatch_bridge.download_and_install_chromedriver", side_effect=RuntimeError("fixture app downloader offline")))
        self.which = self.enterContext(patch.object(shutil, "which", return_value=None))
        self.manager = self.enterContext(patch.object(SeleniumManager, "binary_paths"))
        self.browser = self.root / "fixture-chrome"
        self.browser.touch()

    def fixture_driver(self, directory, version):
        path = self.root / directory / CHROMEDRIVER_NAME
        path.parent.mkdir()
        path.touch()
        self.versions[path] = version
        return str(path)

    def detect_fixture_version(self, executable_path):
        return self.versions.get(Path(executable_path))

    def manager_reply(self, driver_path):
        return {"driver_path": driver_path, "browser_path": str(self.browser)}

    def assert_driver_selected(self, path):
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.launch.call_args.kwargs["executable_path"], path)

    def test_resource_path_uses_module_or_bundle_root_regardless_of_working_directory(self):
        source_dir = Path(railwatch_bridge.__file__).absolute().parent
        bundle_dir = self.root / "_internal"
        with patch("railwatch_bridge.os.getcwd", return_value=str(self.root)):
            self.assertEqual(Path(railwatch_bridge.get_resource_path(CHROMEDRIVER_NAME)), source_dir / CHROMEDRIVER_NAME)
            with patch("railwatch_bridge.sys._MEIPASS", str(bundle_dir), create=True):
                self.assertEqual(Path(railwatch_bridge.get_resource_path(CHROMEDRIVER_NAME)), bundle_dir / CHROMEDRIVER_NAME)

    def test_same_major_driver_launches_without_downloader_or_manager(self):
        matching = self.fixture_driver("matching", "158.0.8127.18")
        self.bridge.chromedriver_path = matching

        self.assertIs(self.bridge._ensure_driver(), self.driver)

        self.assert_driver_selected(matching)
        self.install.assert_not_called()
        self.manager.assert_not_called()

    def test_environment_retry_finds_driver_added_to_data_directory_after_failure(self):
        self.manager.return_value = {}
        with patch.object(self.bridge, "_start_connectivity_probe"):
            self.assertFalse(self.bridge.check_environment()["environment_ready"])
            local = Path(self.bridge.data_dir, CHROMEDRIVER_NAME)
            local.touch()
            self.versions[local] = "158.0.8127.18"
            self.assertTrue(self.bridge.check_environment()["environment_ready"])

        self.assert_driver_selected(str(local))
        self.assertEqual(self.bridge.chromedriver_path, str(local))
        self.install.assert_called_once()
        self.manager.assert_called_once()

    def test_cached_download_failure_rechecks_replaced_bundle_and_new_environment_override(self):
        packaged = self.fixture_driver("packaged", "148.0.7778.178")
        with patch("railwatch_bridge.PACKAGED_CHROMEDRIVER_PATH", packaged):
            self.assertIsNone(self.bridge._ensure_matching_chromedriver().compatible)
            self.versions[Path(packaged)] = "158.0.8127.18"
            self.assertEqual(self.bridge._ensure_matching_chromedriver().compatible, (packaged, "158.0.8127.18"))
            override = self.fixture_driver("override", "158.0.8127.36")
            os.environ["SE_CHROMEDRIVER"] = override
            self.assertEqual(self.bridge._ensure_matching_chromedriver().compatible, (override, "158.0.8127.36"))
        self.install.assert_called_once()

    def test_failed_download_uses_compatible_manager_cache(self):
        cached = self.fixture_driver("manager-cache", "158.0.8127.18")
        self.manager.return_value = self.manager_reply(cached)

        self.assertIs(self.bridge._ensure_driver(), self.driver)

        self.assert_driver_selected(cached)
        self.install.assert_called_once()
        self.manager.assert_called_once_with([
            "--browser", "chrome", "--offline", "--skip-driver-in-path",
            "--avoid-browser-download", "--avoid-stats",
        ])

    def test_environment_preview_verifies_fallback_without_retaining_session(self):
        cached = self.fixture_driver("manager-cache", "158.0.8127.18")
        self.manager.return_value = self.manager_reply(cached)

        with patch.object(self.bridge, "_start_connectivity_probe"):
            result = self.bridge.check_environment()

        self.assertTrue(result["environment_ready"])
        self.assertIsNone(self.bridge.driver)
        self.assertIsNone(self.bridge.device_id_protector)
        self.assert_driver_selected(cached)
        self.driver.quit.assert_called_once()
        self.install.assert_called_once()
        self.manager.assert_called_once()

    def test_failed_download_uses_compatible_path_before_manager(self):
        matching = self.fixture_driver("on-path", "158.0.8127.18")
        self.which.return_value = matching

        self.assertIs(self.bridge._ensure_driver(), self.driver)

        self.assert_driver_selected(matching)
        self.install.assert_called_once()
        self.manager.assert_not_called()

    def test_empty_or_invalid_manager_result_never_launches_stale_driver(self):
        unversioned = self.fixture_driver("unversioned", None)
        for candidate in ("", self.stale, unversioned):
            with self.subTest(candidate=candidate):
                self.manager.return_value = self.manager_reply(candidate)

                with self.assertRaises(RuntimeError) as failed:
                    self.bridge._ensure_driver()

                for detail in ("158", "148.0.7778.178", self.stale, "fixture app downloader offline"):
                    self.assertIn(detail, str(failed.exception))
                self.launch.assert_not_called()
                self.assertIsNone(self.bridge.driver)
        self.install.assert_called_once()

    def test_manager_failure_preserves_offline_repair_diagnostic(self):
        manager_error = WebDriverException("fixture cache inaccessible")
        self.manager.side_effect = manager_error

        with self.assertRaises(RuntimeError) as failed:
            self.bridge._ensure_driver()

        self.assertIs(failed.exception.__cause__, manager_error)
        self.assertIn("fixture app downloader offline", str(failed.exception))
        self.launch.assert_not_called()

    def test_compatible_environment_override_takes_precedence(self):
        self.bridge.chromedriver_path = self.fixture_driver("matching", "158.0.8127.18")
        override = self.fixture_driver("environment", "158.0.8127.36")

        with patch.dict(os.environ, {"SE_CHROMEDRIVER": override}):
            environment = dict(os.environ)
            self.assertIs(self.bridge._ensure_driver(), self.driver)
            self.assertEqual(dict(os.environ), environment)

        self.assert_driver_selected(override)
        self.install.assert_not_called()
        self.manager.assert_not_called()

    def test_incompatible_environment_override_cannot_override_verified_service_path(self):
        matching = self.fixture_driver("matching", "158.0.8127.18")
        self.bridge.chromedriver_path = matching
        self.launch.side_effect = self.start_browser

        with patch.dict(os.environ, {"SE_CHROMEDRIVER": self.stale}), \
                patch("railwatch_bridge.webdriver.Chrome", return_value=self.driver) as chrome:
            environment = dict(os.environ)
            self.assertIs(self.bridge._ensure_driver(), self.driver)
            service = chrome.call_args.kwargs["service"]
            self.assertIsNone(service.env_path())
            self.assertEqual(service.path, matching)
            self.assertEqual(dict(os.environ), environment)

        self.assert_driver_selected(matching)
        self.install.assert_not_called()
        self.manager.assert_not_called()

    def test_profile_lock_retry_reuses_the_selected_fallback(self):
        cached = self.fixture_driver("manager-cache", "158.0.8127.18")
        self.manager.return_value = self.manager_reply(cached)
        self.launch.side_effect = [SessionNotCreatedException("DevToolsActivePort missing"), self.driver]

        with patch.object(self.bridge, "_terminate_profile_chrome") as cleanup, patch("railwatch_bridge.time.sleep"):
            self.assertIs(self.bridge._ensure_driver(), self.driver)

        cleanup.assert_called_once()
        self.assertEqual([attempt.kwargs["executable_path"] for attempt in self.launch.call_args_list], [cached, cached])
        self.install.assert_called_once()
        self.manager.assert_called_once()

    def test_initial_session_creation_error_does_not_trigger_a_second_start(self):
        matching = self.fixture_driver("matching", "158.0.8127.18")
        self.bridge.chromedriver_path = matching
        self.launch.side_effect = SessionNotCreatedException("fixture session creation failed")

        result = self.bridge.open_login()

        self.assertIn("fixture session creation failed", result["error_message"])
        self.assert_driver_selected(matching)


if __name__ == "__main__":
    unittest.main()
