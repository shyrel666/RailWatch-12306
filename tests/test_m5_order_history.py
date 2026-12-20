import json
import tempfile
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from railwatch_bridge import RailWatchBridge
from scripts.keychain_isolation import isolate_system_keychain
from pathlib import Path

from railwatch_orders import OrderIntent, OrderJournal, OrderResult


setUpModule = isolate_system_keychain


class OrderHistoryTests(unittest.TestCase):
    def test_paging_detail_and_restart_keep_official_evidence_separate(self):
        with tempfile.TemporaryDirectory() as data_dir:
            filename = str(Path(data_dir) / "orders.sqlite3")
            journal = OrderJournal(filename)
            first = OrderIntent("regular", "G101", "2026-09-24", "北京", "上海", "二等座", ("张三",))
            journal.begin("run-1", first, {})
            journal.mark("run-1", "regular_submit", first.intent_id)
            journal.record(first, OrderResult("pending_payment", order_id="E123", evidence={"matched": True}))
            journal.record(first, OrderResult("unknown", "页面暂不可读"))
            second = OrderIntent("alternate", "D21", "2026-09-25", "上海", "南京", "二等座", ("李四",))
            # A resolved first order allows another intent to start.
            with self.assertRaises(ValueError):
                journal.dismiss(first.intent_id, journal.pending()["order_revision"])
            journal.record(first, OrderResult("cancelled", order_id="E123", evidence={"matched": True}))
            journal.begin("run-2", second, {})
            journal.record(second, OrderResult("pending_payment", order_id="H123", evidence={"matched": True}))
            journal.record(second, OrderResult("active", order_id="H123", evidence={"matched": True}))
            restored = OrderJournal(filename)
            page = restored.history_page(limit=1)
            self.assertEqual(len(page["items"]), 1)
            self.assertIsNotNone(page["next_cursor"])
            older = restored.history_page(limit=1, cursor=page["next_cursor"])
            self.assertEqual(len(older["items"]), 1)
            self.assertNotEqual(page["items"][0]["intent_id"], older["items"][0]["intent_id"])
            detail = restored.history_detail(first.intent_id)
            self.assertEqual(detail["summary"]["status"], "cancelled")
            self.assertEqual(detail["summary"]["official_status"], "cancelled")
            self.assertIsNotNone(detail["summary"]["official_verified_at"])
            self.assertTrue(detail["history_complete"])
            self.assertIn("official", [event["scope"] for event in detail["events"]])
            self.assertEqual(detail["events"][-1]["message"], "订单已取消")
            self.assertNotIn("张三", json.dumps(detail, ensure_ascii=False))

    def test_wrong_archive_beyond_detail_window_blocks_new_intent(self):
        with tempfile.TemporaryDirectory() as root:
            journal = OrderJournal(Path(root) / "orders.sqlite3")
            item = OrderIntent("alternate", "G1", "2026-09-24", "北京", "上海", "二等座", ("测试",))
            journal.begin("run", item, {})
            with journal.connection() as db:
                for status in ("pending_payment", "active"):
                    journal._insert_event(db, "run", item.intent_id, "order_result", {"status": status, "official": True})
                for _ in range(502):
                    journal._insert_event(db, "run", item.intent_id, "order_result", {"status": "unknown", "official": False})
                journal._insert_event(db, "run", item.intent_id, "dismissed", {"user_confirmed": True})
                db.execute("UPDATE orders SET unresolved=0,result=?", (json.dumps(
                    OrderResult("dismissed", order_id="TEST-A", evidence={"matched": True}).payload()),))
            restored = OrderJournal(journal.filename)
            self.assertTrue(restored.history_detail(item.intent_id)["events_truncated"])
            self.assertIsNone(restored.pending())
            with self.assertRaises(RuntimeError):
                restored.begin("new", OrderIntent("regular", "G2", item.date, "北京", "上海", item.seat, item.passengers), {})

    def test_legacy_final_result_has_incomplete_timeline_and_unknown_verified_time(self):
        with tempfile.TemporaryDirectory() as data_dir:
            journal = OrderJournal(str(Path(data_dir) / "orders.sqlite3"))
            intent = OrderIntent("regular", "G1", "2026-09-24", "北京", "上海", "二等座", ("张三",))
            with journal.connection() as db:
                db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)", (intent.intent_id, "run-old",
                           json.dumps(intent.__dict__, ensure_ascii=False), "{}",
                           json.dumps(OrderResult("fulfilled", order_id="E1", evidence={"matched": True}).payload()), 0, 100.0))
            detail = journal.history_detail(intent.intent_id)
            self.assertEqual(detail["events"], [])
            self.assertFalse(detail["history_complete"])
            self.assertEqual(detail["summary"]["official_status"], "fulfilled")
            self.assertIsNone(detail["summary"]["official_verified_at"])
            self.assertIsNone(detail["summary"]["last_checked_at"])

    def test_rejects_bad_page_parameters_and_identifiers(self):
        with tempfile.TemporaryDirectory() as data_dir:
            journal = OrderJournal(str(Path(data_dir) / "orders.sqlite3"))
            for kwargs in ({"limit": 0}, {"limit": 51}, {"cursor": "not-base64"}, {"status": "bad"}):
                with self.assertRaises(ValueError):
                    journal.history_page(**kwargs)
            with self.assertRaises(ValueError):
                journal.history_detail("x' OR 1=1")


class ArchiveRiskTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bridge = RailWatchBridge(folder.name, event_callback=lambda _: None)
        self.addCleanup(self.bridge.notification_service.close)
        self.journal = self.bridge.order_journal

    def item(self):
        return OrderIntent("alternate", "G1", "2026-09-24", "北京", "上海", "二等座", ("测试",))

    def archived(self, *events, bound=True):
        item = self.item()
        key = item.intent_id
        result = OrderResult("dismissed", order_id="TEST-" + key if bound else "", evidence={"matched": bound})
        with self.journal.connection() as db:
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)",
                       (key, "old", json.dumps(asdict(item)), "{}", json.dumps(result.payload()), 0, 10.0))
            if events:
                self.journal._insert_event(db, "old", key, "submitting", {"ledger_format": 2})
            for event in events:
                if event == "alternate_submit":
                    self.journal._insert_event(db, "old", key, event)
                else:
                    self.journal._insert_event(db, "old", key, "order_result", {
                        "official": True, "status": event, **({"order_id": "TEST-" + key} if bound else {}),
                    })
            self.journal._insert_event(db, "old", key, "dismissed", {"user_confirmed": True})
        return item

    def legacy(self, kind, stages, status, *, oid="", no_order=False, travel_date="2026-09-24"):
        """1.1.1 physical rows. Its official events only carried status + official."""
        item = OrderIntent(kind, "G1", travel_date, "北京", "上海", "二等座", ("测试",))
        result = OrderResult(status, order_id=oid, no_order=no_order, evidence=(
            {"matched": True} if oid else {"no_order_basis": "before_submission"} if no_order else {}))
        with self.journal.connection() as db:
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)",
                       (item.intent_id, "old", json.dumps(asdict(item)), "{}", json.dumps(result.payload()), 0, 10))
            for step in ["submitting", *stages]:
                stage, detail = step if isinstance(step, tuple) else (step, {})
                if stage in ("pending_payment", "active", "fulfilled", "unknown", "verification", "sold_out", "not_submitted"):
                    detail = {"official": stage in ("pending_payment", "active", "fulfilled"), "status": stage, **detail}
                    stage = "order_result"
                if stage == "dismissed":
                    detail = {"user_confirmed": True}
                self.journal._insert_event(db, "old", item.intent_id, stage, detail)
        return item

    def test_111_upgrade_only_flags_actual_misarchives(self):
        j = self.journal
        def clear():
            reopened = OrderJournal(j.filename)
            self.assertEqual(reopened.history_scan, {"state": "clear", "count": 0})
            reopened.require_clear()
        paid = ["pending_payment", "fulfilled"]
        self.legacy("regular", ["prefill_submit", "prefill_form_opened", "regular_submit", *paid], "fulfilled", oid="P1")
        clear()
        self.legacy("regular", ["prefill_submit", ("prefill_official_rejected", {"kind": "sold_out"}),
                                "sold_out"], "sold_out", no_order=True)
        clear()
        self.legacy("regular", ["not_submitted"], "not_submitted", no_order=True)
        clear()
        self.legacy("regular", ["unknown", "dismissed"], "dismissed")
        clear()
        # Legacy unbound dismissed attempts (e.g. failed/timed-out submissions already dismissed in 1.1.1) auto-clear.
        self.legacy("regular", ["regular_submit", "regular_confirm_attempt", "regular_confirm_dispatched",
                                "unknown", "dismissed"], "dismissed")
        self.legacy("regular", ["prefill_submit", "regular_submit", "regular_confirm_attempt",
                                "verification", "dismissed"], "dismissed")
        self.legacy("alternate", ["alternate_submit", "verification", "dismissed"], "dismissed")
        clear()
        self.legacy("alternate", ["alternate_submit", *paid], "fulfilled", oid="H1")
        clear()
        self.legacy("regular", ["regular_submit", *paid], "fulfilled", oid="R1")
        clear()
        bad = [self.legacy("alternate", ["pending_payment", *more, "unknown", "dismissed"], "dismissed", oid=oid)
               for more, oid in [(["active"], "B1"), ([], "B2")]]
        # Exact 30-day boundary for 2026-09-24: 2026-10-24 Beijing stays blocked; 2026-10-25 Beijing clears.
        with patch("railwatch_orders.time.time", return_value=1792857599):  # 2026-10-24 23:59:59+08:00
            j = OrderJournal(j.filename)
            self.assertEqual(j.history_scan, {"state": "blocked", "count": 2})
            self.assertCountEqual([x["intent_id"] for x in j.risk_page()["items"]], [x.intent_id for x in bad])
            self.assertIsNone(j.pending())
        with patch("railwatch_orders.time.time", return_value=1792857600):  # 2026-10-25 00:00:00+08:00
            expired = OrderJournal(j.filename)
            self.assertEqual(expired.history_scan, {"state": "clear", "count": 0})
            expired.require_clear()

    def test_111_quiet_warning_had_no_receipt_but_did_not_submit(self):
        quiet = "alternate_quiet_confirm"
        self.legacy("alternate", [quiet, "verification", "dismissed"], "dismissed")
        self.legacy("alternate", [quiet, "not_submitted"], "not_submitted", no_order=True)
        self.legacy("alternate", [quiet, "alternate_submit", "verification", "dismissed"], "dismissed")
        self.legacy("alternate", [quiet, "queuing", "verification", "dismissed"], "dismissed")
        self.assertEqual(self.journal.scan_history(), {"state": "clear", "count": 0})
        # Future-dated legacy queued dismissal stays blocked until departure date passes (Probe D).
        self.legacy("alternate", [quiet, "queuing", "verification", "dismissed"], "dismissed", travel_date="2099-01-10")
        current = self.legacy("alternate", [quiet, "verification", "dismissed"], "dismissed")
        with self.journal.connection() as db:
            db.execute("UPDATE order_events SET detail=? WHERE intent_id=? AND stage='submitting'",
                       (json.dumps({"ledger_format": 2}), current.intent_id))
        self.assertEqual(self.journal.scan_history()["count"], 2)

    def test_legacy_pairs_are_ordered_scoped_and_never_override_an_explicit_marker(self):
        refused = ("prefill_click_rejected", {"kind": "StaleElementReferenceException"})
        self.legacy("regular", ["prefill_submit", refused, "not_submitted"], "not_submitted", no_order=True)
        self.legacy("alternate", ["alternate_submit", "alternate_confirm_attempt", "alternate_confirm_rejected",
                                  "pending_payment", "fulfilled"], "fulfilled", oid="H")
        self.assertEqual(self.journal.scan_history()["count"], 0)
        for steps in ([refused, "prefill_submit"], ["prefill_submit", (refused[0], {**refused[1], "marker_sequence": "0"})],
                      ["regular_submit"], ["prefill_submit"], ["queuing"], ["prefill_submit", refused, refused]):
            self.legacy("regular", [*steps, "not_submitted"], "not_submitted", no_order=True)
        self.legacy("alternate", ["pending_payment", ("fulfilled", {"order_id": "other"})], "fulfilled", oid="H")
        self.legacy("alternate", ["pending_payment", ("fulfilled", {"order_id": ""})], "fulfilled", oid="H")
        self.legacy("alternate", ["pending_payment", "fulfilled"], "fulfilled")
        self.legacy("alternate", ["pending_payment", ("fulfilled", {"observation": "fulfilled"})], "fulfilled", oid="H")
        foreign = self.legacy("regular", ["prefill_submit", refused, "not_submitted"], "not_submitted", no_order=True)
        with self.journal.connection() as db:
            db.execute("UPDATE order_events SET run_id='other' WHERE stage=? AND intent_id=?", (refused[0], foreign.intent_id))
        self.assertEqual(self.journal.scan_history()["count"], 11)

    @patch("railwatch_orders.time.time", return_value=1800000000)
    def test_expired_misarchive_needs_independent_matching_proof_and_preserves_all_rows(self, _clock):
        from scripts.review_archived_order import review_archive
        item = self.archived("pending_payment", "active")
        key = item.intent_id
        oid = "TEST-" + key
        j = self.journal
        self.assertEqual(j.scan_history()["count"], 1)
        receipt = f"""订单号：{oid}
订单状态：已取消
2026-09-24 G1 北京 上海 二等座"""
        filename = Path(j.filename)
        proof = filename.with_name("proof.txt")
        def review(text, confirmation=oid, **kw):
            proof.write_text(text, encoding="utf8")
            return review_archive(filename, key, proof, lambda: confirmation, **kw)
        for text in ("", receipt.replace(oid, oid + "0"), receipt.replace("已取消", "待支付"),
                     receipt.replace("上海", "上海南"), receipt + chr(10) + "订单状态：已过期"):
            with self.assertRaises(ValueError):
                review(text)
        with self.assertRaises(ValueError):
            review(receipt, "H2")
        with patch("railwatch_orders.time.time", return_value=1790409600), self.assertRaises(ValueError):
            review(receipt)
        def race():
            j.mark("old", "readback", key)
            return oid
        with self.assertRaises(ValueError):
            review_archive(filename, key, proof, race)
        before = j.history_detail(key)
        self.assertTrue(before["summary"]["history_risks"])
        backup = review(receipt)
        self.assertTrue(backup.is_file())
        self.assertEqual(OrderJournal(backup).history_scan["count"], 1)
        restored = OrderJournal(filename)
        self.assertEqual(restored.history_scan, {"state": "clear", "count": 0})
        after = restored.history_detail(key)
        self.assertEqual(after["events"][:-1], before["events"])
        self.assertEqual(after["summary"]["status"], "dismissed")
        self.assertEqual(after["summary"]["official_status"], "active")
        self.assertTrue(after["summary"]["archive_reviewed"])
        with self.assertRaises(ValueError):
            review(receipt)
        restored.begin("live", self.item(), {})
        live = restored.pending()
        with self.assertRaises(ValueError):
            review_archive(filename, live["intent"]["intent_id"], proof, lambda: oid)
        self.assertEqual(restored.pending(), live)
        with restored.connection() as db:
            db.execute("UPDATE order_events SET at=at+1 WHERE intent_id=? AND stage='dismissed'", (key,))
        self.assertEqual(restored.scan_history()["count"], 1)

    def test_only_preserving_update_can_exit_while_wrong_archive_stays_blocked(self):
        item = self.archived("pending_payment")
        self.assertEqual(self.journal.scan_history()["state"], "blocked")
        before = self.journal.history_detail(item.intent_id)
        self.assertFalse(self.bridge.prepare_shutdown("install")["ready"])
        with patch.object(self.bridge, "task_activity", return_value={"state": "busy", "unresolved_order": False}):
            self.assertFalse(self.bridge.prepare_shutdown("install", preserve_data=True)["ready"])
        self.assertTrue(self.bridge.prepare_shutdown("install", preserve_data=True)["ready"])
        self.bridge.cancel_shutdown()
        self.assertEqual(self.journal.history_detail(item.intent_id), before)
        with self.assertRaises(RuntimeError):
            self.journal.begin("new", self.item(), {})
        with patch("railwatch_bridge.reset_directory") as reset, self.assertRaises(RuntimeError):
            self.bridge.clear_local_data(True)
        reset.assert_not_called()

    def test_multiple_archives_recheck_one_by_version_without_replacing_live_intent(self):
        current = self.item()
        self.journal.begin("live", current, {})
        before = self.journal.pending()
        self.assertFalse(self.bridge.prepare_shutdown("install", preserve_data=True)["ready"])
        payment = self.archived("pending_payment")
        active = self.archived("pending_payment", "active")
        conflict = self.archived("pending_payment", "cancelled", "expired")
        attempt = self.archived("alternate_submit", bound=False)
        missing = self.archived(bound=False)
        unidentified = self.archived("pending_payment", bound=False)
        journal = OrderJournal(self.journal.filename)
        self.assertEqual(journal.history_scan, {"state": "blocked", "count": 6})
        self.assertEqual(journal.scan_history(), journal.history_scan)
        first = journal.risk_page(limit=2)
        items = first["items"] + journal.risk_page(cursor=first["next_cursor"])["items"]
        self.assertCountEqual([row["intent_id"] for row in items],
                              [x.intent_id for x in (payment, active, conflict, attempt, missing, unidentified)])
        self.assertFalse(any(row["can_dismiss"] for row in items))
        self.assertEqual(journal.pending(), before)
        with self.assertRaises(RuntimeError):
            journal.mark("live", "alternate_submit", current.intent_id)
        for i, item in enumerate((active, payment)):
            key = item.intent_id
            old = journal.review_target(key)
            journal.mark("old", "readback", key)
            terminal = OrderResult("cancelled", order_id="TEST-" + key, evidence={"matched": True})
            with self.assertRaisesRegex(ValueError, "ORDER_INTENT_CHANGED"):
                journal.record(item, terminal, expected_revision=old["order_revision"])
            journal.record(item, terminal, expected_revision=journal.review_target(key)["order_revision"])
            self.assertEqual(journal.history_scan["count"], 5 - i)
        target = journal.review_target(unidentified.intent_id)
        journal.record(unidentified, OrderResult("pending_payment", order_id="FAKE", evidence={"matched": True}),
                       expected_revision=target["order_revision"])
        self.assertFalse(journal.review_target(unidentified.intent_id)["result"]["order_id"])
        self.assertEqual(journal.scan_history()["count"], 4)
        self.assertEqual(journal.pending(), before)
        with journal.connection() as db:
            self.assertEqual(db.execute("SELECT intent_id FROM orders WHERE unresolved=1").fetchall(),
                             [(current.intent_id,)])

    def test_malformed_archive_has_no_actions_and_does_not_hide_other_risks(self):
        damaged = self.archived(bound=False)
        self.archived("pending_payment")
        with self.journal.connection() as db:
            db.execute("UPDATE orders SET intent='broken' WHERE intent_id=?", (damaged.intent_id,))
        self.assertEqual(self.journal.scan_history()["count"], 2)
        page = self.journal.risk_page()
        self.assertEqual(len(page["items"]), 2)
        row = next(item for item in page["items"] if item["intent_id"] == damaged.intent_id)
        self.assertFalse(row["can_dismiss"])
        self.assertNotIn("order_revision", row)
        self.assertTrue(row["history_risks"])

    def test_failed_pending_and_blocked_scans_close_all_destructive_gates_allow_quit(self):
        j = self.journal

        def closed():
            with self.assertRaises(RuntimeError):
                j.begin("next", self.item(), {})
            self.assertFalse(self.bridge.prepare_shutdown("install")["ready"])
            with patch("railwatch_bridge.reset_directory") as destructive, self.assertRaises(RuntimeError):
                self.bridge.clear_local_data(True)
            destructive.assert_not_called()

        with patch.object(j, "_scan", side_effect=OSError):
            self.assertEqual(j.scan_history()["state"], "failed")
            closed()
        with patch.object(j, "_scan", side_effect=lambda db: (closed(), {})[1]):
            self.assertEqual(j.scan_history()["state"], "clear")
        self.archived("pending_payment")
        closed()
        self.assertEqual(j.history_scan["state"], "blocked")
        self.assertTrue(self.bridge.prepare_shutdown("quit")["ready"])

    def test_unknown_reconcile_on_archived_order_preserves_dismissed_status(self):
        item = self.archived("pending_payment")
        self.assertEqual(self.journal.scan_history()["count"], 1)
        target = self.journal.review_target(item.intent_id)
        self.journal.record(item, OrderResult("unknown", "未在当前页面找到"), expected_revision=target["order_revision"])
        detail = self.journal.history_detail(item.intent_id)["summary"]
        self.assertEqual(detail["status"], "dismissed")
        self.assertEqual(detail["official_status"], "pending_payment")
        self.assertTrue(detail["history_risks"])
        self.assertTrue(detail["can_manual_resolve"])

    def test_in_app_manual_resolve_clears_historical_risk_heals_mutated_status_and_detects_tampering(self):
        item = self.archived("pending_payment")
        key = item.intent_id
        # Simulate a row whose result.status was previously overwritten to pending_payment by v1.1.2.
        with self.journal.connection() as db:
            db.execute("UPDATE orders SET result=json_set(result,'$.status','pending_payment') WHERE intent_id=?", (key,))
        self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        before = self.journal.history_detail(key)
        self.assertTrue(before["summary"]["can_manual_resolve"])
        self.assertFalse(before["summary"]["can_dismiss"])
        prompt = self.bridge.manual_resolve_order(key, confirmed=False, order_revision=before["summary"]["order_revision"])
        self.assertTrue(prompt["requires_confirmation"])
        with self.assertRaisesRegex(ValueError, "ORDER_INTENT_CHANGED"):
            self.bridge.manual_resolve_order(key, confirmed=True, order_revision="stale-revision")
        state = self.bridge.manual_resolve_order(key, confirmed=True, order_revision=before["summary"]["order_revision"])
        self.assertEqual(state["history_scan"], {"state": "clear", "count": 0})
        reopened = OrderJournal(self.journal.filename)
        self.assertEqual(reopened.history_scan, {"state": "clear", "count": 0})
        reopened.require_clear()
        after = reopened.history_detail(key)
        self.assertEqual(after["events"][:-1], before["events"])
        self.assertEqual(after["summary"]["status"], "dismissed")
        self.assertEqual(after["summary"]["official_status"], "pending_payment")
        self.assertTrue(after["summary"]["manual_reviewed"])
        self.assertFalse(after["summary"].get("archive_reviewed"))
        self.assertFalse(after["summary"]["can_manual_resolve"])
        # Probe C: SQLite status was healed so status filter matches UI display.
        self.assertIn(key, [row["intent_id"] for row in reopened.history_page(status="dismissed")["items"]])
        self.assertNotIn(key, [row["intent_id"] for row in reopened.history_page(status="pending_payment")["items"]])
        # Probe A1: tampering re-blocks, and re-confirming via manual_resolve recovers cleanly.
        with reopened.connection() as db:
            db.execute("UPDATE order_events SET at=at+1 WHERE intent_id=? AND stage='dismissed'", (key,))
        self.assertEqual(reopened.scan_history(), {"state": "blocked", "count": 1})
        tampered = reopened.history_detail(key)["summary"]
        self.assertTrue(tampered["can_manual_resolve"])
        reopened.manual_resolve(key, tampered["order_revision"])
        self.assertEqual(reopened.history_scan, {"state": "clear", "count": 0})
        reopened.require_clear()

    def test_in_app_manual_resolve_time_gates_live_protected_orders_and_unblocks_after_deadline(self):
        # Case 1: Live submission attempted (regular_submit) with no 12306 order created -> immediately resolvable.
        first = OrderIntent("regular", "G101", "2026-12-23", "北京南", "上海虹桥", "二等座", ("测试",))
        self.journal.begin("run-1", first, {})
        self.journal.mark("run-1", "regular_submit", first.intent_id)
        self.journal.mark("run-1", "regular_confirm_attempt", first.intent_id)
        self.journal.record(first, OrderResult("unknown", "官方排队失败或无匹配订单"))
        pending = self.journal.pending()
        self.assertFalse(pending["can_dismiss"])
        self.assertTrue(pending["can_manual_resolve"])
        self.assertIsNone(pending["manual_resolve_after"])
        state = self.bridge.manual_resolve_order(first.intent_id, confirmed=True, order_revision=pending["order_revision"])
        self.assertIsNone(self.journal.pending())
        self.assertEqual(state["history_scan"], {"state": "clear", "count": 0})
        self.journal.require_clear()

        # Case 2 (Probe E): Live bound pending_payment cannot be manually resolved before payment_deadline_at.
        now = 1797900000.0  # 2026-12-22 00:40:00+08:00
        deadline = now + 600.0
        second = OrderIntent("regular", "G102", "2026-12-23", "北京南", "上海虹桥", "二等座", ("测试",))
        with patch("railwatch_orders.time.time", return_value=now):
            self.journal.begin("run-2", second, {})
            self.journal.record(second, OrderResult(
                "pending_payment", order_id="EH999", evidence={"matched": True},
                review={"payment_deadline_at": deadline},
            ))
            pending2 = self.journal.pending()
            self.assertFalse(pending2["can_dismiss"])
            self.assertFalse(pending2["can_manual_resolve"])
            self.assertEqual(pending2["manual_resolve_after"], deadline)
            with self.assertRaises(ValueError):
                self.bridge.manual_resolve_order(second.intent_id, confirmed=True, order_revision=pending2["order_revision"])
        # Once payment deadline passes, manual resolve is permitted and blocks stale payment notifications.
        with patch("railwatch_orders.time.time", return_value=deadline + 1.0):
            pending2_expired = self.journal.pending()
            self.assertTrue(pending2_expired["can_manual_resolve"])
            self.assertIsNone(pending2_expired["manual_resolve_after"])
            state2 = self.bridge.manual_resolve_order(
                second.intent_id, confirmed=True, order_revision=pending2_expired["order_revision"],
            )
            self.assertIsNone(self.journal.pending())
            self.assertEqual(state2["history_scan"], {"state": "clear", "count": 0})
            self.assertFalse(self.journal.claim_notification(second.intent_id, "pending_payment", "payment", "desktop"))
        reopened = OrderJournal(self.journal.filename)
        reopened.require_clear()
        detail = reopened.history_detail(second.intent_id)["summary"]
        self.assertEqual(detail["status"], "dismissed")
        self.assertEqual(detail["official_status"], "pending_payment")
        self.assertEqual(detail["order_id"], "EH999")
        self.assertTrue(detail["manual_reviewed"])

        # Case 3: Active waitlist cannot be manually resolved before latest travel date ends; allowed after.
        third = OrderIntent("alternate", "G103", "2026-12-25", "北京南", "上海虹桥", "二等座", ("测试",), deadline="开车前1小时")
        with patch("railwatch_orders.time.time", return_value=now):
            self.journal.begin("run-3", third, {})
            self.journal.record(third, OrderResult("pending_payment", order_id="H999", evidence={"matched": True}))
            self.journal.record(third, OrderResult("active", order_id="H999", evidence={"matched": True}))
            pending3 = self.journal.pending()
            self.assertFalse(pending3["can_manual_resolve"])
            self.assertIsNotNone(pending3["manual_resolve_after"])
        with patch("railwatch_orders.time.time", return_value=1798214405.0):  # 2026-12-26 00:00:05+08:00
            pending3_after = self.journal.pending()
            self.assertTrue(pending3_after["can_manual_resolve"])
            self.bridge.manual_resolve_order(third.intent_id, confirmed=True, order_revision=pending3_after["order_revision"])
            self.assertIsNone(self.journal.pending())

    def test_legacy_missing_result_cannot_be_cleared_by_blank_reconcile(self):
        # Probe legacy_flip: legacy dismissed without prior order_result stays blocked after unknown/verification read.
        item = self.legacy("regular", ["regular_submit", "regular_confirm_attempt", "dismissed"], "dismissed")
        self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        for status in ("unknown", "verification"):
            target = self.journal.review_target(item.intent_id)
            self.journal.record(item, OrderResult(status, "页面无记录"), expected_revision=target["order_revision"])
            self.assertEqual(self.journal.history_scan, {"state": "blocked", "count": 1})

    def test_archived_resume_claimed_survives_restart_and_mark_blocks_manual_review(self):
        from railwatch_orders import MANUAL_REVIEW
        item = self.archived("pending_payment")
        key = item.intent_id
        # Probe A2: archived record with stale resume_claimed is not rewritten on restart.
        with self.journal.connection() as db:
            self.journal._insert_event(db, "old", key, "resume_claimed", {})
        self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        # Probe F: mark() rejects forged MANUAL_REVIEW.
        with self.assertRaises(ValueError):
            self.journal.mark("old", MANUAL_REVIEW, key, {"user_confirmed": True})
        target = self.journal.review_target(key)
        self.journal.manual_resolve(key, target["order_revision"])
        self.assertEqual(self.journal.history_scan, {"state": "clear", "count": 0})
        restarted = OrderJournal(self.journal.filename)
        self.assertEqual(restarted.history_scan, {"state": "clear", "count": 0})

    def test_invalid_archive_review_plus_manual_resolve_reports_only_manual_reviewed(self):
        from railwatch_orders import ARCHIVE_REVIEW
        item = self.archived("pending_payment")
        key = item.intent_id
        with self.journal.connection() as db:
            self.journal._insert_event(db, "old", key, ARCHIVE_REVIEW, {"confirmed": False})
        self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        target = self.journal.review_target(key)
        self.journal.manual_resolve(key, target["order_revision"])
        summary = self.journal.history_detail(key)["summary"]
        self.assertTrue(summary.get("manual_reviewed"))
        self.assertFalse(summary.get("archive_reviewed"))

    def test_resolving_historical_risk_preserves_live_pending_order_alerts(self):
        risky = self.archived("pending_payment")
        self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        live = OrderIntent("regular", "G200", "2026-12-23", "北京南", "上海虹桥", "二等座", ("测试",))
        with self.journal.connection() as db:
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)", (
                live.intent_id, "live-run", json.dumps(asdict(live), ensure_ascii=False), "{}",
                json.dumps(OrderResult("unknown").payload()), 1, 100.0,
            ))
            self.journal._insert_event(db, "live-run", live.intent_id, "submitting", {"ledger_format": 2})
            self.journal._insert_event(db, "live-run", live.intent_id, "order_result", {"status": "unknown", "official": False})
        self.bridge.state = self.bridge.state.__class__(**{
            **self.bridge.state.__dict__,
            "human_action": {"title": "需要核对订单", "message": "发现未完成订单"},
        })
        events = []
        self.bridge.event_callback = events.append
        target = self.journal.review_target(risky.intent_id)
        self.bridge.manual_resolve_order(risky.intent_id, confirmed=True, order_revision=target["order_revision"])
        event_names = [e.get("event") for e in events]
        self.assertNotIn("orderDismissed", event_names)
        self.assertIn("historyRiskResolved", event_names)
        self.assertEqual(self.bridge.state.human_action.get("title"), "需要核对订单")

    def test_resume_order_worker_surfaces_real_reason_on_unresolved_historical_risk(self):
        from unittest.mock import Mock
        item = self.archived("pending_payment")
        self.assertEqual(self.journal.scan_history()["count"], 1)
        target = self.journal.review_target(item.intent_id)
        events = []
        self.bridge.event_callback = events.append
        self.bridge.driver = Mock()
        page = Mock()
        page.result.return_value = OrderResult("unknown", "未获得匹配的订单证据，请打开官方订单详情核对")
        with patch("railwatch_bridge.OrderPage", return_value=page), \
                patch("railwatch_bridge.guard_browser") as guard:
            guard.return_value.__enter__.return_value = None
            guard.return_value.__exit__.return_value = False
            from railwatch_task import MonitorTask
            task = MonitorTask({})
            self.bridge._task = task
            self.bridge._resume_order_worker(task, target)
        human_actions = [e["payload"] for e in events if e.get("event") == "humanAction"]
        self.assertTrue(human_actions)
        self.assertIn("未获得匹配的订单证据", human_actions[-1]["message"])
        self.assertIn("确认已核实", human_actions[-1]["message"])

    def test_order_history_does_not_publish_pending_scan_and_recovers(self):
        # P2-1: concurrent scan_history() returning pending must never stick in bridge.state.history_scan.
        self.archived("pending_payment")
        self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        self.bridge.state = self.bridge.state.__class__(**{
            **self.bridge.state.__dict__,
            "history_scan": {"state": "blocked", "count": 1},
        })
        with patch.object(self.journal, "scan_history", return_value={"state": "pending", "count": None}):
            self.bridge.order_history()
        self.assertEqual(self.bridge.state.history_scan, {"state": "blocked", "count": 1})
        # Even if bridge.state was previously stale ("pending"), the next order_history() corrects it.
        self.bridge.state = self.bridge.state.__class__(**{
            **self.bridge.state.__dict__,
            "history_scan": {"state": "pending", "count": None},
        })
        self.bridge.order_history()
        self.assertEqual(self.bridge.state.history_scan, {"state": "blocked", "count": 1})

    def test_legacy_queued_dismissed_still_auto_clears_after_blank_reconcile(self):
        # P2-2: legacy queued+dismissed record re-checked with unknown/verification still auto-clears once travel date passes.
        item = self.legacy(
            "regular",
            ["regular_submit", "regular_confirm_attempt", "queuing", "unknown", "dismissed"],
            "dismissed",
            travel_date="2027-01-10",
        )
        before_trip = datetime(2027, 1, 9, 12, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()
        after_trip = datetime(2027, 1, 11, 12, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()
        with patch("railwatch_orders.time.time", return_value=before_trip):
            self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
            target = self.journal.review_target(item.intent_id)
            self.journal.record(item, OrderResult("unknown", "页面空白"), expected_revision=target["order_revision"])
            target = self.journal.review_target(item.intent_id)
            self.journal.record(item, OrderResult("verification", "需要登录"), expected_revision=target["order_revision"])
            self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        with patch("railwatch_orders.time.time", return_value=after_trip):
            self.assertEqual(self.journal.scan_history(), {"state": "clear", "count": 0})
        # Genuine post-dismiss queue observation still blocks after travel date.
        item2 = self.legacy(
            "regular",
            ["regular_submit", "regular_confirm_attempt", "queuing", "unknown", "dismissed"],
            "dismissed",
            travel_date="2027-01-10",
        )
        with patch("railwatch_orders.time.time", return_value=before_trip):
            self.journal.scan_history()
            target2 = self.journal.review_target(item2.intent_id)
            self.journal.record(item2, OrderResult("unknown", "仍在排队", evidence={"queue": "queuing"}), expected_revision=target2["order_revision"])
        with patch("railwatch_orders.time.time", return_value=after_trip):
            self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})

    def test_corrupted_review_does_not_crash_order_center_queries(self):
        # P2-3: non-dict review in stored result JSON must not break history_page/risk_page/history_detail.
        item = self.archived("pending_payment")
        with self.journal.connection() as db:
            row = db.execute("SELECT result FROM orders WHERE intent_id=?", (item.intent_id,)).fetchone()
            payload = json.loads(row[0])
            payload["review"] = []
            db.execute("UPDATE orders SET result=? WHERE intent_id=?", (json.dumps(payload), item.intent_id))
        self.assertEqual(self.journal.scan_history(), {"state": "blocked", "count": 1})
        page = self.journal.history_page()
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual(page["items"][0]["review"], {})
        risks = self.journal.risk_page()
        self.assertEqual(len(risks["items"]), 1)
        detail = self.journal.history_detail(item.intent_id)
        self.assertEqual(detail["summary"]["intent_id"], item.intent_id)
        self.assertEqual(detail["summary"]["review"], {})


if __name__ == "__main__":
    unittest.main()
