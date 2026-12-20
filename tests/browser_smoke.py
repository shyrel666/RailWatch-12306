"""Run explicitly: python -X utf8 tests/browser_smoke.py (isolated headless Chrome)."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tempfile
import unittest
import threading
import time
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from email.utils import formatdate
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from railwatch_bridge import CHROMEDRIVER_PATH
from railwatch_query import QueryExecutor, FILL_QUERY_FORM_JS, DISMISS_DIALOG_JS, LOGIN_CHECK_JS
from gui_12306_0 import PageAnalyzer, TicketMonitor, SeatType
from railwatch_row_parser import RowParser, DISPLAY_SEATS


class BrowserQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(Path(__file__).parent / "fixtures"), **kwargs)

            def log_message(self, *args):
                pass

            def do_GET(self):
                if urlparse(self.path).path != "/otn/leftTicket/query":
                    return super().do_GET()
                params = parse_qs(urlparse(self.path).query)
                time.sleep(min(float(params.get("delay", ["0"])[0]) / 1000, 2))
                self.send_response(int(params.get("status", ["500" if params.get("fail") == ["1"] else "200"])[0]))
                self.send_header("Content-Type", "application/json")
                if "retryAfter" in params:
                    self.send_header("Retry-After", params["retryAfter"][0])
                self.end_headers()
                try:
                    self.wfile.write(b'{"ok":true}')
                except ConnectionError:
                    pass
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/query.html"
        cls.profile = tempfile.TemporaryDirectory(prefix="railwatch-browser-test-")
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        options.add_argument("--disable-background-networking")
        options.add_argument(f"--user-data-dir={cls.profile.name}")
        cls.driver = webdriver.Chrome(service=Service(CHROMEDRIVER_PATH), options=options)
        cls.driver.set_page_load_timeout(10)
        cls.driver.set_script_timeout(4)
        cls.driver.execute_cdp_cmd("Network.enable", {})
        cls.driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls":["*12306.cn*"]})

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()
        cls.profile.cleanup()
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join()

    def setUp(self):
        self.driver.get(self.url)
        self.assertTrue(self.driver.execute_script(FILL_QUERY_FORM_JS, "北京", "BJP", "上海", "SHH", "2026-09-10"))
        self.query = QueryExecutor(self.driver)

    def click(self):
        self.driver.find_element("id", "query_ticket").click()
        return True

    def test_timed_monitor_prepares_without_query_then_uses_selected_date(self):
        from unittest.mock import Mock
        clock = Mock()
        clock.server_timestamp.return_value = 1000
        fills, snapshots = [], []
        def fill(from_name, to_name, date):
            fills.append(date)
            return self.driver.execute_script(FILL_QUERY_FORM_JS, from_name, "BJP", to_name, "SHH", date)
        monitor = TicketMonitor(self.driver, {
            "timer_enabled": True, "_target_timestamp": 1000, "date": "2026-09-10",
            "date_range": "±1天", "from_station_cn": "北京", "to_station_cn": "上海",
        }, param_filler=fill, server_time_sync=clock, log_callback=lambda _: None,
           progress_callback=snapshots.append)
        monitor._sleep = Mock()
        self.driver.execute_script("fixture.mode='empty';")
        self.assertTrue(monitor.prepare())
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 0)
        self.assertFalse(monitor._run_single_loop(1, 3))
        self.assertFalse(monitor._run_single_loop(2, 3))
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 2)
        self.assertEqual(fills, ["2026-09-10"])
        self.assertEqual([event["snapshot"]["conditions"]["date"] for event in snapshots],
                         ["2026-09-10", "2026-09-10"])
        self.assertTrue(all(event["snapshot"]["status"] == "success" for event in snapshots))

    def test_timed_preparation_does_not_hide_later_form_edits_or_verification(self):
        from unittest.mock import Mock
        fills = []
        def fill(from_name, to_name, date):
            fills.append(date)
            return self.driver.execute_script(FILL_QUERY_FORM_JS, from_name, "BJP", to_name, "SHH", date)
        clock = Mock()
        clock.server_timestamp.return_value = 1000
        monitor = TicketMonitor(self.driver, {
            "timer_enabled": True, "_target_timestamp": 1000, "date": "2026-09-10",
            "from_station_cn": "北京", "to_station_cn": "上海",
        }, param_filler=fill, server_time_sync=clock, log_callback=lambda _: None,
           human_action_callback=lambda _: None)
        self.assertTrue(monitor.prepare())
        self.driver.execute_script("document.querySelector('#train_date').value='2026-09-11'; fixture.show('请完成核验');")
        self.assertTrue(monitor._run_single_loop(1, 3))
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 0)
        self.assertEqual(fills, ["2026-09-10", "2026-09-10"])

    def test_unchanged_old_rows_are_never_success(self):
        self.driver.execute_script("fixture.mode='unchanged'")
        self.assertEqual(self.query.execute(self.click, 0.5)["status"], "timeout")

    def test_unrelated_mutation_without_response_never_completes_query(self):
        self.driver.execute_script("""fixture.mode='unchanged';
          document.getElementById('query_ticket').addEventListener('click',()=>{
            setTimeout(()=>document.querySelector('#ticket_G101 td').append('详情'),50);
          });""")
        self.assertEqual(self.query.execute(self.click, 0.6)["status"], "timeout")

    def test_pending_or_failed_response_cannot_validate_dom_changes(self):
        self.driver.execute_script("fixture.delay=900; setTimeout(()=>document.querySelector('#queryLeftTable').innerHTML+='<tr><td>详情</td></tr>',50)")
        self.assertEqual(self.query.execute(self.click, 0.5)["status"], "timeout")
        self.setUp()
        self.driver.execute_script("fixture.mode='failed'")
        self.assertEqual(self.query.execute(self.click, 1)["status"], "invalid")

    def test_fetch_and_fast_response_without_disabled_button_are_supported(self):
        self.driver.execute_script("fixture.useFetch=true; fixture.noBusy=true; fixture.delay=0")
        self.assertEqual(self.query.execute(self.click, 2)["status"], "ok")

    def test_completed_query_reports_settle_timing_and_request_count(self):
        for use_fetch in (False, True):
            with self.subTest(fetch=use_fetch):
                self.setUp()
                self.driver.execute_script("fixture.useFetch=arguments[0]", use_fetch)
                result = self.query.execute(self.click, 2)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["requests"], 1)
                self.assertNotIn("timing", result)
                page = result["page_timing"]
                self.assertEqual(page["transport"], "fetch" if use_fetch else "xhr")
                self.assertLessEqual(page["sent_ms"], page["response_ms"])
                self.assertLessEqual(page["response_ms"], page["loadend_ms"])
                self.assertGreaterEqual(page["completed_ms"] - page["last_change_ms"], 300)
                if not use_fetch:
                    # The page renders in its XHR callback, between response and loadend.
                    self.assertLessEqual(page["response_ms"], page["last_change_ms"])
                    self.assertLessEqual(page["last_change_ms"], page["loadend_ms"])
                    self.assertEqual((page["late_count"], page["late_max_ms"], page["gap_max_ms"]), (0, 0, 0))

    def test_changes_after_loadend_are_measured_without_changing_completion(self):
        self.driver.execute_script("fixture.mode='late'; fixture.lateDelay=150")
        result = self.query.execute(self.click, 2)
        self.assertEqual(result["status"], "ok")
        page = result["page_timing"]
        self.assertEqual(page["late_count"], 1)
        self.assertGreaterEqual(page["late_max_ms"], 100)
        self.assertLess(page["late_max_ms"], 300)
        self.assertGreaterEqual(page["gap_max_ms"], 100)
        self.assertGreaterEqual(page["completed_ms"] - page["last_change_ms"], 300)
        self.assertTrue(self.query.current())

    def settle_monitor(self, **config):
        from unittest.mock import Mock
        def fill(from_name, to_name, date):
            return self.driver.execute_script(FILL_QUERY_FORM_JS, from_name, "BJP", to_name, "SHH", date)
        progress, hits = [], []
        clock = config.pop("clock", None)
        monitor = TicketMonitor(self.driver, {"from_station_cn": "北京", "to_station_cn": "上海", "date": "2026-09-10",
                                              "train_code": "G101", "seat_keyword": "二等座", "query_timeout": 3, **config},
                                param_filler=fill, log_callback=lambda _: None, progress_callback=progress.append,
                                on_hit=hits.append, server_time_sync=clock)
        monitor._sleep = Mock()
        monitor._focus_and_highlight = Mock()
        return monitor, progress, hits

    def run_with_early_completion(self, monitor):
        """Detect completion before the page's second render, then continue as the loop would."""
        monitor.query_executor.settle["quiet_ms"] = 100
        execute = monitor.query_executor.execute
        def early(*args, **kwargs):
            result = execute(*args, **kwargs)
            self.assertEqual(result["status"], "ok")
            deadline = time.monotonic() + 2
            while not self.driver.execute_script("return fixture.staged") and time.monotonic() < deadline:
                time.sleep(.01)
            return result
        monitor.query_executor.execute = early
        return monitor._run_single_loop(1, 3)

    def test_early_completion_is_resettled_and_never_uses_the_first_render(self):
        from unittest.mock import patch
        from railwatch_policies import QUERY_STRATEGIES
        # The first render is bookable; the settled page is sold out.
        for timeout, settled in ((1000, True), (0, False)):
            with self.subTest(resettle_timeout_ms=timeout), \
                 patch.dict(QUERY_STRATEGIES["query_settle"], {"resettle_timeout_ms": timeout}):
                self.setUp()
                self.driver.execute_script("fixture.mode='twoStage'; fixture.stageDelay=200")
                monitor, progress, hits = self.settle_monitor()
                self.assertFalse(self.run_with_early_completion(monitor))
                self.assertEqual(hits, [])
                self.assertEqual(monitor._needs_navigation, not settled)
                self.assertEqual(progress[0]["snapshot"]["status"], "success" if settled else "error")
                if settled:
                    self.assertEqual(progress[0]["rows"][0]["seats"]["二等座"]["status"], "unavailable")
                    self.assertEqual([item["ok"] for item in monitor._resettles], [True])
                self.assertEqual(self.driver.execute_script("return fixture.clicks"), 1)

    def test_page_that_keeps_changing_is_discarded_after_the_resettle_limit(self):
        from unittest.mock import patch
        from railwatch_policies import QUERY_STRATEGIES
        self.driver.execute_script("fixture.mode='twoStage'; fixture.stageDelay=200; fixture.churnMs=1500")
        monitor, progress, hits = self.settle_monitor()
        with patch.dict(QUERY_STRATEGIES["query_settle"], {"resettle_timeout_ms": 300}):
            started = time.monotonic()
            self.assertFalse(self.run_with_early_completion(monitor))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(hits, [])
        self.assertTrue(monitor._needs_navigation)
        self.assertEqual(progress[0]["snapshot"]["status"], "error")
        self.assertEqual([item["ok"] for item in monitor._resettles], [False])

    def test_resettled_timing_reaches_snapshots_reviews_and_settle_reports(self):
        from unittest.mock import Mock
        from railwatch_run_review import first_valid_query
        from scripts.query_settle_report import build_report
        self.driver.execute_script("fixture.mode='twoStage'; fixture.stageDelay=60000")
        monitor, progress, hits = self.settle_monitor()
        monitor.order_journal = Mock()
        monitor.query_executor.settle["quiet_ms"] = 100
        execute, early_results = monitor.query_executor.execute, []
        def capture(*args, **kwargs):
            result = execute(*args, **kwargs)
            early_results.append(dict(result))
            # Trigger the late render after completion, independent of host timing.
            self.driver.execute_script("document.getElementById('ZE_G101').textContent='无'")
            return result
        monitor.query_executor.execute = capture
        self.assertFalse(monitor._run_single_loop(1, 3))
        self.assertEqual(hits, [])
        detail = next(call.kwargs["detail"] for call in monitor.order_journal.record_telemetry.call_args_list
                      if call.args[1] == "query_timing")
        early, settled = early_results[0], monitor.last_query
        self.assertEqual(early["page_timing"]["late_count"], 0)
        self.assertEqual(detail["page"]["late_count"], 1)
        self.assertGreater(detail["page"]["last_change_ms"], early["page_timing"]["last_change_ms"])
        self.assertGreaterEqual(detail["page"]["completed_ms"] - detail["page"]["last_change_ms"], 100)
        self.assertGreater(detail["fetched_at"], early["fetched_at"])
        self.assertGreater(settled["round_trip_ms"], early["round_trip_ms"])
        self.assertEqual(settled["query_id"], early["query_id"])
        self.assertEqual(progress[0]["snapshot"]["fetched_at"], detail["fetched_at"])
        target_at = early["fetched_at"] - 1
        review = first_valid_query([{"stage": "query_timing", "sequence": 2, "detail": detail}],
                                   target_at, {"sequence": 1})
        self.assertEqual(review["offset_ms"], round((detail["fetched_at"] - target_at) * 1000, 1))
        self.assertGreater(review["offset_ms"], 1000)
        self.assertEqual(build_report([detail])["settle"]["late_zero_share"], 0)
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 1)

    def test_presale_page_retries_quickly_and_matching_resumes_once_on_sale(self):
        from unittest.mock import Mock
        clock = Mock()
        clock.server_timestamp.return_value = 1000.5
        monitor, _, hits = self.settle_monitor(timer_enabled=True, _target_timestamp=1000, smart_rate=True,
                                               request_mode="fast", interval=3, clock=clock)
        self.driver.execute_script("fixture.mode='presale'")
        self.assertFalse(monitor._run_single_loop(1, 3))
        self.assertLessEqual(monitor._sleep.call_args.args[0], 1)
        self.assertEqual(monitor._sale_retry, {"evidence": "rows", "retry": 1})
        self.assertEqual(hits, [])
        self.driver.execute_script("fixture.mode='twoStage'; fixture.stageDelay=5000")
        self.assertTrue(monitor._run_single_loop(2, 3))
        self.assertEqual([(hit["train_code"], hit["seat_type"]) for hit in hits], [("G101", "二等座")])
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 2)

    def test_countdown_fallback_returns_to_regular_intervals_and_finds_the_first_bookable_row(self):
        from unittest.mock import Mock
        clock = Mock()
        clock.server_timestamp.return_value = 1005
        monitor, _, hits = self.settle_monitor(timer_enabled=True, _target_timestamp=1000, smart_rate=True,
                                               request_mode="conservative", interval=6, clock=clock)
        monitor.prefill_countdown_until = time.monotonic() + 4
        self.driver.execute_script("fixture.mode='presale'")
        for index in range(1, 5):
            self.assertFalse(monitor._run_single_loop(index, 7.2))
            if index > 2:
                self.assertEqual(monitor._sale_retry["interval_ms"], 5000 if index == 3 else 7200)
        self.assertEqual(hits, [])
        self.driver.execute_script("fixture.mode='twoStage'; fixture.stageDelay=5000")
        self.assertTrue(monitor._run_single_loop(5, 7.2))
        self.assertEqual([(h["train_code"], h["seat_type"]) for h in hits], [("G101", "二等座")])
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 5)

    def test_not_on_sale_prompt_records_whether_the_query_was_sent(self):
        for mode, requests in (("dialog", 0), ("notOnSale", 1)):
            with self.subTest(mode=mode):
                self.setUp()
                self.driver.execute_script("fixture.mode=arguments[0]", mode)
                result = self.query.execute(self.click, 2)
                self.assertEqual(result["status"], "not_on_sale")
                self.assertEqual(result["requests"], requests)

    def test_http_429_preserves_cooldown_for_xhr_and_fetch(self):
        for use_fetch in (False, True):
            with self.subTest(fetch=use_fetch):
                self.setUp()
                self.driver.execute_script("fixture.useFetch=arguments[0]; fixture.httpStatus=429; fixture.retryAfter='120'", use_fetch)
                result = self.query.execute(self.click, 2)
                self.assertEqual(result["status"], "rate_limited")
                self.assertEqual(result["http_status"], 429)
                self.assertEqual(result["retry_after_seconds"], 120)
                self.assertFalse(self.query.current())

    def test_http_503_preserves_retry_after_without_reporting_success(self):
        self.driver.execute_script("fixture.httpStatus=503; fixture.retryAfter='120'")
        result = self.query.execute(self.click, 2)
        self.assertEqual(result["status"], "server_backoff")
        self.assertEqual(result["http_status"], 503)
        self.assertEqual(result["retry_after_seconds"], 120)

    def test_http_429_without_valid_retry_after_retains_risk_classification(self):
        for header in (None, "invalid", "-1"):
            with self.subTest(header=header):
                self.setUp()
                self.driver.execute_script("fixture.httpStatus=429; fixture.retryAfter=arguments[0]", header)
                result = self.query.execute(self.click, 2)
                self.assertEqual(result["status"], "rate_limited")
                self.assertIsNone(result["retry_after_seconds"])

    def test_http_date_cooldown_and_monitor_wiring(self):
        self.driver.execute_script("fixture.httpStatus=429; fixture.retryAfter=arguments[0]", formatdate(time.time() + 120, usegmt=True))
        analyzer = PageAnalyzer(self.driver, log_callback=lambda _: None)
        analyzer.resolver._name2code = {"北京": "BJP", "上海": "SHH"}
        waits = []
        progress = []
        monitor = TicketMonitor(self.driver, {"from_station_cn": "北京", "to_station_cn": "上海",
                                "date": "2026-09-10", "smart_rate": True, "interval": 3,
                                "request_mode": "fast", "query_timeout": 2},
                                param_filler=analyzer.fill_query_form, log_callback=lambda _: None,
                                progress_callback=progress.append, wait_callback=waits.append)
        self.assertFalse(monitor._run_single_loop(1, 3))
        self.assertEqual(monitor.last_query["status"], "rate_limited")
        self.assertGreaterEqual(waits[-1], 118)
        self.assertLessEqual(waits[-1], 120)
        self.assertTrue(monitor.rate_limiter.risk_detected)
        self.assertEqual(len(progress), 1)
        self.assertEqual(progress[0]["snapshot"]["status"], "error")
        self.assertEqual(progress[0]["rows"], [])
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 1)
        self.assertEqual(self.driver.current_url, self.url)

    def test_next_query_does_not_accept_a_previous_response(self):
        self.driver.execute_script("fixture.delay=650")
        self.assertEqual(self.query.execute(self.click, 0.2)["status"], "timeout")
        self.driver.execute_script("fixture.mode='unchanged'")
        self.assertEqual(self.query.execute(self.click, 1)["status"], "invalid")

    def test_identical_rows_replaced_are_fresh_and_edits_invalidate(self):
        self.assertEqual(self.query.execute(self.click, 2)["status"], "ok")
        self.assertTrue(self.query.current())
        self.driver.execute_script("document.querySelector('#fromStation').value='XXX'")
        self.assertFalse(self.query.current())

    def test_empty_result_is_success(self):
        self.driver.execute_script("fixture.mode='empty'")
        self.assertEqual(self.query.execute(self.click, 2)["status"], "empty")
        self.assertTrue(self.query.current())

    def test_navigation_invalidates_completed_query(self):
        self.query.execute(self.click, 2)
        self.driver.refresh()
        self.assertFalse(self.query.current())

    def test_late_response_is_discarded_by_new_page(self):
        self.driver.execute_script("fixture.delay=700")
        self.assertEqual(self.query.execute(self.click, 0.2)["status"], "timeout")
        self.driver.refresh()
        self.driver.execute_script(FILL_QUERY_FORM_JS, "北京", "BJP", "上海", "SHH", "2026-09-10")
        self.driver.execute_script("fixture.mode='unchanged'")
        self.assertEqual(QueryExecutor(self.driver).execute(self.click, 1)["status"], "timeout")

    def test_missing_hidden_field_fails_fill(self):
        self.driver.execute_script("document.querySelector('#fromStation').remove()")
        self.assertFalse(self.driver.execute_script(FILL_QUERY_FORM_JS, "北京", "BJP", "上海", "SHH", "2026-09-10"))

    def test_only_allowlisted_dialog_can_be_clicked(self):
        for text, kind in [("未到起售时间", "not_on_sale"), ("请完成人脸核验", "human_action"), ("确认提交订单", "human_action"), ("未知提示", "unknown"), ("尚未起售，请先登录", "human_action")]:
            self.driver.execute_script("fixture.show(arguments[0])", text)
            dialog = self.query.inspect_dialog()
            self.assertEqual(dialog["kind"], kind)
            self.assertEqual(self.driver.execute_script(DISMISS_DIALOG_JS, dialog["text"]), kind == "not_on_sale")
        self.assertEqual(self.driver.execute_script("return fixture.confirms"), 1)

    def test_login_response_classification_runs_actual_script(self):
        wrapper = """const done=arguments[arguments.length-1];
        const script=arguments[0], value=arguments[1];
        new Function('location','fetch',script)({hostname:'kyfw.12306.cn'},
          () => Promise.resolve({ok:true,json:()=>Promise.resolve(value)}), done);"""
        for value, expected in [({"data":{"flag":True}},"ok"), ({"data":{"flag":False}},"expired"), ({},"unknown"), ({"data":{"flag":"false"}},"unknown")]:
            self.assertEqual(self.driver.execute_async_script(wrapper, LOGIN_CHECK_JS, value), expected)

    def test_timed_automatic_query_acknowledges_temporary_error_then_accepts_fresh_result(self):
        for message in ('网络超时，请重试', '系统忙，请稍后再试！'):
            with self.subTest(message=message):
                self.driver.execute_script("fixture.mode='temporaryError';fixture.errorMessage=arguments[0];fixture.clicks=0;fixture.confirms=0;", message)
                analyzer = PageAnalyzer(self.driver, log_callback=lambda message: None)
                analyzer.resolver._name2code = {"北京":"BJP", "上海":"SHH"}
                progress, humans, waits = [], [], []
                monitor = TicketMonitor(self.driver, {"from_station_cn":"北京", "to_station_cn":"上海",
                    "date":"2026-09-10", "timer_enabled":True, "auto_submit":True, "target_time":"08:30:00", "query_timeout":2},
                    param_filler=analyzer.fill_query_form, log_callback=lambda message: None,
                    progress_callback=progress.append, human_action_callback=humans.append, wait_callback=waits.append)
                self.assertFalse(monitor._run_single_loop(1, 6))
                self.assertEqual(progress[-1]["snapshot"]["status"], "error")
                self.assertEqual(progress[-1]["rows"], [])
                self.assertEqual(self.driver.execute_script("return [fixture.clicks,fixture.confirms]"), [1, 1])
                self.assertGreaterEqual(waits[-1], 6)
                self.driver.execute_script("fixture.mode='empty'")
                self.assertFalse(monitor._run_single_loop(2, 6))
                self.assertEqual(progress[-1]["status"], "empty")
                self.assertEqual(self.driver.execute_script("return [fixture.clicks,fixture.confirms]"), [2, 1])
                self.assertEqual(humans, [])

    def test_temporary_error_dismissal_rechecks_other_dialogs_and_query_page(self):
        self.driver.execute_script("fixture.show('网络超时，请重试')")
        dialog = self.query.inspect_dialog()
        self.assertEqual(dialog["kind"], "transient_error")
        self.driver.execute_script("document.body.insertAdjacentHTML('beforeend','<div id=randCode>验证码</div>')")
        self.assertFalse(self.driver.execute_script(DISMISS_DIALOG_JS, dialog["text"], "transient_error"))
        self.driver.execute_script("document.getElementById('randCode').remove();document.getElementById('dialogs').insertAdjacentHTML('beforeend','<div role=dialog>请确认订单<button>确定</button></div>')")
        self.assertEqual(self.query.inspect_dialog()["kind"], "human_action")
        self.assertFalse(self.query.dismiss_transient_error())
        self.driver.execute_script("fixture.show('网络超时，请重试');document.getElementById('query_ticket').remove()")
        self.assertFalse(self.query.dismiss_transient_error())
        self.assertEqual(self.driver.execute_script("return fixture.confirms"), 0)

    def test_monitor_transaction_publishes_only_confirmed_empty_rows(self):
        self.driver.execute_script("fixture.mode='empty'")
        analyzer = PageAnalyzer(self.driver, log_callback=lambda message: None)
        analyzer.resolver._name2code = {"北京":"BJP", "上海":"SHH"}
        progress = []
        monitor = TicketMonitor(self.driver, {"from_station_cn":"北京", "to_station_cn":"上海", "date":"2026-09-10", "timer_enabled":True, "target_time":"08:30:00", "query_timeout":2},
                                param_filler=analyzer.fill_query_form, log_callback=lambda message: None,
                                progress_callback=progress.append, wait_callback=lambda seconds: None)
        monitor._is_burst_mode = lambda loop: True
        self.assertFalse(monitor._run_single_loop(1, 1))
        self.assertEqual(progress[0]["status"], "empty")
        self.assertEqual(progress[0]["rows"], [])
        self.assertTrue(progress[0]["query_id"])

    def test_monitor_refills_after_hidden_field_is_changed(self):
        analyzer = PageAnalyzer(self.driver, log_callback=lambda message: None)
        analyzer.resolver._name2code = {"北京":"BJP", "上海":"SHH"}
        monitor = TicketMonitor(self.driver, {"from_station_cn":"北京", "to_station_cn":"上海", "date":"2026-09-10"}, param_filler=analyzer.fill_query_form)
        self.assertTrue(monitor._fill_query_params())
        self.driver.execute_script("document.querySelector('#fromStation').value='WRONG'")
        self.assertTrue(monitor._fill_query_params())
        self.assertEqual(self.driver.execute_script("return document.querySelector('#fromStation').value"), "BJP")

    def test_numeric_and_y_trains_are_read_from_train_field_not_fares(self):
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td><a class="number">1461</a></td><td>2026-09-10 08:30 1234.50</td></tr>'+
          '<tr id="ticket_b"><td><a class="number">Y701</a></td><td>G101 20:00</td></tr>'+
          '<tr id="ticket_c"><td>08:30</td><td>1461 元</td></tr>';""")
        parser = RowParser(self.driver, SeatType.get_prefix)
        self.assertEqual([row['train'] for row in parser.parse_rows()], ["1461", "Y701"])

    def test_failed_candidate_yields_to_other_real_inventory_during_fallback(self):
        from unittest.mock import patch
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>G101</td><td id="ZE_a">有</td><td><a class="btn72">预订</a></td></tr>'+
          '<tr id="ticket_b"><td>G102</td><td id="ZE_b">有</td><td><a class="btn72">预订</a></td></tr>';""")
        monitor = TicketMonitor(self.driver, {"train_code": "G101,G102", "seat_keyword": "二等座",
                                             "auto_alternate": True}, log_callback=lambda _: None)
        monitor._prefer_alternate = True
        monitor._row_snapshot = monitor.row_parser.snapshot_rows(monitor.target_seats)
        with patch("gui_12306_0.time.monotonic", return_value=100):
            monitor._cool_down_candidate("G101", "二等座", "book")
            hit = monitor._find_hit_row()
            self.assertEqual((hit[0], hit[-1]), ("G102", "book"))
        with patch("gui_12306_0.time.monotonic", return_value=130):
            self.assertEqual(monitor._find_hit_row()[0], "G101")
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 0)

    def test_waitlist_cooldown_keeps_other_seat_and_preserves_fresh_button_check(self):
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>G101</td><td id="ZE_a"><a>候补</a></td>'+
          '<td id="ZY_a"><a>候补</a></td></tr>';""")
        monitor = TicketMonitor(self.driver, {"train_code": "G101", "seat_keyword": "二等座,一等座",
            "date": "2026-10-10", "from_station_cn": "北京", "to_station_cn": "上海",
            "auto_alternate": True}, log_callback=lambda _: None)
        monitor._cool_down_candidate("G101", "二等座", "alternate")
        hit = monitor._find_hit_row()
        self.assertEqual((hit[1], hit[-1]), ("一等座", "alternate"))
        self.driver.execute_script("document.querySelector('#ZY_a a').remove()")
        result = monitor.alternate_flow.try_alternate_order(hit[3], hit[0], hit[1])
        self.assertEqual(result.status, "not_submitted")
        self.assertTrue(result.no_order)
        self.assertTrue(result.evidence["candidate_unavailable"])

    def test_batch_snapshot_reused_for_display_and_matching(self):
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          Array.from({length:100},(_,i)=>'<tr id="ticket_'+i+'"><td>G'+(i+1)+'</td>'+
            '<td id="ZE_'+i+'">有</td><td><a class="btn72">预订</a></td></tr>').join('');""")
        monitor = TicketMonitor(self.driver, {"train_code":"G100", "seat_keyword":"二等座"}, log_callback=lambda _:None)
        original = self.driver.execute
        calls = []
        def counted(command, params=None):
            calls.append(command)
            return original(command, params)
        self.driver.execute = counted
        try:
            monitor._row_snapshot = monitor.row_parser.snapshot_rows(monitor.target_seats)
            shown = monitor.row_parser.display_rows(monitor._row_snapshot)
            hit = monitor._find_hit_row({})
        finally:
            self.driver.execute = original
        self.assertEqual(len(shown), 100)
        self.assertEqual(hit[0], "G100")
        self.assertLessEqual(len(calls), 15)
        self.assertLessEqual(calls.count('getElementText'), 1)
        # A cached seat value must not override a newer value on the page.
        self.driver.execute_script("document.getElementById('ZE_99').innerText='无'")
        self.assertIsNone(monitor._find_hit_row({}))

    def test_snapshot_binds_each_visible_row_before_filtering_train_codes(self):
        self.driver.execute_script("""
          const table = document.getElementById('queryLeftTable');
          table.closest('table').insertAdjacentHTML('afterbegin',
            '<thead><tr><th>车次</th><th>二等座</th><th>一等座</th></tr></thead>');
          table.innerHTML =
            '<tr id="ticket_invalid"><td>无效</td><td>有</td></tr>'+
            '<tr id="ticket_hidden" hidden><td>G102</td><td>有</td></tr>'+
            '<tr id="ticket_a"><td>G103</td><td><a>候补</a></td><td id="ZY_a">有</td></tr>'+
            '<tr id="ticket_b"><td>G104</td><td id="ZE_b"><div>候补</div></td><td>无</td></tr>';
        """)
        rows = RowParser(self.driver, SeatType.get_prefix).snapshot_rows()
        self.assertEqual([(r["train"], r["element"].get_attribute("id")) for r in rows],
                         [("G103", "ticket_a"), ("G104", "ticket_b")])
        self.assertEqual([r["seats"]["二等座"] for r in rows], ["候补", "候补"])
        self.assertEqual([r["alternate_available"]["二等座"] for r in rows], [False, True])
        self.assertEqual([r["seat_indices"]["一等座"] for r in rows], [2, 2])

    def test_stale_row_is_invalid_then_recovered_without_querying_again(self):
        from selenium.common.exceptions import StaleElementReferenceException
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>G101</td><td id="ZE_a">有</td><td><a class="btn72">预订</a></td></tr>';""")
        monitor = TicketMonitor(self.driver, {"train_code": "G101", "seat_keyword": "二等座"}, log_callback=lambda _: None)
        monitor._row_snapshot = monitor.row_parser.snapshot_rows(monitor.target_seats)
        self.driver.execute_script("const t=document.getElementById('queryLeftTable'); t.innerHTML=t.innerHTML")
        with self.assertRaises(StaleElementReferenceException):
            monitor._find_hit_row()
        self.assertEqual(monitor._scan_current_rows()[:3], ("G101", "二等座", "有"))

    def test_new_dom_revision_can_be_resnapshotted_only_for_the_same_completed_query(self):
        self.assertEqual(self.query.execute(self.click, 2)["status"], "ok")
        monitor = TicketMonitor(self.driver, {"train_code": "G101", "seat_keyword": "二等座"}, log_callback=lambda _: None)
        monitor.query_executor = self.query
        monitor._row_snapshot = monitor.row_parser.snapshot_rows(monitor.target_seats)
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>G101</td><td id="ZE_a">有</td><td><a class="btn72">预订</a></td></tr>';""")
        time.sleep(0.35)
        self.assertEqual(monitor._scan_current_rows()[:3], ("G101", "二等座", "有"))
        self.assertEqual(self.driver.execute_script("return fixture.clicks"), 1)
        self.driver.execute_script("document.getElementById('train_date').value='2026-09-11'")
        from selenium.common.exceptions import StaleElementReferenceException
        with self.assertRaises(StaleElementReferenceException):
            monitor._scan_current_rows()

    def test_pending_query_observation_uses_one_script_per_poll(self):
        self.driver.execute_script("fixture.mode='unchanged'")
        original = self.driver.execute_script
        calls = []
        def counted(script, *args):
            calls.append(script)
            return original(script, *args)
        self.driver.execute_script = counted
        try:
            started = time.monotonic()
            self.assertEqual(self.query.execute(self.click, 1.2)["status"], "timeout")
            elapsed = time.monotonic() - started
        finally:
            self.driver.execute_script = original
        from railwatch_query import QUERY_OBSERVATION_JS
        polls = sum(script == QUERY_OBSERVATION_JS for script in calls)
        self.assertGreater(polls, 0)
        self.assertLessEqual(polls / elapsed, 10.5)
        self.assertEqual(len(calls) - polls, 1)  # Form, dialog and observer are armed atomically.

    def test_structured_rows_use_real_cells_and_explicit_arrival_day(self):
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td><a class="number">G101</a><div class="cdz"><strong>张家界西</strong><strong>上海虹桥</strong></div>'+
          '<div class="cds"><strong>23:10</strong><strong>07:20</strong></div><div class="ls"><span>次日到达</span></div></td>'+
          '<td id="ZE_a">3</td><td id="ZY_a">无</td><td id="WZ_a">候补</td><td id="TZ_a">不适用</td></tr>';""")
        rows = RowParser(self.driver, SeatType.get_prefix).parse_rows()
        self.assertEqual(rows[0]["from_station"], "张家界西")
        self.assertEqual(rows[0]["to_station"], "上海虹桥")
        self.assertEqual(rows[0]["departure_time"], "23:10")
        self.assertEqual(rows[0]["arrival_time"], "07:20")
        self.assertEqual(rows[0]["arrival_day_offset"], 1)
        self.assertEqual(rows[0]["seats"]["二等座"]["count"], 3)
        self.assertEqual(rows[0]["seats"]["一等座"]["status"], "unavailable")
        self.assertEqual(rows[0]["seats"]["无座"]["status"], "alternate")
        self.assertEqual(rows[0]["seats"]["特等座"]["status"], "not_applicable")
        self.assertEqual(rows[0]["seats"]["软卧"]["status"], "unknown")
        self.driver.execute_script("document.querySelector('.ls').remove(); document.querySelector('.cdz').innerHTML += '<strong>歧义站</strong>'")
        ambiguous = RowParser(self.driver, SeatType.get_prefix).parse_rows()[0]
        self.assertIsNone(ambiguous["from_station"])
        self.assertIsNone(ambiguous["arrival_day_offset"])

    def test_waitlist_batch_skips_unavailable_seats_with_bounded_commands(self):
        for count in (1, 20, 100):
            with self.subTest(trains=count):
                self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
                  Array.from({length:arguments[0]},(_,i)=>'<tr id="ticket_'+i+'"><td>G'+(i+1)+'</td>'+
                    '<td id="ZE_'+i+'">'+(i===arguments[0]-1?'<a>候补</a>':'无')+'</td><td id="ZY_'+i+'">无</td></tr>').join('');""", count)
                monitor = TicketMonitor(self.driver, {"seat_keyword":"二等座,一等座", "auto_alternate":True}, log_callback=lambda _:None)
                original, calls = self.driver.execute, []
                def counted(command, params=None):
                    calls.append(command)
                    return original(command, params)
                self.driver.execute = counted
                try:
                    monitor._row_snapshot = monitor.row_parser.snapshot_rows(monitor.target_seats)
                    hit = monitor._find_hit_row()
                finally:
                    self.driver.execute = original
                self.assertEqual((hit[0], hit[-1]), (f"G{count}", "alternate"))
                self.assertLessEqual(len(calls), 8)
                # Final candidate must be re-read after a cached available flag.
                self.driver.execute_script("document.querySelector('#ZE_'+arguments[0]+' a').setAttribute('aria-disabled','true')", count-1)
                self.assertIsNone(monitor._find_hit_row())

    def test_batch_waitlist_ignores_hidden_disabled_and_other_seat_controls(self):
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>G101</td><td id="ZE_a"><a style="visibility:hidden">候补</a>'+
          '<button disabled>候补</button><a aria-disabled="true">候补</a></td><td id="ZY_a"><a>候补</a></td></tr>';""")
        monitor = TicketMonitor(self.driver, {"seat_keyword":"二等座", "auto_alternate":True}, log_callback=lambda _:None)
        self.assertIsNone(monitor._find_hit_row())

    def test_live_waitlist_cell_is_selected_and_clicked_only_for_its_seat(self):
        self.driver.execute_script("""window.waitlistClicks=[];
          document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>G101</td><td id="ZE_a" role="button" tabindex="0" '+
          'hbdata="fixture" hbid="fixture" onclick="window.waitlistClicks.push(this.id)">候补</td>'+
          '<td id="ZY_a" role="button" hbdata="fixture" hbid="fixture" '+
          'onclick="window.waitlistClicks.push(this.id)">候补</td></tr>';""")
        monitor = TicketMonitor(self.driver, {"train_code":"G101", "seat_keyword":"二等座",
            "auto_alternate":True}, log_callback=lambda _:None)
        monitor._row_snapshot = monitor.row_parser.snapshot_rows(monitor.target_seats)
        self.assertTrue(monitor._row_snapshot[0]["alternate_available"]["二等座"])
        hit = monitor._find_hit_row()
        self.assertEqual((hit[0], hit[1], hit[-1]), ("G101", "二等座", "alternate"))
        hit[4].click()
        self.assertEqual(self.driver.execute_script("return window.waitlistClicks"), ["ZE_a"])
        # A stale batch flag cannot authorize a cell whose control disappeared.
        self.driver.execute_script("document.getElementById('ZE_a').removeAttribute('onclick')")
        self.assertIsNone(monitor._find_hit_row())

    def test_waitlist_cell_requires_action_metadata_and_respects_disabled_controls(self):
        changes = ["cell.removeAttribute('role')", "cell.removeAttribute('hbdata')",
                   "cell.setAttribute('hbid','')", "cell.setAttribute('onclick','')",
                   "cell.setAttribute('aria-disabled','true')", "cell.style.visibility='hidden'",
                   "cell.parentElement.style.opacity='0'",
                   "cell.innerHTML='<button disabled>候补</button>'", "cell.innerText='无'"]
        for change in changes:
            with self.subTest(change=change):
                self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
                  '<tr id="ticket_a"><td>G101</td><td id="ZE_a" role="button" '+
                  'hbdata="fixture" hbid="fixture" onclick="void 0">候补</td>'+
                  '<td id="ZY_a"><a>候补</a></td></tr>';
                  const cell=document.getElementById('ZE_a');""" + change)
                monitor = TicketMonitor(self.driver, {"seat_keyword":"二等座", "auto_alternate":True},
                                        log_callback=lambda _:None)
                row = monitor.row_parser.snapshot_rows(monitor.target_seats)[0]
                self.assertFalse(row["alternate_available"]["二等座"])
                self.assertIsNone(monitor._find_alternate_button(row["element"], "二等座"))

    def test_presale_markers_are_recorded_without_changing_matching(self):
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>G101</td><td id="ZE_a">*</td><td id="ZY_a">*</td><td id="SWZ_a">--</td>'+
          '<td>12点<br>起售</td></tr>'+
          '<tr id="ticket_b"><td>G102</td><td id="ZE_b">有</td><td id="ZY_b">*</td><td><a class="btn72">预订</a></td></tr>';""")
        monitor = TicketMonitor(self.driver, {"train_code": "G101,G102", "seat_keyword": "二等座"},
                                log_callback=lambda _: None)
        monitor._row_snapshot = monitor.row_parser.snapshot_rows(list(dict.fromkeys([*DISPLAY_SEATS, *monitor.target_seats])))
        flags = {row["train"]: row["presale"] for row in monitor._row_snapshot}
        self.assertEqual(flags["G101"], {"stars": 2, "sale_text": True, "label": "12点起售", "book": False})
        self.assertEqual(flags["G102"], {"stars": 1, "sale_text": False, "label": None, "book": True})
        self.assertEqual(RowParser.presale_summary(monitor._row_snapshot),
                         {"rows": 2, "sale_text_rows": 1, "star_rows": 2, "all_star_rows": 1, "book_rows": 1,
                          "labels": ["12点起售"]})
        self.assertNotIn("presale", RowParser.structured_rows(monitor._row_snapshot, "2026-09-10")[0])
        self.assertEqual(monitor._find_hit_row()[:2], ("G102", "二等座"))

    def test_advanced_sleeper_uses_its_own_inventory(self):
        self.driver.execute_script("""document.getElementById('queryLeftTable').innerHTML=
          '<tr id="ticket_a"><td>D101</td><td id="RW_a">有</td><td id="GR_a">无</td><td><a class="btn72">预订</a></td></tr>';""")
        monitor = TicketMonitor(self.driver, {"train_code":"D101", "seat_keyword":"高级软卧"}, log_callback=lambda _:None)
        self.assertIsNone(monitor._find_hit_row({}))
        self.driver.execute_script("document.getElementById('GR_a').innerText='有'")
        self.assertEqual(monitor._find_hit_row({})[1], "高级软卧")


if __name__ == "__main__":
    unittest.main(verbosity=2)
