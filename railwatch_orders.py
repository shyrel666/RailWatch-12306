"""Transaction evidence and durable single-account submission ownership."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import base64
import binascii
import json
import hashlib
import math
import re
from datetime import date, datetime, timedelta, timezone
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
ARCHIVE_REVIEW = "archive_manually_reviewed"
MANUAL_REVIEW = "manual_risk_reviewed"
EVENT_LABELS = {ARCHIVE_REVIEW: "已凭独立终态凭证完成人工复核，保留原官网记录",
                MANUAL_REVIEW: "用户已在应用内确认人工核实，解除本地风险锁定（保留原官网记录）",
                "submitting": "订单意图已在本地保存", "regular_submit": "已记录普通单提交尝试",
                "regular_auto_reconcile": "官网暂时异常，自动核对原订单",
                "alternate_confirm_attempt": "已尝试确认原候补订单，后续仅核对结果",
                "alternate_confirm_rejected": "确认按钮被遮挡或已刷新，请人工核对",
                "alternate_choices": "完整候补组合已在本地保存",
                "alternate_options": "已读取官网候补截止选项", "alternate_form": "已核对候补条件和官网预估数据",
                "alternate_quiet_confirm": "已记录静音车厢提示确认尝试",
                "alternate_deadline_reselected": "已为尚未提交的原方案重选截止兑现时间",
                "alternate_submit": "已记录候补单提交尝试", "resume_claimed": "开始恢复原订单",
                "resume_released": "原订单恢复已结束", "dismissed": "用户结束本地核对；官方订单未取消",
                "order_result": "订单页面核对结果", "pending_payment": "官方订单待支付",
                "payment_urgent": "已触发待支付临期提醒",
                "order_timing": "下单分步耗时",
                "prefill_handoff": "预填信息需要人工核实",
                "regular_confirm_attempt": "已记录普通单确认尝试",
                "regular_confirm_dispatched": "已收到确认点击回执，仍需核对官网结果",
                "dispatch_stopped": "已在派发前停止本次尝试",
                "prefill_armed": "官方购票信息预填已就绪",
                "prefill_fallback": "官方预填已回退常规查询",
                "trip_check": "启动前已购行程检查",
                "prefill_submit": "已尝试点击预填购票入口",
                "prefill_click_rejected": "浏览器明确未送达预填购票点击",
                "prefill_official_rejected": "官网已明确拒绝本次预填入口",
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


def precheck_failure(reason, *, sold_out=False, **evidence):
    """Only callers still before a protected dispatch can issue this proof."""
    return OrderResult("sold_out" if sold_out else "not_submitted", reason, no_order=True,
                       evidence={**evidence, "precheck": "candidate_sold_out" if sold_out else "local"})


PAYMENT = "pending_payment"
PROTECTED = {PAYMENT, "active"}
FORMAL = {"regular_submit", "alternate_submit", "regular_confirm_attempt", "alternate_confirm_attempt"}
PREFILL_END = {"prefill_click_rejected", "prefill_form_opened", "prefill_official_rejected"}
ATTEMPTS = FORMAL | {"prefill_submit", "alternate_quiet_confirm"}
ORDER_CHANGED = "ORDER_INTENT_CHANGED：待核对订单已变化，请刷新后重试。"


RECEIPTS = {**dict.fromkeys(PREFILL_END, "prefill_submit"),
            "alternate_confirm_rejected": "alternate_confirm_attempt",
            "alternate_quiet_accepted": "alternate_quiet_confirm", "dispatch_stopped": None}


def _receipt_target(stage, detail):
    if stage == "prefill_official_rejected" and detail.get("kind") not in ("sold_out", "not_on_sale"):
        return None
    if stage == "prefill_click_rejected" and detail.get("kind") not in (
            "ElementClickInterceptedException", "StaleElementReferenceException", "ElementNotInteractableException"):
        return None
    return RECEIPTS[stage] or detail.get("stage")


def _transition(kind, current, status):
    if not current:
        return status == PAYMENT
    if status == current:
        return True
    if current == PAYMENT:
        return status in {"fulfilled", "cancelled", "expired"} or kind == "alternate" and status == "active"
    return current == "active" and status in {"fulfilled", "cancelled", "expired", "failed"}


@dataclass
class _Facts:
    intent: OrderIntent
    config: dict
    result: OrderResult
    unresolved: bool
    run: str
    updated: float
    revision: str = ""
    official: str = ""
    verified_at: float | None = None
    bound: str = ""
    observation: str = ""
    local_status: str = ""
    verification: str = ""
    pending: dict = field(default_factory=dict)
    attempts: set = field(default_factory=set)
    prefill_end: str = ""
    rejection: str = ""
    queued: bool = False
    reserved: bool = False
    legacy: bool = False
    legacy_origin: bool = False
    dismissed: bool = False
    dismissed_observation: str = ""
    post_dismiss_issue: bool = False
    archive_reviewed: bool = False
    manual_reviewed: bool = False
    no_order: bool = False
    incomplete_history: bool = False
    issues: set = field(default_factory=set)
    review_issues: set = field(default_factory=set)

    @property
    def unbound_choices(self):
        return self.intent.kind == "alternate" and self.config.get("alternate_mode") == "multiple" and not self.intent.choices

    def consume(self, seq, stage, at, detail, run):
        if stage == "submitting":
            self.legacy = "ledger_format" not in detail
            if not self.reserved:
                self.legacy_origin = self.legacy
            if (run or not self.legacy) and run != self.run:
                self.issues.add("预留任务不一致")
            if self.reserved:
                self.issues.add("重复预留")
            self.reserved = True
        elif stage in ATTEMPTS:
            # 1.1.x retried clicks only after an explicit refusal. An outstanding
            # attempt can never be overwritten by a later one to hide the gap.
            duplicate = stage in self.attempts and not (
                self.legacy and stage not in self.pending and (
                    stage == "prefill_submit" and self.prefill_end == "prefill_click_rejected"
                    or stage == "alternate_confirm_attempt"))
            owner = self.run if self.legacy and not run else run
            if duplicate or self.official or self.dismissed or owner != self.run:
                self.issues.add("尝试冲突")
            self.attempts.add(stage)
            # 1.1.x recorded accepting the quiet-car notice, never a receipt.
            # It preceded submission. Keep the attempt and its owner checks.
            if not (self.legacy and self.intent.kind == "alternate" and stage == "alternate_quiet_confirm"):
                self.pending[stage] = (str(seq), owner)
            if stage == "prefill_submit":
                self.prefill_end = self.rejection = ""
        elif stage in RECEIPTS:
            target = _receipt_target(stage, detail)
            if (self.legacy and not self.unresolved and stage in PREFILL_END
                    and "marker_sequence" not in detail and "kind" not in detail):
                target = "prefill_submit"
            pending = self.pending.get(target)
            if (self.legacy and "marker_sequence" not in detail
                    and stage in PREFILL_END | {"alternate_confirm_rejected"}):
                # Read compatibility only. mark() always requires the exact
                # sequence, even on an upgraded database.
                paired = pending and int(pending[0]) < seq and (not run or run == pending[1])
            else:
                paired = pending == (detail.get("marker_sequence"), run)
            if target not in ATTEMPTS or not paired:
                self.issues.add("尝试回执无法匹配")
                return
            del self.pending[target]
            if target == "prefill_submit":
                self.prefill_end, self.rejection = stage, detail.get("kind", "")
        elif stage in ("regular_confirm_dispatched", "regular_auto_reconcile"):
            if "regular_confirm_attempt" not in self.attempts:
                self.issues.add("确认回执缺少尝试标记")
        elif stage in OFFICIAL_STATUSES and not self.official:
            self.issues.add("官网状态缺少匹配证明")
        elif stage == "dismissed":
            if detail.get("user_confirmed") is True:
                self.dismissed = True
                self.dismissed_observation = self.local_status
        elif stage == "order_result":
            status = detail.get("status")
            # Old order_result rows held just status and official. A partial
            # modern event must not inherit the less expressive legacy rules.
            legacy_result = self.legacy and set(detail) in ({"status", "official"}, {"status", "official", "order_id"})
            if not legacy_result:
                self.legacy = False
            self.local_status = status
            self.observation = detail.get("observation", status)
            self.verification = detail.get("verification", "")
            if detail.get("incomplete_history"):
                self.incomplete_history = True
            was_queued = self.queued
            queue_now = detail.get("queue_observed")
            if queue_now is None:
                queue_now = (bool(detail.get("queue")) and not was_queued) or status in ("queuing", "queueFailed")
            else:
                queue_now = bool(queue_now) or status in ("queuing", "queueFailed")
            if detail.get("queue") or status in ("queuing", "queueFailed"):
                self.queued = True
            if self.dismissed and queue_now:
                self.post_dismiss_issue = True
            if self.dismissed and detail.get("official") is not True and status not in ("unknown", "verification", "dismissed") and status != self.official:
                self.post_dismiss_issue = True
            if detail.get("official") is True:
                # Old events only have status + official. Never invent an ID.
                oid = self.bound if legacy_result and "order_id" not in detail else detail.get("order_id")
                if not oid or self.bound and self.bound != oid:
                    self.issues.add("官网身份不完整或冲突")
                    return
                if (self.intent.kind == "alternate" and self.official == PAYMENT and status == "fulfilled"
                        and not legacy_result and detail.get("fulfillment_verified") is not True):
                    self.issues.add("缺少同单兑现证明")
                    return
                if not _transition(self.intent.kind, self.official, status):
                    if self.official == "active" and status == PAYMENT:
                        self.verification = "stale"
                        return
                    self.issues.add("官网状态冲突")
                    return
                self.official, self.bound, self.verified_at = status, oid, at
                self.queued = False
                self.pending.clear()
            elif status in OFFICIAL_STATUSES and status != self.official:
                self.issues.add("官网状态缺少匹配证明")
            elif status in ("sold_out", "not_submitted"):
                basis = detail.get("basis")
                verified = (basis == "verifiedRejection" and self.prefill_end == "prefill_official_rejected"
                            and (status, self.rejection) in (("sold_out", "sold_out"), ("not_submitted", "not_on_sale")))
                local = (basis == "localPrecheck" and not self.attempts & FORMAL and
                         (status, self.result.evidence.get("precheck")) in (
                             ("not_submitted", "local"), ("sold_out", "candidate_sold_out")))
                refused = status == "not_submitted" and (basis, self.prefill_end) in (
                    ("refusedBeforeDispatch", "prefill_click_rejected"), ("stoppedBeforeDispatch", "dispatch_stopped"))
                legacy_closed = (legacy_result and detail["official"] is False and not self.unresolved
                                 and self.result.status == status and self.result.no_order is True
                                 and not self.attempts & FORMAL and not self.official
                                 and (self.prefill_end != "prefill_official_rejected" or not self.rejection
                                      or (status, self.rejection) in (("sold_out", "sold_out"), ("not_submitted", "not_on_sale"))))
                self.no_order = (legacy_closed or verified or local or refused) and not (self.pending or self.bound or self.queued)
        elif stage in ("queuing", "queueFailed"):
            self.queued = True
            if self.dismissed:
                self.post_dismiss_issue = True

    @property
    def can_dismiss(self):
        return (self.unresolved and self.result.status in ("unknown", "verification")
                and not (self.bound or self.official or self.pending or self.queued or self.issues
                         or not self.reserved or self.dismissed or self.unbound_choices))

    def manual_resolve_after(self, at=None):
        """Earliest timestamp when a protected official order may be manually resolved."""
        if self.official not in PROTECTED:
            return None
        now = time.time() if at is None else at
        gate = None
        if self.official == PAYMENT:
            if self.dates_expired(now, days=0):
                return None
            review = self.result.review if isinstance(self.result.review, dict) else {}
            deadline = review.get("payment_deadline_at")
            if type(deadline) in (int, float) and math.isfinite(deadline) and deadline > 0:
                gate = float(deadline)
            else:
                anchor = self.verified_at if self.verified_at is not None else self.updated
                if type(anchor) in (int, float) and math.isfinite(anchor):
                    gate = float(anchor) + (30 * 60 if self.intent.kind == "alternate" else 45 * 60)
        elif self.official == "active":
            beijing = timezone(timedelta(hours=8))
            match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})\s+([01]\d|2[0-3]):([0-5]\d)",
                                 str(self.intent.deadline or "").strip())
            if match:
                try:
                    gate = datetime(*(int(part) for part in match.groups()), tzinfo=beijing).timestamp()
                except ValueError:
                    gate = None
            if gate is None:
                try:
                    dates = [date.fromisoformat(c.date) for c in self.intent.combinations]
                    dates.extend(date.fromisoformat(w.date) for w in self.intent.new_train_windows)
                    if dates:
                        latest = max(dates)
                        gate = datetime(latest.year, latest.month, latest.day, 23, 59, 59, tzinfo=beijing).timestamp()
                except (ValueError, TypeError):
                    gate = None
        if gate is not None and now < gate:
            return gate
        return None

    @property
    def can_manual_resolve(self):
        return not self.can_dismiss and (self.unresolved or bool(self.risks())) and self.manual_resolve_after() is None

    def dates_expired(self, at=None, *, days=30):
        try:
            dates = [date.fromisoformat(c.date) for c in self.intent.combinations]
            dates.extend(date.fromisoformat(w.date) for w in self.intent.new_train_windows)
        except (ValueError, TypeError):
            return False
        if not dates:
            return False
        now = time.time() if at is None else at
        return max(dates) + timedelta(days=days) < datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date()

    def reviewable_archive(self, at):
        # Expiry of the website search window alone is never evidence.
        if (self.unresolved or self.archive_reviewed or self.manual_reviewed or not self.dismissed or not self.reserved
                or not self.bound or self.bound != self.result.order_id or self.result.status != "dismissed"
                or self.official not in PROTECTED or self.unbound_choices or self.pending or self.issues or self.queued
                or self.intent.kind not in ("regular", "alternate")):
            return False
        return self.dates_expired(at, days=30)

    def risks(self, *, selecting=False):
        if not self.unresolved and self.manual_reviewed:
            return sorted(self.review_issues)
        issues = self.issues | self.review_issues
        if not self.reserved or (self.unbound_choices and not selecting) or self.intent.kind not in ("alternate", "regular"):
            issues.add("意图或组合不完整")
        if not self.unresolved and not self.archive_reviewed:
            legacy_clean = (
                self.legacy_origin and self.dismissed and self.reserved
                and not issues and not self.unbound_choices
                and self.intent.kind in ("alternate", "regular")
            )
            legacy_unbound_dismissed = (
                legacy_clean and not self.bound and not self.official
                and not self.post_dismiss_issue
                and self.result.status == "dismissed"
                and self.dismissed_observation in ("unknown", "verification")
                and (not self.queued or self.dates_expired(days=0))
            )
            legacy_expired_dismissed = (
                legacy_clean and bool(self.bound) and self.official in PROTECTED
                and not self.post_dismiss_issue
                and self.dates_expired(days=30)
            )
            if not (legacy_unbound_dismissed or legacy_expired_dismissed):
                if self.official in PROTECTED:
                    issues.add("待支付或生效后缺少可信终态")
                if self.pending or self.queued:
                    issues.add("尝试或排队未结算")
                if self.official in TERMINAL:
                    if self.result.status != self.official or self.result.order_id != self.bound or self.dismissed and self.local_status != self.official:
                        issues.add("终态与记录冲突")
                elif not self.official and not (
                        self.result.status == "dismissed" and self.dismissed and not self.bound
                        and self.local_status in ("unknown", "verification")
                        or self.result.status in ("sold_out", "not_submitted") and self.no_order
                        and not self.bound and self.result.no_order):
                    issues.add("缺少完整结算证据")
        return sorted(issues)

    def projection(self):
        return {"order_revision": self.revision, "can_dismiss": self.can_dismiss,
                "can_manual_resolve": self.can_manual_resolve,
                "manual_resolve_after": self.manual_resolve_after(),
                "official_status": self.official or None, "verification": self.verification,
                "last_observation": self.observation or None, "history_risks": self.risks()}

    def effective(self):
        if self.official:
            return replace(self.result, status=self.official, order_id=self.bound, no_order=False)
        return self.result


class OrderJournal:
    """Commit intent before clicking. An unresolved intent blocks every new submission.

    Connections are short lived so shutdown, export and Windows temporary-directory
    cleanup never depend on GC. SQLite's write lock also protects two app processes.
    """
    def __init__(self, filename, *, telemetry_batch_size=64, telemetry_limit=20_000):
        self.filename = str(filename)
        self._scan_state = "pending"
        self._risks = {}
        self._scan_guard = threading.Lock()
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
                CREATE INDEX IF NOT EXISTS order_events_intent_sequence ON order_events(intent_id,sequence);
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
                    db.execute("UPDATE order_events SET stage='resume_released' WHERE stage='resume_claimed' AND intent_id IN (SELECT intent_id FROM orders WHERE unresolved=1)")
            finally:
                lease.close()

        self.scan_history()

    @contextmanager
    def review_lease(self):
        lease = self._try_resume_lease()
        if lease is None:
            raise RuntimeError("订单正在核对，请稍后再试。")
        try:
            yield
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

    @staticmethod
    def _facts(db, intent_id):
        row = db.execute("SELECT intent,config,result,unresolved,run_id,updated_at FROM orders WHERE intent_id=?",
                         (intent_id,)).fetchone()
        if not row:
            raise ValueError(ORDER_CHANGED)
        facts = _Facts(OrderIntent.from_dict(json.loads(row[0])), json.loads(row[1]),
                       OrderResult(**json.loads(row[2])), bool(row[3]), row[4], row[5])
        if (facts.intent.intent_id != intent_id or row[3] not in (0, 1)
                or not all((facts.intent.train_code, facts.intent.seat, facts.intent.date, facts.intent.from_station,
                            facts.intent.to_station, facts.intent.passengers, facts.run))):
            facts.issues.add("意图身份异常")
        if facts.result.evidence.get("matched") is True:
            facts.bound = facts.result.order_id
        elif facts.result.order_id or facts.result.status in OFFICIAL_STATUSES:
            facts.issues.add("缺少官网匹配证据")
        digest = hashlib.sha256(json.dumps(row).encode())
        seq = 0
        cursor = db.execute("SELECT sequence,stage,at,detail,run_id FROM order_events "
                            "WHERE intent_id=? ORDER BY sequence", (intent_id,))
        while batch := cursor.fetchmany(128):
            for event in batch:
                previous = seq
                seq, stage, at, raw, run = event
                detail = json.loads(raw)
                if stage == ARCHIVE_REVIEW:
                    terminal = detail.get("terminal")
                    if (facts.reviewable_archive(at) and run == facts.run
                            and detail.get("revision") == f"{previous}-{digest.hexdigest()}"
                            and detail.get("confirmed") is True and detail.get("order_id") == facts.bound
                            and re.fullmatch("[0-9a-f]{64}", detail.get("proof_sha256", ""))
                            and terminal in TERMINAL and _transition(facts.intent.kind, facts.official, terminal)):
                        facts.archive_reviewed = True
                    else:
                        facts.issues.add("人工复核凭证与原始记录不符")
                elif stage == MANUAL_REVIEW:
                    if (not facts.unresolved and not facts.manual_reviewed and not facts.archive_reviewed
                            and run == facts.run
                            and detail.get("revision") == f"{previous}-{digest.hexdigest()}"
                            and detail.get("user_confirmed") is True
                            and detail.get("order_id", "") == facts.bound):
                        facts.manual_reviewed = True
                        facts.review_issues.clear()
                    else:
                        facts.review_issues.add("人工核实记录与原始记录不符")
                elif facts.archive_reviewed:
                    facts.issues.add("人工复核后记录发生变化")
                    facts.archive_reviewed = False
                elif facts.manual_reviewed:
                    facts.review_issues.add("人工核实后记录发生变化")
                    facts.manual_reviewed = False
                digest.update(json.dumps(event).encode())
                facts.consume(seq, stage, at, detail, run)
        if facts.result.evidence.get("queue") in ("queuing", "queueFailed"):
            facts.queued = True
        if facts.unresolved and facts.result.status in ("unknown", "verification") and not facts.local_status:
            facts.incomplete_history = True
        if facts.incomplete_history:
            facts.issues.add("原核对记录不完整")
        if facts.bound and not facts.official:
            facts.issues.add("缺少官网状态链")
            if facts.result.status in OFFICIAL_STATUSES:
                facts.official = facts.result.status
        facts.revision = f"{seq}-{digest.hexdigest()}"
        return facts

    def _scan(self, db, *, selecting=None):
        # A write gate repeats the complete snapshot check under BEGIN IMMEDIATE,
        # including in-place changes below the high water.
        risks = {}
        cursor = db.execute("SELECT intent_id FROM orders ORDER BY intent_id")
        while rows := cursor.fetchmany(64):
            for (key,) in rows:
                try:
                    reasons = self._facts(db, key).risks(selecting=key == selecting)
                    if reasons:
                        risks[key] = reasons
                except (ValueError, TypeError, KeyError, AttributeError):
                    risks[key] = ["原始订单记录不完整，请保全数据并人工核实"]
        return risks

    def scan_history(self):
        if not self._scan_guard.acquire(blocking=False):
            return {"state": "pending", "count": None}
        self._scan_state = "pending"
        try:
            with self.connection() as db:
                db.execute("BEGIN")
                risks = self._scan(db)
            self._risks = risks
            self._scan_state = "blocked" if risks else "clear"
        except Exception:
            self._scan_state = "failed"
        finally:
            self._scan_guard.release()
        return self.history_scan

    @property
    def history_scan(self):
        state = self._scan_state
        return {"state": state, "count": len(self._risks) if state in ("clear", "blocked") else None}

    def _require_clear(self, db, *, selecting=None):
        if self._scan_state == "clear" and self._scan_guard.acquire(blocking=False):
            try:
                if self._scan_state == "clear":
                    # The quiet notice can precede the multi-choice editor.
                    self._risks = self._scan(db, selecting=selecting)
                    if not self._risks:
                        return
                    self._scan_state = "blocked"
            except Exception:
                self._scan_state = "failed"
                raise
            finally:
                self._scan_guard.release()
        raise RuntimeError("历史订单检查尚未通过，请在订单中心逐项核对并保全数据。")

    def require_clear(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_clear(db)
            if db.execute("SELECT 1 FROM orders WHERE unresolved=1").fetchone():
                raise RuntimeError("存在待支付或待核对订单，请先继续核对。")

    def begin(self, run_id, intent, config, found=None):
        """Claim submission with one commit: telemetry, intent, submitting and the hit marker."""
        order_config = dict(config)
        order_config.pop("maintenance_sleep", None)
        with self._ordered_transaction() as db:
            if db.execute("SELECT 1 FROM orders WHERE unresolved=1").fetchone():
                raise RuntimeError("存在未核对或待支付的订单，请先继续核对，禁止重复提交。")
            self._require_clear(db)
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?)", (
                intent.intent_id, run_id, json.dumps(asdict(intent), ensure_ascii=False),
                json.dumps(order_config, ensure_ascii=False), json.dumps(OrderResult("submitting").payload()), 1, time.time()))
            self._insert_event(db, run_id, intent.intent_id, "submitting", {"ledger_format": 2})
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
            if db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN "
                          "('resume_claimed','resume_released')", (intent.intent_id,)).fetchone():
                raise RuntimeError("核对不能修改候补组合")
            if saved.choices or db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN "
                                           "('regular_submit','alternate_submit') LIMIT 1", (intent.intent_id,)).fetchone():
                raise RuntimeError("候补组合已绑定或已开始提交")
            # Only the choices may change, plus the windows narrowing to their dates.
            if (saved.kind != "alternate" or intent != replace(saved, choices=intent.choices).for_choice_dates()
                    or config.get("alternate_mode") != "multiple" or result.get("order_id")
                    or result.get("status") != "submitting"
                    or not intent.choices or not AlternatePlan(saved, config).validate(intent.combinations)):
                raise ValueError("候补组合超出已保存的授权范围")
            db.execute("UPDATE orders SET intent=?,updated_at=? WHERE intent_id=?",
                       (json.dumps(asdict(intent), ensure_ascii=False), time.time(), intent.intent_id))
            db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)",
                       (row[3], intent.intent_id, "alternate_choices", time.time(), time.monotonic(),
                        json.dumps({"count": len(intent.combinations)})))

    @staticmethod
    def _no_order_basis(facts, result):
        if (not result.no_order or facts.unbound_choices or not facts.reserved or facts.bound or facts.official or facts.issues
                or facts.pending or facts.queued or facts.dismissed or not facts.unresolved
                or facts.result.status != "submitting"):
            return ""
        if facts.prefill_end == "prefill_official_rejected":
            if (result.status, facts.rejection) in (("sold_out", "sold_out"), ("not_submitted", "not_on_sale")):
                return "verifiedRejection"
            return ""
        if facts.prefill_end in ("prefill_click_rejected", "dispatch_stopped") and result.status == "not_submitted":
            return "refusedBeforeDispatch" if facts.prefill_end == "prefill_click_rejected" else "stoppedBeforeDispatch"
        if facts.attempts & FORMAL:
            return ""
        precheck = result.evidence.get("precheck")
        if (result.status, precheck) in (("not_submitted", "local"), ("sold_out", "candidate_sold_out")):
            return "localPrecheck"
        return ""

    def record(self, intent, result, *, expected_revision=None):
        """Commit the observation separately from the last trusted official fact."""
        if result.status not in STAGES or result.status in ("submitting", "dismissed", "alternate_pending_payment"):
            raise ValueError("未知订单状态")
        with self._ordered_transaction() as db:
            facts = self._facts(db, intent.intent_id)
            if facts.intent != intent:
                raise ValueError("订单核对必须使用已保存的完整候补组合")
            if (not facts.unresolved and facts.official not in TERMINAL and (not facts.risks() or expected_revision is None)
                    or expected_revision is not None and facts.revision != expected_revision):
                raise ValueError(ORDER_CHANGED)
            previous, observed = facts.effective(), result.status
            queue = result.evidence.get("queue") in ("queuing", "queueFailed")
            official, verification, basis = False, "", ""
            if observed in OFFICIAL_STATUSES:
                match = (bool(result.order_id) and result.evidence.get("matched") is True
                         and not facts.issues and facts.reserved and not facts.unbound_choices and not queue and not result.evidence.get("conflict")
                         and (not facts.bound or result.order_id == facts.bound))
                direct = intent.kind == "alternate" and facts.official == PAYMENT and observed == "fulfilled"
                official = (match and _transition(intent.kind, facts.official, observed)
                            and (not direct or result.evidence.get("fulfillment_verified") is True))
                if not official:
                    verification = "stale" if match and facts.official and observed == PAYMENT else "conflict"
                    result = OrderResult("unknown", "官网订单证据不完整、已过期或与原订单不符，请人工核对")
            elif observed in ("sold_out", "not_submitted"):
                basis = self._no_order_basis(facts, result)
                if not basis:
                    result = OrderResult("unknown", "尚未确认没有已创建的订单")
                else:
                    result = replace(result, evidence={**result.evidence, "no_order_basis": basis})
            if not facts.unresolved and not official:
                result = facts.result
            elif result.status in ("unknown", "verification"):
                verification = verification or result.status
                result = previous if facts.official else replace(result, order_id="", evidence={}, no_order=False)
            prev_review = previous.review if isinstance(previous.review, dict) else {}
            next_review = result.review if isinstance(result.review, dict) else {}
            review = {**prev_review, **next_review}
            if verification and review.get("success_rate") is not None:
                review["success_rate_status"] = "stale"
            result = replace(result, review=review)
            unresolved = facts.unresolved and result.status not in TERMINAL
            db.execute("UPDATE orders SET result=?,unresolved=?,updated_at=? WHERE intent_id=?", (
                json.dumps(result.payload(), ensure_ascii=False), int(unresolved), time.time(), intent.intent_id))
            detail = {"status": result.status, "official": official, "observation": observed,
                      "verification": verification, "queue": queue or (facts.queued and not official),
                      "queue_observed": bool(queue)}
            if facts.incomplete_history:
                detail["incomplete_history"] = True
            if official:
                detail["order_id"] = result.order_id
                if result.evidence.get("fulfillment_verified") is True:
                    detail["fulfillment_verified"] = True
            if basis:
                detail["basis"] = basis
            self._insert_event(db, facts.run, intent.intent_id, "order_result", detail)
        if not facts.unresolved or self._scan_state == "blocked":
            self.scan_history()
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
            SELECT o.intent_id,official.at,official.detail,latest.at,latest.detail,c.checked_at,c.status,
                   EXISTS(SELECT 1 FROM order_events WHERE intent_id=o.intent_id AND stage=?),
                   EXISTS(SELECT 1 FROM order_events WHERE intent_id=o.intent_id AND stage=?),
                   EXISTS(SELECT 1 FROM order_events WHERE intent_id=o.intent_id AND stage='dismissed')
            FROM orders AS o
            LEFT JOIN order_events AS official ON official.sequence=(
                SELECT sequence FROM order_events INDEXED BY order_events_official_latest
                WHERE intent_id=o.intent_id AND stage='order_result'
                AND json_extract(detail,'$.official')=1 ORDER BY sequence DESC LIMIT 1)
            LEFT JOIN order_events AS latest ON latest.sequence=(
                SELECT sequence FROM order_events WHERE intent_id=o.intent_id AND stage='order_result'
                ORDER BY sequence DESC LIMIT 1)
            LEFT JOIN order_checks AS c ON c.intent_id=o.intent_id
            WHERE o.intent_id IN (""" + placeholders + ")", [ARCHIVE_REVIEW, MANUAL_REVIEW, *(row[0] for row in rows)]).fetchall()
        reviewed = {item[0] for item in metadata if item[-3]}
        manual_reviewed = {item[0] for item in metadata if item[-2]}
        has_dismissed = {item[0] for item in metadata if item[-1]}
        by_id = {item[0]: item[1:-3] for item in metadata}
        with self._checks_guard:
            pending = {row[0]: self._pending_checks.get(row[0]) for row in rows}
        items = []
        for row in rows:
            try:
                item = self._summary(row, by_id.get(row[0], (None,) * 6), pending[row[0]])
            except (ValueError, TypeError, KeyError, AttributeError):
                # Keep other risks visible when one legacy intent cannot be
                # decoded. No revision is granted for the damaged record.
                item = self._summary((row[0], "{}", "{}", row[3], row[4]), (None,) * 6, None)
                item.update(history_risks=["原始订单记录不完整，请保全数据并人工核实"])
            item["can_dismiss"] = False
            item["can_manual_resolve"] = False
            item["manual_resolve_after"] = None
            need_facts = bool(row[3] or row[0] in self._risks or row[0] in reviewed or row[0] in manual_reviewed)
            if need_facts:
                try:
                    facts = self._facts(db, row[0])
                    projection = facts.projection() if (row[3] or row[0] in self._risks) else None
                    effective_status = facts.effective().status if row[3] else None
                except (ValueError, TypeError, KeyError, AttributeError):
                    item.update(history_risks=["原始订单记录不完整，请保全数据并人工核实"])
                    items.append(item)
                    continue
                if not row[3] and row[0] not in self._risks and self._scan_state in ("clear", "blocked"):
                    if facts.archive_reviewed:
                        item["archive_reviewed"] = True
                    if facts.manual_reviewed:
                        item["manual_reviewed"] = True
                    if ((facts.archive_reviewed or facts.manual_reviewed or row[0] in has_dismissed)
                            and item["status"] not in TERMINAL and item["official_status"] not in TERMINAL):
                        item["status"] = "dismissed"
                if projection is not None:
                    item.update(projection, official_verified_at=facts.verified_at, order_id=facts.bound or None)
                    if effective_status is not None:
                        item["status"] = effective_status
            elif (not row[3] and row[0] not in self._risks and self._scan_state in ("clear", "blocked")
                    and row[0] in has_dismissed and item["status"] not in TERMINAL and item["official_status"] not in TERMINAL):
                item["status"] = "dismissed"
            items.append(item)
        return items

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
        elif (result.get("status") in OFFICIAL_STATUSES and result.get("order_id")
              and isinstance(result.get("evidence"), dict) and result["evidence"].get("matched") is True):
            official_status = result["status"]
        checks = [(check_at, json.loads(check_detail).get("observation", json.loads(check_detail).get("status")))] if check_detail is not None else []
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
                "review": result.get("review") if isinstance(result.get("review"), dict) else {}, "deadline": intent.get("deadline", ""),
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
            db.execute("BEGIN")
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
            db.execute("BEGIN")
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
            events.append({"sequence": str(sequence), "at": at, "stage": stage,
                           "scope": "official" if official else "local", "message": message})
        return {"summary": summary, "events": events, "history_complete": complete, "events_truncated": truncated}

    def review_target(self, intent_id=None):
        with self.connection() as db:
            db.execute("BEGIN")
            if intent_id is None:
                row = db.execute("SELECT intent_id FROM orders WHERE unresolved=1").fetchone()
                if not row:
                    return None
                intent_id = row[0]
            facts = self._facts(db, intent_id)
            if not facts.unresolved and not facts.risks():
                raise ValueError(ORDER_CHANGED)
            return dict(intent=json.loads(json.dumps(asdict(facts.intent))), config=facts.config,
                        result=facts.effective().payload(), run_id=facts.run, updated_at=facts.updated,
                        unresolved=facts.unresolved, **facts.projection())

    def pending(self):
        return self.review_target()

    def risk_page(self, limit=20, cursor=None):
        if type(limit) is not int or not 1 <= limit <= 50 or cursor is not None and not isinstance(cursor, str):
            raise ValueError("历史风险分页参数无效")
        risks = self._risks
        keys = [key for key in risks if cursor is None or key > cursor]
        items = []
        with self.connection() as db:
            db.execute("BEGIN")
            for key in keys[:limit]:
                row = db.execute("SELECT intent_id,intent,result,unresolved,updated_at FROM orders WHERE intent_id=?",
                                 (key,)).fetchone()
                if row:
                    item = self._summaries([row], db)[0]
                    items.append({**item, "history_risks": risks[key], "can_dismiss": False})
        return {"items": items, "next_cursor": keys[limit - 1] if len(keys) > limit else None}

    def pending_payment_since(self, intent_id):
        with self.connection() as db:
            row = db.execute("SELECT at FROM order_events WHERE intent_id=? AND stage='order_result' "
                             "AND json_extract(detail,'$.official')=1 AND json_extract(detail,'$.status')='pending_payment' "
                             "ORDER BY sequence LIMIT 1", (intent_id,)).fetchone()
            return row[0] if row else None

    def claim_notification(self, intent_id, stage, event_type, channel):
        """Claim before transport. A run-level marker must not change the order revision."""
        expected = PAYMENT if stage in ("payment_urgent", "alternate_pending_payment") else stage
        # No endpoint, body, credential or passenger data is needed for recovery.
        key = hashlib.sha256(json.dumps([intent_id, stage, event_type, channel]).encode()).hexdigest()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            facts = self._facts(db, intent_id)
            if (facts.issues or facts.manual_reviewed or facts.archive_reviewed
                    or (expected in PROTECTED and not facts.unresolved)
                    or facts.official != expected or expected not in (PAYMENT, "active", "fulfilled")):
                return False
            if db.execute("SELECT 1 FROM order_events WHERE run_id=? AND stage='notification_claim' "
                          "AND json_extract(detail,'$.key')=?", (facts.run, key)).fetchone():
                return False
            self._insert_event(db, facts.run, None, "notification_claim", {"key": key})
            return True

    def claim_payment_urgent(self, intent_id, order_id):
        """Claim a reminder once while the bound order is still pending payment."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                facts = self._facts(db, intent_id)
            except ValueError:
                return False
            if not facts.unresolved or facts.official != PAYMENT or facts.bound != order_id or facts.issues:
                return False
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
        raise ValueError("核对不能修改候补截止时间，请结束风险后重新编辑并授权。")

    @classmethod
    def _prefill_click_pending(cls, db, intent_id):
        facts = cls._facts(db, intent_id)
        return "prefill_submit" in facts.pending or bool(facts.issues)

    @classmethod
    def _confirmation_pending(cls, db, intent_id):
        return "alternate_confirm_attempt" in cls._facts(db, intent_id).pending

    def alternate_confirmation_started(self, intent_id):
        with self.connection() as db:
            return self._confirmation_pending(db, intent_id)

    def dismiss(self, intent_id, expected_revision=None):
        """Archive a user-dismissed review without claiming any official outcome."""
        lease = self._try_resume_lease()
        if lease is None:
            raise RuntimeError("订单正在恢复处理中，请等待任务结束后再操作。")
        try:
            with self._ordered_transaction() as db:
                facts = self._facts(db, intent_id)
                if not facts.can_dismiss:
                    raise ValueError("官网订单、排队或尝试仍需核对，不能归档。")
                if expected_revision != facts.revision:
                    raise ValueError(ORDER_CHANGED)
                previous = facts.result.payload()
                result = OrderResult("dismissed", "用户结束本地核对，官方订单状态未改变",
                                     order_id=previous.get("order_id", ""), evidence=previous.get("evidence", {}))
                db.execute("UPDATE orders SET result=?,unresolved=0,updated_at=? WHERE intent_id=?",
                           (json.dumps(result.payload(), ensure_ascii=False), time.time(), intent_id))
                db.execute("INSERT INTO order_events(run_id,intent_id,stage,at,monotonic,detail) VALUES(?,?,?,?,?,?)",
                           (facts.run, intent_id, "dismissed", time.time(), time.monotonic(), '{"user_confirmed":true}'))
        finally:
            lease.close()

    def manual_resolve(self, intent_id, expected_revision=None):
        """Record explicit in-app user verification to clear a stuck order or historical risk."""
        lease = self._try_resume_lease()
        if lease is None:
            raise RuntimeError("订单正在恢复处理中，请等待任务结束后再操作。")
        try:
            with self._ordered_transaction() as db:
                facts = self._facts(db, intent_id)
                if not facts.can_manual_resolve:
                    raise ValueError("当前订单状态暂不支持手动解除，请刷新或等待截止后再核实。")
                if expected_revision != facts.revision:
                    raise ValueError(ORDER_CHANGED)
                previous_status = facts.result.status
                previous_reason = facts.result.reason
                if facts.unresolved or facts.result.status not in TERMINAL:
                    previous = facts.result.payload()
                    result = OrderResult(
                        "dismissed",
                        "用户已在应用内确认人工核实，官方订单状态未改变",
                        order_id=facts.bound,
                        evidence=previous.get("evidence", {}) if facts.bound else {},
                        review=previous.get("review", {}),
                    )
                    db.execute(
                        "UPDATE orders SET result=?,unresolved=0,updated_at=? WHERE intent_id=?",
                        (json.dumps(result.payload(), ensure_ascii=False), time.time(), intent_id),
                    )
                    post = self._facts(db, intent_id)
                else:
                    post = facts
                self._insert_event(db, post.run, intent_id, MANUAL_REVIEW, {
                    "revision": post.revision,
                    "order_id": post.bound,
                    "official_status": post.official,
                    "previous_status": previous_status,
                    "previous_reason": previous_reason,
                    "user_confirmed": True,
                    "source": "in_app",
                })
                if self._facts(db, intent_id).risks():
                    raise ValueError("人工核实记录校验未通过，保留原风险。")
        finally:
            lease.close()
        self.scan_history()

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
                    db.execute("UPDATE order_events SET stage='resume_released' WHERE stage='resume_claimed' AND intent_id IN (SELECT intent_id FROM orders WHERE unresolved=1)")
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
        if intent_id and stage in (ARCHIVE_REVIEW, MANUAL_REVIEW, "submitting", "order_result", "dismissed", "resume_claimed", "resume_released"):
            raise ValueError("请通过订单事务写入此事件")
        with self._ordered_transaction() as db:
            if stage in ATTEMPTS:
                if self._unbound_kind(db, intent_id) != ("alternate" if stage.startswith("alternate_") else "regular"):
                    raise RuntimeError("提交意图已失效或已绑定官网订单号，请仅核对原订单")
                self._require_clear(db, selecting=intent_id if stage == "alternate_quiet_confirm" else None)
                facts = self._facts(db, intent_id)
                if (not facts.reserved or facts.issues or facts.run != run_id or facts.official or facts.queued or facts.result.status != "submitting"
                        or db.execute("SELECT 1 FROM order_events WHERE intent_id=? AND stage IN "
                                      "('resume_claimed','resume_released')", (intent_id,)).fetchone()):
                    raise RuntimeError("原执行授权已失效，请仅核对")
                if stage in facts.attempts:
                    raise RuntimeError("提交已开始，请仅核对原订单")
                if stage == "prefill_submit" and facts.attempts or stage in FORMAL and facts.unbound_choices:
                    raise RuntimeError("候选已尝试或组合尚未绑定")
                if stage.endswith("_confirm_attempt") and stage.replace("_confirm_attempt", "_submit") not in facts.pending:
                    raise RuntimeError("缺少本次表单提交")
            if stage in RECEIPTS:
                detail = detail or {}
                target = _receipt_target(stage, detail)
                facts = self._facts(db, intent_id)
                if (not facts.unresolved or target not in ATTEMPTS or facts.official
                        or facts.pending.get(target) != (detail.get("marker_sequence"), run_id)):
                    raise RuntimeError("尝试标记与回执不匹配，禁止解除未决")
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
