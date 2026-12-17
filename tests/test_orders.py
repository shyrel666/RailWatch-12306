"""Order ownership and failure combinations: no live railway requests."""
import tempfile
import threading
import unittest
import sqlite3
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from contextlib import nullcontext

from gui_12306_0 import TicketMonitor
from railwatch_bridge import RailWatchBridge
from railwatch_orders import OrderIntent, OrderJournal, OrderResult, precheck_failure
from railwatch_order_page import OrderPage, seat_label
from railwatch_time import ServerTimeSync, resolve_sale_timestamp
from railwatch_task import MonitorTask, TaskCancelled


CONFIG = {"date": "2026-09-10", "from_station_cn": "北京", "to_station_cn": "上海",
          "passengers": "张三", "seat_keyword": "二等座", "train_code": "G101,G102",
          "auto_submit": True, "auto_alternate": True, "alternate_deadline": "18:00"}


def intent(kind="regular"):
    return OrderIntent.from_config(CONFIG, "G101", "二等座", kind)


def snapshot(state="待支付", **changes):
    value = {"url": "https://kyfw.12306.cn/otn/view/train_order.html", "dialogs": [],
             "orders": [{"order_id": "E123456", "kind": "regular", "text": "G101 2026-09-10 北京 上海 二等座 张三",
                         "state": state, "passengers": ["张三"]}]}
    value.update(changes)
    return value


class OrderEvidenceTests(unittest.TestCase):
    def test_readback_diagnostic_never_exports_observed_identity_or_page_text(self):
        from scripts.diagnose_live_readback import readback_report

        private = "未配置的乘车人"
        census = {"regular_text": private, "checked_labels": 1, "sel_inputs": private,
                  "selected_area_text": private, "dialogs": [private]}
        snap = {"passengers": [private], "seats": [private], "url": "https://example.invalid/" + private}
        report = readback_report(census, snap, ["目标乘客"])
        self.assertNotIn(private, str(report))
        self.assertNotIn("目标乘客", str(report))
        self.assertFalse(report["checks"]["乘车人回读一致"])
        self.assertEqual(report["selector_counts"]["checked_labels"], 1)

    def test_matched_order_exposes_time_price_and_bounded_seat_assignments(self):
        snap = snapshot()
        assignments = [f"09车{i:02d}A号" for i in range(1, 22)]
        snap["orders"][0].update(payment_countdown_seconds=185, ticket_price="661.0",
                                 seat_assignments=["二等座", *assignments])
        page = OrderPage(Mock())
        page.snapshot = lambda: snap
        with patch("railwatch_order_page.time.time", return_value=1000.5):
            result = page.result(intent(), known_id="E123456")
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertEqual(result.review, {"payment_deadline_at": 1185.5,
            "payment_countdown_observed_at": result.evidence["observed_at"], "ticket_price": "661.0",
            "seat_assignments": assignments[:20]})

    def test_countdown_price_and_seat_fields_do_not_satisfy_order_identity(self):
        base = snapshot()
        record = {**base["orders"][0], "payment_countdown_seconds": 30,
                  "ticket_price": "661.0", "seat_assignments": ["09车02A号"]}
        page = OrderPage(Mock())
        for changes in ({"order_id": ""}, {"order_id": "E999999"}, {"state_conflict": True},
                        {"passengers": ["李四"]}, {"text": record["text"].replace("G101", "G102")}):
            with self.subTest(changes=changes):
                page.snapshot = lambda: {**base, "orders": [{**record, **changes}]}
                result = page.result(intent(), submitted=True, known_id="E123456")
                self.assertEqual(result.status, "unknown")
                self.assertFalse(result.no_order)
                self.assertEqual(result.review, {})

    def test_invalid_metadata_does_not_supply_a_deadline_or_change_a_matched_result(self):
        snap = snapshot()
        page = OrderPage(Mock())
        page.snapshot = lambda: snap
        for countdown in (None, -1, True, 1.5, "20", 2 ** 53):
            with self.subTest(countdown=countdown):
                snap["orders"][0].update(payment_countdown_seconds=countdown, ticket_price="661.0元",
                                         seat_assignments=["二等座", 9, None])
                result = page.result(intent())
                self.assertEqual(result.status, "pending_payment")
                self.assertEqual(result.review, {})

        snap["orders"][0]["payment_countdown_seconds"] = 0
        result = page.result(intent())
        self.assertEqual(result.review["payment_deadline_at"], result.evidence["observed_at"])

    def test_alternate_card_retains_review_fields_with_its_countdown(self):
        snap = snapshot()
        snap["orders"][0].update(kind="alternate", success_rate="40%", prepay_amount="661.0",
                                 payment_countdown_seconds=70)
        page = OrderPage(Mock())
        page.snapshot = lambda: snap
        with patch("railwatch_order_page.time.time", return_value=1000):
            result = page.result(intent("alternate"))
        self.assertEqual(result.review, {"source": "official_page", "observed_at": 1000,
            "success_rate": 40.0, "success_rate_status": "available", "success_rate_observed_at": 1000,
            "prepay_amount": "661.0", "amount_observed_at": 1000,
            "payment_deadline_at": 1070, "payment_countdown_observed_at": 1000})

    def test_alternate_checkout_deadline_stays_at_read_time_and_requires_a_match(self):
        page = OrderPage(Mock())
        page.snapshot = lambda: {"alternateCheckout": True, "payment_countdown_seconds": 120}
        page.driver.execute_script.return_value = {"amount": "661.0", "rate": "40"}
        selected = intent("alternate")
        for matched, card_countdown in ((False, False), (True, False), (True, True)):
            with self.subTest(matched=matched, card_countdown=card_countdown):
                clock = [1000]

                def probe(*_args):
                    clock[0] = 1020
                    review = {"payment_deadline_at": 1110, "payment_countdown_observed_at": 1020} if card_countdown else {}
                    return OrderResult("pending_payment" if matched else "unknown", order_id="E123456" if matched else "",
                                       evidence={"matched": matched}, review=review)

                page._probe_order_tab = Mock(side_effect=probe)
                with patch("railwatch_order_page.time.time", side_effect=lambda: clock[0]):
                    result = page.probe_submitted_alternate(selected)
                page._probe_order_tab.assert_called_once_with(selected, "")
                if not matched:
                    self.assertEqual((result.status, result.order_id, result.review), ("unknown", "", {}))
                    continue
                self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
                self.assertEqual(result.review["payment_deadline_at"], 1110 if card_countdown else 1120)
                self.assertEqual(result.review["payment_countdown_observed_at"], 1020 if card_countdown else 1000)
                self.assertEqual(result.review["prepay_amount"], "661.0")
                self.assertEqual(result.review["success_rate"], 40.0)

    def test_priced_seat_labels_preserve_exact_class(self):
        for value in ('二等座（927.0元）', '二等座 (￥927.00元)', '二等座（¥927元）', '二等座'):
            self.assertEqual(seat_label(value), '二等座')
        for value in ('高级软卧', '二等座/一等座', '二等座（不可用）'):
            self.assertEqual(seat_label(value), value)

    def test_regular_form_requires_exact_route_train_and_seat(self):
        selected = replace(intent(), from_station='北京丰台', to_station='成都东')
        data = {'regular': '2026-09-10（周四） G101次 北京丰台站（09:29开）—成都东站（19:00到）',
                'passengers': ['张三'], 'seats': ['二等座（927.0元）'], 'ticketTypes': ['成人票']}
        page = OrderPage(Mock())
        page.snapshot = lambda: data
        self.assertTrue(page.verify_form(selected))
        for ticket_type in ([], ["学生票"], ["儿童票"]):
            page.snapshot = lambda ticket_type=ticket_type: {**data, "ticketTypes": ticket_type}
            self.assertFalse(page.verify_form(selected))
        page.snapshot = lambda: data
        for changed in (replace(selected, from_station='北京'), replace(selected, to_station='成都'),
                        replace(selected, train_code='G10'), replace(selected, seat='一等座'),
                        replace(selected, from_station='成都东', to_station='北京丰台')):
            self.assertFalse(page.verify_form(changed))

    def test_packed_official_summary_without_spaces_verifies(self):
        # The official confirm page glues tokens together; measured 2026-09-11:
        # 2026-09-12（周六）G1307次北京丰台站（09:29开）—成都东站（19:00到）
        selected = replace(intent(), from_station='北京丰台', to_station='成都东', train_code='G1307')
        data = {'regular': '2026-09-10（周四）G1307次北京丰台站（09:29开）—成都东站（19:00到）',
                'passengers': ['张三'], 'seats': ['二等座（¥927.0元）'], 'ticketTypes': ['成人票']}
        page = OrderPage(Mock())
        page.snapshot = lambda: data
        self.assertTrue(page.verify_form(selected))
        # A longer station or train sharing the prefix must still be rejected.
        for changed in (replace(selected, from_station='北京'), replace(selected, to_station='成都'),
                        replace(selected, train_code='G130'), replace(selected, train_code='G13071')):
            self.assertFalse(page.verify_form(changed))

    def test_train_and_station_tokens_reject_extension_only(self):
        from railwatch_order_page import form_token, train_token
        packed = '2026-09-10（周四）G101次北京丰台站（09:29开）—上海虹桥站（19:00到）'
        self.assertTrue(train_token(packed, 'G101'))
        self.assertFalse(train_token(packed, 'G10'))
        self.assertFalse(train_token(packed, 'G1011'))
        self.assertFalse(train_token('G1010次', 'G101'))
        self.assertTrue(form_token(packed, '北京丰台', '站'))
        self.assertFalse(form_token(packed, '北京', '站'))
        self.assertTrue(form_token(packed, '上海虹桥', '站'))
        self.assertFalse(form_token(packed, '上海', '站'))
        self.assertFalse(form_token(packed, '丰台', '站'))

    def test_order_record_matches_packed_official_text(self):
        record = {'order_id': 'E123456', 'kind': 'regular',
                  'text': 'G1307 2026年09月10日 北京丰台—成都东 二等座（¥927.0元） 张三',
                  'state': '待支付', 'passengers': ['张三']}
        selected = replace(intent(), from_station='北京丰台', to_station='成都东', train_code='G1307')

        def read_with(order_text, target):
            driver = Mock()
            driver.execute_script.return_value = {
                'url': 'https://kyfw.12306.cn/otn/view/train_order.html', 'dialogs': [], 'details': [],
                'orders': [{**record, 'text': order_text}]}
            return OrderPage(driver).result(target)

        self.assertEqual(read_with(record['text'], selected).status, 'pending_payment')
        for changed in (replace(selected, train_code='G130'), replace(selected, from_station='北京'),
                        replace(selected, to_station='成都'), replace(selected, seat='一等座')):
            self.assertEqual(read_with(record['text'], changed).status, 'unknown')

    def test_numeric_train_code_cannot_match_a_fare(self):
        selected = replace(intent(), train_code="1461")
        wrong_train = snapshot()
        wrong_train["orders"][0]["text"] = "1462次 2026-09-10 北京 上海 二等座 张三 ¥1461.0元"
        self.assertEqual(self.read(wrong_train, selected).status, "unknown")

        matching_train = snapshot()
        matching_train["orders"][0]["text"] = "1461次 2026-09-10 北京 上海 二等座 张三 ¥88.0元"
        self.assertEqual(self.read(matching_train, selected).status, "pending_payment")

        structured = snapshot()
        structured["orders"][0].update({
            "train_code": "1462",
            "text": "2026-09-10 北京 上海 二等座 张三 ¥1461.0元",
        })
        self.assertEqual(self.read(structured, selected).status, "unknown")

    def read(self, value, selected=None, **kwargs):
        driver = Mock()
        driver.execute_script.return_value = value
        return OrderPage(driver).result(selected or intent(), **kwargs)

    def test_matching_order_required_for_success(self):
        for status, expected in [("待支付", "pending_payment"), ("已支付", "fulfilled"),
                                 ("已取消", "cancelled"), ("支付超时", "expired")]:
            with self.subTest(status=status):
                self.assertEqual(self.read(snapshot(status), known_id="E123456").status, expected)
        for field, value in [("text", "G1010 2026-09-10 北京 上海 二等座 张三"),
                             ("text", "G101 2026-09-11 北京 上海 二等座 张三"),
                             ("text", "G101 2026-09-10 北京 上海 一等座 张三"),
                             ("passengers", ["张三丰"]), ("passengers", ["张三", "李四"]), ("order_id", "")]:
            data = snapshot()
            data["orders"][0][field] = value
            with self.subTest(field=field, value=value):
                self.assertEqual(self.read(data).status, "unknown")

    def test_houbu_payment_is_not_fulfillment(self):
        for state, expected in [("已支付", "active"), ("待兑现", "active"), ("兑现成功", "fulfilled"), ("兑现失败", "failed")]:
            value = snapshot(state)
            value["orders"][0]["kind"] = "alternate"
            self.assertEqual(self.read(value, intent("alternate"), known_id="E123456").status, expected)

    def test_multi_combination_reverse_route_and_order_kind_rejected(self):
        for change in [{"text": "G101 G102 2026-09-10 北京 上海 二等座 张三"},
                       {"text": "G101 2026-09-10 北京 上海 二等座 一等座 张三"},
                       {"text": "G101 2026-09-10 2026-09-11 北京 上海 二等座 张三"},
                       {"text": "G101 2026-09-10 上海 北京 二等座 张三"}, {"kind": "alternate"}]:
            value = snapshot()
            value["orders"][0].update(change)
            self.assertEqual(self.read(value).status, "unknown")

    def test_structured_and_textual_train_evidence_must_agree(self):
        for fields in [
            {"train_code": "G101", "text": "G101次 G102次"},
            {"train_codes": ["G101", "G102"], "text": "G101"},
            {"train_codes": ["G102"], "text": "G101次"},
            {"train_code": "G101", "text": "G101次 G102"},
            {"train_code": "G101", "text": "G101 1461次"},
        ]:
            with self.subTest(fields=fields):
                value = snapshot()
                value["orders"][0].update(fields)
                value["orders"][0]["text"] += " 2026-09-10 北京 上海 二等座 张三"
                self.assertEqual(self.read(value).status, "unknown")

    def test_numeric_structured_train_evidence_ignores_fares_but_not_conflicting_trains(self):
        selected = replace(intent(), train_code="1461")
        for codes, text, expected in [
            (["1461"], "1461 ¥1462.0元", "pending_payment"),
            (["1461", "1461"], "1461 ¥1462.0元", "pending_payment"),
            ([], "¥1461.0元", "unknown"),
            (["1461", "1462"], "1461", "unknown"),
            (["1461"], "1461 G102", "unknown"),
        ]:
            with self.subTest(codes=codes, text=text):
                value = snapshot()
                value["orders"][0].update(train_codes=codes, text=text + " 2026-09-10 北京 上海 二等座 张三")
                self.assertEqual(self.read(value, selected).status, expected)

    def test_generic_success_url_and_untrusted_origin_are_not_evidence(self):
        self.assertEqual(self.read(snapshot(orders=[], url="https://kyfw.12306.cn/otn/queryMyOrderNoComplete", dialogs=["提交成功"])).status, "verification")
        self.assertEqual(self.read(snapshot(url="https://other.example/order")).status, "unknown")
        self.assertEqual(self.read(snapshot(url="file:///fake-order.html")).status, "unknown")
        self.assertEqual(self.read(snapshot(), known_id="OTHER").status, "unknown")

    def test_timeout_is_unknown_and_explicit_rejection_after_submit_requires_reconciliation(self):
        data = snapshot(orders=[], dialogs=["余票不足"])
        self.assertTrue(self.read(data, submitted=False).can_fallback)
        self.assertFalse(self.read(data, submitted=True).can_fallback)
        self.assertEqual(self.read(snapshot(orders=[], processing=True)).status, "unknown")
        self.assertEqual(self.read(snapshot(orders=[])).status, "unknown")

    def test_verification_limits_and_unknown_dialogs(self):
        for dialog in ["需要人脸核验", "登录失效", "操作过快", "候补订单已达上限", "未知业务提示"]:
            self.assertEqual(self.read(snapshot(orders=[], dialogs=[dialog])).status, "verification")

    def test_empty_pending_view_cannot_erase_known_order(self):
        data = snapshot(orders=[], pendingEmpty=True)
        self.assertFalse(self.read(data).no_order)
        self.assertEqual(self.read(data, known_id="E123456").status, "unknown")
        self.assertEqual(self.read(data, submitted=True).status, "unknown")
        self.assertFalse(self.read(data, submitted=True, allow_empty=True).no_order)

    def test_prompt_heading_requires_one_exact_trip_and_valid_times(self):
        heading = "2026-09-10（周四）G101次 北京站（08:00开）—上海站（12:50到）"
        matches = OrderPage._trip_heading_matches
        self.assertTrue(matches(heading, intent()))
        self.assertTrue(matches(heading, intent(), ("08:00", "12:50")))
        self.assertFalse(matches(heading, intent(), ("09:00", "12:50")))
        for old, new in (("周四","星期五"), ("08:00","24:00"), ("08:00","08:60"), ("北京","北京南"),
                         ("G101", "G101 G2"), ("（12:50到）", ""), ("上海", "上海 行程冲突")):
            self.assertFalse(matches(heading.replace(old, new), intent()))

    def test_deadline_requires_date_and_exact_time(self):
        self.assertTrue(OrderPage.deadline_matches("2026年9月10日 18:00", "18:00", "2026-09-10"))
        self.assertFalse(OrderPage.deadline_matches("2026年9月9日 18:00", "18:00", "2026-09-10"))
        self.assertFalse(OrderPage.deadline_matches("开车前20分钟", "18:00", "2026-09-10"))
        self.assertTrue(OrderPage.deadline_matches("开车前1小时", "开车前60分钟", "2026-09-10"))
        self.assertFalse(OrderPage.deadline_matches("开车前20分钟", "开车前60分钟", "2026-09-10"))
        self.assertTrue(OrderPage.deadline_matches("开车前1天", "开车前24小时", "2026-09-10"))
        self.assertTrue(OrderPage.deadline_matches("开车前1440分钟", "开车前1天", "2026-09-10"))
        self.assertFalse(OrderPage.deadline_matches("开车前12小时", "开车前1天", "2026-09-10"))


class JournalTests(unittest.TestCase):
    def test_alternate_confirmation_requires_submission_and_cannot_repeat_after_restart(self):
        selected = intent("alternate")
        self.journal.begin("first", selected, CONFIG)
        with self.assertRaises(RuntimeError):
            self.journal.mark("first", "alternate_confirm_attempt", selected.intent_id)
        self.journal.mark("first", "alternate_submit", selected.intent_id)
        self.journal.mark("first", "alternate_confirm_attempt", selected.intent_id)
        restarted = OrderJournal(self.path)
        self.assertTrue(restarted.alternate_confirmation_started(selected.intent_id))
        with self.assertRaises(RuntimeError):
            restarted.mark("resume", "alternate_confirm_attempt", selected.intent_id)

    def test_refused_confirmation_is_settled_but_not_retried(self):
        selected = intent("alternate")
        self.journal.begin("first", selected, CONFIG)
        self.journal.mark("first", "alternate_submit", selected.intent_id)
        with self.assertRaises(RuntimeError):
            self.journal.mark("first", "alternate_confirm_rejected", selected.intent_id)
        marker = self.journal.mark("first", "alternate_confirm_attempt", selected.intent_id)
        self.journal.mark("first", "alternate_confirm_rejected", selected.intent_id, {"marker_sequence": str(marker)})
        self.assertFalse(self.journal.alternate_confirmation_started(selected.intent_id))
        with self.assertRaises(RuntimeError):
            self.journal.mark("first", "alternate_confirm_attempt", selected.intent_id)
        restarted = OrderJournal(self.path)
        self.assertFalse(restarted.alternate_confirmation_started(selected.intent_id))
        with self.assertRaises(RuntimeError):
            restarted.mark("resume", "alternate_confirm_attempt", selected.intent_id)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "orders.sqlite3"
        self.journal = OrderJournal(self.path)

    def test_crash_after_intent_before_result_blocks_new_submission(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        restarted = OrderJournal(self.path)
        self.assertEqual(restarted.pending()["intent"]["intent_id"], original.intent_id)
        with self.assertRaises(RuntimeError): restarted.begin("second", intent(), CONFIG)
        restarted.record(original, OrderResult("pending_payment", order_id="E123456", evidence={"matched": True}))
        with self.assertRaises(RuntimeError): restarted.begin("second", intent(), CONFIG)

    def test_bound_id_blocks_resume_and_every_submission_marker(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        self.journal.record(original, OrderResult("pending_payment", order_id="E1", evidence={"matched": True}))
        self.journal.record(original, OrderResult("unknown"))
        self.addCleanup(self.journal.release_resume, "resume", original.intent_id)
        self.assertFalse(self.journal.claim_resume("resume", original.intent_id))
        for stage in ("prefill_submit", "regular_submit", "regular_confirm_attempt"):
            with self.subTest(stage=stage), self.assertRaises(RuntimeError):
                self.journal.mark("first", stage, original.intent_id)

    def test_binding_after_claim_blocks_waitlist_submission_and_confirmation(self):
        for stage in ("alternate_submit", "alternate_confirm_attempt"):
            with self.subTest(stage=stage):
                journal = OrderJournal(Path(self.temp.name) / f"{stage}.sqlite3")
                original = intent("alternate")
                journal.begin("first", original, CONFIG)
                self.assertTrue(journal.claim_resume("resume", original.intent_id))
                self.addCleanup(journal.release_resume, "resume", original.intent_id)
                if stage == "alternate_confirm_attempt":
                    with self.assertRaises(RuntimeError):
                        journal.mark("resume", "alternate_submit", original.intent_id)
                OrderJournal(journal.filename).record(original, OrderResult(
                    "pending_payment", order_id="E1", evidence={"matched": True}))
                with self.assertRaises(RuntimeError):
                    journal.mark("resume", stage, original.intent_id)

    def test_confirmation_retry_rechecks_order_id_after_click_receipt(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        self.journal.mark("first", "regular_submit", original.intent_id)
        page = OrderPage(Mock(), mark=lambda stage: self.journal.mark("first", stage, original.intent_id))
        page.result = Mock(return_value=OrderResult("unknown"))
        def receipt(script, token, action):
            if action == "read":
                self.journal.record(original, OrderResult("pending_payment", order_id="E1", evidence={"matched": True}))
                return False
            return True
        page.submission_allowed = lambda: True
        page._regular_prompt_matches = Mock(return_value=True)
        page.driver.execute_script.side_effect = receipt
        page._click_regular_confirmation(Mock(), original)
        self.assertEqual([call.args[-1] for call in page.driver.execute_script.call_args_list], ["observe", "read"])

    def resume(self, page):
        bridge = RailWatchBridge(self.temp.name)
        self.addCleanup(bridge.notification_service.close)
        pending = bridge.order_journal.pending()
        bridge.driver = Mock()
        bridge._task = task = MonitorTask(pending["config"])
        with patch.object(bridge, "_ensure_driver", return_value=Mock()), patch.object(bridge, "_start_monitor_heartbeat"), \
                patch.object(bridge, "_handle_human_action"), patch.object(bridge, "_observe_order_legacy"), \
                patch.object(bridge, "_notify_async"), patch("railwatch_bridge.OrderPage", return_value=page):
            bridge._resume_order_worker(task, pending)
        return bridge

    def test_recovery_reads_only_even_on_standard_prompts_and_lost_sessions(self):
        from selenium.common.exceptions import InvalidSessionIdException
        item = intent()
        self.journal.begin("first", item, CONFIG)
        multiple = snapshot()
        multiple["orders"].append({**multiple["orders"][0], "order_id": "E654321"})
        for snap in (multiple, snapshot(verification=True), {"confirmation": True},
                     {"dialogs": ["提示"], "formReady": True}, {"quietCar": True}, InvalidSessionIdException()):
            with self.subTest(snap=type(snap).__name__):
                page = OrderPage(Mock())
                page.snapshot = (Mock(side_effect=snap) if isinstance(snap, Exception) else Mock(return_value=snap))
                self.resume(page)
                page.snapshot.assert_called_once()
                self.assertEqual(page.driver.mock_calls, [])
                self.assertFalse(self.journal.pending()["result"]["order_id"])
                self.assertFalse(self.journal.submission_started(item.intent_id))

    def test_no_execution_when_reconciling_unbound_order(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        page = Mock()
        page.snapshot.return_value = {"formReady": True}
        page.result.return_value = page.reconcile.return_value = OrderResult("unknown")
        forbidden = [page.regular, page.alternate, page.confirm_quiet_car, page.wait_result,
                     page.alternate_confirmation, page.set_deadline]
        for method in forbidden:
            method.side_effect = AssertionError("read only")
        with patch.object(OrderJournal, "claim_resume", side_effect=AssertionError("read only")) as claim, \
                patch.object(OrderJournal, "revise_alternate_deadline", side_effect=AssertionError("read only")) as revise:
            self.resume(page)
            for method in [claim, revise, *forbidden]:
                method.assert_not_called()
        self.assertIsNotNone(self.journal.pending())

    def test_dismiss_requires_exact_lossless_revision_even_with_identical_timestamps(self):
        item = intent()
        key = item.intent_id
        self.journal.begin("first", item, CONFIG)
        with self.journal.connection() as db:
            db.execute("UPDATE sqlite_sequence SET seq=? WHERE name='order_events'", (2**53 - 1,))
        with patch("railwatch_orders.time.time", return_value=123):
            self.journal.record(item, OrderResult("unknown"))
            old = self.journal.pending()["order_revision"]
            self.journal.record(item, OrderResult("unknown"))
        detail = self.journal.history_detail(key)
        self.assertEqual(detail["events"][-1]["sequence"], "9007199254740993")
        self.assertTrue(detail["summary"]["can_dismiss"])
        for version in (None, old):
            with self.assertRaises(ValueError):
                self.journal.dismiss(key, version)
        current = detail["summary"]["order_revision"]
        self.journal.dismiss(key, current)
        with self.assertRaises(ValueError):
            self.journal.dismiss(key, current)
        self.assertIsNone(OrderJournal(self.path).pending())
        self.assertEqual(self.journal.history_detail(key)["summary"]["status"], "dismissed")

    def test_partial_legacy_history_cannot_turn_missing_attempts_or_queue_into_permission(self):
        for case in ("queue", "dispatched", "missing_result"):
            with self.subTest(case=case):
                journal = OrderJournal(Path(self.temp.name) / (case + ".sqlite3"))
                item = intent()
                journal.begin("first", item, CONFIG)
                with journal.connection() as db:
                    db.execute("UPDATE orders SET result=json_set(result,'$.status','unknown')")
                    if case != "missing_result":
                        journal._insert_event(db, "first", item.intent_id, "order_result",
                                              {"status": "unknown", "official": False})
                    if case == "queue":
                        db.execute("UPDATE orders SET result=json_set(result,'$.evidence.queue','queuing')")
                    if case == "dispatched":
                        journal._insert_event(db, "first", item.intent_id, "regular_confirm_dispatched")
                restored = OrderJournal(journal.filename)
                target = restored.pending()
                self.assertFalse(target["can_dismiss"])
                with self.assertRaises(ValueError):
                    restored.dismiss(item.intent_id, target["order_revision"])
                self.assertEqual(restored.pending(), target)
                restored.record(item, OrderResult("unknown"))
                self.assertFalse(restored.pending()["can_dismiss"])

    def test_queue_and_inflight_attempt_block_even_current_confirmation(self):
        for flag in ("queuing", "queueFailed", "regular_submit"):
            journal = OrderJournal(Path(self.temp.name) / (flag + ".sqlite3"))
            item = intent()
            journal.begin("first", item, CONFIG)
            if flag == "regular_submit":
                journal.mark("first", flag, item.intent_id)
            journal.record(item, OrderResult("unknown", evidence={"queue": flag}))
            journal.record(item, OrderResult("unknown"))
            target = OrderJournal(journal.filename).pending()
            self.assertFalse(target["can_dismiss"])
            with self.assertRaises(ValueError):
                journal.dismiss(item.intent_id, target["order_revision"])

    def test_protected_fact_survives_failed_read_and_dismiss(self):
        for status, observation in (("active", "unknown"), ("pending_payment", "verification")):
            with self.subTest(status=status):
                journal = OrderJournal(Path(self.temp.name) / (status + ".sqlite3"))
                item = intent("alternate")
                journal.begin("run", item, CONFIG)
                for stage in dict.fromkeys(["pending_payment", status]):
                    journal.record(item, OrderResult(stage, order_id="TEST-A", evidence={"matched": True}))
                journal.record(item, OrderResult(observation))
                before = journal.history_detail(item.intent_id)
                with self.assertRaises(ValueError):
                    journal.dismiss(item.intent_id, before["summary"]["order_revision"])
                self.assertEqual(journal.history_detail(item.intent_id), before)
                self.assertEqual(journal.pending()["result"]["order_id"], "TEST-A")
                self.assertEqual(before["summary"]["official_status"], status)
                self.assertFalse(before["summary"]["can_dismiss"])

    def test_bound_order_on_ready_form_is_only_reconciled(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        self.journal.record(original, OrderResult("pending_payment", order_id="E1", evidence={"matched": True}))
        page = Mock()
        page.snapshot.return_value = {"formReady": True}
        page.result.return_value = page.reconcile.return_value = OrderResult("unknown")
        self.resume(page)
        page.regular.assert_not_called()
        page.result.assert_called_once_with(original, submitted=True, known_id="E1")
        page.reconcile.assert_not_called()

    def test_expired_resume_only_reconciles_submitted_waitlist(self):
        original = intent("alternate")
        self.journal.begin("first", original, {**CONFIG, "auto_stop_at": "2026-09-09T10:00:00+08:00"})
        self.journal.mark("first", "alternate_submit", original.intent_id)
        page = Mock()
        page.snapshot.return_value = {"formReady": True}
        page.result.return_value = page.reconcile.return_value = OrderResult("unknown")
        with patch("railwatch_bridge.time.time", return_value=2_000_000_000):
            self.resume(page)
        page.wait_result.assert_not_called()
        page.alternate.assert_not_called()
        page.reconcile.assert_not_called()
        page.result.assert_called_once()

    def test_cancelled_resume_releases_orphan_for_review(self):
        original = intent("alternate")
        self.journal.begin("first", original, CONFIG)
        page = Mock()
        page.snapshot.return_value = {"formReady": True}
        page.result.return_value = OrderResult("unknown")
        page.alternate.side_effect = TaskCancelled()
        self.resume(page)
        self.assertEqual(self.journal.pending()["result"]["status"], "unknown")
        page.alternate.assert_not_called()
        self.journal.dismiss(original.intent_id, self.journal.pending()["order_revision"])

    def test_resume_cannot_bind_unfinished_choices_or_change_windows(self):
        from railwatch_alternate_plan import AlternateChoice
        cfg = {**CONFIG, "alternate_mode": "multiple", "_alternate_dates": [CONFIG["date"], "2026-09-11"],
               "alternate_accept_new_trains": True, "alternate_new_train_windows": [
                   {"date": day, "start_hour": 8, "end_hour": 22} for day in (CONFIG["date"], "2026-09-11")]}
        original = OrderIntent.from_config(cfg, "G101", "二等座", "alternate")
        self.journal.begin("first", original, cfg)
        self.journal.record(original, OrderResult("verification"))
        first = AlternateChoice.from_intent(original)
        selected = replace(original, choices=(first, replace(first, train_code="G102")))
        self.assertTrue(self.journal.claim_resume("owner", original.intent_id))
        try:
            with self.assertRaises(RuntimeError):
                OrderJournal(self.path).bind_alternatives(selected.for_choice_dates())
        finally:
            self.journal.release_resume("owner", original.intent_id)
        page = OrderPage(Mock())
        page.snapshot = Mock(return_value={"formReady": True, "details": [{}]})
        page._wait_people_result = Mock(return_value=OrderResult("verification", "已绑定组合"))
        with patch("railwatch_alternate_editor.AlternateEditor") as editor, \
                patch("railwatch_bridge.time.time", return_value=1_788_912_000):  # 2026-09-09 Beijing
            editor.return_value.populate.return_value = selected
            self.resume(page)
        editor.assert_not_called()
        saved = self.journal.pending()
        self.assertEqual(OrderIntent.from_dict(saved["intent"]), original)
        self.assertFalse(saved["can_dismiss"])
        self.assertFalse(self.journal.submission_started(original.intent_id))

    def test_order_snapshot_excludes_runtime_maintenance_preference(self):
        working_config = {**CONFIG, "maintenance_sleep": True}
        self.journal.begin("first", intent(), working_config)
        self.assertEqual(self.journal.pending()["config"], CONFIG)
        self.assertTrue(working_config["maintenance_sleep"])

    def test_unknown_sold_out_keeps_ownership_and_verified_rejection_releases_it(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        self.journal.record(original, OrderResult("sold_out"))
        self.assertIsNotNone(self.journal.pending())
        self.journal.record(original, OrderResult("sold_out", no_order=True))
        self.assertIsNotNone(self.journal.pending())
        self.journal.dismiss(original.intent_id, self.journal.pending()["order_revision"])
        fresh = intent()
        self.journal.begin("second", fresh, CONFIG)
        self.journal.record(fresh, precheck_failure("余票不足", sold_out=True))
        self.assertIsNone(self.journal.pending())

    def test_journal_rejects_unproven_success_and_preserves_known_order_during_verification(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        for result in [OrderResult("fulfilled"), OrderResult("pending_payment", order_id="E123456"), OrderResult("not_submitted")]:
            self.assertEqual(self.journal.record(original, result).status, "unknown")
            self.assertIsNotNone(self.journal.pending())
        self.journal.record(original, OrderResult("pending_payment", order_id="E123456", evidence={"matched": True}))
        self.assertEqual(self.journal.record(original, OrderResult("verification")).order_id, "E123456")
        result = self.journal.record(original, OrderResult("not_submitted", no_order=True))
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))

    def test_submit_marker_cannot_be_replayed_or_stolen_from_resume_owner(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        self.journal.claim_resume("resume", original.intent_id)
        self.addCleanup(self.journal.release_resume, "resume", original.intent_id)
        with self.assertRaises(RuntimeError): self.journal.mark("first", "regular_submit", original.intent_id)
        with self.assertRaises(RuntimeError): self.journal.mark("resume", "regular_submit", original.intent_id)

    def test_atomic_claim_across_connections_and_resume(self):
        other = OrderJournal(self.path)
        original = intent()
        self.journal.begin("first", original, CONFIG)
        self.assertTrue(self.journal.claim_resume("resume", original.intent_id))
        self.assertFalse(other.claim_resume("other", original.intent_id))
        self.journal.release_resume("resume", original.intent_id)
        with self.assertRaises(RuntimeError): self.journal.mark("first", "regular_submit", original.intent_id)
        self.assertTrue(other.claim_resume("other", original.intent_id))
        other.release_resume("other", original.intent_id)

    def test_only_one_concurrent_submission(self):
        barrier = threading.Barrier(2)
        successes = []
        def begin():
            barrier.wait()
            try:
                OrderJournal(self.path).begin("race", intent(), CONFIG)
                successes.append(True)
            except RuntimeError: pass
        threads = [threading.Thread(target=begin) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(len(successes), 1)

    def test_query_telemetry_is_batched_and_bounded_without_pruning_order_evidence(self):
        journal = OrderJournal(self.path, telemetry_batch_size=3, telemetry_limit=4)
        journal.record_telemetry("run", "query_click")
        journal.record_telemetry("run", "query_result")
        with journal.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM order_events").fetchone()[0], 0)
        for index in range(5):
            journal.record_telemetry("run", "query_click", detail={"index": index})
        journal.flush_telemetry()
        journal.mark("run", "verification")
        with journal.connection() as db:
            telemetry = db.execute(
                "SELECT COUNT(*) FROM order_events WHERE stage IN ('query_click','query_result')"
            ).fetchone()[0]
            evidence = db.execute(
                "SELECT COUNT(*) FROM order_events WHERE stage='verification'"
            ).fetchone()[0]
        self.assertEqual(telemetry, 4)
        self.assertEqual(evidence, 1)

    def test_telemetry_write_failure_does_not_interrupt_the_query_path(self):
        journal = OrderJournal(self.path, telemetry_batch_size=1)
        with patch.object(journal, "flush_telemetry", side_effect=sqlite3.OperationalError("busy")) as flush:
            # Recording never writes, so a query click cannot wait for the disk.
            self.assertTrue(journal.record_telemetry("run", "query_click"))
            flush.assert_not_called()
            with self.assertRaises(sqlite3.OperationalError):
                journal.flush_due_telemetry()
            journal.mark("run", "verification")
        with journal.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM order_events WHERE stage='verification'").fetchone()[0], 1)

    def count_connections(self, journal):
        opened = []
        original = journal.connection
        def counted():
            opened.append(True)
            return original()
        journal.connection = counted
        return opened

    def stages(self, journal):
        with journal.connection() as db:
            return [row[0] for row in db.execute("SELECT stage FROM order_events ORDER BY sequence")]

    def test_hit_claim_and_buffered_telemetry_share_one_commit_in_order(self):
        journal = OrderJournal(self.path)
        journal.record_telemetry("run", "query_click")
        journal.record_telemetry("run", "query_timing")
        claimed = intent()
        opened = self.count_connections(journal)
        journal.begin("run", claimed, CONFIG, "inventory_found")
        self.assertEqual(len(opened), 1)
        self.assertEqual(self.stages(journal), ["query_click", "query_timing", "submitting", "inventory_found"])
        self.assertEqual(journal._telemetry_batch, [])
        journal.record_telemetry("run", "query_timing")
        opened.clear()
        journal.mark("run", "regular_submit", claimed.intent_id)
        self.assertEqual(len(opened), 1)
        self.assertEqual(self.stages(journal)[-2:], ["query_timing", "regular_submit"])

    def test_failed_claim_or_marker_writes_nothing_and_keeps_telemetry(self):
        journal = OrderJournal(self.path)
        first = intent()
        journal.begin("run", first, CONFIG, "inventory_found")
        before = self.stages(journal)
        journal.record_telemetry("run", "query_timing", detail={"round": 2})
        with self.assertRaises(RuntimeError):
            journal.begin("run", intent(), CONFIG, "inventory_found")
        with self.assertRaises(RuntimeError):
            journal.mark("run", "regular_submit", "missing-intent")
        self.assertEqual(self.stages(journal), before)
        with journal.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
        self.assertEqual([event[2] for event in journal._telemetry_batch], ["query_timing"])

    def test_telemetry_insert_failure_keeps_buffer_and_still_commits_marker(self):
        journal = OrderJournal(self.path)
        journal.record_telemetry("run", "query_timing")
        poison = ("run", "", "query_timing", 1.0, 1.0, object())  # Cannot be bound by SQLite.
        journal._telemetry_batch.append(poison)
        journal.mark("run", "verification")
        self.assertEqual(self.stages(journal), ["verification"])
        self.assertEqual(len(journal._telemetry_batch), 2)
        journal._telemetry_batch.remove(poison)
        self.assertEqual(journal.flush_telemetry(), 1)
        self.assertEqual(self.stages(journal), ["verification", "query_timing"])

    def test_due_flush_waits_for_a_full_batch(self):
        journal = OrderJournal(self.path, telemetry_batch_size=3)
        for _ in range(2):
            journal.record_telemetry("run", "query_click")
        self.assertEqual(journal.flush_due_telemetry(), 0)
        journal.record_telemetry("run", "query_result")
        self.assertEqual(journal.flush_due_telemetry(), 3)
        self.assertEqual(self.stages(journal), ["query_click", "query_click", "query_result"])

    def test_bridge_restores_pending_state_without_browser_or_order_replay(self):
        original = intent("alternate")
        self.journal.begin("first", original, CONFIG)
        self.journal.record(original, OrderResult("pending_payment", order_id="E123456", evidence={"matched": True}))
        bridge = RailWatchBridge(self.temp.name)
        self.assertIsNone(bridge.driver)
        self.assertTrue(bridge.state.order["recovery_required"])
        self.assertEqual(bridge.state.order["stage"], "alternate_pending_payment")
        with self.assertRaises(RuntimeError): bridge.start_monitor(CONFIG, confirmed=True)

    def test_restart_reconciles_existing_pending_order_without_submitting_again(self):
        original = intent()
        self.journal.begin("first", original, CONFIG)
        self.journal.mark("first", "regular_submit", original.intent_id)
        bridge = RailWatchBridge(self.temp.name)
        bridge.driver = Mock()
        bridge._task = task = MonitorTask(CONFIG)
        page = Mock()
        page.result.return_value = OrderResult("pending_payment", order_id="E123456", evidence={"matched": True})
        with patch.object(bridge, "_ensure_driver", return_value=Mock()), patch.object(bridge, "_start_monitor_heartbeat"), patch.object(bridge, "_observe_order_legacy"), patch.object(bridge, "_notify_async"), patch("railwatch_bridge.guard_browser", return_value=nullcontext()), patch("railwatch_bridge.OrderPage", return_value=page):
            bridge._resume_order_worker(task, self.journal.pending())
        page.regular.assert_not_called()
        page.alternate.assert_not_called()
        self.assertEqual(bridge.state.order["order_id"], "E123456")


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = OrderJournal(Path(self.temp.name) / "orders.sqlite3")
        self.events, self.humans = [], []
        self.monitor = TicketMonitor(Mock(), CONFIG, log_callback=lambda _: None,
                                     order_journal=self.journal, run_id="test", on_order=lambda *args: self.events.append(args),
                                     human_action_callback=self.humans.append)
        self.monitor.execution_allowed = lambda kind: True
        self.hit = ("G101", "二等座", "有", Mock(), Mock(), "book")

    def test_waitlist_lookup_exception_leaves_dismissible_result(self):
        self.monitor.alternate_flow.find_alternate_button = Mock(side_effect=RuntimeError("定位失败"))
        self.assertTrue(self.monitor._execute_order((*self.hit[:-1], "alternate")))
        pending = self.journal.pending()
        self.assertEqual(pending["result"]["status"], "unknown")
        self.journal.dismiss(pending["intent"]["intent_id"], pending["order_revision"])
        self.assertIsNone(self.journal.pending())

    def test_cancelled_waitlist_click_records_unknown_before_propagating(self):
        button = Mock()
        button.click.side_effect = TaskCancelled()
        self.monitor.alternate_flow.find_alternate_button = Mock(return_value=button)
        with self.assertRaises(TaskCancelled):
            self.monitor._execute_order((*self.hit[:-1], "alternate"))
        self.assertEqual(self.journal.pending()["result"]["status"], "unknown")
        self.assertEqual(self.events[-1][1].status, "unknown")

    def test_deadline_before_intent_blocks_booking(self):
        self.monitor._auto_stop_ts = 100
        self.monitor.notify = Mock()
        self.monitor.submit_flow.try_auto_submit = Mock(return_value=OrderResult("unknown"))
        with patch("gui_12306_0.time.time", return_value=100):
            self.assertTrue(self.monitor._execute_order(self.hit))
        self.monitor.submit_flow.try_auto_submit.assert_not_called()
        self.assertEqual(self.journal.run_events("test"), [])

    def test_deadline_during_order_blocks_next_click(self):
        for stage in ("submitting", "regular_submit", "regular_confirm_attempt"):
            with self.subTest(stage=stage):
                now = [99]
                journal = OrderJournal(Path(self.temp.name) / f"{stage}.sqlite3")
                monitor = TicketMonitor(Mock(), CONFIG, order_journal=journal, run_id=stage,
                                        log_callback=Mock(), notify_callback=Mock(), human_action_callback=Mock())
                monitor.execution_allowed = lambda kind: True
                monitor._auto_stop_ts = 100
                monitor.row_parser.selected_route = Mock(return_value=None)
                def expire(marker):
                    if marker == stage:
                        now[0] = 100
                def advance(marker, detail=None):
                    monitor._mark(marker, detail)
                    expire(marker)
                monitor.on_order = lambda _, result: expire(result.status)
                page = monitor.order_page
                page.mark = advance
                page._regular_prompt_matches = Mock(return_value=True)
                page.snapshot = lambda: {"formReady": True}
                page.wait_people = page.prepare_people = page.select_regular_seats = page.verify_form = lambda _: True
                page._post_submit = Mock(return_value=OrderResult("unknown"))
                book, submit, confirm = Mock(), Mock(), Mock()
                page.button = lambda selectors: submit if selectors == ("#submitOrder_id",) else confirm
                with patch("gui_12306_0.time.time", side_effect=lambda: now[0]):
                    monitor._execute_order((*self.hit[:4], book, "book"))
                self.assertEqual((book.click.called, submit.click.called, confirm.click.called),
                                 (stage != "submitting", stage == "regular_confirm_attempt", False))
                if stage != "submitting":
                    self.assertEqual(journal.pending()["result"]["status"], "unknown")

    def test_order_uses_selected_row_stations_and_preserves_query_config(self):
        self.monitor.row_parser.selected_route = Mock(return_value=('北京丰台', '上海虹桥'))
        self.monitor.submit_flow.try_auto_submit = Mock(return_value=OrderResult('unknown'))
        self.monitor._execute_order(self.hit)
        pending = self.journal.pending()
        self.assertEqual((pending['intent']['from_station'], pending['intent']['to_station']), ('北京丰台', '上海虹桥'))
        self.assertEqual(pending['config']['from_station_cn'], '北京')
        self.assertEqual(self.monitor.submit_flow.try_auto_submit.call_args.kwargs['intent'].to_station, '上海虹桥')

    def test_post_submit_sold_out_cannot_navigate_or_enable_fallback(self):
        self.monitor.submit_flow.try_auto_submit = Mock(
            return_value=OrderResult("unknown", "官方提示余票不足"))
        self.monitor.order_page.reconcile = Mock(return_value=OrderResult("unknown"))
        self.assertTrue(self.monitor._execute_order(self.hit))
        self.assertIs(self.monitor.order_page.reconcile.call_args.kwargs["navigate"], False)
        self.assertFalse(self.monitor._prefer_alternate)
        self.assertIsNotNone(self.journal.pending())

    def test_regular_rejection_routes_to_houbu_without_sleep(self):
        self.monitor.submit_flow.try_auto_submit = Mock(return_value=precheck_failure("余票不足", sold_out=True))
        self.monitor._sleep = Mock()
        self.assertFalse(self.monitor._execute_order(self.hit))
        self.assertTrue(self.monitor._prefer_alternate)
        self.assertTrue(self.monitor._needs_navigation)
        self.monitor._sleep.assert_not_called()
        self.assertIsNone(self.journal.pending())
        self.monitor.travel_dates = ["2026-09-10", "2026-09-11"]
        self.monitor._apply_loop_date(2)
        self.assertEqual(self.monitor.current_loop_date, "2026-09-10")

    def test_unknown_submission_stops_and_retains_intent_without_houbu(self):
        self.monitor.submit_flow.try_auto_submit = Mock(return_value=OrderResult("unknown"))
        self.monitor.alternate_flow.try_alternate_order = Mock()
        self.assertTrue(self.monitor._execute_order(self.hit))
        self.monitor.alternate_flow.try_alternate_order.assert_not_called()
        self.assertIsNotNone(self.journal.pending())
        self.assertEqual(len(self.humans), 1)

    def test_legacy_none_is_unknown_not_success(self):
        self.monitor.submit_flow.try_auto_submit = Mock(return_value=None)
        self.monitor._execute_order(self.hit)
        self.assertEqual(self.events[-1][1].status, "unknown")

    def test_failed_result_persistence_stops_on_current_page_and_retains_intent(self):
        self.monitor.submit_flow.try_auto_submit = Mock(return_value=OrderResult("unknown"))
        with patch.object(self.journal, "record", side_effect=OSError("disk full")):
            self.assertTrue(self.monitor._execute_order(self.hit))
        self.assertIsNotNone(self.journal.pending())
        self.monitor.driver.get.assert_not_called()

    def test_all_rows_checked_then_user_priority_applied(self):
        rows = [Mock(text="G102 北京 上海"), Mock(text="G101 北京 上海")]
        self.monitor.driver.find_element.return_value.find_elements.return_value = rows
        self.monitor._find_book_button = lambda row: row
        self.monitor._find_alternate_button = lambda row, seat: row
        self.monitor._get_seat_value = lambda row, *args: "无" if row is rows[0] else "有"
        self.monitor.row_parser.snapshot_rows = lambda seats: [
            {"train":row.text.split()[0], "element":row, "seats":{"二等座":self.monitor._get_seat_value(row)}} for row in rows]
        self.assertEqual(self.monitor._find_hit_row({})[0], "G101")
        self.monitor._get_seat_value = lambda *args: "有"
        self.assertEqual(self.monitor._find_hit_row({})[0], "G101")
        self.monitor._get_seat_value = lambda *args: "无"
        hit = self.monitor._find_hit_row({})
        self.assertEqual((hit[0], hit[-1]), ("G101", "alternate"))

    def test_failed_final_submit_reconciles_before_fallback(self):
        self.monitor.submit_flow.try_auto_submit = Mock(return_value=OrderResult("unknown", "官方提示余票不足"))
        self.monitor.order_page.reconcile = Mock(return_value=OrderResult("pending_payment", order_id="E123456", evidence={"matched": True}))
        self.assertTrue(self.monitor._execute_order(self.hit))
        self.assertFalse(self.monitor._prefer_alternate)
        self.assertEqual(self.journal.pending()["result"]["order_id"], "E123456")


class ScheduleTests(unittest.TestCase):
    def test_legacy_preparation_settings_and_http_offset_do_not_advance_query_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = RailWatchBridge(tmp)
            try:
                bridge.server_time_sync = Mock()
                bridge.server_time_sync.offset_seconds = 5
                bridge.server_time_sync.server_timestamp.return_value = 1000
                bridge._wait_for_target_timestamp = Mock(return_value=True)
                for prepare in (0, 2, 30):
                    config = {"_target_timestamp": 1000, "prepare_time": prepare, "prewarm_lead_seconds": 120}
                    self.assertTrue(bridge._wait_for_target_time(config))
                    bridge._wait_for_target_timestamp.assert_called_with(1000, config)
                bridge.server_time_sync.sync.assert_not_called()
            finally:
                bridge.notification_service.close()

    def test_hot_clock_never_syncs_or_applies_http_offset(self):
        clock = ServerTimeSync()
        clock._offset_seconds = 180
        clock.sync = Mock(side_effect=AssertionError("network in hot path"))
        with patch("railwatch_time.time.time", return_value=100):
            self.assertEqual(clock.server_timestamp(), 100)
        clock.sync.assert_not_called()

    def test_explicit_beijing_sale_time_required(self):
        for config in [{"target_time": "08:00:00"}, {"sale_at": "2026-09-10T08:00:00"}, {"sale_at": "2026-09-10T08:00:00Z"}]:
            with self.assertRaises(ValueError): resolve_sale_timestamp(config)
        self.assertGreater(resolve_sale_timestamp({"sale_at": "2026-09-10T08:00:00+08:00"}), 0)

    def test_freeze_window_has_no_navigation_or_network_and_stops_on_clock_jump(self):
        for jump in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                bridge = RailWatchBridge(tmp)
                bridge._task = MonitorTask({})
                bridge._send_keep_alive = Mock()
                bridge._prewarm_query_page = Mock()
                wall, mono = [100.0], [100.0]
                def wait(seconds):
                    wall[0] += seconds + (2 if jump else 0)
                    mono[0] += seconds
                bridge._task.cancel.wait = wait
                with patch("railwatch_bridge.time.time", lambda: wall[0]), patch("railwatch_bridge.time.monotonic", lambda: mono[0]):
                    self.assertEqual(bridge._wait_for_target_timestamp(101, {"keep_alive": True}), not jump)
                bridge._send_keep_alive.assert_not_called()
                bridge._prewarm_query_page.assert_not_called()

    def test_resume_and_user_stop_cancel_wait_without_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = RailWatchBridge(tmp)
            bridge._task = MonitorTask({})
            bridge._notify_async = Mock()
            bridge.system_resumed()
            self.assertTrue(bridge._task.cancel.is_set())
            self.assertFalse(bridge._wait_for_target_timestamp(10**12, {}))


class OrderResultWaitingTests(unittest.TestCase):
    def setUp(self):
        self.elapsed = 0.0
        self.logs = []
        self.page = OrderPage(Mock(), wait=self.advance, log=self.logs.append)
        self.page.submission_allowed = lambda: True
        clock = patch("railwatch_order_page.time.monotonic", lambda: self.elapsed)
        clock.start()
        self.addCleanup(clock.stop)

    def advance(self, seconds):
        self.elapsed += seconds

    def test_slow_payment_page_without_recognized_progress_gets_sixty_seconds(self):
        self.page.snapshot = lambda: snapshot() if self.elapsed >= 45 else snapshot(orders=[])
        self.page.reconcile = Mock()
        result = self.page._post_submit(intent(), True)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.elapsed, 45)
        self.page.reconcile.assert_not_called()

    def test_delivered_confirmation_temporary_error_recovers_once_through_long_queue(self):
        for message in ('提示 系统忙，请稍后再试！ 确定', '网络超时，请重试'):
            with self.subTest(message=message):
                self.elapsed = 0
                navigated = [False]
                def read():
                    if not navigated[0]:
                        return snapshot(orders=[], dialogs=[message])
                    if self.elapsed < 75:
                        return snapshot(orders=[], processing=True)
                    return snapshot() if self.elapsed >= 95 else snapshot(orders=[])
                self.page.snapshot = read
                self.page.driver.get = Mock(side_effect=lambda url: navigated.__setitem__(0, True))
                self.page.mark = Mock()
                result = self.page._post_submit(intent(), True)
                self.assertEqual((result.status, result.order_id), ('pending_payment', 'E123456'))
                self.assertEqual(self.elapsed, 95)
                self.page.driver.get.assert_called_once_with('https://kyfw.12306.cn/otn/view/train_order.html')
                self.page.mark.assert_called_once_with('regular_auto_reconcile')

    def test_temporary_error_without_delivery_receipt_never_auto_recovers(self):
        self.page.snapshot = lambda: snapshot(orders=[], dialogs=['系统忙，请稍后再试！'])
        result = self.page._post_submit(intent(), False)
        self.assertEqual(result.status, 'verification')
        self.page.driver.get.assert_not_called()

    def test_login_captcha_limits_and_mixed_errors_keep_human_handling(self):
        for changes in (
                {'dialogs': ['操作过快，请稍后再试']},
                {'dialogs': ['系统忙，请稍后再试！'], 'verification': True},
                {'dialogs': ['系统忙，请稍后再试！', '请完成验证码']},
                {'dialogs': ['请重新登录']},
                {'dialogs': ['网络异常，请联系工作人员']},
                {'dialogs': ['排队失败，请稍后再试'], 'queueFailed': True}):
            with self.subTest(changes=changes):
                self.page.snapshot = lambda: snapshot(orders=[], **changes)
                self.assertEqual(self.page._post_submit(intent(), True).status, 'verification')
                self.page.driver.get.assert_not_called()

    def test_automatic_recovery_does_not_loop_on_another_temporary_error(self):
        self.page.snapshot = lambda: snapshot(orders=[], dialogs=['系统忙，请稍后再试！'])
        self.assertEqual(self.page._post_submit(intent(), True).status, 'verification')
        self.page.driver.get.assert_called_once()

    def test_captcha_appearing_at_recovery_navigation_stays_on_page(self):
        error = snapshot(orders=[], dialogs=['系统忙，请稍后再试！'])
        captcha = snapshot(orders=[], dialogs=['请输入验证码'], verification=True)
        self.page.snapshot = Mock(side_effect=[error, error, captcha])
        self.assertEqual(self.page._post_submit(intent(), True).status, 'verification')
        self.page.driver.get.assert_not_called()

    def test_stopped_temporary_error_does_not_navigate(self):
        self.page.snapshot = lambda: snapshot(orders=[], dialogs=['系统忙，请稍后再试！'])
        self.page.stop = lambda: True
        self.page._post_submit(intent(), True)
        self.page.driver.get.assert_not_called()

    def test_official_queue_outlives_timeout_then_payment_page_gets_fresh_grace(self):
        def read():
            if self.elapsed < 120:
                return snapshot(orders=[], processing=True, confirmation=True)
            return snapshot() if self.elapsed >= 150 else snapshot(orders=[])
        self.page.snapshot = read
        self.page.reconcile = Mock()
        result = self.page._post_submit(intent(), True)
        self.assertEqual(result.status, "pending_payment")
        self.assertEqual(self.elapsed, 150)
        self.assertEqual(len(self.logs), 4)
        self.page.reconcile.assert_not_called()

    def test_alternate_submission_waits_for_delayed_order_without_repeating_clicks(self):
        selected = intent("alternate")
        submitted = [False]
        def read():
            if not submitted[0]:
                return snapshot(orders=[], details=[{}])
            if self.elapsed < 90:
                return snapshot(orders=[], processing=True)
            value = snapshot()
            value["orders"][0]["kind"] = "alternate"
            return value
        self.page.snapshot = read
        self.page.prepare_people = Mock(return_value=True)
        self.page.set_deadline = Mock(return_value=True)
        self.page.verify_form = Mock(return_value=True)
        submit, candidate = Mock(), Mock()
        submit.click.side_effect = lambda: submitted.__setitem__(0, True)
        self.page.button = Mock(return_value=submit)
        result = self.page.alternate(candidate, selected)
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertEqual(self.elapsed, 90)
        candidate.click.assert_called_once()
        submit.click.assert_called_once()
        self.page.driver.get.assert_not_called()

    def test_alternate_submission_does_not_read_an_unconfirmed_tab_after_cleanup_failure(self):
        from selenium.common.exceptions import InvalidSessionIdException
        from railwatch_task import BrowserTabRestoreError, restore_browser_tab

        session_error = InvalidSessionIdException("browser session closed")
        primary = ValueError("failed while reading the order")
        cleanup_driver = Mock()
        cleanup_driver.execute.side_effect = session_error
        restore_browser_tab(cleanup_driver, "original", None, primary_error=primary)

        cases = (
            (BrowserTabRestoreError("restore failed"), "未能恢复原订单标签页"),
            (session_error, "受控浏览器会话已失效"),
            (primary, "受控浏览器会话已失效"),
        )
        for error, message in cases:
            with self.subTest(error=type(error).__name__):
                self.page.snapshot = lambda: snapshot(orders=[], details=[{}])
                self.page.prepare_people = Mock(return_value=True)
                self.page.set_deadline = Mock(return_value=True)
                self.page.verify_form = Mock(return_value=True)
                self.page.button = Mock(return_value=Mock())
                self.page.wait_result = Mock(side_effect=error)
                self.page.result = Mock()

                result = self.page.alternate(None, intent("alternate"))

                self.assertEqual(result.status, "unknown")
                self.assertIn(message, result.reason)
                self.assertFalse(result.no_order)
                self.assertFalse(result.can_fallback)
                self.page.button.return_value.click.assert_called_once()
                self.page.result.assert_not_called()
                self.page.driver.get.assert_not_called()

    def test_alternate_session_loss_before_submission_requires_browser_reopen_without_rereading(self):
        from selenium.common.exceptions import InvalidSessionIdException

        candidate = Mock()
        candidate.click.side_effect = InvalidSessionIdException("browser session closed")
        self.page.result = Mock()
        self.page.wait_result = Mock()

        result = self.page.alternate(candidate, intent("alternate"))

        self.assertEqual(result.status, "verification")
        self.assertIn("尚未点击提交", result.reason)
        self.page.result.assert_not_called()
        self.page.wait_result.assert_not_called()

    def test_unrecognized_page_times_out_without_authorizing_fallback(self):
        for kind in ("regular", "alternate"):
            with self.subTest(kind=kind):
                self.elapsed = 0
                self.page.snapshot = lambda: snapshot(orders=[])
                result = self.page.wait_result(intent(kind))
                self.assertEqual(self.elapsed, 60)
                self.assertEqual(result.status, "unknown")
                self.assertFalse(result.can_fallback)
                self.assertFalse(result.no_order)
                self.page.driver.get.assert_not_called()

    def test_disappeared_queue_does_not_wait_forever_on_an_unrecognized_page(self):
        self.page.snapshot = lambda: snapshot(orders=[], processing=self.elapsed < 30)
        result = self.page.wait_result(intent())
        self.assertEqual(result.status, "unknown")
        self.assertGreaterEqual(self.elapsed, 89)
        self.assertLessEqual(self.elapsed, 90)

    def test_stop_during_official_queue_preserves_page_and_order(self):
        self.page.snapshot = lambda: snapshot(orders=[], processing=True, confirmation=True)
        self.page.stop = lambda: self.elapsed >= 2
        self.page.reconcile = Mock()
        result = self.page._post_submit(intent(), True)
        self.assertEqual(result.status, "unknown")
        self.assertFalse(result.can_fallback)
        self.assertEqual(self.elapsed, 2)
        self.page.reconcile.assert_not_called()

    def test_verification_interrupts_queue_wait_immediately(self):
        self.page.snapshot = lambda: snapshot(orders=[], processing=True,
                                             verification=self.elapsed >= 3)
        result = self.page.wait_result(intent())
        self.assertEqual(result.status, "verification")
        self.assertEqual(self.elapsed, 3)

    def test_queue_does_not_hide_matched_terminal_order(self):
        for state, expected in (("待支付", "pending_payment"), ("支付超时", "expired"),
                                ("已取消", "cancelled")):
            with self.subTest(state=state):
                self.page.snapshot = lambda: snapshot(state, processing=True)
                result = self.page.wait_result(intent(), known_id="E123456")
                self.assertEqual(result.status, expected)
                self.assertEqual(self.elapsed, 0)

    def test_manual_recovery_waits_for_delayed_queue_and_then_binds_order(self):
        def read():
            if not self.page.driver.get.called:
                return snapshot(orders=[], dialogs=["网络超时，请重试"])
            if self.elapsed < 8:
                return snapshot(orders=[])
            if self.elapsed < 75:
                return snapshot(orders=[], processing=True)
            return snapshot() if self.elapsed >= 95 else snapshot(orders=[])
        self.page.snapshot = read
        result = self.page.reconcile(intent(), navigate=True)
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertEqual(self.elapsed, 95)
        self.page.driver.get.assert_called_once_with("https://kyfw.12306.cn/otn/view/train_order.html")
        self.page.driver.execute_script.assert_not_called()

    def test_manual_recovery_on_queue_observes_without_navigation(self):
        self.page.snapshot = lambda: snapshot() if self.elapsed >= 80 else snapshot(orders=[], processing=True)
        result = self.page.reconcile(intent(), navigate=True)
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        self.assertEqual(self.elapsed, 80)
        self.page.driver.get.assert_not_called()

    def test_manual_recovery_queue_stop_keeps_ownership_without_more_navigation(self):
        self.page.snapshot = lambda: snapshot(orders=[], processing=True)
        self.page.stop = lambda: self.elapsed >= 2
        result = self.page.reconcile(intent(), navigate=True)
        self.assertEqual(result.status, "unknown")
        self.assertFalse(result.no_order)
        self.assertFalse(result.can_fallback)
        self.assertEqual(self.elapsed, 2)
        self.page.driver.get.assert_not_called()

    def test_manual_recovery_queue_failure_is_handed_off_without_resubmission(self):
        self.page.snapshot = lambda: snapshot(orders=[], processing=self.elapsed < 3,
                                             queueFailed=self.elapsed >= 3)
        result = self.page.reconcile(intent(), navigate=True)
        self.assertEqual(result.status, "verification")
        self.assertIn("排队失败", result.reason)
        self.assertFalse(result.no_order)
        self.assertEqual(self.elapsed, 3)
        self.page.driver.get.assert_not_called()

    def test_manual_recovery_unrecognized_page_still_has_bounded_wait(self):
        self.page.snapshot = lambda: snapshot(orders=[])
        result = self.page.reconcile(intent(), navigate=True)
        self.assertEqual(result.status, "unknown")
        self.assertFalse(result.no_order)
        self.assertEqual(self.elapsed, 60)
        self.page.driver.get.assert_called_once()


class PassengerListWaitTests(unittest.TestCase):
    """官方乘客列表异步渲染：等到目标姓名出现或列表稳定，停止与超时分开。"""

    def setUp(self):
        self.now = 0.0
        clock = patch("railwatch_order_page.time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.lists = lambda: {"count": 2, "complete": True}
        self.driver = Mock()
        self.driver.execute_script.side_effect = lambda *args: self.lists()
        self.page = OrderPage(self.driver, wait=self.advance, poll_interval=.05)
        self.page.submission_allowed = lambda: True
        self.page.snapshot = lambda: {"formReady": True}

    def advance(self, seconds):
        self.now += seconds

    def test_complete_list_is_ready_immediately_and_zero_timeout_skips_waiting(self):
        self.assertIs(self.page.wait_people(intent()), True)
        self.assertEqual(self.now, 0)
        self.driver.execute_script.reset_mock()
        with patch.dict("railwatch_order_page.ORDER_POLICIES", {"people_ready_timeout_seconds": 0}):
            self.assertIs(self.page.wait_people(intent()), True)
        self.driver.execute_script.assert_not_called()

    def test_stability_is_measured_in_time_not_poll_count(self):
        self.lists = lambda: {"count": 1, "complete": False}
        for interval in (.05, .2):
            with self.subTest(interval=interval):
                self.now, self.page.poll_interval = 0.0, interval
                self.assertIs(self.page.wait_people(intent()), True)
                self.assertGreaterEqual(self.now, .5)
                self.assertLess(self.now, .5 + interval + 1e-9)

    def test_growing_or_cleared_list_restarts_the_stability_window(self):
        self.lists = lambda: {"count": 1 if self.now < .3 else 0 if self.now < .4 else 2, "complete": False}
        self.assertIs(self.page.wait_people(intent()), True)
        self.assertGreaterEqual(self.now, .9)

    def test_timeout_and_stop_are_reported_separately_before_any_click(self):
        self.lists = lambda: {"count": 0, "complete": False}
        self.assertIs(self.page.wait_people(intent()), False)
        self.assertGreaterEqual(self.now, 10)
        for stop_at, status, reason in ((None, "verification", "尚未提交订单：官方乘客列表未加载完成"),
                                        (1.0, "not_submitted", "已停止，尚未点击提交订单")):
            with self.subTest(status=status):
                self.now = 0.0
                self.page.stop = (lambda: False) if stop_at is None else (lambda: self.now >= stop_at)
                self.page.snapshot = lambda: {"formReady": True}
                self.page.prepare_people = Mock()
                result = self.page.regular(Mock(), intent())
                self.assertEqual(result.status, status)
                self.assertIn(reason, result.reason)
                self.page.prepare_people.assert_not_called()

    def test_regular_and_alternate_wait_before_selecting_passengers(self):
        for kind, snap in (("regular", {"formReady": True}), ("alternate", {"details": [{}]})):
            with self.subTest(kind=kind):
                calls = []
                self.page.snapshot = lambda: snap
                self.page.wait_people = lambda target: calls.append("wait") or True
                self.page.prepare_people = lambda target: calls.append("prepare") or False
                result = getattr(self.page, kind)(None, intent(kind))
                self.assertEqual(result.status, "verification")
                self.assertEqual(calls, ["wait", "prepare"])

    def test_page_interruptions_stop_the_wait_even_before_the_list_arrives(self):
        cases = [({"verification": True}, "verification"),
                 ({"url": "https://kyfw.12306.cn/otn/login/init"}, "verification"),
                 ({"dialogs": ["请完成人脸核验"]}, "verification"),
                 ({"dialogs": ["操作过快，请稍后再试"]}, "verification"),
                 ({"dialogs": ["未识别的官方提示"]}, "verification"),
                 ({"dialogs": ["余票不足"]}, "sold_out"),
                 ({"processing": True}, "unknown")]
        for kind in ("regular", "alternate"):
            for changes, expected in cases:
                for list_arrives in (False, True):
                    with self.subTest(kind=kind, changes=changes, list_arrives=list_arrives):
                        self.now = 0.0
                        self.page.snapshot = lambda: {"formReady": True, "details": [{}],
                                                       **(changes if self.now >= .2 else {})}
                        self.lists = lambda: {"count": int(list_arrives and self.now >= .2),
                                              "complete": list_arrives and self.now >= .2}
                        self.page.prepare_people = Mock(return_value=False)
                        result = getattr(self.page, kind)(None, intent(kind))
                        self.assertEqual(result.status, expected)
                        self.page.prepare_people.assert_not_called()
                        self.assertLess(self.now, .3)

    def test_ready_list_is_rechecked_before_any_form_action(self):
        for kind in ("regular", "alternate"):
            for after_wait, expected in (({"verification": True}, "verification"), ({}, "unknown")):
                with self.subTest(kind=kind, after_wait=after_wait):
                    self.page.snapshot = lambda: {"formReady": True, "details": [{}]}
                    def wait_people(target):
                        self.page.snapshot = lambda: after_wait
                        return True
                    self.page.wait_people = wait_people
                    self.page.prepare_people = Mock(return_value=False)
                    result = getattr(self.page, kind)(None, intent(kind))
                    self.assertEqual(result.status, expected)
                    self.page.prepare_people.assert_not_called()

    def test_probe_errors_retry_but_a_missing_probe_falls_back_to_name_checks(self):
        answers = iter([RuntimeError("list replaced"), {"count": 2, "complete": True}])
        def probe(*args):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.driver.execute_script.side_effect = probe
        self.assertIs(self.page.wait_people(intent()), True)
        self.assertEqual(self.now, .05)
        self.driver.execute_script.side_effect = None
        self.driver.execute_script.return_value = None
        self.assertIs(self.page.wait_people(intent()), True)


class RegularConfirmationTests(unittest.TestCase):
    """提交后正常确认；停止不再点击，未知保留核对，页面不乱跳。"""

    def _page(self):
        from railwatch_order_page import OrderPage
        page = OrderPage(Mock())
        page.submission_allowed = lambda: True
        page._regular_prompt_matches = Mock(return_value=True)
        page.driver.execute_script.return_value = True
        page.snapshot = lambda: {"formReady": True}
        page.result = lambda *a, **k: OrderResult("unknown")
        page.wait_people = lambda names: True
        page.prepare_people = lambda names: True
        page.select_regular_seats = lambda target: True
        page.verify_form = lambda target: True
        page.wait_result = lambda target, submitted=True, timeout=10: OrderResult(
            "unknown", "未获得匹配的订单证据，请打开官方订单详情核对")
        return page

    def test_timing_preserves_slow_page_and_passenger_costs_without_extra_writes(self):
        page = self._page()
        elapsed = [0.0]
        events = []
        page.mark = lambda stage, detail=None: events.append((stage, detail))
        def delay(seconds):
            elapsed[0] += seconds
            self.assertFalse(any(stage == "order_timing" for stage, _ in events))
            return True
        book, submit, confirm = Mock(), Mock(), Mock()
        book.click.side_effect = lambda: delay(6)
        page.prepare_people = lambda target: delay(.5)
        page.select_regular_seats = lambda target: delay(.25)
        page.verify_form = lambda target: delay(.1)
        page.button = lambda selectors: submit if selectors == ("#submitOrder_id",) else confirm
        page.wait_result = lambda *a, **k: OrderResult("pending_payment", order_id="E123456")
        with patch("railwatch_order_page.time.monotonic", lambda: elapsed[0]):
            result = page.regular(book, intent())
        self.assertEqual(result.status, "pending_payment")
        saved = [detail for stage, detail in events if stage == "order_timing"]
        self.assertEqual(len(saved), 1)
        steps = {step["id"]: step["duration_ms"] for step in saved[0]["steps"]}
        self.assertEqual((steps["page_load"], steps["passengers"], steps["seats"], steps["readback"]),
                         (6000, 500, 250, 100))
        submit.click.assert_called_once()
        confirm.click.assert_called_once()

    def test_timing_write_failure_does_not_change_result_and_failed_readback_is_recorded(self):
        page = self._page()
        page.prepare_people = lambda target: False
        events = []
        page.mark = lambda stage, detail=None: events.append((stage, detail))
        result = page.regular(Mock(), intent())
        self.assertEqual(result.status, "verification")
        self.assertEqual([s["id"] for s in events[0][1]["steps"]], ["page_load", "people_wait", "passengers"])
        page.mark = Mock(side_effect=OSError("disk full"))
        self.assertEqual(page.regular(Mock(), intent()).status, "verification")

    def test_confirmation_drift_never_clicks(self):
        page = self._page()
        page._regular_prompt_matches.return_value = False
        state = {"dialog": False}
        page.verify_form = lambda target: not state["dialog"]
        page.wait_result = lambda target, submitted=True, timeout=10: OrderResult(
            "pending_payment", order_id="E123456", evidence={"matched": True})
        confirm = Mock()
        def button(selectors):
            if selectors == ("#qr_submit_id",):
                state["dialog"] = True
                return confirm
            submit = Mock()
            submit.click.side_effect = lambda: state.update(dialog=True)
            return submit
        page.button = button
        result = page.regular(Mock(), intent())
        confirm.click.assert_not_called()
        self.assertEqual(result.status, "verification")

    def test_delayed_dialog_after_ten_seconds_is_still_confirmed_automatically(self):
        page = self._page()
        elapsed = [0.0]
        page.wait = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
        submit, confirm = Mock(), Mock()
        page.button = lambda selectors: (submit if selectors == ("#submitOrder_id",)
                                         else confirm if elapsed[0] >= 12 else None)
        page.wait_result = Mock(return_value=OrderResult("pending_payment", order_id="E123456"))
        with patch("railwatch_order_page.time.monotonic", lambda: elapsed[0]):
            result = page.regular(Mock(), intent())
        self.assertEqual(result.status, "pending_payment")
        submit.click.assert_called_once()
        confirm.click.assert_called_once()
        self.assertGreaterEqual(elapsed[0], 12)

    def test_rejected_confirmation_click_never_reacquires_or_resubmits(self):
        from selenium.common.exceptions import ElementClickInterceptedException, StaleElementReferenceException
        for error in (ElementClickInterceptedException, StaleElementReferenceException):
            with self.subTest(error=error.__name__):
                page = self._page()
                submit, blocked, refreshed = Mock(), Mock(), Mock()
                blocked.click.side_effect = error("not dispatched")
                buttons = iter([blocked, refreshed])
                page.button = lambda selectors: (submit if selectors == ("#submitOrder_id",)
                                                 else next(buttons))
                page.wait_result = Mock(return_value=OrderResult("pending_payment", order_id="E123456"))
                result = page.regular(Mock(), intent())
                self.assertEqual(result.status, "pending_payment")
                submit.click.assert_called_once()
                blocked.click.assert_called_once()
                refreshed.click.assert_not_called()

    def test_verification_after_ambiguous_confirmation_stops_clicking(self):
        from selenium.common.exceptions import ElementClickInterceptedException
        page = self._page()
        submit, confirm = Mock(), Mock()
        def blocked():
            page.result = lambda *a, **k: OrderResult("verification", "请完成人脸核验")
            page.wait_result = page.result
            raise ElementClickInterceptedException("verification overlay")
        confirm.click.side_effect = blocked
        page.button = lambda selectors: submit if selectors == ("#submitOrder_id",) else confirm
        result = page.regular(Mock(), intent())
        self.assertEqual(result.status, "verification")
        confirm.click.assert_called_once()

    def test_confirmation_is_not_clicked_when_stop_is_requested(self):
        page = self._page()
        state = {"stopped": False}
        page.stop = lambda: state["stopped"]
        confirm = Mock()
        def button(selectors):
            if selectors == ("#qr_submit_id",):
                return confirm
            submit = Mock()
            submit.click.side_effect = lambda: state.update(stopped=True)
            return submit
        page.button = button
        # Even if a dialog is available, stop must prevent any confirmation.
        poll_results = iter([True, True, None])
        page.poll = lambda predicate, timeout=10: next(poll_results, None)
        logs = []
        page.log = logs.append
        result = page.regular(Mock(), intent())
        confirm.click.assert_not_called()
        self.assertIn("已停止后续操作", result.reason)
        self.assertEqual(result.status, "unknown")

    def test_unknown_after_confirmation_reconciles_official_order_page(self):
        page = self._page()
        page.driver.execute_script.return_value = True  # DOM receipt, not a transport acknowledgement.
        page.button = lambda selectors: Mock()
        page.snapshot = lambda: {"formReady": True}
        page.reconcile = Mock(return_value=OrderResult("pending_payment", order_id="E123456",
                                                       evidence={"matched": True}))
        result = page.regular(Mock(), intent())
        self.assertEqual((result.status, result.order_id), ("pending_payment", "E123456"))
        page.reconcile.assert_called_once()

    def test_active_official_queue_does_not_navigate_away_on_wait_timeout(self):
        page = self._page()
        page.snapshot = lambda: {"processing": True}
        page.reconcile = Mock()
        result = page._post_submit(intent(), True)
        self.assertEqual(result.status, "unknown")
        page.reconcile.assert_not_called()

    def test_pending_dialog_reports_actionable_verification_without_navigation(self):
        page = self._page()
        page.button = lambda selectors: Mock()
        page.snapshot = lambda: {"formReady": True, "confirmation": True}
        page.reconcile = Mock()
        result = page.regular(Mock(), intent())
        self.assertEqual(result.status, "verification")
        self.assertIn("确认", result.reason)
        self.assertIn("继续核对", result.reason)
        page.reconcile.assert_not_called()

    def test_missing_dialog_keeps_page_and_never_reconciles(self):
        page = self._page()
        page.button = lambda selectors: Mock() if selectors == ("#submitOrder_id",) else None
        page.reconcile = Mock()
        # ready 与回读轮询需返回真值，确认弹窗轮询返回空。
        poll_results = iter([True, True, None])
        page.poll = lambda predicate, timeout=10, ignore_stop=False: next(poll_results, None)
        result = page.regular(Mock(), intent())
        self.assertEqual(result.status, "unknown")
        page.reconcile.assert_not_called()


if __name__ == "__main__":
    unittest.main()
