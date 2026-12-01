#!/usr/bin/env python3
"""旧 SQLite 库“计数补齐 + 失败取数 + 重试”的可复现实测脚本。

直接驱动 service 层（不依赖 Web 服务，仅用标准库 + app 包），完整演示：

  1. 手工构造修复前的旧库：``plate_areas`` 只有面积列、没有计数字段，
     内含 3 块板、历史单据（含已撤单）与旧面积行；
  2. 首次连接自动幂等补列；**尚未补齐**时 GET 列表/详情/areas 已能返回
     正确的总单数（含撤单）、有效单数与三类面积（同快照 COUNT 兜底）；
  3. 在补齐过程中对 ``P-FAIL`` 注入故障：该板事务回滚、报告 failed，
     其余两板补齐成功；此时失败板仍可正确取数，状态接口显示 pending；
  4. 移除故障后重试：全部就绪；并演示旧库上补单/撤单自愈汇总计数；
  5. 打印 ``backfill_counts`` 的 JSON 报告，退出码 0 表示全部断言通过。

用法：
    python3 scripts/verify_migration.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import service  # noqa: E402

PASS = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  ✔ {name}" + (f"  [{detail}]" if detail else ""))
    else:
        FAILURES.append(f"{name} {detail}")
        print(f"  ❌ {name}  {detail}")


LEGACY_SCHEMA = """
CREATE TABLE plates (
    plate_no TEXT PRIMARY KEY,
    length_mm INTEGER NOT NULL CHECK (length_mm > 0),
    width_mm INTEGER NOT NULL CHECK (width_mm > 0),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE inspections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plate_no TEXT NOT NULL REFERENCES plates(plate_no) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK (seq >= 1),
    x1 INTEGER NOT NULL, y1 INTEGER NOT NULL, x2 INTEGER NOT NULL, y2 INTEGER NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('pass', 'repaint')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','cancelled')),
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    cancelled_at TEXT,
    UNIQUE (plate_no, seq)
);
CREATE INDEX idx_inspections_plate_status ON inspections (plate_no, status, seq);
CREATE TABLE plate_areas (
    plate_no TEXT PRIMARY KEY REFERENCES plates(plate_no) ON DELETE CASCADE,
    pass_area_mm2 INTEGER NOT NULL CHECK (pass_area_mm2 >= 0),
    repaint_area_mm2 INTEGER NOT NULL CHECK (repaint_area_mm2 >= 0),
    uninspected_area_mm2 INTEGER NOT NULL CHECK (uninspected_area_mm2 >= 0),
    total_area_mm2 INTEGER NOT NULL CHECK (total_area_mm2 > 0),
    computed_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def add_order(conn, pn, seq, rect, verdict, status="active"):
    x1, y1, x2, y2 = rect
    conn.execute(
        "INSERT INTO inspections (plate_no,seq,x1,y1,x2,y2,verdict,status,cancelled_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (pn, seq, x1, y1, x2, y2, verdict, status,
         "2026-01-01 00:00:00" if status == "cancelled" else None),
    )


def build_legacy(path: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        # P-OLD-1 100x100：总 3 单（seq3 已撤），有效 2；面积 (8400,1600,0)。
        conn.execute("INSERT INTO plates (plate_no,length_mm,width_mm) VALUES ('P-OLD-1',100,100)")
        add_order(conn, "P-OLD-1", 1, (0, 0, 100, 100), "pass")
        add_order(conn, "P-OLD-1", 2, (0, 0, 40, 40), "repaint")
        add_order(conn, "P-OLD-1", 3, (0, 0, 20, 20), "pass", "cancelled")
        conn.execute(
            "INSERT INTO plate_areas (plate_no,pass_area_mm2,repaint_area_mm2,uninspected_area_mm2,total_area_mm2) "
            "VALUES ('P-OLD-1',8400,1600,0,10000)")
        # P-OLD-2 50x50：唯一单已撤 -> (0,0,2500)，总 1 有效 0。
        conn.execute("INSERT INTO plates (plate_no,length_mm,width_mm) VALUES ('P-OLD-2',50,50)")
        add_order(conn, "P-OLD-2", 1, (0, 0, 50, 50), "repaint", "cancelled")
        conn.execute(
            "INSERT INTO plate_areas (plate_no,pass_area_mm2,repaint_area_mm2,uninspected_area_mm2,total_area_mm2) "
            "VALUES ('P-OLD-2',0,0,2500,2500)")
        # P-FAIL：与 P-OLD-1 同构，作为补齐故障注入目标。
        conn.execute("INSERT INTO plates (plate_no,length_mm,width_mm) VALUES ('P-FAIL',100,100)")
        add_order(conn, "P-FAIL", 1, (0, 0, 100, 100), "pass")
        add_order(conn, "P-FAIL", 2, (0, 0, 40, 40), "repaint")
        add_order(conn, "P-FAIL", 3, (0, 0, 20, 20), "pass", "cancelled")
        conn.execute(
            "INSERT INTO plate_areas (plate_no,pass_area_mm2,repaint_area_mm2,uninspected_area_mm2,total_area_mm2) "
            "VALUES ('P-FAIL',8400,1600,0,10000)")
        conn.commit()
    finally:
        conn.close()


def raw_row(path: str, pn: str):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT counts_ready,total_order_count,active_order_count "
            "FROM plate_areas WHERE plate_no=?", (pn,)).fetchone()
    finally:
        conn.close()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="coating-mig-verify-"))
    db_path = str(workdir / "legacy_coating.db")
    print(f"[setup] 旧库路径：{db_path}")
    build_legacy(db_path)

    print("\n=== 1. 首次连接：自动补列；未补齐即可正确查板 ===")
    plates = {p["plate_no"]: p for p in service.list_plates(db_path=db_path)}
    raw = sqlite3.connect(db_path)
    cols = {r[1] for r in raw.execute("PRAGMA table_info(plate_areas)")}
    raw.close()
    check("旧 plate_areas 已幂等补出计数列",
          {"total_order_count", "active_order_count", "counts_ready"} <= cols,
          f"columns={sorted(cols)}")
    check("补齐前列计数保持默认 0/ready=0（P-OLD-1）", raw_row(db_path, "P-OLD-1") == (0, 0, 0),
          f"row={raw_row(db_path, 'P-OLD-1')}")
    s1 = plates["P-OLD-1"]
    check("列表 P-OLD-1 总单数=3（含已撤 seq3）", s1["inspection_count"] == 3,
          f"inspection_count={s1['inspection_count']}")
    check("列表 P-OLD-1 有效单数=2", s1["active_inspection_count"] == 2,
          f"active={s1['active_inspection_count']}")
    check("列表 P-OLD-1 三类面积=(8400,1600,0) 且与计数同快照",
          (s1["areas"]["pass_area_mm2"], s1["areas"]["repaint_area_mm2"],
           s1["areas"]["uninspected_area_mm2"]) == (8400, 1600, 0)
          and s1["areas"]["total_order_count"] == 3
          and s1["areas"]["active_order_count"] == 2)
    s2 = plates["P-OLD-2"]
    check("列表 P-OLD-2 总=1/有效=0/未检=2500",
          (s2["inspection_count"], s2["active_inspection_count"],
           s2["areas"]["uninspected_area_mm2"]) == (1, 0, 2500))
    areas_fail_before = service.get_areas("P-FAIL", db_path=db_path)
    check("/areas 服务层对未补齐板同样返回正确计数",
          areas_fail_before["total_order_count"] == 3
          and areas_fail_before["active_order_count"] == 2)

    print("\n=== 2. 补齐过程中注入 P-FAIL 故障：单板隔离 + 失败可取数 ===")
    original = service._recompute_and_store

    def flaky(conn, plate_row):
        if plate_row["plate_no"] == "P-FAIL":
            raise service.AccountingFailed("注入的补齐故障（模拟核算/写入失败）")
        return original(conn, plate_row)

    with patch.object(service, "_recompute_and_store", flaky):
        report = service.backfill_counts(db_path=db_path)
    print("[backfill 失败轮] " + json.dumps(report, ensure_ascii=False))
    check("报告 ok=false 且 2 成功 1 失败",
          report["ok"] is False and report["backfilled"] == 2 and report["failed"] == 1,
          f"backfilled={report['backfilled']} failed={report['failed']}")
    fail_entry = next(p for p in report["plates"] if p["plate_no"] == "P-FAIL")
    check("失败板带错误明细且状态 failed",
          fail_entry["status"] == "failed" and "注入的补齐故障" in fail_entry["error"],
          fail_entry.get("error", ""))
    check("失败板事务回滚（ready=0、计数列仍为 0）", raw_row(db_path, "P-FAIL") == (0, 0, 0),
          f"row={raw_row(db_path, 'P-FAIL')}")
    check("成功板已落库正确计数（P-OLD-1 ready=1,3,2）",
          raw_row(db_path, "P-OLD-1") == (1, 3, 2))

    snap_fail = service.get_plate("P-FAIL", db_path=db_path)
    check("补齐失败后 P-FAIL 仍可正确取数（兜底同快照聚合）",
          (snap_fail["inspection_count"], snap_fail["active_inspection_count"],
           snap_fail["areas"]["repaint_area_mm2"]) == (3, 2, 1600),
          f"counts=({snap_fail['inspection_count']},"
          f"{snap_fail['active_inspection_count']}) repaint="
          f"{snap_fail['areas']['repaint_area_mm2']}")
    status = service.backfill_status(db_path=db_path)
    check("补齐状态接口显示仅剩 P-FAIL 待补齐",
          status["pending"] == 1 and status["pending_plates"] == ["P-FAIL"],
          json.dumps(status, ensure_ascii=False))

    print("\n=== 3. 旧库上补单/撤单仍可用，且写事务自愈汇总 ===")
    r = service.add_inspection(
        "P-OLD-2",
        {"seq": 2, "x1": 0, "y1": 0, "x2": 25, "y2": 25, "verdict": "repaint"},
        db_path=db_path)
    check("P-OLD-2 补 seq2：总=2 有效=1 返涂=625 未检=1875",
          r["areas"]["total_order_count"] == 2
          and r["areas"]["active_order_count"] == 1
          and (r["areas"]["repaint_area_mm2"],
               r["areas"]["uninspected_area_mm2"]) == (625, 1875),
          f"areas={r['areas']['pass_area_mm2']}/{r['areas']['repaint_area_mm2']}/"
          f"{r['areas']['uninspected_area_mm2']}")
    r = service.cancel_inspection("P-OLD-2", 2, db_path=db_path)
    check("撤 seq2 后恢复整板未检；总=2（含两张撤单）有效=0",
          r["changed"] is True and r["areas"]["total_order_count"] == 2
          and r["areas"]["active_order_count"] == 0
          and r["areas"]["uninspected_area_mm2"] == 2500)
    r = service.cancel_inspection("P-OLD-2", 1, db_path=db_path)
    check("重复撤旧单 seq1 幂等：changed=false，计数不变",
          r["changed"] is False and r["areas"]["total_order_count"] == 2
          and r["areas"]["active_order_count"] == 0)

    print("\n=== 4. 故障移除后重试补齐 -> 全部就绪 ===")
    report2 = service.backfill_counts(db_path=db_path)
    print("[backfill 重试轮] " + json.dumps(report2, ensure_ascii=False))
    check("重试报告 ok=true，仅 P-FAIL 新补齐、其余跳过",
          report2["ok"] is True and report2["failed"] == 0
          and report2["backfilled"] == 1 and report2["skipped"] == 2,
          f"backfilled={report2['backfilled']} skipped={report2['skipped']}")
    status2 = service.backfill_status(db_path=db_path)
    check("状态：pending=0 ready=3",
          status2["pending"] == 0 and status2["ready_plates"] == 3,
          json.dumps(status2, ensure_ascii=False))
    check("P-FAIL 汇总列已正确（ready=1,total=3,active=2）",
          raw_row(db_path, "P-FAIL") == (1, 3, 2))
    final = service.get_plate("P-FAIL", db_path=db_path)
    check("重试后 P-FAIL 走汇总路径且数值正确",
          final["inspection_count"] == 3 and final["active_inspection_count"] == 2
          and (final["areas"]["pass_area_mm2"],
               final["areas"]["repaint_area_mm2"]) == (8400, 1600))

    print("\n" + "=" * 78)
    print(f"迁移实测断言通过 {PASS} 条；失败 {len(FAILURES)} 条。临时库：{db_path}")
    if FAILURES:
        for item in FAILURES:
            print(" -", item)
        return 1
    print("🎉 旧库补列、补齐失败取数、在线补撤与失败重试全部符合预期。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
