"""Offline replay of three pre-sale results and the next query. No browser or order writes."""
import argparse
import json
from pathlib import Path
import sys
import time
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gui_12306_0 import TicketMonitor
from railwatch_policies import priority_defaults


# Anonymized phase offsets in seconds from one review. The journal did not record
# the random draw. Approximate it from the third acknowledgement to the fourth click.
RECONSTRUCTED = 10.87178 - 3.70820
# Start of click, acknowledgement, result, end of local processing.
ROUNDS = ((.49181, .63250, 2.14110, 2.45064),
          (2.48916, 2.59770, 3.29054, 3.42808),
          (3.62933, 3.70820, 4.37778, 5.09521))


class Clock:
    now = 0.0
    measure = False

    def time(self):
        return self.now

    monotonic = server_timestamp = time

    def advance(self, seconds):
        if self.measure:
            time.sleep(seconds)
        self.now += seconds


def replay(interval, *, countdown=4, real_wait=False):
    clock = Clock()
    cfg = {**priority_defaults("reliability"), "timer_enabled": True, "_target_timestamp": 0.0,
           "date": "2026-11-21", "train_code": "G101", "seat_keyword": "二等座", "auto_submit": True}
    monitor = TicketMonitor(Mock(), cfg, server_time_sync=clock, log_callback=lambda _: None,
                            wait_callback=clock.advance)
    # The old journal only established >3 seconds. Also sweep later unlocks below.
    monitor.prefill_countdown_until = .0301 + countdown
    monitor._fill_query_params = lambda **kwargs: True
    monitor.query_executor = Mock()
    monitor.query_executor.current.return_value = True
    monitor._find_book_button = Mock(return_value=object())
    monitor._get_seat_value = Mock(return_value="有")
    monitor._execute_order = Mock(return_value=True)
    clicks, retries = [], []

    def click():
        clicks.append(clock.now)
        if len(clicks) <= 3:
            clock.now = ROUNDS[len(clicks) - 1][1]
        return True

    def query(callback, *args, **kwargs):
        clicked = callback()
        assert clicked
        if len(clicks) <= 3:
            clock.now = ROUNDS[len(clicks) - 1][2]
        return {"status": "ok", "requests": 1}

    def rows(seats):
        presale = len(clicks) <= 3
        if presale:
            clock.advance(ROUNDS[len(clicks) - 1][3] - clock.now)
        return [{"train": "G101", "element": object(), "seats": {"二等座": "*" if presale else "有"},
                 "presale": {"sale_text": presale, "book": not presale}}]

    monitor.click_query_button = click
    monitor.query_executor.execute.side_effect = query
    monitor.row_parser.snapshot_rows = rows
    # Include the small preparation gaps before clicks. Only the third result
    # through the next dispatch runs in real time in the Fast Anything workload.
    with patch("gui_12306_0.time", clock), patch("anti_detect.random.uniform", return_value=interval - 6):
        for index, prep in enumerate((.49181, .03852, .03163, 0), 1):
            clock.advance(prep)
            clock.measure = real_wait and index == 3
            hit = monitor._run_single_loop(index, monitor.rate_limiter.get_interval())
            assert hit == (index == 4)
            if not hit:
                retries.append(monitor._sale_retry["retry"])
    monitor._execute_order.assert_called_once()
    train, seat, *_, action = monitor._execute_order.call_args.args[0]
    assert (train, seat, action) == ("G101", "二等座", "book")
    assert retries == [1, 2, None] and len(clicks) == 4
    assert all(abs(t - row[0]) < .00001 for t, row in zip(clicks[:3], ROUNDS))
    assert clicks[3] - ROUNDS[2][1] >= monitor.rate_limiter.min_interval - .00001
    return {"input_ms": round(interval * 1000, 2), "countdown_s": countdown,
            "fourth_click_ms": round(clicks[3] * 1000, 2),
            "gap_ms": round((clicks[3] - ROUNDS[2][2]) * 1000, 2),
            "wait_ms": round((clicks[3] - ROUNDS[2][3]) * 1000, 2)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stats", action="store_true", help="Sweep normal intervals using virtual time")
    if parser.parse_args().stats:
        print(json.dumps([replay(value) for value in (5, 5.5, 6, 6.5, RECONSTRUCTED, 7.2)]
                         + [replay(RECONSTRUCTED, countdown=n) for n in (8, 9, 10, 11, 15)]))
    else:
        replay(RECONSTRUCTED, real_wait=True)
        print("4 queries, 2 short retries, 1 simulated G101 booking decision")
