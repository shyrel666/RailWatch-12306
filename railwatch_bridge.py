"""UI-independent RailWatch bridge for Electron and other frontends."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from dataclasses import asdict, dataclass, replace
from copy import deepcopy
from functools import wraps
from railwatch_task import (
    SESSION_LOST_EXCEPTION_NAMES,
    SESSION_LOST_MESSAGE_HINTS,
    MonitorTask,
    TaskCancelled,
    browser_tab_lifecycle,
    browser_tab_restore_failed,
    guard_browser,
    is_session_lost,
    scoped_script_timeout,
)
from railwatch_query import FillResult, fill_result, LOGIN_CHECK_JS, QueryExecutor, query_snapshot, query_conditions
from typing import Callable, Dict, List, Optional
from http.client import HTTPException
from urllib.request import ProxyHandler, build_opener

from railwatch_config_contract import (
    AUTOMATION_ROUTE,
    NOTIFICATION_CHANNELS,
    NOTIFICATION_SECRET_FIELDS,
    config_for_persistence,
    default_config as contract_default_config,
    merge_notification_settings,
    parse_codes,
    validate_notification_patch,
    validate_config as contract_validate_config,
)
from railwatch_notify import NotificationService
from railwatch_preferences import (
    KEYCHAIN_SECRET_PREFIX,
    LOCAL_SECRET_PREFIX,
    PREFERENCES_LOCK,
    MacSecretStore,
    atomic_write_json,
    keychain_access_denied,
    keychain_marker,
    load_ui_preferences,
    load_trip_draft,
    next_keychain_version,
    protect_local_secret,
    save_ui_preferences,
    save_trip_draft,
    unprotect_local_secret,
    uses_system_keychain,
    validate_maintenance_sleep,
    validate_sale_reminder_lead_minutes,
)
from railwatch_trip_choices import load_trip_choices, remember_route, save_train_favorites
from railwatch_trip_presets import (
    delete_trip_preset,
    export_sanitized_bundle,
    import_sanitized_bundle,
    load_trip_presets,
    save_trip_preset,
)
from railwatch_train_schedules import TrainSchedules
from railwatch_sale_reminders import SaleReminders
from railwatch_policies import IDLE_POLICIES, QUERY_STRATEGIES
from railwatch_seats import public_seat_capabilities, validate_automation_seats
from railwatch_dates import expand_travel_dates, eligible_travel_dates, beijing_now, PRESALE_WINDOW_DAYS, current_confirmed_dates
from railwatch_state import APP_DISPLAY_NAME, APP_PAGES, APP_SLUG, AppPhase, RailWatchState, TicketHit
from railwatch_system import (
    get_app_version,
    inspect_data_dir,
    pending_connectivity_snapshot,
    probe_connectivity,
    proxy_status_snapshot,
)
from railwatch_time import (
    MONITOR_AUTO_STOP_MESSAGE,
    MONITOR_AUTO_STOP_TITLE,
    ServerTimeSync,
    get_server_time_sync,
    maintenance_resume_timestamp,
    resolve_optional_beijing_timestamp,
    resolve_sale_timestamp,
)
from railwatch_orders import OrderJournal, OrderIntent, OrderResult, STAGES, TERMINAL
from railwatch_order_page import OrderPage
from railwatch_prefill import PrefillAdapter, PrefillFallback, prefill_eligible_reason
from railwatch_trip_check import account_identity, describe_trip, read_existing_orders, trip_conflicts
from railwatch_cleanup import checked_data_path, release_orphan_browsers, reset_directory

try:
    from chromedriver_manager import (
        CHROME_DOWNLOAD_URL,
        detect_chrome_version,
        detect_chromedriver_version,
        download_and_install_chromedriver,
        get_chrome_version_info,
    )

    CD_MANAGER_AVAILABLE = True
except ImportError:
    CHROME_DOWNLOAD_URL = "https://www.google.cn/chrome/"
    detect_chrome_version = None
    detect_chromedriver_version = None
    download_and_install_chromedriver = None
    get_chrome_version_info = None
    CD_MANAGER_AVAILABLE = False

SELENIUM_IMPORT_ERROR = None
try:
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.common.selenium_manager import SeleniumManager
    # selenium >= 4.44 lazy-loads browser submodules via module __getattr__, so a
    # frozen/partial install only fails when ChromeOptions is first touched.
    # Resolve it here to surface the real error at startup instead of mid-task.
    webdriver.ChromeOptions
    SELENIUM_AVAILABLE = True
except ImportError as exc:
    webdriver = None
    Service = None
    SeleniumManager = None
    SELENIUM_AVAILABLE = False
    SELENIUM_IMPORT_ERROR = exc


if Service is not None:
    class _LoopbackChromeService(Service):
        def __init__(self, executable_path=None, *, use_environment=True):
            self._use_environment = use_environment
            super().__init__(executable_path=executable_path)

        def env_path(self):
            return super().env_path() if self._use_environment else None

        def send_remote_shutdown_command(self) -> None:
            # Selenium's shutdown uses a separate urllib connection.
            opener = build_opener(ProxyHandler({}))
            try:
                with opener.open(f"{self.service_url}/shutdown", timeout=5):
                    pass
            except (OSError, HTTPException):
                return

            for _ in range(30):
                if not self.is_connectable():
                    break
                time.sleep(1)


try:
    from anti_detect import RailDeviceIdProtector
except ImportError:
    RailDeviceIdProtector = None

try:
    from gui_12306_0 import ConfigManager, PageAnalyzer, QueryConfig, TicketMonitor, StationCodeResolver

    CORE_AVAILABLE = True
    CORE_IMPORT_ERROR = None
except ImportError as exc:
    ConfigManager = None
    PageAnalyzer = None
    QueryConfig = None
    TicketMonitor = None
    StationCodeResolver = None
    CORE_AVAILABLE = False
    CORE_IMPORT_ERROR = exc


LOGIN_URL = "https://kyfw.12306.cn/otn/resources/login.html"
QUERY_URL = "https://kyfw.12306.cn/otn/leftTicket/init?linktypeid=dc"
MAX_LOG_ENTRIES = 1000
CHROMEDRIVER_MIRROR_HINT = (
    "https://registry.npmmirror.com/binary.html?path=chrome-for-testing/ "
    "(或官方源 https://googlechromelabs.github.io/chrome-for-testing/)"
)
# Local observation budget, not an official payment deadline.
ORDER_OBSERVATION_SECONDS = 600
PAYMENT_URGENT_SECONDS = 300
REGULAR_PAYMENT_URGENT_FALLBACK_SECONDS = 300
ALTERNATE_PAYMENT_URGENT_FALLBACK_SECONDS = 720
MONITOR_HEARTBEAT_TIMEOUT_SECONDS = 180.0
IDLE_TICK_SECONDS = 15.0
_PREFERENCE_UNSET = object()
SCHEDULE_FLUSH_SECONDS = 300.0
MONITOR_PREWARM_INTERVAL_SECONDS = 30.0
NOTIFICATION_SETTINGS_FILE = "notification_settings.json"
VERIFICATION_PUSH_HINT = "需要回到电脑上的受控浏览器完成。"
# Script timeout of one keep-alive login probe; the pre-sale recheck budgets for it.
LOGIN_PROBE_TIMEOUT_SECONDS = 3
KEYCHAIN_PENDING_HINT = "外部通知凭据尚未授权，命中时无法发送外部提醒；请在系统钥匙串授权弹窗中选择“始终允许”。"
CHROMEDRIVER_NAME = "chromedriver.exe" if sys.platform == "win32" else "chromedriver"
# Stay clearly under App.tsx's 180s runtime polling interval so consecutive polls do not hit nearly-unexpired cache.
CONNECTIVITY_CACHE_TTL_SECONDS = 150.0
CHROME_VERSION_CACHE_TTL_SECONDS = 300.0


def order_push_summary(intent) -> str:
    """Order essentials for a phone push: train, date, seat and route, never passengers."""
    extra = len(intent.combinations) - 1 if intent.kind == "alternate" else 0
    summary = f"{intent.train_code} {intent.date} {intent.seat} {intent.from_station}→{intent.to_station}"
    return f"{summary} 等 {extra + 1} 个候补组合" if extra else summary


def public_notification_settings(settings: dict) -> dict:
    """Return only known editable fields and presence flags, never the stored values."""
    allowed = merge_notification_settings()
    public = merge_notification_settings({k: v for k, v in settings.items() if k in allowed})
    for field in NOTIFICATION_SECRET_FIELDS:
        public[f"{field}_configured"] = bool(settings.get(field) or settings.get(f"{field}_configured"))
        public[field] = ""
    return public


def driver_session_alive(driver) -> bool:
    """在复用缓存句柄前探测一次，避免拿着已关闭的会话继续发命令。

    探测走的是真实请求，所以能区分「窗口已被关掉」和「句柄从未打开过页面」。
    只有明确的会话失效才算死亡：抛出其他异常的测试替身或残缺对象保持原样，
    探测本身不会误杀一个健康浏览器。
    """
    if driver is None:
        return False
    process = getattr(getattr(driver, "service", None), "process", None)
    if process is not None:
        exit_code = process.poll()
        if isinstance(exit_code, int):
            return False
    try:
        driver.window_handles
    except Exception as exc:
        return not is_session_lost(exc)
    return True


def get_resource_path(relative_path: str) -> str:
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


def get_data_path(filename: str = "") -> str:
    if sys.platform == "win32":
        base_path = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        base_path = os.path.join(base_path, APP_SLUG)
    elif sys.platform == "darwin":
        base_path = os.path.join(os.path.expanduser("~/Library/Application Support"), APP_SLUG)
    else:
        base_path = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")), APP_SLUG)
    return os.path.join(base_path, filename) if filename else base_path


DATA_DIR = get_data_path()
PACKAGED_CHROMEDRIVER_PATH = get_resource_path(CHROMEDRIVER_NAME)
DEFAULT_CHROMEDRIVER_PATH = get_data_path(CHROMEDRIVER_NAME)
CHROMEDRIVER_PATH = DEFAULT_CHROMEDRIVER_PATH if os.path.exists(DEFAULT_CHROMEDRIVER_PATH) else PACKAGED_CHROMEDRIVER_PATH


@dataclass(frozen=True)
class _ChromeDriverPreparation:
    chrome_major: str
    compatible: tuple[str, str] | None
    rejected: tuple[tuple[str, str | None], ...] = ()


def _driver_failure_detail(error) -> str:
    text = " ".join(str(error).split())
    text = re.sub(r"""\b[a-z][a-z0-9+.-]*://[^\s'"<>]+""", "[地址省略]", text, flags=re.IGNORECASE)
    return text[:600] or type(error).__name__


def default_config(today: Optional[date] = None, now: Optional[datetime] = None) -> dict:
    return contract_default_config(today=today, now=now)


def validate_config(raw_config: dict) -> dict:
    return contract_validate_config(raw_config)


def state_to_payload(state: RailWatchState) -> dict:
    return {
        "brand_name": state.brand_name,
        "data_dir_name": state.data_dir_name,
        "pages": list(state.pages),
        "phase": state.phase.value,
        "environment_ready": state.environment_ready,
        "login_ready": state.login_ready,
        "query_ready": state.query_ready,
        "monitoring": state.monitoring,
        "auto_submit_enabled": state.auto_submit_enabled,
        "auto_alternate_enabled": state.auto_alternate_enabled,
        "risk_level": state.risk_level,
        "status_message": state.status_message,
        "error_message": state.error_message,
        "current_config": dict(state.current_config),
        "hits": [ticket_hit_to_payload(hit) for hit in state.hits],
        "summary": state.summary(),
        "task": dict(state.task),
        "order": dict(state.order),
        "history_scan": dict(state.history_scan),
        "human_action": dict(state.human_action) or None,
        "prefill": dict(state.prefill) or None,
        "prefill_notice": state.prefill_notice or None,
    }


def ticket_hit_to_payload(hit: TicketHit) -> dict:
    return {
        "train_code": hit.train_code,
        "seat_type": hit.seat_type,
        "status": hit.status,
        "source": hit.source,
        "detail": hit.detail,
        "label": hit.label(),
    }


def idle_browser_command(method):
    """Reserve the browser before scheduling a task or another browser command."""
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._task_lock:
            if self._admission_closed or self._release_unknown or self.is_monitoring or self._browser_busy:
                raise RuntimeError("监控运行中或浏览器正在操作，请等待当前操作结束。")
            self._browser_busy = True
            self._browser_operation = method.__name__
        try:
            with self._driver_lock, self._driver_call_lock:
                return method(self, *args, **kwargs)
        finally:
            with self._task_lock:
                self._browser_busy = False
                self._browser_operation = None
                self._browser_idle.notify_all()
    return call


class RailWatchBridge:
    """Wraps existing RailWatch core behavior behind a frontend-neutral API."""

    def __init__(self, data_dir: str = DATA_DIR, event_callback: Optional[Callable[[dict], None]] = None,
                 secret_store: Optional[MacSecretStore] = None):
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)
        self.event_callback = event_callback or (lambda event: None)
        self.state = RailWatchState.initial()
        self.driver = None
        self.device_id_protector = None
        self._task = None
        self._task_lock = threading.RLock()
        self._browser_idle = threading.Condition(self._task_lock)
        self._release_unknown = False
        self._task_sequence = self._rehearsal_sequence = 0
        self._browser_busy = False
        self._browser_operation = None
        self._rehearsal_cancel = None
        self._last_rehearsal_at = float("-inf")
        self._admission_closed = False
        self._event_context = threading.local()
        self._driver_lock = threading.RLock()
        self._driver_call_lock = threading.RLock()
        self.log_entries: List[Dict[str, str]] = []
        self._log_lock = threading.RLock()
        self._settings_lock = PREFERENCES_LOCK
        # macOS groups notification secrets by version. Reading them may
        # wait for the user's authorization, so it never runs during startup.
        self._secret_store = secret_store if secret_store is not None else (
            MacSecretStore() if uses_system_keychain() else None)
        self._keychain_write_lock = threading.Lock()
        self._credential_reads = 0
        self._notification_digest = None
        self._notification_warning = ""
        self._notification_read_failed = False
        self.query_results: List[dict] = []
        self._station_resolver = None
        self._station_resolver_lock = threading.Lock()
        self.config_manager = ConfigManager(self.data_dir) if CORE_AVAILABLE and ConfigManager else None
        local_driver = os.path.join(self.data_dir, CHROMEDRIVER_NAME)
        self.chromedriver_path = local_driver if os.path.isfile(local_driver) else PACKAGED_CHROMEDRIVER_PATH
        self._chromedriver_repair_error: tuple[str, str] | None = None
        self._runtime_cache_lock = threading.Lock()
        self._chrome_version_cache: Optional[tuple[float, str]] = None
        self._connectivity_cache: Optional[tuple[float, dict]] = None
        self._connectivity_probe_token: Optional[object] = None
        self._connectivity_probe_generation = 0
        self.server_time_sync: ServerTimeSync = get_server_time_sync(log_callback=self.log)
        self.notification_service = NotificationService(
            self._load_notification_settings(), log_callback=self.log,
            credentials=self._notification_credentials, claim=self._claim_notification)
        self.order_journal = OrderJournal(os.path.join(data_dir, "orders.sqlite3"))
        self.train_schedules = TrainSchedules(data_dir)
        self.sale_reminders = SaleReminders(data_dir)
        # Background work while the app is open; the runtime starts it, tests call _idle_tick.
        self._idle_lock = threading.Lock()
        self._idle_stop = threading.Event()
        self._idle_thread: Optional[threading.Thread] = None
        self._idle_login_checked_at = float("-inf")
        self._schedules_flushed_at = time.monotonic()
        self._idle_error = ""
        self._observing_intent_id: Optional[str] = None
        self._order_next_check_at = None
        self._order_check_failures = 0
        self.state = replace(self.state, history_scan=self.order_journal.history_scan)
        pending = self.order_journal.pending()
        if pending:
            stage = "alternate_pending_payment" if pending["result"]["status"] == "pending_payment" and pending["intent"]["kind"] == "alternate" else pending["result"]["status"]
            self.state = replace(self.state, order={**pending["result"], **self._permissions(pending), "stage": stage, "label": STAGES[stage], "intent": pending["intent"], "recovery_required": True},
                                 phase=AppPhase.ORDER, human_action={"title": "需要核对订单", "message": "发现未完成订单，请在官网打开订单详情后继续核对"},
                                 status_message="发现未完成订单，请在官网打开订单详情后继续核对", risk_level="warning")
            self._refresh_prefill_progress(pending["run_id"])
        self._monitor_last_tick = 0.0
        self._monitor_heartbeat_thread: Optional[threading.Thread] = None
        self._param_filler: Optional[Callable[[str, str, str], bool]] = None
        self._keep_alive_last_state: Optional[str] = None
        self._keep_alive_unknown_count = 0

    @property
    def is_monitoring(self):
        return bool(self._task and self._task.active)

    def task_activity(self) -> dict:
        with self._task_lock:
            task = self._task if self.is_monitoring else None
            operation = (task.status if task else self._browser_operation if self._browser_busy else None)
            return {"state": "busy" if task or self._browser_busy or self._release_unknown else "idle",
                    "run_id": task.run_id if task else None, "operation": operation,
                    "unresolved_order": bool(self.order_journal.pending()), "checked_at": time.time()}

    def _installation_clear(self, preserve_data):
        # Only the internal NSIS update or Squirrel.Mac supplies this capability.
        # An independent installer, incomplete scan or live order stays gated.
        if preserve_data is True and self.order_journal.history_scan["state"] == "blocked":
            return self.order_journal.pending() is None
        try:
            self.order_journal.require_clear()
            return True
        except Exception:
            return False

    def prepare_shutdown(self, purpose: str, *, deadline=None, preserve_data=False) -> dict:
        """Close admission under the task lock before stopping or installing."""
        if purpose not in ("quit", "install"):
            raise ValueError("无效的退出准备类型。")
        if deadline is None:
            deadline = time.monotonic() + (10 if purpose == "install" else 45)

        def remaining():
            return max(0, deadline - time.monotonic())

        def refused(reason):
            return {"ready": False, "reason": reason, "activity": self.task_activity()}

        with self._task_lock:
            if self._admission_closed:
                return {"ready": False, "reason": "退出或更新准备已在进行。", "activity": self.task_activity()}
            activity = self.task_activity()
            if purpose == "install" and (activity["state"] != "idle" or activity["unresolved_order"]):
                return {"ready": False, "reason": "有活动任务或未完成订单，更新已推迟。", "activity": activity}
            if purpose == "install" and not self._installation_clear(preserve_data):
                return refused("历史订单检查未通过，请先逐项核对。")
            self._admission_closed = True
            self.notification_service.pause()
        ready = False
        try:
            self._invalidate_runtime_caches(connectivity=True)
            with self._task_lock:
                if self._rehearsal_cancel is not None:
                    self._rehearsal_cancel.set()
                task = self._task if self.is_monitoring else None
                if task:
                    task.cancel.set()
                    self._transition(task, "stopping")
            if task:
                if not task.done.wait(min(20, remaining())):
                    return refused("任务停止超时，请稍后重试退出。")
                if task.thread and task.thread.is_alive():
                    task.thread.join(remaining())
                if task.active:
                    return refused("任务尚未释放，请稍后重试。")
            with self._browser_idle:
                if not self._browser_idle.wait_for(lambda: not self._browser_busy, remaining()):
                    return refused("浏览器操作尚未结束，请稍后重试。")
            # A tick already in progress may still write reminders and schedules.
            if not self._idle_lock.acquire(timeout=remaining()):
                return refused("后台保存尚未完成。")
            self._idle_lock.release()
            if self._keychain_write_lock.locked():
                return refused("通知设置尚未保存完成。")
            if not remaining():
                return refused("退出准备超时。")
            if remaining() >= 5:
                self._shutdown_browser()
            else:
                self._shutdown_browser(timeout=remaining())
            self.order_journal.flush_checks()
            self.order_journal.flush_telemetry()
            self.train_schedules.flush()
            with self._task_lock:
                activity = self.task_activity()
                if (not self._admission_closed or not remaining() or activity["state"] != "idle"
                        or (purpose == "install" and (activity["unresolved_order"] or not self._installation_clear(preserve_data)))):
                    return {"ready": False, "reason": "准备超时、任务未释放或仍有未完成订单。", "activity": activity}
                ready = True
                return {"ready": True, "activity": activity}
        finally:
            if not ready:
                with self._task_lock:
                    self._admission_closed = False
                    self.notification_service.resume()

    def _shutdown_browser(self, timeout: float = 5) -> None:
        """Bound IPC waiting, while retaining browser ownership until cleanup ends."""
        if self.driver is None:
            return
        done = threading.Event()
        errors = []
        with self._task_lock:
            self._browser_busy = True
            self._browser_operation = "shutdown_browser"

        def cleanup():
            try:
                with self._driver_lock:
                    self._release_driver(strict=True)
            except Exception as exc:
                errors.append(exc)
            finally:
                with self._task_lock:
                    self._release_unknown = bool(errors)
                    self._browser_busy = False
                    self._browser_operation = None
                    self._browser_idle.notify_all()
                done.set()

        threading.Thread(target=cleanup, name="railwatch-browser-cleanup", daemon=True).start()
        if not done.wait(timeout):
            raise RuntimeError("浏览器关闭超时，仍在清理；请稍后重试，更新尚未安装。")
        if errors:
            raise RuntimeError("浏览器关闭失败，无法确认资源已释放；请关闭受控浏览器后重试。") from errors[0]

    def cancel_shutdown(self) -> dict:
        with self._task_lock:
            self._admission_closed = False
            self.notification_service.resume()
        return self.task_activity()

    @is_monitoring.setter
    def is_monitoring(self, active):
        # Compatibility for embedded callers; production starts through start_monitor.
        if active and not self.is_monitoring:
            self._task = MonitorTask({})
        elif not active and self._task:
            self._task.cancel.set()
            if self._task.thread is None:
                self._task.done.set()

    def _transition(self, task, status=None, next_query_at=None, message=None):
        with self._task_lock:
            if task is not self._task:
                return
            task.last_tick = time.monotonic()
            self._monitor_last_tick = time.time()
            if task.cancel.is_set() and not task.done.is_set() and status not in ("stopping", "stopped", "human_action", "error", "hit"):
                return
            if status is None:
                return
            task.status, task.next_query_at = status, next_query_at
            task.sequence += 1
            risk = {"error":"critical", "human_action":"warning", "hit":"success", "stopped":"notice"}.get(status, "active")
            phase = {"error": AppPhase.ERROR, "stopped": AppPhase.QUERY_READY, "human_action": AppPhase.QUERY_READY,
                     "hit": AppPhase.ALTERNATE if self.state.phase == AppPhase.ALTERNATE else AppPhase.HIT}.get(status, AppPhase.MONITORING)
            if status in STAGES:
                phase = AppPhase.ORDER
                risk = ("success" if status in ("active", "fulfilled") else "warning"
                        if status in ("pending_payment", "alternate_pending_payment", "unknown", "verification") else "notice")
            elif status in ("stopped", "human_action") and self.state.order:
                phase = AppPhase.ORDER
            current_config = deepcopy(task.config)
            current_config.pop("_confirmed_dates", None)
            self.state = replace(self.state, task=task.payload(), current_config=current_config,
                                 phase=phase, monitoring=task.active, risk_level=risk,
                                 status_message=message or STAGES.get(status) or {"preparing":"准备监控", "waiting":"等待定时启动", "querying":"查询中", "backoff":"等待下一次查询", "stopping":"正在停止监控...", "stopped":"监控已停止"}.get(status, self.state.status_message))
            self.emit_state()

    def _task_wait(self, task, seconds):
        deadline = time.monotonic() + max(0, seconds)
        while not task.cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._transition(task)
            task.cancel.wait(min(remaining, 0.2))

    def _wait_until_wall_time(self, task, deadline: float) -> Optional[float]:
        """Return the wall-clock reading that reached the deadline, or None on cancellation."""
        while not task.cancel.is_set():
            now = time.time()
            if now >= deadline:
                return now
            self._transition(task)
            task.cancel.wait(min(deadline - now, 30.0))
        return None

    def _valid_dates(self, config, timestamp=None, announce=False):
        dates, skipped = eligible_travel_dates(config["date"], config.get("date_range", "单日"),
                                              beijing_now(timestamp).date(), config.get("custom_dates"))
        if "_confirmed_dates" in config:
            dates = [day for day in dates if day in config["_confirmed_dates"]]
        if announce:
            for item in skipped:
                self.log(f"跳过 {item['date']}：{item['reason']}", "WARN")
        if not dates:
            raise ValueError("所有出行日期均无效，请修改日期或日期范围。")
        return dates

    def emit(self, name: str, payload: dict) -> None:
        owner = getattr(self._event_context, "run_id", None)
        if owner and (not self._task or owner != self._task.run_id):
            return
        if owner:
            payload = {**payload, "run_id": owner}
        self.event_callback({"event": name, "payload": payload})

    def emit_state(self, state: Optional[RailWatchState] = None) -> dict:
        if state is not None:
            self.state = state
        payload = state_to_payload(self.state)
        self.emit("state", payload)
        return payload

    def log(self, message: str, level: str = "INFO") -> dict:
        entry = {
            "time": beijing_now().isoformat(timespec="seconds"),
            "level": level,
            "message": str(message),
        }
        with self._log_lock:
            self.log_entries.append(entry)
            if len(self.log_entries) > MAX_LOG_ENTRIES:
                del self.log_entries[: len(self.log_entries) - MAX_LOG_ENTRIES]
            self.emit("log", entry)
        return entry

    def _invalidate_runtime_caches(self, *, chrome: bool = False, connectivity: bool = False) -> None:
        with self._runtime_cache_lock:
            if chrome:
                self._chrome_version_cache = None
            if connectivity:
                self._connectivity_cache = None
                self._connectivity_probe_generation += 1
                self._connectivity_probe_token = None

    def _resolve_chrome_version_info(self, *, force: bool = False) -> str:
        now = time.monotonic()
        with self._runtime_cache_lock:
            cached = self._chrome_version_cache
            if not force and cached is not None and (now - cached[0]) < CHROME_VERSION_CACHE_TTL_SECONDS:
                return cached[1]
        chrome_version = get_chrome_version_info() if CD_MANAGER_AVAILABLE and get_chrome_version_info else "未知"
        with self._runtime_cache_lock:
            self._chrome_version_cache = (time.monotonic(), chrome_version)
        return chrome_version

    def _emit_connectivity_labels(self, connectivity: dict) -> None:
        self.emit(
            "labels",
            {
                "network_ok": bool(connectivity["network_ok"]),
                "network_label": str(connectivity["network_label"]),
                "railway_ok": bool(connectivity["railway_ok"]),
                "railway_label": str(connectivity["railway_label"]),
                "proxy_configured": bool(connectivity["proxy_configured"]),
                "proxy_label": str(connectivity["proxy_label"]),
                "proxy_value": str(connectivity.get("proxy_value", "")),
                "connectivity_pending": False,
            },
        )

    def _start_connectivity_probe(self) -> None:
        with self._runtime_cache_lock:
            if self._connectivity_probe_token is not None or self._admission_closed:
                return
            token = object()
            self._connectivity_probe_token = token
            gen = self._connectivity_probe_generation

        def worker() -> None:
            try:
                result = dict(probe_connectivity())
                with self._runtime_cache_lock:
                    if gen != self._connectivity_probe_generation or self._admission_closed:
                        return
                    self._connectivity_cache = (time.monotonic(), result)
                    merged = {**result, **proxy_status_snapshot()}
                self._emit_connectivity_labels(merged)
            except Exception:
                pass
            finally:
                with self._runtime_cache_lock:
                    if self._connectivity_probe_token is token:
                        self._connectivity_probe_token = None

        threading.Thread(target=worker, name="railwatch-connectivity-probe", daemon=True).start()

    def _get_connectivity_snapshot(self, *, probe: bool = True, force: bool = False) -> dict:
        proxy_snapshot = proxy_status_snapshot()
        now = time.monotonic()
        with self._runtime_cache_lock:
            cached = self._connectivity_cache
            gen = self._connectivity_probe_generation
            if not force and cached is not None and (now - cached[0]) < CONNECTIVITY_CACHE_TTL_SECONDS:
                return {**cached[1], **proxy_snapshot}
        if probe:
            result = dict(probe_connectivity())
            with self._runtime_cache_lock:
                if gen == self._connectivity_probe_generation and not self._admission_closed:
                    self._connectivity_cache = (time.monotonic(), result)
            return {**result, **proxy_snapshot}
        self._start_connectivity_probe()
        # Re-read cache in case a fast background probe finished immediately.
        with self._runtime_cache_lock:
            latest = self._connectivity_cache
        if latest is not None:
            return {**latest[1], **proxy_snapshot}
        return pending_connectivity_snapshot()

    def get_runtime_info(self, *, probe: bool = True, force: bool = False) -> dict:
        chrome_version = self._resolve_chrome_version_info(force=force)
        data_dir_status = inspect_data_dir(self.data_dir)
        connectivity = self._get_connectivity_snapshot(probe=probe, force=force)
        return {
            "app_display_name": APP_DISPLAY_NAME,
            "app_version": get_app_version(),
            "app_slug": APP_SLUG,
            "pages": list(APP_PAGES),
            "data_dir": self.data_dir,
            "data_dir_writable": data_dir_status["data_dir_writable"],
            "data_dir_free_bytes": data_dir_status["data_dir_free_bytes"],
            "chromedriver_path": self.chromedriver_path,
            "chrome_version": chrome_version,
            "core_available": CORE_AVAILABLE,
            "core_import_error": str(CORE_IMPORT_ERROR) if CORE_IMPORT_ERROR else "",
            "selenium_available": SELENIUM_AVAILABLE,
            "chromedriver_manager_available": CD_MANAGER_AVAILABLE,
            "network_ok": connectivity["network_ok"],
            "network_label": connectivity["network_label"],
            "railway_ok": connectivity["railway_ok"],
            "railway_label": connectivity["railway_label"],
            "proxy_configured": connectivity["proxy_configured"],
            "proxy_label": connectivity["proxy_label"],
            "proxy_value": str(connectivity.get("proxy_value", "")),
            "connectivity_pending": bool(connectivity.get("connectivity_pending", False)),
            "automation_route": AUTOMATION_ROUTE,
            "server_time_offset_seconds": round(self.server_time_sync.offset_seconds, 3),
            "server_time_last_error": self.server_time_sync.last_error,
            "notification_settings": public_notification_settings(self.notification_service.settings),
            "date_policy": {"presale_window_days": PRESALE_WINDOW_DAYS, "timezone": "Asia/Shanghai"},
            "seat_capabilities": public_seat_capabilities(),
            "state": state_to_payload(self.state),
        }

    def load_config(self) -> dict:
        config = validate_config(default_config())
        if self.config_manager:
            saved = self.config_manager.load()
            if saved:
                try:
                    config = validate_config({**config, **saved.to_dict()})
                except (TypeError, ValueError, OverflowError):
                    self.log("保存的设置包含无效值，已使用默认行程。", "WARN")
                else:
                    self.log("已加载保存的设置。", "SUCCESS")
            elif self.config_manager.last_error:
                self.log(f"保存的设置无法读取，已使用安全默认值: {self.config_manager.last_error}", "WARN")
        if not self.is_monitoring:
            self.state = self.state.with_safety(bool(config["auto_submit"]), bool(config["auto_alternate"]))
        self.emit_state()
        return config

    def load_trip_state(self) -> dict:
        config = self.load_config()
        path = self.config_manager.config_path if self.config_manager else ""
        try:
            saved_at = os.path.getmtime(path) if path else None
        except OSError:
            saved_at = None
        return {"saved_config": config, "saved_at": saved_at,
                "draft": load_trip_draft(self.data_dir)}

    def save_trip_draft(self, config: dict, revision: int) -> dict:
        return save_trip_draft(self.data_dir, config, revision)

    def save_config(self, raw_config: dict) -> dict:
        config = validate_config(raw_config)
        manager = self._require_config_manager()
        query_config = self._make_query_config(config_for_persistence(config))
        if manager.save(query_config):
            try:
                remember_route(self.data_dir, config["from_station_cn"], config["to_station_cn"])
            except OSError as exc:
                self.log(f"最近路线保存失败：{exc}", "WARN")
            self.log("设置已保存。", "SUCCESS")
            return config
        self.log("保存设置失败。", "ERROR")
        raise RuntimeError("保存设置失败。")

    def _get_station_resolver(self):
        with self._station_resolver_lock:
            if self._station_resolver is None:
                self._station_resolver = StationCodeResolver(self.data_dir, log=lambda message: self.log(message, "INFO"))
            return self._station_resolver

    def _page_analyzer(self, driver, log_callback):
        analyzer = PageAnalyzer(driver, log_callback=log_callback, base_dir=self.data_dir)
        # Queries share the bridge's station resolver, so codes load (and log) once
        # and a refresh from station search reaches the next query directly.
        if StationCodeResolver is not None and isinstance(getattr(analyzer, "resolver", None), StationCodeResolver):
            analyzer.resolver = self._get_station_resolver()
        return analyzer

    def search_stations(self, query: str, limit: int = 12) -> dict:
        if not CORE_AVAILABLE or StationCodeResolver is None:
            return {"items": [], "warning": "站码服务不可用，仍可手动输入完整站名。"}
        return self._get_station_resolver().search(query, limit)

    def station_sale_times(self, station: str, force: bool = False) -> dict:
        from railwatch_sale_times import sale_time_service
        return sale_time_service.query(station, force)

    def refresh_stations(self) -> dict:
        if not CORE_AVAILABLE or StationCodeResolver is None:
            raise RuntimeError("站码服务不可用。")
        return self._get_station_resolver().refresh()

    def load_trip_choices(self) -> dict:
        return load_trip_choices(self.data_dir)

    def save_train_favorites(self, from_station: str, to_station: str, trains: list) -> dict:
        return save_train_favorites(self.data_dir, from_station, to_station, trains)

    def load_trip_presets(self) -> dict:
        return load_trip_presets(self.data_dir)

    def save_trip_preset(self, name, config, preset_id=None) -> dict:
        return save_trip_preset(self.data_dir, name, config, preset_id)

    def delete_trip_preset(self, preset_id) -> dict:
        return delete_trip_preset(self.data_dir, preset_id)

    def export_trip_bundle(self) -> dict:
        return export_sanitized_bundle(self.data_dir)

    def import_trip_bundle(self, bundle) -> dict:
        return import_sanitized_bundle(self.data_dir, bundle)

    def _official_sale_at(self, station, travel_date, now) -> Optional[float]:
        from railwatch_sale_times import official_sale_at
        sale_at = official_sale_at(station, travel_date, now, PRESALE_WINDOW_DAYS)
        return sale_at.timestamp() if sale_at is not None else None

    def _sale_reminder_list(self, now) -> dict:
        return {"items": self.sale_reminders.items(now),
                "lead_minutes": load_ui_preferences(self.data_dir)["sale_reminder_lead_minutes"]}

    def list_sale_reminders(self) -> dict:
        return self._sale_reminder_list(time.time())

    def add_sale_reminder(self, from_station, to_station, travel_date) -> dict:
        now = time.time()
        if not isinstance(from_station, str) or not isinstance(travel_date, str):
            raise ValueError("请先设置出发站和乘车日期。")
        sale_at = self._official_sale_at(from_station.strip(), travel_date, now)
        if sale_at is None:
            raise ValueError("未能确定该日期的官方起售时间，请在购票日历中刷新起售时间后重试。")
        now = time.time()
        self.sale_reminders.add(from_station, to_station, travel_date, sale_at, now, IDLE_POLICIES["max_sale_reminders"])
        return self._sale_reminder_list(now)

    def remove_sale_reminder(self, reminder_id) -> dict:
        now = time.time()
        self.sale_reminders.remove(reminder_id, now)
        return self._sale_reminder_list(now)

    def start_idle_watch(self) -> None:
        if self._idle_thread is None:
            self._idle_stop.clear()
            self._idle_thread = threading.Thread(target=self._idle_watch, name="railwatch-idle", daemon=True)
            self._idle_thread.start()

    def stop_idle_watch(self) -> None:
        self._idle_stop.set()

    def _idle_watch(self) -> None:
        while not self._idle_stop.wait(IDLE_TICK_SECONDS):
            self._idle_tick()

    def _idle_tick(self) -> None:
        # Clearing local data takes the same lock, so no step writes into a directory being reset.
        with self._idle_lock:
            if self._admission_closed:
                return
            for step in (self._remind_sales, self._idle_keep_alive, self._flush_schedules_periodically):
                try:
                    step()
                except Exception as exc:
                    message = f"后台检查失败：{exc}"
                    if message != self._idle_error:
                        self.log(message, "WARN")
                    self._idle_error = message

    def _flush_schedules_periodically(self) -> None:
        if time.monotonic() - self._schedules_flushed_at >= SCHEDULE_FLUSH_SECONDS:
            self._schedules_flushed_at = time.monotonic()
            self._flush_train_schedules()

    def _remind_sales(self) -> None:
        now = time.time()
        lead = load_ui_preferences(self.data_dir)["sale_reminder_lead_minutes"] * 60
        for entry in self.sale_reminders.due(now, lead):
            # The reminder was set from the official schedule; recheck it once before sending.
            try:
                official = self._official_sale_at(entry["from_station"], entry["date"], now)
            except ValueError:
                official = None
            now = time.time()
            if official is not None and abs(official - entry["sale_at"]) >= 60:
                self.sale_reminders.update(entry["id"], now, sale_at=official)
                if now < official - lead or official <= now:
                    continue
                entry = {**entry, "sale_at": official}
            if entry["sale_at"] <= now:
                continue
            self.sale_reminders.update(entry["id"], now, notified_at=now)
            self._announce_sale(entry, now)

    def _announce_sale(self, entry, now) -> None:
        clock = beijing_now(entry["sale_at"]).strftime("%H:%M")
        minutes = max(1, round((entry["sale_at"] - now) / 60))
        task = self._task if self.is_monitoring else None
        covered = bool(task and task.config.get("from_station_cn") == entry["from_station"]
                       and task.config.get("to_station_cn") == entry["to_station"]
                       and entry["date"] in expand_travel_dates(task.config.get("date", ""), task.config.get("date_range", "单日"),
                                                               task.config.get("custom_dates")))
        hints = ["当前监控任务已包含该日期" if covered else "如需抢票，请提前设置定时任务"]
        if not self.state.login_ready:
            hints.insert(0, "受控浏览器尚未确认登录，请提前登录 12306")
        title = "起售提醒"
        message = (f"{entry['from_station']}→{entry['to_station']} {entry['date']} 的车票将在 {clock} 起售"
                   f"（约 {minutes} 分钟后）。{'；'.join(hints)}。")
        self.log(message)
        self.emit("notify", {"title": title, "message": message, "priority": "notice", "event_id": f"sale_reminder:{entry['id']}"})
        self._notify_async(title, message, event_type="sale_reminder", event_key=f"sale_reminder:{entry['id']}")

    def _idle_keep_alive(self) -> None:
        """Probe the login while the browser sits idle, and say so when a confirmed login lapses.

        A login probe, never a ticket query. It skips any time the browser is in use or holds an order page.
        """
        if time.monotonic() - self._idle_login_checked_at < IDLE_POLICIES["login_keep_alive_seconds"]:
            return
        if not load_ui_preferences(self.data_dir)["idle_keep_alive"]:
            return
        with self._task_lock:
            if (self.driver is None or self._admission_closed or self._release_unknown or self.is_monitoring or self._browser_busy
                    or self._rehearsal_cancel is not None):
                return
        if self.order_journal.pending():
            return
        # Never wait for the browser: a command that reserves it waits at most one probe instead.
        if not self._driver_lock.acquire(blocking=False):
            return
        try:
            if not self._driver_call_lock.acquire(blocking=False):
                return
            try:
                with self._task_lock:
                    if self.driver is None or self._admission_closed or self.is_monitoring or self._browser_busy:
                        return
                self._idle_login_checked_at = time.monotonic()
                try:
                    result = self._verify_login_session()
                except Exception:
                    result = "unknown"
            finally:
                self._driver_call_lock.release()
        finally:
            self._driver_lock.release()
        if result == "ok" and not self.state.login_ready:
            self.emit_state(replace(self.state, login_ready=True))
        elif result == "expired" and self.state.login_ready:
            title, message = "12306 登录已失效", "空闲时检查发现 12306 登录已失效，请在受控浏览器中重新登录。"
            self.log(message, "WARN")
            # A warning, not an error: nothing failed, and the monitor page must not read "监控异常".
            self.emit_state(replace(self.state, login_ready=False, status_message=message, risk_level="warning"))
            key = f"login_expired:{uuid.uuid4().hex}"
            self.emit("notify", {"title": title, "message": message, "priority": "notice", "event_id": key})
            self._notify_async(title, message, event_type="login_expired", event_key=key)

    @idle_browser_command
    def read_passengers(self) -> dict:
        """Read the account's passenger book in a temporary tab, preserving the trip page."""
        from selenium.common.exceptions import TimeoutException
        from railwatch_rehearsal_checks import book_ticket_type, read_passenger_book
        # The browser stays with the order or verification page the user still has to finish.
        if self.order_journal.pending():
            raise RuntimeError("存在待支付或待核对订单，受控浏览器需留给订单页，请先处理原订单再读取乘客。")
        if self.driver is None or not driver_session_alive(self.driver):
            return {"items": [], "warning": "受控浏览器未打开；请先打开登录页并完成登录，再点击读取乘客。"}
        driver = self.driver
        original = driver.current_window_handle
        page_timeout = driver.timeouts.page_load
        tab = None
        book = {}
        warning = None
        cleanup_failed = False
        try:
            # Remember the new handle before switching so a failed switch can be cleaned up.
            tab = driver.execute("newWindow", {"type": "tab"})["value"]["handle"]
            driver.switch_to.window(tab)
            driver.set_page_load_timeout(15)
            book = read_passenger_book(driver, threading.Event())
            if book.get("reason") == "login_required":
                warning = "12306 登录未完成或已失效，请在受控浏览器完成登录后重新读取。"
            elif not book.get("complete"):
                warning = "未能完整读取官方乘车人名单，页面可能尚未加载完成或列表超过 10 页；请稍后重试。"
        except TimeoutException:
            warning = "官方乘车人页面加载超时，请检查网络后重新读取。"
        except Exception:
            # Browser exception messages may contain account data; keep the UI message generic.
            warning = "读取官方乘车人失败，请检查受控浏览器和网络后重试。"
        finally:
            try:
                if tab is not None and tab in driver.window_handles:
                    driver.switch_to.window(tab)
                    driver.close()
            except Exception:
                cleanup_failed = True
            # Restore the original tab even if closing the temporary tab failed.
            try:
                driver.switch_to.window(original)
            except Exception:
                cleanup_failed = True
            try:
                driver.set_page_load_timeout(page_timeout)
            except Exception:
                cleanup_failed = True
        if cleanup_failed:
            warning = (warning or "") + "读取后未能完全恢复浏览器，请检查原标签页和临时乘车人标签页后重试。"
        if warning:
            return {"items": [], "warning": warning}
        raw = book.get("items", [])
        items = []
        for item in raw[:100]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()[:40]
            ticket_type = book_ticket_type(item)
            hint = str(item.get("identity_hint", ""))[:20]
            if name and not any(character.isdigit() for character in name) and ticket_type in ("adult", "student", "child", "unknown"):
                items.append({"name": name, "ticket_type": ticket_type,
                              "default_adult": ticket_type != item.get("ticket_type"),
                              "identity_hint": hint if re.fullmatch(r"[^*]{1,2}\*{3}[^*]{1,2}", hint) else ""})
        counts = {item["name"]: sum(candidate["name"] == item["name"] for candidate in items) for item in items}
        for item in items:
            item["ambiguous"] = counts[item["name"]] > 1
        warning = None if items else "官方常用乘车人列表中没有可读取的乘客，请先在 12306 添加乘车人。"
        return {"items": items, "warning": warning}

    def read_alternate_options(self, refresh=False, from_station=None, to_station=None) -> dict:
        if type(refresh) is not bool:
            raise ValueError("refresh须为布尔值")
        if any(value is not None and (not isinstance(value, str) or len(value) > 40) for value in (from_station, to_station)):
            raise ValueError("行程车站无效")
        if not refresh:
            return {"snapshot": self.order_journal.latest_alternate_options(), "warning": None}
        return self._refresh_alternate_options((from_station, to_station))

    @idle_browser_command
    def _refresh_alternate_options(self, trip_route=None) -> dict:
        """Read current form controls only; never navigate or prepare an order.

        trip_route names the stations configured in the trip being edited, so a
        city-level route can find options read from one of its actual stations.
        """
        from railwatch_alternate_options import canonical_deadline, trip_route_fields
        from railwatch_order_page import normalized_date
        cached = self.order_journal.latest_alternate_options()
        if self.driver is None or not driver_session_alive(self.driver):
            return {"snapshot": cached, "warning": "受控浏览器中没有打开的官网候补表单。运行时会自动读取实际选项。"}
        page = OrderPage(self.driver)
        data, snap = page.alternate_options(), page.snapshot()
        cards = snap.get("details", [])
        if not data or len(cards) != 1 or not data.get("deadline_options"):
            return {"snapshot": cached, "warning": "当前页面未提供完整候补截止选项；请在官网候补表单上同步。"}
        cached = {"source": "official_page", "observed_at": time.time(),
                  "from_station": cards[0].get("from"), "to_station": cards[0].get("to"), **trip_route_fields(trip_route),
                  "dates": [normalized_date(cards[0].get("date", ""))],
                  "deadline_options": list(dict.fromkeys(canonical_deadline(value) for value in data["deadline_options"]))}
        self.order_journal.mark("", "alternate_options", detail=cached)
        return {"snapshot": cached, "warning": None}

    def _environment_progress_reporter(self, operation: str):
        """Keep download snapshots scoped to this command, including its total elapsed time."""
        started_at = time.time()

        def report(payload: dict) -> None:
            self.emit("environmentProgress", {
                **payload,
                "operation": operation,
                "status": payload.get("status", "running"),
                "started_at": started_at,
                "updated_at": time.time(),
            })

        return report

    def _ensure_matching_chromedriver(
        self, force: bool = False, progress_callback: Optional[Callable[[dict], None]] = None,
    ) -> _ChromeDriverPreparation | None:
        """Check local candidates and let RailWatch repair a missing or mismatched driver."""
        if not (CD_MANAGER_AVAILABLE and detect_chrome_version and detect_chromedriver_version
                and download_and_install_chromedriver):
            return None
        chrome_major = detect_chrome_version()
        if not chrome_major:
            return None

        paths = dict.fromkeys(os.path.abspath(path) for path in (
            os.environ.get("SE_CHROMEDRIVER"), os.path.join(self.data_dir, CHROMEDRIVER_NAME),
            PACKAGED_CHROMEDRIVER_PATH, self.chromedriver_path,
        ) if path)
        rejected = {}
        for path in paths:
            version = detect_chromedriver_version(path) if os.path.isfile(path) else None
            if version and version.split(".", 1)[0] == chrome_major:
                if path != self.chromedriver_path:
                    self._record_driver_path(path, chrome_major)
                else:
                    self._chromedriver_repair_error = None
                return _ChromeDriverPreparation(chrome_major, (path, version))
            rejected[path] = version

        last_error = self._chromedriver_repair_error
        if last_error and last_error[0] == chrome_major and not force:
            return _ChromeDriverPreparation(chrome_major, None, tuple(rejected.items()))

        self.log(f"正在自动下载 Chrome {chrome_major} 对应的 ChromeDriver…")
        try:
            progress_options = {"progress_callback": progress_callback} if progress_callback is not None else {}
            dest_path = download_and_install_chromedriver(
                target_dir=self.data_dir,
                major_version=chrome_major,
                log_callback=lambda message: self.log(_driver_failure_detail(message)),
                **progress_options,
            )
            path = os.path.abspath(dest_path)
            version = detect_chromedriver_version(path) if os.path.isfile(path) else None
            if not version or version.split(".", 1)[0] != chrome_major:
                rejected[path] = version
                raise RuntimeError("下载后的驱动版本无法确认匹配")
        except Exception as exc:
            detail = _driver_failure_detail(exc)
            self._chromedriver_repair_error = (chrome_major, detail)
            self.log(f"ChromeDriver 自动修复失败：{detail}。启动时将检查可用的本地驱动。", "WARN")
            return _ChromeDriverPreparation(chrome_major, None, tuple(rejected.items()))

        self._record_driver_path(path, chrome_major)
        self.log("ChromeDriver 已自动更新到匹配版本。", "SUCCESS")
        return _ChromeDriverPreparation(chrome_major, (path, version))

    def _record_driver_path(self, path: str, chrome_major: str) -> None:
        self.chromedriver_path = path
        self._chromedriver_repair_error = None
        self._invalidate_runtime_caches(chrome=True)
        self.emit("labels", {"chromedriver_path": path, "chrome_version": f"Chrome {chrome_major}"})

    def _driver_startup_error(self, chrome_major, reason, candidates):
        lines = [f"Chrome 主版本 {chrome_major}。{reason}"]
        for path, version in candidates:
            lines.append(f"ChromeDriver {version or '版本未知'}：{path}")
        if self._chromedriver_repair_error and self._chromedriver_repair_error[0] == chrome_major:
            lines.append(f"自动修复失败：{self._chromedriver_repair_error[1]}")
        return RuntimeError("\n".join(lines))

    def _resolve_startup_driver(self, prepared: _ChromeDriverPreparation) -> tuple[str, str]:
        if prepared.compatible is not None:
            return prepared.compatible

        rejected = dict(prepared.rejected)

        def compatible_file(path):
            if not path:
                return None
            path = os.path.abspath(path)
            if path in rejected:
                return None
            version = detect_chromedriver_version(path) if os.path.isfile(path) else None
            if version and version.split(".", 1)[0] == prepared.chrome_major:
                return path, version
            rejected[path] = version
            return None

        path_driver = compatible_file(shutil.which(CHROMEDRIVER_NAME))
        if path_driver is not None:
            return path_driver

        try:
            # The application has already attempted a download. Only look for a
            # cached driver here, without letting an old PATH entry shadow it.
            resolved = SeleniumManager().binary_paths([
                "--browser", "chrome", "--offline", "--skip-driver-in-path",
                "--avoid-browser-download", "--avoid-stats",
            ])
        except Exception as exc:
            raise self._driver_startup_error(
                prepared.chrome_major, f"Selenium 缓存查找失败（{type(exc).__name__}）。", rejected.items(),
            ) from exc
        cached_path = resolved.get("driver_path") if isinstance(resolved, dict) else None
        cached_driver = compatible_file(cached_path if isinstance(cached_path, str) else None)
        if cached_driver is not None:
            return cached_driver

        raise self._driver_startup_error(
            prepared.chrome_major,
            "没有找到匹配的本地 ChromeDriver。请在系统设置重试环境检查，或将匹配版驱动放入应用数据目录。",
            rejected.items(),
        )

    @idle_browser_command
    def check_environment(self) -> dict:
        if self.is_monitoring:
            raise RuntimeError("监控运行中，请先停止监控后再检查环境。")
        report = self._environment_progress_reporter("checkEnvironment")
        report({"stage": "checking", "message": "正在检查运行组件与本机 Chrome 版本…"})

        def download_progress(payload: dict) -> None:
            # Completing the download does not mean the browser check has passed.
            if payload.get("stage") == "complete":
                report({"stage": "verifying", "message": "驱动已安装，正在验证浏览器能否正常启动…"})
            else:
                report(payload)

        self._invalidate_runtime_caches(chrome=True, connectivity=True)
        try:
            self.log("正在检查 Python、Selenium 和 ChromeDriver...")
            if not SELENIUM_AVAILABLE:
                detail = f"（{SELENIUM_IMPORT_ERROR}）" if SELENIUM_IMPORT_ERROR else ""
                raise RuntimeError(f"Selenium 未安装或加载失败{detail}，请运行 pip install -r requirements.txt。")
            self.log(f"Python {sys.version.split()[0]}")
            self.log(f"平台 {sys.platform}")

            self._ensure_matching_chromedriver(force=True, progress_callback=download_progress)

            chrome_ver = detect_chrome_version() if CD_MANAGER_AVAILABLE and detect_chrome_version else None
            if chrome_ver:
                self.log(f"Chrome 版本: {chrome_ver}")
            else:
                self.log(f"未检测到 Chrome 浏览器。请先安装 Chrome: {CHROME_DOWNLOAD_URL}", "WARN")

            if os.path.exists(self.chromedriver_path):
                self.log(f"ChromeDriver 已找到: {self.chromedriver_path}")
            else:
                self.log("未找到 ChromeDriver。", "WARN")
                if chrome_ver and CD_MANAGER_AVAILABLE:
                    self.log(f"提示: 点击「下载 ChromeDriver」自动获取 Chrome {chrome_ver} 对应版本。", "INFO")
                else:
                    self.log(f"提示: 请手动下载 ChromeDriver: {CHROMEDRIVER_MIRROR_HINT}", "INFO")

            report({"stage": "verifying", "message": "正在验证 Chrome 启动与驱动连接…"})
            with self._driver_lock, self._driver_call_lock:
                if self.driver and not driver_session_alive(self.driver):
                    self.log("受控浏览器已关闭，将重新启动 Chrome 进行环境检查。", "WARN")
                    self._release_driver()
                if self.driver:
                    self.driver.execute_script("return document.readyState")
                else:
                    driver = self._ensure_driver(test_only=True)
                    driver.quit()
                    if self.driver is driver:
                        self.driver = None
            result = self.emit_state(self.state.with_environment(True, "环境就绪"))
            report({"stage": "complete", "status": "success", "message": "环境检查完成，运行环境已就绪。"})
            return result
        except Exception as exc:
            error_msg = str(exc)
            lowered = error_msg.lower()
            if "only supports chrome version" in lowered:
                if CD_MANAGER_AVAILABLE:
                    error_msg += "\n\n可能是 ChromeDriver 版本与 Chrome 不匹配，点击「下载 ChromeDriver」自动获取正确版本。"
                else:
                    error_msg += f"\n\n请下载与 Chrome 版本匹配的 ChromeDriver: {CHROMEDRIVER_MIRROR_HINT}"
            message = f"环境检查失败: {error_msg}"
            self.log(message, "ERROR")
            report({"stage": "error", "status": "error", "message": message})
            return self.emit_state(self.state.with_error(message))
        finally:
            self._start_connectivity_probe()

    @idle_browser_command
    def download_chromedriver(self) -> dict:
        report = self._environment_progress_reporter("downloadChromeDriver")
        report({"stage": "checking", "message": "正在检测 Chrome 版本，准备下载匹配的驱动…"})
        try:
            if not CD_MANAGER_AVAILABLE or not detect_chrome_version or not download_and_install_chromedriver:
                raise RuntimeError(
                    f"chromedriver_manager 模块不可用。请手动下载 ChromeDriver：{CHROMEDRIVER_MIRROR_HINT}"
                )
            chrome_ver = detect_chrome_version()
            if not chrome_ver:
                self.log("未检测到 Chrome 浏览器，无法自动匹配版本。", "WARN")
                self.log(f"请先安装 Chrome: {CHROME_DOWNLOAD_URL}", "WARN")
                report({"stage": "error", "status": "error", "message": "未检测到 Chrome 浏览器，请先安装 Chrome 后重试。"})
                return {"chromedriver_path": self.chromedriver_path, "chrome_version": ""}
            dest_path = download_and_install_chromedriver(
                target_dir=self.data_dir,
                major_version=chrome_ver,
                log_callback=self.log,
                progress_callback=report,
            )
            self._record_driver_path(dest_path, chrome_ver)
            self.log("ChromeDriver 下载完成，可以运行环境检查。", "SUCCESS")
            report({"stage": "complete", "status": "success", "message": "ChromeDriver 下载完成，可以运行环境检查。"})
            return {"chromedriver_path": dest_path, "chrome_version": f"Chrome {chrome_ver}"}
        except Exception as exc:
            report({"stage": "error", "status": "error", "message": f"ChromeDriver 下载失败: {exc}"})
            raise

    @idle_browser_command
    def open_login(self) -> dict:
        if self.is_monitoring:
            raise RuntimeError("监控运行中，请先停止监控后再打开登录页。")
        try:
            with self._driver_lock:
                driver = self._ensure_driver()
                try:
                    driver.get(LOGIN_URL)
                except Exception as exc:
                    if not is_session_lost(exc) and (self.driver is None or driver_session_alive(self.driver)):
                        raise
                    # 窗口是在应用之外被关掉的（或浏览器刚刚崩溃）：放掉旧句柄后新开一个，
                    # 而不是把无效会话错误一直抛给用户。
                    self.log("浏览器窗口已被关闭，正在重新打开登录页。", "WARN")
                    self._release_driver()
                    driver = self._ensure_driver()
                    driver.get(LOGIN_URL)
                self.log("登录页面已打开，请在浏览器中完成 12306 登录。")
                return self.emit_state(self.state.with_login_opened("登录页面已打开，请在浏览器中完成 12306 登录。"))
        except Exception as exc:
            return self.emit_state(self.state.with_error(f"打开登录页失败: {exc}"))

    def _record_device_id_after_login(self) -> None:
        if self.device_id_protector is None:
            return
        try:
            self.device_id_protector.save_device_id()
        except Exception as exc:
            self.log(f"RAIL_DEVICEID 记录失败（{type(exc).__name__}）。", "WARN")

    def _check_device_id_consistency(self) -> None:
        if self.device_id_protector is None:
            return
        try:
            self.device_id_protector.check_consistency()
        except Exception as exc:
            self.log(f"RAIL_DEVICEID 检查失败（{type(exc).__name__}）。", "WARN")

    @idle_browser_command
    def check_login(self) -> dict:
        if self.is_monitoring:
            raise RuntimeError("监控运行中，请先停止监控后再检查登录。")
        if not self.driver:
            return self.emit_state(self.state.with_login_verified(False, "请先打开登录页。"))
        try:
            with self._driver_lock:
                result = self._verify_login_session()
            if result == "ok":
                self._record_device_id_after_login()
                self.log("12306 登录状态已验证。", "SUCCESS")
                return self.emit_state(self.state.with_login_verified(True, "登录已验证"))
            message = ("12306 登录未完成或已失效，请在官方页面重新登录。" if result == "expired"
                       else "暂时无法确认登录状态，请检查浏览器是否停留在12306页面及网络连接后重试。")
            self.log(message, "WARN")
            return self.emit_state(self.state.with_login_verified(False, message))
        except Exception as exc:
            if is_session_lost(exc) or not driver_session_alive(self.driver):
                self._release_driver()
                return self.emit_state(self.state.with_login_verified(False, "浏览器已关闭，请先打开登录页。"))
            return self.emit_state(self.state.with_login_verified(False, f"登录状态检查失败: {exc}"))

    def _verify_login_session(self, cancel=None):
        if not self.driver:
            return "expired"
        if cancel is None:
            with self._driver_call_lock:
                driver = self.driver
                if driver is None:
                    return "expired"
                with scoped_script_timeout(driver, 5):
                    result = driver.execute_async_script(LOGIN_CHECK_JS)
        else:
            from urllib.parse import urlparse
            if "login" in urlparse(self.driver.current_url).path:
                result = "expired"
            else:
                key = "__railwatch_login_" + uuid.uuid4().hex
                script = LOGIN_CHECK_JS.replace("const done = arguments[arguments.length-1];",
                    "const done = value => { window[" + json.dumps(key) + "] = value; };")
                self.driver.execute_script(script)
                deadline = time.monotonic() + 3
                result = None
                while result is None and time.monotonic() < deadline:
                    if cancel.wait(.05):
                        raise TaskCancelled()
                    result = self.driver.execute_script("return window[arguments[0]] || null", key)
                self.driver.execute_script("delete window[arguments[0]]", key)
                result = result or "unknown"
        return result

    def _probe_query(self, driver, config, cancel=None):
        analyzer = self._page_analyzer(driver, lambda *_: None)
        if cancel is not None:
            analyzer.stop_check = cancel.is_set
            analyzer.wait_callback = cancel.wait
        try:
            rows = analyzer.open_fill_query_and_analyze(config)
            return rows or [], getattr(analyzer, "last_query", {})
        except Exception:
            return [], getattr(analyzer, "last_query", {})

    @idle_browser_command
    def rehearse(self, raw_config, options=None, *, admission=None):
        config = validate_config(raw_config)
        if self.order_journal.pending():
            raise RuntimeError("存在待支付或待核对订单，请先处理原订单。")
        if time.monotonic() - self._last_rehearsal_at < 120:
            raise RuntimeError("彩排冷却中，请等待两分钟后再试。")
        target = resolve_sale_timestamp(config) if config.get("timer_enabled") else None
        if target is not None and 0 <= target - time.time() < 300:
            raise RuntimeError("距离起售不足五分钟，不能运行彩排。")
        if options is not None and (not isinstance(options, dict) or set(options) - {"send_test_notification"}
                                   or any(type(value) is not bool for value in options.values())):
            raise ValueError("彩排选项无效。")
        cancel = threading.Event()
        with self._task_lock, admission or nullcontext(0) as sequence:
            self._rehearsal_sequence = sequence
            self._rehearsal_cancel = cancel
            if self._admission_closed:
                cancel.set()
        self._last_rehearsal_at = time.monotonic()
        try:
            return self._run_rehearsal(config, cancel, options=options)
        finally:
            with self._task_lock:
                self._rehearsal_cancel = None

    def _run_rehearsal(self, config, cancel, *, options=None, run_id=None):
        from railwatch_rehearsal import RehearsalRunner
        from railwatch_rehearsal_checks import make_checks
        from railwatch_rehearsal_drill import cancellable_browser, DrillIsolationError
        checks, context = make_checks(self, config)
        context["send_test_notification"] = bool((options or {}).get("send_test_notification"))
        def release():
            driver = self.driver
            if driver is not None:
                driver.execute = getattr(driver, "_rehearsal_raw_execute", driver.execute)
            self._release_driver()
        runner = RehearsalRunner(config, checks, emit=self.emit, save=self.order_journal.save_rehearsal,
                                 log=self.log, session_lost=lambda exc: is_session_lost(exc) or isinstance(exc, DrillIsolationError), release=release,
                                 history=lambda: [self.run_review(item["run_id"]) for item in self.order_journal.recent_runs(5)["items"]])
        with self._driver_call_lock, cancellable_browser(self.driver, cancel):
            return runner.run(trigger="task" if run_id else "manual", cancel=cancel, run_id=run_id)

    def cancel_rehearsal(self, *, through=None):
        with self._task_lock:
            cancel = self._rehearsal_cancel if through is None or self._rehearsal_sequence <= through else None
            if cancel is not None:
                cancel.set()
            return {"cancelled": cancel is not None}

    def rehearsal_history(self, limit=20):
        return self.order_journal.rehearsal_history(limit)

    def clear_rehearsal_history(self):
        # Serialize with manual/automatic rehearsal admission and completion.
        with self._task_lock:
            if self.is_monitoring or self._browser_busy or self._rehearsal_cancel is not None:
                raise RuntimeError("请等待当前任务或彩排结束后再清除记录。")
            return self.order_journal.clear_rehearsal_history()

    def run_review(self, run_id):
        from railwatch_run_review import build_run_review
        events = self.order_journal.run_events(run_id)
        if not any(event["stage"] == "target_sale" for event in events):
            raise ValueError("未找到该任务的起售记录。")
        review = build_run_review(events, self.order_journal.rehearsal_for_run(run_id))
        if self._task and self._task.run_id == run_id and self._task.active:
            review["conclusion"] = "进行中"
        return review

    def run_reviews(self, limit=20, cursor=None):
        from railwatch_run_review import run_conclusion, sale_path
        page = self.order_journal.recent_runs(limit, cursor)
        outcomes = self.order_journal.run_outcomes([item["run_id"] for item in page["items"]])
        active = self._task.run_id if self._task and self._task.active else None
        for item in page["items"]:
            item["conclusion"] = "进行中" if item["run_id"] == active else run_conclusion(outcomes[item["run_id"]])
            # Enough to compare runs at a glance; the full path is in the detail.
            path = sale_path(outcomes[item["run_id"]], item.get("target_at")) or {}
            item["sale_confirm"] = ({"path": path["path"], "confirm_delivered_ms": path["confirm_delivered_ms"]}
                                    if path.get("confirm_delivered_ms") is not None else None)
        return page

    def query_pulse(self, limit=60):
        # A running task shows its own queries, even before the first one is recorded.
        active = self._task.run_id if self._task and self._task.active else None
        return {**self.order_journal.query_pulse(limit, active), "active": active is not None}

    @idle_browser_command
    def analyze_query(self, raw_config: dict, request_id: Optional[str] = None) -> dict:
        if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)):
            raise ValueError("查询请求标识无效。")
        request_id = request_id or uuid.uuid4().hex
        if self.is_monitoring:
            raise RuntimeError("监控运行中，请先停止监控后再分析。")
        # A query navigates the browser away from the order or verification page the user still has to finish.
        if self.order_journal.pending():
            raise RuntimeError("存在待支付或待核对订单，受控浏览器需留给订单页，请先处理原订单再查询。")
        config = validate_config(raw_config)
        # A query may broaden the train filter or use unsaved edits. It must
        # never replace the explicitly saved trip or invalidate its draft.
        self.state = self.state.with_safety(config["auto_submit"], config["auto_alternate"])
        self.emit_state()
        with self._driver_lock:
            rows, queries, snapshots, renumber = [], [], [], []
            date_config = config
            sequence = 0
            targets = parse_codes(config.get("train_code", ""), upper=True)
            try:
                if not CORE_AVAILABLE or PageAnalyzer is None:
                    raise RuntimeError(f"核心模块不可用: {CORE_IMPORT_ERROR}")
                driver = self._ensure_driver()
                analyzer = self._page_analyzer(driver, self.log)
                for sequence, travel_date in enumerate(self._valid_dates(config, announce=True), 1):
                    date_config = {**config, "date": travel_date}
                    self.emit("queryStarted", {"run_id": None, "request_id": request_id, "query_id": f"{request_id}:{sequence}",
                                               "sequence": sequence, "conditions": query_conditions(date_config), "started_at": time.time()})
                    date_rows = analyzer.open_fill_query_and_analyze(date_config)
                    if date_rows is None:
                        raise RuntimeError("查询未完成")
                    queries.append({**getattr(analyzer, "last_query", {}), "date": travel_date})
                    snapshots.append(query_snapshot(date_config, date_rows, query_id=f"{request_id}:{sequence}", sequence=sequence,
                                                    fetched_at=getattr(analyzer, "last_query", {}).get("fetched_at")))
                    if date_rows:
                        rows.extend([{**row, "date": travel_date} for row in date_rows])
                        self.train_schedules.observe_query(date_rows, travel_date, date_config)
                        renumber.extend(self._renumber_suggestions(targets, date_rows, travel_date))
                self.query_results = rows
                self.emit("results", {"rows": rows, "queries": queries, "snapshots": snapshots, "request_id": request_id,
                                      "renumber": renumber})
                return self.emit_state(self.state.with_query_ready(True, config, f"已解析 {len(rows)} 行查询结果"))
            except Exception as exc:
                snapshots.append(query_snapshot(date_config, [], query_id=f"{request_id}:{sequence}", sequence=sequence, error=f"查询失败：{exc}"))
                self.query_results = rows
                self.emit("results", {"rows": rows, "queries": queries, "snapshots": snapshots, "request_id": request_id,
                                      "renumber": renumber})
                return self.emit_state(self.state.with_error(f"查询分析失败: {exc}"))
            finally:
                self._flush_train_schedules()

    def _renumber_suggestions(self, targets, rows, travel_date):
        """Saved trains absent from one complete manual result, matched by remembered stations and times.

        One manual result is enough here: a suggestion changes nothing until the user confirms it.
        """
        listed = {row.get("train") for row in rows}
        suggestions = []
        for train in targets:
            if train not in listed and (found := self.train_schedules.candidates(train, rows)):
                suggestions.append({"train": train, "date": travel_date, "candidates": found})
                self.log(f"💡 {train} 不在 {travel_date} 的查询结果中，可能已改为 {'、'.join(entry['train'] for entry in found)}："
                         "出发、到达站和时刻与此前记录一致。")
        return suggestions

    def _flush_train_schedules(self):
        try:
            self.train_schedules.flush()
        except Exception as exc:
            self.log(f"车次时刻记录保存失败：{exc}", "WARN")

    def start_monitor(self, raw_config: dict, confirmed: bool = False, expected_dates: Optional[list] = None, *, admission=None) -> dict:
        requested_at = time.time()
        config = validate_config(raw_config)
        config.pop("_confirmed_dates", None)  # A previous task's snapshot cannot constrain a new confirmation.
        if self.order_journal.pending():
            raise RuntimeError("存在待支付或待核对订单，请点击继续核对，不能重复启动提交。")
        if config.get("auto_submit") or config.get("auto_alternate"):
            self.order_journal.require_clear()
        from railwatch_config_contract import automation_config_issue
        issue = automation_config_issue(config)
        if issue:
            raise ValueError(issue)
        confirmation = self._automation_confirmation(config)
        if confirmation and confirmed is not True:
            return confirmation
        if self.notification_credentials_pending:
            self.log(KEYCHAIN_PENDING_HINT, "WARN")
        with self._task_lock:
            if self._admission_closed or self._release_unknown or self.is_monitoring or self._browser_busy:
                raise RuntimeError("监控运行中或正在停止，请等待当前任务退出。")
            target = resolve_sale_timestamp(config) if config.get("timer_enabled") else None
            actual_dates = self._valid_dates(config, max(requested_at, target or requested_at), announce=True)
            if expected_dates is not None and (not isinstance(expected_dates, list) or actual_dates != expected_dates):
                raise ValueError("执行日期已变化，请重新核对启动摘要。")
            config["_confirmed_dates"] = tuple(actual_dates)
            task = MonitorTask(config, target, started_at=requested_at)
            task.confirmed = confirmed is True
            from railwatch_rehearsal import public_trip
            self.order_journal.mark(task.run_id, "target_sale", detail={"target_at": target, "trip": public_trip(config)})
            # Publish ownership only after the required startup record succeeds.
            with admission or nullcontext(0) as sequence:
                self._task_sequence = sequence
                self._task = task
            self.state = replace(self.state.with_safety(config["auto_submit"], config["auto_alternate"]).with_monitoring(True), human_action={}, prefill={}, prefill_notice="")
            self._transition(task, "preparing")
            task.thread = threading.Thread(target=lambda: self._run_task_worker(task, lambda: self._monitor_worker(deepcopy(config), task)), name=f"railwatch-monitor-{task.run_id[:8]}", daemon=True)
            task.thread.start()
            threading.Thread(target=lambda: self._finish_task(task), name="railwatch-task-finalizer", daemon=True).start()
            return state_to_payload(self.state)

    @staticmethod
    def _permissions(target):
        return {key: target[key] for key in ("order_revision", "can_dismiss", "can_manual_resolve", "manual_resolve_after",
                                           "official_status", "last_observation", "verification", "history_risks")}

    def dismiss_order(self, intent_id: str, confirmed: bool = False, *, order_revision=None) -> dict:
        with self._task_lock:
            if self._admission_closed or self._release_unknown or self.is_monitoring or self._browser_busy:
                raise RuntimeError("请等待当前监控或浏览器任务退出后再结束核对。")
            pending = self.order_journal.pending()
            if not pending or not intent_id or pending["intent"]["intent_id"] != intent_id:
                raise ValueError("待核对记录已变化，请刷新后重试。")
            if not pending["can_dismiss"] or pending["order_revision"] != order_revision:
                raise ValueError("ORDER_INTENT_CHANGED：订单仍受保护或已变化，请刷新。")
            if confirmed is not True:
                return {"requires_confirmation": True, "title": "结束本次核对",
                        "message": "结束后可重新启动监控，并保留本地历史记录。此操作不会取消12306订单；如曾提交或手动下单，请先在官方页面核对并处理。是否继续？"}
            self.order_journal.dismiss(intent_id, order_revision)
            self._task = None
            self.state = replace(self.state, human_action={})
            self.state = replace(self.state, order={}, task={}, monitoring=False,
                                 phase=AppPhase.QUERY_READY, risk_level="notice", error_message="",
                                 status_message="已结束本次核对，可重新启动监控")
            self.log("已结束本次本地订单核对，保留历史记录，可重新启动监控。", "INFO")
            result = self.emit_state()
            self.emit("orderDismissed", {"intent_id": intent_id})
            return result

    def manual_resolve_order(self, intent_id: str, confirmed: bool = False, *, order_revision=None) -> dict:
        with self._task_lock:
            if self._admission_closed or self._release_unknown or self.is_monitoring or self._browser_busy:
                raise RuntimeError("请等待当前监控或浏览器任务退出后再人工核实。")
            target = self.order_journal.review_target(intent_id)
            if not target or not target.get("can_manual_resolve") or target["order_revision"] != order_revision:
                raise ValueError("ORDER_INTENT_CHANGED：订单状态已变化，请刷新。")
            if confirmed is not True:
                return {
                    "requires_confirmation": True,
                    "title": "确认人工核实并解除锁定",
                    "message": "此操作不会取消 12306 官网订单，也不会修改官网状态，仅记录一次本地人工核实并保留全部原始记录。请确认已在 12306 官网核实该记录不存在待支付或进行中的重复订单。是否继续？",
                }
            was_unresolved = bool(target["unresolved"])
            self.order_journal.manual_resolve(intent_id, order_revision)
            scan = self.order_journal.history_scan
            has_live = self.order_journal.pending() is not None
            if was_unresolved:
                self._task = None
                self.state = replace(
                    self.state,
                    order={},
                    task={},
                    human_action={},
                    monitoring=False,
                    history_scan=scan,
                    phase=AppPhase.QUERY_READY,
                    risk_level="notice",
                    error_message="",
                    status_message="已记录人工核实并解除当前订单锁定",
                )
            else:
                clear = scan.get("state") == "clear"
                remaining = scan.get("count")
                status_msg = ("历史订单风险已全部核实解除" if clear
                              else f"已人工核实 1 条历史订单，剩余 {remaining} 项待核实"
                              if isinstance(remaining, int) else "已人工核实 1 条历史订单，历史风险检查待刷新")
                self.state = replace(
                    self.state,
                    history_scan=scan,
                    human_action={} if (clear and not has_live) else self.state.human_action,
                    status_message=status_msg,
                )
            self.log(f"已记录本地人工核实并解除意图 {intent_id} 的锁定（不取消官网订单）。", "INFO")
            result = self.emit_state()
            if was_unresolved:
                self.emit("orderDismissed", {"intent_id": intent_id, "manual_resolved": True})
            elif scan.get("state") == "clear" and not has_live:
                self.emit("orderDismissed", {"intent_id": intent_id, "manual_resolved": True})
            else:
                self.emit("historyRiskResolved", {"intent_id": intent_id, "history_scan": scan})
            return result

    def order_history(self, limit: int = 20, cursor: Optional[str] = None, status: Optional[str] = None) -> dict:
        if self.order_journal.history_scan["state"] in ("failed", "blocked"):
            self.order_journal.scan_history()
        with self._task_lock:
            current_scan = self.order_journal.history_scan
            if current_scan["state"] != "pending" and current_scan != self.state.history_scan:
                self.state = replace(self.state, history_scan=current_scan)
                self.emit_state()
        page = (self.order_journal.risk_page(limit, cursor) if status == "history_risk" else
                self.order_journal.history_page(limit=limit, cursor=cursor, status=status))
        page["history_scan"] = self.order_journal.history_scan
        for item in page["items"]:
            item["observing"] = item["intent_id"] == self._observing_intent_id
            item["next_check_at"] = self._order_next_check_at if item["observing"] else None
            item["check_failures"] = self._order_check_failures if item["observing"] else 0
        return page

    def order_detail(self, intent_id: str) -> dict:
        detail = self.order_journal.history_detail(intent_id)
        detail["summary"]["observing"] = intent_id == self._observing_intent_id
        detail["summary"]["next_check_at"] = self._order_next_check_at if detail["summary"]["observing"] else None
        detail["summary"]["check_failures"] = self._order_check_failures if detail["summary"]["observing"] else 0
        return detail

    def continue_order(self, intent_id=None, *, order_revision=None, admission=None, **extra) -> dict:
        """Authorize one read of this local identity, never a saved execution."""
        if extra or not isinstance(intent_id, str) or not intent_id.strip() or not isinstance(order_revision, str):
            raise ValueError("仅允许指定待核对意图和版本，请刷新。")
        with self._task_lock:
            if self._admission_closed or self._release_unknown or self.is_monitoring or self._browser_busy:
                raise RuntimeError("请等待当前浏览器任务退出后再继续核对")
            pending = self.order_journal.review_target(intent_id)
            if pending["order_revision"] != order_revision:
                raise ValueError("ORDER_INTENT_CHANGED：待核对订单已变化，请刷新。")
            task = MonitorTask({key: pending["config"][key] for key in
                                ("order_watch_enabled", "order_watch_interval_seconds") if key in pending["config"]})
            with admission or nullcontext(0) as sequence:
                self._task_sequence = sequence
                self._task = task
            self._transition(task, "reconciling", message="正在核对原订单")
            task.thread = threading.Thread(target=lambda: self._run_task_worker(task, lambda: self._resume_order_worker(task, pending)), daemon=True)
            task.thread.start()
            threading.Thread(target=lambda: self._finish_task(task), daemon=True).start()
            return state_to_payload(self.state)

    def _resume_order_worker(self, task, pending):
        self._event_context.run_id = task.run_id
        self._start_monitor_heartbeat()
        intent = OrderIntent.from_dict(pending["intent"])
        try:
            with self._driver_lock, self.order_journal.review_lease():
                if task.cancel.is_set():
                    return
                driver = self.driver
                if driver is None:
                    self._handle_human_action({"message": "请先打开受控浏览器，登录并打开官网订单详情，再继续核对。"})
                    return
                known_id = pending["result"].get("order_id", "")
                with guard_browser(driver, task, lambda: self._transition(task), call_lock=self._driver_call_lock):
                    # Only the current visible page (plus read-only waitlist detail modal
                    # when collapsed). No navigation, form editor, signing or trading callbacks.
                    page = OrderPage(driver, task.cancel.is_set)
                    observed = page.result(intent, submitted=True, known_id=known_id)
                    if (intent.kind == "alternate" and observed.status == "unknown"
                            and isinstance(OrderPage, type) and isinstance(page, OrderPage)):
                        snap = page.snapshot()
                        orders = snap.get("orders") or []
                        if any(r.get("detail_button") or (intent.new_train_windows and r.get("new_train_accepted")) for r in orders):
                            observed = page._result_with_alternate_details(
                                snap, intent, submitted=True, known_id=known_id
                            )
                    result = self.order_journal.record(intent, observed, expected_revision=pending["order_revision"])
                    if self._task is not task:
                        return
                    if not pending["unresolved"]:
                        scan = self.order_journal.history_scan
                        self.state = replace(self.state, history_scan=scan)
                        self.emit_state()
                        if self.order_journal.history_detail(intent.intent_id)["summary"].get("history_risks"):
                            reason = (observed.reason or "未在当前官网页面读到匹配的订单终态").rstrip("。")
                            hint = ("请先在受控浏览器登录 12306 并切换到对应订单页"
                                    "（候补单请看「待支付 / 待兑现 / 已处理订单」，普通单请看「未完成 / 未出行 / 历史订单」）后再点「继续核对」；"
                                    "若官网已无该订单或确认已结束，可在订单中心点击「确认已核实」手动解除风险。")
                            self._handle_human_action({"message": f"{reason}。{hint}"})
                        else:
                            if observed.status in TERMINAL and result.status == observed.status:
                                self.log(f"历史订单意图 {intent.intent_id} 已根据官网终态完成核对并解除风险。", "SUCCESS")
                            else:
                                self.log(f"历史订单意图 {intent.intent_id} 风险已按当前记录状态解除。", "INFO")
                            has_live = self.order_journal.pending() is not None
                            if scan.get("state") == "clear" and not has_live:
                                self.state = replace(self.state, human_action={}, status_message="历史订单风险已全部核实解除")
                                self.emit_state()
                                self.emit("orderDismissed", {"intent_id": intent.intent_id})
                            else:
                                self.emit("historyRiskResolved", {"intent_id": intent.intent_id, "history_scan": scan})
                        return
                    self._handle_order(intent, result, notify=result.status != pending["official_status"])
                    if observed.status in ("unknown", "verification") or observed.status != result.status:
                        self._handle_human_action({"message": observed.reason or "未获得新的匹配证据，请核对官网原订单。"})
                    elif result.status in ("pending_payment", "active") and not task.cancel.is_set():
                        self._observe_order_legacy(task, driver, intent, result)
        except TaskCancelled:
            pass
        except Exception:
            self._handle_human_action({"message": "订单或会话已变化，请打开官网订单详情后刷新核对。"})
        finally:
            self._event_context.run_id = None

    def _refresh_prefill_progress(self, run_id):
        from railwatch_prefill_progress import read_prefill_progress
        try:
            self.state = replace(self.state, prefill=read_prefill_progress(self.order_journal, run_id))
        except Exception:
            self.log("预填进度暂时无法读取，订单处理继续。", "WARN")

    def _publish_prefill_notice(self, reason):
        """Tell the user that this run falls back to the regular query, and why."""
        if not self._owns_context():
            return
        self.state = replace(self.state, prefill_notice=str(reason).rstrip("。"))
        self.emit_state()

    def _publish_prefill_progress(self, run_id, stage=None):
        if not self._owns_context():
            return
        self._refresh_prefill_progress(run_id)
        if stage == "regular_auto_reconcile" and self._task:
            self._transition(self._task, "reconciling", message="官网暂时异常，正在自动核对原订单")
        else:
            self.emit_state()

    def _handle_order(self, intent, result, *, notify=True):
        if not self._owns_context():
            return
        pending = self.order_journal.pending()
        if pending and pending["intent"]["intent_id"] != intent.intent_id:
            return
        stage = "alternate_pending_payment" if result.status == "pending_payment" and intent.kind == "alternate" else result.status
        payload = {**result.payload(), "stage": stage, "label": STAGES[stage],
                   "intent": {"intent_id": intent.intent_id, "kind": intent.kind, "train_code": intent.train_code,
                              "date": intent.date, "seat": intent.seat,
                              "deadline": intent.deadline, "new_train_windows": [asdict(item) for item in intent.new_train_windows],
                              "choices": [asdict(choice) for choice in intent.combinations] if intent.kind == "alternate" else []},
                   "updated_at": time.time(), "recovery_required": result.status in ("unknown", "verification")}
        if pending:
            payload.update(self._permissions(pending))
        self.state = replace(self.state, order=payload, history_scan=self.order_journal.history_scan,
                             status_message=STAGES[stage])
        if self.state.prefill:
            self._refresh_prefill_progress(self.state.prefill["run_id"])
        if result.status not in ("unknown", "verification"):
            self.state = replace(self.state, human_action={})
        if self._task:
            self._transition(self._task, stage, message=STAGES[stage])
        else:
            self.emit_state()
        if notify and result.status in ("pending_payment", "active", "fulfilled"):
            message = (f"{order_push_summary(intent)}。请立即完成预付款，支付后候补才生效；可在官方页面或手机 12306 App 的候补订单里支付。"
                       if stage == "alternate_pending_payment" else
                       f"{order_push_summary(intent)}。请在官方页面或手机 12306 App 的未完成订单里完成支付。"
                       if stage == "pending_payment" else "已根据匹配的官方订单确认状态。")
            self.emit("notify", {"title": STAGES[stage], "message": message, "priority": "urgent",
                                 "event_id": f"order:{intent.intent_id}:{stage}"})
            event_type = "payment" if stage in ("pending_payment", "alternate_pending_payment") else "alternate_active" if stage == "active" else "alternate_fulfilled" if intent.kind == "alternate" else "purchase_success"
            self._notify_async(STAGES[stage], message, event_type=event_type,
                               event_key=f"order:{intent.intent_id}:{stage}")

    def _notify_async(self, title, message, *, event_type="verification", event_key=None):
        run_id = self._task.run_id if self._task else "idle"
        key = event_key or f"{run_id}:{event_type}:{title}:{message}"
        self.notification_service.enqueue(title, message, event_type=event_type, event_key=key)

    def _observe_order(self, task, driver, intent, previous):
        if task.config.get("order_watch_enabled", True) and previous.order_id:
            return self._observe_continuously(task, driver, intent, previous)
        return self._observe_order_legacy(task, driver, intent, previous)

    def _maybe_remind_pending_payment(self, intent, result, elapsed):
        is_alternate = intent.kind == "alternate"
        fallback_seconds = ALTERNATE_PAYMENT_URGENT_FALLBACK_SECONDS if is_alternate else REGULAR_PAYMENT_URGENT_FALLBACK_SECONDS
        deadline = result.review.get("payment_deadline_at")
        if type(deadline) is int or type(deadline) is float and math.isfinite(deadline):
            now = time.time()
            if not now < deadline <= now + PAYMENT_URGENT_SECONDS:
                return False
            timing = f"预计剩余 {math.ceil((deadline - now) / 60)} 分钟。"
        elif elapsed >= fallback_seconds:
            timing = f"已待支付 {int(elapsed // 60)} 分钟，剩余分钟数请以官方支付页面为准。"
        else:
            return False
        try:
            claimed = self.order_journal.claim_payment_urgent(intent.intent_id, result.order_id)
        except sqlite3.Error:
            self.log("待支付临期提醒暂未发送，稍后重试。", "WARN")
            return False
        if claimed:
            title = "待支付即将超时"
            destination = "候补订单" if is_alternate else "未完成订单"
            message = f"{order_push_summary(intent)}。{timing}请尽快在 12306 官方页面或手机 12306 App 的{destination}中完成支付。"
            event_id = f"order:{intent.intent_id}:payment_urgent"
            self.emit("notify", {"title": title, "message": message, "priority": "urgent", "event_id": event_id})
            self._notify_async(title, message, event_type="payment", event_key=event_id)
        return True

    def _observe_continuously(self, task, driver, intent, previous):
        from railwatch_policies import ORDER_POLICIES
        interval = max(ORDER_POLICIES["min_watch_interval_seconds"], min(ORDER_POLICIES["max_watch_interval_seconds"],
                       float(task.config.get("order_watch_interval_seconds", ORDER_POLICIES["order_watch_interval_seconds"]))))
        page = OrderPage(driver, task.cancel.is_set, lambda seconds: self._task_wait(task, seconds), log=self.log)
        started = time.monotonic()
        pending_since = self.order_journal.pending_payment_since(intent.intent_id) if previous.status == "pending_payment" else None
        pending_age = max(0, time.time() - pending_since) if pending_since is not None else 0
        reminder_checked = False
        next_probe = started + interval
        self._observing_intent_id = intent.intent_id
        self._order_check_failures = 0
        try:
            while not task.cancel.is_set():
                now = time.monotonic()
                pending = previous.status == "pending_payment"
                if pending and not reminder_checked:
                    reminder_checked = self._maybe_remind_pending_payment(intent, previous, pending_age + now - started)
                cadence = 1 if now - started < 10 else 5 if now - started < 60 else 15
                delay = min(cadence, max(0, next_probe - now)) if pending else max(0, next_probe - now)
                self._order_next_check_at = time.time() + delay
                self.state = replace(self.state, order={**self.state.order, "observing": True,
                    "next_check_at": self._order_next_check_at, "check_failures": self._order_check_failures})
                self.emit_state()
                self._task_wait(task, delay)
                if task.cancel.is_set():
                    break
                probe = not pending or time.monotonic() >= next_probe
                try:
                    with self._driver_call_lock:
                        result = (page.probe_known_order(intent, previous.order_id) if probe else
                                  page.result(intent, submitted=True, known_id=previous.order_id))
                except TaskCancelled:
                    raise
                except Exception as exc:
                    self.order_journal.note_check(intent.intent_id, "error")
                    if is_session_lost(exc):
                        raise
                    if browser_tab_restore_failed(exc):
                        self._handle_human_action({"message": "未能恢复原订单标签页，请打开官网详情后继续核对。"})
                        break
                    result = None
                if result is not None:
                    self.order_journal.note_check(intent.intent_id, result.status)
                    if (result.status != previous.status and result.status != "unknown"
                            or result.evidence.get("queue")):
                        observed = result
                        result = self.order_journal.record(intent, observed)
                        if self._task is not task:
                            break
                        if result.status != previous.status:
                            self.order_journal.mark(task.run_id, result.status, intent.intent_id)
                        self._handle_order(intent, result, notify=result.status != previous.status)
                        if observed.status == "verification":
                            self._handle_human_action({"message": observed.reason})
                            break
                        if result.status != observed.status:
                            result = None
                if self._task is not task:
                    break
                if result is None or result.status == "unknown":
                    if probe or result is None:
                        self._order_check_failures += 1
                        delay = min(ORDER_POLICIES["max_watch_interval_seconds"], interval * 2 ** min(self._order_check_failures, 5))
                        next_probe = time.monotonic() + delay
                        if self._order_check_failures == 1:
                            self.log("本轮未取得匹配订单证据，保留最后确认状态，稍后继续核对。", "WARN")
                    continue
                if probe:
                    self._order_check_failures = 0
                    next_probe = time.monotonic() + interval
                if result.order_id != previous.order_id or result.evidence.get("matched") is not True:
                    continue
                if result.status == previous.status:
                    refresh_review = probe and bool(result.review)
                    result = replace(result, review={**previous.review, **result.review})
                    if refresh_review:
                        result = self.order_journal.refresh_review(intent, result)
                        current = self.order_journal.pending()
                        if not current or self._task is not task:
                            break
                        self.state = replace(self.state, order={**self.state.order, **self._permissions(current),
                                                               "review": result.review, "updated_at": time.time()})
                        self.emit_state()
                previous = result
                if result.status in ("unknown", "verification"):
                    self._handle_human_action({"message": result.reason or "请在官方页面核对原订单后继续。"})
                    break
                if result.status not in ("pending_payment", "active"):
                    break
        finally:
            if self._task is task:
                self._observing_intent_id = None
                self._order_next_check_at = None
                current = self.order_journal.pending()
                permissions = self._permissions(current) if current else {}
                self.state = replace(self.state, order={**self.state.order, **permissions, "observing": False, "next_check_at": None})
            try:
                self.order_journal.flush_checks()
            except Exception:
                self.log("订单核对时间保存失败，将在后续核对或退出时重试。", "WARN")
            self.emit_state()

    def _observe_order_legacy(self, task, driver, intent, previous):
        # Read the page only; never refresh or leave an interactive payment page.
        page = OrderPage(driver, task.cancel.is_set, lambda seconds: self._task_wait(task, seconds))
        unknown_since = None
        started_at = time.monotonic()
        self._observing_intent_id = intent.intent_id
        try:
            while not task.cancel.is_set():
                elapsed = time.monotonic() - started_at
                if elapsed >= ORDER_OBSERVATION_SECONDS:
                    self._handle_human_action({"message": "已停止自动核对，官方订单状态未改变；请在官方页面处理后点击继续核对。"})
                    break
                delay = 1 if elapsed < 10 else 5 if elapsed < 60 else 15
                self._task_wait(task, min(delay, ORDER_OBSERVATION_SECONDS - elapsed))
                if task.cancel.is_set(): break
                try:
                    with self._driver_call_lock:
                        result = page.result(intent, submitted=True, known_id=previous.order_id)
                except TaskCancelled:
                    raise
                except Exception:
                    self.order_journal.note_check(intent.intent_id, "error")
                    raise
                self.order_journal.note_check(intent.intent_id, result.status)
                if result.status == "unknown":
                    if result.evidence.get("queue"):
                        trusted = self.order_journal.record(intent, result)
                        self._handle_order(intent, trusted, notify=False)
                    unknown_since = unknown_since or time.monotonic()
                    if time.monotonic() - unknown_since > 30:
                        self._handle_human_action({"message": "请完成支付后打开官方订单详情，再点击“继续核对”查看生效状态。"})
                        break
                    continue
                unknown_since = None
                if result.status != previous.status:
                    observed = result
                    result = self.order_journal.record(intent, observed)
                    if self._task is not task:
                        break
                    if result.status != previous.status:
                        self.order_journal.mark(task.run_id, result.status, intent.intent_id)
                    self._handle_order(intent, result, notify=result.status != previous.status)
                    if observed.status == "verification":
                        self._handle_human_action({"message": observed.reason})
                        break
                previous = result
                if result.status not in ("pending_payment",):
                    break  # Official queue continues after the local observer stops.
        finally:
            if self._task is task:
                self._observing_intent_id = None
            try:
                self.order_journal.flush_checks()
            except Exception:
                self.log("订单核对时间保存失败，将在后续核对或退出时重试。", "WARN")

    def _run_task_worker(self, task, worker):
        try:
            if not task.cancel.is_set():
                worker()
        finally:
            self._record_task_finished(task)

    def _record_task_finished(self, task):
        # Persist before the worker announces completion; otherwise clear-data
        # can race the finalizer's last SQLite write after the worker has exited.
        with self._task_lock:
            if task.finish_recorded:
                return
            terminal = task.status if task.status in ("human_action", "error", "hit", *STAGES.keys()) else "stopped"
            try:
                self.order_journal.mark(task.run_id, "task_finished", detail={"status": terminal})
            except Exception:
                self.log("任务结束状态保存失败，复盘可能不完整。", "WARN")
            task.finish_recorded = True

    def _finish_task(self, task):
        if task.thread:
            task.thread.join()
        with self._task_lock:
            self._record_task_finished(task)
            task.done.set()
            if task is self._task:
                terminal = task.status if task.status in ("human_action", "error", "hit", *STAGES.keys()) else "stopped"
                self._transition(task, terminal)

    def stop_monitor(self, *, through=None) -> dict:
        with self._task_lock:
            if self.is_monitoring and (through is None or self._task_sequence <= through):
                self._task.cancel.set()
                self._transition(self._task, "stopping")
            return self.emit_state()

    def system_resumed(self) -> dict:
        if self.is_monitoring:
            self._handle_human_action({"message": "电脑已从休眠恢复，请核对时间、登录及订单状态后继续。"})
        return self.emit_state()

    FOCUS_BROWSER_LOCK_TIMEOUT_SECONDS = 5.0

    def focus_browser(self) -> dict:
        if self._release_unknown or self._admission_closed:
            raise RuntimeError("正在关闭浏览器或尚未确认资源释放。")
        message = "受控浏览器未打开，请先在系统设置中打开登录页。"
        if not self._driver_call_lock.acquire(timeout=self.FOCUS_BROWSER_LOCK_TIMEOUT_SECONDS):
            raise RuntimeError("受控浏览器正在执行核对或操作，请稍后再试。")
        try:
            driver = self.driver
            if driver is None:
                raise RuntimeError(message)
            try:
                with browser_tab_lifecycle(driver):
                    handle = driver.current_window_handle
                    if not handle:
                        raise RuntimeError(message)
                    driver.switch_to.window(handle)
                    try:
                        driver.execute_cdp_cmd("Page.bringToFront", {})
                    except Exception as exc:
                        if is_session_lost(exc):
                            raise
                        driver.execute_script("window.focus();")
            except (Exception, TaskCancelled):
                raise RuntimeError(message) from None
        finally:
            self._driver_call_lock.release()
        return {"focused": True}

    @idle_browser_command
    def close_browser(self, confirmed: bool = False) -> dict:
        if not self.driver:
            return {"closed": False}
        if self.is_monitoring:
            raise RuntimeError("监控运行中，请先停止监控后再关闭浏览器。")
        if not confirmed:
            return {
                "requires_confirmation": True,
                "title": "关闭浏览器",
                "message": "是否关闭受控的 Chrome 会话？",
            }
        try:
            with self._driver_lock:
                driver, self.driver = self.driver, None
                self.device_id_protector = None
                self.emit_state(replace(self.state, login_ready=False, query_ready=False))
                error = self._dispose_driver(driver)
                if error is not None and not is_session_lost(error):
                    self._release_unknown = True
                    raise error
                if error is not None:
                    self.log("浏览器窗口已被关闭，残留会话已释放。", "WARN")
            self.log("浏览器已关闭。", "SUCCESS")
            return {"closed": True}
        except Exception as exc:
            self.log(f"关闭浏览器失败: {exc}", "ERROR")
            raise

    @idle_browser_command
    def clear_local_data(self, confirmed: bool = False) -> dict:
        if not confirmed:
            return {
                "requires_confirmation": True,
                "title": "清除本地数据",
                "message": "将关闭 RailWatch 受控浏览器，并删除本地配置、12306 登录信息、订单与复盘记录、日志、界面/窗口状态、更新缓存和下载的驱动。不会取消官方订单。是否继续？",
            }
        with self._idle_lock:
            self.notification_service.pause("reset")
            try:
                return self._clear_local_data()
            finally:
                self.notification_service.resume("reset")

    def _clear_local_data(self) -> dict:
        if self.is_monitoring:
            raise RuntimeError("监控运行中，请先停止监控后再清除本地数据。")
        if self.order_journal.pending():
            raise RuntimeError("仍有未完成订单，请先核对官方订单状态，避免清除记录后重复提交。")
        self.order_journal.require_clear()
        target = checked_data_path(self.data_dir)
        process = getattr(getattr(self.driver, "service", None), "process", None)
        owned_pid = getattr(process, "pid", 0)
        if self.driver:
            self._release_driver()
            self.state = replace(self.state, login_ready=False, query_ready=False)
            self.emit_state()
        release_orphan_browsers(target, owned_pid if isinstance(owned_pid, int) else 0)
        self.order_journal.flush_checks()
        self.order_journal.flush_telemetry()
        self.order_journal.require_clear()
        with self._settings_lock:
            journal, remaining = reset_directory(target, lambda: OrderJournal(os.path.join(target, "orders.sqlite3")))
            self.order_journal = journal
            self.train_schedules = TrainSchedules(self.data_dir)
            self.notification_service.update_settings()
            self._notification_read_failed = False
            self._notification_digest = None
            self._notification_warning = ""
            self.config_manager = ConfigManager(self.data_dir) if CORE_AVAILABLE and ConfigManager else None
            # Reserve both accounts before unlocking so deletion cannot race a new save.
            delete_keychain = (self._secret_store is not None and not self._credential_reads
                               and self._keychain_write_lock.acquire(blocking=False))
        keychain_warning = self._clear_keychain_secrets(delete_keychain)
        self._task = None
        self._last_rehearsal_at = float("-inf")
        self._param_filler = None
        with self._station_resolver_lock:
            self._station_resolver = None
        self.device_id_protector = None
        self._chromedriver_repair_error = None
        self._invalidate_runtime_caches(chrome=True, connectivity=True)
        self.chromedriver_path = PACKAGED_CHROMEDRIVER_PATH if os.path.exists(PACKAGED_CHROMEDRIVER_PATH) else str(target / CHROMEDRIVER_NAME)
        self._keep_alive_last_state = None
        self._keep_alive_unknown_count = 0
        self.query_results = []
        self.state = RailWatchState.initial()
        self.clear_log()
        self.emit("results", {"rows": []})
        self.emit_state()
        warning = " ".join(filter(None, [
            "配置与运行状态已重置，但部分旧文件仍被占用，尚未彻底清除。关闭相关程序后再次点击清除数据可重试。" if remaining else "",
            keychain_warning]))
        self.log(warning or "本地 RailWatch 数据已清除，请重新检查环境并登录。", "WARN" if warning else "SUCCESS")
        return {"cleared": True, "data_dir": str(target), "cleanup_pending": bool(remaining or keychain_warning),
                "remaining_paths": remaining, "warning": warning}

    def export_log(self, path: Optional[str] = None, entries: Optional[list] = None) -> dict:
        if entries is None:
            with self._log_lock:
                entries = list(self.log_entries)
        else:
            # The desktop snapshot includes stderr and paused events that are
            # not necessarily present in this runtime's in-memory buffer.
            if not isinstance(entries, list) or len(entries) > MAX_LOG_ENTRIES * 2:
                raise ValueError("导出日志数据无效。")
            if any(not isinstance(entry, dict) or any(not isinstance(entry.get(key), str)
                   for key in ("time", "level", "message")) for entry in entries):
                raise ValueError("导出日志条目无效。")
            entries = [{key: entry[key] for key in ("time", "level", "message")} for entry in entries]
        export_path = path or os.path.join(self.data_dir, f"railwatch-events-{beijing_now().strftime('%Y%m%d-%H%M%S')}-UTC8.txt")
        os.makedirs(os.path.dirname(export_path) or self.data_dir, exist_ok=True)
        with open(export_path, "w", encoding="utf-8") as file:
            for entry in entries:
                file.write(f"[{entry['time']}] [{entry['level']}] {entry['message']}\n")
        self.log(f"事件已导出到 {export_path}", "SUCCESS")
        return {"path": export_path}

    def clear_log(self) -> dict:
        with self._log_lock:
            self.log_entries.clear()
            self.emit("logsCleared", {})
        return {"cleared": True}

    def load_preferences(self) -> dict:
        with self._settings_lock:
            return {
                **load_ui_preferences(self.data_dir),
                **({"notification_warning": self._notification_warning} if self._notification_warning else {}),
                "notification_settings": public_notification_settings(self.notification_service.settings),
            }

    def save_preferences(self, theme: Optional[str] = None, notification_settings: Optional[dict] = None,
                         close_to_tray: Optional[bool] = None, auto_rehearsal: Optional[bool] = None,
                         idle_keep_alive: Optional[bool] = None,
                         sale_reminder_lead_minutes: object = _PREFERENCE_UNSET,
                         maintenance_sleep: Optional[bool] = None) -> dict:
        ui_patch = {}
        if maintenance_sleep is not None:
            ui_patch["maintenance_sleep"] = validate_maintenance_sleep(maintenance_sleep)
        if sale_reminder_lead_minutes is not _PREFERENCE_UNSET:
            ui_patch["sale_reminder_lead_minutes"] = validate_sale_reminder_lead_minutes(sale_reminder_lead_minutes)
        if idle_keep_alive is not None:
            if not isinstance(idle_keep_alive, bool):
                raise ValueError("空闲保持登录必须为布尔值。")
            ui_patch["idle_keep_alive"] = idle_keep_alive
        if auto_rehearsal is not None:
            if not isinstance(auto_rehearsal, bool):
                raise ValueError("自动彩排必须为布尔值。")
            ui_patch["auto_rehearsal"] = auto_rehearsal
        if theme is not None:
            if theme not in ("system", "light", "dark"):
                raise ValueError("主题必须为 system、light 或 dark。")
            ui_patch["theme"] = theme
        if close_to_tray is not None:
            if not isinstance(close_to_tray, bool):
                raise ValueError("关闭到托盘必须为布尔值。")
            ui_patch["close_to_tray"] = close_to_tray
        if notification_settings is not None and not isinstance(notification_settings, dict):
            raise ValueError("通知偏好更新必须为对象。")
        # Include merge AND active-service publication in the same critical
        # section, not just os.replace. Concurrent partial updates then compose.
        with self._settings_lock:
            if notification_settings:
                if self._notification_read_failed:
                    recovered = self._load_notification_settings(retry=True)
                    self.notification_service.update_settings(recovered)
                    self._notification_read_failed = False
                incoming = validate_notification_patch(notification_settings)
                current = self.notification_service.settings
                if "event_channels" in incoming:
                    incoming["event_channels"] = {**current.get("event_channels", {}), **incoming["event_channels"]}
                # Redacted empty string means unchanged; null explicitly clears.
                for field in NOTIFICATION_SECRET_FIELDS:
                    incoming.pop(f"{field}_configured", None)
                    if incoming.get(field, object()) == "":
                        incoming.pop(field)
                    elif field in incoming and incoming[field] is None:
                        incoming[field] = ""
                candidate = {**current, **incoming}
                for field in NOTIFICATION_SECRET_FIELDS:
                    if field in incoming:
                        candidate[f"{field}_configured"] = bool(incoming[field])
                if candidate.get("sound_tone") == "custom" and not candidate.get("sound_custom_file"):
                    raise ValueError("请先导入自定义提示音。")
                if (incoming.get("sound_tone") == "custom" or incoming.get("sound_custom_file")):
                    directory = os.path.join(self.data_dir, "notification-sounds")
                    audio_path = os.path.join(directory, candidate["sound_custom_file"])
                    if (not os.path.isfile(audio_path) or
                            os.path.dirname(os.path.realpath(audio_path)) != os.path.realpath(directory)):
                        raise ValueError("自定义提示音文件不存在，请重新导入。")
                merged = merge_notification_settings(candidate)
                self.notification_service.pause("edit")
                try:
                    self._save_notification_settings(merged)
                    self.notification_service.update_settings(public_notification_settings(merged))
                finally:
                    self.notification_service.resume("edit")
                if "sound_custom_file" in incoming:
                    self._prune_notification_sounds(merged["sound_custom_file"])
            # Each file commits atomically, not as a cross-file transaction.
            # Commit secrets first so encryption failure cannot alter the theme.
            save_ui_preferences(self.data_dir, ui_patch)
            return self.load_preferences()

    def notification_status(self) -> dict:
        return self.notification_service.status()

    def test_notification(self, request_id="", generation=None) -> dict:
        return self.notification_service.test_notification(request_id, generation=generation)

    def _claim_notification(self, channel, event_type, key):
        if not key.startswith("order:"):
            return True
        intent_id, stage = key[len("order:"):].rsplit(":", 1)
        return self.order_journal.claim_notification(intent_id, stage, event_type, channel)

    def sync_server_time(self) -> dict:
        offset = self.server_time_sync.sync(force=True)
        return {
            "offset_seconds": round(offset, 3),
            "server_time": self.server_time_sync.server_now().isoformat(timespec="seconds"),
            "last_error": self.server_time_sync.last_error,
            "clock_source": "system",
            "http_uncertainty_seconds": self.server_time_sync.uncertainty_seconds,
        }

    def _notification_settings_path(self) -> str:
        return os.path.join(self.data_dir, NOTIFICATION_SETTINGS_FILE)

    def _prune_notification_sounds(self, keep: str) -> None:
        """Imported clips are content-addressed; keep only the one the saved settings name."""
        directory = os.path.join(self.data_dir, "notification-sounds")
        try:
            names = os.listdir(directory)
        except OSError:
            return
        for name in names:
            if name != keep and re.fullmatch(r"[a-f0-9]{64}\.(wav|mp3|ogg|m4a)", name):
                try:
                    os.remove(os.path.join(directory, name))
                except OSError:
                    pass  # Still open for playback or already gone; the next save retries.

    @staticmethod
    def _settings_digest(payload):
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest()

    def _read_notification_file(self):
        try:
            with open(self._notification_settings_path(), encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return {}
        if not isinstance(payload, dict):
            raise ValueError("通知设置文件格式无效。")
        return payload

    def _load_notification_settings(self, *, retry=False):
        """Load routing and presence only. The service holds neither blobs nor plaintext."""
        try:
            with self._settings_lock:
                payload = self._read_notification_file()
                migrate = False
                for field in NOTIFICATION_SECRET_FIELDS:
                    payload.pop(field + "_configured", None)
                    value = payload.get(field)
                    if not value:
                        continue
                    if not isinstance(value, str):
                        raise ValueError("凭据格式无效")
                    if self._secret_store is not None:
                        if value.startswith(LOCAL_SECRET_PREFIX) or (
                                value.startswith(KEYCHAIN_SECRET_PREFIX) and value != keychain_marker(field)):
                            raise ValueError("无效的钥匙串标记")
                    elif value.startswith(KEYCHAIN_SECRET_PREFIX):
                        raise ValueError("不能读取其他平台的通知设置")
                    elif os.name == "nt" and not value.startswith(LOCAL_SECRET_PREFIX):
                        payload[field] = protect_local_secret(value, field)
                        migrate = True
                if migrate:
                    atomic_write_json(self._notification_settings_path(), payload)
                self._notification_digest = self._settings_digest(payload)
                return public_notification_settings(payload)
        except (OSError, RuntimeError, ValueError) as exc:
            self._notification_read_failed = isinstance(exc, (OSError, RuntimeError))
            if retry and self._notification_read_failed:
                raise RuntimeError("通知设置文件仍无法读取，未覆盖原文件。请检查文件占用、权限或内容后重试。") from exc
            self.log("通知设置无法读取，已禁用外部通知通道。请重新填写通知设置并保存。", "WARN")
            return public_notification_settings({})

    @property
    def notification_credentials_pending(self):
        return bool(self._credential_reads)

    def _notification_credentials(self, fields, authorized=lambda: True):
        # Take a short snapshot. Neither DPAPI nor a keychain prompt holds up local alerts,
        # preference reads, revocation or reset. The worker checks its generation again afterwards.
        with self._settings_lock:
            payload = self._read_notification_file()
            if not authorized() or self._settings_digest(payload) != self._notification_digest:
                raise PermissionError("通知设置已变更。")
            self._credential_reads += 1
        try:
            if self._secret_store is None:
                return {k: unprotect_local_secret(payload[k], k) for k in fields}
            if any(payload.get(k) and payload[k] != keychain_marker(k) for k in NOTIFICATION_SECRET_FIELDS):
                # A pre-keychain file is migrated only on explicit use, never on a status read.
                self._save_notification_settings(public_notification_settings(payload),
                                                 migration=(payload, authorized))
                with self._settings_lock:
                    if not authorized():
                        raise PermissionError("通知设置已变更。")
                    payload = self._read_notification_file()
            try:
                stored = self._secret_store.read_all(payload.get("keychain_version", "")) or {}
            except Exception as exc:
                if keychain_access_denied(exc):
                    raise PermissionError("系统钥匙串拒绝访问。") from None
                raise RuntimeError("系统钥匙串读取失败。") from None
            return {k: stored.get(k, "") for k in fields if payload.get(k) == keychain_marker(k)}
        finally:
            with self._settings_lock:
                self._credential_reads -= 1

    def _save_notification_settings(self, settings, *, migration=None):
        """An omitted/empty editor value keeps its sealed value. Only null removes it."""
        old = migration[0] if migration else (self._read_notification_file() if self._notification_digest is not None else {})
        if self._notification_digest is not None and self._settings_digest(old) != self._notification_digest:
            raise RuntimeError("通知设置已在其他位置更改，请重新加载后保存。")
        persisted = {k: settings[k] for k in merge_notification_settings()}
        keep = {k for k in NOTIFICATION_SECRET_FIELDS if settings.get(k + "_configured") and not settings[k]}
        if self._secret_store is None:
            for k in NOTIFICATION_SECRET_FIELDS:
                persisted[k] = old[k] if k in keep else protect_local_secret(settings[k], k)
            self._commit_notification_settings(persisted)
            return

        markers = {k for k in NOTIFICATION_SECRET_FIELDS if old.get(k) == keychain_marker(k)}
        previous = old.get("keychain_version", "") if markers else None
        changes = {k: settings[k] for k in NOTIFICATION_SECRET_FIELDS if settings[k]}
        if not changes and keep == markers:
            for k in keep:
                persisted[k] = old[k]
            if previous:
                persisted["keychain_version"] = previous
            self._commit_notification_settings(persisted)
            return
        if not self._keychain_write_lock.acquire(blocking=False):
            raise RuntimeError("系统钥匙串正在更新，请稍后重试。")
        discard = None
        try:
            try:
                if keep & markers:
                    saved = self._secret_store.read_all(previous) or {}
                    if not all(saved.get(k) for k in keep & markers):
                        raise ValueError("原凭据缺失")
                    changes.update({k: saved[k] for k in keep & markers})
                changes.update({k: old[k] for k in keep - markers})
                if changes:
                    version = next_keychain_version(previous)
                    discard = version
                    self._secret_store.write_all(changes, version)
                    if self._secret_store.read_all(version) != changes:
                        raise ValueError("新凭据核验失败")
                    persisted["keychain_version"] = version
                    for k in changes:
                        persisted[k] = keychain_marker(k)
            except Exception:
                raise RuntimeError("macOS 钥匙串写入失败，通知凭据未保存。请检查授权并重试。") from None
            with self._settings_lock:
                if migration and (not migration[1]() or self._notification_digest != self._settings_digest(old)):
                    raise PermissionError("原配置已失效，未切换钥匙串。")
                self._commit_notification_settings(persisted)
                discard = previous
        finally:
            try:
                if discard is not None:
                    self._secret_store.delete(discard)
            except Exception:
                self._notification_warning = "未能清理未使用的钥匙串通知凭据，可通过清除本地数据重试。"
                self.log(self._notification_warning, "WARN")
            finally:
                self._keychain_write_lock.release()

    def _commit_notification_settings(self, persisted):
        atomic_write_json(self._notification_settings_path(), persisted)
        self._notification_digest = self._settings_digest(persisted)

    def _clear_keychain_secrets(self, delete_keychain: bool) -> str:
        if self._secret_store is None:
            return ""
        if not delete_keychain:
            # Deleting now could raise a second authorization prompt on the command path.
            return "钥匙串授权尚未完成，系统钥匙串中的通知凭据尚未删除；处理授权弹窗后可再次清除本地数据。"
        try:
            self._secret_store.delete()
        except Exception:
            return "系统钥匙串中的通知凭据未能删除，请检查授权后再次清除本地数据。"
        finally:
            self._keychain_write_lock.release()
        return ""

    def _monitor_worker(self, config: dict, task=None) -> None:
        config = dict(config)
        config.pop("maintenance_sleep", None)  # Ignore pre-migration trip fields.
        task = task or self._task or MonitorTask(config)
        if self._task is not None and task is not self._task:
            return
        if not task.config:
            task.config = deepcopy(config)
        self._task = task
        self._event_context.run_id = task.run_id
        self.state = replace(self.state, human_action={})
        self._keep_alive_last_state = None
        self._keep_alive_unknown_count = 0
        self._transition(task)
        self._start_monitor_heartbeat()
        try:
            # Freeze the date before every potentially blocking initialization step.
            if config.get("timer_enabled") and task.target_timestamp is None:
                task.target_timestamp = resolve_sale_timestamp(config)
            auto_stop_ts = resolve_optional_beijing_timestamp(config.get("auto_stop_at"), "自动停止时间")
            maintenance_sleep = bool(load_ui_preferences(self.data_dir)["maintenance_sleep"])
            now = time.time()
            if task.cancel.is_set() or self._auto_stop_monitor_if_due(auto_stop_ts, now):
                return
            resume_ts = maintenance_resume_timestamp(now) if maintenance_sleep else None
            if resume_ts is not None:
                self.log("当前处于 12306 夜间维护时段（常规 01:00–05:00，周二 23:30 起），监控已暂停，将在 05:00 自动恢复。")
                self._transition(task, "waiting", next_query_at=resume_ts, message="12306 夜间维护休眠中，05:00 恢复")
                wait_until = min(resume_ts, auto_stop_ts) if auto_stop_ts is not None else resume_ts
                now = self._wait_until_wall_time(task, wait_until)
                if now is None or self._auto_stop_monitor_if_due(auto_stop_ts, now):
                    return
                self.log("12306 维护时段结束，恢复余票监控。")
            if task.target_timestamp is not None and auto_stop_ts is not None and auto_stop_ts <= task.target_timestamp:
                # The deadline wins even when the scheduled query has yet to start.
                self._transition(task, "waiting", next_query_at=auto_stop_ts, message="等待自动停止时间")
                now = self._wait_until_wall_time(task, auto_stop_ts)
                if now is not None:
                    self._auto_stop_monitor_if_due(auto_stop_ts, now)
                return
            if not CORE_AVAILABLE or TicketMonitor is None:
                raise RuntimeError(f"核心模块不可用: {CORE_IMPORT_ERROR}")
            if resume_ts is not None:
                self._transition(task, "preparing")
            with self._driver_lock:
                if task.cancel.is_set():
                    return
                driver = self._ensure_driver()
                if task.cancel.is_set():
                    return
                auto_rehearsal = (config.get("timer_enabled") and task.target_timestamp
                                  and task.target_timestamp - time.time() > 900
                                  and not (maintenance_sleep and maintenance_resume_timestamp(time.time()) is not None)
                                  and load_ui_preferences(self.data_dir).get("auto_rehearsal", False))
                if auto_rehearsal and time.monotonic() - self._last_rehearsal_at < 120:
                    self.log("刚完成过彩排，本次任务跳过自动彩排；复盘不会包含本任务的预测。", "WARN")
                elif auto_rehearsal:
                    self._last_rehearsal_at = time.monotonic()
                    # Not exposed through cancelRehearsal: that would stop the task.
                    # Stopping the task or shutdown still cancels via task.cancel.
                    report = self._run_rehearsal(config, task.cancel, run_id=task.run_id)
                    if report["verdict"] == "blocked" and not task.cancel.is_set():
                        self._handle_human_action({"message": "起售彩排发现关键问题，请查看彩排报告；余票监控仍会继续。"}, stop_task=False)
                    if task.target_timestamp - time.time() < 600:
                        self.log("自动彩排结束时距起售不足十分钟，将立即准备查询页。", "WARN")
                    if task.cancel.is_set():
                        return
                    if self.driver is not driver:
                        raise RuntimeError("彩排后浏览器已失效，请重新打开登录页。")
                config = {**config, "maintenance_sleep": maintenance_sleep}
                with guard_browser(driver, task, lambda: self._transition(task), call_lock=self._driver_call_lock):
                    driver.set_page_load_timeout(30)
                    driver.set_script_timeout(3)
                    self._transition(task)
                    if task.cancel.is_set():
                        return
                    self._param_filler = self._make_param_filler(driver)
                    if task.cancel.is_set():
                        return
                    if not self._prepare_query_page(driver, config, task):
                        return
                    automatic_actions = config.get("auto_submit") or config.get("auto_alternate")
                    if automatic_actions and not self._confirm_automation_login(task):
                        return
                    if not self._check_session_for_task(task):
                        return
                    if self._existing_trip_blocks(driver, config, task):
                        return
                    if config.get("timer_enabled"):
                        config["_target_timestamp"] = task.target_timestamp
                    def task_dates(announce=False):
                        # A tomorrow sale can open a date outside today's window.
                        # Preparation uses the execution day; after the deadline
                        # every query revalidates against the current clock.
                        timestamp = max(time.time(), task.target_timestamp or 0)
                        return self._valid_dates(task.config, timestamp, announce=announce)
                    initial_dates = task_dates(announce=True)
                    monitor = TicketMonitor(
                        driver, config, log_callback=self.log, stop_check=task.cancel.is_set,
                        notify_callback=self._handle_notify, progress_callback=self._handle_progress,
                        query_start_callback=lambda payload: self.emit("queryStarted", payload),
                        on_hit=self._handle_hit, human_action_callback=self._handle_human_action,
                        server_time_sync=self.server_time_sync, param_filler=self._param_filler,
                        wait_callback=lambda seconds: self._task_wait(task, seconds),
                        tick_callback=lambda **kwargs: self._transition(task, **kwargs),
                        session_check=lambda: self._check_session_for_task(task),
                        date_provider=task_dates,
                        order_journal=self.order_journal, on_order=self._handle_order, run_id=task.run_id,
                        train_schedules=self.train_schedules,
                    )
                    monitor.execution_allowed = lambda kind: self._authorization_current(task, driver, kind)
                    monitor.verify_account = lambda kind: self._execution_allowed(task, driver, kind)
                    if maintenance_sleep or auto_stop_ts is not None:
                        # Startup checks can finish after maintenance has already started.
                        recheck_login = (lambda: self._confirm_automation_login(task)) if automatic_actions else None
                        if not monitor.wait_for_monitoring_window(on_maintenance_resume=recheck_login):
                            return
                        if self._auto_stop_monitor_if_due(auto_stop_ts, time.time()):
                            return
                    if config.get("timer_enabled") and not monitor.prepare():
                        return
                    if self._auto_stop_monitor_if_due(auto_stop_ts, time.time()):
                        return
                    armed_prefill = None
                    prefill_adapter = None
                    prefill_skip = prefill_eligible_reason(config, task.target_timestamp, now=time.time())
                    if prefill_skip is None and config.get("date") not in initial_dates:
                        prefill_skip = "预填日期不在本次确认的有效日期内"
                    if (prefill_skip is None and maintenance_sleep and (
                            maintenance_resume_timestamp(time.time())
                            or maintenance_resume_timestamp(task.target_timestamp)
                            or (task.target_timestamp is not None
                                and maintenance_resume_timestamp(task.target_timestamp - 60)))):
                        prefill_skip = "起售时间处于夜间维护休眠时段"
                    if (prefill_skip is not None and task.target_timestamp is not None and config.get("timer_enabled")
                            and config.get("auto_submit") and config.get("prefill_enabled", True) is not False):
                        # The user asked for the pre-fill; say why this run starts without it.
                        self.log(f"本次未使用官方预填：{prefill_skip}", "WARN")
                        self._publish_prefill_notice(prefill_skip)
                    if prefill_skip is None:
                        prefill_adapter = PrefillAdapter(
                            driver,
                            stop=task.cancel.is_set,
                            wait=lambda seconds: self._task_wait(task, seconds),
                            log=self.log,
                            now=time.time,
                        )
                        try:
                            prefill_adapter.execution_allowed = lambda: self._authorization_current(task, driver, "regular")
                            prefill_adapter.verify_account = lambda: self._execution_allowed(task, driver, "regular")
                            armed_prefill = prefill_adapter.prepare(
                                config,
                                task.target_timestamp,
                                param_filler=self._param_filler,
                            )
                            monitor._needs_navigation = True
                            self.order_journal.mark(
                                task.run_id,
                                "prefill_armed",
                                detail={
                                    "date": armed_prefill.date,
                                    "count": len(armed_prefill.candidates),
                                    "candidates": [
                                        {"train": c.train_code, "seat": c.seat, "from": c.from_station, "to": c.to_station}
                                        for c in armed_prefill.candidates
                                    ],
                                },
                            )
                            self._publish_prefill_progress(task.run_id)
                        except TaskCancelled:
                            raise
                        except PrefillFallback as fb:
                            if fb.stage in {"authorization", "account_conflict", "detail_dialog", "editor_readback",
                                            "detail_readback", "passenger_select", "reuse_readback"}:
                                self._handle_human_action({"message": "预填信息、授权或当前页面无法核实，请人工检查。"})
                                return
                            self.log(f"官方预填未启用，回退常规查询：{fb.reason}", "WARN")
                            self._publish_prefill_notice(fb.reason)
                            detail = {"stage": fb.stage, "reason": fb.reason}
                            if fb.query_result is not None:
                                detail.update(query_status=fb.query_result.get("status"),
                                              retry_after_seconds=fb.query_result.get("retry_after_seconds"))
                            self.order_journal.mark(
                                task.run_id,
                                "prefill_fallback",
                                detail=detail,
                            )
                            if fb.query_result is not None and not monitor.absorb_prefill_query_failure(fb.query_result):
                                return
                            if not self._prepare_query_page(driver, config, task):
                                return
                            monitor._apply_loop_date(1, force=True)
                            if not monitor._fill_query_params(force=True):
                                raise ValueError("定时首轮查询参数未就绪，请检查官方页面后重新启动。")
                        except Exception as exc:
                            if is_session_lost(exc):
                                raise
                            # The plan may already be armed when its record or display fails.
                            # A recorded fallback must not also buy through the pre-fill.
                            armed_prefill = None
                            self.log(f"官方预填准备异常（{type(exc).__name__}），已自动回退常规查询。", "WARN")
                            self._publish_prefill_notice("官方预填准备异常，已自动回退常规查询")
                            self.order_journal.mark(
                                task.run_id,
                                "prefill_fallback",
                                detail={"stage": "exception", "reason": type(exc).__name__},
                            )
                            if not self._prepare_query_page(driver, config, task):
                                return
                            monitor._apply_loop_date(1, force=True)
                            if not monitor._fill_query_params(force=True):
                                raise ValueError("定时首轮查询参数未就绪，请检查官方页面后重新启动。")
                    prepared_at = time.time()
                    # The notice rides on this existing marker: no extra write before the sale.
                    self.order_journal.mark(task.run_id, "prepared", detail={
                        "prepared_at": prepared_at, "target_at": task.target_timestamp,
                        **({"prefill_notice": self.state.prefill_notice} if self.state.prefill_notice else {})})
                    if task.target_timestamp and prepared_at > task.target_timestamp - 10:
                        self.log("准备完成时已进入最后10秒或超过起售点；本次继续执行，但不能计作准点准备完成。", "WARN")
                    if config.get("timer_enabled") and not self._wait_for_target_time(config):
                        return
                    if task.cancel.is_set() or self._auto_stop_monitor_if_due(auto_stop_ts, time.time()):
                        return
                    run_query_loop = True
                    if armed_prefill is not None and maintenance_sleep and maintenance_resume_timestamp(time.time()):
                        # Resume with a fresh query if the armed action missed its window.
                        armed_prefill = None
                        self.order_journal.mark(task.run_id, "prefill_fallback", detail={"stage": "maintenance_sleep"})
                        self._publish_prefill_notice("夜间维护休眠后恢复常规余票查询")
                    if armed_prefill is not None and prefill_adapter is not None:
                        outcome = prefill_adapter.execute_armed(
                            armed_prefill,
                            self.order_journal,
                            task.run_id,
                            config,
                            on_order=self._handle_order,
                            on_stage=lambda stage: self._publish_prefill_progress(task.run_id, stage),
                            seat_preference=str(config.get("seat_prefer", "无偏好")),
                        )
                        if outcome.action == "sold_out_all":
                            self.order_journal.mark(task.run_id, "prefill_fallback", detail={"stage": outcome.action})
                        self._publish_prefill_progress(task.run_id)
                        for sold in outcome.sold_out_candidates:
                            monitor._cool_down_candidate(sold.train_code, sold.seat, "book")
                        if outcome.action == "handled":
                            run_query_loop = False
                            if (
                                outcome.last_result is not None
                                and not task.cancel.is_set()
                                and outcome.last_result.status in ("unknown", "verification", "not_submitted", "sold_out")
                            ):
                                self._handle_human_action(
                                    {
                                        "train_code": outcome.last_intent.train_code if outcome.last_intent else "",
                                        "message": outcome.last_result.reason or "请检查官方订单状态",
                                    }
                                )
                        else:
                            monitor._needs_navigation = True
                            if outcome.action == "fallback_to_query" and outcome.last_intent is None:
                                monitor.prefill_countdown_until = outcome.countdown_until
                            if outcome.action == "sold_out_all" and config.get("auto_alternate"):
                                monitor._prefer_alternate = True
                                monitor._fallback_date = armed_prefill.date
                                self.log("预填席别均确认售罄，立即切回余票页执行自动候补。")
                    if run_query_loop and not task.cancel.is_set():
                        if config.get("auto_submit") or config.get("auto_alternate"):
                            self.order_journal.require_clear()
                        monitor.run()
                    pending = self.order_journal.pending()
                    if pending and not task.cancel.is_set() and (
                            pending["result"]["status"] == "pending_payment"
                            or pending["result"]["status"] == "active" and task.config.get("order_watch_enabled", True)):
                        self._observe_order(task, driver, OrderIntent.from_dict(pending["intent"]), OrderResult(**pending["result"]))
        except TaskCancelled:
            pass
        except Exception as exc:
            if task is self._task and not task.cancel.is_set():
                self.state = self.state.with_error(f"监控失败: {exc}")
                self._transition(task, "error")
        finally:
            try:
                self.order_journal.flush_telemetry()
            except Exception as exc:
                self.log(f"查询遥测写入失败: {exc}", "WARN")
            self._flush_train_schedules()
            self._record_task_finished(task)
            task.done.set()
            if task.thread is None:
                self._finish_task(task)
            self._event_context.run_id = None

    def _authorization_current(self, task, driver, kind):
        enabled = "auto_alternate" if kind == "alternate" else "auto_submit"
        return bool(task.confirmed and task.config.get(enabled) and not task.cancel.is_set()
                    and self._task is task and self.driver is driver and task.checked_account)

    def _execution_allowed(self, task, driver, kind):
        if not self._authorization_current(task, driver, kind):
            return False
        if account_identity(driver, page_check=True, cache=task.account_cache) != task.checked_account:
            task.account_cache.clear()
            task.checked_account = None
            self._handle_human_action({"message": "登录账号已变化或无法核实，请重新核对行程并授权。"})
            return False
        return self._authorization_current(task, driver, kind)

    def _existing_trip_blocks(self, driver, config, task) -> bool:
        """Require two complete official lists and a stable account before automation."""
        from railwatch_policies import ORDER_POLICIES
        task.checked_account = None
        task.account_cache.clear()
        if not (config.get("auto_submit") or config.get("auto_alternate")):
            return False

        def record(result, **detail):
            self.order_journal.mark(task.run_id, "trip_check", detail={"result": result, **detail})

        def block():
            self._handle_human_action({"message": "已购行程或登录账号未能完整核实，已停止自动交易。请在官网核实后重新授权启动。"})
            return True

        if not ORDER_POLICIES["trip_check_enabled"] or self.order_journal.pending():
            record("skipped")
            return block()
        target = task.target_timestamp
        lead = ORDER_POLICIES["trip_check_min_lead_seconds"]
        if target is not None and target - time.time() < lead:
            self.log(f"距起售不足 {lead:g} 秒，无法完成已购行程检查，已停止。", "WARN")
            record("skipped")
            return block()
        try:
            dates = self._valid_dates(task.config, max(time.time(), target or 0))
        except ValueError:
            record("skipped")
            return block()
        page = OrderPage(driver, task.cancel.is_set, lambda seconds: self._task_wait(task, seconds), log=self.log)
        account = account_identity(driver)
        if not account:
            record("unreadable", reason="account_unknown")
            return block()
        page.expected_account = account
        # How long each part took and why a read failed: kept with the result so a
        # failed check can be diagnosed from the task record alone.
        timing = {}
        try:
            orders = read_existing_orders(page, budget=ORDER_POLICIES["trip_check_timeout_seconds"], timing=timing)
        except Exception as exc:
            if is_session_lost(exc):
                raise
            if browser_tab_restore_failed(exc):
                timing["reason"] = "tab_restore_failed"
                record("unreadable", **timing)
                self._handle_human_action({"message": "未能恢复原浏览器标签页，请检查受控浏览器后重新启动任务。"})
                return True
            # Exception text can carry account data; the type is enough to diagnose.
            timing["reason"] = type(exc).__name__
            orders = None
        finally:
            try:
                driver.set_page_load_timeout(30)
            except Exception:
                pass
        if task.cancel.is_set():
            return True
        trains = parse_codes(config.get("train_code", ""), upper=True)
        found = trip_conflicts(orders, config, dates, self.train_schedules.query_routes(trains)) if orders else []
        complete = timing.pop("complete", False) is True
        incomplete = not found and (not complete or orders is None or bool(timing.get("reason")))
        if not found and not incomplete and account_identity(driver) != account:
            timing["reason"] = "account_changed"
            incomplete = True
        if incomplete:
            reason = {"unfinished_unreadable": "未完成订单列表尚未核实", "untraveled_unreadable": "未出行订单列表尚未核实",
                      "pagination_unreadable": "未出行订单存在多页，无法完整核实",
                      "transport_unavailable": "未能建立官方订单响应核验",
                      "account_changed": "登录账号未能复核或已变化", "partial": "订单列表信息不完整或存在弹窗提示",
                      "budget": "超出检查时限", "not_official_page": "当前不是官方订单页，可能需要重新登录",
                      "tab_control_missing": "未找到未出行订单标签", "tab_not_active": "未出行订单标签未能切换",
                      "loading": "订单列表仍在加载"}.get(timing.get("reason"), f"读取中断（{timing.get('reason', '原因未知')}）")
            steps = "，".join(f"{label} {timing[key] / 1000:.1f} 秒" for key, label in (
                ("navigation_ms", "打开订单页"), ("tabs_ms", "等待标签"), ("untraveled_ms", "读取未出行订单")) if key in timing)
            subject = "未能完整读取官方订单" if orders is not None else "未能读取官方未出行订单"
            self.log(f"{subject}（{reason}{'；' + steps if steps else ''}），已停止自动交易。", "WARN")
            record("unreadable", **timing)
            return block()
        if not found:
            self.log("已检查官方未出行与未完成订单，未发现任务乘车人的同行程车票。")
            task.checked_account = account
            record("clear", orders=len(orders), **timing)
            return False
        trips = "；".join(describe_trip(trip) for trip in found)
        record("conflict", trips=found, **timing)
        self._handle_human_action({
            "title": "已有同行程车票",
            "train_code": found[0]["train"],
            "message": f"官方订单中，任务乘车人已持有同行程车票或待支付订单（{trips}）。为避免重复购票已停止任务，"
                       "未取消或修改任何订单；如需改签或另购，请在官方页面处理后重新启动。"})
        return True

    def _prepare_query_page(self, driver, config, task):
        for attempt in range(3):
            if task.cancel.is_set():
                return False
            result = self._fill_query_page_from_config(config) if attempt == 0 and "/otn/leftTicket/" in str(driver.current_url) else self._prewarm_query_page(driver, config)
            self._transition(task)
            if result:
                return True
            result = fill_result(result)
            if result.status == "config_error":
                raise ValueError(result.reason)
            self._task_wait(task, 1)
        raise RuntimeError("连续三次无法准备查询页")

    def _confirm_automation_login(self, task) -> bool:
        login = self._send_keep_alive()
        if login == "unknown" and not task.cancel.is_set():
            self._task_wait(task, 0.5)
            if not task.cancel.is_set():
                login = self._send_keep_alive()
        task.last_login_check = time.monotonic()
        if task.cancel.is_set():
            return False
        if login == "ok":
            return True
        self.state = replace(self.state, login_ready=False)
        self._handle_human_action({"message": "自动提交前未能确认登录有效，请在官方页面完成登录并重新检查。"})
        return False

    def _run_deferred_sale_login_check(self, task) -> bool:
        self._send_keep_alive()
        task.last_login_check = time.monotonic()
        task.sale_login_checked = True
        task.deferred_sale_login_check = False
        if self._keep_alive_last_state != "ok":
            self.state = replace(self.state, login_ready=False)
            if not task.cancel.is_set():
                self._handle_human_action({"message": "起售前未能确认登录有效，请检查官方页面后重新启动。"})
            return False
        self.log("维护时段结束后登录检查通过，开始执行监控。")
        return not task.cancel.is_set()

    def _check_session_for_task(self, task):
        if task.cancel.is_set():
            return False
        if task.deferred_sale_login_check and not task.sale_login_checked:
            if maintenance_resume_timestamp(time.time()):
                return not task.cancel.is_set()
            return self._run_deferred_sale_login_check(task)
        if task.config.get("keep_alive") and time.monotonic() - task.last_login_check >= 60:
            target = task.target_timestamp
            burst_seconds = float(task.config.get("burst_window_seconds", 45))
            if target is not None and target - 10 <= time.time() <= target + burst_seconds:
                return True
            self._send_keep_alive()
            task.last_login_check = time.monotonic()
        return not task.cancel.is_set()

    def _wait_for_target_time(self, config: dict) -> bool:
        target = config.get("_target_timestamp")
        if target is None:
            target = resolve_sale_timestamp(config)
        wait_until = target
        self.log(f"定时启动：{beijing_now(target).isoformat(timespec='seconds')}")
        self.log("按系统时钟到点查询；提前准备参数不提前点击，HTTP时间诊断不参与时刻补偿。")
        if self._task:
            self._transition(self._task, "waiting", next_query_at=wait_until)
        if not self._wait_for_target_timestamp(wait_until, config):
            return False
        now = self.server_time_sync.server_timestamp()
        if now > target + float(config.get("burst_window_seconds", 45)):
            self.log("初始化已超过冲刺窗口，立即继续普通监控。", "WARN")
        # A date which opens at midnight must not be queried during the previous day's prepare window.
        if self._task:
            try:
                self._valid_dates(self._task.config)
            except ValueError:
                if now < target:
                    return self._wait_for_target_timestamp(target, config)
                raise
        return True

    def _send_keep_alive(self) -> str:
        started = time.monotonic()
        failure = ""
        with self._driver_call_lock:
            driver = self.driver
            if not driver:
                return "unknown"
            try:
                with scoped_script_timeout(driver, LOGIN_PROBE_TIMEOUT_SECONDS):
                    result = driver.execute_async_script(LOGIN_CHECK_JS)
            except Exception as exc:
                result, failure = "unknown", type(exc).__name__
        if result not in ("ok", "expired"):
            result = "unknown"
        self._keep_alive_unknown_count = self._keep_alive_unknown_count + 1 if result == "unknown" else 0
        previous, self._keep_alive_last_state = self._keep_alive_last_state, result
        if result == "expired" or self._keep_alive_unknown_count >= 3:
            self.state = replace(self.state, login_ready=False)
            if result != previous or self._keep_alive_unknown_count == 3:
                self._handle_human_action({"title":"需要检查登录", "message":"12306 登录态已失效，请重新登录后手动启动。" if result == "expired" else "连续三次无法确认登录状态，请检查浏览器和网络后手动启动。"})
        elif result == "ok":
            self.state = replace(self.state, login_ready=True)
            with self._driver_call_lock:
                self._check_device_id_consistency()
        else:
            # Duration and exception type only, so slow links can be told apart from errors.
            self.log(f"暂时无法确认登录状态（耗时 {time.monotonic() - started:.1f} 秒"
                     f"{'，' + failure if failure else ''}），将在下次保活时重试。", "WARN")

        return result

    def _wait_for_target_timestamp(self, wait_until: float, config: dict) -> bool:
        wall, mono = time.time(), time.monotonic()
        auto_stop_ts = resolve_optional_beijing_timestamp(config.get("auto_stop_at"), "自动停止时间")
        deadline = mono + max(0, wait_until - wall)
        last_check, last_tick = mono, mono
        while self.is_monitoring:
            task = self._task
            if task.cancel.is_set():
                return False
            current_mono, current_wall = time.monotonic(), time.time()
            if self._auto_stop_monitor_if_due(auto_stop_ts, current_wall):
                return False
            drift = (current_wall - wall) - (current_mono - mono)
            if abs(drift) > 1 or current_mono - last_tick > 5:
                self._handle_human_action({"message": "系统时间发生跳变或电脑刚从休眠恢复，请重新检查起售时间、登录和订单后启动。"})
                return False
            last_tick = current_mono
            remaining = deadline - current_mono
            in_maintenance = bool(config.get("maintenance_sleep") and maintenance_resume_timestamp(current_wall))
            if remaining <= 0:
                if in_maintenance and (config.get("auto_submit") or config.get("auto_alternate")):
                    # A pre-maintenance check cannot stay trusted after sleeping through maintenance.
                    task.sale_login_checked = False
                    task.deferred_sale_login_check = True
                elif task.deferred_sale_login_check and not task.sale_login_checked and not in_maintenance:
                    if not self._run_deferred_sale_login_check(task):
                        return False
                    if self._auto_stop_monitor_if_due(auto_stop_ts, time.time()):
                        return False
                # Diagnostic only: don't put a synchronous SQLite commit between
                # the deadline and the first query. Submission markers stay durable.
                self.order_journal.record_telemetry(task.run_id, "scheduler_wake", detail={"target_at": wait_until, "late_ms": max(0, -remaining * 1000)})
                return True
            self._transition(task)
            # No navigation, HTTP calibration or login probes in the final ten seconds.
            final_login_check = (10 < remaining <= 60 and not task.sale_login_checked
                                 and current_mono >= task.sale_login_retry_at
                                 and (config.get("auto_submit") or config.get("auto_alternate")))
            if final_login_check and in_maintenance:
                task.deferred_sale_login_check = True
            deferred_check_ready = (task.deferred_sale_login_check and not task.sale_login_checked
                                    and current_mono >= task.sale_login_retry_at and not in_maintenance)
            keep_alive_due = remaining > 10 and config.get("keep_alive") and current_mono - last_check >= 60
            if ((final_login_check or keep_alive_due) and not in_maintenance) or deferred_check_ready:
                self._send_keep_alive()
                last_check = time.monotonic()
                task.last_login_check = last_check
                if final_login_check or deferred_check_ready:
                    # One inconclusive probe (slow link, script timeout) is not an expired
                    # login. Probe again only while the retry still ends before the quiet
                    # final ten seconds; an expired login stops at once.
                    policy = QUERY_STRATEGIES["sale_start"]
                    interval = policy["login_recheck_interval_seconds"]
                    if (self._keep_alive_last_state == "unknown" and not task.cancel.is_set()
                            and task.sale_login_rechecks < policy["login_recheck_limit"]
                            and deadline - last_check > 10 + interval + LOGIN_PROBE_TIMEOUT_SECONDS):
                        task.sale_login_rechecks += 1
                        task.sale_login_retry_at = last_check + interval
                        self.log(f"起售前登录状态暂未确认，{interval:g} 秒后重查"
                                 f"（{task.sale_login_rechecks}/{policy['login_recheck_limit']}）。", "WARN")
                        continue
                    task.sale_login_checked = True
                    task.deferred_sale_login_check = False
                    if self._keep_alive_last_state != "ok":
                        self.state = replace(self.state, login_ready=False)
                        if not task.cancel.is_set():
                            self._handle_human_action({"message": "起售前未能确认登录有效，请检查官方页面后重新启动。"})
                        return False
                    self.log("维护时段结束后登录检查通过，开始执行监控。"
                             if deferred_check_ready and not final_login_check
                             else "起售前登录检查通过，最后10秒停止保活检查。")
                # Recalculate the deadline after a blocking browser probe; never
                # spend the old remaining duration after the target has arrived.
                continue
            if auto_stop_ts is not None:
                remaining = min(remaining, auto_stop_ts - current_wall)
            task.cancel.wait(min(0.02 if remaining <= 10 else 0.2, remaining))
        return False

    def _make_param_filler(self, driver) -> Optional[Callable[[str, str, str], bool]]:
        """构造"在查询页上同步填参"的回调；站点编码在此预热缓存，避免开抢瞬间再联网下载。"""
        if not CORE_AVAILABLE or PageAnalyzer is None:
            return None
        analyzer = self._page_analyzer(driver, self.log)
        try:
            analyzer.resolver.load()
        except Exception as exc:
            self.log(f"站点编码预加载失败：{exc}", "WARN")
        return analyzer.fill_query_form

    def _fill_query_page_from_config(self, config: dict) -> FillResult:
        if not all(config.get(key) for key in ("from_station_cn", "to_station_cn", "date")):
            return FillResult("config_error", "出发站、到达站和日期不能为空")
        if not self._param_filler:
            return FillResult("retry", "查询参数适配器不可用")
        try:
            return fill_result(self._param_filler(str(config.get("from_station_cn", "")), str(config.get("to_station_cn", "")), str(config.get("date", ""))))
        except Exception as exc:
            return FillResult("retry", str(exc))

    def _prewarm_query_page(self, driver, config: dict) -> FillResult:
        try:
            driver.get(QUERY_URL)
            result = self._fill_query_page_from_config(config)
            if result:
                self.log("已打开查询页并同步查询参数。")
            else:
                self.log(f"查询页准备失败：{result.reason}", "WARN")
            return result
        except Exception as exc:
            return FillResult("retry", str(exc))

    def _start_monitor_heartbeat(self) -> None:
        task = self._task
        if not task:
            return
        def heartbeat():
            while not task.done.wait(5):
                if task is not self._task:
                    return
                if time.monotonic() - task.last_tick > MONITOR_HEARTBEAT_TIMEOUT_SECONDS:
                    task.cancel.set()
                    self.state = self.state.with_error("监控心跳超时，等待浏览器任务退出。")
                    self._transition(task, "error")
                    return
        self._monitor_heartbeat_thread = threading.Thread(target=heartbeat, name="railwatch-heartbeat", daemon=True)
        self._monitor_heartbeat_thread.start()

    def _stop_monitor_heartbeat(self):
        # The task's done event owns heartbeat lifetime.
        pass

    def _dispose_driver(self, driver) -> Optional[Exception]:
        """尽力关闭浏览器并结束它背后的 ChromeDriver 进程，返回 quit 时的异常。"""
        error = None
        try:
            driver.quit()
        except Exception as exc:
            error = exc
        service = getattr(driver, "service", None)
        if service is not None:
            try:
                service.stop()
            except Exception as exc:
                error = error or exc
        return error

    def _release_driver(self, strict: bool = False) -> None:
        """丢弃缓存句柄，并清理它残留的浏览器与 ChromeDriver 进程。"""
        with self._driver_call_lock:
            driver = self.driver
            self.device_id_protector = None
            if driver is None:
                return
            error = self._dispose_driver(driver)
            if strict and error is not None:
                raise RuntimeError("浏览器清理失败") from error
            self.driver = None
        self.emit_state(replace(self.state, login_ready=False, query_ready=False))

    def _terminate_profile_chrome(self) -> int:
        """停止仍占用本应用浏览器配置目录的残留 Chrome。

        应用被强制退出时 Selenium Chrome 会存活下来；配置目录被它占用后，
        新启动的 Chrome 会在 DevToolsActivePort 生成前直接退出。
        只按命令行里的配置目录匹配，不会波及用户自己的 Chrome 窗口。
        """
        profile_dir = os.path.join(self.data_dir, "chrome_profile_12306")
        try:
            if sys.platform == "win32":
                # Keep the path out of PowerShell source. Match the complete
                # argument, including either quoting form used by Windows.
                script = r'''
$cleanupEscapedPath = [regex]::Escape($env:RAILWATCH_CLEANUP_PROFILE.Replace('\', '/'))
$pattern = '(?:^|\s)(?:"--user-data-dir=' + $cleanupEscapedPath + '"|--user-data-dir="' + $cleanupEscapedPath + '"|--user-data-dir=' + $cleanupEscapedPath + ')(?=\s|$)'
$targets = @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine.Replace('\', '/') -match $pattern } |
    Select-Object -ExpandProperty ProcessId)
$targets | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
$targets.Count
'''
                result = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                                        capture_output=True, text=True, timeout=30,
                                        env={**os.environ, "RAILWATCH_CLEANUP_PROFILE": profile_dir},
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                numbers = [int(part) for part in result.stdout.split() if part.strip().isdigit()]
                return numbers[-1] if numbers else 0
            result = subprocess.run(["pkill", "-f", "(^|[[:space:]])--user-data-dir="
                                    + re.escape(profile_dir) + "([[:space:]]|$)"],
                                    capture_output=True, text=True, timeout=15)
            return 1 if result.returncode == 0 else 0
        except (OSError, subprocess.SubprocessError) as exc:
            self.log(f"清理残留 Chrome 失败（{type(exc).__name__}），如反复出现请手动关闭旧的受控浏览器窗口。", "WARN")
            return 0

    @staticmethod
    def _is_profile_locked_start(exc: Exception) -> bool:
        text = str(exc)
        lowered = text.lower()
        return ("devtoolsactiveport" in lowered
                or ("session not created" in lowered and "crashed" in lowered))

    def _launch_chrome(self, options, *, executable_path=None):
        # Selenium 4.44's local Chrome constructor reads this transport flag
        # before opening the session. Browser proxy capabilities are independent.
        options._ignore_local_proxy = True
        service = None
        if Service is not None:
            path = executable_path
            if path is None and os.path.isfile(self.chromedriver_path):
                path = self.chromedriver_path
            # Keep the validated path pinned through Selenium's last lookup.
            service = _LoopbackChromeService(executable_path=path, use_environment=executable_path is None)
        try:
            return webdriver.Chrome(options=options, service=service) if service else webdriver.Chrome(options=options)
        except Exception:
            # A failed session still leaves its ChromeDriver listening; stop it.
            if service is not None:
                try:
                    service.stop()
                except Exception:
                    pass
            raise

    def _ensure_driver(self, test_only: bool = False):
        if self.driver and not test_only:
            with self._driver_call_lock:
                if self.driver and driver_session_alive(self.driver):
                    return self.driver
                if self.driver:
                    self.log("受控浏览器已关闭，正在重新启动 Chrome。", "WARN")
                    self._release_driver()
        if not SELENIUM_AVAILABLE or webdriver is None:
            raise RuntimeError("Selenium 未安装。")

        prepared = self._ensure_matching_chromedriver()
        selected = self._resolve_startup_driver(prepared) if prepared is not None else None
        launch_options = {"executable_path": selected[0]} if selected else {}

        profile_dir = os.path.join(self.data_dir, "chrome_profile_12306")
        os.makedirs(profile_dir, exist_ok=True)
        options = webdriver.ChromeOptions()
        options.add_argument(f"--user-data-dir={profile_dir}")
        options.add_argument("--profile-directory=Default")
        options.add_argument("--start-maximized")
        options.add_argument("--disable-gpu")
        if sys.platform == "linux":
            options.add_argument("--disable-dev-shm-usage")
        # Same ordinary profile; no UA/screen/WebGL/canvas spoofing.
        options.add_experimental_option("prefs", {
            "credentials_enable_service": False,
            "profile.password_manager_enabled": False,
        })
        try:
            from anti_detect import apply_chrome_launch_hardening
            apply_chrome_launch_hardening(options)
        except Exception as harden_exc:
            self.log(f"启动硬化未应用（继续使用默认 Chrome 选项）: {harden_exc}", "WARN")
        try:
            try:
                driver = self._launch_chrome(options, **launch_options)
            except Exception as exc:
                if not self._is_profile_locked_start(exc):
                    raise
                # One recoverable cause: a previous hard exit left Chrome holding the profile.
                self.log("检测到残留的受控 Chrome 仍占用浏览器配置，已自动清理并重试。", "WARN")
                self._terminate_profile_chrome()
                time.sleep(0.5)
                driver = self._launch_chrome(options, **launch_options)
        except Exception as exc:
            if selected is not None:
                raise self._driver_startup_error(
                    prepared.chrome_major, f"使用本地驱动启动失败：{_driver_failure_detail(exc)}。",
                    (*prepared.rejected, selected),
                ) from exc
            raise

        if selected is not None and selected[0] != self.chromedriver_path:
            self._record_driver_path(selected[0], prepared.chrome_major)
        try:
            from anti_detect import inject_automation_hygiene
            if inject_automation_hygiene(driver):
                self.log("已安装浏览器环境稳定脚本。")
            else:
                self.log("浏览器环境稳定脚本未注入，不影响主流程。", "WARN")
        except Exception as hygiene_exc:
            self.log(f"浏览器环境稳定脚本跳过: {hygiene_exc}", "WARN")
        # Bound a disconnected driver's transport as well as page/script waits.
        driver.command_executor.client_config.timeout = 35
        if not test_only:
            with self._driver_call_lock:
                self.driver = driver
                self.device_id_protector = (
                    RailDeviceIdProtector(driver, self.log, warn_callback=lambda message: self.log(message, "WARN"))
                    if RailDeviceIdProtector else None
                )
        return driver

    def _owns_context(self):
        owner = getattr(self._event_context, "run_id", None)
        return not owner or bool(self._task and owner == self._task.run_id)

    def _auto_stop_monitor_if_due(self, auto_stop_ts: Optional[float], now: float) -> bool:
        if auto_stop_ts is None or now < auto_stop_ts:
            return False
        self.log(MONITOR_AUTO_STOP_MESSAGE)
        self._handle_notify(MONITOR_AUTO_STOP_TITLE, MONITOR_AUTO_STOP_MESSAGE)
        return True

    def _handle_notify(self, title: str, message: str) -> None:
        if not self._owns_context():
            return
        if title == MONITOR_AUTO_STOP_TITLE and message == MONITOR_AUTO_STOP_MESSAGE:
            self.emit("notify", {"title": title, "message": message, "priority": "notice",
                                 "event_id": f"monitor_auto_stop:{self._task.run_id if self._task else 'idle'}"})
            return
        self.log(f"{title}: {message}", "SUCCESS")
        self._notify_async(title, message, event_type="verification")

    def _handle_progress(self, payload: dict) -> None:
        if not self._owns_context():
            return
        self._monitor_last_tick = time.time()
        rows = payload.get("rows")
        self.query_results = rows or []
        tick = {**payload, "loop": int(payload.get("loop", 0)), "date": str(payload.get("date", ""))}
        snapshot = payload.get("snapshot")
        # TicketMonitor shares one list. JSON would serialize it twice. Keep rows for legacy ticks.
        if isinstance(snapshot, dict) and isinstance(rows, list) and snapshot.get("rows") is rows:
            del tick["rows"]
        else:
            tick["rows"] = self.query_results
        self.emit("monitorTick", tick)

    def _handle_hit(self, payload: dict) -> None:
        if not self._owns_context():
            return
        source = "alternate" if payload.get("source") == "alternate" else "regular"
        hit = TicketHit(
            train_code=str(payload.get("train_code", "目标")),
            seat_type=str(payload.get("seat_type", "目标席别")),
            status=str(payload.get("status", "available")),
            source=source,
            detail=str(payload.get("message", "")),
        )
        run_id = self._task.run_id if self._task else "idle"
        event_id = f"hit:{run_id}:{hit.source}:{hit.train_code}:{hit.seat_type}:{hit.status}"
        title = str(payload.get("title", "发现目标车次/席别可用"))
        message = str(payload.get("message", ""))
        self.emit(
            "notify",
            {
                "title": title,
                "message": message,
                "hit": ticket_hit_to_payload(hit),
                "priority": "urgent",
                "event_id": event_id,
            },
        )
        self._notify_async(title, message, event_type="hit", event_key=event_id)
        self.emit_state(self.state.with_hit(hit, title))
        if self._task:
            self._transition(self._task, "hit", message=title)

    def _handle_human_action(self, payload: dict, *, stop_task: bool = True) -> None:
        if not self._owns_context():
            return
        title = str(payload.get("title", "需要人工操作"))
        message = str(payload.get("message", ""))
        status = f"{title}：{message}" if message else title
        action = {"title": title, "message": message, "train_code": str(payload.get("train_code", "")),
                  "priority": "urgent", "event_id": f"verification:{self._task.run_id if self._task else 'idle'}:{title}:{message}"}
        self.state = replace(self.state, human_action=action)
        if self._task and stop_task:
            self._task.cancel.set()
            self._transition(self._task, "human_action", message=status)
        self.log(f"{title}: {message}", "WARN")
        push_message = f"{message}\n{VERIFICATION_PUSH_HINT}" if message else VERIFICATION_PUSH_HINT
        self.emit(
            "humanAction",
            {
                "title": title,
                "message": message,
                "train_code": str(payload.get("train_code", "")),
                "priority": "urgent",
                "event_id": f"verification:{self._task.run_id if self._task else 'idle'}:{title}:{message}",
            },
        )
        # The push reaches a phone; verification can only be finished on the computer.
        self._notify_async(title, push_message)
        # 非错误的警示状态，让界面在停止后仍显示「需要人工核验」，而不是普通的「监控已停止」
        self.emit_state(replace(self.state.with_human_action(status), monitoring=self.is_monitoring) if stop_task else self.state)

    def _automation_confirmation(self, config: dict) -> Optional[dict]:
        enabled = []
        if config.get("auto_submit"):
            enabled.append("自动提交")
        if config.get("auto_alternate"):
            enabled.append("自动候补")
        if not enabled:
            return None
        return {
            "requires_confirmation": True,
            "title": "确认自动化",
            "message": f"你已启用 {', '.join(enabled)}。RailWatch 仍依赖 12306 官方页面和你的登录会话。",
        }

    def _require_config_manager(self):
        if self.config_manager is None:
            raise RuntimeError(f"配置管理器不可用: {CORE_IMPORT_ERROR}")
        return self.config_manager

    def _make_query_config(self, config: dict):
        if QueryConfig is None:
            raise RuntimeError(f"核心配置不可用: {CORE_IMPORT_ERROR}")
        return QueryConfig(
            from_station_cn=config["from_station_cn"],
            to_station_cn=config["to_station_cn"],
            date=config["date"],
            train_code=config["train_code"],
            seat_keyword=config["seat_keyword"],
            interval=config["interval"],
            query_timeout=config["query_timeout"],
            query_priority=config["query_priority"],
            request_mode=config["request_mode"],
            auto_submit=config["auto_submit"],
            seat_prefer=config["seat_prefer"],
            passenger_count=config["passenger_count"],
            prepare_time=config["prepare_time"],
            keep_alive=config["keep_alive"],
            passengers=config["passengers"],
            passenger_selections=config.get("passenger_selections", []),
            auto_alternate=config["auto_alternate"],
            alternate_deadline=config["alternate_deadline"],
            alternate_accept_new_trains=config.get("alternate_accept_new_trains", False),
            alternate_new_train_windows=config.get("alternate_new_train_windows", []),
            alternate_mode=config["alternate_mode"],
            alternate_max_combinations=config["alternate_max_combinations"],
            order_watch_enabled=config["order_watch_enabled"],
            order_watch_interval_seconds=config["order_watch_interval_seconds"],
            date_range=config["date_range"],
            custom_dates=config["custom_dates"],
            date_strategy=config["date_strategy"],
            date_scan_budget_seconds=config["date_scan_budget_seconds"],
            smart_rate=config["smart_rate"],
            maintenance_sleep=bool(config.get("maintenance_sleep", False)),
            timer_enabled=config["timer_enabled"],
            prefill_enabled=config.get("prefill_enabled", True),
            target_time=config["target_time"],
            sale_at=config.get("sale_at", ""),
            auto_stop_at=config["auto_stop_at"],
            sale_time_source=config.get("sale_time_source", "manual"),
            sale_time_checked_at=config.get("sale_time_checked_at", ""),
            burst_window_seconds=config.get("burst_window_seconds", 45),
            prewarm_lead_seconds=config.get("prewarm_lead_seconds", 120),
        )


def dumps_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
