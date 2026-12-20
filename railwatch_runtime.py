"""JSON Lines Python runtime entry for the Electron app."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Optional

from railwatch_bridge import RailWatchBridge, dumps_json
from railwatch_preferences import validate_maintenance_sleep
from railwatch_task import TaskCancelled


# These commands signal cancellation without browser/network work. Keep them
# off the ordinary queue so slow lookups cannot postpone stopping a task.
CONTROL_COMMANDS = frozenset({"stopMonitor", "cancelRehearsal", "systemResumed", "cancelShutdown"})
START_COMMANDS = {"startMonitor": "stopMonitor", "continueOrder": "stopMonitor", "rehearse": "cancelRehearsal"}
# Cold searches save station caches. A detailed review flushes buffered telemetry.
WRITE_COMMANDS = frozenset({
    "saveConfig", "saveTripDraft", "savePreferences", "saveTrainFavorites", "saveTripPreset",
    "deleteTripPreset", "importTripBundle", "addSaleReminder", "removeSaleReminder",
    "searchStations", "refreshStations", "downloadChromeDriver", "runReview",
    "clearRehearsalHistory", "dismissOrder", "manualResolveOrder", "clearLog", "exportLog",
})
MAINTENANCE_COMMANDS = frozenset({
    "clearLocalData", "prepareShutdown", "closeBrowser", "analyzeQuery", "openLogin", "checkLogin",
    "readPassengers", "readAlternateOptions", "checkEnvironment", "focusBrowser", "testNotification",
})
READ_COMMANDS = frozenset({
    "getRuntimeInfo", "loadConfig", "loadTripState", "stationSaleTimes", "loadTripChoices",
    "loadTripPresets", "exportTripBundle", "saleReminders", "runReviews", "queryPulse",
    "rehearsalHistory", "orderHistory", "orderDetail", "taskActivity", "loadPreferences",
    "notificationStatus", "syncServerTime",
})
DRAIN_COMMANDS = WRITE_COMMANDS | (MAINTENANCE_COMMANDS - {"prepareShutdown", "clearLocalData"})
# A cold station cache can require a slow download. Queue these lookups apart
# from ordinary commands so waiting searches cannot block settings or history.
STATION_COMMANDS = frozenset({"searchStations", "refreshStations"})
# Backups merge the same presets, favorites and recent routes that these commands
# read or write. Process them in input order so an earlier write cannot undo an import.
TRIP_BUNDLE_COMMANDS = frozenset({
    "loadTripPresets", "saveTripPreset", "deleteTripPreset", "loadTripChoices",
    "saveTrainFavorites", "saveConfig", "exportTripBundle", "importTripBundle",
})


@dataclass
class _Preparation:
    request_id: str
    through: int
    deadline: float
    failed: bool = False
    cancelled: bool = False
    ready: bool = False


def configure_stdio() -> None:
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8")


class RailWatchRuntime:
    def __init__(
        self,
        bridge: Optional[RailWatchBridge] = None,
        writer: Optional[Callable[[dict], None]] = None,
        max_workers: int = 4,
    ):
        self._write_lock = threading.Lock()
        self._output_closed = False
        self._guard = threading.Condition()
        self._sequence = 0
        self._pending: dict[int, str] = {}
        self._stopped = {"stopMonitor": 0, "cancelRehearsal": 0}
        self._preparation: Optional[_Preparation] = None
        self._last_resumed = None
        self.writer = writer or self._stdout_writer
        self.bridge = bridge or RailWatchBridge(event_callback=self.emit_event)
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="railwatch-cmd")
        self._trip_bundle_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="railwatch-trip-bundle")
        self._station_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="railwatch-stations")
        self._control_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="railwatch-control")
        self._shutdown_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="railwatch-shutdown")

    def emit_event(self, event: dict) -> None:
        self._write({"type": "event", **event})

    def _write(self, payload: dict) -> None:
        self.writer(payload)

    def _protocol_error(self, request_id=None) -> Future:
        error = {"message": "无效请求：需要 UTF-8 JSON 对象及有效的 id、command、payload", "class": "ProtocolError"}
        if isinstance(request_id, str) and 0 < len(request_id) <= 128:
            self._write({"type": "response", "id": request_id, "ok": False, "error": error})
        else:
            self.emit_event({"event": "protocolError", "payload": error})
        future = Future()
        future.set_result(None)
        return future

    def handle_line(self, line: str | bytes) -> "Future":
        try:
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="strict")
            request = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
            return self._protocol_error()
        if not isinstance(request, dict):
            return self._protocol_error()
        request_id = request.get("id")
        command = request.get("command")
        payload = request.get("payload", {})
        if (not isinstance(request_id, str) or not 0 < len(request_id) <= 128
                or not isinstance(command, str) or not 0 < len(command) <= 80
                or not isinstance(payload, dict)):
            return self._protocol_error(request_id)
        executor = (self._trip_bundle_executor if command in TRIP_BUNDLE_COMMANDS else
                    self._control_executor if command in CONTROL_COMMANDS else
                    self._shutdown_executor if command in ("prepareShutdown", "taskActivity") else
                    self._station_executor if command in STATION_COMMANDS else self._executor)
        sequence = None
        # A user test waiting in the command queue must not inherit a replacement destination.
        if command == "testNotification":
            payload = {"request_id": request_id, "generation": self.bridge.notification_service.generation}
        try:
            with self._guard:
                sequence = self._accept(request_id, command, payload)
                future = executor.submit(self._run_command, sequence, request_id, command, payload)
        except Exception as exc:
            self._fail(sequence, request_id, exc)
            future = Future()
            future.set_result(None)
            return future

        def cancelled(done):
            if done.cancelled():
                self._fail(sequence, request_id, CancelledError("排队请求已取消。"))

        future.add_done_callback(cancelled)
        return future

    def _accept(self, request_id, command, payload):
        # All queues share this boundary. Never acquire a Bridge lock under _guard.
        self._sequence += 1
        seq = self._sequence
        if "clearLocalData" in self._pending.values():
            raise RuntimeError("正在清除本地数据，请等待清理完成。")
        if command == "clearLocalData" and self._pending:
            raise RuntimeError("其他操作尚未结束，尚未清除数据，请稍后重试。")
        if self._preparation and command not in CONTROL_COMMANDS and command != "taskActivity":
            raise RuntimeError("正在准备退出或安装更新。")
        if command in self._stopped:
            self._stopped[command] = seq
        if command == "cancelShutdown":
            reference = payload.get("prepareRequestId")
            if reference == request_id:
                raise ValueError("取消请求须使用独立的消息 ID。")
            if self._preparation and reference == self._preparation.request_id:
                self._preparation.cancelled = True
                self._guard.notify_all()
        if command == "prepareShutdown":
            purpose = payload.get("purpose")
            limit = 10000 if purpose == "install" else 45000
            budget = payload.get("timeoutMs", limit)
            if purpose not in ("install", "quit") or type(budget) is not int or budget <= 0:
                raise ValueError("无效的退出准备请求。")
            self._preparation = _Preparation(request_id, seq, time.monotonic() + min(budget, limit) / 1000)
            self._last_resumed = None
            if purpose == "quit":
                for scope in self._stopped:
                    self._stopped[scope] = seq
        self._pending[seq] = command
        return seq

    def _finish(self, seq, success):
        with self._guard:
            command = self._pending.pop(seq)
            prep = self._preparation
            if prep and not success and seq < prep.through and command in DRAIN_COMMANDS:
                prep.failed = True
            if prep and seq == prep.through and not prep.ready:
                self._resume(prep)
            self._guard.notify_all()

    def _fail(self, seq, request_id, exc):
        try:
            self._write({"type": "response", "id": request_id, "ok": False,
                         "error": {"message": str(exc), "class": exc.__class__.__name__}})
        finally:
            if seq is not None:
                self._finish(seq, False)

    def _run_command(self, seq, request_id, command, payload):
        try:
            if command in START_COMMANDS:
                with self._guard:
                    self._check_start(command, seq)
            result = self._dispatch(command, payload, seq)
        except (Exception, TaskCancelled) as exc:
            self._fail(seq, request_id, exc)
            return
        try:
            self._write({"type": "response", "id": request_id, "ok": True, "result": result})
        finally:
            self._finish(seq, True)

    def _check_start(self, command, seq):
        if seq <= self._stopped[START_COMMANDS[command]]:
            raise CancelledError("启动请求已被停止。")

    @contextmanager
    def _publish(self, command, seq):
        # Entered inside _task_lock at the exact point ownership changes.
        with self._guard:
            self._check_start(command, seq)
            yield seq

    def _prepare_shutdown(self, purpose, update_mode=None):
        # A test may itself be queued behind a write. Invalidate it before draining,
        # outside the protocol guard. A successful prepare keeps the Bridge pause.
        service = getattr(self.bridge, "notification_service", None)
        if service is not None:
            service.pause("drain")
        try:
            return self._drain_and_prepare(purpose, update_mode)
        finally:
            if service is not None:
                service.resume("drain")

    def _drain_and_prepare(self, purpose, update_mode):
        with self._guard:
            prep = self._preparation
            if prep is None or prep.cancelled:
                return {"ready": False, "reason": "没有有效的退出准备请求。"}
            starting = any(cmd in START_COMMANDS for cmd in self._pending.values())
        if purpose == "install":
            activity = self.bridge.task_activity()
            if starting or activity["state"] != "idle" or activity["unresolved_order"]:
                return {"ready": False, "reason": "有活动任务或未完成订单，更新已推迟。", "activity": activity}

        with self._guard:
            while any(seq < prep.through and cmd in DRAIN_COMMANDS for seq, cmd in self._pending.items()):
                remaining = prep.deadline - time.monotonic()
                if prep.cancelled or remaining <= 0:
                    return {"ready": False, "reason": "等待保存已取消或超时。"}
                self._guard.wait(remaining)
            if prep.failed or prep.cancelled or time.monotonic() >= prep.deadline:
                return {"ready": False, "reason": "保存失败、准备已取消或超时。"}
        kwargs = {"deadline": prep.deadline}
        if purpose == "install" and (sys.platform, update_mode) in (
                ("win32", "nsis-updated"), ("darwin", "squirrel-mac")):
            kwargs["preserve_data"] = True
        result = self.bridge.prepare_shutdown(purpose, **kwargs)
        if result["ready"]:
            with self._guard:
                if not prep.cancelled and time.monotonic() < prep.deadline:
                    prep.ready = True
                    return {**result, "prepareRequestId": prep.request_id}
            self.bridge.cancel_shutdown()
            return {"ready": False, "reason": "退出准备已取消或超时。"}
        return result

    def _resume(self, prep):
        self._preparation = None
        self._last_resumed = prep.request_id
        self._guard.notify_all()

    def _cancel_shutdown(self, reference):
        with self._guard:
            prep = self._preparation
            if not reference or not prep or prep.request_id != reference:
                resumed = bool(reference and prep is None and reference == self._last_resumed)
                return {"resumed": resumed, "prepareRequestId": reference}
            if not prep.ready:
                self._guard.wait_for(lambda: self._preparation is not prep, timeout=4)
                return {"resumed": self._last_resumed == reference, "prepareRequestId": reference}
        self.bridge.cancel_shutdown()
        with self._guard:
            self._resume(prep)
        return {"resumed": True, "prepareRequestId": reference}

    def _dispatch_get_runtime_info(self, payload: dict):
        kwargs = {}
        if "probe" in payload:
            kwargs["probe"] = bool(payload["probe"])
        if "force" in payload:
            kwargs["force"] = bool(payload["force"])
        return self.bridge.get_runtime_info(**kwargs) if kwargs else self.bridge.get_runtime_info()

    def _dispatch(self, command: str, payload: dict, seq=None):
        if command in ("continueOrder", "dismissOrder", "manualResolveOrder"):
            allowed = {"intent_id", "order_revision"}
            if command in ("dismissOrder", "manualResolveOrder"):
                allowed.add("confirmed")
            if set(payload) - allowed or any(not isinstance(payload.get(key), str) or not payload[key].strip()
                                             for key in ("intent_id", "order_revision")):
                raise ValueError("仅允许指定待核对意图和版本，请刷新。")
        admission = self._publish(command, seq) if seq is not None and command in START_COMMANDS else None
        handlers = {
            "getRuntimeInfo": lambda: self._dispatch_get_runtime_info(payload),
            "loadConfig": lambda: self.bridge.load_config(),
            "saveConfig": lambda: self.bridge.save_config(payload.get("config") or payload),
            "loadTripState": lambda: self.bridge.load_trip_state(),
            "saveTripDraft": lambda: self.bridge.save_trip_draft(payload.get("config"), payload.get("revision")),
            "searchStations": lambda: self.bridge.search_stations(payload.get("query"), payload.get("limit", 12)),
            "refreshStations": lambda: self.bridge.refresh_stations(),
            "stationSaleTimes": lambda: self.bridge.station_sale_times(payload.get("station"), payload.get("force", False)),
            "loadTripChoices": lambda: self.bridge.load_trip_choices(),
            "saveTrainFavorites": lambda: self.bridge.save_train_favorites(payload.get("from_station"), payload.get("to_station"), payload.get("trains")),
            "loadTripPresets": lambda: self.bridge.load_trip_presets(),
            "saveTripPreset": lambda: self.bridge.save_trip_preset(payload.get("name"), payload.get("config"), payload.get("preset_id")),
            "deleteTripPreset": lambda: self.bridge.delete_trip_preset(payload.get("preset_id")),
            "exportTripBundle": lambda: self.bridge.export_trip_bundle(),
            "importTripBundle": lambda: self.bridge.import_trip_bundle(payload.get("bundle")),
            "saleReminders": lambda: self.bridge.list_sale_reminders(),
            "addSaleReminder": lambda: self.bridge.add_sale_reminder(payload.get("from_station"), payload.get("to_station"), payload.get("date")),
            "removeSaleReminder": lambda: self.bridge.remove_sale_reminder(payload.get("id")),
            "readPassengers": lambda: self.bridge.read_passengers(),
            "readAlternateOptions": lambda: self.bridge.read_alternate_options(
                payload.get("refresh", False), payload.get("from_station"), payload.get("to_station")),
            "checkEnvironment": lambda: self.bridge.check_environment(),
            "downloadChromeDriver": lambda: self.bridge.download_chromedriver(),
            "openLogin": lambda: self.bridge.open_login(),
            "checkLogin": lambda: self.bridge.check_login(),
            "runReviews": lambda: self.bridge.run_reviews(payload.get("limit", 20), payload.get("cursor")),
            "runReview": lambda: self.bridge.run_review(payload.get("run_id")),
            "queryPulse": lambda: self.bridge.query_pulse(payload.get("limit", 60)),
            "rehearse": lambda: self.bridge.rehearse(payload.get("config") or payload, payload.get("options"), admission=admission),
            "cancelRehearsal": lambda: self.bridge.cancel_rehearsal(through=seq),
            "rehearsalHistory": lambda: self.bridge.rehearsal_history(payload.get("limit", 20)),
            "clearRehearsalHistory": lambda: self.bridge.clear_rehearsal_history(),
            "analyzeQuery": lambda: self.bridge.analyze_query(payload.get("config") or payload, request_id=payload.get("request_id")),
            "startMonitor": lambda: self.bridge.start_monitor(
                payload.get("config") or payload,
                confirmed=payload.get("confirmed") is True,
                expected_dates=payload.get("expected_dates"),
                admission=admission,
            ),
            "continueOrder": lambda: self.bridge.continue_order(payload["intent_id"], order_revision=payload["order_revision"], admission=admission),
            "focusBrowser": lambda: self.bridge.focus_browser(),
            "orderHistory": lambda: self.bridge.order_history(payload.get("limit", 20), payload.get("cursor"), payload.get("status")),
            "orderDetail": lambda: self.bridge.order_detail(payload.get("intent_id")),
            "dismissOrder": lambda: self.bridge.dismiss_order(payload["intent_id"], order_revision=payload["order_revision"], confirmed=payload.get("confirmed") is True),
            "manualResolveOrder": lambda: self.bridge.manual_resolve_order(payload["intent_id"], order_revision=payload["order_revision"], confirmed=payload.get("confirmed") is True),
            "systemResumed": lambda: self.bridge.system_resumed(),
            "stopMonitor": lambda: self.bridge.stop_monitor(through=seq),
            "taskActivity": lambda: self.bridge.task_activity(),
            "prepareShutdown": lambda: self._prepare_shutdown(payload.get("purpose"), payload.get("updateMode")),
            "cancelShutdown": lambda: self._cancel_shutdown(payload.get("prepareRequestId")),
            "closeBrowser": lambda: self.bridge.close_browser(confirmed=bool(payload.get("confirmed", False))),
            "clearLocalData": lambda: self.bridge.clear_local_data(confirmed=bool(payload.get("confirmed", False))),
            "exportLog": lambda: self.bridge.export_log(payload.get("path"), entries=payload.get("entries")),
            "clearLog": lambda: self.bridge.clear_log(),
            "loadPreferences": lambda: self.bridge.load_preferences(),
            "savePreferences": lambda: self.bridge.save_preferences(
                payload.get("theme"),
                payload.get("notification_settings"),
                **{key: payload[key] for key in ("close_to_tray", "auto_rehearsal", "idle_keep_alive",
                                                  "sale_reminder_lead_minutes") if key in payload},
                **({"maintenance_sleep": validate_maintenance_sleep(payload["maintenance_sleep"])}
                   if "maintenance_sleep" in payload else {}),
            ),
            "notificationStatus": lambda: self.bridge.notification_status(),
            "testNotification": lambda: self.bridge.test_notification(**payload),
            "syncServerTime": lambda: self.bridge.sync_server_time(),
        }
        if command not in handlers:
            raise ValueError(f"未知命令: {command}")
        return handlers[command]()

    def shutdown(self) -> None:
        service = getattr(self.bridge, "notification_service", None)
        if service is not None:
            service.close()
        with self._guard:
            for scope in self._stopped:
                self._stopped[scope] = self._sequence
        self._control_executor.shutdown(wait=True)
        self._shutdown_executor.shutdown(wait=True)
        self._station_executor.shutdown(wait=True)
        self._trip_bundle_executor.shutdown(wait=True)
        self._executor.shutdown(wait=True)

    def close_output(self, timeout: float = 2.0) -> None:
        """Stop writing to stdout before the interpreter shuts down.

        Background threads keep emitting events after the command loop ends. One
        caught inside a stdout write when finalization starts never releases the
        stream's lock, and Python aborts with "could not acquire lock for <stdout>
        at interpreter shutdown". Taking the write lock waits for such a write to
        finish; later events are dropped. A writer stuck on a pipe that nobody
        reads is not waited for beyond `timeout`.
        """
        if self._write_lock.acquire(timeout=timeout):
            self._output_closed = True
            self._write_lock.release()

    def _stdout_writer(self, payload: dict) -> None:
        with self._write_lock:
            if self._output_closed:
                return
            sys.stdout.write(dumps_json(payload) + "\n")
            sys.stdout.flush()


def main() -> int:
    configure_stdio()
    runtime = RailWatchRuntime()
    runtime.bridge.start_idle_watch()
    try:
        for line in getattr(sys.stdin, "buffer", sys.stdin):
            line = line.strip()
            if not line:
                continue
            runtime.handle_line(line)
    finally:
        runtime.bridge.stop_idle_watch()
        runtime.shutdown()
        # Every accepted command has answered by now; see close_output for the rest.
        runtime.close_output()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
