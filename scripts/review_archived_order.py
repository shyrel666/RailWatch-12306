"""独立人工复核，仅用于官网查询期外、已绑定单号的历史错归档。

先退出应用并独立核验、保存同单终态凭证。请勿将个人数据或凭证提交到仓库。
在私有目录提供 UTF-8 复核摘录，前两行是「订单号：…」和「订单状态：…」，
后续每行按原顺序列出一组「YYYY-MM-DD 车次 出发站 到达站 席别」。
核对凭证来源、乘客、全部组合和终态属于人工职责，缺证据时请勿确认。
此工具只记录一次本地复核，不产生官网事实或处理当前未决。
"""
from __future__ import annotations

import argparse
from contextlib import closing
from getpass import getpass
import hashlib
from pathlib import Path
import sqlite3
import sys
import time
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from railwatch_orders import ARCHIVE_REVIEW, OrderJournal, _transition


def _proof(facts, text):
    statuses = {"已取消": "cancelled", "已过期": "expired", "购票成功": "fulfilled"}
    if facts.intent.kind == "alternate":
        statuses = {"已取消": "cancelled", "已过期": "expired", "兑现成功": "fulfilled", "兑现失败": "failed"}
    lines = text.strip().splitlines()
    trips = [f"{c.date} {c.train_code} {c.from_station} {c.to_station} {c.seat}" for c in facts.intent.combinations]
    if len(lines) != 2 + len(trips) or lines[0] != "订单号：" + facts.bound or lines[2:] != trips:
        raise ValueError("凭证单号、日期、行程或组合不匹配。")
    terminal = next((value for label, value in statuses.items() if lines[1] == "订单状态：" + label), None)
    if not terminal or not _transition(facts.intent.kind, facts.official, terminal):
        raise ValueError("缺少与原事实相符的明确终态。")
    return terminal


def review_archive(filename: Path, intent_id: str, proof: Path, confirm):
    """Hold no lock across confirmation. Save a consistent snapshot before appending."""
    filename = filename.resolve(strict=True)
    uri = filename.as_uri()
    with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        before = OrderJournal._facts(reader, intent_id)
    if not before.reviewable_archive(time.time()):
        raise ValueError("只允许独立复核已过查询期的、无其他冲突的历史错归档。")
    raw = proof.read_bytes()
    terminal = _proof(before, raw.decode("utf-8-sig"))
    if confirm() != before.bound:
        raise ValueError("未确认原单号。")
    backup = filename.with_name(f"archive-before-review-{uuid.uuid4().hex}.sqlite3")
    with closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        facts = OrderJournal._facts(db, intent_id)
        if (facts.revision != before.revision or not facts.reviewable_archive(time.time())
                or proof.read_bytes() != raw):
            raise ValueError("复核期间记录或凭证已变化，请重新核对。")
        backup.touch(mode=0o600, exist_ok=False)
        with (closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source,
              closing(sqlite3.connect(backup)) as saved):
            source.backup(saved)
            if (saved.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or OrderJournal._facts(saved, intent_id).revision != facts.revision):
                raise ValueError("原件保全检查未通过。")
        OrderJournal._insert_event(db, facts.run, intent_id, ARCHIVE_REVIEW, {
            "revision": facts.revision, "order_id": facts.bound, "terminal": terminal,
            "confirmed": True, "proof_sha256": hashlib.sha256(raw).hexdigest(),
        })
        if OrderJournal._facts(db, intent_id).risks():
            raise ValueError("证据不充分，保留原风险。")
    return backup


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("database", type=Path)
    parser.add_argument("intent_id")
    parser.add_argument("proof", type=Path)
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("须在本机交互确认")
    try:
        path = review_archive(args.database, args.intent_id, args.proof,
                              lambda: getpass("已核实独立终态凭证、乘客和全部组合，输入官网单号确认本地复核："))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc) if type(exc) is ValueError else "读取或保全失败，未完成复核。")
    print("已保留原始账本副本并追加本地复核记录。副本文件名为", path.name)
