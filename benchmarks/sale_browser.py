"""Local Chrome workloads for sale-time DOM reads. No account, HTTP requests or purchases."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
import tempfile
import time
from unittest.mock import Mock

from selenium import webdriver
from selenium.webdriver.chrome.service import Service

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from railwatch_bridge import CHROMEDRIVER_PATH
from railwatch_order_page import OrderPage
from railwatch_prefill import ArmedPrefillPlan, PrefillAdapter, PrefillCandidate
from railwatch_row_parser import DISPLAY_SEATS, RowParser
from railwatch_seats import seat_prefix


def measure(name, action, count, stats):
    times = []
    expected = action()
    for _ in range(count):
        start = time.perf_counter()
        result = action()
        times.append((time.perf_counter() - start) * 1000)
        assert result == expected, name
    if stats:
        print(json.dumps(dict(case=name, samples=count, median_ms=statistics.median(times),
                              p95_ms=sorted(times)[math.ceil(.95 * count) - 1])))
    return expected


def snapshot(driver, stats):
    driver.get((ROOT / "tests/fixtures/query.html").as_uri())
    parser = RowParser(driver, seat_prefix)
    digest = hashlib.sha256()
    for size in (20, 100, 300):
        driver.execute_script("""
          const [size, prefixes] = arguments;
          const values = ['有','3','无','*','--','<a>候补</a>','不适用'];
          document.getElementById('queryLeftTable').innerHTML = Array.from({length:size}, (_,i) =>
            '<tr id="ticket_'+i+'"><td><a class="number">G'+(101+i)+'</a></td>'+
            '<td class="cdz"><strong>北京南</strong><strong>上海虹桥</strong></td>'+
            '<td class="cds"><strong>08:00</strong><strong>12:30</strong></td><td class="ls"><span>当日到达</span></td>'+
            prefixes.map((p,j) => '<td id="'+p+'_'+i+'">'+(i%4===0 ? '*' : values[(i+j)%values.length])+'</td>').join('')+
            '<td>'+(i%4===0 ? '12点起售' : '<a>预订</a>')+'</td></tr>').join('');
        """, size, [seat_prefix(name) for name in DISPLAY_SEATS])
        rows = measure(str(size), parser.snapshot_rows, 25, stats)
        assert len(rows) == size
        elements = [row.pop("element") for row in rows]
        ids = driver.execute_script("return arguments[0].map(el => el.id)", elements)
        assert ids == [f"ticket_{i}" for i in range(size)]
        digest.update(json.dumps(rows, sort_keys=True).encode())
    print(digest.hexdigest())


def prefill(driver, stats):
    url = (ROOT / "tests/fixtures/prefill-order.html").as_uri()
    driver.get(url)
    driver.execute_script("fixture.unlock()")
    candidate = PrefillCandidate("G8821", "2026-11-21", "大兴机场", "天津西", "二等座", trip_times=("08:00", "08:50"))
    plan = ArmedPrefillPlan(candidate.date, ("张三",), (candidate,), 1794038400)
    adapter = PrefillAdapter(driver, allow_fixture=True, prefill_order_url=url)
    page = OrderPage(driver, allow_fixture=True, mark=Mock(return_value=1))

    def read_ready_candidate():
        button, reason = adapter._prepare_candidate_button(plan, candidate, .5)
        assert button is not None, reason
        # Exercise the checks on both sides of the marker, stopping at a simulated click.
        button.click = Mock()
        assert adapter._deliver_buy_click(button, plan, candidate, page)
        button.click.assert_called_once_with()
        page.mark.assert_called_once_with("prefill_submit", {"train": candidate.train_code, "seat": candidate.seat})
        page.mark.reset_mock()
        return button, page.trip_times

    button, times = measure("ready", read_ready_candidate, 160, stats)
    assert driver.execute_script("return [arguments[0].dataset.code, arguments[0].dataset.seat, fixture.clicks]", button) == [
        candidate.train_code, candidate.seat, []]
    print(candidate.train_code, times)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("case", choices=("snapshot", "prefill"))
    cli.add_argument("--stats", action="store_true")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory() as profile:
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        options.add_argument("--disable-background-networking")
        options.add_argument(f"--user-data-dir={profile}")
        with webdriver.Chrome(service=Service(CHROMEDRIVER_PATH), options=options) as chrome:
            chrome.execute_cdp_cmd("Network.enable", {})
            chrome.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["http://*", "https://*"]})
            (snapshot if args.case == "snapshot" else prefill)(chrome, args.stats)
