"""Scheduled-start latency and safety, using fake time and isolated state."""
import tempfile
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from gui_12306_0 import TicketMonitor
from railwatch_bridge import RailWatchBridge
from railwatch_orders import OrderJournal
from railwatch_policies import QUERY_STRATEGIES
from railwatch_query import QueryExecutor
from railwatch_task import MonitorTask
from railwatch_dates import beijing_now


CONFIG = {"timer_enabled": True, "_target_timestamp": 1000.0, "burst_window_seconds": 45,
          "date": "2026-09-10", "date_range": "±1天", "from_station_cn": "北京",
          "to_station_cn": "上海", "interval": 3, "smart_rate": True, "request_mode": "fast"}


class TimedStartTests(unittest.TestCase):
    def monitor(self, **changes):
        clock = Mock()
        clock.server_timestamp.return_value = 1000.0
        monitor = TicketMonitor(Mock(), {**CONFIG, **changes}, server_time_sync=clock,
                                log_callback=lambda _: None)
        return monitor

    def test_focus_keeps_selected_date_and_snapshot_throughout_sale_window(self):
        monitor = self.monitor()
        for now, loop in ((900, 1), (1000, 2), (1045, 3)):
            monitor.server_time_sync.server_timestamp.return_value = now
            monitor._apply_loop_date(loop)
            self.assertEqual(monitor.cfg["date"], CONFIG["date"])
        monitor.driver.execute_script.assert_called_once()
        monitor.server_time_sync.server_timestamp.return_value = 1046
        monitor._apply_loop_date(4)
        self.assertEqual(monitor.cfg["date"], "2026-09-09")

    def test_expired_target_does_not_silently_buy_another_date(self):
        monitor = self.monitor()
        monitor.date_provider = lambda: ["2026-09-11"]
        with self.assertRaisesRegex(ValueError, "定时目标乘车日期"):
            monitor._apply_loop_date(1)
        monitor.driver.execute_script.assert_not_called()

    def test_untimed_rotation_and_original_order_fallback_are_preserved(self):
        monitor = self.monitor(timer_enabled=False)
        monitor._apply_loop_date(1)
        self.assertEqual(monitor.cfg["date"], "2026-09-09")
        monitor.cfg["timer_enabled"] = True
        monitor._prefer_alternate, monitor._fallback_date = True, "2026-09-11"
        monitor._apply_loop_date(2)
        self.assertEqual(monitor.cfg["date"], "2026-09-11")

    def test_prewarming_fills_once_without_click_and_start_reuses_preparation(self):
        monitor = self.monitor()
        monitor._fill_query_params = Mock(return_value=True)
        monitor.click_query_button = Mock()
        with patch("gui_12306_0.WebDriverWait") as wait:
            self.assertTrue(monitor.prepare())
            monitor.should_stop = lambda: True
            monitor.run()
            self.assertEqual(wait.call_count, 1)
        monitor._fill_query_params.assert_called_once()
        monitor.click_query_button.assert_not_called()

    def test_failed_or_cancelled_preparation_does_not_arm_the_monitor(self):
        monitor = self.monitor()
        monitor._fill_query_params = Mock(return_value=False)
        with patch("gui_12306_0.WebDriverWait"), self.assertRaises(ValueError):
            monitor.prepare()
        self.assertFalse(monitor._prepared)
        monitor.should_stop = lambda: True
        monitor.driver.reset_mock()
        self.assertFalse(monitor.prepare())
        monitor.driver.execute_script.assert_not_called()

    def test_sale_cadence_counts_response_time_but_never_catches_up_in_parallel(self):
        monitor = self.monitor()
        monitor._sleep = Mock()
        monitor._last_query_started = 20
        for now, expected in ((21.2, 1.8), (25, 0)):
            with patch("gui_12306_0.time.monotonic", return_value=now):
                monitor._wait_next_query(3)
            self.assertAlmostEqual(monitor._sleep.call_args.args[0], expected)
        monitor.server_time_sync.server_timestamp.return_value = 1046
        monitor._wait_next_query(3)
        monitor._sleep.assert_called_with(3)

    def test_button_wait_does_not_consume_the_request_interval(self):
        monitor = self.monitor()
        elapsed = [10.0]
        def click():
            elapsed[0] += 5
            return True
        monitor.click_query_button = click
        monitor._sleep = Mock()
        with patch("gui_12306_0.time.monotonic", lambda: elapsed[0]):
            monitor._timed_query_click()
            monitor._wait_next_query(3)
        monitor._sleep.assert_called_once_with(3)

    def test_http_cooldown_is_not_shortened_by_the_sale_cadence(self):
        monitor = self.monitor()
        monitor.query_executor = Mock()
        monitor._fill_query_params = Mock(return_value=True)
        monitor._sleep = Mock()
        monitor._wait_next_query = Mock(side_effect=AssertionError("cooldown bypassed"))
        monitor.query_executor.execute.return_value = {
            "status": "rate_limited", "retry_after_seconds": 120, "reason": "HTTP 429"}
        self.assertFalse(monitor._run_single_loop(1, 3))
        monitor._sleep.assert_called_once_with(120)
        monitor._wait_next_query.assert_not_called()

    def test_scheduler_wake_does_not_commit_and_timestamp_survives_later_flush(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = RailWatchBridge(directory, event_callback=lambda _: None)
            try:
                bridge._task = MonitorTask({})
                with patch("railwatch_bridge.time.time", return_value=1000), \
                     patch("railwatch_bridge.time.monotonic", return_value=20), \
                     patch.object(bridge.order_journal, "connection", side_effect=AssertionError("disk on deadline")):
                    self.assertTrue(bridge._wait_for_target_timestamp(1000, {}))
                bridge.order_journal.flush_telemetry()
                with bridge.order_journal.connection() as db:
                    self.assertEqual(db.execute("SELECT stage,at,monotonic FROM order_events").fetchall(),
                                     [("scheduler_wake", 1000, 20)])
            finally:
                bridge._task.done.set()
                bridge.notification_service.close()

    def test_small_telemetry_batch_cannot_force_a_deadline_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = OrderJournal(directory + "/orders.sqlite3", telemetry_batch_size=1)
            with patch.object(journal, "connection", side_effect=AssertionError("disk on deadline")):
                journal.record_telemetry("run", "scheduler_wake")
            journal.flush_telemetry()
            with self.assertRaises(ValueError):
                journal.record_telemetry("run", "regular_submit")


def presale_row(train="G101", seats=None, **flags):
    return {"train": train, "element": Mock(), "alternate_available": {},
            "seats": {"二等座": "*", "一等座": "*", "商务座": "--", **(seats or {})},
            "presale": {"stars": 2, "sale_text": True, "label": "12点起售", "book": False, **flags}}


class SaleRetryTests(unittest.TestCase):
    """Explicit pre-sale evidence shortens only a few queries right after the sale time."""

    def monitor(self, rows=None, now=1000.5, **changes):
        clock = Mock()
        clock.server_timestamp.return_value = now
        logs = []
        monitor = TicketMonitor(Mock(), {**CONFIG, "train_code": "G101,G102", "seat_keyword": "二等座", **changes},
                                server_time_sync=clock, log_callback=logs.append)
        monitor.logs = logs
        monitor.query_executor = Mock()
        monitor.query_executor.execute.return_value = {"status": "ok"}
        monitor.query_executor.current.return_value = True
        monitor._fill_query_params = Mock(return_value=True)
        monitor._dismiss_query_blockers = Mock(return_value="未到起售时间")
        monitor._find_hit_row = Mock(return_value=None)
        monitor.row_parser.snapshot_rows = Mock(return_value=[presale_row()] if rows is None else rows)
        monitor._sleep = Mock()
        return monitor

    def waits(self, monitor, rounds, interval=3):
        for loop in range(1, rounds + 1):
            self.assertFalse(monitor._run_single_loop(loop, interval))
        return [call.args[0] for call in monitor._sleep.call_args_list]

    def test_presale_rows_retry_after_one_second_up_to_the_limit(self):
        monitor = self.monitor()
        self.assertEqual(self.waits(monitor, 3), [1, 1, 3])
        self.assertIn("官方页面仍显示未开售，1 秒后重查（1/2）", monitor.logs)
        self.assertIn("官方页面仍显示未开售，1 秒后重查（2/2）", monitor.logs)
        monitor._find_hit_row.assert_called()  # Matching still inspects every round.

    def fallback(self, countdown_until=24., **changes):
        monitor = self.monitor(**{"request_mode": "conservative", "interval": 6, "train_code": "G101", **changes})
        monitor.prefill_countdown_until = countdown_until
        monitor.click_query_button = Mock(return_value=True)
        def query(click, *args, **kwargs):
            self.assertTrue(click())
            return {"status": "ok", "requests": 1}
        monitor.query_executor.execute.side_effect = query
        return monitor

    def test_first_regular_interval_after_countdown_fallback_uses_preset_floor_once(self):
        for mode, base, minimum in (("conservative", 6, 5), ("balanced", 5, 4), ("fast", 3, 3)):
            with self.subTest(mode=mode), patch("gui_12306_0.time.monotonic", return_value=100):
                monitor = self.fallback(request_mode=mode, interval=base)
                regular = base * 1.2
                self.assertEqual(self.waits(monitor, 4, regular), [1, 1, minimum, regular])
                self.assertEqual(monitor._sale_retries, 2)
                self.assertEqual(monitor.rate_limiter.current_interval, base)

    def test_fallback_still_counts_processing_and_records_the_actual_plan(self):
        monitor = self.fallback()
        monitor.order_journal = Mock()
        now = [20.]
        def snapshot(seats):
            now[0] += 1.387
            return [presale_row()]
        monitor.row_parser.snapshot_rows.side_effect = snapshot
        with patch("gui_12306_0.time.monotonic", lambda: now[0]):
            waits = self.waits(monitor, 3, 7.16)
        self.assertEqual(waits[:2], [0, 0])
        self.assertAlmostEqual(waits[2], 3.613)
        detail = [call.kwargs["detail"] for call in monitor.order_journal.record_telemetry.call_args_list
                  if call.args[1] == "query_timing"][-1]
        self.assertEqual(detail["sale_retry"], {"evidence": "rows", "retry": None, "regular_ms": 7160,
                                                "interval_ms": 5000, "wait_ms": 3613})

    def test_fallback_does_not_advance_a_query_past_the_displayed_countdown_or_add_wait(self):
        for remaining, expected in ((4, 5), (5.75, 5.75), (8, 7.2)):
            with self.subTest(remaining=remaining), patch("gui_12306_0.time.monotonic", return_value=100):
                self.assertEqual(self.waits(self.fallback(countdown_until=100 + remaining), 3, 7.2),
                                 [1, 1, expected])

    def test_fallback_preserves_other_paths_custom_settings_and_missing_targets(self):
        for changes in ({"countdown_until": None}, {"smart_rate": False},
                        {"request_mode": "legacy"}, {"interval": 7}, {"train_code": "G101,G102"}):
            with self.subTest(changes=changes), patch("gui_12306_0.time.monotonic", return_value=100):
                self.assertEqual(self.waits(self.fallback(**changes), 3, 7.2), [1, 1, 7.2])

    def test_fallback_requires_consecutive_confirmed_queries_and_no_backoff(self):
        for signal in ("prompt", "unknown_requests", "empty", "timeout", "risk", "disabled", "late"):
            with self.subTest(signal=signal), patch("gui_12306_0.time.monotonic", return_value=100):
                monitor = self.fallback()
                if signal in ("prompt", "unknown_requests", "empty"):
                    first = {"prompt": {"status": "not_on_sale", "requests": 1},
                             "unknown_requests": {"status": "ok"}, "empty": {"status": "empty"}}[signal]
                    results = iter([first] + [{"status": "ok", "requests": 1}] * 3)
                    monitor.query_executor.execute.side_effect = lambda click, *a, **kw: click() and next(results)
                elif signal == "timeout":
                    monitor.rate_limiter.on_timeout()
                elif signal == "risk":
                    monitor.rate_limiter.on_error("操作过快")
                elif signal == "disabled":
                    monitor._sale_retry_disabled = True
                elif signal == "late":
                    monitor.server_time_sync.server_timestamp.return_value = 1011
                expected = [1, 7.2] if signal == "empty" else [7.2, 7.2]
                self.assertEqual(self.waits(monitor, 4, 7.2)[-2:], expected)

    def test_zero_retry_budget_disables_the_fallback_adjustment(self):
        with patch.dict(QUERY_STRATEGIES["sale_start"], presale_retry_limit=0), \
             patch("gui_12306_0.time.monotonic", return_value=100):
            self.assertEqual(self.waits(self.fallback(), 3, 7.2), [7.2] * 3)

    def test_retry_applies_only_within_the_window_after_the_sale_time(self):
        for now, waits in ((999.0, [3]), (1000.0, [1]), (1010.0, [1]), (1010.5, [3]), (1050.0, [3])):
            with self.subTest(now=now):
                self.assertEqual(self.waits(self.monitor(now=now), 1), waits)

    def test_prompt_counts_only_when_the_query_was_sent_and_a_local_prompt_reloads(self):
        for requests, waits, reload in ((1, [1], False), (0, [3], True), (None, [3], False)):
            with self.subTest(requests=requests):
                monitor = self.monitor()
                monitor.query_executor.execute.return_value = {
                    "status": "not_on_sale", "reason": "未到起售时间", "requests": requests}
                self.assertEqual(self.waits(monitor, 1), waits)
                self.assertIs(monitor._needs_navigation, reload)
                monitor.row_parser.snapshot_rows.assert_not_called()
                monitor.query_executor.execute.return_value = {"status": "ok"}
                self.waits(monitor, 1)
                self.assertEqual(monitor.driver.get.call_count, int(reload))

    def test_rate_limit_and_human_action_disable_fast_retries(self):
        monitor = self.monitor()
        monitor.query_executor.execute.return_value = {"status": "rate_limited", "retry_after_seconds": 5,
                                                       "reason": "HTTP 429"}
        self.assertFalse(monitor._run_single_loop(1, 3))
        monitor.query_executor.execute.return_value = {"status": "ok"}
        self.assertFalse(monitor._run_single_loop(2, 3))
        waits = [call.args[0] for call in monitor._sleep.call_args_list]
        self.assertGreaterEqual(waits[0], 5)
        self.assertEqual(waits[1], 3)
        monitor = self.monitor()
        monitor._signal_human_action("", "请完成核验")
        self.assertEqual(self.waits(monitor, 1), [3])

    def test_partial_missing_or_empty_rows_are_not_presale_evidence(self):
        cases = {
            "one row bookable": [presale_row(), presale_row("G102", {"二等座": "有"}, sale_text=False, book=True)],
            "one row sold out": [presale_row(), presale_row("G102", {"二等座": "无"})],
            "one row waitlist": [presale_row(), {**presale_row("G102"), "alternate_available": {"二等座": True}}],
            "booking link": [presale_row(book=True)],
            "no sale label": [presale_row(sale_text=False, label=None)],
            "no target rows": [presale_row("G103")],
            "no rows": [],
        }
        for name, rows in cases.items():
            with self.subTest(name):
                self.assertEqual(self.waits(self.monitor(rows), 1), [3])
        monitor = self.monitor()
        monitor.query_executor.execute.return_value = {"status": "empty"}
        self.assertEqual(self.waits(monitor, 1), [3])
        # Without a train filter every visible row is a target row.
        self.assertEqual(self.waits(self.monitor([presale_row("G103")], train_code=""), 1), [1])

    def test_faster_configured_and_untimed_cadences_are_unchanged(self):
        # Smart rate off can query faster than the retry; the retry never slows it.
        monitor = self.monitor(smart_rate=False)
        self.assertEqual(self.waits(monitor, 1, interval=.8), [.8])
        self.assertIn("官方页面仍显示未开售，0.8 秒后重查（1/2）", monitor.logs)
        monitor = self.monitor(timer_enabled=False)
        self.assertEqual(self.waits(monitor, 1), [3])
        monitor.query_executor.execute.return_value = {"status": "not_on_sale", "requests": 1}
        self.assertEqual(self.waits(monitor, 2), [3, 3, 3])
        self.assertFalse(any("重查" in line for line in monitor.logs))

    def test_evidence_and_retry_are_recorded_with_the_query(self):
        monitor = self.monitor()
        monitor.order_journal = Mock()
        self.waits(monitor, 3)
        details = [call.kwargs["detail"] for call in monitor.order_journal.record_telemetry.call_args_list
                   if call.args[1] == "query_timing"]
        self.assertEqual([detail["sale_retry"] for detail in details],
                         [{"evidence": "rows", "retry": 1}, {"evidence": "rows", "retry": 2},
                          {"evidence": "rows", "retry": None}])


class TemporaryQueryRecoveryTests(unittest.TestCase):
    def monitor(self, **changes):
        monitor = SaleRetryTests.monitor(self, rows=[], auto_submit=True, **changes)
        monitor.human_action = Mock()
        monitor.query_executor.execute.return_value = {"status": "transient_error", "reason": "网络超时，请重试"}
        monitor.query_executor.dismiss_transient_error.return_value = True
        monitor.query_executor.inspect_dialog.return_value = {"kind": "none", "text": ""}
        return monitor

    waits = SaleRetryTests.waits

    def test_temporary_outage_backs_off_without_human_action_or_booking(self):
        monitor = self.monitor(smart_rate=False)
        self.assertEqual(self.waits(monitor, 6), [6, 12, 24, 48, 60, 60])
        monitor.human_action.assert_not_called()
        monitor._find_hit_row.assert_not_called()
        self.assertTrue(monitor._sale_retry_disabled)
        self.assertFalse(monitor._needs_navigation)

    def test_success_resets_consecutive_temporary_errors(self):
        monitor = self.monitor(smart_rate=False)
        self.assertEqual(self.waits(monitor, 2), [6, 12])
        monitor.query_executor.execute.return_value = {"status": "empty"}
        self.assertFalse(monitor._run_single_loop(3, 3))
        monitor.query_executor.execute.return_value = {"status": "transient_error", "reason": "系统忙，请稍后再试"}
        self.assertFalse(monitor._run_single_loop(4, 3))
        self.assertEqual(monitor._sleep.call_args.args[0], 6)
        monitor.human_action.assert_not_called()

    def test_captcha_replacing_error_before_or_during_cooldown_stops(self):
        for dialogs in ([{"kind": "human_action", "text": "验证码"}],
                        [{"kind": "none", "text": ""}, {"kind": "human_action", "text": "验证码"}]):
            with self.subTest(dialogs=dialogs):
                monitor = self.monitor()
                monitor.query_executor.inspect_dialog.side_effect = dialogs
                self.assertTrue(monitor._run_single_loop(1, 3))
                monitor.human_action.assert_called_once()
                monitor._find_hit_row.assert_not_called()

    def test_stop_during_cooldown_never_requests_manual_recovery(self):
        monitor = self.monitor()
        stopped = [False]
        monitor.should_stop = lambda: stopped[0]
        monitor._sleep.side_effect = lambda seconds: stopped.__setitem__(0, True)
        self.assertTrue(monitor._run_single_loop(1, 3))
        monitor.human_action.assert_not_called()
        monitor._find_hit_row.assert_not_called()

    def test_recovery_requires_timed_automatic_submission_and_safe_dismissal(self):
        for changes in ({"timer_enabled": False}, {"auto_submit": False}, {"dismiss": False}):
            with self.subTest(changes=changes):
                monitor = self.monitor()
                if "dismiss" in changes:
                    monitor.query_executor.dismiss_transient_error.return_value = False
                else:
                    monitor.cfg.update(changes)
                    monitor.auto_submit = monitor.cfg["auto_submit"]
                self.assertTrue(monitor._run_single_loop(1, 3))
                monitor.human_action.assert_called_once()
                monitor._sleep.assert_not_called()


class OvernightWorkerTests(unittest.TestCase):
    def test_waitlist_rechecks_date_after_waiting_across_midnight(self):
        from railwatch_alternate_editor import AlternateEditor
        from railwatch_order_page import OrderPage

        day = "2026-10-03"
        clock = [datetime.fromisoformat(day + "T23:59:59+08:00").timestamp()]
        button = Mock()
        editor = AlternateEditor(OrderPage(Mock()), {"_confirmed_dates": [day, "2026-10-04"]})
        editor.read = Mock(return_value={"date": "2026-10-04", "resultRoot": object(),
                                         "dates": [{"date": day, "enabled": True, "button": button}]})
        def wait():
            clock[0] += 2
        editor._wait_query = wait
        editor.page.poll = Mock(return_value=False)
        with patch("railwatch_alternate_editor.time.time", side_effect=lambda: clock[0]), self.assertRaises(ValueError):
            editor.select_date(day)
        button.click.assert_not_called()

    def test_midnight_never_expands_confirmed_query_or_waitlist_dates(self):
        from railwatch_orders import OrderResult

        before = datetime.fromisoformat("2026-10-03T23:59:59+08:00").timestamp()
        dates = ["2026-10-16", "2026-10-17"]
        cfg = {"date": "2026-10-17", "date_range": "±1天", "from_station_cn": "北京", "to_station_cn": "上海",
               "train_code": "G101", "seat_keyword": "二等座", "passengers": "张三", "alternate_mode": "multiple"}
        with tempfile.TemporaryDirectory() as directory:
            bridge = RailWatchBridge(directory)
            self.addCleanup(bridge.notification_service.close)
            with patch("railwatch_bridge.time.time", return_value=before), patch("railwatch_bridge.threading.Thread"):
                bridge.start_monitor(cfg, confirmed=True, expected_dates=dates)
            task = bridge._task
            current = lambda: bridge._valid_dates(task.config, before + 2)
            self.assertEqual(current(), dates)
            monitor = TicketMonitor(Mock(), task.config, date_provider=current, order_journal=bridge.order_journal,
                                    log_callback=Mock(), human_action_callback=Mock())
            monitor._apply_loop_date(1)
            monitor.row_parser.selected_route = Mock(return_value=None)
            monitor.alternate_flow.try_alternate_order = Mock(return_value=OrderResult("unknown"))
            monitor.execution_allowed = lambda kind: True
            monitor._execute_order(("G101", "二等座", "候补", Mock(), Mock(), "alternate"))
            self.assertEqual(bridge.order_journal.pending()["config"]["_alternate_dates"], dates)
            with self.assertRaises(ValueError):
                bridge._valid_dates(task.config, datetime.fromisoformat("2026-10-18T00:00:00+08:00").timestamp())

    def run_worker(self, date_range, *, wake_at="2026-10-04T08:00:00+08:00"):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        bridge = RailWatchBridge(directory.name, event_callback=lambda _: None)
        self.addCleanup(bridge.notification_service.close)
        target = datetime.fromisoformat("2026-10-04T08:00:00+08:00").timestamp()
        clock = [datetime.fromisoformat("2026-10-03T23:50:00+08:00").timestamp()]
        config = {**CONFIG, "date": "2026-10-18", "date_range": date_range,
                  "_target_timestamp": target, "sale_at": "2026-10-04T08:00:00+08:00"}
        task = MonitorTask(config, target)
        bridge._task = task
        bridge.driver = Mock()
        bridge.driver.execute_script.return_value = {
            "page": "prepared", "values": ["北京", "BJP", "上海", "SHH", config["date"]]}
        bridge._ensure_driver = Mock(return_value=bridge.driver)
        fill = Mock(return_value=True)
        bridge._make_param_filler = Mock(return_value=fill)
        bridge._prepare_query_page = Mock(return_value=True)
        bridge._start_monitor_heartbeat = Mock()
        bridge.server_time_sync = Mock()
        bridge.server_time_sync.server_timestamp.side_effect = lambda: clock[0]
        monitors, queries = [], []

        def make_monitor(*args, **kwargs):
            monitor = TicketMonitor(*args, **kwargs)
            def query(*_, **__):
                queries.append((clock[0], monitor.cfg["date"]))
                task.cancel.set()
                return {"status": "cancelled"}
            monitor.query_executor.execute = Mock(side_effect=query)
            monitors.append(monitor)
            return monitor

        def wake(*_):
            self.assertEqual(queries, [])
            self.assertTrue(monitors[0]._prepared)
            self.assertEqual(fill.call_args.args[-1], "2026-10-18")
            clock[0] = datetime.fromisoformat(wake_at).timestamp()
            return True

        bridge._wait_for_target_timestamp = Mock(side_effect=wake)
        with patch("railwatch_bridge.time.time", side_effect=lambda: clock[0]), \
             patch("railwatch_bridge.beijing_now", side_effect=lambda stamp=None: beijing_now(clock[0] if stamp is None else stamp)), \
             patch("railwatch_bridge.TicketMonitor", side_effect=make_monitor), \
             patch("gui_12306_0.WebDriverWait"):
            self.assertIn(config["date"], bridge._valid_dates(config, target))
            bridge._monitor_worker(dict(config), task)
        return bridge, task, queries, target

    def test_tomorrow_sale_prepares_and_queries_selected_date_only_at_deadline(self):
        for date_range in ("单日", "±1天"):
            with self.subTest(date_range=date_range):
                bridge, task, queries, target = self.run_worker(date_range)
                bridge._wait_for_target_timestamp.assert_called_once()
                self.assertEqual(queries, [(target, "2026-10-18")])
                self.assertNotEqual(task.status, "error")

    def test_prepared_date_is_revalidated_after_waiting(self):
        bridge, task, queries, _ = self.run_worker("单日", wake_at="2026-10-19T08:00:00+08:00")
        bridge._wait_for_target_timestamp.assert_called_once()
        self.assertEqual(queries, [])
        self.assertEqual(task.status, "error")
        self.assertIn("所有出行日期均无效", bridge.state.status_message)


class QueryArmingTests(unittest.TestCase):
    def test_temporary_banner_waits_for_inflight_response_before_retry_decision(self):
        form = {"page": "one", "values": ["北京", "BJP", "上海", "SHH", "2026-09-10"]}
        dialog = {"kind": "transient_error", "text": "网络超时，请重试"}
        driver = Mock()
        driver.execute_script.side_effect = [
            {"form": form, "dialog": {"kind": "none"}, "armed": True},
            {"form": form, "dialog": dialog, "status": {"status": "pending", "requests": 1, "responseFinished": False}},
            {"form": form, "dialog": dialog, "status": {"status": "invalid", "http_status": 429, "retry_after": "120"}},
        ]
        wait = Mock()
        result = QueryExecutor(driver, wait=wait).execute(lambda: True, 1)
        self.assertEqual((result["status"], result["retry_after_seconds"]), ("rate_limited", 120))
        wait.assert_called_once()
        self.assertEqual(driver.execute_script.call_count, 3)

    def test_temporary_banner_never_overrides_official_cooldown(self):
        form = {"page": "one", "values": ["北京", "BJP", "上海", "SHH", "2026-09-10"]}
        for code, header, expected in ((429, "120", "rate_limited"), (429, None, "rate_limited"),
                                       (503, "90", "server_backoff")):
            with self.subTest(code=code, header=header):
                driver = Mock()
                driver.execute_script.side_effect = [
                    {"form": form, "dialog": {"kind": "none"}, "armed": True},
                    {"form": form, "dialog": {"kind": "transient_error", "text": "系统忙，请稍后再试"},
                     "status": {"status": "invalid", "http_status": code, "retry_after": header}},
                ]
                result = QueryExecutor(driver).execute(lambda: True, 1)
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["retry_after_seconds"], int(header) if header else None)
                self.assertEqual(driver.execute_script.call_count, 2)

    def test_one_browser_command_arms_before_click_and_still_waits_for_fresh_result(self):
        driver, clicks = Mock(), []
        form = {"page": "one", "values": ["北京", "BJP", "上海", "SHH", "2026-09-10"]}
        driver.execute_script.side_effect = [
            {"form": form, "dialog": {"kind": "none"}, "armed": True},
            {"form": form, "dialog": {"kind": "none"}, "status": {"status": "ok", "revision": 1}},
        ]
        result = QueryExecutor(driver).execute(lambda: clicks.append(driver.execute_script.call_count) or True, 1)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(clicks, [1])
        self.assertEqual(driver.execute_script.call_count, 2)

    def test_blockers_incomplete_form_and_cancellation_never_click(self):
        form = {"page": "one", "values": ["北京", "BJP", "上海", "SHH", "2026-09-10"]}
        for armed in (
            {"form": form, "dialog": {"kind": "human_action", "text": "核验"}, "armed": False},
            {"form": {"values": [None] * 5}, "dialog": {"kind": "none"}, "armed": False},
            {"form": form, "dialog": {"kind": "none"}, "armed": False},
        ):
            driver, click = Mock(), Mock()
            driver.execute_script.return_value = armed
            self.assertIn(QueryExecutor(driver).execute(click, 1)["status"], ("human_action", "invalid"))
            click.assert_not_called()
        driver, click = Mock(), Mock()
        self.assertEqual(QueryExecutor(driver, stop_check=lambda: True).execute(click, 1)["status"], "cancelled")
        driver.execute_script.assert_not_called()
        click.assert_not_called()


if __name__ == "__main__":
    unittest.main()
