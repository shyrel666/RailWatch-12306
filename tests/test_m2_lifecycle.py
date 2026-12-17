"""M2 lifecycle admission and shutdown behavior."""
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from railwatch_bridge import RailWatchBridge
from railwatch_orders import OrderIntent, OrderResult
from railwatch_task import MonitorTask


class LifecycleGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bridge = RailWatchBridge(data_dir=self.directory.name)

    def test_install_rejects_active_task_and_pending_order(self):
        task = MonitorTask({})
        self.bridge._task = task
        result = self.bridge.prepare_shutdown("install")
        self.assertFalse(result["ready"])
        self.assertEqual(result["activity"]["run_id"], task.run_id)
        self.assertFalse(self.bridge._admission_closed)
        task.done.set()

        intent = OrderIntent("regular", "G101", "2026-09-24", "北京", "上海", "二等座", ("张三",), "18:00")
        self.bridge.order_journal.begin("run", intent, {})
        self.bridge.order_journal.record(intent, OrderResult("pending_payment", order_id="TEST123", evidence={"matched": True}))
        result = self.bridge.prepare_shutdown("install")
        self.assertFalse(result["ready"])
        self.assertTrue(result["activity"]["unresolved_order"])
        self.assertTrue(self.bridge.prepare_shutdown("quit")["ready"])
        self.assertIsNotNone(self.bridge.order_journal.pending())

    def test_quit_blocks_new_browser_work_until_stopped_and_flushed(self):
        task = MonitorTask({})
        self.bridge._task = task
        result = {}
        thread = threading.Thread(target=lambda: result.update(self.bridge.prepare_shutdown("quit")))
        thread.start()
        try:
            self.assertTrue(task.cancel.wait(2))
            with self.assertRaises(RuntimeError):
                self.bridge.open_login()
        finally:
            task.done.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result["ready"])
        self.assertTrue(self.bridge._admission_closed)
        self.bridge.cancel_shutdown()
        self.assertFalse(self.bridge._admission_closed)

    def test_install_gate_is_atomic_with_browser_admission(self):
        result = self.bridge.prepare_shutdown("install")
        self.assertTrue(result["ready"])
        with self.assertRaises(RuntimeError):
            self.bridge.open_login()
        self.bridge.cancel_shutdown()

    def test_reconciliation_stopped_while_waiting_for_browser_never_opens_it(self):
        intent = OrderIntent("regular", "G101", "2026-09-24", "北京", "上海", "二等座", ("测试甲",))
        self.bridge.order_journal.begin("pending", intent, {})
        waiting = threading.Event()
        self.bridge._start_monitor_heartbeat = waiting.set
        self.bridge._ensure_driver = Mock(side_effect=AssertionError("unexpected browser"))
        try:
            with self.bridge._driver_lock:
                self.bridge.continue_order(intent.intent_id, order_revision=self.bridge.order_journal.pending()["order_revision"])
                task = self.bridge._task
                self.assertTrue(waiting.wait(3))
                self.assertEqual(self.bridge.stop_monitor()["task"]["status"], "stopping")
                self.assertFalse(task.done.is_set())
        finally:
            if self.bridge._task:
                self.bridge._task.cancel.set()
                self.assertTrue(self.bridge._task.done.wait(3))
        self.bridge._ensure_driver.assert_not_called()
        self.assertEqual(self.bridge.order_journal.pending()["intent"]["intent_id"], intent.intent_id)

    def test_install_rechecks_pending_after_final_flush(self):
        pending = Mock(return_value=None)
        with patch.object(self.bridge.order_journal, "pending", pending), \
                patch.object(self.bridge.train_schedules, "flush", side_effect=lambda: setattr(pending, "return_value", {"id": "late"})):
            result = self.bridge.prepare_shutdown("install")
        self.assertFalse(result["ready"])
        self.assertTrue(result["activity"]["unresolved_order"])
        self.assertFalse(self.bridge._admission_closed)

    def test_install_fails_closed_on_schedule_write_failure(self):
        with patch.object(self.bridge.train_schedules, "flush", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.bridge.prepare_shutdown("install")
        self.assertFalse(self.bridge._admission_closed)

    def test_failed_browser_release_blocks_reentry_until_verified_cleanup(self):
        self.bridge.driver = Mock()
        self.bridge.driver.quit.side_effect = [OSError("detached"), None]
        self.bridge._ensure_driver = Mock(return_value=self.bridge.driver)
        with self.assertRaisesRegex(RuntimeError, "浏览器"):
            self.bridge.prepare_shutdown("install")
        with self.assertRaises(RuntimeError):
            self.bridge.open_login()
        self.assertTrue(self.bridge.prepare_shutdown("quit")["ready"])

    def test_quit_releases_controlled_browser(self):
        driver = Mock()
        self.bridge.driver = driver
        result = self.bridge.prepare_shutdown("quit")
        self.assertTrue(result["ready"])
        self.assertIsNone(self.bridge.driver)
        driver.quit.assert_called_once()

    def test_stop_timeout_reopens_admission(self):
        task = MonitorTask({})
        self.bridge._task = task
        with patch.object(task.done, "wait", return_value=False):
            result = self.bridge.prepare_shutdown("quit")
        self.assertFalse(result["ready"])
        self.assertIn("超时", result["reason"])
        self.assertFalse(self.bridge._admission_closed)


if __name__ == "__main__":
    unittest.main()
