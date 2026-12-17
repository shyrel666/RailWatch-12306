"""Review regressions: isolated storage and controlled concurrency, no network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from railwatch_bridge import RailWatchBridge
from railwatch_config_contract import default_config, validate_config
from railwatch_order_page import OrderPage
from railwatch_orders import OrderIntent, OrderJournal, OrderResult
from railwatch_run_review import build_run_review
from railwatch_runtime import RailWatchRuntime
from railwatch_system import inspect_data_dir
from railwatch_task import MonitorTask
from scripts.keychain_isolation import isolate_system_keychain

setUpModule = isolate_system_keychain


class ReviewOrderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = OrderJournal(Path(directory.name) / "orders.sqlite3")
        self.intent = OrderIntent("regular", "G101", "2026-10-02", "北京南", "上海虹桥", "二等座", ("测试甲",))
        self.journal.begin("new-run", self.intent, {})
        self.journal.mark("new-run", "regular_submit", self.intent.intent_id)
        self.page = OrderPage(None)
        self.card = {"order_id": "OLD_ORDER", "kind": "regular",
                     "text": "G101 2026-10-02 北京南 上海虹桥 二等座",
                     "passengers": ["测试甲"], "state": "已取消"}
        self.page.snapshot = lambda: {"url": "https://kyfw.12306.cn/otn/view/train_order.html",
                                      "orders": [self.card]}

    def test_historical_terminal_order_never_releases_a_new_submission(self):
        for label in ("已取消", "支付超时", "已支付", "兑现失败"):
            with self.subTest(label=label):
                self.card["state"] = label
                result = self.page.result(self.intent, submitted=True)
                self.assertEqual((result.status, result.order_id), ("unknown", ""))
                self.journal.record(self.intent, result)
                restarted = OrderJournal(self.journal.filename)
                self.assertEqual(restarted.pending()["result"]["order_id"], "")
                with self.assertRaises(RuntimeError):
                    restarted.begin("another-run", replace(self.intent, intent_id="new"), {})

    def test_journal_rejects_unbound_terminal_evidence_and_identity_switches(self):
        for status in ("cancelled", "expired", "fulfilled", "failed"):
            result = self.journal.record(self.intent, OrderResult(status, order_id="OLD_ORDER", evidence={"matched": True}))
            self.assertEqual((result.status, result.order_id), ("unknown", ""))
        self.journal.record(self.intent, OrderResult("pending_payment", order_id="CURRENT", evidence={"matched": True}))
        switched = self.journal.record(self.intent, OrderResult("cancelled", order_id="OLD_ORDER", evidence={"matched": True}))
        self.assertEqual((switched.status, switched.order_id), ("pending_payment", "CURRENT"))
        self.card.update(order_id="CURRENT", state="已取消")
        self.journal.record(self.intent, self.page.result(self.intent, known_id="CURRENT"))
        self.assertIsNone(self.journal.pending())

    def test_conflicting_history_cannot_smuggle_an_identity_into_recovery(self):
        self.card["state_conflict"] = True
        result = self.page.result(self.intent, submitted=True)
        self.assertEqual((result.status, result.order_id), ("unknown", ""))
        # Guard the journal too, including adapters returning an uncertain ID.
        stored = self.journal.record(self.intent, OrderResult("unknown", order_id="OLD_ORDER", evidence={"matched": True}))
        self.assertEqual((stored.order_id, stored.evidence), ("", {}))


class ReviewRuntimeTests(unittest.TestCase):
    def runtime_with_storage(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.bridge = RailWatchBridge(directory)
        self.responses = []
        self.runtime = RailWatchRuntime(bridge=self.bridge, writer=self.responses.append)
        self.addCleanup(self.runtime.shutdown)

    def send(self, key, command, **payload):
        return self.runtime.handle_line(json.dumps({"id": key, "command": command, "payload": payload}))

    def reply(self, key):
        response, = [item for item in self.responses if item["id"] == key]
        return response

    def block_readers(self, release):
        entered = threading.Barrier(5)

        def slow_load():
            entered.wait(5)
            self.assertTrue(release.wait(5))
            return {}

        self.bridge.load_config = slow_load
        loads = [self.send(f"read-{i}", "loadConfig") for i in range(4)]
        entered.wait(5)
        return loads

    def test_stop_revokes_queued_start_before_task_creation(self):
        self.runtime_with_storage()
        release = threading.Event()
        browser = Mock()
        self.bridge._monitor_worker = lambda config, task: browser()
        with patch("railwatch_bridge.MonitorTask", wraps=MonitorTask) as factory:
            try:
                loads = self.block_readers(release)
                old = self.send("old", "startMonitor", config=default_config(), confirmed=True)
                self.send("stop", "stopMonitor").result(timeout=2)
                self.assertTrue(self.reply("stop")["ok"])
                self.assertFalse(old.done())
            finally:
                release.set()
            for future in [*loads, old]:
                future.result(timeout=3)
            if self.bridge._task:
                self.assertTrue(self.bridge._task.done.wait(2))
            self.assertEqual((len(self.responses), factory.call_count, browser.call_count), (6, 0, 0))
            self.assertFalse(self.reply("old")["ok"])
            self.send("new", "startMonitor", config=default_config(), confirmed=True).result(timeout=3)
            self.assertTrue(self.reply("new")["ok"])
            self.assertTrue(self.bridge._task.done.wait(2))
            self.assertEqual((factory.call_count, browser.call_count), (1, 1))

    def test_install_cannot_overtake_writes(self):
        for case in ("running", "bundle-queue", "draft-queue", "failure"):
            with self.subTest(case=case):
                self.runtime_with_storage()
                entered, release = threading.Event(), threading.Event()
                installer = Mock()
                written = []

                def block():
                    entered.set()
                    self.assertTrue(release.wait(5))

                def save(config, *args):
                    if case in ("running", "failure"):
                        block()
                    if case == "failure":
                        raise OSError("disk full")
                    written.append("saved")
                    return {}

                self.bridge.save_config = self.bridge.save_trip_draft = save
                self.bridge.save_trip_preset = lambda *args: block()
                blockers = []
                try:
                    if case == "draft-queue":
                        blockers = self.block_readers(release)
                    if case == "bundle-queue":
                        blockers = [self.send("first", "saveTripPreset")]
                    write = self.send("write", "saveTripDraft" if case == "draft-queue" else "saveConfig")
                    if case != "draft-queue":
                        self.assertTrue(entered.wait(3))
                    prepare = self.send("prepare", "prepareShutdown", purpose="install", timeoutMs=100)
                    if case == "failure":
                        release.set()
                    prepare.result(timeout=3)
                    reply = self.reply("prepare")
                    ready = reply["ok"] and reply["result"]["ready"]
                    if ready:
                        installer()
                    if case != "failure":
                        self.assertFalse(write.done())
                    self.assertEqual((written, ready, installer.call_count), ([], False, 0))
                finally:
                    release.set()
                    self.runtime.shutdown()
                for future in [*blockers, write]:
                    future.result(timeout=2)
                self.assertEqual(self.reply("write")["ok"], case != "failure")
                self.assertEqual(written, [] if case == "failure" else ["saved"])

    def test_install_drains_an_accepted_config_to_disk_before_ready(self):
        self.runtime_with_storage()
        manager = self.bridge.config_manager
        save = manager.save
        entered, release = threading.Event(), threading.Event()

        def blocked(config):
            entered.set()
            self.assertTrue(release.wait(5))
            return save(config)

        with patch.object(manager, "save", blocked):
            try:
                write = self.send("write", "saveConfig", config={**default_config(), "train_code": "G101"})
                self.assertTrue(entered.wait(3))
                prepare = self.send("prepare", "prepareShutdown", purpose="install")
                self.send("later", "saveConfig", config=default_config()).result(timeout=2)
                self.assertFalse(self.reply("later")["ok"])
                self.assertFalse(Path(manager.config_path).exists())
            finally:
                release.set()
            write.result(timeout=3)
            prepare.result(timeout=3)
        self.assertEqual([r["id"] for r in self.responses], ["later", "write", "prepare"])
        self.assertTrue(self.reply("write")["ok"])
        self.assertTrue(self.reply("prepare")["result"]["ready"])
        self.assertEqual(manager.load().to_dict()["train_code"], "G101")
        self.assertEqual(self.runtime._pending, {})

    def test_cancellation_and_shutdown_bypass_saturated_ordinary_workers(self):
        entered = threading.Barrier(5)
        release = threading.Event()
        cancelled = threading.Event()
        bridge = Mock()

        def slow_load():
            entered.wait(5)
            release.wait(5)
            return {"items": []}

        bridge.load_config.side_effect = slow_load
        bridge.stop_monitor.side_effect = lambda **_: cancelled.set() or {"monitoring": False}
        bridge.cancel_rehearsal.return_value = {"cancelled": True}
        bridge.system_resumed.return_value = {}
        bridge.prepare_shutdown.return_value = {"ready": True}
        runtime = RailWatchRuntime(bridge=bridge, writer=lambda _: None)

        def send(command, index=0):
            return runtime.handle_line(json.dumps({"id": f"{command}-{index}", "command": command,
                                                   "payload": {"query": "北", "purpose": "quit"}}))

        try:
            loads = [send("loadConfig", i) for i in range(4)]
            entered.wait(5)
            for command in ("stopMonitor", "cancelRehearsal", "systemResumed", "prepareShutdown"):
                send(command).result(timeout=2)
            self.assertTrue(cancelled.is_set())
            self.assertTrue(all(not future.done() for future in loads))
            bridge.cancel_rehearsal.assert_called_once()
            bridge.system_resumed.assert_called_once()
            bridge.prepare_shutdown.assert_called_once()
            self.assertEqual(bridge.prepare_shutdown.call_args.args, ("quit",))
        finally:
            release.set()
            runtime.shutdown()

    def test_stop_during_publication_and_delayed_stop_after_new_start(self):
        self.runtime_with_storage()
        worker = self.bridge._monitor_worker = Mock()
        entered, release = threading.Event(), threading.Event()

        def mark(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))

        with patch.object(self.bridge.order_journal, "mark", mark):
            try:
                old = self.send("old", "startMonitor", config=default_config(), confirmed=True)
                self.assertTrue(entered.wait(3))
                stop = self.send("stop", "stopMonitor")
            finally:
                release.set()
            old.result(timeout=3)
            stop.result(timeout=3)
        self.assertFalse(self.reply("old")["ok"])
        worker.assert_not_called()

        unblock_control, finish_task = threading.Event(), threading.Event()
        running = threading.Event()
        worker.side_effect = lambda *_: running.set() or finish_task.wait(5)
        blocked = self.runtime._control_executor.submit(unblock_control.wait, 5)
        try:
            late = self.send("late", "stopMonitor")
            self.send("new", "startMonitor", config=default_config(), confirmed=True).result(timeout=3)
            self.assertTrue(self.reply("new")["ok"])
            task = self.bridge._task
            self.assertTrue(running.wait(3))
            unblock_control.set()
            blocked.result(timeout=2)
            late.result(timeout=2)
            self.assertFalse(task.cancel.is_set())
            self.send("stop-new", "stopMonitor").result(timeout=2)
            self.assertTrue(task.cancel.is_set())
            self.assertFalse(task.done.is_set())
            self.send("busy", "startMonitor", config=default_config(), confirmed=True).result(timeout=3)
            self.assertFalse(self.reply("busy")["ok"])
        finally:
            unblock_control.set()
            finish_task.set()
            if self.bridge._task:
                self.assertTrue(self.bridge._task.done.wait(3))

    def test_stop_scopes_cover_reconciliation_but_leave_rehearsal_independent(self):
        for cancel in ("stopMonitor", "cancelRehearsal"):
            with self.subTest(cancel=cancel):
                self.runtime_with_storage()
                self.bridge.continue_order = Mock(return_value={})
                self.bridge.rehearse = Mock(return_value={})
                release = threading.Event()
                try:
                    loads = self.block_readers(release)
                    check = self.send("check", "continueOrder", intent_id="id", order_revision="rev")
                    rehearsal = self.send("rehearsal", "rehearse")
                    self.send("stop", cancel).result(timeout=2)
                finally:
                    release.set()
                for future in [*loads, check, rehearsal]:
                    future.result(timeout=3)
                self.assertEqual(self.bridge.continue_order.call_count, int(cancel == "cancelRehearsal"))
                self.assertEqual(self.bridge.rehearse.call_count, int(cancel == "stopMonitor"))

    def test_stop_between_validation_and_ownership_covers_both_other_starts(self):
        for start, stop, target, factory in (
            ("continueOrder", "stopMonitor", "MonitorTask", MonitorTask),
            ("rehearse", "cancelRehearsal", "validate_config", validate_config),
        ):
            with self.subTest(start=start):
                self.runtime_with_storage()
                waiting, release = threading.Event(), threading.Event()
                browser = Mock()
                self.bridge._run_rehearsal = self.bridge._resume_order_worker = browser
                payload = {"config": default_config()}
                if start == "continueOrder":
                    self.bridge.order_journal.begin("pending", OrderIntent(
                        "regular", "G1", "2026-09-24", "北京", "上海", "二等座", ("测试甲",)), {})

                    pending = self.bridge.order_journal.pending()
                    payload = {"intent_id": pending["intent"]["intent_id"], "order_revision": pending["order_revision"]}

                def delayed(*args):
                    result = factory(*args)
                    waiting.set()
                    self.assertTrue(release.wait(5))
                    return result

                with patch("railwatch_bridge." + target, delayed):
                    try:
                        work = self.send("start", start, **payload)
                        self.assertTrue(waiting.wait(3))
                        cancel = self.send("stop", stop)
                    finally:
                        release.set()
                    work.result(timeout=3)
                    cancel.result(timeout=3)
                self.assertTrue(self.reply("stop")["ok"])
                self.assertEqual(self.reply("start")["error"]["class"], "CancelledError")
                self.assertEqual(self.bridge.task_activity()["state"], "idle")
                browser.assert_not_called()

    def test_prepare_cancellation_is_bound_to_its_own_id(self):
        self.runtime_with_storage()
        entered, release = threading.Event(), threading.Event()
        self.bridge.save_config = lambda _: entered.set() or release.wait(5)
        try:
            write = self.send("save", "saveConfig")
            self.assertTrue(entered.wait(2))
            old = self.send("p1", "prepareShutdown", purpose="install")
            self.send("rejected", "saveTripDraft").result(timeout=2)
            self.assertFalse(self.reply("rejected")["ok"])
            self.send("cancel", "cancelShutdown", prepareRequestId="p1").result(timeout=2)
            old.result(timeout=2)
            self.assertTrue(self.reply("cancel")["result"]["resumed"])
            self.assertFalse(self.reply("p1")["result"]["ready"])
        finally:
            release.set()
        write.result(timeout=3)
        self.send("p2", "prepareShutdown", purpose="install").result(timeout=3)
        self.assertTrue(self.reply("p2")["result"]["ready"])
        for name, payload in (("missing", {}), ("stale", {"prepareRequestId": "p1"})):
            self.send(name, "cancelShutdown", **payload).result(timeout=2)
            self.assertFalse(self.reply(name)["result"]["resumed"])
            self.assertTrue(self.bridge._admission_closed)
        self.send("current", "cancelShutdown", prepareRequestId="p2").result(timeout=2)
        self.assertTrue(self.reply("current")["result"]["resumed"])
        self.assertFalse(self.bridge._admission_closed)
        self.assertEqual(self.runtime._pending, {})

    def test_failed_submit_and_cancelled_future_each_release_once(self):
        self.runtime_with_storage()
        with patch.object(self.runtime._trip_bundle_executor, "submit", side_effect=RuntimeError("closed")):
            self.send("failed", "saveConfig").result(timeout=2)
        release = threading.Event()
        try:
            loads = self.block_readers(release)
            cancelled = self.send("queued", "saveTripDraft")
            self.assertTrue(cancelled.cancel())
        finally:
            release.set()
        for future in loads:
            future.result(timeout=3)
        self.assertFalse(self.reply("failed")["ok"])
        self.assertFalse(self.reply("queued")["ok"])
        self.assertEqual(self.runtime._pending, {})

    def test_clear_and_install_do_not_overtake_queued_station_cache_writes(self):
        self.runtime_with_storage()
        release = threading.Event()
        self.bridge.search_stations = Mock(return_value={})
        blocker = self.runtime._station_executor.submit(release.wait, 5)
        try:
            write = self.send("cache", "searchStations", query="北")
            self.send("clear", "clearLocalData").result(timeout=2)
            self.assertFalse(self.reply("clear")["ok"])
            self.send("prepare", "prepareShutdown", purpose="install", timeoutMs=100).result(timeout=2)
            self.assertFalse(self.reply("prepare")["result"]["ready"])
        finally:
            release.set()
        blocker.result(timeout=2)
        write.result(timeout=2)
        self.assertTrue(self.reply("cache")["ok"])


class ReviewEventOrderingTests(unittest.TestCase):
    def test_review_flush_cannot_be_overtaken_by_later_events(self):
        for writer in ("telemetry", "mark", "result"):
            with self.subTest(writer=writer), tempfile.TemporaryDirectory() as directory:
                journal = OrderJournal(Path(directory) / "orders.sqlite3")
                intent = OrderIntent("regular", "G101", "2026-10-02", "北京", "上海", "二等座", ("测试",))
                journal.begin("run", intent, {})
                journal.mark("run", "target_sale", detail={"target_at": None})
                journal.record_telemetry("run", "query_click")
                if writer != "telemetry":
                    journal.record_telemetry("run", "query_result")
                connection = journal.connection
                detached, release, attempted = threading.Event(), threading.Event(), threading.Event()

                @contextmanager
                def delayed_connection():
                    if threading.current_thread().name.startswith("review-flush"):
                        detached.set()
                        if not release.wait(5):
                            raise RuntimeError("test writer was not released")
                    with connection() as db:
                        yield db

                def later_event():
                    attempted.set()
                    if writer == "telemetry":
                        journal.record_telemetry("run", "query_result")
                        journal.mark("run", "inventory_found")
                    elif writer == "mark":
                        journal.mark("run", "inventory_found")
                    else:
                        journal.record(intent, OrderResult("unknown"))

                with patch.object(journal, "connection", delayed_connection), \
                        ThreadPoolExecutor(1, thread_name_prefix="review-flush") as reader, \
                        ThreadPoolExecutor(1, thread_name_prefix="monitor") as monitor:
                    first = reader.submit(journal.flush_telemetry)
                    try:
                        self.assertTrue(detached.wait(2))
                        second = monitor.submit(later_event)
                        self.assertTrue(attempted.wait(2))
                        # No later event may commit while the earlier batch is held.
                        threading.Event().wait(.05)
                        self.assertFalse(second.done())
                    finally:
                        release.set()
                    first.result(timeout=2)
                    second.result(timeout=2)
                with connection() as db:
                    stages = [row[0] for row in db.execute("SELECT stage FROM order_events ORDER BY sequence")]
                self.assertLess(stages.index("query_click"), stages.index("query_result"))
                self.assertLess(stages.index("query_result"), stages.index("order_result" if writer == "result" else "inventory_found"))
                review = build_run_review(journal.run_events("run"))
                self.assertIsNotNone(next(s["duration_ms"] for s in review["segments"] if s["id"] == "query"))

    def test_failed_flush_retains_batch_without_duplication_on_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = OrderJournal(Path(directory) / "orders.sqlite3")
            journal.record_telemetry("run", "query_click")
            with patch.object(journal, "connection", side_effect=sqlite3.OperationalError("busy")):
                with self.assertRaises(sqlite3.OperationalError):
                    journal.flush_telemetry()
            journal.record_telemetry("run", "query_result")
            self.assertEqual(journal.flush_telemetry(), 2)
            self.assertEqual(journal.flush_telemetry(), 0)


class ReviewDirectoryTests(unittest.TestCase):
    def test_concurrent_probes_use_distinct_files_and_remove_only_their_own(self):
        with tempfile.TemporaryDirectory() as directory:
            create = tempfile.NamedTemporaryFile
            barrier = threading.Barrier(2)
            paths = []

            @contextmanager
            def synchronized_probe(*args, **kwargs):
                with create(*args, **kwargs) as handle:
                    paths.append(handle.name)
                    barrier.wait(5)
                    yield handle

            with patch("railwatch_system.tempfile.NamedTemporaryFile", synchronized_probe), ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(inspect_data_dir, directory) for _ in range(2)]
                results = [future.result(timeout=6) for future in futures]
            self.assertEqual(len(set(paths)), 2)
            self.assertTrue(all(result["data_dir_writable"] for result in results))
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
