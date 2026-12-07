"""Before automated buying starts: does the account already hold this trip?

The journal only knows orders this tool submitted. A ticket bought in the 12306
App or on the website is invisible to it, and outside the Spring Festival period
the official waitlist still fulfils a ticket that conflicts with one already held.

Read-only: official orders are read in a temporary tab and nothing on them is
clicked. A missed conflict is acceptable, a wrong stop is not. Only an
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
return {active: [...document.querySelectorAll('.panel-tab .tab-hd-list li.active')].map(text),
        loading: [...document.querySelectorAll('.loading,.loading-box,#J-loading')].filter(visible).length};
"""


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
        return [record for record in snap.get("orders", []) if record.get("order_id")]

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
            if records and seen is not None and len(records) == seen:
                return records
            seen = len(records) if records else None
            left = until - time.monotonic()
            if left <= 0:
                if records:
                    return records
                if not active:
                    return unreadable("tab_not_active")
                if state.get("loading"):
                    return unreadable("loading")
                return [] if full else unreadable("budget")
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
            return list(unfinished.values()) + untraveled
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            restore_browser_tab(driver, original, temporary,
                                page_load_timeout=page_timeout if timeout_changed else None,
                                primary_error=primary_error)
