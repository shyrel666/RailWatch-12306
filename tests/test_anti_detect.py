import unittest
from pathlib import Path
from unittest.mock import Mock

import anti_detect
from anti_detect import (
    AdaptiveRateLimiter,
    RailDeviceIdProtector,
    apply_chrome_launch_hardening,
    build_automation_hygiene_script,
)

ANTI_DETECT_PATH = Path(__file__).resolve().parents[1] / "anti_detect.py"


class AntiDetectTests(unittest.TestCase):
    def test_module_carries_no_fingerprint_spoofing_or_behaviour_simulation(self):
        for name in ("AntiDetect", "DeviceProfile", "BehaviorSimulator", "USER_AGENTS", "create_anti_detect_driver"):
            self.assertFalse(hasattr(anti_detect, name))
        source = ANTI_DETECT_PATH.read_text(encoding="utf-8")
        for marker in ("--user-agent=", "undetected", "toDataURL", "WebGLRenderingContext", "getChannelData"):
            self.assertNotIn(marker, source)

    @staticmethod
    def device_cookie(value, *, domain=".12306.cn", path="/otn"):
        return {"name": "RAIL_DEVICEID", "value": value, "domain": domain, "path": path}

    def make_device_tracker(self):
        driver = Mock(current_url="https://kyfw.12306.cn/otn/resources/login.html")
        driver.get_cookies.return_value = [self.device_cookie("test-baseline")]
        logs, warnings = [], []
        tracker = RailDeviceIdProtector(driver, log_callback=logs.append, warn_callback=warnings.append)
        return driver, tracker, logs, warnings

    def test_device_id_tracker_reports_consistent_cookie(self):
        driver, tracker, logs, warnings = self.make_device_tracker()
        self.assertIs(tracker.check_consistency(), True)
        self.assertEqual(tracker.check_status(), "unknown")
        self.assertIs(tracker.save_device_id(), True)
        driver.current_url = "https://kyfw.12306.cn/otn/leftTicket/init"
        self.assertEqual(tracker.get_current_device_id(), "test-baseline")
        self.assertIs(tracker.check_consistency(), True)
        self.assertEqual(tracker.check_status(), "consistent")
        self.assertEqual(logs, ["💾 已记录 RAIL_DEVICEID。"])
        self.assertEqual(warnings, [])

    def test_device_id_tracker_warns_once_per_issue_until_confirmed_recovery(self):
        driver, tracker, logs, warnings = self.make_device_tracker()
        self.assertIs(tracker.save_device_id(), True)
        driver.get_cookies.return_value = [self.device_cookie("test-changed")]
        self.assertIs(tracker.check_and_restore(), False)
        self.assertEqual(tracker.check_status(), "changed")
        driver.get_cookies.side_effect = RuntimeError("unavailable")
        self.assertEqual(tracker.check_status(), "unknown")
        self.assertIs(tracker.check_consistency(), False)
        driver.get_cookies.side_effect = None
        self.assertEqual(tracker.check_status(), "changed")
        driver.get_cookies.return_value = []
        self.assertEqual(tracker.check_status(), "missing")
        self.assertEqual(tracker.check_status(), "missing")
        driver.get_cookies.return_value = [self.device_cookie("test-changed-again")]
        self.assertEqual(tracker.check_status(), "changed")
        self.assertEqual(len(warnings), 2)
        self.assertIn("已变化", warnings[0])
        self.assertIn("已缺失", warnings[1])
        driver.get_cookies.return_value = [self.device_cookie("test-baseline")]
        self.assertEqual(tracker.check_status(), "consistent")
        driver.get_cookies.return_value = [self.device_cookie("test-changed")]
        self.assertEqual(tracker.check_status(), "changed")
        self.assertEqual(len(warnings), 3)
        self.assertEqual(warnings[0], warnings[2])
        self.assertEqual(logs, ["💾 已记录 RAIL_DEVICEID。"])
        driver.add_cookie.assert_not_called()
        driver.delete_cookie.assert_not_called()
        driver.delete_all_cookies.assert_not_called()
        driver.execute_cdp_cmd.assert_not_called()

    def test_device_id_tracker_requires_the_recorded_cookie_scope(self):
        driver, tracker, _, warnings = self.make_device_tracker()
        self.assertIs(tracker.save_device_id(), True)
        driver.get_cookies.return_value = []
        for url in (
            "about:blank",
            "https://kyfw.12306.cn.example.test/otn",
            "https://www.12306.cn/otn",
            "http://kyfw.12306.cn/otn",
            "https://kyfw.12306.cn:8443/otn",
            "https://kyfw.12306.cn/otn-extra",
            "https://kyfw.12306.cn/",
        ):
            with self.subTest(url=url):
                driver.current_url = url
                self.assertEqual(tracker.check_status(), "unknown")
        self.assertEqual(warnings, [])
        driver.current_url = "https://kyfw.12306.cn/otn"
        self.assertEqual(tracker.check_status(), "missing")
        self.assertEqual(len(warnings), 1)

    def test_device_id_tracker_leaves_ambiguous_or_navigated_reads_unknown(self):
        driver, tracker, _, warnings = self.make_device_tracker()
        self.assertIs(tracker.save_device_id(), True)
        for cookies in (
            {},
            [{"unexpected": "response"}],
            [{"name": "RAIL_DEVICEID", "value": "missing-scope"}],
            [self.device_cookie("other-scope", path="/")],
            [self.device_cookie("other-domain", domain="kyfw.12306.cn")],
            [self.device_cookie("first"), self.device_cookie("second")],
        ):
            driver.get_cookies.return_value = cookies
            self.assertEqual(tracker.check_status(), "unknown")
        self.assertEqual(warnings, [])

        def navigate_during_read():
            driver.current_url = "about:blank"
            return []

        driver.get_cookies.side_effect = navigate_during_read
        self.assertEqual(tracker.check_status(), "unknown")
        self.assertEqual(warnings, [])

    def test_device_id_tracker_uses_existing_callback_for_warnings(self):
        driver, _, _, _ = self.make_device_tracker()
        logs = []
        tracker = RailDeviceIdProtector(driver, logs.append)
        driver.current_url = "about:blank"
        self.assertIs(tracker.save_device_id(), False)
        driver.get_cookies.assert_not_called()
        self.assertEqual(logs, [])
        driver.current_url = "https://kyfw.12306.cn/otn/"
        self.assertIs(tracker.save_device_id(), True)
        driver.get_cookies.return_value = []
        self.assertIs(tracker.check_consistency(), False)
        self.assertEqual(len(logs), 2)
        self.assertIn("已缺失", logs[-1])

    def test_anti_detect_header_uses_compliance_risk_control_language(self):
        source = ANTI_DETECT_PATH.read_text(encoding="utf-8")
        header = source.split('"""', 2)[1]

        self.assertNotIn("基础检测绕过", header)
        self.assertNotIn("绕过 navigator.webdriver", header)
        self.assertNotIn("成功率 >95%", header)
        self.assertNotIn("TLS 指纹优化", header)
        self.assertIn("风险控制", header)
        self.assertIn("不绕过登录、验证码、订单确认、支付或网站规则", header)

    def test_apply_chrome_launch_hardening_sets_automation_hygiene_only(self):
        class FakeOptions:
            def __init__(self):
                self.arguments = []
                self.experimental = {}

            def add_argument(self, value):
                self.arguments.append(value)

            def add_experimental_option(self, key, value):
                self.experimental[key] = value

        options = FakeOptions()
        apply_chrome_launch_hardening(options)

        self.assertIn("--disable-blink-features=AutomationControlled", options.arguments)
        self.assertIn("enable-automation", options.experimental["excludeSwitches"])
        self.assertNotIn("useAutomationExtension", options.experimental)
        self.assertEqual(options.arguments, ["--disable-blink-features=AutomationControlled"])

    def test_automation_hygiene_script_avoids_fingerprint_spoofing(self):
        script = build_automation_hygiene_script()

        self.assertIn("webdriver", script)
        self.assertIn("cdc_", script)
        self.assertNotIn("toDataURL", script)
        self.assertNotIn("WebGLRenderingContext", script)
        self.assertNotIn("devicePixelRatio", script)
        self.assertNotIn("hardwareConcurrency", script)

    def test_rate_limiter_consumes_risk_alert_once(self):
        limiter = AdaptiveRateLimiter(5, 3, 30, log_callback=lambda _: None)
        limiter.on_error("操作过快，请稍后再试")

        self.assertIs(limiter.risk_detected, True)
        self.assertEqual(limiter.consume_risk_alert(), "操作过快，请稍后再试")
        self.assertIsNone(limiter.consume_risk_alert())


if __name__ == "__main__":
    unittest.main()
