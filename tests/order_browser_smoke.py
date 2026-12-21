"""Actual Chrome + visible DOM; isolated profile and blocked railway network."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tempfile
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from gui_12306_0 import TicketMonitor
from railwatch_bridge import CHROMEDRIVER_PATH, RailWatchBridge
from railwatch_order_page import OrderPage, ConfirmationOutcome
from railwatch_orders import OrderIntent, OrderJournal, OrderResult
from railwatch_task import MonitorTask, TaskCancelled, guard_browser
from selenium.webdriver.remote.command import Command
from railwatch_submit_flow import SubmitFlow


def assert_passive_recovery(case, intent):
    with tempfile.TemporaryDirectory() as folder:
        bridge = RailWatchBridge(folder, event_callback=Mock())
        try:
            bridge._notify_async = bridge._start_monitor_heartbeat = Mock()
            bridge.driver = case.driver
            bridge.order_journal.begin("saved", intent, {"auto_submit": True, "auto_alternate": True})
            bridge._task = MonitorTask({})
            case.driver.execute_script("window.reviewClicks=0;document.addEventListener('click',()=>reviewClicks++,true)")
            url = case.driver.current_url
            reader = OrderPage(case.driver, allow_fixture=True)
            with (patch("railwatch_bridge.OrderPage", return_value=reader),
                  patch.object(reader, "result", wraps=reader.result) as read,
                  patch.object(bridge.order_journal, "claim_resume") as claim,
                  patch.object(case.driver, "get") as navigate):
                bridge._resume_order_worker(bridge._task, bridge.order_journal.pending())
                read.assert_called_once()
                claim.assert_not_called()
                navigate.assert_not_called()
            case.assertEqual(case.driver.current_url, url)
            case.assertEqual(case.driver.execute_script("return reviewClicks"), 0)
            case.assertFalse(bridge.order_journal.submission_started(intent.intent_id))
        finally:
            bridge.notification_service.close()


class OrderBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = tempfile.TemporaryDirectory(prefix="railwatch-order-browser-")
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        options.add_argument("--disable-background-networking")
        options.add_argument(f"--user-data-dir={cls.profile.name}")
        cls.driver = webdriver.Chrome(service=Service(CHROMEDRIVER_PATH), options=options)
        cls.driver.execute_cdp_cmd("Network.enable", {})
        cls.driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["*12306.cn*"]})

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()
        cls.profile.cleanup()

    def setUp(self):
        self.driver.get((Path(__file__).parent / "fixtures/orders.html").resolve().as_uri())
        self.page = OrderPage(self.driver, allow_fixture=True, poll_interval=0.05)
        self.intent = OrderIntent("regular", "G101", "2026-09-10", "北京", "上海", "二等座", ("张三",), "开车前1小时")

    def load_unpaid_card(self):
        self.driver.get((Path(__file__).parent / "fixtures/regular-unpaid-order.html").resolve().as_uri())
        self.intent = OrderIntent("regular", "G9", "2026-10-12", "北京南", "上海虹桥", "二等座", ("张三",))
        self.js("window.orderActions=0;document.addEventListener('click',()=>window.orderActions++);")

    def test_waitlist_checkout_binds_only_via_order_list_and_preserves_payment_tab(self):
        self.driver.get((Path(__file__).parent / "fixtures/lineUp_payConfirm.html").resolve().as_uri())
        selected = replace(self.intent, kind="alternate")
        checkout = self.page.snapshot()
        self.assertTrue(checkout["alternateCheckout"])
        self.assertEqual(checkout["payment_countdown_seconds"], 19 * 60 + 12)
        self.assertEqual(self.page.result(selected).status, "unknown")
        original_tab, original_tabs = self.driver.current_window_handle, self.driver.window_handles
        native_get = self.driver.get
        def official_orders(url):
            self.assertEqual(url, "https://kyfw.12306.cn/otn/view/lineUp_order.html")
            native_get((Path(__file__).parent / "fixtures/candidate-unpaid-order.html").resolve().as_uri())
        with patch.object(self.driver, "get", side_effect=official_orders):
            result = self.page.wait_result(selected, submitted=True)
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertEqual(self.driver.current_window_handle, original_tab)
        self.assertEqual(self.driver.window_handles, original_tabs)
        self.assertTrue(self.page.snapshot()["alternateCheckout"])
        self.assertAlmostEqual(result.review["payment_deadline_at"] - result.review["payment_countdown_observed_at"],
                               36 * 60 + 58)
        self.assertEqual(self.js("return window.orderActions"), 0)

    def test_waitlist_checkout_with_wrong_official_order_remains_unresolved(self):
        self.driver.get((Path(__file__).parent / "fixtures/lineUp_payConfirm.html").resolve().as_uri())
        original_tab, original_tabs = self.driver.current_window_handle, self.driver.window_handles
        self.page.RECOVERY_TAB_TIMEOUT = .1
        native_get = self.driver.get
        def wrong_order(url):
            native_get((Path(__file__).parent / "fixtures/candidate-unpaid-order.html").resolve().as_uri())
            self.js("document.querySelector('p').innerText='G102 2026-09-10 北京 上海 二等座'")
        with patch.object(self.driver, "get", side_effect=wrong_order):
            result = self.page.reconcile(replace(self.intent, kind="alternate"), navigate=True)
        self.assertEqual(result.status, "unknown")
        self.assertFalse(result.order_id)
        self.assertEqual(self.driver.current_window_handle, original_tab)
        self.assertEqual(self.driver.window_handles, original_tabs)
        self.assertEqual(self.js("return window.orderActions"), 0)

    def test_quiet_car_requires_specific_handoff_and_keeps_original_page(self):
        self.js("document.body.insertAdjacentHTML('beforeend','<div class=up-box id=content_defaultwarningAlert_id>选择该车次二等座可能候补到静音车厢，是否继续选择？</div>')")
        with patch.object(self.driver, "get") as navigate:
            result = self.page.reconcile(replace(self.intent, kind="alternate"), navigate=True)
        self.assertEqual(result.status, "verification")
        self.assertIn("静音车厢", result.reason)
        navigate.assert_not_called()

    def test_unpaid_card_reads_scoped_button_identity_and_ticket_status_without_clicking(self):
        self.load_unpaid_card()
        result = self.page.result(self.intent, submitted=True)
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertTrue(result.evidence["matched"])
        self.assertEqual(result.evidence["state"], "待支付")
        self.assertEqual(result.review, {"ticket_price": "661.0", "seat_assignments": ["09车02A号"]})
        self.assertEqual(self.js("return window.orderActions"), 0)

    def test_payment_metadata_stays_in_its_order_card_and_seat_column(self):
        self.load_unpaid_card()
        self.js("""
          const first=document.querySelector('.order-item-bd tr');
          const second=first.cloneNode(true);
          first.cells[0].rowSpan=2;
          second.cells[0].remove();
          second.cells[0].append('88车02B号');
          second.cells[1].lastElementChild.innerText='09车02B号';
          first.after(second);
          document.querySelector('.order-item').insertAdjacentHTML('afterend',
            '<div class="order-item"><a>继续支付（5分09秒）</a></div>');
        """)
        original, other = self.page.snapshot()["orders"]
        self.assertEqual(original["seat_assignments"], ["09车02A号", "09车02B号"])
        self.assertEqual(original["ticket_price"], "661.0")
        self.assertIsNone(original["payment_countdown_seconds"])
        self.assertEqual(other["payment_countdown_seconds"], 309)
        self.assertEqual(other["seat_assignments"], [])

    def test_unpaid_card_still_requires_exact_saved_trip_and_order_identity(self):
        self.load_unpaid_card()
        for changed in (replace(self.intent, train_code="G90"), replace(self.intent, date="2026-09-28"),
                        replace(self.intent, from_station="北京"), replace(self.intent, to_station="上海"),
                        replace(self.intent, seat="一等座"), replace(self.intent, passengers=("李四",))):
            with self.subTest(intent=changed):
                self.assertEqual(self.page.result(changed, submitted=True).status, "unknown")
        self.assertEqual(self.page.result(self.intent, known_id="E999999").status, "unknown")
        self.assertEqual(self.page.result(self.intent, known_id="E123456").status, "pending_payment")

    def test_unpaid_card_conflicting_or_missing_identity_never_confirms_an_order(self):
        for mutation in (
            "document.querySelector('#cancelBtn').dataset.sequence='E999999'",
            "document.querySelector('#cancelBtn').dataset.sequence=''",
            "document.querySelector('.order-item-hd').append('订单号：E999999')",
            "document.querySelectorAll('[data-sequence]').forEach(e=>e.removeAttribute('data-sequence'))",
            "document.querySelectorAll('[data-sequence]').forEach(e=>e.style.display='none')",
        ):
            with self.subTest(mutation=mutation):
                self.load_unpaid_card()
                self.js(mutation)
                self.assertEqual(self.page.result(self.intent, submitted=True).status, "unknown")

    def test_unpaid_card_cannot_borrow_another_cards_identity(self):
        self.load_unpaid_card()
        self.js("""document.querySelectorAll('[data-sequence]').forEach(e=>e.removeAttribute('data-sequence'));
          document.body.insertAdjacentHTML('beforeend','<div class="order-item"><div class="order-item-ft"><a data-sequence="E999999">去支付</a></div></div>');""")
        self.assertEqual(self.page.result(self.intent, submitted=True).status, "unknown")

    def test_unpaid_card_conflicting_ticket_states_are_not_treated_as_complete(self):
        self.load_unpaid_card()
        self.js("""document.querySelector('.ticket-status-name').insertAdjacentHTML('afterend',
          '<div class="ticket-status-name">已取消</div>')""")
        result = self.page.result(self.intent, submitted=True)
        self.assertEqual((result.status, result.order_id), ("unknown", ""))
        self.assertIn("车票状态不一致", result.reason)

    def js(self, script, *args):
        return self.driver.execute_script(script, *args)

    def test_same_origin_conf_and_hot_header_identity(self):
        import hashlib
        from railwatch_trip_check import account_identity, ACCOUNT_CONF_JS
        user = "fixture.123"
        digest = hashlib.sha256(user.encode()).hexdigest()
        self.js("document.body.dataset.railwatchFixtureUser=arguments[0]", user)
        self.assertIsNone(account_identity(self.driver))
        self.assertEqual(account_identity(self.driver, allow_fixture=True), digest)
        # Run the production script with a local fetch double. No railway traffic.
        def probe(login="Y", username=user, *, hot=False, origin="https://kyfw.12306.cn",
                  header=None, ok=True, page_login="Y", hang=False):
            return self.driver.execute_async_script("""
                const [script, login, user, hot, origin, header, ok, pageLogin, hang, done]=arguments;
                const calls=[], loc={origin, protocol:'https:'};
                const page={isLogin:pageLogin,getUserName:header,nameShow:'测试'};
                const a=document.createElement('a');
                a.innerText='测试';document.body.append(a);
                const dom={querySelectorAll:()=>header?[a]:[]};
                const fetch=async(url,opts)=>{
                  calls.push([url,opts.method,opts.mode,opts.credentials,opts.redirect,!!opts.signal]);
                  if(hang) return new Promise(()=>{});
                  return {ok,json:async()=>({data:{is_login:login,user_name:user,name:'测试'}})};
                };
                const run=new Function('location','window','document','fetch',
                  'return function(){'+script+'}')(loc,page,dom,fetch);
                run(hot,false,id=>{a.remove();done([id,calls])});
            """, ACCOUNT_CONF_JS, login, username, hot, origin, header, ok, page_login, hang)
        self.assertEqual(probe(), [digest, [["/otn/login/conf", "POST", "same-origin", "same-origin", "error", True]]])
        self.assertEqual(probe(hot=True, header=user), [digest, []])
        self.assertNotEqual(probe(hot=True, header="changed")[0], digest)
        self.assertEqual(probe(hot=True, header=user, page_login="N"), [None, []])
        self.assertEqual(probe(origin="https://other.invalid"), [None, []])
        for kwargs in ({"login":"N"}, {"username":" "}, {"header":"changed"}, {"ok":False}, {"hang":True}):
            self.assertIsNone(probe(**kwargs)[0])

        # Live train_order.html race: page initializes window.getUserName and #J-header-logout
        # while ACCOUNT_CONF_JS fetch('/otn/login/conf') is in flight.
        def probe_init_race(late_user, late_name):
            return self.driver.execute_async_script("""
                const [script, expectedUser, lateUser, lateName, done] = arguments;
                const loc = {origin:'https://kyfw.12306.cn', protocol:'https:', href:'https://kyfw.12306.cn/otn/view/train_order.html'};
                const page = {};
                const li = document.createElement('li');
                li.id = 'J-header-logout'; li.style.display = 'none';
                const a = document.createElement('a'); a.className = 'txt-primary';
                li.append(a); document.body.append(li);
                const fetch = async () => {
                  page.getUserName = lateUser;
                  page.nameShow = lateName;
                  page.isLogin = 'Y';
                  page.ajaxLogin_flag = true;
                  a.innerText = lateName;
                  li.style.display = 'block';
                  return {ok:true, json:async()=>({data:{is_login:'Y', user_name:expectedUser, name:'测试'}})};
                };
                const run = new Function('location','window','document','fetch',
                  'return function(){'+script+'}')(loc, page, document, fetch);
                run(true, false, id => { li.remove(); done(id); });
            """, ACCOUNT_CONF_JS, user, late_user, late_name)
        self.assertEqual(probe_init_race(user, "测试"), digest)
        self.assertIsNone(probe_init_race("other.user", "测试"))
        self.assertIsNone(probe_init_race(user, "别人"))

        # P1-3: initializing window.getUserName during fetch must NOT return a reusable stamp.
        init_with_prior = self.driver.execute_async_script("""
            const [script, expectedUser, done] = arguments;
            const loc = {origin:'https://kyfw.12306.cn', protocol:'https:', href:'https://kyfw.12306.cn/otn/confirmPassenger/initDc'};
            const page = {};
            const a = document.createElement('a'); a.id = 'login_user'; a.innerText = '您好，测试';
            document.body.append(a);
            const fetch = async () => {
              page.getUserName = expectedUser; page.nameShow = '测试'; page.isLogin = 'Y'; page.ajaxLogin_flag = true;
              return {ok:true, json:async()=>({data:{is_login:'Y', user_name:expectedUser, name:'测试'}})};
            };
            const run = new Function('location','window','document','fetch',
              'return function(){'+script+'}')(loc, page, document, fetch);
            run(true, false, '', result => { a.remove(); done(result); });
        """, ACCOUNT_CONF_JS, user)
        self.assertEqual(init_with_prior, digest)
        self.assertNotIsInstance(init_with_prior, dict)

    def test_live_train_order_empty_dom_and_mask_loading_states(self):
        from railwatch_order_page import SNAPSHOT_JS
        from railwatch_trip_check import TAB_STATE_JS
        # Exact DOM skeleton captured from live https://kyfw.12306.cn/otn/view/train_order.html.
        self.js("""
          document.body.innerHTML = `
            <div class="panel-tab">
              <div class="tab-hd">
                <ul class="tab-hd-list" id="order_tab">
                  <li class="active"><a href="javascript:;">未完成订单 </a></li>
                  <li data-type="0"><a href="javascript:;">未出行订单 </a></li>
                  <li data-type="1"><a href="javascript:;">历史订单</a></li>
                </ul>
              </div>
              <div class="tab-bd">
                <div class="tab-item" id="tab0" style="display:block">
                  <div class="order-item" id="not_complete"></div>
                </div>
                <div class="tab-item" id="tab1" style="display:none">
                  <div id="not_travel"></div>
                </div>
              </div>
            </div>
            <div class="panel-tab" id="noDataDom" style="display:none">
              <div class="order-empty"><div class="empty-txt"><p>您没有对应的订单内容哦～</p></div></div>
            </div>
            <div class="mask" id="rw_mask" style="display:block">
              <img src="../images/loading.gif" alt="loading" />
            </div>
          `;
        """)
        # 1) Initial unloaded #not_complete with .mask loading: no phantom order card, loading detected.
        snap = self.js(SNAPSHOT_JS)
        state = self.js(TAB_STATE_JS)
        self.assertEqual(snap["orders"], [])
        self.assertFalse(snap["pendingEmpty"])
        self.assertEqual(state["active"], ["未完成订单"])
        self.assertEqual(state["loading"], 1)
        self.assertFalse(state["empty"])
        # 2) Unfinished AJAX renders #no_data_temp ("未完成的订单") while mask still fading -> not pendingEmpty yet.
        self.js("""
          document.getElementById('not_complete').innerHTML = `
            <div class="order-empty"><div class="empty-txt">
              <p>您没有未完成的订单哦～</p>
              <p>您可以通过<a href="https://kyfw.12306.cn/otn/leftTicket/init">车票预订</a>功能，来制定出行计划。</p>
            </div></div>`;
        """)
        self.assertFalse(self.js(SNAPSHOT_JS)["pendingEmpty"])
        # 3) Mask hides -> pendingEmpty is True, orders still [], untraveled empty stays False.
        self.js("document.getElementById('rw_mask').style.display = 'none';")
        snap = self.js(SNAPSHOT_JS)
        state = self.js(TAB_STATE_JS)
        self.assertEqual(snap["orders"], [])
        self.assertTrue(snap["pendingEmpty"])
        self.assertEqual(state["loading"], 0)
        self.assertFalse(state["empty"])
        # 4) Switch to untraveled tab before AJAX finishes (#not_travel blank) -> empty must be False (fail closed).
        self.js("""
          const items = document.querySelectorAll('#order_tab li');
          items[0].classList.remove('active'); items[1].classList.add('active');
          document.getElementById('tab0').style.display = 'none';
          document.getElementById('tab1').style.display = 'block';
        """)
        state = self.js(TAB_STATE_JS)
        self.assertEqual(state["active"], ["未出行订单"])
        self.assertFalse(state["empty"])
        # 5) Untraveled AJAX renders real #no_data_temp ("对应的订单内容") -> empty becomes True!
        self.js("""
          document.getElementById('not_travel').innerHTML = `
            <div class="order-empty"><div class="empty-txt">
              <p>您没有对应的订单内容哦～</p>
              <p>您可以通过<a href="https://kyfw.12306.cn/otn/leftTicket/init">车票预订</a>功能，来制定出行计划。</p>
            </div></div>`;
        """)
        state = self.js(TAB_STATE_JS)
        self.assertTrue(state["empty"])
        self.assertEqual(state["loading"], 0)
        self.assertEqual(self.js(SNAPSHOT_JS)["orders"], [])
        # 6) P1-1: sibling error next to empty placeholder or missing #not_travel must fail closed.
        self.js("document.getElementById('not_travel').insertAdjacentHTML('beforeend', '<div class=\"error-txt\">查询失败，请重试</div>');")
        self.assertFalse(self.js(TAB_STATE_JS)["empty"])
        self.js("document.getElementById('not_travel').remove(); document.getElementById('noDataDom').style.display='block';")
        self.assertFalse(self.js(TAB_STATE_JS)["empty"])
        # 7) P2-1: composite .loading.mask without <img> still counts as loading.
        self.js("""
          document.body.innerHTML = `
            <div class="order-item" id="not_complete"><div class="order-empty"><p>您没有未完成的订单哦～</p></div></div>
            <div class="loading mask">加载中</div>`;
        """)
        self.assertEqual(self.js(TAB_STATE_JS)["loading"], 1)
        self.assertFalse(self.js(SNAPSHOT_JS)["pendingEmpty"])
        # 8) P1-1 & P1-2: substring error in #not_complete, hidden .order-empty + real order, and #chupiao_error.
        self.js("""document.body.innerHTML = '<div class="order-item" id="not_complete"><div class="order-empty"><p>查询失败，不能确定是否没有未完成的订单</p></div></div>';""")
        self.assertFalse(self.js(SNAPSHOT_JS)["pendingEmpty"])
        self.js("""document.body.innerHTML = '<div class="order-item" id="not_complete"><div class="order-empty" hidden></div><div class="order-item-hd">订单号：E123456</div><div>天津西 大兴机场 G8846 2026-11-24</div><div class="ticket-status-name">待支付</div></div>';""")
        snap_hidden = self.js(SNAPSHOT_JS)
        self.assertEqual([o["order_id"] for o in snap_hidden["orders"]], ["E123456"])
        self.assertFalse(snap_hidden["pendingEmpty"])
        self.js("""document.body.innerHTML = '<div id="chupiao_error"><div class="panel-error"><div class="error-tit">哎呀，出票失败了！</div></div></div>';""")
        self.assertTrue(self.js(TAB_STATE_JS)["failure"])
        # 9) P0-3 & P2-2: #J-Trip pagination detection and seat-adjustment notice banner filtering.
        self.js("""
          document.body.innerHTML = `
            <div id="not_travel">
              <div class="order-item"><i class="icon icon-plaint-fill"></i><div><a>因列车运行组织调整，您的车次座位进行了如下调整。不便之处，请您谅解！</a></div></div>
              ${arguments[0]}
            </div>
            <div id="J-Trip" class="pagination"><div class="page-all">共<strong>2</strong>页</div><ul class="page-num"><li class="active"><a>1</a></li><li><a data-page="2">2</a></li><li><a class="next">下一页</a></li></ul></div>`;
        """, self.live_untraveled_card())
        self.assertTrue(self.js(TAB_STATE_JS)["morePages"])
        self.assertEqual([o["order_id"] for o in self.js(SNAPSHOT_JS)["orders"]], ["EDEMOORDER1"])
        # 10) Invalid 0/NaN pager, outside-container card, empty placeholder with footer button, and unrelated page alert.
        for bad_pages in ("NaN", "0"):
            self.js("document.querySelector('#J-Trip .page-all strong').textContent = arguments[0];"
                    "document.querySelector('#J-Trip a.next').classList.add('disabled');"
                    "document.querySelectorAll('#J-Trip a[data-page]').forEach(e => e.remove());", bad_pages)
            self.assertTrue(self.js(TAB_STATE_JS)["morePages"], bad_pages)
        self.js("document.getElementById('J-Trip').style.display = 'none';"
                "document.body.insertAdjacentHTML('beforeend', arguments[0]);", self.live_untraveled_card())
        self.assertFalse(self.js(TAB_STATE_JS)["untraveledScoped"])
        self.js("""
          document.body.innerHTML = `
            <div class="order-item" id="not_complete">
              <div class="order-empty"><p>您没有未完成的订单哦～</p></div>
              <div class="order-item-ft"><button data-sequence="EDEMO2" aria-label="去支付"></button></div>
            </div>`;
        """)
        self.assertFalse(self.js(SNAPSHOT_JS)["pendingEmpty"])
        self.assertEqual(len(self.js(SNAPSHOT_JS)["orders"]), 1)
        self.js("""
          document.body.innerHTML = `
            <div class="panel-tab"><div class="tab-bd"><div class="tab-item" style="display:block">
              <div id="not_travel">${arguments[0]}</div>
            </div></div></div>
            <span role="alert">日期已更新</span>`;
        """, self.live_untraveled_card())
        self.assertFalse(self.js(TAB_STATE_JS)["failure"])
        self.js("document.body.insertAdjacentHTML('beforeend', '<span role=\"alert\">查询失败</span>');")
        self.assertTrue(self.js(TAB_STATE_JS)["failure"])

    def test_cdp_transport_observer_and_lifecycle_on_loopback(self):
        import hashlib
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlsplit
        from selenium.common.exceptions import WebDriverException
        from railwatch_trip_check import ORDER_TRANSPORT_OBSERVER_JS, ORDER_URL, read_existing_orders

        state_cfg = {"mode": "ok"}

        class LoopbackHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload, content_type="application/json", status=200):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionError):
                    pass

            def do_GET(self):
                name = urlsplit(self.path).path.rsplit("/", 1)[-1]
                if name == "probe.html":
                    return self.reply(b"<!doctype html><body>probe</body>", "text/html")
                if name == "train_order.html":
                    html = """<!doctype html><meta charset="utf-8"><body>
                    <div class="panel-tab">
                      <div class="tab-hd"><ul class="tab-hd-list" id="order_tab">
                        <li class="active"><a href="javascript:;">未完成订单</a></li>
                        <li data-type="0"><a href="javascript:;">未出行订单</a></li>
                      </ul></div>
                      <div class="tab-bd">
                        <div class="tab-item" id="p0" style="display:block"><div class="order-item" id="not_complete"></div></div>
                        <div class="tab-item" id="p1" style="display:none"><input id="noTripName" value=""><div id="not_travel"></div><div id="J-Trip" style="display:none"><div class="page-all">共<strong>1</strong>页</div></div></div>
                      </div>
                    </div>
                    <script>
                    const fmt = d => { const t = new Date(); t.setDate(t.getDate() + d); return `${t.getFullYear()}-${String(t.getMonth()+1).padStart(2,'0')}-${String(t.getDate()).padStart(2,'0')}`; };
                    fetch('/otn/queryOrder/queryMyOrderNoComplete', {method:'POST', body:'_json_att='}).then(r=>r.json()).then(()=>{
                      document.getElementById('not_complete').innerHTML = '<div class="order-empty"><p>您没有未完成的订单哦～</p></div>';
                    }).catch(()=>{
                      document.getElementById('not_complete').innerHTML = '<div class="order-empty"><p>您没有未完成的订单哦～</p></div>';
                    });
                    document.querySelector('#order_tab li[data-type="0"] a').addEventListener('click', () => {
                      const items = document.querySelectorAll('#order_tab li');
                      items[0].classList.remove('active'); items[1].classList.add('active');
                      document.getElementById('p0').style.display='none'; document.getElementById('p1').style.display='block';
                      const q = new URLSearchParams({come_from_flag:'my_order', pageIndex:'0', pageSize:'8', query_where:'G',
                        queryStartDate:fmt(-29), queryEndDate:fmt(0), queryType:'1', sequeue_train_name:''});
                      const sendQuery = seq => fetch('/otn/queryOrder/queryMyOrder?seq=' + seq, {method:'POST', body:q.toString()})
                        .then(r=>r.json()).then(res => {
                          const list = res?.data?.OrderDTODataList || [];
                          if (!list.length) {
                            document.getElementById('not_travel').innerHTML = '<div class="order-empty"><p>您没有对应的订单内容哦～</p></div>';
                          } else {
                            document.getElementById('not_travel').innerHTML = list.map(o =>
                              `<div class="order-item"><div class="order-item-hd">订单号：${o.sequence_no}</div>` +
                              `<div class="order-item-bd">天津西 大兴机场 G8846 2026-11-24 13:24 开 ` +
                              `<span class="name-yichu" title="${o.tickets[0].passengerDTO.passenger_name}">${o.tickets[0].passengerDTO.passenger_name}</span> ` +
                              `<div class="ticket-status-name">已支付</div></div></div>`).join('');
                            const tot = res.data.order_total_number;
                            document.querySelector('#J-Trip strong').textContent = String(Math.ceil(tot / 8));
                            document.getElementById('J-Trip').style.display = 'block';
                          }
                        });
                      sendQuery(1);
                      if (location.hash === '#race') setTimeout(() => sendQuery(2), 5);
                    });
                    </script></body>"""
                    return self.reply(html.encode("utf-8"), "text/html")
                return self.reply(b"", "text/plain", 204)

            def do_POST(self):
                parsed = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
                qs = parse_qs(parsed.query)
                if parsed.path.endswith("/queryMyOrderNoComplete"):
                    if state_cfg["mode"] == "proxy_no_cdp":
                        return self.reply({"status": False}, status=500)
                    return self.reply({"status": True, "data": None})
                if "probe=" in parsed.query:
                    case = qs["probe"][0]
                    if "delay" in case:
                        time.sleep(0.12)
                    if "500" in case:
                        return self.reply({"status": False}, status=500)
                    if case == "paid":
                        return self.reply({"status": True, "messages": [], "validateMessages": {},
                                           "data": {"order_total_number": "1",
                                                    "OrderDTODataList": [{"sequence_no": "EDEMO77", "secret": "NEVER_PERSIST"}]}})
                    if case == "msg_str":
                        return self.reply({"status": True, "messages": "查询失败", "data": {"order_total_number": 0, "OrderDTODataList": []}})
                    if case == "vm_arr":
                        return self.reply({"status": True, "validateMessages": ["系统繁忙"], "data": {"order_total_number": 0, "OrderDTODataList": []}})
                    if case == "httpstatus":
                        return self.reply({"status": True, "httpstatus": 500, "data": {"order_total_number": 0, "OrderDTODataList": []}})
                    if case == "arr_total":
                        return self.reply({"status": True, "data": {"order_total_number": [0], "OrderDTODataList": []}})
                    if case == "dup_id":
                        row = {"sequence_no": "EDEMO1", "tickets": [{"passengerDTO": {"passenger_name": "甲"}}]}
                        return self.reply({"status": True, "data": {"order_total_number": 2, "OrderDTODataList": [row, row]}})
                    if case == "empty_name":
                        row = {"sequence_no": "EDEMO1", "tickets": [{"passengerDTO": {"passenger_name": ""}}]}
                        return self.reply({"status": True, "data": {"order_total_number": 1, "OrderDTODataList": [row]}})
                    return self.reply({"status": True, "messages": [], "validateMessages": {},
                                       "data": {"order_total_number": 0, "OrderDTODataList": []}})
                mode = state_cfg["mode"]
                seq = qs.get("seq", ["1"])[0]
                row_conflict = {"sequence_no": "EDEMO9", "tickets": [{"passengerDTO": {"passenger_name": "样本乘客1"}}]}
                row_other = {"sequence_no": "EDEMO1", "tickets": [{"passengerDTO": {"passenger_name": "他人"}}]}
                if mode == "race":
                    if seq == "1":
                        time.sleep(0.12)
                        return self.reply({"status": True, "data": {"OrderDTODataList": [], "order_total_number": 0}})
                    return self.reply({"status": True, "data": {"OrderDTODataList": [row_conflict], "order_total_number": 1}})
                if mode == "no_total":
                    return self.reply({"status": True, "data": {"OrderDTODataList": [row_other]}})
                return self.reply({"status": True, "data": {"OrderDTODataList": [row_other], "order_total_number": 1}})

        server = ThreadingHTTPServer(("127.0.0.1", 0), LoopbackHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}/otn/view/"
        try:
            # 1) Direct CDP observer verification across XHR, fetch, FormData, Request, scope, messages, and races.
            script_id = self.driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument", {"source": ORDER_TRANSPORT_OBSERVER_JS}
            )["identifier"]
            try:
                probe_js = r"""
                const [kind, done] = arguments;
                const url = '/otn/queryOrder/queryMyOrder?probe=';
                const fmt = d => { const t = new Date(); t.setDate(t.getDate() + d); return `${t.getFullYear()}-${String(t.getMonth()+1).padStart(2,'0')}-${String(t.getDate()).padStart(2,'0')}`; };
                const full = new URLSearchParams({come_from_flag:'my_order', pageIndex:'0', pageSize:'8', query_where:'G',
                  queryStartDate:fmt(-29), queryEndDate:fmt(0), queryType:'1', sequeue_train_name:''}).toString();
                const sleep = ms => new Promise(r => setTimeout(r, ms));
                (async () => {
                  let pass = null;
                  if (kind === 'full_scoped') pass = await fetch(url + 'paid', {method:'POST', body:full}).then(r=>r.json()).then(j=>j.data.OrderDTODataList[0].secret === 'NEVER_PERSIST');
                  else if (kind === 'form_hist') { const f = new FormData(); f.set('query_where', 'H'); await fetch(url + 'ok', {method:'POST', body:f}); }
                  else if (kind === 'req_hist') await fetch(new Request(url + 'ok', {method:'POST', body:'query_where=H'}));
                  else if (kind === 'url_hist') await fetch(url + 'ok&query_where=H', {method:'POST', body:'pageIndex=0'});
                  else if (kind === 'bad_scope') await fetch(url + 'ok', {method:'POST', body:'query_where=X'});
                  else if (kind === 'filtered') await fetch(url + 'ok', {method:'POST', body:full + 'OTHER'});
                  else if (kind === 'narrow_date') await fetch(url + 'ok', {method:'POST', body:full.replace(fmt(-29), fmt(-2))});
                  else if (kind === 'race') await Promise.all([fetch(url + 'ok_delay', {method:'POST', body:full}), fetch(url + 'paid', {method:'POST', body:full})]);
                  else if (kind === 'throw_send') {
                    const x = new XMLHttpRequest(); x.open('POST', url + 'ok'); x.send(full);
                    try { x.send(full); } catch {}
                    await sleep(60);
                  } else await fetch(url + kind, {method:'POST', body:full});
                  await sleep(30);
                  done({bucket: {...window.__railwatchOrderTransport.untraveled}, pass,
                        leaked: /NEVER_PERSIST|EDEMO77/.test(JSON.stringify(window.__railwatchOrderTransport))});
                })();
                """
                for kind, want_requests, want_ok, want_scoped in (
                        ("full_scoped", 1, True, True),
                        ("form_hist", 0, False, False),
                        ("req_hist", 0, False, False),
                        ("url_hist", 0, False, False),
                        ("bad_scope", 1, False, False),
                        ("filtered", 1, False, False),
                        ("narrow_date", 1, False, False),
                        ("msg_str", 1, False, False),
                        ("vm_arr", 1, False, False),
                        ("httpstatus", 1, False, False),
                        ("arr_total", 1, False, False),
                        ("dup_id", 1, False, False),
                        ("empty_name", 1, False, False),
                        ("race", 2, False, False),
                        ("throw_send", 2, False, False)):
                    self.driver.get(base + "probe.html")
                    res = self.driver.execute_async_script(probe_js, kind)
                    b = res["bucket"]
                    self.assertEqual((b["requests"], b["inFlight"], b["ok"], b["scoped"], res["leaked"]),
                                     (want_requests, 0, want_ok, want_scoped, False), (kind, res))
                    if kind == "full_scoped":
                        self.assertTrue(res["pass"])
            finally:
                self.driver.execute_cdp_cmd("Page.removeScriptToEvaluateOnNewDocument", {"identifier": script_id})

            # 2) End-to-end preflight over loopback: valid clear, concurrent race, missing total, and filtered redirect.
            account = hashlib.sha256(b"probe-user").hexdigest()
            def run_preflight(mode, target_suffix="train_order.html", driver_obj=None, cancel_on_wait=False, switch_focus=False):
                state_cfg["mode"] = mode
                drv = driver_obj or self.driver
                task = MonitorTask({})
                def waiter(dt):
                    if cancel_on_wait:
                        task.cancel.set()
                    else:
                        time.sleep(dt)
                page = OrderPage(drv, task.cancel.is_set, waiter, poll_interval=0.05)
                page.expected_account = account
                starting = self.driver.current_window_handle
                def snap():
                    if switch_focus:
                        self.driver.switch_to.window(starting)
                        raise RuntimeError("switched focus")
                    from railwatch_order_page import SNAPSHOT_JS
                    s = self.driver.execute_script(SNAPSHOT_JS)
                    if isinstance(s, dict):
                        s["url"] = ORDER_URL
                    return s
                page.snapshot = snap
                timing = {}
                with patch("railwatch_trip_check.account_identity", return_value=account):
                    orders = read_existing_orders(page, url=base + target_suffix, budget=6.0, settle=0.8, timing=timing)
                return orders, timing

            orders_ok, t_ok = run_preflight("ok")
            self.assertEqual([o["order_id"] for o in orders_ok], ["EDEMO1"])
            self.assertTrue(t_ok.get("complete"))

            _, t_race = run_preflight("race", "train_order.html#race")
            self.assertFalse(t_race.get("complete"))
            self.assertEqual(t_race.get("reason"), "untraveled_unreadable")

            _, t_nototal = run_preflight("no_total")
            self.assertFalse(t_nototal.get("complete"))
            self.assertEqual(t_nototal.get("reason"), "untraveled_unreadable")

            # Redirected URL with query string fails _recovery_tab when driver lands on ?sequence_no=OTHER.
            orig_get = self.driver.get
            with patch.object(self.driver, "get", side_effect=lambda u: orig_get(u + "?sequence_no=OTHER")):
                _, t_filtered_url = run_preflight("ok")
            self.assertFalse(t_filtered_url.get("complete"))
            self.assertEqual(t_filtered_url.get("reason"), "tab_control_missing")

            # 3) Lifecycle: cancellation under guard_browser, cross-tab sentinel preservation, and proxy without CDP.
            self.driver.get(base + "probe.html")
            starting = self.driver.current_window_handle
            self.driver.set_page_load_timeout(30)
            task_cancel = MonitorTask({})
            with guard_browser(self.driver, task_cancel, lambda: None, call_lock=threading.RLock()):
                page_c = OrderPage(self.driver, task_cancel.cancel.is_set, lambda dt: task_cancel.cancel.set(), poll_interval=0.05)
                page_c.expected_account = account
                from railwatch_order_page import SNAPSHOT_JS
                page_c.snapshot = lambda: {**self.driver.execute_script(SNAPSHOT_JS), "url": ORDER_URL}
                with patch("railwatch_trip_check.account_identity", return_value=account), self.assertRaises(TaskCancelled):
                    read_existing_orders(page_c, url=base + "train_order.html", budget=6.0, settle=0.8)
            self.assertEqual(self.driver.window_handles, [starting])
            self.assertEqual(self.driver.current_window_handle, starting)
            self.assertEqual(self.driver.timeouts.page_load, 30)

            sentinel_id = self.driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument", {"source": "window.__rwOrigSentinel = true;"}
            )["identifier"]
            try:
                with self.assertRaises(RuntimeError):
                    run_preflight("ok", switch_focus=True)
                self.assertEqual(self.driver.window_handles, [starting])
                self.assertEqual(self.driver.current_window_handle, starting)
                self.driver.get(base + "probe.html")
                self.assertTrue(self.driver.execute_script("return window.__rwOrigSentinel === true"))
            finally:
                self.driver.execute_cdp_cmd("Page.removeScriptToEvaluateOnNewDocument", {"identifier": sentinel_id})

            class DriverProxy:
                def __init__(self, inner):
                    self._inner = inner
                def __getattr__(self, name):
                    if name == "execute_cdp_cmd":
                        raise WebDriverException("cdp unavailable")
                    return getattr(self._inner, name)

            orders_proxy, t_proxy = run_preflight("proxy_no_cdp", driver_obj=DriverProxy(self.driver))
            self.assertIsNone(orders_proxy)
            self.assertFalse(t_proxy.get("complete"))
            self.assertEqual(t_proxy.get("reason"), "transport_unavailable")
            self.assertEqual(self.driver.window_handles, [starting])
        finally:
            server.shutdown()
            server.server_close()

    def test_classic_login_header_and_hot_account_request_count(self):
        import hashlib
        from railwatch_trip_check import ACCOUNT_CONF_JS
        native = self.driver.execute_async_script
        # Exercise the actual script on the classic page with a same-origin
        # transport double. Keep a single timeline of requests, markers and clicks.
        def execute(script, *args):
            if script != ACCOUNT_CONF_JS:
                return native(script, *args)
            return native("""
              const [script,args,done]=arguments;
              const loc={origin:'https://kyfw.12306.cn', protocol:'https:',href:window.testURL};
              const fetch=async(url,opts)=>{
                events.push(opts.method+' '+url);
                return {ok:true,json:async()=>({data:{is_login:'Y',user_name:'test-id',name:'测试'}})};
              };
              new Function('location','fetch','return function(){'+script+'}')(loc,fetch)(...args,done);
            """, script, list(args))

        for prefix, after_submit in [("", ""), ("您好，", ""), ("您好, ", "您好，请登录"),
                                     ("您好 ", "已换号"), ("您好，", "登录"), ("您好，", "请登录")]:
            with self.subTest(prefix=prefix, after_submit=after_submit), tempfile.TemporaryDirectory() as folder:
                self.setUp()
                self.js("""
                  window.testURL='https://kyfw.12306.cn/otn/leftTicket/init';
                  window.events=[];
                  document.body.insertAdjacentHTML('beforeend','<a id="login_user"></a>');
                  el('login_user').innerText=arguments[0]+'测试';
                  document.addEventListener('click',event=>{
                    const id=event.target.id;
                    if(id==='book'){
                      events.push(id);window.testURL='https://kyfw.12306.cn/otn/confirmPassenger/initDc';
                    }
                    if(id==='submitOrder_id'){
                      events.push(id);
                      if(arguments[1]) el('login_user').innerText=arguments[1];
                    }
                    if(id==='qr_submit_id')events.push(id);
                  },true);
                """, prefix, after_submit)
                monitor, task, hit = self.monitored_order(folder, False)
                task.config["auto_submit"] = task.confirmed = True
                task.checked_account = hashlib.sha256(b"test-id").hexdigest()
                bridge = RailWatchBridge(folder, event_callback=Mock())
                self.addCleanup(bridge.notification_service.close)
                bridge.driver, bridge._task = self.driver, task
                bridge._handle_human_action = Mock(side_effect=lambda _: task.cancel.set())
                monitor.execution_allowed = lambda kind: bridge._authorization_current(task, self.driver, kind)
                monitor.verify_account = lambda kind: bridge._execution_allowed(task, self.driver, kind)
                mark = monitor.order_page.mark
                def track(stage, detail=None):
                    if stage in ("regular_submit", "regular_confirm_attempt"):
                        self.js("events.push(arguments[0])", stage)
                    return mark(stage, detail)
                monitor.order_page.mark = track
                with patch.object(self.driver, "execute_async_script", side_effect=execute):
                    monitor._execute_order(hit)
                post = "POST /otn/login/conf"
                timeline = self.js("return events")
                if not after_submit:
                    self.assertEqual(timeline.count(post), 2, timeline)
                self.assertEqual(timeline[:5], [post, "book", post, "regular_submit", "submitOrder_id"])
                if after_submit:
                    self.assertTrue(task.cancel.is_set())
                    self.assertNotIn("regular_confirm_attempt", timeline)
                    self.assertNotIn("qr_submit_id", timeline)
                else:
                    self.assertEqual(timeline[5:], ["regular_confirm_attempt", "qr_submit_id"])

    def test_delivered_confirmation_survives_button_replacement_and_never_replays(self):
        self.driver.find_element("id", "book").click()
        self.driver.find_element("id", "submitOrder_id").click()
        self.js("""el('qr_submit_id').onclick=()=>{
          fixture.confirmClicks++;
          const old=el('qr_submit_id'); old.replaceWith(old.cloneNode(true));
          setTimeout(()=>record(),400);
        };""")
        outcome = self.page._click_regular_confirmation(self.driver.find_element("id", "qr_submit_id"), self.intent)
        self.assertIs(outcome, ConfirmationOutcome.DISPATCHED)
        self.page.reconcile = Mock()
        result = self.page._post_submit(self.intent, False)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return fixture.confirmClicks"), 1)
        self.page.reconcile.assert_not_called()

    def test_delayed_empty_order_view_never_authorizes_resubmission(self):
        self.js("""document.body.innerHTML='<div id="J-order-payment">您没有待支付订单</div>';
          setTimeout(()=>document.querySelector('#J-order-payment').innerHTML=
            '<div class="order-item"><div class="order-item-hd">订单号：E123456 <span class="order-status">待支付</span></div><p>G101 2026-09-10 北京 上海 二等座</p><div class="passenger-name"><strong title="张三">张三</strong></div><a>去支付</a></div>',1200);""")
        for _ in range(2):
            self.assertFalse(self.page.result(self.intent, submitted=True, allow_empty=True).no_order)
            self.page.wait(0.35)
        self.assertEqual(self.page.wait_result(self.intent, timeout=3).status, "pending_payment")
        self.js("document.querySelector('.order-item').className='changed-row'")
        self.assertEqual(self.page.result(self.intent, submitted=True, allow_empty=True).status, "unknown")
        self.js("document.querySelector('#J-order-payment').prepend(document.createTextNode('您没有待支付订单'))")
        self.assertFalse(self.page.result(self.intent, submitted=True, allow_empty=True).no_order)

    def test_same_standard_prompts_cannot_be_accepted_during_recovery(self):
        self.js("el('submitOrder_id').onclick()")
        self.assertTrue(self.page.snapshot()["confirmation"])
        assert_passive_recovery(self, self.intent)
        self.setUp()
        self.install_alternate_confirmation()
        self.js("el('alternate-confirmation').style.display='block'")
        self.assertTrue(self.page.snapshot()["dialogs"])
        assert_passive_recovery(self, self.intent)

    def test_initdc_nested_online_seats_whitelist(self):
        self.js("""
        el('book').click(); el('submitOrder_id').click();
        const root=el('checkticketinfo_id');
        el('dialog').className='dhtmlx_window_active';
        root.id='content_checkticketinfo_id';
        root.querySelector('.up-box-hd').innerHTML=
          '<h3>已查到车票，请核对以下信息</h3><a id="close_checkticketdialog_id">关闭</a>';
        el('qr_submit_id').innerText='确定';
        el('seat_select').nextElementSibling.id='sy_ticket_num_id';
        el('sy_ticket_num_id').innerText='本次余票充足。';
        el('seat_select').innerHTML='<div id="id-seat-sel">选座喽<span>已选座 <b>0</b>/1</span>'+
          '<div id="erdeng1">窗<a>A</a><a>B</a><a>C</a>过道<a>D</a><a>F</a>窗</div></div>'+
          '<p>*如果本次列车剩余席位无法满足您的选座需求，系统将自动为您分配席位。</p>';
        window.initialDialog=el('dialog').innerHTML;
        """)
        for change, ok in [
            ("", True),
            ("closeBtn.removeAttribute('id');closeBtn.className='up-close';closeBtn.innerText=''", True),
            ("root.querySelector('h3').innerText='确认车票信息';el('id-seat-sel').firstChild.data='选座服务'", True),
            ("el('sy_ticket_num_id').innerText='尊敬的旅客，本次列车您选择的席别尚有余票，系统将随机为您申请席位。'", True),
            ("root.id='';el('dialog').id='checkticketinfo_id'", True),
            ("el('erdeng1').id='yideng1'", False),
            ("el('erdeng1').querySelector('a').innerText='E'", False),
            ("el('id-seat-sel').querySelector('b').innerText='2'", False),
            ("el('seat_select').insertAdjacentHTML('beforeend','<input type=checkbox>')", False),
            ("el('seat_select').insertAdjacentHTML('beforeend','<input>')", False),
            ("el('sy_ticket_num_id').append('静音车厢')", False),
            ("el('erdeng1').querySelector('a').setAttribute('role','checkbox')", False),
            ("el('seat_select').append('选座服务条款变更')", False),
            ("el('seat_select').lastChild.append('儿童票须知')", False),
            ("closeBtn.innerText='登录'", False),
            ("el('qr_submit_id').innerText='同意'", False),
            ("el('dialog').append('行程风险提示')", False),
            ("root.append('未知风险')", False),
            ("root.insertAdjacentHTML('afterend','<div class=up-box>其他提示</div>')", False),
        ]:
            with self.subTest(change=change):
                self.js("""
                  const outer=document.querySelector('.dhtmlx_window_active');
                  outer.id='dialog';outer.innerHTML=window.initialDialog;
                  const root=el('content_checkticketinfo_id'),closeBtn=el('close_checkticketdialog_id');
                """ + change)
                self.assertEqual(self.page._regular_prompt_matches(self.page.confirmation_button(), self.intent), ok)
        self.assertEqual(self.js("return fixture.confirmClicks"), 0)

    def test_initdc_nested_online_seats_confirms_once(self):
        self.js("""
          const submit=el('submitOrder_id').onclick;
          el('submitOrder_id').onclick=()=>{
            submit();
            el('dialog').className='dhtmlx_window_active';
            el('checkticketinfo_id').id='content_checkticketinfo_id';
            el('seat_select').nextElementSibling.innerText=
              '*如果本次列车剩余席位无法满足您的选座需求，系统将自动为您分配席位。';
            el('seat_select').innerHTML='<div id="erdeng1">选座服务 已选座 0/1 窗<a>A</a>过道<a>F</a>窗</div>';
          };
        """)
        self.assertEqual(self.start_order("regular").status, "pending_payment")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])

    def test_regular_confirmation_is_a_single_exact_prompt_or_hands_off(self):
        for change in ("root.querySelector('.up-box-hd').innerText+='！'",
                       "root.querySelectorAll('td')[1].innerText='一等座'",
                       "root.querySelectorAll('td')[2].innerText='学生票'",
                       "root.querySelectorAll('td')[3].innerText='李四'",
                       "root.append('另有行程冲突')",
                       "root.insertAdjacentHTML('beforeend','<input type=checkbox>')",
                       "root.querySelectorAll('td')[5].innerText='123456789012345678'",
                       "root.querySelector('#ticketInfo_id').append(' G999')",
                       "root.insertAdjacentHTML('afterend','<div class=modal>附加提示</div>')"):
            with self.subTest(change=change):
                self.setUp()
                self.js("const submit=el('submitOrder_id').onclick; el('submitOrder_id').onclick=()=>{"
                        "submit(); const root=el('checkticketinfo_id');" + change + "};")
                self.assertEqual(self.start_order("regular").status, "verification")
                self.page.result(self.intent, submitted=True)
                self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 0])

    def test_regular_order_verified_once_then_payment_observed(self):
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])
        self.js("fixture.record('已支付')")
        self.assertEqual(self.page.result(self.intent, known_id="E123456").status, "fulfilled")

    def start_order(self, kind, intent=None):
        button = self.driver.find_element("id", "book" if kind == "regular" else "candidate")
        return getattr(self.page, kind)(button, replace(intent or self.intent, kind=kind))

    def monitored_order(self, directory, alternate):
        # The monitor persists the uncertain result before propagating cancellation.
        config = dict(date=self.intent.date, from_station_cn=self.intent.from_station,
                      to_station_cn=self.intent.to_station, passengers=",".join(self.intent.passengers),
                      alternate_deadline=self.intent.deadline)
        task = MonitorTask(config)
        journal = OrderJournal(Path(directory) / "orders.sqlite3")
        monitor = TicketMonitor(self.driver, config, stop_check=task.cancel.is_set,
                                order_journal=journal, run_id=task.run_id)
        monitor.execution_allowed = lambda kind: True
        monitor.order_page.allow_fixture = True
        book = self.driver.find_element("id", "candidate" if alternate else "book")
        monitor.alternate_flow.find_alternate_button = lambda row, seat: book
        hit = (self.intent.train_code, self.intent.seat, "", None, book, "alternate" if alternate else "book")
        return monitor, task, hit

    def submit_clicks(self):
        return self.js("return fixture.regularClicks + fixture.alternateClicks")

    def test_late_passenger_list_is_awaited_and_recorded(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind):
                self.setUp()
                marks = []
                self.page.mark = lambda stage, detail=None: marks.append((stage, detail))
                self.js("fixture.peopleDelay=800")
                result = self.start_order(kind)
                self.assertEqual(result.status, "pending_payment")
                self.assertEqual(self.submit_clicks(), 1)
                steps = {step["id"]: step["duration_ms"] for stage, detail in marks
                         if stage == "order_timing" for step in detail["steps"]}
                self.assertGreaterEqual(steps["people_wait"], 700)

    def test_verification_during_passenger_wait_never_selects_or_submits(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind):
                self.setUp()
                self.js("""fixture.peopleDelay=800;
                  const button=el(arguments[0]), open=button.onclick;
                  button.onclick=event=>{open(event);setTimeout(()=>{
                    el('dialog').innerText='请完成人脸核验';show('dialog');
                  },200);};""", "book" if kind == "regular" else "candidate")
                with patch.object(self.page, "prepare_people", wraps=self.page.prepare_people) as prepare:
                    result = self.start_order(kind)
                self.assertEqual(result.status, "verification")
                self.assertIn("核验", result.reason)
                prepare.assert_not_called()
                self.assertEqual(self.submit_clicks(), 0)
                self.assertEqual(self.js("return fixture.confirmClicks"), 0)

    def test_verification_after_passenger_selection_stops_before_submit(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind):
                self.setUp()
                prepare = self.page.prepare_people
                def select_then_interrupt(target):
                    selected = prepare(target)
                    self.js("el('dialog').innerText='请完成人脸核验';show('dialog')")
                    return selected
                self.page.prepare_people = select_then_interrupt
                result = self.start_order(kind)
                self.assertEqual(result.status, "verification")
                self.assertIn("核验", result.reason)
                self.assertEqual(self.submit_clicks(), 0)

    def test_late_passenger_list_without_waiting_is_handed_off_as_in_v070(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind), patch.dict("railwatch_order_page.ORDER_POLICIES",
                                                     {"people_ready_timeout_seconds": 0}):
                self.setUp()
                self.js("fixture.peopleDelay=800")
                result = self.start_order(kind)
                self.assertEqual(result.status, "verification")
                self.assertIn("未找到完整姓名", result.reason)
                self.assertEqual(self.submit_clicks(), 0)

    def test_batched_passenger_list_waits_for_every_target_name(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind):
                self.setUp()
                self.js("fixture.peopleStaged=true")
                self.assertEqual(self.start_order(kind).status, "pending_payment")
                self.assertEqual(self.submit_clicks(), 1)

    def test_absent_target_name_hands_off_once_the_list_is_stable(self):
        started = time.monotonic()
        result = self.start_order("regular", replace(self.intent, passengers=("王五",)))
        self.assertEqual(result.status, "verification")
        self.assertIn("未找到完整姓名", result.reason)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.submit_clicks(), 0)

    def test_passenger_list_that_never_renders_times_out_before_any_submit(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind), patch.dict("railwatch_order_page.ORDER_POLICIES",
                                                     {"people_ready_timeout_seconds": 1}):
                self.setUp()
                self.js("fixture.peopleDelay=60000")
                started = time.monotonic()
                result = self.start_order(kind)
                self.assertEqual(result.status, "verification")
                self.assertIn("尚未提交订单：官方乘客列表未加载完成", result.reason)
                self.assertGreaterEqual(time.monotonic() - started, 1)
                self.assertEqual(self.submit_clicks(), 0)

    def test_verified_regular_seat_options_are_read_back_before_submit(self):
        for seat in ("一等座", "硬座", "软座", "硬卧", "软卧"):
            with self.subTest(seat=seat):
                self.setUp()
                self.js("""const previous=people, seat=arguments[0];
                  people=(...args)=>{previous(...args);
                    document.querySelectorAll('select[id^="seatType_"]').forEach(select=>{
                      if (![...select.options].some(option=>option.text===seat))
                        select.add(new Option(seat,seat));
                    });
                  };""", seat)
                result = self.page.regular(self.driver.find_element("id", "book"), replace(self.intent, seat=seat))
                self.assertEqual(result.status, "pending_payment")
                self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])

    def test_official_processing_dialog_waits_for_matching_order(self):
        self.page.RESULT_UNKNOWN_TIMEOUT = 0.2
        self.page.RESULT_POLL_INTERVAL = 0.05
        self.js("""
          const submit=el('submitOrder_id').onclick;
          el('submitOrder_id').onclick=()=>{
            submit();
            el('qr_submit_id').onclick=()=>{
              fixture.confirmClicks++;
              el('dialog').innerHTML='<div id="transforNotice_id" class="up-box"><i id="iamge_status_id" class="icon i-work"></i><div id="orderResultInfo_id"><div class="tit">正在处理，请稍候。</div><p>查看订单处理情况，请点击未完成订单</p></div></div>';
              setTimeout(()=>record(),600);
            };
          };
        """)
        self.page.reconcile = Mock()
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])
        self.page.reconcile.assert_not_called()

    def test_immediate_payment_table_requires_order_identity_and_stays_on_page(self):
        self.js("""
          const submit=el('submitOrder_id').onclick;
          el('submitOrder_id').onclick=()=>{
            submit();
            el('qr_submit_id').onclick=()=>{
              fixture.confirmClicks++;
              el('dialog').classList.add('hidden');
              el('regular').classList.add('hidden');
              el('records').innerHTML='<p>订单号：E123456</p><div id="show_title_ticket">2026-09-10（周四）G101次北京站（09:29开）—上海站（19:00到）</div><table><thead><tr><th>姓名</th><th>席别</th></tr></thead><tbody id="show_ticket_message"><tr><td>张三</td><td>二等座</td></tr></tbody></table><a id="payButton">网上支付（3分05秒）</a>';
            };
          };
        """)
        self.page.reconcile = Mock()
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual((result.status,result.order_id), ("pending_payment","E123456"))
        self.assertAlmostEqual(result.review["payment_deadline_at"] - result.review["payment_countdown_observed_at"], 185)
        self.page.reconcile.assert_not_called()
        for change in (replace(self.intent, seat="一等座"), replace(self.intent, passengers=("李四",)), replace(self.intent, date="2026-09-11"), replace(self.intent, train_code="G102")):
            self.assertEqual(self.page.result(change).status, "unknown")
        self.js("el('records').insertAdjacentHTML('beforeend','<p>订单号：E999999</p>')")
        self.assertEqual(self.page.result(self.intent).status, "unknown")

    def test_alternate_queue_and_payment_navigation_wait_without_resubmitting(self):
        self.page.RESULT_UNKNOWN_TIMEOUT = 0.4
        self.page.RESULT_POLL_INTERVAL = 0.05
        self.js("""
          el('toPayBtn').onclick=e=>{
            e.preventDefault();
            fixture.alternateClicks++;
            el('dialog').innerHTML='<div class="order-queue">订单处理中，请稍候</div>';
            show('dialog');
            setTimeout(()=>el('dialog').classList.add('hidden'),1000);
            setTimeout(()=>record(),1200);
          };
        """)
        self.page.reconcile = Mock()
        result = self.page.alternate(self.driver.find_element("id", "candidate"),
                                     replace(self.intent, kind="alternate"))
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertEqual(self.js("return fixture.alternateClicks"), 1)
        self.assertIn("orders.html", self.driver.current_url)
        self.page.reconcile.assert_not_called()

    def test_official_queue_and_hidden_dialogs_are_not_unknown_prompts(self):
        for title in ("订单已经提交，系统正在处理中，请稍等。", "订单已经提交，预计等待时间超过30分钟，请耐心等待。", "订单已经提交，最新预估等待时间10秒，请耐心等待。"):
            self.js("""el('dialog').innerHTML='<i id="iamge_status_id" class="icon i-queue"></i><div id="orderResultInfo_id"><div class="tit"></div></div>';show('dialog');document.querySelector('.tit').textContent=arguments[0];""", title)
            result = self.page.result(self.intent, submitted=True)
            self.assertEqual(result.status, "unknown")
            self.assertIn("仍在处理", result.reason)
        self.js("el('dialog').style.visibility='hidden'")
        snap = self.page.snapshot()
        self.assertEqual(snap['dialogs'], [])
        self.assertFalse(snap['processing'])

    def test_order_page_queue_failure_is_not_an_active_queue(self):
        self.js("""document.body.innerHTML='<div class="order-queue" id="paiduierror"><div class="queue-state"><div class="queue-info"><h2>排队失败</h2></div></div></div>';""")
        self.assertFalse(self.page.snapshot()['processing'])
        self.assertTrue(self.page.snapshot()['queueFailed'])
        with patch.object(self.driver, 'get') as navigation:
            result = self.page.reconcile(self.intent, navigate=True)
            self.assertEqual(result.status, 'verification')
            self.assertFalse(result.no_order)
            navigation.assert_not_called()

    # Shape recorded read-only on 2026-11-10 (tmp/sale-acceptance-20261110/m0-order-structure.before-payment.json);
    # the wording is reconstructed, only "没有未完成" is known to be part of the official statement.
    EMPTY_UNFINISHED = ('<div class="order-item" id="not_complete"><div class="order-empty"><div class="empty-pic"><img></div>'
                        '<div class="empty-txt"><p>您没有未完成的订单哦～</p><p>您可以通过<a class="txt-primary underline">车票预订</a>'
                        '功能，来制定出行计划。</p></div></div></div>')

    def test_official_empty_placeholder_is_not_an_order_record(self):
        self.js("document.body.innerHTML=arguments[0]", self.EMPTY_UNFINISHED)
        snap = self.page.snapshot()
        self.assertEqual(snap['orders'], [])
        self.assertTrue(snap['pendingEmpty'])
        self.assertEqual(self.page.result(self.intent, submitted=True).status, 'unknown')
        # A real card beside the placeholder is still read.
        self.js("document.body.insertAdjacentHTML('beforeend', arguments[0])", self.live_untraveled_card())
        snap = self.page.snapshot()
        self.assertEqual([record['order_id'] for record in snap['orders']], ['EDEMOORDER1'])
        self.assertFalse(snap['pendingEmpty'])

    def live_untraveled_card(self):
        html = (Path(__file__).parent / 'fixtures/order-untraveled-live-20261110.html').read_text(encoding='utf-8')
        return html.split('</title>', 1)[1]

    def test_trip_check_reads_the_live_card_across_tabs_and_leaves_the_browser_as_it_was(self):
        from railwatch_trip_check import read_existing_orders, trip_conflicts
        recovery = (Path(__file__).parent / 'fixtures/order-recovery.html').resolve().as_uri()
        original, handles = self.driver.current_window_handle, self.driver.window_handles
        before = self.driver.current_url
        navigate = self.driver.get
        def load(url):
            navigate(url)
            self.js("""const panels=document.querySelectorAll('.tab-item');
              panels[0].innerHTML=arguments[0]; panels[1].innerHTML=arguments[1];
              window.orderActions=0;
              document.addEventListener('click',e=>{ if(!e.target.closest('.tab-hd-list')) window.orderActions++; },true);""",
                    self.EMPTY_UNFINISHED, self.live_untraveled_card())
        clicks = []
        real_close = self.driver.close
        def close():
            # Read what was clicked on the temporary tab just before it goes away.
            clicks.append(self.js('return [tabClicks, window.orderActions]'))
            real_close()
        with patch.object(self.driver, 'get', side_effect=load) as navigation, \
                patch.object(self.driver, 'close', side_effect=close):
            orders = read_existing_orders(self.page, url=recovery, settle=.5)
        navigation.assert_called_once_with(recovery)
        self.assertEqual(clicks, [[['未出行订单'], 0]])
        self.assertEqual((self.driver.current_window_handle, self.driver.window_handles, self.driver.current_url),
                         (original, handles, before))
        self.assertEqual([(o['order_id'], o['kind'], o['passengers'], o['train_codes']) for o in orders],
                         [('EDEMOORDER1', 'regular', ['样本乘客1'], ['G8846'])])
        self.assertIn('已支付', orders[0]['state'])
        config = {'passengers': '样本乘客1', 'train_code': 'G8846', 'from_station_cn': '天津西', 'to_station_cn': '大兴机场'}
        self.assertEqual(trip_conflicts(orders, config, ['2026-11-24']),
                         [{'train': 'G8846', 'date': '2026-11-24', 'from_station': '天津西', 'to_station': '大兴机场'}])
        self.assertEqual(trip_conflicts(orders, {**config, 'train_code': 'G8848'}, ['2026-11-24'])[0]['to_station'], '大兴机场')
        for changes in ({'passengers': '别人'}, {'train_code': 'G8848', 'from_station_cn': '天津'},
                        {'train_code': 'G8848', 'from_station_cn': '大兴机场', 'to_station_cn': '天津西'}):
            self.assertEqual(trip_conflicts(orders, {**config, **changes}, ['2026-11-24']), [])
        self.assertEqual(trip_conflicts(orders, config, ['2026-11-25']), [])

    def test_trip_check_reads_the_paid_ticket_behind_a_leftover_failure_panel_without_waiting_on_it(self):
        # The first live check (2026-11-10) spent its budget on the unfinished tab, which kept
        # this panel from an earlier refused purchase. Its DOM was not sampled; only the text is real.
        import json
        import time
        from railwatch_trip_check import read_existing_orders
        sample = json.loads((Path(__file__).parent / 'fixtures/order-conflict-live-20261110.json').read_text(encoding='utf-8'))
        recovery = (Path(__file__).parent / 'fixtures/order-recovery.html').resolve().as_uri()
        navigate = self.driver.get
        def load(url):
            navigate(url)
            self.js("""const panels=document.querySelectorAll('.tab-item');
              panels[0].innerText=arguments[0]; panels[1].innerHTML=arguments[1];""",
                    sample['subsequent_order_page_failure']['text'], self.live_untraveled_card())
        timing = {}
        started = time.monotonic()
        with patch.object(self.driver, 'get', side_effect=load):
            orders = read_existing_orders(self.page, url=recovery, settle=3.0, timing=timing)
        self.assertEqual([order['order_id'] for order in orders], ['EDEMOORDER1'])
        # Far less than the three seconds a tab without any statement is given.
        self.assertLess(time.monotonic() - started - timing['navigation_ms'] / 1000, 1.5)
        self.assertEqual(set(timing), {'navigation_ms', 'tabs_ms', 'untraveled_ms', 'reason'})
        self.assertEqual(timing['reason'], 'unfinished_unreadable')

    def test_trip_check_cannot_conclude_from_a_page_that_is_not_the_order_tabs(self):
        from railwatch_trip_check import read_existing_orders
        original, handles = self.driver.current_window_handle, self.driver.window_handles
        orders = read_existing_orders(self.page, url=(Path(__file__).parent / 'fixtures/orders.html').resolve().as_uri(), settle=.3)
        self.assertIsNone(orders)
        self.assertEqual((self.driver.current_window_handle, self.driver.window_handles), (original, handles))

    def test_live_trip_conflict_notice_is_named_and_keeps_the_order_lock(self):
        import json
        sample = json.loads((Path(__file__).parent / 'fixtures/order-conflict-live-20261110.json').read_text(encoding='utf-8'))
        outer, inner = sample['observations'][0]['dialogs']
        # The same notice is visible as the window and as its inner box, as observed live.
        self.js("""const outer=document.createElement('div'); outer.className=arguments[0];
          const inner=document.createElement('div'); inner.id=arguments[1]; inner.className=arguments[2];
          inner.innerText=arguments[3]; outer.append(inner); document.body.append(outer);""",
                outer['classes'], inner['id'], inner['classes'], inner['text'])
        snap = self.page.snapshot()
        self.assertEqual(len(snap['dialogs']), 2)
        with patch.object(self.driver, 'get') as navigation:
            result = self.page._post_submit(self.intent, True)
            navigation.assert_not_called()
        self.assertEqual(result.status, 'verification')
        self.assertIn('行程冲突', result.reason)
        self.assertTrue(result.evidence['trip_conflict'])
        self.assertFalse(result.no_order)

    def test_official_anchor_waits_for_delayed_handler_binding_before_click(self):
        # Official passengerInfo_js.js unbinds click and uses btn92 while its
        # timer runs; only after binding the handler does it switch to btn92s.
        self.js("""
          const submit=el('submitOrder_id').onclick;
          fixture.nativeConfirmClicks=0;
          el('submitOrder_id').onclick=()=>{
            submit();
            const button=el('qr_submit_id'), handler=button.onclick;
            button.onclick=null;
            button.className='btn92';
            button.addEventListener('click',()=>fixture.nativeConfirmClicks++);
            setTimeout(()=>{button.onclick=handler;button.className='btn92s';},1200);
          };
        """)
        original_wait = self.page.wait_result
        self.page.wait_result = lambda intent, submitted=True, timeout=10: original_wait(
            intent, submitted=submitted, timeout=0.2)
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.nativeConfirmClicks,fixture.confirmClicks]"), [1, 1, 1])

    def test_official_disabled_anchor_never_receives_a_confirmation_click(self):
        self.page.RESULT_UNKNOWN_TIMEOUT = 0.2
        self.js("""
          const submit=el('submitOrder_id').onclick;
          fixture.nativeConfirmClicks=0;
          el('submitOrder_id').onclick=()=>{
            submit();
            const button=el('qr_submit_id');
            button.onclick=null;
            button.className='btn92';
            button.addEventListener('click',()=>fixture.nativeConfirmClicks++);
          };
        """)
        original_poll = self.page.poll
        self.page.poll = lambda predicate, timeout=10: original_poll(
            predicate, min(timeout, 0.2))
        self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.nativeConfirmClicks,fixture.confirmClicks]"), [1, 0, 0])

    def test_delayed_official_confirmation_submits_without_manual_action(self):
        self.js("""
          const submit=el('submitOrder_id').onclick;
          el('submitOrder_id').onclick=()=>setTimeout(()=>{
            submit();
            el('qr_submit_id').innerText='确认';
          }, 11000);
        """)
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])

    def test_confirmation_dom_replacement_requires_manual_review(self):
        original_button = self.page.button
        replaced = []
        def button(selectors):
            found = original_button(selectors)
            if found and selectors == ("#qr_submit_id",) and not replaced:
                self.js("""
                  const old=el('qr_submit_id'), fresh=old.cloneNode(true);
                  fresh.onclick=old.onclick;
                  old.replaceWith(fresh);
                """)
                replaced.append(True)
            return found
        self.page.button = button
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertIn(result.status, ("unknown", "verification"))
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 0])

    def test_priced_seat_and_official_train_station_suffixes_submit_once(self):
        self.js("""
          el('ticket_info').innerText='2026-09-10（周四） G101次 北京站（09:29开）—上海站（19:00到）';
          const original=people;
          people=(...args)=>{ original(...args);
            document.querySelectorAll('select[id^="seatType_"] option').forEach(o=>o.text+='（927.0元）');
          };
        """)
        result = self.page.regular(self.driver.find_element('id', 'book'), self.intent)
        self.assertEqual(result.status, 'pending_payment')
        self.assertEqual(self.js('return [fixture.regularClicks,fixture.confirmClicks]'), [1, 1])

    def test_official_packed_summary_in_ticket_tit_id_submits(self):
        # Measured on the real confirm page: no #ticket_info, and the summary in
        # #ticket_tit_id glues tokens together with no spaces.
        self.js("""
          el('ticket_info').remove();
          const tit=document.createElement('div');
          tit.id='ticket_tit_id';
          tit.innerText='2026-09-10（周四）G101次北京站（09:29开）—上海站（19:00到）';
          el('regular').prepend(tit);
        """)
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])

    def test_readback_failure_logs_field_level_diff(self):
        original_poll = self.page.poll
        self.page.poll = lambda predicate, timeout=10: original_poll(predicate, min(timeout, 0.2))
        messages = []
        self.page.log = messages.append
        self.js("el('ticket_info').innerText='G999次 2026-09-10 北京 上海 一等座'")
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "verification")
        report = next((message for message in messages if "回读核对未通过" in message), "")
        self.assertIn("车次：期望 G101次，实际 未读到", report)
        self.assertIn("页面摘要：G999次", report)
        self.assertNotIn("张三", report)
        self.assertEqual(self.js("return fixture.regularClicks"), 0)

    def test_missing_or_ambiguous_seat_never_submits(self):
        for options in ['<option>高级软卧（927.0元）</option>',
                        '<option>二等座（927.0元）</option><option>二等座（900.0元）</option>',
                        '<option>一等座</option><option disabled>二等座（927.0元）</option>']:
            with self.subTest(options=options):
                self.setUp()
                self.js("""const original=people;
                  const options=arguments[0];
                  people=(...args)=>{original(...args);el('seatType_0').innerHTML=options;};""", options)
                result = self.page.regular(self.driver.find_element('id', 'book'), self.intent)
                self.assertEqual(result.status, 'verification')
                self.assertIn('席别', result.reason)
                self.assertEqual(self.js('return fixture.regularClicks'), 0)

    def test_pre_submit_exception_reports_stage_without_passenger_data(self):
        messages = []
        self.page.log = messages.append
        self.page.select_regular_seats = Mock(side_effect=RuntimeError('private-passenger-details'))
        result = self.page.regular(self.driver.find_element('id', 'book'), self.intent)
        self.assertEqual(result.status, 'verification')
        self.assertIn('尚未点击提交订单', result.reason)
        self.assertIn('选择席别', result.reason)
        self.assertNotIn('private-passenger-details', str(messages))
        self.assertEqual(self.js('return fixture.regularClicks'), 0)

    def test_route_is_read_from_selected_query_row(self):
        from railwatch_row_parser import RowParser
        self.js("""el('records').innerHTML='<div id="query-row"><div class="cdz"><strong>北京丰台</strong><br><strong>成都东</strong></div></div>';""")
        self.assertEqual(RowParser.selected_route(self.driver.find_element('id', 'query-row')), ('北京丰台', '成都东'))

    def test_seat_preference_reaches_confirmation_and_is_read_back(self):
        for preference, expected in [("靠窗优先", "A"), ("靠过道优先", "C"), ("无偏好", "B")]:
            with self.subTest(preference=preference):
                self.setUp()
                self.js("fixture.preferenceEnabled=true")
                messages = []
                self.page.log = messages.append
                flow = SubmitFlow(self.driver, {"seat_prefer":preference})
                flow.order_page = self.page
                result = flow.try_auto_submit(self.driver.find_element("id", "book"), "二等座", intent=self.intent)
                self.assertEqual(result.status, "pending_payment")
                self.assertEqual(self.js("return fixture.seatPreference"), expected)
                self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1,1])
                if preference != "无偏好":
                    self.assertTrue(any("已回读确认" in message for message in messages))

    def test_unavailable_preference_is_reported_without_repeating_submission(self):
        messages = []
        self.page.log = messages.append
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent, seat_preference="靠窗优先")
        self.assertEqual(result.status, "pending_payment")
        self.assertTrue(any("未能应用座位偏好" in message for message in messages))
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1,1])

    def test_candidate_order_binds_combination_and_payment_does_not_mean_fulfilled(self):
        selected = replace(self.intent, kind="alternate")
        result = self.page.alternate(self.driver.find_element("id", "candidate"), selected)
        self.assertEqual(result.status, "pending_payment")
        self.js("fixture.record('待兑现')")
        self.assertEqual(self.page.result(selected, known_id=result.order_id).status, "active")
        self.js("fixture.record('兑现成功')")
        self.assertEqual(self.page.result(selected, known_id=result.order_id).status, "fulfilled")
        self.assertEqual(self.js("return fixture.alternateClicks"), 1)

    def test_wrong_candidate_seat_and_extra_choices_never_submit(self):
        for script in ["document.querySelector('.ticket-info-txt span').innerText='一等座'",
                       "document.getElementById('is_open').innerText='已开启'",
                       "document.getElementById('planList').innerHTML='<div class=group-ticket>G102</div>'"]:
            self.setUp()
            self.js(script)
            result = self.page.alternate(self.driver.find_element("id", "candidate"), replace(self.intent, kind="alternate"))
            self.assertEqual(result.status, "verification")
            self.assertEqual(self.js("return fixture.alternateClicks"), 0)

    def test_unrequested_added_train_setting_is_disabled_before_submission(self):
        self.js("document.getElementById('addTrainInput').checked=true")
        result = self.page.alternate(self.driver.find_element("id", "candidate"), replace(self.intent, kind="alternate"))
        self.assertEqual(result.status, "pending_payment")
        self.assertFalse(self.js("return document.getElementById('addTrainInput').checked"))

    def install_alternate_confirmation(self, delay=0):
        fixture = (Path(__file__).parent / "fixtures/alternate-confirmation.html").read_text(encoding="utf-8")
        self.js("document.body.insertAdjacentHTML('beforeend',arguments[0])", fixture)
        self.js("""
          el('dafaultTime').innerText='开车前1小时';
          const root=el('alternate-confirmation'), delay=arguments[0];
          el('toPayBtn').onclick=e=>{
            e.preventDefault();fixture.alternateClicks++;
            setTimeout(()=>{
              root.style.display='block';
              if(fixture.onAlternateConfirmShown)fixture.onAlternateConfirmShown();
            },delay);
          };
          root.querySelector('a.ok').onclick=e=>{
            e.preventDefault();fixture.confirmClicks++;root.style.display='none';fixture.record();
          };
        """, delay)
        self.intent = replace(self.intent, kind="alternate", deadline="开车前1小时")

    def test_official_alternate_confirmation_matches_deadline_and_confirms_once(self):
        for delay in (0, 200):
            with self.subTest(delay=delay):
                self.setUp()
                self.install_alternate_confirmation(delay)
                stages = []
                self.page.mark = lambda stage, detail=None: stages.append(stage)
                result = self.page.alternate(self.driver.find_element("id", "candidate"), self.intent)
                self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
                self.assertEqual(self.js("return [fixture.alternateClicks,fixture.confirmClicks]"), [1, 1])
                self.assertEqual(stages.count("alternate_submit"), 1)
                self.assertEqual(stages.count("alternate_confirm_attempt"), 1)

    def test_dzp_close_and_equivalent_official_deadline(self):
        self.install_alternate_confirmation()
        self.js("document.querySelector('.dzp-confirm .txt-default').innerText='开车前 60 分钟'")
        self.assertEqual(self.start_order("alternate").status, "pending_payment")
        self.assertEqual(self.js("return [fixture.alternateClicks,fixture.confirmClicks]"), [1, 1])

    def test_changed_alternate_confirmation_or_form_requires_review(self):
        for mutation in (
            "document.querySelector('.dzp-confirm .txt-default').innerText='开车前2小时'",
            "document.querySelector('.dzp-confirm .modal-tit').innerText='其他提示'",
            "document.querySelector('.dzp-confirm .msg-info').append('额外条件')",
            "document.querySelector('.dzp-confirm .msg-info').insertAdjacentHTML('beforeend','<input type=checkbox>')",
            "document.querySelector('.dzp-confirm .modal-ft').append(document.createElement('button'))",
            "document.querySelector('.dzp-confirm a.ok').setAttribute('aria-disabled','true')",
            "el('alternate-confirmation').after(el('alternate-confirmation').cloneNode(true))",
            "el('dialog').innerText='请完成人脸核验';show('dialog')",
            "document.querySelector('.ticket-info-txt span').innerText='一等座'",
            "el('is_open').innerText='已开启'",
        ):
            with self.subTest(mutation=mutation):
                self.setUp()
                self.page.ALTERNATE_CONFIRMATION_GRACE = .3
                self.install_alternate_confirmation()
                self.js("fixture.onAlternateConfirmShown=()=>{" + mutation + "}")
                result = self.page.alternate(self.driver.find_element("id", "candidate"), self.intent)
                self.assertEqual(result.status, "verification")
                self.assertEqual(self.js("return [fixture.alternateClicks,fixture.confirmClicks]"), [1, 0])

    def test_covered_alternate_confirmation_is_not_retried(self):
        self.install_alternate_confirmation()
        # A transient mask makes chromedriver refuse the click before dispatch.
        self.js("""fixture.onAlternateConfirmShown=()=>{
          const mask=document.createElement('div');
          mask.style.cssText='position:fixed;inset:0;z-index:99999;background:transparent';
          document.body.append(mask);setTimeout(()=>mask.remove(),1200);
        }""")
        stages = []
        self.page.mark = lambda stage, detail=None: stages.append(stage)
        result = self.page.alternate(self.driver.find_element("id", "candidate"), self.intent)
        self.assertEqual(result.status, "verification")
        self.assertEqual(self.js("return [fixture.alternateClicks,fixture.confirmClicks]"), [1, 0])
        self.assertEqual(stages.count("alternate_confirm_rejected"), 1)
        self.assertEqual(stages.count("alternate_confirm_attempt"), 1)

    def test_delivered_alternate_confirmation_with_lost_ack_is_not_repeated(self):
        self.install_alternate_confirmation()
        confirmation = self.driver.find_element("css selector", ".dzp-confirm a.ok")
        original = self.driver.execute
        def lose_ack(command, params=None):
            value = original(command, params)
            if command == Command.CLICK_ELEMENT and params.get("id") == confirmation.id:
                raise TimeoutError("The native click completed, but its acknowledgement was lost")
            return value
        with patch.object(self.driver, "execute", side_effect=lose_ack):
            result = self.page.alternate(self.driver.find_element("id", "candidate"), self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return [fixture.alternateClicks,fixture.confirmClicks]"), [1, 1])

    def test_stop_before_alternate_confirmation_preserves_submission_uncertainty(self):
        self.install_alternate_confirmation()
        with tempfile.TemporaryDirectory() as directory:
            monitor, _, hit = self.monitored_order(directory, alternate=True)
            mark = monitor.order_page.mark
            def stop_at_confirmation(stage, detail=None):
                if stage == "alternate_confirm_attempt":
                    raise TaskCancelled()
                mark(stage, detail)
            monitor.order_page.mark = stop_at_confirmation
            with self.assertRaises(TaskCancelled):
                monitor._execute_order(hit)
            result = monitor.order_journal.pending()["result"]
            self.assertEqual(result["status"], "unknown")
            self.assertFalse(result["no_order"])
        self.assertEqual(self.js("return [fixture.alternateClicks,fixture.confirmClicks]"), [1, 0])

    def test_deadline_selection_failure_never_submits(self):
        result = self.page.alternate(self.driver.find_element("id", "candidate"), replace(self.intent, kind="alternate", deadline="19:30"))
        self.assertEqual(result.status, "verification")
        self.assertEqual(self.js("return fixture.alternateClicks"), 0)

    def test_duplicate_passenger_name_rejected(self):
        self.js("document.getElementById('normal_passenger_id').innerHTML+='<label title=张三><input type=checkbox>张三</label>'")
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "verification")
        self.assertEqual(self.js("return fixture.regularClicks"), 0)

    def test_collapsed_passenger_rows_are_part_of_selection_safety(self):
        for row, reason in (('<label title=张三><input type=checkbox>张三</label>', "同名"),
                            ('<label title=李四><input type=checkbox checked>李四</label>', "折叠区")):
            with self.subTest(reason=reason):
                self.setUp()
                self.js("document.getElementById('normal_passenger_id').insertAdjacentHTML('beforeend','<div style=\"display:none\">'+arguments[0]+'</div>')", row)
                result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
                self.assertEqual(result.status, "verification")
                self.assertIn(reason, result.reason)
                self.assertEqual(self.js("return fixture.regularClicks"), 0)

    def test_alternate_passenger_failure_keeps_specific_reason(self):
        self.js("document.querySelector('#passenge_list label').lastChild.textContent='张三'")
        result = self.page.alternate(self.driver.find_element("id", "candidate"), replace(self.intent, kind="alternate"))
        self.assertEqual(result.status, "verification")
        self.assertIn("未明确票种", result.reason)

    def test_name_only_list_uses_selected_passenger_adult_ticket_readback(self):
        from railwatch_order_page import READ_PASSENGER_CANDIDATES_JS
        self.js("document.querySelector('#normal_passenger_id label').lastChild.textContent='张三'")
        self.driver.find_element("id", "book").click()
        candidates = self.driver.execute_script(READ_PASSENGER_CANDIDATES_JS)
        self.assertEqual(candidates[0]["ticket_type"], "unknown")
        result = self.page.regular(None, self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return fixture.regularClicks"), 1)
        self.assertEqual(self.js("return fixture.confirmClicks"), 1)

    def test_name_only_list_rejects_nonadult_or_missing_ticket_readback(self):
        for ticket in ("学生票", "儿童票", ""):
            with self.subTest(ticket=ticket):
                self.setUp()
                self.js("""const input=document.querySelector('#normal_passenger_id input');
                  input.parentElement.lastChild.textContent='张三';
                  const original=input.onchange;
                  input.onchange=()=>{original();const select=el('ticketType_0');
                    if(arguments[0]) select.options[0].textContent=arguments[0];else select.remove();};
                """, ticket)
                result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
                self.assertEqual(result.status, "verification")
                self.assertIn("成人票种", result.reason)
                self.assertEqual(self.js("return fixture.regularClicks"), 0)

    def test_name_only_alternate_list_requires_explicit_adult_evidence(self):
        self.js("document.querySelector('#passenge_list label').lastChild.textContent='张三'")
        result = self.page.alternate(self.driver.find_element("id", "candidate"), replace(self.intent, kind="alternate"))
        self.assertEqual(result.status, "verification")
        self.assertEqual(self.js("return fixture.alternateClicks"), 0)

    def test_separate_name_label_does_not_borrow_blank_row_adult_ticket(self):
        self.driver.find_element("id", "book").click()
        self.js("""el('normal_passenger_id').innerHTML='<input id="person" type="checkbox"><label for="person">张三</label>';
          el('normal-selected').innerHTML='<input id="passenger_name_0" value=""><select id="ticketType_0"><option>成人票</option></select>';
        """)
        self.assertTrue(self.page.prepare_people(self.intent))
        self.assertFalse(self.page.verify_form(self.intent))
        self.assertEqual(self.js("return fixture.regularClicks"), 0)

    def test_nonadult_passenger_never_reaches_submit(self):
        for label in ("张三（学生）", "张三（儿童）"):
            with self.subTest(label=label):
                self.setUp()
                self.js("document.querySelector('#normal_passenger_id label').lastChild.textContent=arguments[0]", label)
                result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
                self.assertEqual(result.status, "verification")
                self.assertEqual(self.js("return fixture.regularClicks"), 0)

    def test_sold_out_before_submission_can_fallback(self):
        self.js("fixture.mode='sold_out'")
        self.assertTrue(self.page.regular(self.driver.find_element("id", "book"), self.intent).can_fallback)
        self.assertEqual(self.js("return fixture.regularClicks"), 0)

    def test_verification_after_submit_does_not_confirm_or_retry(self):
        self.js("fixture.mode='verification'")
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "verification")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 0])

    def test_generic_success_does_not_create_order_evidence(self):
        self.js("document.getElementById('records').innerHTML='<div class=success-tip>候补成功</div>'")
        self.assertEqual(self.page.result(replace(self.intent, kind="alternate")).status, "unknown")

    def test_order_identity_passengers_and_seat_must_match(self):
        self.js("fixture.record()")
        for changed in [replace(self.intent, seat="一等座"), replace(self.intent, train_code="G102"), replace(self.intent, passengers=("李四",)), replace(self.intent, date="2026-09-11")]:
            self.assertEqual(self.page.result(changed).status, "unknown")

    def test_numeric_train_code_is_read_from_the_train_marker_not_the_fare(self):
        selected = replace(self.intent, train_code="1461")
        self.js("""document.getElementById('records').innerHTML=`
          <div class="order-item"><div class="order-item-hd">订单号：E123456
          <span class="order-status">待支付</span></div>
          <p>1462次 2026年9月10日 北京 上海 二等座 ¥1461.0元</p>
          <div class="passenger-name"><strong title="张三">张三</strong></div></div>`""")
        self.assertEqual(self.page.result(selected).status, "unknown")
        self.js("document.querySelector('.order-item p').textContent='1461次 2026年9月10日 北京 上海 二等座 ¥88.0元'")
        self.assertEqual(self.page.result(selected).status, "pending_payment")

    def test_all_visible_train_evidence_must_match_one_train(self):
        for code, markup, expected in [
            ("G101", "G101次 G102次", "unknown"),
            ("G101", '<span class="train-num">G101</span><span class="train-num">G102</span>', "unknown"),
            ("G101", '<span class="train-num">G101</span> G102次', "unknown"),
            ("G101", '<span data-train-code="G101">G102</span> G101', "unknown"),
            ("1461", "1461次 G102次", "unknown"),
            ("1461", '<span class="train-num">1461 1462</span>', "unknown"),
            ("1461", '<span class="train-num">1461</span> ¥1462.0元', "pending_payment"),
            ("1461", "¥1461.0元", "unknown"),
            ("G101", '<span class="train-num hidden">G102</span><span class="train-num">G101</span>', "pending_payment"),
            ("G101", '<span data-train-code="G101">G101次</span>', "pending_payment"),
        ]:
            for kind in ("regular", "alternate"):
                with self.subTest(code=code, markup=markup, kind=kind):
                    header = "候补单号" if kind == "alternate" else "订单号"
                    self.js("""document.getElementById('records').innerHTML=
                      `<div class="order-item"><div class="order-item-hd">${arguments[0]}：E123456
                      <span class="order-status">待支付</span></div>
                      <p>${arguments[1]} 2026年9月10日 北京 上海 二等座</p>
                      <div class="passenger-name"><strong title="张三">张三</strong></div></div>`""", header, markup)
                    self.assertEqual(self.page.result(replace(self.intent, train_code=code, kind=kind)).status, expected)

    def test_payment_table_rejects_conflicting_train_evidence(self):
        for trains, structured, expected in [
            ("G101次", "", "pending_payment"),
            ("G101次 G102次", "", "unknown"),
            ("G101次", 'data-train-code="G102"', "unknown"),
        ]:
            with self.subTest(trains=trains, structured=structured):
                self.js("""document.getElementById('records').innerHTML=
                  `<p>订单号：E123456</p>
                  <div id="show_title_ticket">2026-09-10 ${arguments[0]} 北京站—上海站</div>
                  <table><thead><tr><th>姓名</th><th>席别</th></tr></thead>
                  <tbody id="show_ticket_message"><tr><td ${arguments[1]}>张三</td><td>二等座</td></tr></tbody></table>
                  <a id="payButton">网上支付</a>`""", trains, structured)
                self.assertEqual(self.page.result(self.intent).status, expected)

    def test_accepted_confirmation_then_transport_failure_still_reads_order_without_retry(self):
        original_button = self.page.button
        def button(selectors):
            found = original_button(selectors)
            if found and selectors == ("#qr_submit_id",):
                native_click = found.click
                def click():
                    native_click()
                    raise TimeoutError("Response lost after server acceptance")
                found.click = click
                return found
            return found
        self.page.button = button
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])

    def test_lost_confirmation_ack_with_delayed_dom_never_reclicks(self):
        self.js("""
          const submit=el('submitOrder_id').onclick;
          el('submitOrder_id').onclick=()=>{
            submit();
            el('qr_submit_id').onclick=()=>{
              fixture.confirmClicks++;
              setTimeout(()=>record(),800);
            };
          };
        """)
        original_button = self.page.button
        def button(selectors):
            found = original_button(selectors)
            if found and selectors == ("#qr_submit_id",):
                native_click = found.click
                def click():
                    native_click()
                    raise TimeoutError("Acknowledgement lost while confirmation remains visible")
                found.click = click
                return found
            return found
        self.page.button = button
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])

    def test_timeout_or_stop_after_submit_never_replays_or_reports_sold_out(self):
        self.page.RESULT_UNKNOWN_TIMEOUT = 0.2
        self.js("fixture.mode='timeout'")
        original_poll = self.page.poll
        self.page.poll = lambda predicate, timeout=10: original_poll(
            predicate, min(timeout, 0.2))
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "unknown")
        self.assertFalse(result.can_fallback)
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 0])
        self.page.stop = lambda: True
        self.assertEqual(self.page.wait_result(self.intent).status, "unknown")
        self.assertEqual(self.js("return fixture.regularClicks"), 1)

    def test_stop_request_between_submit_and_confirm_preserves_without_confirming(self):
        state = {"stopped": False}
        self.page.stop = lambda: state["stopped"]
        original_poll = self.page.poll
        self.page.poll = lambda predicate, timeout=10: original_poll(
            predicate, min(timeout, 0.2))
        original_button = self.page.button
        def button(selectors):
            found = original_button(selectors)
            if found and selectors == ("#submitOrder_id",):
                native_click = found.click
                def click():
                    native_click()
                    state["stopped"] = True  # 停止落在提交之后、确认之前
                found.click = click
                return found
            return found
        self.page.button = button
        messages = []
        self.page.log = messages.append
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 0])
        self.assertIn("已停止后续操作", result.reason)

    def test_swallowed_native_click_never_synthesizes_a_second_dispatch(self):
        self.js("fixture.mode='normal'")
        original_poll = self.page.poll
        self.page.poll = lambda predicate, timeout=10: original_poll(
            predicate, min(timeout, 0.2))
        original_button = self.page.button
        def button(selectors):
            found = original_button(selectors)
            # The official dialog is up, but the confirm click is swallowed.
            if found and selectors == ("#qr_submit_id",):
                found.click = lambda: None
            return found
        self.page.button = button
        self.page.RESULT_UNKNOWN_TIMEOUT = .2
        self.page.reconcile = Mock()
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertIn(result.status, ("verification", "unknown"))
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 0])
        self.assertIn("orders.html", self.driver.current_url)
        self.page.reconcile.assert_not_called()

    def test_delivered_click_without_order_is_not_dispatched_again(self):
        self.page.RESULT_UNKNOWN_TIMEOUT = 0.2
        self.js("""
          const submit=el('submitOrder_id').onclick;
          el('submitOrder_id').onclick=()=>{
            submit();
            el('qr_submit_id').onclick=()=>{fixture.confirmClicks++;};
          };
        """)
        original_poll = self.page.poll
        self.page.poll = lambda predicate, timeout=10: original_poll(
            predicate, min(timeout, 0.2))
        result = self.page.regular(self.driver.find_element("id", "book"), self.intent)
        self.assertEqual(result.status, "verification")
        self.assertEqual(self.js("return [fixture.regularClicks,fixture.confirmClicks]"), [1, 1])

    def test_relative_deadline_selects_offered_equivalent_and_reads_back(self):
        self.js("document.querySelector('#date_box li').innerText='开车前1小时'")
        result = self.page.alternate(self.driver.find_element("id", "candidate"), replace(self.intent, kind="alternate", deadline="开车前60分钟"))
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.js("return document.getElementById('dafaultTime').innerText"), "开车前1小时")

    def test_official_adult_metadata_and_icheck_label_are_supported(self):
        self.driver.find_element("id", "candidate").click()
        self.js("""
          const input=document.querySelector('#passenge_list input'), label=input.closest('label');
          label.lastChild.textContent='张三';
          input.setAttribute('passengerInfo','1#张三#1#PRIVATE_DOCUMENT#false#0#PRIVATE_TOKEN#');
          // Reproduce iCheck: input clicks are cancelled, label clicks toggle.
          input.addEventListener('click',e=>e.preventDefault());
          label.addEventListener('click',e=>{if(e.target===label){e.preventDefault();
            input.checked=!input.checked;input.dispatchEvent(new Event('change',{bubbles:true}));}});
        """)
        target = replace(self.intent, kind="alternate")
        self.assertTrue(self.page.prepare_people(target), self.page._people_error)
        self.assertTrue(self.page.verify_form(target))
        self.assertNotIn("PRIVATE", self.page._people_error)
        self.assertEqual(self.js("return fixture.alternateClicks"), 0)

    def test_candidate_metadata_missing_conflicting_or_nonadult_never_selects(self):
        cases = [(None, '张三'), ('1#张三#1', '张三'), ('4#张三#1#redacted', '张三'),
                 ('1#张三丰#1#redacted', '张三'), ('2#张三#1#redacted', '张三'),
                 ('3#张三#1#redacted', '张三'), ('1#张三#1#redacted', '张三（学生）'),
                 ('2#张三#1#redacted', '张三（成人）')]
        for metadata, text in cases:
            with self.subTest(metadata=metadata, text=text):
                self.setUp()
                self.driver.find_element('id', 'candidate').click()
                self.js("""const input=document.querySelector('#passenge_list input');
                  input.closest('label').lastChild.textContent=arguments[1];
                  if(arguments[0]!==null)input.setAttribute('passengerInfo',arguments[0]);
                """, metadata, text)
                self.assertFalse(self.page.prepare_people(replace(self.intent, kind='alternate')))
                self.assertEqual(self.js("return document.querySelectorAll('#passenge_list input:checked').length"), 0)
                self.assertEqual(self.js('return fixture.alternateClicks'), 0)

    def load_candidate_payment_card(self):
        self.driver.get((Path(__file__).parent / 'fixtures/candidate-unpaid-order.html').resolve().as_uri())
        self.intent = replace(self.intent, kind='alternate')

    def test_candidate_countdown_recognizes_payment_without_clicking(self):
        self.load_candidate_payment_card()
        result = self.page.result(self.intent, submitted=True)
        self.assertEqual((result.status, result.order_id), ('pending_payment', 'E123456'))
        self.assertTrue(result.evidence['matched'])
        self.assertEqual(self.js('return paymentClicks'), 0)
        for target in (replace(self.intent, train_code='G102'), replace(self.intent, passengers=('李四',)),
                       replace(self.intent, seat='一等座'), replace(self.intent, date='2026-09-11')):
            self.assertEqual(self.page.result(target, submitted=True).status, 'unknown')
        self.assertEqual(self.page.result(self.intent, known_id='ANOTHER').status, 'unknown')

    def test_countdown_exception_is_scoped_to_visible_official_candidate_control(self):
        for change in ("document.querySelector('.pay_order').className=''",
                       "document.querySelector('.pay_order').style.display='none'",
                       "document.querySelector('.pay_order').textContent='支付成功(36分58秒)'",
                       "document.querySelector('#J-payment-showTime').textContent='未知'",
                       "document.querySelector('.order-item-hd').textContent='订单号：E123456'"):
            with self.subTest(change=change):
                self.load_candidate_payment_card()
                self.js(change)
                self.assertEqual(self.page.result(self.intent, submitted=True).status, 'unknown')
                self.assertEqual(self.js('return paymentClicks'), 0)

    def test_countdown_cannot_borrow_payment_from_another_order(self):
        self.load_candidate_payment_card()
        self.js("""const card=document.querySelector('.order-item'),other=card.cloneNode(true);
          other.querySelector('.order-item-hd').textContent='候补单号：OTHER';
          card.querySelector('.pay_order').remove();document.body.append(other);""")
        self.assertEqual(self.page.result(self.intent, known_id='E123456').status, 'unknown')
        self.assertEqual(self.js('return paymentClicks'), 0)

    def load_refunded_waitlist_card(self):
        self.driver.get((Path(__file__).parent / 'fixtures/alternate-refunded-order.html').resolve().as_uri())
        self.intent = replace(self.intent, kind='alternate')

    def test_refunded_waitlist_reads_collapsed_passengers_without_expanding(self):
        self.load_refunded_waitlist_card()
        result = self.page.result(self.intent, submitted=True, known_id='E123456')
        self.assertEqual((result.status, result.order_id), ('cancelled', 'E123456'))
        self.assertTrue(result.evidence['matched'])
        self.assertEqual(self.js('return orderActions'), 0)
        self.assertEqual(self.page.result(replace(self.intent, passengers=('李四',)), submitted=True, known_id='E123456').status, 'unknown')
        self.assertEqual(self.page.result(self.intent, submitted=True).status, 'unknown')

    def test_collapsed_passenger_exception_is_scoped_to_official_waitlist_list(self):
        for change in ("document.querySelector('.passenger-card-list').classList.remove('tuipiaoHide');"
                       "document.querySelector('.passenger-card-list').style.display='none'",
                       "document.querySelector('.order-item-hd .order-hd-info').textContent='订单号：E123456'",
                       "document.body.append(Object.assign(document.createElement('div'),{className:'passenger-card-list tuipiaoHide',"
                       "innerHTML:'<div class=passenger-name><strong title=张三>张三</strong></div>'}));"
                       "document.querySelector('.order-item .passenger-card-list').remove()"):
            with self.subTest(change=change):
                self.load_refunded_waitlist_card()
                self.js(change)
                self.assertEqual(self.page.result(self.intent, submitted=True, known_id='E123456').status, 'unknown')

    def recover_on_local_tabs(self, kind='regular', target=1, state='已支付', order='E123456', known='E123456', mutate=''):
        self.driver.get('about:blank')
        navigate = self.driver.get
        self.page.RECOVERY_TAB_TIMEOUT = .15
        self.page.RESULT_UNKNOWN_TIMEOUT = .15
        def load(_url):
            navigate((Path(__file__).parent / 'fixtures/order-recovery.html').resolve().as_uri())
            self.js('configure(arguments[0],arguments[1],arguments[2],arguments[3])', kind, target, state, order)
            if mutate:
                self.js(mutate)
        with patch.object(self.driver, 'get', side_effect=load) as navigation:
            result = self.page.reconcile(replace(self.intent, kind=kind), known_id=known, navigate=True)
        self.assertEqual(navigation.call_count, 1)
        return result

    def test_known_orders_recover_across_read_only_tabs(self):
        for kind, index, state, expected, clicks in (
                ('regular', 1, '已支付', 'fulfilled', ['未出行订单']),
                ('regular', 2, '已取消', 'cancelled', ['未出行订单','历史订单']),
                ('alternate', 1, '待兑现', 'active', ['待兑现订单']),
                ('alternate', 2, '兑现成功', 'fulfilled', ['待兑现订单','已处理订单'])):
            with self.subTest(kind=kind, state=state):
                result = self.recover_on_local_tabs(kind, index, state)
                self.assertEqual((result.status,result.order_id), (expected,'E123456'))
                self.assertEqual(self.js('return tabClicks'), clicks)

    def test_recovery_requires_bound_identity_and_rejects_wrong_or_ambiguous_tabs(self):
        result = self.recover_on_local_tabs(known='')
        self.assertEqual(result.status, 'unknown')
        self.assertEqual(self.js('return tabClicks'), [])
        result = self.recover_on_local_tabs(order='OTHER')
        self.assertEqual(result.status, 'unknown')
        self.assertEqual(self.js('return tabClicks'), ['未出行订单','历史订单'])
        result = self.recover_on_local_tabs(mutate="document.querySelector('.tab-hd-list').append(document.querySelectorAll('.tab-hd-list li')[1].cloneNode(true))")
        self.assertEqual(result.status, 'unknown')
        self.assertEqual(self.js('return tabClicks'), [])

    def test_recovery_keeps_current_official_queue_or_confirmation(self):
        for marker in ('confirmation', 'processing'):
            with self.subTest(marker=marker), patch.object(self.page, 'snapshot', return_value={marker:True}), patch.object(self.driver, 'get') as navigation, patch.object(self.page, 'wait_result', return_value=OrderResult('unknown')) as waiting:
                result = self.page.reconcile(self.intent, known_id='E123456', navigate=True)
                self.assertEqual(result.status,'unknown')
                navigation.assert_not_called()
                self.assertEqual(waiting.call_count, int(marker == 'processing'))

    def test_real_cancel_guard_preserves_submitted_intent_and_never_replays(self):
        for stop_at, expected_confirm in (('#submitOrder_id', 0), ('#qr_submit_id', 1), ('#toPayBtn', 0)):
            with self.subTest(stop_at=stop_at), tempfile.TemporaryDirectory() as directory:
                self.setUp()
                alternate = stop_at == '#toPayBtn'
                monitor, task, hit = self.monitored_order(directory, alternate)
                journal = monitor.order_journal
                find_button = monitor.order_page.button
                cancel_id = [None]
                def button(selectors):
                    element = find_button(selectors)
                    if element is not None and selectors == (stop_at,):
                        cancel_id[0] = element.id
                    return element
                monitor.order_page.button = button
                execute = self.driver.execute
                def cancel_after_click(command, params=None):
                    value = execute(command, params)
                    if command == Command.CLICK_ELEMENT and (params or {}).get('id') == cancel_id[0]:
                        task.cancel.set()
                    return value
                self.driver.execute = cancel_after_click
                try:
                    with guard_browser(self.driver, task, lambda: None), self.assertRaises(TaskCancelled):
                        monitor._execute_order(hit)
                finally:
                    self.driver.execute = execute
                pending = OrderJournal(journal.filename).pending()
                self.assertEqual(pending['result']['status'], 'unknown')
                intent = OrderIntent.from_dict(pending['intent'])
                self.assertFalse(journal.claim_resume('resume', intent.intent_id))
                self.assertEqual(self.js('return [fixture.regularClicks,fixture.confirmClicks,fixture.alternateClicks]'),
                                 [0 if alternate else 1,expected_confirm,1 if alternate else 0])
                if expected_confirm or alternate:
                    reconciled = OrderPage(self.driver, allow_fixture=True).result(intent, submitted=True)
                    self.assertEqual(reconciled.status, 'pending_payment')

    def test_batch_seat_selection_validates_every_passenger_before_changes(self):
        self.driver.find_element('id', 'book').click()
        self.assertTrue(self.page.prepare_people(replace(self.intent, passengers=('张三', '李四'))))
        self.js("el('seatType_1').innerHTML='<option>一等座</option><option disabled>二等座</option>'")
        self.assertFalse(self.page.select_regular_seats(replace(self.intent, passengers=('张三', '李四'))))
        self.assertEqual(self.js("return el('seatType_0').selectedOptions[0].text"), '一等座')
        self.js("el('seatType_1').innerHTML='<option>二等座</option><option>二等座</option>'")
        self.assertFalse(self.page.select_regular_seats(replace(self.intent, passengers=('张三', '李四'))))
        self.assertEqual(self.js('return fixture.regularClicks'), 0)

    def test_batch_controls_still_require_visible_enabled_bound_confirm(self):
        self.js("el('dialog').innerHTML='<a id=qr_submit_id class=btn92>确认</a>';show('dialog')")
        self.assertIsNone(self.page.button(('#qr_submit_id',)))
        self.js("el('qr_submit_id').className='btn92s';el('dialog').style.visibility='hidden'")
        self.assertIsNone(self.page.button(('#qr_submit_id',)))
        self.js("el('dialog').style.visibility='visible';el('qr_submit_id').setAttribute('aria-disabled','true')")
        self.assertIsNone(self.page.button(('#qr_submit_id',)))
        self.js("el('qr_submit_id').removeAttribute('aria-disabled')")
        self.assertIsNotNone(self.page.button(('#qr_submit_id',)))

    def test_stop_before_submission_does_not_open_booking_form(self):
        self.page.stop = lambda: True
        result = self.page.regular(self.driver.find_element('id','book'), self.intent)
        self.assertEqual(result.status,'not_submitted')
        self.assertTrue(result.no_order)
        self.assertFalse(self.page.snapshot()['formReady'])
        self.assertEqual(self.js('return [fixture.regularClicks,fixture.confirmClicks]'), [0,0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
