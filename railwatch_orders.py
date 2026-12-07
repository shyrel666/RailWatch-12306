"""Transaction evidence and durable single-account submission ownership."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import base64
import binascii
import json
import sqlite3
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from railwatch_alternate_plan import AlternateChoice, AlternatePlan
from railwatch_run_review import FIRST_QUERY_ROUNDS, QUERY_WINDOW
from railwatch_alternate_options import normalize_windows


STAGES = {
    "submitting": "正在提交", "pending_payment": "预订待支付",
    "alternate_pending_payment": "候补待支付", "active": "候补已生效",
    "fulfilled": "购票成功", "sold_out": "已确认售罄", "not_submitted": "明确未提交",
    "verification": "需要人工核验", "unknown": "订单结果待核对",
    "cancelled": "订单已取消", "expired": "订单已过期", "failed": "候补兑现失败",
    "dismissed": "已结束本地核对",
}
TERMINAL = {"sold_out", "not_submitted", "fulfilled", "cancelled", "expired", "failed", "dismissed"}
QUERY_TELEMETRY_STAGES = frozenset({"query_click", "query_result", "query_timing"})
BUFFERED_TELEMETRY_STAGES = QUERY_TELEMETRY_STAGES | {"scheduler_wake"}
OFFICIAL_STATUSES = frozenset({"pending_payment", "active", "fulfilled", "cancelled", "expired", "failed"})
EVENT_LABELS = {"submitting": "订单意图已在本地保存", "regular_submit": "已点击普通订单提交",
                "regular_auto_reconcile": "官网暂时异常，自动核对原订单",
                "alternate_confirm_attempt": "已尝试确认原候补订单，后续仅核对结果",
                "alternate_confirm_rejected": "浏览器未送达确认点击（按钮被遮挡或已刷新），可重新确认",
                "alternate_choices": "完整候补组合已在本地保存",
                "alternate_options": "已读取官网候补截止选项", "alternate_form": "已核对候补条件和官网预估数据",
                "alternate_quiet_confirm": "已自动确认官网静音车厢提示",
                "alternate_deadline_reselected": "已为尚未提交的原方案重选截止兑现时间",
                "alternate_submit": "已点击候补订单提交", "resume_claimed": "开始恢复原订单",
                "resume_released": "原订单恢复已结束", "dismissed": "用户结束本地核对；官方订单未取消",
                "order_result": "订单页面核对结果", "pending_payment": "官方订单待支付",
                "payment_urgent": "已触发待支付临期提醒",
                "order_timing": "下单分步耗时",
                "prefill_armed": "官方购票信息预填已就绪",
                "prefill_fallback": "官方预填已回退常规查询",
                "trip_check": "启动前已购行程检查",
                "prefill_submit": "已尝试点击预填购票入口",
                "prefill_click_rejected": "浏览器明确未送达预填购票点击",
                "prefill_official_rejected": "官方明确拒绝预填购票且未生成订单",
                "prefill_form_opened": "预填已打开普通订单表单",
                "active": "官方候补已生效", "fulfilled": "官方订单已完成"}


@dataclass(frozen=True)
class OrderIntent:
    kind: str
    train_code: str
    date: str
    from_station: str
    to_station: str
    seat: str
    passengers: tuple
    deadline: str = ""
    intent_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    choices: tuple[AlternateChoice, ...] = ()
    new_train_windows: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "new_train_windows", normalize_windows(self.new_train_windows))
        if self.new_train_windows and self.kind != "alternate":
            raise ValueError("新增列车仅用于候补订单")
        if self.choices and (self.kind != "alternate" or len(self.choices) > 60 or
                             len({choice.date for choice in self.choices}) > 3 or
                             self.choices[0] != AlternateChoice.from_intent(self) or
                             len(set(self.choices)) != len(self.choices)):
            raise ValueError("候补组合清单无效")

    @property
    def combinations(self):
        return self.choices or (AlternateChoice.from_intent(self),)

    def for_choice_dates(self):
        """Keep only the authorized new-train windows on this order's own dates.

        The official dialog lists just the waitlist's dates, so a window for
        another trip date cannot apply to this order; it stays in the trip.
        """
        dates = {choice.date for choice in self.combinations}
        windows = tuple(window for window in self.new_train_windows if window.date in dates)
        return self if windows == self.new_train_windows else replace(self, new_train_windows=windows)

    @classmethod
    def from_config(cls, config, train, seat, kind):
        from railwatch_config_contract import parse_passenger_names
        intent = cls(kind, train, config["date"], config["from_station_cn"],
                     config["to_station_cn"], seat, tuple(parse_passenger_names(config.get("passengers", ""))),
                     config.get("alternate_deadline", "") if kind == "alternate" else "",
                     new_train_windows=normalize_windows(config.get("alternate_new_train_windows", []))
                     if kind == "alternate" and config.get("alternate_accept_new_trains") else ())
        # A multi-choice order narrows its windows once the official choices are bound.
        return intent if config.get("alternate_mode") == "multiple" else intent.for_choice_dates()

    @classmethod
    def from_dict(cls, value):
        return cls(**{**value, "passengers": tuple(value["passengers"]),
                      "choices": tuple(AlternateChoice(**choice) for choice in value.get("choices", []))})


@dataclass(frozen=True)
class OrderResult:
    status: str
    reason: str = ""
    order_id: str = ""
    evidence: dict = field(default_factory=dict)
    # True only after an explicit failure before submission was attempted.
    no_order: bool = False
    review: dict = field(default_factory=dict)

    @property
    def can_fallback(self):
        return self.status == "sold_out" and self.no_order

    def payload(self):
        return asdict(self)


class OrderJournal:
    """Commit intent before clicking. An unresolved intent blocks every new submission.

    Connections are short lived so shutdown, export and Windows temporary-directory
    cleanup never depend on GC. SQLite's write lock also protects two app processes.
    """
    def __init__(self, filename, *, telemetry_batch_size=64, telemetry_limit=20_000):
        self.filename = str(filename)
        self._resume_guard = threading.RLock()
        self._resume_owner = None
        self._telemetry_guard = threading.RLock()
        self._checks_guard = threading.RLock()
        self._pending_checks = {}
        self._checks_flushed_at = 0.0
        self._telemetry_batch = []
        self._telemetry_batch_size = max(1, int(telemetry_batch_size))
        self._telemetry_limit = max(self._telemetry_batch_size, int(telemetry_limit))
        Path(filename).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS orders (
                    intent_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, intent TEXT NOT NULL,
                    config TEXT NOT NULL, result TEXT NOT NULL, unresolved INTEGER NOT NULL,
                    updated_at REAL NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS one_unresolved ON orders(unresolved) WHERE unresolved=1;
                CREATE INDEX IF NOT EXISTS orders_history_sort ON orders(updated_at DESC,intent_id DESC);
                CREATE INDEX IF NOT EXISTS orders_history_status_sort
                    ON orders(json_extract(result,'$.status'),updated_at DESC,intent_id DESC);
                CREATE TABLE IF NOT EXISTS order_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, intent_id TEXT,
                    stage TEXT NOT NULL, at REAL NOT NULL, monotonic REAL NOT NULL, detail TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS order_events_intent_stage ON order_events(intent_id,stage);
                CREATE INDEX IF NOT EXISTS order_events_stage_sequence ON order_events(stage,sequence DESC);
                CREATE INDEX IF NOT EXISTS order_events_official_latest ON order_events(intent_id,sequence DESC)
                    WHERE stage='order_result' AND json_extract(detail,'$.official')=1;
                CREATE TABLE IF NOT EXISTS order_checks (
                    intent_id TEXT PRIMARY KEY, checked_at REAL NOT NULL, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS rehearsals (
                    rehearsal_id TEXT PRIMARY KEY, run_id TEXT, trigger TEXT NOT NULL,
                    started_at REAL NOT NULL, finished_at REAL, verdict TEXT NOT NULL, report TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS rehearsals_recent ON rehearsals(started_at DESC);
                CREATE INDEX IF NOT EXISTS rehearsals_run ON rehearsals(run_id,started_at DESC);
                CREATE INDEX IF NOT EXISTS order_events_run_sequence ON order_events(run_id,sequence);
                CREATE INDEX IF NOT EXISTS order_events_run_markers ON order_events(run_id,sequence)
                    WHERE stage NOT IN ('query_click','query_result');
            """)
            self._prune_telemetry(db)
        # An OS lock survives threads but is released on process exit. Only its
        # next owner may retire a crashed recovery claim; submission markers stay.
        lease = self._try_resume_lease()
        if lease is not None:
            try:
                with self.connection() as db:
                    db.execute("UPDATE order_events SET stage='resume_released' WHERE stage='resume_claimed'")
            finally:
                lease.close()

    def _try_resume_lease(self):
        path = self.filename + ".resume.lock"
        try:
            with open(path, "xb") as created:
                created.write(b"0")
        except FileExistsError:
            pass
        lease = open(path, "r+b")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lease.close()
            return None
        return lease

    def save_rehearsal(self, report):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO rehearsals VALUES(?,?,?,?,?,?,?)", (
                report["rehearsal_id"], report.get("run_id"), report["trigger"], report["started_at"],
                report["finished_at"], report["verdict"], json.dumps(report, ensure_ascii=False)))
            db.execute("DELETE FROM rehearsals WHERE rehearsal_id NOT IN "
                       "(SELECT rehearsal_id FROM rehearsals ORDER BY started_at DESC,rehearsal_id DESC LIMIT 20)")

    def clear_rehearsal_history(self):
        with self.connection() as db:
            deleted = db.execute("DELETE FROM rehearsals").rowcount
        return {"cleared": deleted}

    def rehearsal_history(self, limit=20):
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("彩排数量须为 1–20。")
        with self.connection() as db:
            return {"items": [json.loads(row[0]) for row in db.execute(
                "SELECT report FROM rehearsals ORDER BY started_at DESC,rehearsal_id DESC LIMIT ?", (limit,))]}

    def run_events(self, run_id):
        import re
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ValueError("任务标识无效。")
        self.flush_telemetry()
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            rows = list(db.execute("SELECT * FROM order_events WHERE run_id=? AND stage NOT IN ('query_click','query_result') AND stage!='query_timing' ORDER BY sequence", (run_id,)))
            # A bounded recent window keeps review reads small even on long runs.
            timings = list(db.execute("SELECT * FROM order_events WHERE run_id=? AND stage='query_timing' ORDER BY sequence DESC LIMIT ?", (run_id, QUERY_WINDOW)))
            wake = next((row["sequence"] for row in rows if row["stage"] == "scheduler_wake"), 0)
            if wake:
                # The first rounds after the wake show when the sale actually opened.
                timings = list({row["sequence"]: row for row in timings + list(db.execute(
                    "SELECT * FROM order_events WHERE run_id=? AND stage='query_timing' AND sequence>? ORDER BY sequence LIMIT ?",
                    (run_id, wake, FIRST_QUERY_ROUNDS)))}.values())
            hit = next((row["sequence"] for row in rows if row["stage"] in ("inventory_found", "no_inventory")), 2**63-1)
            clicks = list(db.execute("SELECT * FROM order_events WHERE run_id=? AND stage='query_click' AND sequence>? ORDER BY sequence LIMIT 5", (run_id, wake)))
            clicks += list(db.execute("SELECT * FROM order_events WHERE run_id=? AND stage='query_click' AND sequence<? ORDER BY sequence DESC LIMIT 5", (run_id, hit)))
            for click in {row["sequence"]: row for row in clicks}.values():
                rows.append(click)
                # Pair only within this click's own interval; never across a lost round.
                next_click = db.execute("SELECT min(sequence) FROM order_events WHERE run_id=? AND stage='query_click' AND sequence>?", (run_id, click["sequence"])).fetchone()[0]
                end = db.execute("SELECT * FROM order_events WHERE run_id=? AND stage='query_result' AND sequence>? AND sequence<? ORDER BY sequence LIMIT 1", (run_id, click["sequence"], next_click or 2**63-1)).fetchone()
                if end:
                    rows.append(end)
            first_click = min((row["sequence"] for row in clicks if row["sequence"] > wake), default=None)
            # Global sequence gaps expose pruning; surviving clicks alone cannot
            # establish that they were the first queries after the wake.
            first_known = first_click is not None and db.execute(
                "SELECT count(*) FROM order_events WHERE sequence>? AND sequence<?", (wake, first_click)
            ).fetchone()[0] == first_click - wake - 1
        events = [{**dict(row), "detail": json.loads(row["detail"])} for row in sorted(rows + timings, key=lambda row: row["sequence"])]
        for event in events:
            if event["stage"] == "scheduler_wake":
                event["detail"]["first_query_known"] = first_known
        return events

    def run_outcomes(self, run_ids):
        """Conclusion-deciding markers per run, without telemetry or full reviews."""
        from railwatch_run_review import CONCLUSION_STAGES
        grouped = {run_id: [] for run_id in run_ids}
        if not grouped:
            return grouped
        # The literal NOT IN term lets SQLite use the order_events_run_markers partial index.
        with self.connection() as db:
            rows = db.execute(
                f"SELECT run_id,sequence,stage,detail,intent_id,at FROM order_events WHERE run_id IN ({','.join('?' * len(grouped))})"
                f" AND stage NOT IN ('query_click','query_result') AND stage IN ({','.join('?' * len(CONCLUSION_STAGES))})"
                " ORDER BY sequence", (*grouped, *CONCLUSION_STAGES)).fetchall()
        for run_id, sequence, stage, detail, intent_id, at in rows:
            grouped[run_id].append({"sequence": sequence, "stage": stage, "detail": json.loads(detail),
                                    "intent_id": intent_id, "at": at})
        return grouped

    def recent_runs(self, limit=20, cursor=None):
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("复盘数量须为 1–50。")
        point = self._cursor_decode(cursor)
        condition, args = "", []
        if point:
            condition = " AND (at<? OR (at=? AND run_id<?))"
            args = [point[0], point[0], point[1]]
        with self.connection() as db:
            rows = db.execute("SELECT run_id,at,detail FROM order_events WHERE stage='target_sale'" + condition + " ORDER BY at DESC,run_id DESC LIMIT ?", (*args, limit + 1)).fetchall()
        return {"items": [{"run_id": row[0], "started_at": row[1], **json.loads(row[2])} for row in rows[:limit]],
                "next_cursor": self._cursor_encode(rows[limit-1][1], rows[limit-1][0]) if len(rows) > limit else None}

    def query_pulse(self, limit=60, run_id=None):
        """One run's latest query timings, oldest first; without a run, the newest run that queried.

        Buffered timings are merged in memory. A dashboard poll must not flush
        them, which would take the telemetry lock and write while a run queries.
        """
        import math
        import re
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("查询数量须为 1–200。")
        if run_id is not None and (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id)):
            raise ValueError("任务标识无效。")
        with self._telemetry_guard:
            buffered = [event for event in self._telemetry_batch if event[2] == "query_timing"]
        with self.connection() as db:
            if run_id is None:
                # Buffered timings are always newer than stored ones.
                latest = (buffered[-1][:1] if buffered else
                          db.execute("SELECT run_id FROM order_events WHERE stage='query_timing' "
                                     "ORDER BY sequence DESC LIMIT 1").fetchone())
                run_id = latest[0] if latest else None
            if run_id is None:
                return {"run_id": None, "started_at": None, "target_at": None, "trip": {}, "recorded": 0, "items": []}
            pending = [event for event in buffered if event[0] == run_id]
            # A flush after the copy above moves those events into the table;
            # read enough stored rows to recognise them instead of counting twice.
            rows = db.execute("SELECT at,monotonic,detail FROM order_events WHERE run_id=? AND stage='query_timing' "
                              "ORDER BY sequence DESC LIMIT ?", (run_id, limit + len(pending))).fetchall()
            recorded = db.execute("SELECT count(*) FROM order_events WHERE run_id=? AND stage='query_timing'",
                                  (run_id,)).fetchone()[0]
            start = db.execute("SELECT at,detail FROM order_events WHERE run_id=? AND stage='target_sale' "
                               "ORDER BY sequence LIMIT 1", (run_id,)).fetchone()
        stored = {(at, monotonic) for at, monotonic, _ in rows}
        pending = [event for event in pending if (event[3], event[4]) not in stored]
        recorded += len(pending)
        newest = [(event[3], event[5]) for event in reversed(pending)] + [(at, raw) for at, _, raw in rows]
        sale = json.loads(start[1]) if start else {}
        items = []
        for at, raw in reversed(newest[:limit]):
            detail = json.loads(raw)
            steps = detail.get("steps") if isinstance(detail.get("steps"), list) else []
            # Missing or malformed steps leave the duration unknown rather than zero.
            spans = [step.get("duration_ms") for step in steps if isinstance(step, dict)]
            spans = [value for value in spans if type(value) in (int, float) and math.isfinite(value) and value >= 0]
            items.append({"at": at, "date": detail.get("date") if isinstance(detail.get("date"), str) else "",
                          "status": str(detail.get("status") or "unconfirmed"),
                          "duration_ms": round(sum(spans), 3) if spans else None,
                          # Records written before the hit flag existed stay unknown, never "no hit".
                          "hit": detail["hit"] if isinstance(detail.get("hit"), bool) else None})
        return {"run_id": run_id, "started_at": start[0] if start else None, "target_at": sale.get("target_at"),
                "trip": sale.get("trip") or {}, "recorded": recorded, "items": items}

    def rehearsal_for_run(self, run_id):
        with self.connection() as db:
            row = db.execute("SELECT report FROM rehearsals WHERE run_id=? ORDER BY started_at DESC LIMIT 1", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.filename, timeout=3)
        try:
            with db:
                yield db
        finally:
            db.close()

    def begin(self, run_id, intent, config, found=None):
        """Claim submission with one commit: telemetry, intent, submitting and the hit marker."""
        order_config = dict(config)
        order_config.pop("maintenance_sleep", None)
        with self._ordered_transaction() as db:
            if db.execute("SELECT 1 FROM orders WHERE unresolved=1").fetchone():
                raise RuntimeError("存在未核对或待支付的订单，请先继续处理，禁止重复提交。")
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)", (
                intent.intent_id, run_id, json.dumps(asdict(intent), ensure_ascii=False),
                json.dumps(order_config, ensure_ascii=False), json.dumps(OrderResult("submitting").payload()), 1, time.time()))
            self._insert_event(db, run_id, intent.intent_id, "submitting")
            if found:
                self._insert_event(db, run_id, intent.intent_id, found)

    def bind_alternatives(self, intent):
        """Commit the exact selected set before any final submission is allowed."""
        with self._resume_guard, self._ordered_transaction() as db:
            row = db.execute("SELECT intent,config,result,run_id FROM orders WHERE intent_id=? AND unresolved=1",
                             (intent.intent_id,)).fetchone()
            if not row:
                raise RuntimeError("候补意图已失效")
            saved, config, result = OrderIntent.from_dict(json.loads(row[0])), json.loads(row[1]), json.loads(row[2])
            claim = db.execute("SELECT run_id FROM order_events WHERE intent_id=? AND stage='resume_claimed'",
                               (intent.intent_id,)).fetchone()
            if claim and (not self._resume_owner or self._resume_owner[:2] != (claim[0], intent.intent_id)):
                raise RuntimeError("其他任务正在恢复候补组合")
            if saved.choices or db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN "
                                           "('regular_submit','alternate_submit') LIMIT 1", (intent.intent_id,)).fetchone():
                raise RuntimeError("候补组合已绑定或已开始提交")
            allowed = ("submitting", "unknown", "verification") if claim else ("submitting",)
            # Only the choices may change, plus the windows narrowing to their dates.
            if (saved.kind != "alternate" or intent != replace(saved, choices=intent.choices).for_choice_dates()
                    or config.get("alternate_mode") != "multiple" or result.get("order_id")
                    or result.get("status") not in allowed
                    or not intent.choices or not AlternatePlan(saved, config).validate(intent.combinations)):
                raise ValueError("候补组合超出已保存的授权范围")
            db.execute("UPDATE orders SET intent=?,updated_at=? WHERE intent_id=?",
                       (json.dumps(asdict(intent), ensure_ascii=False), time.time(), intent.intent_id))
            db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)",
                       (row[3], intent.intent_id, "alternate_choices", time.time(), time.monotonic(),
                        json.dumps({"count": len(intent.combinations)})))

    def record(self, intent, result):
        if result.status not in STAGES:
            raise ValueError("未知订单状态")
        with self._ordered_transaction() as db:
            row = db.execute("SELECT result,intent FROM orders WHERE intent_id=?", (intent.intent_id,)).fetchone()
            if not row:
                raise RuntimeError("订单意图尚未持久化，不能确认结果")
            previous = json.loads(row[0])
            saved = OrderIntent.from_dict(json.loads(row[1]))
            if saved != intent:
                raise ValueError("订单核对必须使用已保存的完整候补组合")
            if result.status in ("pending_payment", "active", "fulfilled", "cancelled", "expired", "failed") and not (result.order_id and result.evidence.get("matched") is True):
                result = OrderResult("unknown", "订单状态缺少匹配的订单号和页面证据")
            if result.status in OFFICIAL_STATUSES:
                known_id = previous.get("order_id")
                if known_id and result.order_id != known_id:
                    result = OrderResult("unknown", "页面订单号与原订单不一致，请继续核对原订单")
                elif result.status in TERMINAL and not (known_id and previous.get("evidence", {}).get("matched") is True):
                    result = OrderResult("unknown", "未绑定本次提交的订单号，不能用历史订单解除提交拦截")
            if result.status in ("unknown", "verification") and not previous.get("order_id"):
                # An uncertain candidate must not become a known identity on
                # the next resume, bypassing the first-binding checks above.
                result = replace(result, order_id="", evidence={})
            if result.status in ("sold_out", "not_submitted"):
                attempted = db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN "
                                       "('regular_submit','alternate_submit','regular_confirm_attempt','resume_claimed') LIMIT 1",
                                       (intent.intent_id,)).fetchone()
                if not result.no_order or previous.get("order_id") or attempted or self._prefill_click_pending(db, intent.intent_id):
                    result = OrderResult("unknown", "尚未确认没有已创建的订单")
                else:
                    result = replace(result, evidence={**result.evidence, "no_order_basis": "before_submission"})
            if result.status in ("unknown", "verification") and previous.get("order_id"):
                result = replace(result, order_id=previous["order_id"], evidence=previous.get("evidence", {}))
            unresolved = result.status not in TERMINAL
            review = {**previous.get("review", {}), **result.review}
            if result.status in ("unknown", "verification") and review.get("success_rate") is not None:
                review["success_rate_status"] = "stale"
            result = replace(result, review=review)
            updated = db.execute("UPDATE orders SET result=?,unresolved=?,updated_at=? WHERE intent_id=?", (
                json.dumps(result.payload(), ensure_ascii=False), int(unresolved), time.time(), intent.intent_id))
            if updated.rowcount != 1:
                raise RuntimeError("订单意图尚未持久化，不能确认结果")
            official = result.status in OFFICIAL_STATUSES and bool(result.order_id and result.evidence.get("matched") is True)
            db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) "
                       "SELECT run_id,?,'order_result',?,?,? FROM orders WHERE intent_id=?", (
                           intent.intent_id, time.time(), time.monotonic(),
                           json.dumps({"status": result.status, "official": official}, ensure_ascii=False), intent.intent_id))
        return result

    def note_check(self, intent_id, status):
        """Track page reads independently from durable order-state transitions."""
        if status not in STAGES and status != "error":
            raise ValueError("未知核对结果")
        with self._checks_guard:
            self._pending_checks[intent_id] = (time.time(), status)
            if time.monotonic() - self._checks_flushed_at >= 5:
                try:
                    self.flush_checks()
                except sqlite3.Error:
                    # Keep the latest observation in memory for retry; failure
                    # of this timestamp must not interrupt order processing.
                    pass

    def flush_checks(self):
        with self._checks_guard:
            if not self._pending_checks:
                return
            with self.connection() as db:
                for intent_id, (at, status) in self._pending_checks.items():
                    db.execute("INSERT INTO order_checks(intent_id,checked_at,status) "
                               "SELECT intent_id,?,? FROM orders WHERE intent_id=? "
                               "ON CONFLICT(intent_id) DO UPDATE SET checked_at=excluded.checked_at,status=excluded.status "
                               "WHERE excluded.checked_at >= order_checks.checked_at", (at, status, intent_id))
            self._pending_checks.clear()
            self._checks_flushed_at = time.monotonic()

    @staticmethod
    def _cursor_decode(cursor):
        if cursor is None:
            return None
        if not isinstance(cursor, str) or len(cursor) > 256:
            raise ValueError("订单游标无效。")
        try:
            value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            if (not isinstance(value, list) or len(value) != 2 or type(value[0]) not in (int, float) or
                    not isinstance(value[1], str) or len(value[1]) > 128 or not value[1]):
                raise ValueError()
            return value
        except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
            raise ValueError("订单游标无效。") from exc

    @staticmethod
    def _cursor_encode(updated_at, intent_id):
        raw = json.dumps([updated_at, intent_id], separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def _summaries(self, rows, db):
        if not rows:
            return []
        # Fetch only this page's metadata. Indexed latest-event lookups avoid
        # loading or aggregating every historical event for these orders.
        # Pin the official-only index: before ANALYZE SQLite can otherwise
        # prefer intent/stage and scan arbitrarily many later local results.
        placeholders = ",".join("?" for _ in rows)
        metadata = db.execute("""
            SELECT o.intent_id,official.at,official.detail,latest.at,latest.detail,c.checked_at,c.status
            FROM orders AS o
            LEFT JOIN order_events AS official ON official.sequence=(
                SELECT sequence FROM order_events INDEXED BY order_events_official_latest
                WHERE intent_id=o.intent_id AND stage='order_result'
                AND json_extract(detail,'$.official')=1 ORDER BY sequence DESC LIMIT 1)
            LEFT JOIN order_events AS latest ON latest.sequence=(
                SELECT sequence FROM order_events WHERE intent_id=o.intent_id AND stage='order_result'
                ORDER BY sequence DESC LIMIT 1)
            LEFT JOIN order_checks AS c ON c.intent_id=o.intent_id
            WHERE o.intent_id IN (""" + placeholders + ")", [row[0] for row in rows]).fetchall()
        by_id = {item[0]: item[1:] for item in metadata}
        with self._checks_guard:
            pending = {row[0]: self._pending_checks.get(row[0]) for row in rows}
        return [self._summary(row, by_id.get(row[0], (None,) * 6), pending[row[0]]) for row in rows]

    @staticmethod
    def _summary(row, metadata, pending_check):
        intent_id, intent_json, result_json, unresolved, updated_at = row
        intent, result = json.loads(intent_json), json.loads(result_json)
        official_at, official_detail, check_at, check_detail, stored_at, stored_status = metadata
        official_status = None
        official_verified_at = None
        if official_detail is not None:
            official_status = json.loads(official_detail).get("status")
            official_verified_at = official_at
        elif result.get("status") in OFFICIAL_STATUSES and result.get("order_id") and result.get("evidence", {}).get("matched") is True:
            official_status = result["status"]
        checks = [(check_at, json.loads(check_detail).get("status"))] if check_detail is not None else []
        if stored_at is not None:
            checks.append((stored_at, stored_status))
        if pending_check is not None:
            checks.append(pending_check)
        checked, check_status = sorted(checks, key=lambda item: item[0])[-1] if checks else (None, None)
        return {"intent_id": intent_id, "order_id": result.get("order_id") or None,
                "kind": intent.get("kind", "regular"), "train_code": intent.get("train_code", ""),
                "date": intent.get("date", ""), "from_station": intent.get("from_station", ""),
                "to_station": intent.get("to_station", ""), "seat": intent.get("seat", ""),
                "choices": intent.get("choices") or ([{key: intent.get(key, "") for key in
                    ("train_code", "date", "from_station", "to_station", "seat")}] if intent.get("kind") == "alternate" else []),
                "status": result.get("status", "unknown"), "official_status": official_status,
                "official_verified_at": official_verified_at, "updated_at": updated_at,
                "last_checked_at": checked, "last_check_status": check_status, "observing": False,
                "review": result.get("review", {}), "deadline": intent.get("deadline", ""),
                "new_train_windows": intent.get("new_train_windows", []),
                "recovery_required": bool(unresolved)}

    def history_page(self, *, limit=20, cursor=None, status=None):
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("订单分页大小必须在 1 至 50 之间。")
        if status is not None and (not isinstance(status, str) or status not in STAGES):
            raise ValueError("订单状态筛选无效。")
        position = self._cursor_decode(cursor)
        clauses, params = [], []
        if status:
            clauses.append("json_extract(result,'$.status')=?")
            params.append(status)
        if position:
            clauses.append("(updated_at,intent_id) < (?,?)")
            params.extend(position)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connection() as db:
            rows = db.execute("SELECT intent_id,intent,result,unresolved,updated_at FROM orders" + where +
                              " ORDER BY updated_at DESC,intent_id DESC LIMIT ?", (*params, limit + 1)).fetchall()
            items = self._summaries(rows[:limit], db)
        next_cursor = self._cursor_encode(rows[limit - 1][4], rows[limit - 1][0]) if len(rows) > limit else None
        return {"items": items, "next_cursor": next_cursor}

    def history_detail(self, intent_id):
        if not isinstance(intent_id, str) or not 1 <= len(intent_id) <= 128 or not all(
            char.isalnum() or char in "-_" for char in intent_id
        ):
            raise ValueError("订单标识无效。")
        with self.connection() as db:
            row = db.execute("SELECT intent_id,intent,result,unresolved,updated_at FROM orders WHERE intent_id=?", (intent_id,)).fetchone()
            if row is None:
                raise ValueError("订单记录不存在。")
            summary = self._summaries([row], db)[0]
            raw_events = db.execute("SELECT sequence,at,stage,detail FROM order_events WHERE intent_id=? "
                                    "ORDER BY sequence DESC LIMIT 501", (intent_id,)).fetchall()
            complete = all(db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage=? LIMIT 1",
                                      (intent_id, stage)).fetchone() for stage in ("submitting", "order_result"))
        truncated = len(raw_events) > 500
        raw_events = raw_events[:500]
        events = []
        for sequence, at, stage, detail in reversed(raw_events):
            try:
                metadata = json.loads(detail)
            except (ValueError, TypeError):
                metadata = {}
            official = stage == "order_result" and isinstance(metadata, dict) and metadata.get("official") is True
            result_status = metadata.get("status") if isinstance(metadata, dict) else None
            message = (STAGES.get(result_status, "订单页面核对结果") if stage == "order_result"
                       else EVENT_LABELS.get(stage, STAGES.get(stage, "本地处理记录")))
            events.append({"sequence": sequence, "at": at, "stage": stage,
                           "scope": "official" if official else "local", "message": message})
        return {"summary": summary, "events": events, "history_complete": complete, "events_truncated": truncated}

    def pending(self):
        with self.connection() as db:
            row = db.execute("SELECT intent,config,result,run_id,updated_at FROM orders WHERE unresolved=1").fetchone()
        if not row:
            return None
        return dict(intent=json.loads(row[0]), config=json.loads(row[1]), result=json.loads(row[2]),
                    run_id=row[3], updated_at=row[4])

    def pending_payment_since(self, intent_id):
        with self.connection() as db:
            return db.execute("SELECT MIN(at) FROM order_events WHERE intent_id=? AND stage='order_result' "
                              "AND json_extract(detail,'$.official')=1 AND json_extract(detail,'$.status')='pending_payment'",
                              (intent_id,)).fetchone()[0]

    def claim_payment_urgent(self, intent_id, order_id):
        """Claim a reminder once while the bound order is still pending payment."""
        with self.connection() as db:
            return db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) "
                              "SELECT run_id,intent_id,'payment_urgent',?,?,'{}' FROM orders "
                              "WHERE intent_id=? AND unresolved=1 AND json_extract(result,'$.order_id')=? "
                              "AND json_extract(result,'$.evidence.matched')=1 "
                              "AND json_extract(result,'$.status')='pending_payment' "
                              "AND NOT EXISTS (SELECT 1 FROM order_events "
                              "WHERE intent_id=orders.intent_id AND stage='payment_urgent')",
                              (time.time(), time.monotonic(), intent_id, order_id)).rowcount == 1

    def refresh_review(self, intent, result):
        """Refresh presentation evidence without inventing a status transition."""
        if not result.review or result.evidence.get("matched") is not True:
            return result
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent,result FROM orders WHERE intent_id=? AND unresolved=1", (intent.intent_id,)).fetchone()
            if not row:
                return result
            saved = json.loads(row[1])
            if (OrderIntent.from_dict(json.loads(row[0])) != intent or saved.get("order_id") != result.order_id
                    or not result.order_id or saved.get("status") != result.status):
                return result
            review = {**saved.get("review", {}), **result.review}
            saved["review"] = review
            db.execute("UPDATE orders SET result=?,updated_at=? WHERE intent_id=?",
                       (json.dumps(saved, ensure_ascii=False), time.time(), intent.intent_id))
        return replace(result, review=review)

    def submission_started(self, intent_id):
        with self.connection() as db:
            return self._prefill_click_pending(db, intent_id) or bool(db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN ('regular_submit','alternate_submit','resume_claimed') LIMIT 1", (intent_id,)).fetchone())

    def revise_alternate_deadline(self, intent_id, deadline):
        """An explicit re-selection may amend only an unsubmitted original intent."""
        from railwatch_alternate_options import canonical_deadline, deadline_minutes
        if not isinstance(deadline, str) or not deadline_minutes(deadline):
            raise ValueError("请选择官网提供的截止兑现时间")
        lease = self._try_resume_lease()
        if lease is None:
            raise RuntimeError("订单正在恢复，请稍后重选")
        try:
            with self._ordered_transaction() as db:
                row = db.execute("SELECT intent,config,result,run_id FROM orders WHERE intent_id=? AND unresolved=1", (intent_id,)).fetchone()
                if not row:
                    raise ValueError("待处理订单已变化")
                intent, config, result = json.loads(row[0]), json.loads(row[1]), json.loads(row[2])
                review = result.get("review", {})
                if (intent["kind"] != "alternate" or result.get("order_id") or not review.get("deadline_reselection")
                        or db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN ('regular_submit','alternate_submit','alternate_confirm_attempt','resume_claimed') LIMIT 1", (intent_id,)).fetchone()):
                    raise ValueError("已提交或正在处理的订单不能更改截止兑现时间，请仅核对原订单")
                value = canonical_deadline(deadline)
                if value not in {canonical_deadline(option) for option in review.get("deadline_options", [])}:
                    raise ValueError("所选截止兑现时间不在已读取的官网选项中")
                intent["deadline"] = config["alternate_deadline"] = value
                review.update(deadline=value, success_rate=None, success_rate_status="stale", form_signature="")
                db.execute("UPDATE orders SET intent=?,config=?,result=?,updated_at=? WHERE intent_id=?", (
                    json.dumps(intent, ensure_ascii=False), json.dumps(config, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False), time.time(), intent_id))
                db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)", (
                    row[3], intent_id, "alternate_deadline_reselected", time.time(), time.monotonic(),
                    json.dumps({"deadline": value}, ensure_ascii=False)))
        finally:
            lease.close()

    @staticmethod
    def _prefill_click_pending(db, intent_id):
        """Keep ownership while an entry click may have created an order."""
        attempts, settled = db.execute(
            "SELECT coalesce(sum(stage='prefill_submit'),0),"
            " coalesce(sum(stage IN ('prefill_click_rejected','prefill_official_rejected','prefill_form_opened')),0)"
            " FROM order_events WHERE intent_id=? AND stage IN"
            " ('prefill_submit','prefill_click_rejected','prefill_official_rejected','prefill_form_opened')",
            (intent_id,)).fetchone()
        return attempts > settled

    @staticmethod
    def _confirmation_pending(db, intent_id):
        """True while a confirmation click may have reached the official page.

        Only a click WebDriver refused before dispatch is recorded as rejected,
        so every other attempt keeps the one-confirmation guarantee.
        """
        attempts, rejected = db.execute(
            "SELECT coalesce(sum(stage='alternate_confirm_attempt'),0), coalesce(sum(stage='alternate_confirm_rejected'),0)"
            " FROM order_events WHERE intent_id=? AND stage IN ('alternate_confirm_attempt','alternate_confirm_rejected')",
            (intent_id,)).fetchone()
        return attempts > rejected

    def alternate_confirmation_started(self, intent_id):
        with self.connection() as db:
            return self._confirmation_pending(db, intent_id)

    def dismiss(self, intent_id):
        """Archive a user-dismissed review without claiming any official outcome."""
        lease = self._try_resume_lease()
        if lease is None:
            raise RuntimeError("订单正在恢复处理中，请等待任务结束后再操作。")
        try:
            with self._ordered_transaction() as db:
                row = db.execute("SELECT run_id,result FROM orders WHERE intent_id=? AND unresolved=1", (intent_id,)).fetchone()
                if not row:
                    raise ValueError("待核对记录已变化，请刷新后重试。")
                previous = json.loads(row[1])
                if previous.get("status") not in ("unknown", "verification"):
                    raise ValueError("仅可结束结果不明或需人工核验的记录；待支付订单请继续处理。")
                result = OrderResult("dismissed", "用户结束本地核对，官方订单状态未改变",
                                     order_id=previous.get("order_id", ""), evidence=previous.get("evidence", {}))
                db.execute("UPDATE orders SET result=?,unresolved=0,updated_at=? WHERE intent_id=?",
                           (json.dumps(result.payload(), ensure_ascii=False), time.time(), intent_id))
                db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)",
                           (row[0], intent_id, "dismissed", time.time(), time.monotonic(), '{"user_confirmed":true}'))
        finally:
            lease.close()

    @staticmethod
    def _unbound_kind(db, intent_id):
        row = db.execute("SELECT json_extract(intent,'$.kind') FROM orders WHERE intent_id=? AND unresolved=1 "
                         "AND coalesce(json_extract(result,'$.order_id'),'')=''", (intent_id,)).fetchone()
        return row[0] if row else None

    def claim_resume(self, run_id, intent_id):
        with self._resume_guard:
            if self._resume_owner is not None:
                return False
            lease = self._try_resume_lease()
            if lease is None:
                return False
            try:
                with self._ordered_transaction() as db:
                    db.execute("UPDATE order_events SET stage='resume_released' WHERE stage='resume_claimed'")
                    if not self._unbound_kind(db, intent_id):
                        return False
                    if self._prefill_click_pending(db, intent_id):
                        return False
                    if db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN ('regular_submit','alternate_submit') LIMIT 1", (intent_id,)).fetchone():
                        return False
                    db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)",
                               (run_id, intent_id, "resume_claimed", time.time(), time.monotonic(), "{}"))
                self._resume_owner = (run_id, intent_id, lease)
                return True
            finally:
                if self._resume_owner is None:
                    lease.close()

    def release_resume(self, run_id, intent_id):
        with self._resume_guard:
            if self._resume_owner is None or self._resume_owner[:2] != (run_id, intent_id):
                return
            try:
                with self._ordered_transaction() as db:
                    db.execute("UPDATE order_events SET stage='resume_released' WHERE run_id=? AND intent_id=? AND stage='resume_claimed'", (run_id, intent_id))
            finally:
                self._resume_owner[2].close()
                self._resume_owner = None

    @contextmanager
    def _ordered_transaction(self):
        """One immediate transaction that also carries the buffered telemetry.

        Telemetry is inserted first, so its sequence precedes the caller's
        marker, and it shares the marker's single commit. Hold the buffer
        through the commit: a concurrent review flush must not let a later
        marker overtake the query that produced it. Pruning is left to
        flush_telemetry so it never runs on the submission path.
        """
        with self._telemetry_guard:
            batch, self._telemetry_batch = self._telemetry_batch, []
            try:
                with self.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if batch:
                        try:
                            db.execute("SAVEPOINT telemetry")
                            db.executemany("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) "
                                           "VALUES(?,?,?,?,?,?)", batch)
                            db.execute("RELEASE telemetry")
                        except sqlite3.Error:
                            # Diagnostics must not prevent the durable marker.
                            if db.in_transaction:
                                db.execute("ROLLBACK TO telemetry")
                                db.execute("RELEASE telemetry")
                            else:
                                db.execute("BEGIN IMMEDIATE")
                            self._telemetry_batch = batch + self._telemetry_batch
                            batch = []
                    yield db
            except BaseException:
                # The whole transaction rolled back; keep its telemetry.
                self._telemetry_batch = batch + self._telemetry_batch
                raise

    @staticmethod
    def _insert_event(db, run_id, intent_id, stage, detail=None):
        return db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)",
                          (run_id, intent_id, stage, time.time(), time.monotonic(),
                           json.dumps(detail or {}, ensure_ascii=False))).lastrowid

    def mark(self, run_id, stage, intent_id="", detail=None):
        with self._ordered_transaction() as db:
            if stage in ("prefill_submit", "regular_submit", "alternate_submit", "regular_confirm_attempt", "alternate_confirm_attempt"):
                kind = "alternate" if stage.startswith("alternate_") else "regular"
                if self._unbound_kind(db, intent_id) != kind:
                    raise RuntimeError("提交意图已失效或已绑定官网订单号，请仅核对原订单")
            if stage == "prefill_submit":
                started = db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND"
                                     " (stage IN ('regular_submit','alternate_submit') OR (stage='resume_claimed' AND run_id<>?)) LIMIT 1",
                                     (intent_id, run_id)).fetchone()
                if started or self._prefill_click_pending(db, intent_id):
                    raise RuntimeError("预填点击已尝试或意图不可用，请先核对原订单")
            if stage in ("prefill_click_rejected", "prefill_official_rejected", "prefill_form_opened"):
                if not self._prefill_click_pending(db, intent_id):
                    raise RuntimeError("没有待结算的预填购票点击")
            if stage == "alternate_confirm_attempt":
                submitted = db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage='alternate_submit'", (intent_id,)).fetchone()
                if not submitted or self._confirmation_pending(db, intent_id):
                    raise RuntimeError("候补确认已尝试或意图无效，请仅核对原订单")
            if stage == "alternate_confirm_rejected":
                if not self._confirmation_pending(db, intent_id):
                    raise RuntimeError("没有可撤回的候补确认尝试")
            if stage in ("regular_submit", "alternate_submit"):
                if db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND (stage IN ('regular_submit','alternate_submit') OR (stage='resume_claimed' AND run_id<>?)) LIMIT 1", (intent_id, run_id)).fetchone():
                    raise RuntimeError("提交已开始或由其他恢复任务持有，请核对原订单")
            sequence = self._insert_event(db, run_id, intent_id, stage, detail)
            if stage == "alternate_form":
                db.execute("UPDATE orders SET result=json_set(result,'$.review',json(?)) WHERE intent_id=?",
                           (json.dumps(detail or {}, ensure_ascii=False), intent_id))
            return sequence

    def latest_alternate_options(self):
        with self.connection() as db:
            row = db.execute("SELECT detail FROM order_events WHERE stage IN ('alternate_options','alternate_form') "
                             "ORDER BY sequence DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    def record_telemetry(self, run_id, stage, intent_id="", detail=None):
        """Buffer non-critical timing; submission ownership is always synchronous.

        Never writes: a query click must not wait for the disk. The monitor
        flushes during its waits (flush_due_telemetry) and markers carry the
        buffer in their own commit.
        """
        if stage not in BUFFERED_TELEMETRY_STAGES:
            raise ValueError("仅查询及定时唤醒遥测事件可以批量写入")
        with self._telemetry_guard:
            event = (run_id, intent_id, stage, time.time(), time.monotonic(),
                     json.dumps(detail or {}, ensure_ascii=False))
            self._telemetry_batch.append(event)
            if len(self._telemetry_batch) > self._telemetry_limit:
                self._telemetry_batch = self._telemetry_batch[-self._telemetry_limit:]
        return True

    def flush_due_telemetry(self):
        """Flush once a batch has accumulated; callers use idle waits."""
        with self._telemetry_guard:
            if len(self._telemetry_batch) < self._telemetry_batch_size:
                return 0
            return self.flush_telemetry()

    def flush_telemetry(self):
        with self._telemetry_guard:
            if not self._telemetry_batch:
                return 0
            batch, self._telemetry_batch = self._telemetry_batch, []
            try:
                with self.connection() as db:
                    db.executemany(
                        "INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)",
                        batch,
                    )
                    self._prune_telemetry(db)
            except Exception:
                self._telemetry_batch = batch + self._telemetry_batch
                raise
            return len(batch)

    def _prune_telemetry(self, db):
        db.execute(
            """DELETE FROM order_events
               WHERE stage IN ('query_click','query_result','query_timing')
                 AND sequence <= COALESCE((
                   SELECT sequence FROM order_events
                   WHERE stage IN ('query_click','query_result','query_timing')
                   ORDER BY sequence DESC LIMIT 1 OFFSET ?
                 ), -1)""",
            (self._telemetry_limit,),
        )
