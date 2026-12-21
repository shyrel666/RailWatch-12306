"""启动前已购行程检查：只读，未能完整核实即停止自动交易。"""
from contextlib import nullcontext
import datetime as dt
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException, TimeoutException

from railwatch_bridge import RailWatchBridge
from railwatch_order_page import OrderPage, stations_in_order
from railwatch_orders import OrderIntent
from railwatch_policies import ORDER_POLICIES, validate_order_policies
from railwatch_task import BrowserTabRestoreError, MonitorTask, TaskCancelled, browser_tab_restore_failed, is_session_lost
from railwatch_train_schedules import TrainSchedules
from railwatch_trip_check import (ORDER_URL, TAB_STATE_JS, describe_trip, read_existing_orders, trip_conflicts)

BEIJING = dt.timezone(dt.timedelta(hours=8))
SALE = dt.datetime(2026, 11, 10, 16, 15, tzinfo=BEIJING).timestamp()
CONFIG = {"from_station_cn": "天津西", "to_station_cn": "大兴机场", "date": "2026-11-24", "date_range": "单日",
          "train_code": "G8846", "seat_keyword": "二等座", "passengers": "样本乘客1",
          "timer_enabled": True, "auto_submit": True, "auto_alternate": False,
          "sale_at": "2026-11-10T16:15:00+08:00", "interval": 3, "smart_rate": True}
DATES = ["2026-11-24"]


def card(**changes):
    """What OrderPage.snapshot reads from the real paid card sampled on 2026-11-10."""
    record = {"order_id": "EDEMOORDER1", "kind": "regular", "state": "已支付 退票", "state_conflict": False,
              "payment": False, "passengers": ["样本乘客1"], "train_codes": ["G8846"],
              "text": "天津西 大兴机场 G8846 2026-11-24 13:24 开 样本乘客1 打印信息单 居民身份证 "
                      "二等座 01车01A号 成人票 46.5元 已支付 退票"}
    record.update(changes)
    return record


class TripConflictTests(unittest.TestCase):
    def test_same_passenger_date_and_target_train_is_the_trip_the_task_would_buy_again(self):
        found = trip_conflicts([card()], CONFIG, DATES)
        self.assertEqual(found, [{"train": "G8846", "date": "2026-11-24",
                                  "from_station": "天津西", "to_station": "大兴机场"}])
        self.assertEqual(describe_trip(found[0]), "G8846 2026-11-24 天津西 → 大兴机场")
        self.assertNotIn("样本乘客1", json.dumps(found, ensure_ascii=False))
        self.assertNotIn("EDEMOORDER1", json.dumps(found, ensure_ascii=False))

    def test_target_train_matches_even_when_the_task_names_cities(self):
        found = trip_conflicts([card()], {**CONFIG, "from_station_cn": "天津", "to_station_cn": "北京"}, DATES)
        self.assertEqual(found, [{"train": "G8846", "date": "2026-11-24", "from_station": "", "to_station": ""}])
        self.assertEqual(describe_trip(found[0]), "G8846 2026-11-24")

    def test_another_train_counts_only_on_an_exact_station_pair(self):
        other = {**CONFIG, "train_code": "G8848"}
        self.assertEqual(trip_conflicts([card()], other, DATES)[0]["train"], "G8846")
        # Same city, different station: unknown whether it is the same trip, so no stop.
        for changes in ({"from_station_cn": "天津"}, {"to_station_cn": "北京大兴"}, {"from_station_cn": "天津南"},
                        {"from_station_cn": "大兴机场", "to_station_cn": "天津西"}):
            with self.subTest(changes=changes):
                self.assertEqual(trip_conflicts([card()], {**other, **changes}, DATES), [])
        city = {**other, "from_station_cn": "天津", "to_station_cn": "北京"}
        pair = [("天津西", "大兴机场")]
        self.assertEqual(trip_conflicts([card()], city, DATES, pair), [])
        scoped = {("天津", "北京", DATES[0]): pair}
        self.assertEqual(trip_conflicts([card()], city, DATES, scoped)[0]["from_station"], "天津西")

    def test_numeric_fare_does_not_block_an_unrelated_transfer(self):
        config = {**CONFIG, "train_code": "1461", "from_station_cn": "大兴机场", "to_station_cn": "北京西"}
        paid = card(text=card()["text"] + " 1461元")
        self.assertEqual(trip_conflicts([paid], config, DATES), [])
        paid["train_codes"] = ["1461"]
        self.assertEqual(trip_conflicts([paid], config, DATES)[0]["train"], "1461")

    def test_only_a_configured_passenger_on_a_task_date_counts(self):
        self.assertEqual(trip_conflicts([card(passengers=["别人"])], CONFIG, DATES), [])
        both = {**CONFIG, "passengers": "样本乘客1,样本乘客2"}
        self.assertEqual(len(trip_conflicts([card()], both, DATES)), 1)
        self.assertEqual(trip_conflicts([card()], CONFIG, ["2026-11-23", "2026-11-25"]), [])
        self.assertEqual(len(trip_conflicts([card()], CONFIG, ["2026-11-23", "2026-11-24", "2026-11-25"])), 1)

    def test_unidentified_inactive_or_ambiguous_records_never_stop_a_task(self):
        for label, changes in (
                ("no order identity", {"order_id": ""}),
                ("waitlist card", {"kind": "alternate"}),
                ("refunded", {"state": "已退票"}),
                ("unknown state", {"state": "已出站"}),
                ("empty state", {"state": ""}),
                ("mixed ticket states", {"state_conflict": True}),
                ("two travel dates on one order", {"text": card()["text"] + " 2026-11-25"}),
                ("no travel date", {"text": "天津西 大兴机场 G8846 二等座"}),
                ("placeholder", {"order_id": "", "passengers": [], "train_codes": [], "text": "", "state": ""})):
            with self.subTest(label):
                self.assertEqual(trip_conflicts([card(**changes)], CONFIG, DATES), [])
        self.assertEqual(trip_conflicts([None, "text", {}], CONFIG, DATES), [])
        self.assertEqual(trip_conflicts(None, CONFIG, DATES), [])

    def test_unpaid_order_counts_and_duplicates_collapse(self):
        unpaid = card(order_id="EDEMOORDER2", state="", payment=True)
        self.assertEqual(len(trip_conflicts([card(), unpaid], CONFIG, DATES)), 1)
        self.assertEqual(len(trip_conflicts([card(state="待支付")], CONFIG, DATES)), 1)

    def test_overlapping_station_names_preserve_direction(self):
        text = "G1次天津西站（08:00开）—天津站（08:10到）"
        self.assertTrue(stations_in_order(text, "天津西", "天津"))
        self.assertFalse(stations_in_order(text, "天津", "天津西"))
        self.assertFalse(stations_in_order("天津西站—天津南站", "天津西", "天津"))

    def test_train_schedules_supply_the_actual_station_pairs_of_target_trains(self):
        with tempfile.TemporaryDirectory() as directory:
            schedules = TrainSchedules(directory)
            row = {"train": "G8848", "from_station": "天津西", "to_station": "大兴机场",
                   "departure_time": "15:00", "arrival_time": "15:53", "arrival_day_offset": 0}
            schedules.observe([row, {**row, "train": "G1", "from_station": "北京南", "to_station": "上海虹桥"}], "2026-11-24")
            self.assertEqual(schedules.routes(["G8848"]), [("天津西", "大兴机场")])
            self.assertEqual(schedules.routes([]), [])

    def test_policy_values_are_range_checked_and_leave_the_prefill_its_lead(self):
        self.assertIs(validate_order_policies(ORDER_POLICIES), ORDER_POLICIES)
        floor = ORDER_POLICIES["prefill_min_lead_seconds"] + ORDER_POLICIES["trip_check_timeout_seconds"]
        validate_order_policies({**ORDER_POLICIES, "trip_check_min_lead_seconds": floor})
        for key, value in (("trip_check_enabled", 1), ("trip_check_enabled", None), ("trip_check_timeout_seconds", 2),
                           ("trip_check_timeout_seconds", 31), ("trip_check_min_lead_seconds", floor - 1),
                           ("trip_check_min_lead_seconds", 901)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate_order_policies({**ORDER_POLICIES, key: value})


class FakeTabs:
    """A driver and page whose order tabs change only through the tab control."""

    def __init__(self, unfinished, untraveled, *, unfinished_empty=True, loading=0, official=True):
        self.records = {"未完成订单": unfinished, "未出行订单": untraveled}
        self.unfinished_empty, self.loading, self.official = unfinished_empty, loading, official
        self.active, self.elapsed, self.handles, self.closed = "未完成订单", 0.0, ["main"], []
        self.tab = Mock()
        self.tab.click.side_effect = lambda: setattr(self, "active", "未出行订单")
        self.driver = Mock()
        self.driver._allow_unverified_transport = True
        self.driver.current_window_handle = "main"
        self.driver.window_handles = self.handles
        self.driver.timeouts.page_load = 30
        self.driver.execute.side_effect = self.execute
        self.driver.set_page_load_timeout.side_effect = lambda value: setattr(self.driver.timeouts, "page_load", value)
        self.driver.close.side_effect = self.close_tab
        self.driver.execute_script.side_effect = lambda script: {"active": [self.active], "loading": self.loading}
        self.page = Mock(spec=OrderPage)
        self.page._allow_unverified_transport = True
        self.page.driver, self.page.poll_interval = self.driver, 0.1
        self.page.stop = Mock(return_value=False)
        self.page.wait = Mock(side_effect=lambda seconds: setattr(self, "elapsed", self.elapsed + seconds))
        self.page.snapshot = Mock(side_effect=self.snapshot)
        self.page._recovery_tab = Mock(return_value=self.tab)

    def execute(self, command, params):
        if command == "newWindow":
            self.handles.append("temporary")
            return {"value": {"handle": "temporary"}}
        assert command == "switchToWindow"
        assert params["handle"] in self.handles
        self.driver.current_window_handle = params["handle"]
        return {"value": None}

    def fail_original_tab_restore(self, failure):
        def execute(command, params):
            if command == "switchToWindow" and params["handle"] == "main":
                raise failure
            return self.execute(command, params)

        self.driver.execute.side_effect = execute

    def close_tab(self):
        self.closed.append(self.driver.current_window_handle)
        self.handles.remove(self.driver.current_window_handle)

    def snapshot(self):
        if not self.official:
            return {}
        records = self.records[self.active]
        return {"url": ORDER_URL, "orders": list(records),
                "pendingEmpty": self.active == "未完成订单" and self.unfinished_empty and not records}

    def read(self, **options):
        with patch("railwatch_trip_check.time.monotonic", side_effect=lambda: self.elapsed):
            return read_existing_orders(self.page, **options)

    def assert_restored(self, case):
        case.assertEqual(self.closed, ["temporary"])
        case.assertEqual(self.handles, ["main"])
        case.assertEqual(self.driver.current_window_handle, "main")
        case.assertEqual(self.driver.timeouts.page_load, 30)


class ReadExistingOrdersTests(unittest.TestCase):
    FAILURE_PANEL = [{"order_id": "", "passengers": [], "train_codes": [], "text": "哎呀，出票失败了！", "state": ""}]

    def test_reads_both_tabs_in_a_temporary_tab_and_clicks_nothing_but_the_tab(self):
        unpaid, paid = card(order_id="E1", state="待支付"), card()
        tabs = FakeTabs([unpaid], [paid])
        timing = {}
        self.assertEqual(tabs.read(timing=timing), [unpaid, paid])
        tabs.driver.get.assert_called_once_with(ORDER_URL)
        tabs.page._recovery_tab.assert_called_once_with("未出行订单", ORDER_URL)
        tabs.tab.click.assert_called_once()
        self.assertEqual({call.args[0] for call in tabs.driver.execute_script.call_args_list}, {TAB_STATE_JS})
        # Only the second, agreeing read of the list is waited for.
        self.assertAlmostEqual(tabs.elapsed, 0.1, places=6)
        self.assertEqual(timing, {"navigation_ms": 0, "tabs_ms": 0, "untraveled_ms": 100})
        tabs.assert_restored(self)

    def test_live_failure_of_2026_11_10_slow_page_and_failure_panel_still_reads_the_paid_ticket(self):
        # The order page took over seven seconds to load, and the unfinished tab kept a
        # failure panel: no order and no official "none" statement. Ten seconds were not
        # enough while that tab was waited on first.
        tabs = FakeTabs(self.FAILURE_PANEL, [card()], unfinished_empty=False)
        tabs.driver.get.side_effect = lambda url: setattr(tabs, "elapsed", tabs.elapsed + 7.5)
        timing = {}
        self.assertEqual(tabs.read(budget=10.0, timing=timing), [card()])
        self.assertAlmostEqual(tabs.elapsed, 7.6, places=6)
        self.assertEqual(timing, {"navigation_ms": 7500, "tabs_ms": 0, "untraveled_ms": 100,
                                  "reason": "unfinished_unreadable"})
        tabs.assert_restored(self)

    def test_preserves_unfinished_order_when_the_next_tab_times_out(self):
        tabs = FakeTabs([card()], [], loading=1)
        timing = {}
        self.assertEqual(tabs.read(settle=0.1, timing=timing), [card()])
        self.assertEqual(timing["reason"], "loading")
        tabs.assert_restored(self)

    def test_empty_untraveled_tab_is_concluded_only_after_the_full_settle(self):
        tabs = FakeTabs([], [])
        self.assertEqual(tabs.read(settle=3.0), [])
        self.assertAlmostEqual(tabs.elapsed, 3.0, places=6)
        tabs.assert_restored(self)

    def test_list_that_is_still_growing_is_read_once_two_reads_agree(self):
        first, second = card(order_id="E1"), card(order_id="E2")
        tabs = FakeTabs([], [first])
        grow = iter([lambda: tabs.records["未出行订单"].append(second)])
        def wait(seconds):
            tabs.elapsed += seconds
            next(grow, lambda: None)()
        tabs.page.wait.side_effect = wait
        self.assertEqual(tabs.read(), [first, second])

    def test_unreadable_pages_return_none_with_the_reason_and_still_restore_the_browser(self):
        cases = {"not_official_page": FakeTabs([], [], official=False),
                 "loading": FakeTabs([], [], loading=1),
                 "tab_control_missing": FakeTabs([], [])}
        cases["tab_control_missing"].page._recovery_tab.return_value = None
        stuck = FakeTabs([], [card()])
        stuck.tab.click.side_effect = None  # The click does not activate the tab.
        cases["tab_not_active"] = stuck
        for reason, tabs in cases.items():
            with self.subTest(reason):
                timing = {}
                self.assertIsNone(tabs.read(settle=1.0, timing=timing))
                self.assertEqual(timing["reason"], reason)
                tabs.assert_restored(self)

    def test_budget_bounds_the_whole_read_and_a_cut_wait_never_means_empty(self):
        tabs = FakeTabs([], [])
        tabs.driver.get.side_effect = lambda url: setattr(tabs, "elapsed", tabs.elapsed + 8.0)
        timing = {}
        self.assertIsNone(tabs.read(budget=10.0, settle=3.0, timing=timing))
        self.assertLessEqual(tabs.elapsed, 10.0 + 1e-6)
        self.assertEqual((timing["reason"], timing["navigation_ms"]), ("budget", 8000))
        tabs.assert_restored(self)
        # A ticket that does show within the remaining time is still found.
        late = FakeTabs([], [card()])
        late.driver.get.side_effect = lambda url: setattr(late, "elapsed", late.elapsed + 9.5)
        self.assertEqual(late.read(budget=10.0), [card()])

    def test_navigation_failure_keeps_its_timing_and_restores_the_browser(self):
        tabs = FakeTabs([], [card()])
        def timeout(url):
            tabs.elapsed += 20.0
            raise RuntimeError("page load timed out")
        tabs.driver.get.side_effect = timeout
        timing = {}
        with self.assertRaises(RuntimeError):
            tabs.read(timing=timing)
        self.assertEqual(timing, {"navigation_ms": 20000})
        tabs.assert_restored(self)

    def test_initial_switch_failure_closes_created_tab_without_changing_timeout(self):
        tabs = FakeTabs([], [card()])
        switch_error = RuntimeError("initial switch failed")
        failed = False

        def execute(command, params):
            nonlocal failed
            if command == "switchToWindow" and params["handle"] == "temporary" and not failed:
                failed = True
                raise switch_error
            return tabs.execute(command, params)

        tabs.driver.execute.side_effect = execute
        with self.assertRaises(RuntimeError) as error:
            tabs.read()
        self.assertIs(error.exception, switch_error)
        tabs.assert_restored(self)
        tabs.driver.get.assert_not_called()
        tabs.driver.set_page_load_timeout.assert_not_called()

    def test_close_failure_preserves_navigation_error_and_restores_original_and_timeout(self):
        tabs = FakeTabs([], [])
        navigation_error = RuntimeError("navigation failed")
        tabs.driver.get.side_effect = navigation_error
        tabs.driver.close.side_effect = RuntimeError("close failed")
        with self.assertRaises(RuntimeError) as error:
            tabs.read()
        self.assertIs(error.exception, navigation_error)
        self.assertIn("未能关闭临时浏览器标签页", error.exception.__notes__)
        self.assertEqual(tabs.driver.current_window_handle, "main")
        self.assertEqual(tabs.driver.timeouts.page_load, 30)

    def test_failed_original_tab_restore_is_reported_even_with_navigation_error(self):
        for navigation_error in (None, RuntimeError("navigation failed")):
            with self.subTest(navigation_error=navigation_error):
                tabs = FakeTabs([], [])
                tabs.driver.get.side_effect = navigation_error
                tabs.fail_original_tab_restore(NoSuchWindowException("original tab closed"))
                expected = RuntimeError if navigation_error else BrowserTabRestoreError
                with self.assertRaises(expected) as error:
                    tabs.read()
                if navigation_error:
                    self.assertIs(error.exception, navigation_error)
                self.assertTrue(browser_tab_restore_failed(error.exception))
                self.assertFalse(is_session_lost(error.exception))
                self.assertEqual(tabs.closed, ["temporary"])
                self.assertEqual(tabs.driver.timeouts.page_load, 30)

    def test_session_loss_during_cleanup_preserves_primary_failures_and_control_signals(self):
        for primary in (None, TimeoutException("navigation failed"), TaskCancelled(), KeyboardInterrupt(), SystemExit()):
            with self.subTest(primary=type(primary).__name__):
                tabs = FakeTabs([], [])
                session_error = InvalidSessionIdException("browser session closed")
                # A cause unrelated to cleanup must not affect the classification.
                if isinstance(primary, TimeoutException):
                    primary.__cause__ = session_error
                    self.assertFalse(is_session_lost(primary))
                tabs.driver.get.side_effect = primary
                tabs.fail_original_tab_restore(session_error)
                expected = session_error if primary is None else primary

                with self.assertRaises(type(expected)) as error:
                    tabs.read()

                self.assertIs(error.exception, expected)
                self.assertEqual(is_session_lost(error.exception), primary is None or isinstance(primary, Exception))
                self.assertFalse(browser_tab_restore_failed(error.exception))
                self.assertEqual(tabs.closed, ["temporary"])
                self.assertEqual(tabs.driver.timeouts.page_load, 30)

    def test_session_loss_while_closing_takes_priority_over_single_tab_restore_failure(self):
        tabs = FakeTabs([], [])
        session_error = InvalidSessionIdException("browser closed while closing the temporary tab")
        tabs.driver.close.side_effect = session_error
        tabs.fail_original_tab_restore(NoSuchWindowException("original tab closed"))

        with self.assertRaises(InvalidSessionIdException) as error:
            tabs.read()

        self.assertIs(error.exception, session_error)
        self.assertEqual(tabs.driver.timeouts.page_load, 30)

    def test_cancellation_unwinds_and_restores_the_original_tab(self):
        tabs = FakeTabs([], [])
        tabs.page.stop.side_effect = lambda: tabs.elapsed >= 0.5
        with self.assertRaises(TaskCancelled):
            tabs.read()
        tabs.assert_restored(self)
        before = FakeTabs([], [])
        before.page.stop.return_value = True
        with self.assertRaises(TaskCancelled):
            before.read()
        before.driver.execute.assert_not_called()


class BridgeTripCheckTests(unittest.TestCase):
    def bridge(self, config=CONFIG, *, now=SALE - 600):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        events = []
        bridge = RailWatchBridge(directory.name, event_callback=events.append)
        self.addCleanup(bridge.notification_service.close)
        task = MonitorTask(dict(config), SALE if config.get("timer_enabled") else None)
        bridge._task = task
        bridge.driver = Mock()
        bridge.driver.execute_async_script.return_value = "a" * 64
        bridge._notify_async = Mock()
        clock = patch("railwatch_bridge.time.time", return_value=now)
        clock.start()
        self.addCleanup(clock.stop)
        return bridge, task, events

    TIMING = {"navigation_ms": 7200, "tabs_ms": 40, "untraveled_ms": 300}

    def check(self, bridge, task, orders, reason=None):
        def read_orders(page, *, budget, timing):
            timing.update(self.TIMING, complete=not reason, **({"reason": reason} if reason else {}))
            return orders
        with patch("railwatch_bridge.read_existing_orders", side_effect=read_orders) as read:
            blocked = bridge._existing_trip_blocks(bridge.driver, task.config, task)
        return blocked, read

    def results(self, bridge, task):
        return [event["detail"] for event in bridge.order_journal.run_events(task.run_id) if event["stage"] == "trip_check"]

    def test_held_trip_stops_the_task_and_names_only_the_trip(self):
        bridge, task, events = self.bridge()
        blocked, read = self.check(bridge, task, [card()])
        self.assertTrue(blocked)
        self.assertTrue(task.cancel.is_set())
        self.assertEqual(read.call_args.kwargs["budget"], ORDER_POLICIES["trip_check_timeout_seconds"])
        action = bridge.state.human_action
        self.assertEqual(action["title"], "已有同行程车票")
        self.assertIn("G8846 2026-11-24 天津西 → 大兴机场", action["message"])
        self.assertIn("未取消或修改任何订单", action["message"])
        self.assertEqual(self.results(bridge, task), [{"result": "conflict", "trips": [
            {"train": "G8846", "date": "2026-11-24", "from_station": "天津西", "to_station": "大兴机场"}], **self.TIMING}])
        # The task's own settings name its passengers; what the check itself reports must not.
        reported = [event for event in events if event["event"] in ("humanAction", "log")]
        self.assertEqual({event["event"] for event in reported}, {"humanAction", "log"})
        told = json.dumps([reported, self.results(bridge, task), dict(action)], ensure_ascii=False, default=str)
        self.assertNotIn("样本乘客1", told)
        self.assertNotIn("EDEMOORDER1", told)
        bridge._notify_async.assert_called_once()
        bridge.driver.set_page_load_timeout.assert_called_with(30)

    def test_clear_or_unrelated_orders_let_the_task_continue(self):
        for orders in ([], [card(passengers=["别人"])], [card(text=card()["text"].replace("2026-11-24", "2026-11-25"))]):
            with self.subTest(orders=len(orders)):
                bridge, task, _ = self.bridge()
                blocked, _ = self.check(bridge, task, orders)
                self.assertFalse(blocked)
                self.assertFalse(task.cancel.is_set())
                self.assertEqual(self.results(bridge, task), [{"result": "clear", "orders": len(orders), **self.TIMING}])
                self.assertFalse(bridge.state.human_action)

    def test_confirmed_conflict_blocks_even_when_the_other_tab_is_unreadable(self):
        bridge, task, _ = self.bridge()
        blocked, _ = self.check(bridge, task, [card()], reason="loading")
        self.assertTrue(blocked)
        self.assertEqual(self.results(bridge, task)[0]["result"], "conflict")

    def test_unreadable_orders_stop_and_record_where_the_time_went(self):
        bridge, task, _ = self.bridge()
        logs = []
        bridge.log = lambda message, level="INFO": logs.append((level, message))
        blocked, _ = self.check(bridge, task, None, reason="budget")
        self.assertTrue(blocked)
        self.assertTrue(task.cancel.is_set())
        self.assertEqual(self.results(bridge, task), [{"result": "unreadable", "reason": "budget", **self.TIMING}])
        self.assertIn("超出检查时限", logs[0][1])
        self.assertIn("停止", logs[0][1])

    def test_failed_read_stops_with_the_error_type_and_no_account_data(self):
        bridge, task, _ = self.bridge()
        logs = []
        bridge.log = lambda message, level="INFO": logs.append((level, message))
        def fail(page, *, budget, timing):
            timing["navigation_ms"] = 20000
            raise RuntimeError("样本乘客1 EDEMOORDER1")
        with patch("railwatch_bridge.read_existing_orders", side_effect=fail):
            self.assertTrue(bridge._existing_trip_blocks(bridge.driver, task.config, task))
        self.assertTrue(task.cancel.is_set())
        self.assertEqual(self.results(bridge, task), [{"result": "unreadable", "navigation_ms": 20000, "reason": "RuntimeError"}])
        self.assertIn("读取中断（RuntimeError）；打开订单页 20.0 秒", logs[0][1])
        self.assertNotIn("样本乘客1", str(logs))
        self.assertNotIn("EDEMOORDER1", str(logs))

    def test_lost_browser_session_is_not_swallowed(self):
        bridge, task, _ = self.bridge()
        with patch("railwatch_bridge.read_existing_orders", side_effect=InvalidSessionIdException("gone")), \
                self.assertRaises(InvalidSessionIdException):
            bridge._existing_trip_blocks(bridge.driver, task.config, task)

    def test_session_lost_during_trip_cleanup_escapes_without_a_tab_restore_prompt(self):
        bridge, task, _ = self.bridge()
        tabs = FakeTabs([], [])
        bridge.driver = tabs.driver
        tabs.driver.execute_script.side_effect = None
        tabs.driver.execute_async_script.return_value = "a" * 64
        navigation_error = TimeoutException("navigation failed")
        tabs.driver.get.side_effect = navigation_error
        tabs.fail_original_tab_restore(InvalidSessionIdException("browser session closed"))

        with self.assertRaises(TimeoutException) as error:
            bridge._existing_trip_blocks(bridge.driver, task.config, task)

        self.assertIs(error.exception, navigation_error)
        self.assertTrue(is_session_lost(error.exception))
        self.assertFalse(bridge.state.human_action)

    def test_failed_original_tab_restore_stops_the_task_after_a_navigation_error(self):
        bridge, task, _ = self.bridge()
        tabs = FakeTabs([], [])
        bridge.driver = tabs.driver
        tabs.driver.execute_script.side_effect = None
        tabs.driver.execute_async_script.return_value = "a" * 64
        tabs.driver.get.side_effect = RuntimeError("navigation failed")
        tabs.fail_original_tab_restore(NoSuchWindowException("original tab closed"))
        self.assertTrue(bridge._existing_trip_blocks(bridge.driver, task.config, task))
        self.assertTrue(task.cancel.is_set())
        self.assertIn("未能恢复原浏览器标签页", bridge.state.human_action["message"])
        self.assertEqual(tabs.closed, ["temporary"])
        self.assertEqual(tabs.driver.timeouts.page_load, 30)

    def test_blank_untraveled_panel_is_not_a_confirmed_empty_list(self):
        for empty in (True, False):
            with self.subTest(empty=empty):
                tabs = FakeTabs([], [])
                tabs.page.expected_account = "a" * 64
                tabs.driver.execute_async_script.return_value = "a" * 64
                tabs.driver.execute_script.side_effect = lambda js: {"active": [tabs.active], "loading": 0, "empty": empty}
                timing = {}
                self.assertEqual(tabs.read(timing=timing), [] if empty else None)
                self.assertEqual(timing.get("complete") is True, empty)

    def test_unfinished_tab_waits_for_async_empty_and_recovers_without_poisoning_reason(self):
        tabs = FakeTabs([], [], unfinished_empty=False, loading=1)
        tabs.page.expected_account = "a" * 64
        tabs.driver.execute_async_script.return_value = "a" * 64
        tabs.driver.execute_script.side_effect = lambda js: {
            "active": [tabs.active], "loading": tabs.loading, "empty": tabs.active == "未出行订单",
        }
        def wait(seconds):
            tabs.elapsed += seconds
            if tabs.elapsed >= 0.3:
                tabs.loading = 0
                tabs.unfinished_empty = True
        tabs.page.wait.side_effect = wait
        timing = {}
        self.assertEqual(tabs.read(budget=10.0, settle=3.0, timing=timing), [])
        self.assertTrue(timing.get("complete"))
        self.assertNotIn("reason", timing)
        self.assertAlmostEqual(timing["tabs_ms"], 300, delta=1)
        tabs.assert_restored(self)

        # If unfinished stays stuck, it stops waiting in time to leave untraveled a full settle window.
        stuck = FakeTabs([], [card()], unfinished_empty=False, loading=1)
        stuck.driver.execute_script.side_effect = lambda js: {
            "active": [stuck.active], "loading": 1 if stuck.active == "未完成订单" else 0, "empty": False,
        }
        timing2 = {}
        self.assertEqual(stuck.read(budget=10.0, settle=3.0, timing=timing2), [card()])
        self.assertEqual(timing2["reason"], "unfinished_unreadable")
        self.assertAlmostEqual(timing2["tabs_ms"], 3000, delta=1)
        stuck.assert_restored(self)

    def test_bridge_logs_explicit_reasons_for_untraveled_and_account_mismatch(self):
        for reason, expected in (("untraveled_unreadable", "未出行订单列表尚未核实"),
                                 ("pagination_unreadable", "未出行订单存在多页"),
                                 ("transport_unavailable", "未能建立官方订单响应核验"),
                                 ("account_changed", "登录账号未能复核或已变化"),
                                 ("partial", "订单列表信息不完整")):
            with self.subTest(reason=reason):
                bridge, task, _ = self.bridge()
                logs = []
                bridge.log = lambda message, level="INFO": logs.append((level, message))
                blocked, _ = self.check(bridge, task, None, reason=reason)
                self.assertTrue(blocked)
                self.assertIn(expected, logs[0][1])
        bridge, task, _ = self.bridge()
        logs = []
        bridge.log = lambda message, level="INFO": logs.append((level, message))
        bridge.driver.execute_async_script.side_effect = ["a" * 64, "b" * 64]
        blocked, _ = self.check(bridge, task, [])
        self.assertTrue(blocked)
        self.assertEqual(self.results(bridge, task)[0]["reason"], "account_changed")
        self.assertIn("登录账号未能复核或已变化", logs[0][1])

    def test_transport_failures_and_pagination_block_even_with_empty_or_partial_dom(self):
        ok_empty = {"requests": 1, "inFlight": 0, "ok": True, "empty": True, "failed": False, "count": 0, "total": 0, "cache": False}
        failed_tr = {"requests": 1, "inFlight": 0, "ok": False, "empty": False, "failed": True, "count": None, "total": None, "cache": False}
        # P0-1: unfinished AJAX failed (HTTP 500/JSON/status=false) while DOM shows official empty placeholder -> blocked.
        for label, unfinished_tr, untraveled_tr, expected_reason in (
                ("unfinished failed", failed_tr, ok_empty, "unfinished_unreadable"),
                ("untraveled business fail", ok_empty, failed_tr, "untraveled_unreadable"),
                ("both verified empty", ok_empty, ok_empty, None)):
            with self.subTest(label=label):
                tabs = FakeTabs([], [])
                tabs.page.expected_account = "a" * 64
                tabs.driver.execute_async_script.return_value = "a" * 64
                tabs.driver.execute_script.side_effect = lambda js, u=unfinished_tr, t=untraveled_tr: {
                    "active": [tabs.active], "loading": 0, "empty": tabs.active == "未出行订单",
                    "transport": {"installed": True, "unfinished": u, "untraveled": t},
                }
                timing = {}
                orders = tabs.read(timing=timing)
                if expected_reason is None:
                    self.assertEqual(orders, [])
                    self.assertTrue(timing.get("complete"))
                else:
                    self.assertFalse(timing.get("complete"))
                    self.assertEqual(timing.get("reason"), expected_reason)

        # P0-3: paginated untraveled list blocks with pagination_unreadable even when page 1 has unrelated orders.
        other = card(order_id="E99", passengers=["别人"])
        for mode in ("dom_pager", "transport_total"):
            with self.subTest(mode=mode):
                tabs = FakeTabs([], [other])
                tabs.page.expected_account = "a" * 64
                tabs.driver.execute_async_script.return_value = "a" * 64
                untraveled_tr = {"requests": 1, "inFlight": 0, "ok": True, "empty": False, "failed": False,
                                 "count": 1, "total": 9 if mode == "transport_total" else 1, "cache": False}
                tabs.driver.execute_script.side_effect = lambda js, m=mode, t=untraveled_tr: {
                    "active": [tabs.active], "loading": 0, "empty": False,
                    "morePages": m == "dom_pager" and tabs.active == "未出行订单",
                    "transport": {"installed": True, "unfinished": ok_empty, "untraveled": t},
                }
                timing = {}
                self.assertEqual(tabs.read(timing=timing), [other])
                self.assertEqual(timing.get("reason"), "pagination_unreadable")
                self.assertFalse(timing.get("complete"))

    def test_cross_poll_partial_overwrite_and_failure_precedence_never_clear(self):
        from selenium.common.exceptions import ElementClickInterceptedException
        conflict = card()
        other = card(passengers=["别人"])
        incomplete = card(passengers=[])
        no_id = card(order_id="", passengers=[])

        def run_seq(first, second, *, nav=0.0, budget=10.0, settle=3.0):
            tabs = FakeTabs([], [])
            tabs.page.expected_account = "a" * 64
            tabs.driver.get.side_effect = lambda url: setattr(tabs, "elapsed", nav)
            tabs.driver.execute_async_script.return_value = "a" * 64
            idx = {"未完成订单": 0, "未出行订单": 0}
            curr = {}
            def snap():
                seq = first if tabs.active == "未完成订单" else second
                item = seq[min(len(seq) - 1, idx[tabs.active])]
                idx[tabs.active] += 1
                curr.clear()
                curr.update(item)
                return {"url": ORDER_URL, "orders": list(item.get("orders", [])),
                        "pendingEmpty": tabs.active == "未完成订单" and item.get("empty", False),
                        **{k: v for k, v in item.items() if k in ("queueFailed", "processing", "dialogs", "verification")}}
            tabs.page.snapshot.side_effect = snap
            tabs.driver.execute_script.side_effect = lambda js: {
                "active": [tabs.active], "loading": curr.get("loading", 0),
                "empty": curr.get("empty", False), "failure": curr.get("failure", False),
            }
            timing = {}
            orders = tabs.read(budget=budget, settle=settle, timing=timing)
            return orders, timing

        # P0-2: loading incomplete card followed by blank/empty/queueFailed never authorizes clear.
        for second_poll in ({"orders": []}, {"empty": True}, {"queueFailed": True}):
            orders, timing = run_seq([{"orders": [incomplete], "loading": 1}, second_poll], [{"empty": True}])
            self.assertFalse(timing.get("complete"))
        # Same ID overwritten across polls preserves conflict record and flags partial.
        orders, timing = run_seq([{"orders": [conflict], "loading": 1}, {"orders": [other]}], [{"empty": True}])
        self.assertTrue(trip_conflicts(orders, CONFIG, DATES))
        self.assertEqual(timing.get("reason"), "partial")
        # Queue failure + empty on either tab blocks.
        _, timing_f = run_seq([{"empty": True, "queueFailed": True}], [{"empty": True}])
        self.assertFalse(timing_f.get("complete"))
        _, timing_g = run_seq([{"empty": True}], [{"empty": True, "queueFailed": True}])
        self.assertFalse(timing_g.get("complete"))
        # Untraveled partial poll does not seed `seen` for early exit before a conflict appears.
        orders_i, _ = run_seq([{"empty": True}], [{"orders": [other, no_id]}, {"orders": [other]}, {"orders": [other, conflict]}])
        self.assertTrue(trip_conflicts(orders_i, CONFIG, DATES))
        # P1-4: fade-out grace finishes cleanly when loading clears shortly after settle within budget.
        slow_seq = [{"empty": True, "loading": 1}] * 33 + [{"empty": True, "loading": 0}]
        orders_slow, timing_slow = run_seq([{"empty": True}], slow_seq, budget=10.0, settle=3.0)
        self.assertEqual(orders_slow, [])
        self.assertTrue(timing_slow.get("complete"))
        # P1-4: click intercepted by slow mask returns loading cleanly instead of raising.
        tabs = FakeTabs([], [])
        tabs.page.expected_account = "a" * 64
        tabs.driver.execute_async_script.return_value = "a" * 64
        tabs.tab.click.side_effect = ElementClickInterceptedException("mask")
        timing_click = {}
        self.assertIsNone(tabs.read(timing=timing_click))
        self.assertEqual(timing_click.get("reason"), "loading")
        tabs.assert_restored(self)

    def test_cross_id_replacement_correspondence_grace_budget_and_lifecycle_guards(self):
        import threading
        from railwatch_task import guard_browser
        ok0 = {"ok": True, "empty": True, "failed": False, "count": 0, "total": 0, "inFlight": 0, "requests": 1, "cache": False}
        ok1 = {**ok0, "empty": False, "count": 1, "total": 1}
        failed = {**ok0, "empty": False, "ok": False, "failed": True, "count": None, "total": None}
        conflict = card()
        partial_a = card(order_id="EA", passengers=[])
        blank_name = card(order_id="EN", passengers=[""])
        clean_b = card(order_id="EB", passengers=["别人"])

        def step(*rows, bucket=None, loading=0, empty=False):
            return list(rows), (bucket if bucket is not None else (ok1 if rows else ok0)), loading, empty

        empty_step = step(empty=True)

        def run_timed(seq_unfinished, seq_untraveled, *, budget=10.0, nav=0.0, conf=0.0, click=0.0):
            tabs = FakeTabs([], [])
            tabs.driver.execute_cdp_cmd.return_value = {"identifier": "2"}
            tabs.page.expected_account = "a" * 64
            tabs.driver.get.side_effect = lambda url: setattr(tabs, "elapsed", nav)
            tabs.driver.execute_async_script.side_effect = lambda *args: (setattr(tabs, "elapsed", tabs.elapsed + conf) or "a" * 64)
            def activate():
                tabs.active = "未出行订单"
                tabs.elapsed += click
            tabs.tab.click.side_effect = activate
            idx = [0, 0]
            current = [empty_step, empty_step]
            def snap():
                n = int(tabs.active == "未出行订单")
                seq = (seq_unfinished, seq_untraveled)[n]
                row = seq[min(len(seq) - 1, idx[n])]
                current[n] = row
                idx[n] += 1
                if row is None:
                    return {}
                return {"url": ORDER_URL, "orders": list(row[0]), "pendingEmpty": n == 0 and row[3]}
            def state(js):
                n = int(tabs.active == "未出行订单")
                row = current[n] or empty_step
                return {
                    "active": [tabs.active], "loading": row[2], "empty": row[3],
                    "transport": {"installed": True,
                                  "unfinished": (current[0] or empty_step)[1],
                                  "untraveled": (current[1] or empty_step)[1]},
                }
            tabs.page.snapshot.side_effect = snap
            tabs.driver.execute_script.side_effect = state
            timing = {}
            orders = tabs.read(budget=budget, settle=3.0, timing=timing)
            tabs.assert_restored(self)
            return orders, timing

        # Cross-ID incomplete EA replaced by complete EB never clears on either tab.
        _, t_unf = run_timed([step(partial_a, loading=1), step(clean_b)], [empty_step])
        self.assertFalse(t_unf.get("complete"))
        self.assertEqual(t_unf.get("reason"), "partial")
        _, t_unt = run_timed([empty_step], [step(partial_a, loading=1), step(clean_b)])
        self.assertFalse(t_unt.get("complete"))
        self.assertEqual(t_unt.get("reason"), "partial")

        # Empty passenger string [""] is rejected as partial.
        _, t_name = run_timed([empty_step], [step(blank_name)])
        self.assertFalse(t_name.get("complete"))
        self.assertEqual(t_name.get("reason"), "partial")

        # Failed transport poll never seeds `seen` for early exit before a conflict appears.
        orders_fail_seen, t_fail_seen = run_timed([empty_step], [step(clean_b, bucket=failed), step(clean_b), step(conflict)])
        self.assertFalse(t_fail_seen.get("complete"))
        self.assertEqual(len(trip_conflicts(orders_fail_seen, CONFIG, DATES)), 1)

        # Unreadable later poll on untraveled preserves already-observed conflict evidence.
        orders_lost, t_lost = run_timed([empty_step], [step(conflict), None])
        self.assertEqual(t_lost.get("reason"), "not_official_page")
        self.assertEqual(len(trip_conflicts(orders_lost, CONFIG, DATES)), 1)

        # Fade-out grace allows one confirming poll for slow non-empty cards.
        orders_grace, t_grace = run_timed([empty_step], [step(clean_b, loading=1)] * 33 + [step(clean_b)])
        self.assertEqual(orders_grace, [clean_b])
        self.assertTrue(t_grace.get("complete"))

        # Post-read account check exceeding overall budget revokes completion.
        _, t_budget = run_timed([empty_step], [step(clean_b)], budget=3.0, nav=2.0, conf=0.55, click=0.1)
        self.assertFalse(t_budget.get("complete"))
        self.assertEqual(t_budget.get("reason"), "budget")

        # Repeated changed signature deduplicates by (order_id, signature set).
        orders_dedup, t_dedup = run_timed([empty_step], [step(conflict), step(card(passengers=["别人"]))])
        self.assertEqual(t_dedup.get("reason"), "partial")
        self.assertEqual(len(orders_dedup), 2)
        self.assertEqual(len(trip_conflicts(orders_dedup, CONFIG, DATES)), 1)

        # Count / duplicate / missing-total / multi-request / unscoped transport mismatches all block.
        for bad_bucket, rows in (
                ({**ok0, "count": 0}, [clean_b]),
                ({**ok1, "count": 2, "total": 2}, [clean_b, clean_b]),
                ({**ok1, "total": None}, [clean_b]),
                ({**ok1, "requests": 2}, [clean_b]),
                ({**ok1, "scoped": False}, [clean_b])):
            _, t_bad = run_timed([empty_step], [step(*rows, bucket=bad_bucket)])
            self.assertFalse(t_bad.get("complete"), bad_bucket)

        # Non-WebDriver proxy without working CDP fails closed without exemption.
        tabs_proxy = FakeTabs([], [])
        tabs_proxy.driver._allow_unverified_transport = False
        tabs_proxy.page._allow_unverified_transport = False
        tabs_proxy.page.expected_account = "a" * 64
        tabs_proxy.driver.execute_cdp_cmd.side_effect = RuntimeError("cdp unsupported")
        t_proxy = {}
        self.assertIsNone(tabs_proxy.read(timing=t_proxy))
        self.assertEqual(t_proxy.get("reason"), "transport_unavailable")
        tabs_proxy.assert_restored(self)

        # Cancellation under guard_browser switches back to temporary before removing CDP script and restores tab.
        tabs_cancel = FakeTabs([], [], loading=1)
        tabs_cancel.page.expected_account = "a" * 64
        tabs_cancel.driver.execute_cdp_cmd.return_value = {"identifier": "7"}
        task = MonitorTask(dict(CONFIG))
        tabs_cancel.page.stop = task.cancel.is_set
        cdp_targets = []
        def record_cdp(cmd, params):
            cdp_targets.append((cmd, tabs_cancel.driver.current_window_handle, params.get("identifier")))
            return {"identifier": "7"}
        tabs_cancel.driver.execute_cdp_cmd.side_effect = record_cdp
        def cancel_during_wait(dt):
            tabs_cancel.driver.current_window_handle = "main"
            task.cancel.set()
        tabs_cancel.page.wait.side_effect = cancel_during_wait
        with guard_browser(tabs_cancel.driver, task, lambda: None, call_lock=threading.RLock()):
            with self.assertRaises(TaskCancelled):
                tabs_cancel.read()
        self.assertEqual(cdp_targets, [
            ("Page.addScriptToEvaluateOnNewDocument", "temporary", None),
            ("Page.removeScriptToEvaluateOnNewDocument", "temporary", "7"),
        ])
        tabs_cancel.assert_restored(self)

    def test_account_requires_official_conf_and_uses_only_an_ephemeral_digest(self):
        from railwatch_trip_check import account_identity
        driver = Mock()
        driver.execute_script.return_value = None
        driver.execute_async_script.return_value = "a" * 64
        self.assertEqual(account_identity(driver), "a" * 64)
        script = driver.execute_async_script.call_args.args[0]
        for part in ("/otn/login/conf", "POST", "AbortController", "is_login", "user_name", "SHA-256"):
            self.assertIn(part, script)
        self.assertNotIn("data-account-id", script)
        for value in ("plaintext", "", None, {}, "a" * 65):
            driver.execute_async_script.return_value = value
            self.assertIsNone(account_identity(driver))
        driver.execute_async_script.side_effect = TimeoutException("sensitive")
        self.assertIsNone(account_identity(driver))

    def test_only_recent_same_document_proof_can_be_reused_and_never_extends_itself(self):
        from railwatch_trip_check import account_identity
        cache, driver = {}, Mock()
        proof = {"digest": "a" * 64, "stamp": "b" * 64}
        driver.execute_async_script.side_effect = [proof, {"reuse": True}, {"reuse": True}, proof, None]
        with patch("railwatch_trip_check.time.monotonic", return_value=100) as tick:
            def read():
                return account_identity(driver, page_check=True, cache=cache)
            self.assertEqual(read(), proof["digest"])
            tick.return_value = 101
            self.assertEqual(read(), proof["digest"])
            self.assertEqual(driver.execute_async_script.call_args.args[-1], proof["stamp"])
            tick.return_value = 102
            self.assertIsNone(read())
            self.assertEqual(driver.execute_async_script.call_args.args[-1], "")
            self.assertEqual(cache, {})
            self.assertEqual(read(), proof["digest"])
            self.assertIsNone(account_identity(driver, cache=cache))
            self.assertEqual(len(driver.execute_async_script.call_args.args), 3)

    def test_positive_read_is_bound_to_the_authorized_account_and_task(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind):
                bridge, task, _ = self.bridge({**CONFIG, "auto_submit": True, "auto_alternate": True})
                self.assertFalse(self.check(bridge, task, [])[0])
                self.assertFalse(bridge._execution_allowed(task, bridge.driver, kind))
                task.confirmed = True
                self.assertTrue(bridge._execution_allowed(task, bridge.driver, kind))
                bridge.driver.execute_async_script.return_value = "b" * 64
                self.assertFalse(bridge._execution_allowed(task, bridge.driver, kind))
                self.assertTrue(task.cancel.is_set())
                bridge.driver.execute_async_script.return_value = "a" * 64
                self.assertFalse(bridge._execution_allowed(task, bridge.driver, kind))
                bridge.driver.get.assert_not_called()
        for identities in ([None], ["a" * 64, "b" * 64]):
            bridge, task, _ = self.bridge()
            bridge.driver.execute_async_script.side_effect = identities
            self.assertTrue(self.check(bridge, task, [])[0])
            self.assertIsNone(task.checked_account)

    def test_incomplete_preflight_blocks_every_transaction(self):
        for mode in ("auto_submit", "auto_alternate", "prefill"):
            for reason in ("skipped", "budget", "partial", "exception"):
                with self.subTest(mode=mode, reason=reason):
                    config = {**CONFIG, "auto_submit": mode != "auto_alternate",
                              "auto_alternate": mode == "auto_alternate", "prefill_enabled": mode == "prefill"}
                    bridge, task, _ = self.bridge(config, now=SALE - (1 if reason == "skipped" else 600))
                    if reason == "exception":
                        with patch("railwatch_bridge.read_existing_orders", side_effect=RuntimeError):
                            blocked = bridge._existing_trip_blocks(bridge.driver, config, task)
                    else:
                        blocked, _ = self.check(bridge, task, [] if reason == "partial" else None, reason)
                    self.assertTrue(blocked)
                    self.assertTrue(task.cancel.is_set())

    def test_check_is_skipped_close_to_the_sale_without_touching_the_browser(self):
        lead = ORDER_POLICIES["trip_check_min_lead_seconds"]
        bridge, task, _ = self.bridge(now=SALE - lead + 1)
        blocked, read = self.check(bridge, task, [card()])
        self.assertTrue(blocked)
        read.assert_not_called()
        self.assertEqual(self.results(bridge, task), [{"result": "skipped"}])
        bridge, task, _ = self.bridge(now=SALE - lead)
        self.assertTrue(self.check(bridge, task, [card()])[0])

    def test_immediate_tasks_are_checked_and_reminder_only_tasks_are_not(self):
        bridge, task, _ = self.bridge({**CONFIG, "timer_enabled": False, "auto_submit": False, "auto_alternate": True})
        self.assertTrue(self.check(bridge, task, [card()])[0])
        bridge, task, _ = self.bridge({**CONFIG, "auto_submit": False})
        blocked, read = self.check(bridge, task, [card()])
        self.assertFalse(blocked)
        read.assert_not_called()
        self.assertEqual(self.results(bridge, task), [])

    def test_packaged_switch_and_an_unresolved_order_disable_the_check(self):
        bridge, task, _ = self.bridge()
        with patch.dict("railwatch_policies.ORDER_POLICIES", {"trip_check_enabled": False}):
            blocked, read = self.check(bridge, task, [card()])
        self.assertTrue(blocked)
        read.assert_not_called()
        bridge, task, _ = self.bridge()
        bridge.order_journal.begin("earlier", OrderIntent("regular", "G1", "2026-11-24", "北京南", "上海虹桥", "二等座", ("样本乘客1",)), {})
        blocked, read = self.check(bridge, task, [card()])
        self.assertTrue(blocked)
        read.assert_not_called()

    def test_cached_station_pairs_require_the_same_query_and_travel_date(self):
        config = {**CONFIG, "train_code": "G8848", "from_station_cn": "天津", "to_station_cn": "北京",
                  "date_range": "±1天"}
        rows = [{"train": "G8848", "from_station": "天津西", "to_station": "大兴机场",
                 "departure_time": "15:00", "arrival_time": "15:53", "arrival_day_offset": 0}]
        for query, day, blocked in ((None, "2026-11-24", False),
                                    ({**config, "to_station_cn": "大兴机场"}, "2026-11-24", False),
                                    (config, "2026-11-23", False), (config, "2026-11-24", True)):
            with self.subTest(query=query, day=day):
                bridge, task, _ = self.bridge(config)
                if query is None:
                    bridge.train_schedules.observe(rows, day)
                else:
                    bridge.train_schedules.observe_query(rows, day, query)
                    # Another date in the same scan must not overwrite the first.
                    bridge.train_schedules.observe_query(rows, "2026-11-23", config)
                bridge.train_schedules.flush()
                bridge.train_schedules = TrainSchedules(bridge.data_dir)
                self.assertEqual(self.check(bridge, task, [card()])[0], blocked)

    def test_worker_stops_before_creating_a_monitor_or_preparing_the_prefill(self):
        bridge, task, _ = self.bridge()
        bridge.state = bridge.state.__class__(login_ready=True)
        bridge._ensure_driver = Mock(return_value=bridge.driver)
        bridge._start_monitor_heartbeat = Mock()
        bridge._make_param_filler = Mock(return_value=Mock(return_value=True))
        bridge._prepare_query_page = Mock(return_value=True)
        bridge._send_keep_alive = Mock(return_value="ok")
        with patch("railwatch_bridge.guard_browser", return_value=nullcontext()), \
                patch("railwatch_bridge.read_existing_orders", return_value=[card()]), \
                patch("railwatch_bridge.TicketMonitor") as monitor, patch("railwatch_bridge.PrefillAdapter") as adapter:
            bridge._monitor_worker(task.config, task)
        monitor.assert_not_called()
        adapter.assert_not_called()
        self.assertEqual(bridge.state.human_action["title"], "已有同行程车票")
        self.assertIsNone(bridge.order_journal.pending())


class LiveConflictNoticeTests(unittest.TestCase):
    """官方行程冲突提示（2026-11-10 实测原文）给出明确原因，仍保留提交权限。"""

    def setUp(self):
        sample = json.loads((Path(__file__).parent / "fixtures/order-conflict-live-20261110.json").read_text(encoding="utf-8"))
        # The snapshot collapses whitespace the same way.
        self.dialogs = [re.sub(r"\s+", " ", item["text"]).strip() for item in sample["observations"][0]["dialogs"]]
        self.page = OrderPage(Mock(), wait=lambda _: None)
        self.intent = OrderIntent("regular", "G8846", "2026-11-24", "天津西", "大兴机场", "二等座", ("样本乘客1",))

    def snap(self, **changes):
        return {"url": "https://kyfw.12306.cn/otn/confirmPassenger/initDc", "orders": [], "dialogs": self.dialogs, **changes}

    def test_both_layers_of_the_live_notice_read_as_one_conflict(self):
        self.assertEqual(len(self.dialogs), 2)
        for submitted in (True, False):
            result = self.page._result_from_snapshot(self.snap(), self.intent, submitted=submitted)
            self.assertEqual(result.status, "verification")
            self.assertIn("行程冲突", result.reason)
            self.assertIn("不会自动重试", result.reason)
            self.assertTrue(result.evidence["trip_conflict"])
            self.assertFalse(result.no_order)
            self.assertFalse(result.can_fallback)
            self.assertNotIn("身份已脱敏", result.reason)

    def test_a_delivered_confirmation_is_not_reconciled_or_resubmitted(self):
        self.page.snapshot = lambda: self.snap()
        result = self.page._post_submit(self.intent, True)
        self.assertEqual(result.status, "verification")
        self.assertIn("行程冲突", result.reason)
        self.page.driver.get.assert_not_called()

    def test_other_or_mixed_prompts_keep_their_own_handling(self):
        generic = "存在未识别的订单提示，请在官方页面检查"
        for label, changes, reason in (
                ("another dialog beside it", {"dialogs": self.dialogs + ["请完成其他操作"]}, generic),
                ("captcha takes precedence", {"verification": True}, "请在官方页面完成登录、核验或处理限制"),
                ("queue still shown", {"processing": True}, "官方仍在处理订单，请勿重复提交"),
                ("different failure", {"dialogs": ["提示 订票失败! 原因： 当前时间不可以订票"]}, generic)):
            with self.subTest(label):
                self.assertEqual(self.page._result_from_snapshot(self.snap(**changes), self.intent, submitted=True).reason, reason)


if __name__ == "__main__":
    unittest.main()
