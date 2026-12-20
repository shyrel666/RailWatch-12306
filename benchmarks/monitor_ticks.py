"""Serve fixed monitor results over the real runtime's JSON Lines writer, offline."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from railwatch_bridge import RailWatchBridge
from railwatch_query import query_snapshot
from railwatch_row_parser import DISPLAY_SEATS, RowParser
from railwatch_runtime import RailWatchRuntime, configure_stdio


def progress(size):
    config = {"from_station_cn": "北京", "to_station_cn": "上海", "date": "2026-10-01",
              "train_code": "G101", "seat_keyword": "二等座,一等座"}
    values = ["3", "有", "候补", "无", "--", "不适用", "*", "2", "0", "--", "--"]
    rows = []
    for i in range(size):
        train = f"G{101 + i}"
        seats = {seat: values[(i + j) % len(values)] for j, seat in enumerate(DISPLAY_SEATS)}
        rows.append({"train": train, "from_station": "北京南", "to_station": "上海虹桥",
                     "departure_time": "08:00", "arrival_time": "12:30", "arrival_day_offset": 0,
                     "raw": " ".join([train, "北京南 上海虹桥 08:00 12:30", *seats.values()]), "seats": seats})
    snapshot = query_snapshot(config, RowParser.structured_rows(rows, config["date"]), run_id="example-run",
                              query_id="q" * 32, sequence=1, fetched_at=1790436789.123)
    snapshot["completed_at"] = snapshot["fetched_at"]
    return {"run_id": snapshot["run_id"], "loop": 1, "date": config["date"], "status": "ok",
            "query_id": snapshot["query_id"], "fetched_at": snapshot["fetched_at"],
            "rows": snapshot["rows"], "snapshot": snapshot}


if __name__ == "__main__":
    configure_stdio()
    with TemporaryDirectory() as directory:
        bridge = RailWatchBridge(data_dir=directory)
        runtime = RailWatchRuntime(bridge=bridge)
        bridge.event_callback = runtime.emit_event
        try:
            samples = {size: progress(size) for size in (20, 100, 300)}
            for line in sys.stdin:
                bridge._handle_progress(samples[int(line)])
        finally:
            runtime.shutdown()
