"""旧 SQLite 库迁移、计数补齐与失败重试测试。

构造“修复前版本”的旧库：``plate_areas`` 只有三类面积、没有任何计数字段，
里面已有历史钢板与单据（含已撤单）。验证：

* 连接即幂等补列；未补齐时 GET /plates、详情、/areas 仍返回正确计数
  （读路径在同一快照内 COUNT 兜底）；
* 旧库上补单/撤单照常，且一次写事务把汇总计数自愈为 ``counts_ready=1``；
* 补齐过程中单板失败被隔离、回滚，其余板成功；失败板仍可正确取数；
* 故障移除后重试成功，状态接口与 HTTP 端点均可用于重试。
"""

from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest

from app import service

LEGACY_SCHEMA = """
CREATE TABLE plates (
    plate_no    TEXT PRIMARY KEY,
    length_mm   INTEGER NOT NULL CHECK (length_mm > 0),
    width_mm    INTEGER NOT NULL CHECK (width_mm > 0),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE inspections (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    plate_no      TEXT NOT NULL REFERENCES plates(plate_no) ON DELETE CASCADE,
    seq           INTEGER NOT NULL CHECK (seq >= 1),
    x1            INTEGER NOT NULL,
    y1            INTEGER NOT NULL,
    x2            INTEGER NOT NULL,
    y2            INTEGER NOT NULL,
    verdict       TEXT NOT NULL CHECK (verdict IN ('pass', 'repaint')),
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'cancelled')),
    note          TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    cancelled_at  TEXT,
    UNIQUE (plate_no, seq)
);

CREATE INDEX idx_inspections_plate_status
    ON inspections (plate_no, status, seq);

-- 旧版汇总表：只有面积，没有 total/active 计数字段，也没有 ready 标记。
CREATE TABLE plate_areas (
    plate_no             TEXT PRIMARY KEY
                         REFERENCES plates(plate_no) ON DELETE CASCADE,
    pass_area_mm2        INTEGER NOT NULL CHECK (pass_area_mm2 >= 0),
    repaint_area_mm2     INTEGER NOT NULL CHECK (repaint_area_mm2 >= 0),
    uninspected_area_mm2 INTEGER NOT NULL CHECK (uninspected_area_mm2 >= 0),
    total_area_mm2       INTEGER NOT NULL CHECK (total_area_mm2 > 0),
    computed_at          TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _add_order(
    conn: sqlite3.Connection,
    plate_no: str,
    seq: int,
    rect: tuple[int, int, int, int],
    verdict: str,
    status: str = "active",
) -> None:
    x1, y1, x2, y2 = rect
    conn.execute(
        "INSERT INTO inspections "
        "(plate_no, seq, x1, y1, x2, y2, verdict, status, cancelled_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            plate_no, seq, x1, y1, x2, y2, verdict, status,
            "2026-01-01 00:00:00" if status == "cancelled" else None,
        ),
    )


def build_legacy_db(path: str) -> str:
    """写入三块旧库钢板；面积行按旧核算结果手工落库。"""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_SCHEMA)

        # P-OLD-1：100x100。seq1 整板 pass；seq2 [0,0]-[40,40] repaint；
        # seq3 [0,0]-[20,20] pass 但已撤。有效集合 -> pass=8400 repaint=1600。
        conn.execute(
            "INSERT INTO plates (plate_no, length_mm, width_mm) VALUES (?, 100, 100)",
            ("P-OLD-1",),
        )
        _add_order(conn, "P-OLD-1", 1, (0, 0, 100, 100), "pass")
        _add_order(conn, "P-OLD-1", 2, (0, 0, 40, 40), "repaint")
        _add_order(conn, "P-OLD-1", 3, (0, 0, 20, 20), "pass", "cancelled")
        conn.execute(
            "INSERT INTO plate_areas "
            "(plate_no, pass_area_mm2, repaint_area_mm2, uninspected_area_mm2, total_area_mm2) "
            "VALUES (?, 8400, 1600, 0, 10000)",
            ("P-OLD-1",),
        )

        # P-OLD-2：50x50。唯一单 seq1 整板返涂但已撤 -> 整板未检。
        conn.execute(
            "INSERT INTO plates (plate_no, length_mm, width_mm) VALUES (?, 50, 50)",
            ("P-OLD-2",),
        )
        _add_order(conn, "P-OLD-2", 1, (0, 0, 50, 50), "repaint", "cancelled")
        conn.execute(
            "INSERT INTO plate_areas "
            "(plate_no, pass_area_mm2, repaint_area_mm2, uninspected_area_mm2, total_area_mm2) "
            "VALUES (?, 0, 0, 2500, 2500)",
            ("P-OLD-2",),
        )

        # P-FAIL：与 P-OLD-1 同构，专用于补齐故障注入。
        conn.execute(
            "INSERT INTO plates (plate_no, length_mm, width_mm) VALUES (?, 100, 100)",
            ("P-FAIL",),
        )
        _add_order(conn, "P-FAIL", 1, (0, 0, 100, 100), "pass")
        _add_order(conn, "P-FAIL", 2, (0, 0, 40, 40), "repaint")
        _add_order(conn, "P-FAIL", 3, (0, 0, 20, 20), "pass", "cancelled")
        conn.execute(
            "INSERT INTO plate_areas "
            "(plate_no, pass_area_mm2, repaint_area_mm2, uninspected_area_mm2, total_area_mm2) "
            "VALUES (?, 8400, 1600, 0, 10000)",
            ("P-FAIL",),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _raw_counts(path: str, plate_no: str) -> tuple[int, int, int]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT counts_ready, total_order_count, active_order_count "
            "FROM plate_areas WHERE plate_no = ?",
            (plate_no,),
        ).fetchone()
    finally:
        conn.close()


def test_legacy_db_migrates_and_reads_correct_before_backfill(tmp_path) -> None:
    path = build_legacy_db(str(tmp_path / "legacy.db"))

    snapshots = {s["plate_no"]: s for s in service.list_plates(db_path=path)}

    raw = sqlite3.connect(path)
    try:
        cols = {r[1] for r in raw.execute("PRAGMA table_info(plate_areas)")}
    finally:
        raw.close()
    assert {"total_order_count", "active_order_count", "counts_ready"} <= cols

    # 尚未执行补齐：旧行的新计数列仍是 ALTER 默认 0、ready=0。
    assert _raw_counts(path, "P-OLD-1") == (0, 0, 0)

    s1 = snapshots["P-OLD-1"]
    assert s1["inspection_count"] == 3          # 总单数含 1 张已撤
    assert s1["active_inspection_count"] == 2   # 有效单数
    assert s1["total_order_count"] == 3
    assert s1["active_order_count"] == 2
    assert (
        s1["areas"]["pass_area_mm2"],
        s1["areas"]["repaint_area_mm2"],
        s1["areas"]["uninspected_area_mm2"],
    ) == (8400, 1600, 0)
    assert s1["areas"]["total_order_count"] == 3
    assert s1["areas"]["active_order_count"] == 2

    s2 = snapshots["P-OLD-2"]
    assert (s2["inspection_count"], s2["active_inspection_count"]) == (1, 0)
    assert (
        s2["areas"]["pass_area_mm2"],
        s2["areas"]["repaint_area_mm2"],
        s2["areas"]["uninspected_area_mm2"],
    ) == (0, 0, 2500)

    # 单板详情与 /areas 服务层同样兜底正确。
    detail = service.get_plate("P-OLD-1", db_path=path)
    assert detail["inspection_count"] == 3 and detail["active_inspection_count"] == 2
    areas = service.get_areas("P-OLD-2", db_path=path)
    assert areas["total_order_count"] == 1 and areas["active_order_count"] == 0
    assert areas["uninspected_area_mm2"] == 2500


def test_legacy_add_cancel_and_repeated_cancel_self_heal_summary(tmp_path) -> None:
    path = build_legacy_db(str(tmp_path / "legacy2.db"))

    # 旧库上补一张新单 seq4（与 seq2 不重叠的 10x10 返涂区）。
    r = service.add_inspection(
        "P-OLD-1",
        {"seq": 4, "x1": 50, "y1": 50, "x2": 60, "y2": 60, "verdict": "repaint"},
        db_path=path,
    )
    assert r["areas"]["total_order_count"] == 4
    assert r["areas"]["active_order_count"] == 3
    assert (r["areas"]["pass_area_mm2"], r["areas"]["repaint_area_mm2"]) == (8300, 1700)
    assert _raw_counts(path, "P-OLD-1") == (1, 4, 3)

    # 撤掉 seq4：计数与面积一起回到补单前。
    r = service.cancel_inspection("P-OLD-1", 4, db_path=path)
    assert r["changed"] is True
    assert r["areas"]["total_order_count"] == 4
    assert r["areas"]["active_order_count"] == 2
    assert (r["areas"]["pass_area_mm2"], r["areas"]["repaint_area_mm2"],
            r["areas"]["uninspected_area_mm2"]) == (8400, 1600, 0)

    # 重复撤旧库中本就 cancelled 的 seq3：幂等，不多扣有效数。
    r = service.cancel_inspection("P-OLD-1", 3, db_path=path)
    assert r["changed"] is False
    assert r["areas"]["total_order_count"] == 4
    assert r["areas"]["active_order_count"] == 2

    # 再撤 seq1（整板合格单）：active 只剩 seq2 返涂区。
    r = service.cancel_inspection("P-OLD-1", 1, db_path=path)
    assert r["changed"] is True
    assert r["areas"]["total_order_count"] == 4   # 总单数始终含全部撤单
    assert r["areas"]["active_order_count"] == 1
    assert (r["areas"]["pass_area_mm2"], r["areas"]["repaint_area_mm2"],
            r["areas"]["uninspected_area_mm2"]) == (0, 1600, 8400)

    snap = service.get_plate("P-OLD-1", db_path=path)
    assert (snap["inspection_count"], snap["active_inspection_count"]) == (4, 1)
    assert _raw_counts(path, "P-OLD-1") == (1, 4, 1)


def test_backfill_failure_isolated_reads_correct_and_retry_succeeds(tmp_path) -> None:
    path = build_legacy_db(str(tmp_path / "legacy3.db"))
    original = service._recompute_and_store

    def flaky(conn, plate_row):
        if plate_row["plate_no"] == "P-FAIL":
            raise service.AccountingFailed("注入的补齐故障")
        return original(conn, plate_row)

    with patch.object(service, "_recompute_and_store", flaky):
        report = service.backfill_counts(db_path=path)

    assert report["ok"] is False
    assert (report["scanned"], report["backfilled"], report["failed"]) == (3, 2, 1)
    failed_entry = next(p for p in report["plates"] if p["plate_no"] == "P-FAIL")
    assert failed_entry["status"] == "failed"
    assert "注入的补齐故障" in failed_entry["error"]

    # 失败板整板事务回滚：ready 仍为 0、计数列保持默认 0。
    assert _raw_counts(path, "P-FAIL") == (0, 0, 0)
    # 成功板已落库正确计数。
    assert _raw_counts(path, "P-OLD-1") == (1, 3, 2)
    assert _raw_counts(path, "P-OLD-2") == (1, 1, 0)

    # 补齐失败后仍能正确取数（同快照 COUNT 兜底 + 旧面积行）。
    snap = service.get_plate("P-FAIL", db_path=path)
    assert (snap["inspection_count"], snap["active_inspection_count"]) == (3, 2)
    assert (snap["areas"]["pass_area_mm2"], snap["areas"]["repaint_area_mm2"]) == (8400, 1600)
    status = service.backfill_status(db_path=path)
    assert status["pending"] == 1
    assert status["pending_plates"] == ["P-FAIL"]

    # 故障移除后重试：只补齐 P-FAIL，其余就绪板跳过。
    report2 = service.backfill_counts(db_path=path)
    assert report2["ok"] is True
    assert report2["failed"] == 0
    assert report2["backfilled"] == 1
    assert report2["skipped"] == 2

    status2 = service.backfill_status(db_path=path)
    assert status2["pending"] == 0
    assert status2["ready_plates"] == 3
    assert _raw_counts(path, "P-FAIL") == (1, 3, 2)
    snap_f = service.get_plate("P-FAIL", db_path=path)
    assert (snap_f["inspection_count"], snap_f["active_inspection_count"]) == (3, 2)
    assert snap_f["areas"]["total_order_count"] == 3

    # 显式指定板号强制重试同样可用（运维重试入口）。
    report3 = service.backfill_counts(plate_no="P-FAIL", db_path=path)
    assert report3["ok"] is True and report3["backfilled"] == 1

    # 未知板号 -> 404 领域错误。
    with pytest.raises(service.PlateNotFound):
        service.backfill_counts(plate_no="NO-SUCH", db_path=path)


def test_legacy_db_http_list_detail_and_backfill_endpoint(monkeypatch, tmp_path) -> None:
    path = build_legacy_db(str(tmp_path / "legacy_http.db"))
    monkeypatch.setenv("DB_PATH", path)

    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        r = client.get("/plates")
        assert r.status_code == 200, r.text
        by_no = {p["plate_no"]: p for p in r.json()}
        assert by_no["P-OLD-1"]["inspection_count"] == 3
        assert by_no["P-OLD-1"]["active_inspection_count"] == 2
        # 平铺面积字段与嵌套 areas 同源。
        assert by_no["P-OLD-1"]["repaint_area_mm2"] == 1600
        assert by_no["P-OLD-1"]["total_order_count"] == 3

        r = client.get("/plates/P-OLD-2")
        assert r.status_code == 200
        assert r.json()["active_inspection_count"] == 0
        assert r.json()["uninspected_area_mm2"] == 2500

        r = client.get("/plates/P-OLD-1/areas")
        assert r.status_code == 200
        assert r.json()["total_order_count"] == 3
        assert r.json()["active_order_count"] == 2

        r = client.get("/maintenance/backfill")
        assert r.status_code == 200
        assert r.json()["pending"] == 3  # 旧库三块均未就绪

        r = client.post("/maintenance/backfill")
        assert r.status_code == 200, r.text
        report = r.json()
        assert report["ok"] is True and report["failed"] == 0
        assert report["backfilled"] == 3

        r = client.get("/maintenance/backfill")
        assert r.status_code == 200
        assert r.json()["pending"] == 0 and r.json()["ready_plates"] == 3

        # /api 前缀别名与指定板重试。
        r = client.post("/api/maintenance/backfill?plate_no=P-OLD-1")
        assert r.status_code == 200 and r.json()["ok"] is True
