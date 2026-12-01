"""核算核心算法测试：优先级、迟到排序、撤单恢复、随机对拍暴力网格。"""

from __future__ import annotations

import random

import pytest

from app.accounting import (
    AccountingError,
    InspectionAreaInput,
    Rectangle,
    compute_areas,
)


def order(seq: int, x1, y1, x2, y2, verdict: str) -> InspectionAreaInput:
    return InspectionAreaInput(
        seq=seq, rect=Rectangle(x1, y1, x2, y2), verdict=verdict
    )


def brute_force(length: int, width: int, orders: list[InspectionAreaInput]):
    pa = ra = ui = 0
    for x in range(length):
        for y in range(width):
            winner = None
            for o in orders:
                r = o.rect
                if r.x1 <= x and x + 1 <= r.x2 and r.y1 <= y and y + 1 <= r.y2:
                    if winner is None or o.seq > winner.seq:
                        winner = o
            if winner is None:
                ui += 1
            elif winner.verdict == "pass":
                pa += 1
            else:
                ra += 1
    return pa, ra, ui


def test_empty_plate_all_uninspected():
    bd = compute_areas(100, 50, [])
    assert (bd.pass_area_mm2, bd.repaint_area_mm2, bd.uninspected_area_mm2) == (0, 0, 5000)
    assert bd.total_area_mm2 == 5000


def test_full_plate_pass_and_repaint():
    assert compute_areas(10, 10, [order(1, 0, 0, 10, 10, "pass")]).as_dict() == {
        "pass_area_mm2": 100, "repaint_area_mm2": 0,
        "uninspected_area_mm2": 0, "total_area_mm2": 100,
    }
    bd = compute_areas(10, 10, [order(1, 0, 0, 10, 10, "repaint")])
    assert (bd.pass_area_mm2, bd.repaint_area_mm2) == (0, 100)


def test_max_seq_wins_overlap_regardless_of_list_order():
    # seq1 整板合格；seq2 局部返涂 300x200=60000。
    low = order(1, 0, 0, 1000, 500, "pass")
    high = order(2, 100, 100, 400, 300, "repaint")
    expected = (440_000, 60_000, 0)
    assert (compute_areas(1000, 500, [low, high]).pass_area_mm2,
            compute_areas(1000, 500, [low, high]).repaint_area_mm2,
            compute_areas(1000, 500, [low, high]).uninspected_area_mm2) == expected
    # 到达/列表顺序反过来（迟到的高序号先出现在输入里）结果必须相同。
    bd = compute_areas(1000, 500, [high, low])
    assert (bd.pass_area_mm2, bd.repaint_area_mm2, bd.uninspected_area_mm2) == expected


def test_late_backfilled_higher_seq_reorders_by_seq():
    # 先到 seq5 返涂整块；后补录 seq1 合格整块（低序号不能覆盖）。
    first_arrived = order(5, 0, 0, 100, 100, "repaint")
    late_low = order(1, 0, 0, 100, 100, "pass")
    bd = compute_areas(100, 100, [first_arrived, late_low])
    assert (bd.pass_area_mm2, bd.repaint_area_mm2) == (0, 10_000)

    # 后补录的高序号 seq9 合格 -> 整板变合格。
    late_high = order(9, 0, 0, 100, 100, "pass")
    bd2 = compute_areas(100, 100, [first_arrived, late_low, late_high])
    assert (bd2.pass_area_mm2, bd2.repaint_area_mm2) == (10_000, 0)


def test_cancel_removing_winner_restores_earlier_verdict():
    seq1 = order(1, 0, 0, 1000, 500, "pass")
    seq2 = order(2, 100, 100, 400, 300, "repaint")
    seq3 = order(3, 0, 0, 200, 200, "pass")
    # 三张共存：seq3 抢走重叠 10000，返涂剩 50000。
    bd = compute_areas(1000, 500, [seq1, seq2, seq3])
    assert (bd.pass_area_mm2, bd.repaint_area_mm2) == (450_000, 50_000)
    # 撤掉 seq3（从有效集合移除）-> 恢复 seq2 的 60000 返涂。
    bd = compute_areas(1000, 500, [seq1, seq2])
    assert (bd.pass_area_mm2, bd.repaint_area_mm2) == (440_000, 60_000)
    # 再撤 seq2 -> 恢复 seq1 整板合格。
    bd = compute_areas(1000, 500, [seq1])
    assert (bd.pass_area_mm2, bd.repaint_area_mm2) == (500_000, 0)


@pytest.mark.parametrize("seed", range(30))
def test_random_rects_match_brute_force_oracle(seed):
    rnd = random.Random(seed)
    length = rnd.randint(10, 60)
    width = rnd.randint(10, 60)
    n = rnd.randint(0, 25)
    orders = []
    for seq in range(1, n + 1):
        x1 = rnd.randint(0, length - 2)
        y1 = rnd.randint(0, width - 2)
        x2 = rnd.randint(x1 + 1, length)
        y2 = rnd.randint(y1 + 1, width)
        orders.append(order(seq, x1, y1, x2, y2,
                            rnd.choice(["pass", "repaint"])))
    rnd.shuffle(orders)
    bd = compute_areas(length, width, orders)
    expected = brute_force(length, width, orders)
    assert (bd.pass_area_mm2, bd.repaint_area_mm2,
            bd.uninspected_area_mm2) == expected
    assert bd.total_area_mm2 == length * width


def test_invalid_rectangles_raise():
    with pytest.raises(AccountingError):
        compute_areas(10, 10, [order(1, 0, 0, 11, 10, "pass")])  # 越界
    with pytest.raises(AccountingError):
        compute_areas(10, 10, [order(1, 5, 0, 5, 10, "pass")])   # 零宽
    with pytest.raises(AccountingError):
        compute_areas(10, 10, [order(1, 0, 10, 10, 5, "pass")])  # y 倒置
    with pytest.raises(AccountingError):
        compute_areas(0, 10, [])
