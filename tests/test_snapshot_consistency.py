"""GET /plates 与单板详情的“同一已提交状态”一致性回归。

核心不变量：一次响应里每块板的总单数、有效单数与三类面积必须来自同一
SQLite 快照——即 ``inspection_count == areas.total_order_count``、
``active_inspection_count == areas.active_order_count``，且三块面积之和
恒等于板面积。旧实现先读 ``plate_areas`` 再分两条 COUNT 读计数（autocommit
下每条语句各自一个快照），交错写入时会拼出“新计数 + 旧面积/旧计数列”；
本测试用持续读写交错压力把这类拼接暴露为断言失败。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from app import service
from app.accounting import InspectionAreaInput, Rectangle, compute_areas


def _assert_snapshot_consistent(snap: dict, length: int, width: int) -> None:
    areas = snap["areas"]
    assert snap["inspection_count"] == areas["total_order_count"], (
        f"总单数与汇总列不一致: top={snap['inspection_count']} "
        f"summary={areas['total_order_count']} plate={snap['plate_no']}"
    )
    assert snap["active_inspection_count"] == areas["active_order_count"], (
        f"有效单数与汇总列不一致: top={snap['active_inspection_count']} "
        f"summary={areas['active_order_count']} plate={snap['plate_no']}"
    )
    assert snap["inspection_count"] >= snap["active_inspection_count"] >= 0
    triple = (
        areas["pass_area_mm2"],
        areas["repaint_area_mm2"],
        areas["uninspected_area_mm2"],
    )
    assert sum(triple) == length * width
    assert areas["total_area_mm2"] == length * width


def _order(seq: int, x1, y1, x2, y2, verdict: str) -> dict:
    return {
        "seq": seq, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
        "verdict": verdict,
    }


def test_list_and_detail_counts_and_areas_are_one_snapshot(db_path) -> None:
    plate = "P-SNAP"
    length, width = 100, 100
    service.register_plate(plate, length, width, db_path=db_path)
    service.add_inspection(plate, _order(1, 0, 0, 100, 100, "pass"), db_path=db_path)
    service.add_inspection(plate, _order(2, 0, 0, 40, 40, "repaint"), db_path=db_path)
    service.add_inspection(plate, _order(3, 0, 0, 20, 20, "pass"), db_path=db_path)
    service.cancel_inspection(plate, 3, db_path=db_path)  # 总 3 / 有效 2

    listing = service.list_plates(db_path=db_path)
    assert len(listing) == 1
    _assert_snapshot_consistent(listing[0], length, width)
    assert listing[0]["inspection_count"] == 3
    assert listing[0]["active_inspection_count"] == 2

    detail = service.get_plate(plate, db_path=db_path)
    _assert_snapshot_consistent(detail, length, width)
    # 列表与详情是同一已提交状态的同值快照。
    assert (
        detail["inspection_count"],
        detail["active_inspection_count"],
        detail["areas"]["pass_area_mm2"],
        detail["areas"]["repaint_area_mm2"],
    ) == (3, 2, 8400, 1600)

    areas = service.get_areas(plate, db_path=db_path)
    assert areas["total_order_count"] == 3
    assert areas["active_order_count"] == 2


def test_read_write_interleaving_never_returns_mixed_snapshot(db_path) -> None:
    plate = "P-RACE-SNAP"
    length, width = 120, 90
    service.register_plate(plate, length, width, db_path=db_path)

    # 预载 seq 1..8。
    preloaded = [
        _order(1, 0, 0, 120, 90, "pass"),
        _order(2, 10, 10, 50, 50, "repaint"),
        _order(3, 20, 20, 80, 70, "pass"),
        _order(4, 0, 0, 30, 30, "repaint"),
        _order(5, 60, 0, 120, 40, "repaint"),
        _order(6, 0, 60, 40, 90, "pass"),
        _order(7, 70, 50, 110, 85, "repaint"),
        _order(8, 40, 30, 90, 60, "pass"),
    ]
    for order in preloaded:
        service.add_inspection(plate, order, db_path=db_path)

    stop = threading.Event()
    violations: list[str] = []
    read_count = 0
    count_lock = threading.Lock()

    def reader() -> None:
        nonlocal read_count
        while not stop.is_set():
            try:
                for snap in service.list_plates(db_path=db_path):
                    try:
                        _assert_snapshot_consistent(snap, length, width)
                    except AssertionError as exc:
                        violations.append(f"list[{snap.get('plate_no')}] {exc}")
                detail = service.get_plate(plate, db_path=db_path)
                _assert_snapshot_consistent(detail, length, width)
            except Exception as exc:  # noqa: BLE001 - 记录任何读路径异常
                violations.append(f"reader-exc {type(exc).__name__}: {exc}")
            with count_lock:
                read_count += 1

    readers = [threading.Thread(target=reader, name=f"snap-reader-{i}", daemon=True)
               for i in range(6)]
    for thread in readers:
        thread.start()

    try:
        # 第一批：24 张唯一序号单并发补录（Barrier 让 24 个任务同时进入）。
        batch_a = [
            _order(100 + i, (i * 7) % 100, (i * 5) % 70,
                   min(length, ((i * 7) % 100) + 12),
                   min(width, ((i * 5) % 70) + 10),
                   "repaint" if i % 2 else "pass")
            for i in range(24)
        ]
        barrier_a = threading.Barrier(len(batch_a))

        def add_a(order: dict) -> None:
            barrier_a.wait(timeout=15)
            service.add_inspection(plate, order, db_path=db_path)

        with ThreadPoolExecutor(max_workers=len(batch_a)) as pool:
            list(pool.map(add_a, batch_a))

        # 撤单风暴：撤掉预载 1..8 与第一批中的 100..111（各一次）。
        cancel_seqs = list(range(1, 9)) + [100 + i for i in range(12)]

        def cancel(seq: int) -> None:
            try:
                service.cancel_inspection(plate, seq, db_path=db_path)
            except Exception as exc:  # noqa: BLE001
                violations.append(f"cancel-{seq} {type(exc).__name__}: {exc}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(cancel, cancel_seqs))

        # 第二批补单 seq 200..211。
        batch_b = [
            _order(200 + i, (i * 11) % 100, (i * 3) % 70,
                   min(length, ((i * 11) % 100) + 8),
                   min(width, ((i * 3) % 70) + 8),
                   "pass" if i % 3 else "repaint")
            for i in range(12)
        ]
        barrier_b = threading.Barrier(len(batch_b))

        def add_b(order: dict) -> None:
            barrier_b.wait(timeout=15)
            service.add_inspection(plate, order, db_path=db_path)

        with ThreadPoolExecutor(max_workers=len(batch_b)) as pool:
            list(pool.map(add_b, batch_b))
    finally:
        stop.set()
        for thread in readers:
            thread.join(timeout=15)

    assert not violations, "快照一致性违规:\n" + "\n".join(violations[:10])
    assert read_count > 100, f"读取轮次过少: {read_count}"

    # 终态：计数与单据表完全对齐，面积等于独立核算结果。
    all_orders = service.list_inspections(plate, include_cancelled=True, db_path=db_path)
    active_orders = service.list_inspections(plate, include_cancelled=False, db_path=db_path)
    snap = service.get_plate(plate, db_path=db_path)
    assert snap["inspection_count"] == len(all_orders)
    assert snap["active_inspection_count"] == len(active_orders)
    assert snap["inspection_count"] == 44          # 8 + 24 + 12
    assert snap["active_inspection_count"] == 24   # 撤 8 张预载 + 12 张第一批

    inputs = [
        InspectionAreaInput(
            seq=o["seq"],
            rect=Rectangle(o["x1"], o["y1"], o["x2"], o["y2"]),
            verdict=o["verdict"],
        )
        for o in active_orders
    ]
    expected = compute_areas(length, width, inputs)
    got = (
        snap["areas"]["pass_area_mm2"],
        snap["areas"]["repaint_area_mm2"],
        snap["areas"]["uninspected_area_mm2"],
    )
    assert got == (expected.pass_area_mm2, expected.repaint_area_mm2,
                   expected.uninspected_area_mm2)
