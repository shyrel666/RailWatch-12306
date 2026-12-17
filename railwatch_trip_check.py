"""Before automated buying starts: does the account already hold this trip?

The journal only knows orders this tool submitted. A ticket bought in the 12306
App or on the website is invisible to it, and outside the Spring Festival period
the official waitlist still fulfils a ticket that conflicts with one already held.

Read-only: official orders are read in a temporary tab and nothing on them is
clicked. Incomplete reads block automation at the caller. Only an
identified, active order of a configured passenger on a task date counts, and
only for a target train or one of the task's exact station pairs.
"""
from __future__ import annotations

import re
import time

from railwatch_config_contract import parse_codes, parse_passenger_names
from railwatch_order_page import normalized_date, stations_in_order, train_token
from railwatch_task import (TaskCancelled, browser_tab_lifecycle, driver_call_section,
                            is_session_lost, restore_browser_tab)

ORDER_URL = "https://kyfw.12306.cn/otn/view/train_order.html"
UNFINISHED_TAB, UNTRAVELED_TAB = "未完成订单", "未出行订单"
# States seen on real cards (2026-11-10). An unknown state is not evidence of a held ticket.
ACTIVE_STATE = re.compile("已支付|待支付|等待支付")

TAB_STATE_JS = r"""
const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility === 'visible');
const text = e => (e?.innerText || '').replace(/\s+/g, ' ').trim();
return {empty: [...document.querySelectorAll('.no-data,.no-result,.order-empty,.tips-txt')]
          .some(e => visible(e) && /^(您没有未出行订单|暂无未出行订单|没有未出行订单)[。！]?$/.test(text(e))),
        active: [...document.querySelectorAll('.panel-tab .tab-hd-list li.active')].map(text),
        loading: [...document.querySelectorAll('.loading,.loading-box,#J-loading')].filter(visible).length};
"""


# login/conf is the same read used by the official header. Return only a
# digest to WebDriver. No name, username, cookie or response is persisted.
ACCOUNT_CONF_JS = r"""
const [pageCheck, allowFixture] = arguments;
const done = arguments[arguments.length - 1];
const prior = arguments.length === 4 ? arguments[2] : null;
const abort = new AbortController();
let finished = false;
const finish = value => {
  if (!finished) { finished = true; clearTimeout(timer); done(value); }
};
const timer = setTimeout(() => { abort.abort(); finish(null); }, 2800);
const identity = async raw => {
  if (typeof raw !== 'string' || !raw.trim()) return null;
  const bytes = new TextEncoder().encode(raw.trim());
  const hash = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
};
(async () => {
  if (allowFixture && location.protocol === 'file:') {
    const tags = document.querySelectorAll('[data-railwatch-fixture-user]');
    return tags.length === 1 ? identity(tags[0].dataset.railwatchFixtureUser) : null;
  }
  if (location.origin !== 'https://kyfw.12306.cn') return null;
  const current = window.getUserName;
  const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
  const headers = [...document.querySelectorAll('#J-header-logout a.txt-primary,#login_user')].filter(visible);
  if (headers.length > 1 || window.isLogin === 'N' || window.ajaxLogin_flag === false) return null;
  const header = headers[0];
  const readLabel = () => {
    const text = header?.innerText.trim();
    return header?.id === 'login_user' ? text.replace(/^您好[，,\s]*/, '').trim() : text;
  };
  const label = readLabel();
  if (headers.length && (!label || /^(?:请)?登录$/.test(label) ||
        (window.nameShow && window.nameShow !== label))) return null;
  // The modern header publishes both fields from the same successful conf
  // response. A display name alone (including the old header) is never an ID.
  if (pageCheck && headers.length === 1 && window.isLogin === 'Y' &&
      typeof current === 'string' && current.trim()) return identity(current);
  // Classic pages have no stable ID in the header. A recent verified
  // response may be reused only for this document, URL and visible header.
  const href = location.href;
  const stamp = pageCheck && prior !== null && label && !current
    ? await identity(JSON.stringify([performance.timeOrigin, href, header.id, label])) : null;
  const unchanged = () => href === location.href && (!header || (visible(header) && readLabel() === label)) &&
    window.getUserName === current && window.isLogin !== 'N' && window.ajaxLogin_flag !== false;
  if (stamp && stamp === prior && unchanged()) return {reuse:true};
  const response = await fetch('/otn/login/conf', {
    method:'POST', mode:'same-origin', credentials:'same-origin', redirect:'error',
    cache:'no-store', signal:abort.signal
  });
  if (!response.ok) return null;
  const {data} = await response.json();
  if (data?.is_login !== 'Y' || typeof data.user_name !== 'string') return null;
  if ((current && current !== data.user_name) || (label && label !== data.name)) return null;
  const digest = await identity(data.user_name);
  if (!unchanged()) return null;
  return stamp ? {digest, stamp} : digest;
})().then(finish, () => finish(null));
"""


def account_identity(driver, *, page_check=False, allow_fixture=False, cache=None):
    """Only dispatch checks can reuse a short-lived, task-local document proof."""
    try:
        args = [page_check, allow_fixture]
        if page_check and cache is not None:
            previous = cache.copy()
            cache.clear()
            if time.monotonic() >= previous.get("expires", 0):
                previous.clear()
            args.append(previous.get("stamp", ""))
        value = driver.execute_async_script(ACCOUNT_CONF_JS, *args)
        if page_check and cache is not None and isinstance(value, dict):
            if value.get("reuse") is True:
                if not previous:
                    return None
                cache.update(previous)  # Never slide the expiry on a cache hit.
                return previous["digest"]
            stamp, value = value.get("stamp"), value.get("digest")
            if not all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item) for item in (stamp, value)):
                return None
            cache.update(stamp=stamp, digest=value, expires=time.monotonic() + 2.0)
        return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None
    except Exception as exc:
        if is_session_lost(exc):
            raise
        return None


def trip_conflicts(orders, config, dates, known_routes=()):
    """Trips among ``orders`` that the task would buy again, without passenger or order identity.

    ``orders`` are OrderPage snapshot records; ``dates`` the task's travel dates;
    ``known_routes`` maps (query origin, destination, date) to observed station pairs.
    """
    passengers = set(parse_passenger_names(config.get("passengers", "")))
    trains = parse_codes(config.get("train_code", ""), upper=True)
    configured = (str(config.get("from_station_cn", "")).strip(), str(config.get("to_station_cn", "")).strip())
    dates = set(dates)
    # Legacy station pairs alone cannot establish which query produced them.
    scoped = known_routes if isinstance(known_routes, dict) else {}
    found = []
    for record in orders or []:
        if not isinstance(record, dict) or not record.get("order_id") or record.get("kind") != "regular":
            continue
        # Tickets of one order in different states cannot be told apart per passenger.
        if record.get("state_conflict") or not (record.get("payment") or ACTIVE_STATE.search(str(record.get("state", "")))):
            continue
        if not passengers & set(record.get("passengers", [])):
            continue
        text = str(record.get("text", ""))
        # The booking date sits in the card header, which the snapshot keeps out of the text.
        travel = {normalized_date(match[0]) for match in re.finditer(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}", text)}
        if len(travel) != 1 or not travel <= dates:
            continue
        day = next(iter(travel))
        pairs = scoped.get((*configured, day), ())
        routes = [pair for pair in (configured, *pairs) if len(pair) == 2 and all(pair)]
        codes = {str(code).upper() for code in record.get("train_codes", [])}
        # A bare number in the card body may be a fare or a year.
        numbered = re.findall(r"(?<![0-9A-Za-z])(\d{4,5})\s*次", text)
        train = next((code for code in trains if code in codes or
                      (code in numbered if code.isdigit() else train_token(text, code))), "")
        route = next((route for route in routes if stations_in_order(text, *route)), None)
        if not train and route is None:
            continue
        trip = {"train": train or (next(iter(codes)) if len(codes) == 1 else ""), "date": day,
                "from_station": route[0] if route else "", "to_station": route[1] if route else ""}
        if trip not in found:
            found.append(trip)
    return found


def describe_trip(trip):
    route = f"{trip['from_station']} → {trip['to_station']}" if trip.get("from_station") else ""
    return " ".join(part for part in (trip.get("train", ""), trip.get("date", ""), route) if part)


def read_existing_orders(page, *, url=ORDER_URL, budget=10.0, settle=3.0, timing=None):
    """Return all identified records seen, or None if nothing could be read.

    Sample the unfinished tab on arrival, then spend the remaining budget on
    the untraveled list. Preserve positive evidence from either tab even when
    the other is unreadable. timing records an incomplete check and its cause.
    """
    driver = page.driver
    timing = {} if timing is None else timing
    started = time.monotonic()
    deadline = started + budget

    def spent(since):
        return round((time.monotonic() - since) * 1000)

    def unreadable(reason):
        timing["reason"] = reason
        return None

    def identified(snap):
        records = snap.get("orders", [])
        if (any(not item.get("order_id") or item.get("state_conflict") or not item.get("passengers")
                or not item.get("text") or not item.get("state")
                or item.get("kind") != "regular"
                or not (item.get("payment") or ACTIVE_STATE.search(item["state"])
                        or re.search("已取消|已退票|已过期|支付超时", item["state"]))
                or len(set(re.findall(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}", item["text"]))) != 1
                for item in records)
                or snap.get("verification") or snap.get("dialogs") or snap.get("processing")):
            timing["reason"] = "partial"
        return [record for record in records if record.get("order_id")]

    unfinished = {}

    def open_untraveled():
        """The untraveled tab control, with the unfinished orders visible while waiting for it."""
        until = min(deadline, time.monotonic() + settle)
        while not page.stop():
            snap = page.snapshot()
            if not snap:
                return unreadable("not_official_page")  # Login redirect or error page.
            state = driver.execute_script(TAB_STATE_JS)
            active = isinstance(state, dict) and state.get("active") == [UNFINISHED_TAB]
            if active:
                unfinished.update((order["order_id"], order) for order in identified(snap))
            tab = page._recovery_tab(UNTRAVELED_TAB, url)
            if tab is not None:
                if not active or state.get("loading") or not (unfinished or snap.get("pendingEmpty")):
                    timing["reason"] = "unfinished_unreadable"
                return tab
            left = until - time.monotonic()
            if left <= 0:
                return unreadable("budget" if until >= deadline else "tab_control_missing")
            page.wait(min(page.poll_interval, left))
        raise TaskCancelled()

    def untraveled_records():
        until = time.monotonic() + settle
        # A wait cut short by the overall budget has not shown the list to be empty.
        full = until <= deadline
        until = min(until, deadline)
        seen = None
        while not page.stop():
            snap = page.snapshot()
            if not snap:
                return unreadable("not_official_page")
            state = driver.execute_script(TAB_STATE_JS)
            active = isinstance(state, dict) and state.get("active") == [UNTRAVELED_TAB]
            records = identified(snap) if active else []
            # Cards may be added one after another: accept a list once two reads agree.
            if records and seen == records and not state.get("loading"):
                return records
            seen = records or None
            left = until - time.monotonic()
            if left <= 0:
                if records:
                    timing["reason"] = "partial"
                    return records
                if not active:
                    return unreadable("tab_not_active")
                if state.get("loading"):
                    return unreadable("loading")
                if not full:
                    return unreadable("budget")
                if hasattr(page, "expected_account") and state.get("empty") is not True:
                    return unreadable("untraveled_unreadable")
                return []
            page.wait(min(page.poll_interval, left))
        raise TaskCancelled()

    with driver_call_section(driver):
        if page.stop():
            raise TaskCancelled()
        original = driver.current_window_handle
        page_timeout = driver.timeouts.page_load
        temporary = None
        timeout_changed = False
        primary_error = None
        try:
            # Capture our handle before cancellation can unwind the operation.
            with browser_tab_lifecycle(driver):
                temporary = driver.execute("newWindow", {"type": "tab"})["value"]["handle"]
                driver.execute("switchToWindow", {"handle": temporary})
            if page.stop():
                raise TaskCancelled()
            # The command may change the timeout before its reply is interrupted.
            timeout_changed = True
            driver.set_page_load_timeout(budget)
            try:
                driver.get(url)
            finally:
                timing["navigation_ms"] = spent(started)
            opened = time.monotonic()
            try:
                tab = open_untraveled()
                timing["tabs_ms"] = spent(opened)
                if tab is None:
                    return list(unfinished.values()) or None
                if hasattr(page, "expected_account") and account_identity(driver, page_check=True) != page.expected_account:
                    return unreadable("account_changed")
                tab.click()
                clicked = time.monotonic()
                untraveled = untraveled_records()
                timing["untraveled_ms"] = spent(clicked)
            except TaskCancelled:
                raise
            except Exception as exc:
                if not unfinished or is_session_lost(exc):
                    raise
                timing["reason"] = type(exc).__name__
                return list(unfinished.values())
            if untraveled is None:
                return list(unfinished.values()) or None
            if hasattr(page, "expected_account"):
                if account_identity(driver, page_check=True) != page.expected_account:
                    timing["reason"] = "account_changed"
                if not timing.get("reason"):
                    timing["complete"] = True
            return list(unfinished.values()) + untraveled
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            restore_browser_tab(driver, original, temporary,
                                page_load_timeout=page_timeout if timeout_changed else None,
                                primary_error=primary_error)
