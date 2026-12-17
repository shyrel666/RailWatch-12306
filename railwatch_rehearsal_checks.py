"""Read-only rehearsal checks; classifications are independently testable."""
from __future__ import annotations

import datetime as dt
import math
import time
from dataclasses import replace
from urllib.parse import urlparse
from railwatch_config_contract import (NOTIFICATION_REQUIRED_FIELDS, automation_config_issue, parse_codes,
                                       parse_passenger_names)
from railwatch_dates import beijing_now, PRESALE_WINDOW_DAYS
from railwatch_rehearsal import background, await_diagnostic
from railwatch_sale_times import official_sale_at
from railwatch_task import TaskCancelled

PASSENGERS_URL = "https://kyfw.12306.cn/otn/view/passengers.html"


def result(status, summary, *, details=None, fix=None):
    return {"status": status, "summary": summary, "details": details or [], **({"fix": fix} if fix else {})}


def fix(page="行程设置", section="trip-basics", label="修改行程", **extra):
    return {"page": page, "section": section, "label": label, **extra}


def check_config(config):
    issue = automation_config_issue(config)
    return result("fail" if issue else "pass", issue or ("自动化配置完整" if config.get("auto_submit") or config.get("auto_alternate")
                  else "仅监控余票"), fix=fix())


def check_sale_time(config, official, now, checked_at=None):
    if official is None:
        return result("unknown", "官方起售时刻无法唯一确定，请人工核对", fix=fix(section="trip-timer", label="核对定时"))
    if config.get("timer_enabled"):
        from railwatch_time import resolve_sale_timestamp
        try:
            target = resolve_sale_timestamp(config)
        except ValueError:
            target = None
        if official.timestamp() <= now:
            # Released already: only a future timer delays the first query.
            if target is not None and target <= now:
                return result("pass", "目标日期已开售，启动后会立即查询")
            return result("warn", "目标日期已开售，定时会推迟首次查询，建议改为立即开始",
                          fix=fix(section="trip-timer", label="改为立即开始"))
        matches = target == official.timestamp()
        return result("pass" if matches else "fail", "起售时刻与官方一致" if matches else f"官方起售时刻为 {official:%Y-%m-%d %H:%M:%S}",
                      fix=fix(section="trip-timer", label="改为官方时刻", sale_at=official.isoformat(),
                              **({"checked_at": checked_at} if checked_at is not None else {})))
    return result("warn" if official.timestamp() > now else "pass",
                  "目标日期尚未起售，建议启用定时" if official.timestamp() > now else "目标日期已到起售时刻",
                  fix=fix(section="trip-timer", label="设置定时"))


def book_ticket_type(person):
    """The book shows no type for the account holder: that row defaults to adult.

    Only the row the page marks as the holder qualifies, and only while it carries no
    type data. A contact whose type could not be read stays unknown, so a page change
    never turns every contact adult. The order page still reads every ticket type back
    before submitting, so a non-adult passenger never gets submitted.
    """
    kind = person.get("ticket_type")
    return ("adult" if kind == "unknown" and person.get("account_holder") is True
            and person.get("type_source") == "unavailable" else kind)


def check_passengers(config, book):
    repair = fix(label="修改乘车人")
    if not book.get("complete"):
        return result("unknown", "名单未完整读取，无法确认唯一性；下单页仍按原规则核对", fix=repair)
    details, statuses = [], []
    selections = {p["name"]: p for p in config.get("passenger_selections", [])}
    for name in parse_passenger_names(config.get("passengers", "")):
        label = (name[:1] if len(name) > 1 else "") + "*"
        matches = [p for p in book.get("items", []) if p["name"] == name]
        status, message = "pass", "唯一匹配，成人，身份核验通过"
        if not matches:
            status, message = "fail", "常用乘车人中没有该完整姓名"
        elif len(matches) != 1:
            status, message = "fail", "存在同名记录，自动勾选会被拒绝，请在官方页面处理"
        else:
            person = matches[0]
            kind, verification = book_ticket_type(person), person.get("verification")
            if kind != person.get("ticket_type"):
                # An assumed type is not adult evidence: only the order page's readback confirms it.
                status, message = "warn", "唯一匹配，默认成人（官方列表未显示票种），下单页回读确认"
            if kind in ("student", "child") or person.get("unsupported_ticket_type"):
                status, message = "fail", "自动交易仅支持成人票"
            elif verification == "failed":
                status, message = "fail", "身份核验未通过，请在官方页面处理"
            elif kind != "adult":
                status = "fail" if config.get("auto_alternate") else "warn"
                message = "列表未明确成人票种；普通订单将在下单页回读，候补无法预先确认"
            elif verification != "passed":
                status, message = "warn", "身份状态需按证件情况人工核对，未认定为官方拒绝购票"
            saved = selections.get(name, {}).get("identity_hint")
            actual = person.get("identity_hint")
            if saved and actual and saved != actual:
                if status == "pass":
                    status = "warn"
                message += "；证件摘要与导入记录不一致"
        details.append(f"{label}：{message}")
        statuses.append(status)
    status = "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass"
    return result(status, "乘车人核对完成" if status == "pass" else "乘车人存在待处理问题", details=details, fix=repair)


def read_passenger_book(driver, cancel):
    from railwatch_order_page import READ_PASSENGER_BOOK_JS
    if urlparse(driver.current_url).path != "/otn/view/passengers.html":
        driver.get(PASSENGERS_URL)
    items = []
    total_pages = None
    for expected in range(1, 11):
        deadline = time.monotonic() + 5
        while True:
            if cancel.is_set():
                raise TaskCancelled()
            current = urlparse(driver.current_url)
            if "login" in current.path.lower():
                return {"complete": False, "items": items, "reason": "login_required"}
            if current.scheme != "https" or current.netloc != "kyfw.12306.cn" or current.path != "/otn/view/passengers.html":
                return {"complete": False, "items": items, "reason": "unexpected_page"}
            book = driver.execute_script(READ_PASSENGER_BOOK_JS)
            if isinstance(book, dict) and book.get("recognized") and book.get("page") == expected:
                break
            if time.monotonic() >= deadline:
                return {"complete": False, "items": items}
            cancel.wait(.05)
        if not book.get("pagination_valid") or total_pages is not None and total_pages != book.get("total_pages"):
            return {"complete": False, "items": items}
        total_pages = book.get("total_pages")
        items.extend(book["items"])
        if book.get("complete"):
            return {"complete": True, "items": items}
        if len(items) >= 100 or expected == 10 or not book.get("has_next"):
            break
        # Sole click in this module: the official passenger list's next-page control.
        controls = driver.find_elements("css selector", ".pagination a.next")
        controls = [e for e in controls if e.is_displayed() and e.is_enabled()]
        if len(controls) != 1:
            break
        controls[0].click()
    return {"complete": False, "items": items}


def check_train_seat(config, rows, query):
    repair = fix(label="修改车次与席别")
    if query.get("status") in ("rate_limited", "server_backoff"):
        delay = query.get("retry_after_seconds")
        return result("warn", f"查询被限流，未重试；建议等待 {delay if delay is not None else '官方建议的'} 秒", fix=repair)
    if query.get("status") not in ("ok", "empty"):
        return result("unknown", "查询未完成，无法确认车次与席别", fix=repair)
    trains = parse_codes(config.get("train_code", ""), upper=True)
    seats = parse_codes(config.get("seat_keyword", ""))
    if not trains or not seats:
        return result("pass", "已完成一次查询，未限定交易车次或席别")
    details, usable, uncertain = [], 0, False
    for train in trains:
        matches = [r for r in rows if r.get("train") == train]
        if len(matches) != 1:
            details.append(f"{train}：本次运行图未找到唯一车次")
            continue
        for seat in seats:
            cell = matches[0].get("seats", {}).get(seat)
            value = cell.get("raw") if isinstance(cell, dict) else cell
            if value in ("--", "不适用"):
                details.append(f"{train} · {seat}：不开行此席别")
            elif value in (None, "", "*"):
                uncertain = True
                details.append(f"{train} · {seat}：页面无法确认")
            else:
                usable += 1
    status = "warn" if uncertain else "fail" if not usable else "warn" if details else "pass"
    return result(status, "车次与席别核对完成（不预测余票）", details=details, fix=repair)


def probe_date(target, today, last_released):
    """Latest released date no later than the target; last_released covers today's sale time."""
    last = today + dt.timedelta(days=PRESALE_WINDOW_DAYS - (1 if last_released else 2))
    return max(today, min(target, last))


def check_clock(offset, uncertainty, error="", *, timezone_offset_minutes=None, prefill_intended=False):
    tz_mismatch = prefill_intended and timezone_offset_minutes is not None and timezone_offset_minutes != 480
    tz_note = ("当前系统/浏览器时区非北京时间（UTC+8），官方购票信息预填倒计时会失准；"
               "运行时将自动回退常规余票查询，建议切换系统时区为 UTC+8。")
    if (error or any(type(value) not in (int, float) or not math.isfinite(value)
                     for value in (offset, uncertainty)) or uncertainty < 0):
        if tz_mismatch:
            return result("warn", "HTTP 时间辅助检查不可用，且浏览器时区非 UTC+8", details=[tz_note])
        return result("unknown", "HTTP 时间辅助检查不可用；定时仍使用系统时钟")
    details = [f"HTTP 辅助估计偏差 {offset:+.2f}s，不确定度至少 ±{uncertainty:.2f}s。",
               "此测量不是精密授时，不用于提前查询或自动调整电脑时间；请在启动定时任务前完成系统对时。"]
    if tz_mismatch:
        details.append(tz_note)
    if uncertainty > 1:
        return result("warn" if tz_mismatch else "unknown",
                      "时间测量误差过大，且浏览器时区非 UTC+8" if tz_mismatch else "时间测量误差过大，无法判断电脑时钟是否准确；定时仍使用系统时钟",
                      details=details)
    lower, upper = max(0, abs(offset) - uncertainty), abs(offset) + uncertainty
    if upper <= 1:
        if tz_mismatch:
            return result("warn", "时钟偏差正常，但时区非北京时间（UTC+8），预填将回退常规查询", details=details)
        return result("pass", "辅助检查未发现明显时钟偏差；不代表毫秒级准确", details=details)
    if lower > 3:
        return result("fail", "辅助检查提示较大时钟偏差，请先核对系统自动对时", details=details)
    if lower > 1:
        return result("warn", "辅助检查提示时钟可能有偏差，请核对系统自动对时", details=details)
    return result("warn" if tz_mismatch else "unknown",
                  "时区非北京时间（UTC+8），且时间测量范围跨越判断阈值" if tz_mismatch else "时间测量范围跨越判断阈值，无法确认时钟准确性",
                  details=details)


def check_scheduler(sample):
    p95 = sample["p95"]
    status = "pass" if p95 <= 100 else "warn" if p95 <= 250 else "fail"
    if sample.get("clock_drift_ms", 0) > 100:
        status = "warn" if status == "pass" else status
    return result(status, f"本机唤醒迟到 P95 {p95:.1f}ms；不代表开售时官方响应速度")


def check_alerts(settings, statuses, credentials_pending=False):
    required = NOTIFICATION_REQUIRED_FIELDS
    if credentials_pending:
        return result("warn", "外部通知凭据尚未授权，命中时无法发送外部提醒",
                      details=["请在系统钥匙串授权弹窗中选择“始终允许”。"],
                      fix=fix("系统设置", "settings-notifications", "检查提醒设置"))
    warnings = [key for key, fields in required.items() if settings.get(f"{key}_enabled") and
                (not all(settings.get(field) or settings.get(field + "_configured") for field in fields) or statuses.get(key, {}).get("status") in ("failed", "not_configured", "queue_full", "denied", "not_sent", "unknown", "cancelled"))]
    enabled = any(settings.get(f"{key}_enabled") for key in required)
    return result("warn" if warnings else "pass", "提醒渠道配置不完整或最近发送失败" if warnings else
                  "提醒渠道已配置（未代表本次发送成功）" if enabled else "仅桌面提醒",
                  details=warnings, fix=fix("系统设置", "settings-notifications", "检查提醒设置"))


def make_checks(bridge, config):
    """Adapters keep browser effects out of the pure classifications above."""
    shared = {}
    def sale(report, cancel, _):
        from railwatch_sale_times import sale_time_service
        def read():
            info = sale_time_service.query(config["from_station_cn"])
            # Freshness is evaluated after the fetch, not against its start time.
            return info, official_sale_at(config["from_station_cn"], config["date"], time.time(), info=info)
        info, official = await_diagnostic(background(read), cancel)
        shared["info"] = info
        return check_sale_time(config, official, time.time(), checked_at=info.get("checked_at"))
    def browser(report, cancel, _):
        from railwatch_bridge import driver_session_alive, detect_chrome_version, detect_chromedriver_version
        if not bridge.driver or not driver_session_alive(bridge.driver):
            return result("fail", "受控浏览器未打开，请先登录", fix=fix("系统设置", "settings-login", "打开登录页"))
        chrome = detect_chrome_version() if detect_chrome_version else None
        driver = detect_chromedriver_version(bridge.chromedriver_path) if detect_chromedriver_version else None
        mismatch = chrome and driver and str(chrome).split('.')[0] != str(driver).split('.')[0]
        return result("warn" if mismatch else "pass", "浏览器与驱动大版本不一致" if mismatch else "受控浏览器可用",
                      fix=fix("系统设置", "settings-environment", "检查环境"))
    def login(report, cancel, _):
        # Reuse the passenger navigation, then only one checkUser request.
        bridge.driver.get(PASSENGERS_URL)
        state = bridge._verify_login_session(cancel=cancel)
        # Only definite answers update the flag; the phase belongs to the owner
        # (idle UI or a running monitor task) and must not change here.
        if state in ("ok", "expired"):
            bridge.state = replace(bridge.state, login_ready=state == "ok")
            bridge.emit_state()
        return result({"ok": "pass", "expired": "fail"}.get(state, "unknown"),
                      {"ok": "登录会话有效", "expired": "登录已失效，请重新登录"}.get(state, "登录会话无法确认"),
                      fix=fix("系统设置", "settings-login", "检查登录"))
    def passengers(report, cancel, _):
        return check_passengers(config, read_passenger_book(bridge.driver, cancel))
    def train(report, cancel, _):
        today = beijing_now().date()
        target = dt.date.fromisoformat(config["date"])
        info = shared.get("info")
        last = today + dt.timedelta(days=PRESALE_WINDOW_DAYS - 1)
        # Unknown release of the newest window day falls back to the day before.
        last_sale = official_sale_at(config["from_station_cn"], last.isoformat(), time.time(), info=info) if info else None
        probe = probe_date(target, today, last_sale is not None and last_sale.timestamp() <= time.time())
        report["trip"]["probe_date"] = probe.isoformat()
        rows, query = bridge._probe_query(bridge.driver, {**config, "date": probe.isoformat(), "query_timeout": min(15, config.get("query_timeout", 15))}, cancel)
        shared["rows"] = rows
        if query.get("round_trip_ms") is not None:
            report["measurements"]["query_round_trip_ms"] = query["round_trip_ms"]
        answer = check_train_seat(config, rows, query)
        if probe != target:
            answer["details"].append(f"基于 {probe} 的运行图，目标日期可能不同")
        return answer
    def drill(report, cancel, _):
        from railwatch_rehearsal_drill import run_drill
        return run_drill(bridge.driver, config, shared.get("rows", []), bridge.data_dir, cancel, report["measurements"])
    def clock(report, cancel, _):
        from railwatch_time import ServerTimeSync
        def sync():
            diagnostic = ServerTimeSync()
            offset = diagnostic.sync(force=True)
            return offset, diagnostic.uncertainty_seconds, diagnostic.last_error
        offset, uncertainty, error = await_diagnostic(background(sync), cancel)
        tz_minutes = None
        if bridge.driver:
            try:
                raw_tz = bridge.driver.execute_script("return new Date().getTimezoneOffset();")
                if type(raw_tz) in (int, float) and math.isfinite(raw_tz):
                    tz_minutes = -int(raw_tz)
                    report["measurements"]["timezone_offset_minutes"] = tz_minutes
            except Exception:
                pass
        report["measurements"].update(clock_offset_s=offset, clock_uncertainty_s=uncertainty)
        return check_clock(offset, uncertainty, error, timezone_offset_minutes=tz_minutes,
                           prefill_intended=bool(config.get("timer_enabled") and config.get("auto_submit")
                                                 and config.get("prefill_enabled", True)))
    def scheduler(report, cancel, sample):
        report["measurements"]["scheduler_late_ms"] = sample
        return check_scheduler(sample)
    def alerts(report, cancel, _):
        if shared.get("send_test_notification"):
            await_diagnostic(background(bridge.notification_service.test_notification), cancel)
        return check_alerts(bridge.notification_service.settings, bridge.notification_service.status(),
                            getattr(bridge, "notification_credentials_pending", False))
    shared["send_test_notification"] = False
    return {"config": lambda *_: check_config(config), "sale_time": sale, "browser": browser, "login": login,
            "passengers": passengers, "train_seat": train, "drill": drill, "clock": clock,
            "scheduler": scheduler, "alerts": alerts}, shared
