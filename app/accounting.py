"""钢板涂层面积核算（纯函数，不依赖数据库 / Web 框架，便于单测与复核）。

规则
----
* 坐标单位为整数毫米，原点取钢板一角，矩形范围为半开区间
  ``[x1, x2) × [y1, y2)``（边界线本身面积为 0，开闭不影响结果）。
* 每张检验单给出板内唯一的检验序号 ``seq`` 与结论 ``pass``（合格）/
  ``repaint``（返涂）。
* 同一位置被多张**仍有效**（active）检验单覆盖时，采用 ``seq`` 最大的
  那张单的结论。核算只按序号排序，与补录到达先后无关——迟到的高序号单
  同样按序号“插队”生效。
* 没有任何有效单覆盖的区域记为未检（uninspected）。

实现：把所有矩形边界（含钢板 0 与长宽）做坐标压缩，得到若干原子格；
每个原子格内部不存在任何矩形边界，因此只需找出覆盖该格的最大序号单，
格面积 ``dx * dy`` 整体归入其结论。整数毫米坐标保证所有面积均为整数。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

VERDICT_PASS = "pass"
VERDICT_REPAINT = "repaint"
VALID_VERDICTS = (VERDICT_PASS, VERDICT_REPAINT)


class AccountingError(ValueError):
    """核算无法进行（坐标非法、结论未知、分区面积不平）。"""


@dataclass(frozen=True, slots=True)
class Rectangle:
    x1: int
    y1: int
    x2: int
    y2: int

    def covers_cell(self, xa: int, xb: int, ya: int, yb: int) -> bool:
        """原子格 ``[xa, xb) × [ya, yb)`` 是否被本矩形完整覆盖。"""
        return self.x1 <= xa and xb <= self.x2 and self.y1 <= ya and yb <= self.y2

    @property
    def area_mm2(self) -> int:
        return (self.x2 - self.x1) * (self.y2 - self.y1)


@dataclass(frozen=True, slots=True)
class InspectionAreaInput:
    seq: int
    rect: Rectangle
    verdict: str


@dataclass(frozen=True, slots=True)
class AreaBreakdown:
    pass_area_mm2: int
    repaint_area_mm2: int
    uninspected_area_mm2: int

    @property
    def total_area_mm2(self) -> int:
        return (
            self.pass_area_mm2
            + self.repaint_area_mm2
            + self.uninspected_area_mm2
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "pass_area_mm2": self.pass_area_mm2,
            "repaint_area_mm2": self.repaint_area_mm2,
            "uninspected_area_mm2": self.uninspected_area_mm2,
            "total_area_mm2": self.total_area_mm2,
        }


def validate_rectangle(length_mm: int, width_mm: int, rect: Rectangle) -> None:
    """校验矩形是板内的非退化整数矩形；非法时抛 :class:`AccountingError`。"""
    if (
        not isinstance(length_mm, int)
        or isinstance(length_mm, bool)
        or not isinstance(width_mm, int)
        or isinstance(width_mm, bool)
        or length_mm <= 0
        or width_mm <= 0
    ):
        raise AccountingError(f"钢板长宽必须为正整数毫米，收到 {length_mm!r}×{width_mm!r}")
    coords = (rect.x1, rect.y1, rect.x2, rect.y2)
    if any(not isinstance(c, int) or isinstance(c, bool) for c in coords):
        raise AccountingError(f"矩形坐标必须全部为整数毫米，收到 {coords!r}")
    if rect.x2 <= rect.x1 or rect.y2 <= rect.y1:
        raise AccountingError(
            f"矩形必须满足 x2>x1 且 y2>y1，收到 "
            f"x=[{rect.x1},{rect.x2}] y=[{rect.y1},{rect.y2}]"
        )
    if rect.x1 < 0 or rect.y1 < 0 or rect.x2 > length_mm or rect.y2 > width_mm:
        raise AccountingError(
            f"矩形超出钢板范围：板 {length_mm}×{width_mm}，"
            f"矩形 x=[{rect.x1},{rect.x2}] y=[{rect.y1},{rect.y2}]"
        )


def compute_areas(
    length_mm: int,
    width_mm: int,
    orders: Sequence[InspectionAreaInput],
) -> AreaBreakdown:
    """按“仍有效 + 序号最大优先”核算三块面积（平方毫米，整数）。"""
    if length_mm <= 0 or width_mm <= 0:
        raise AccountingError("钢板长宽必须为正整数")

    x_coords: set[int] = {0, length_mm}
    y_coords: set[int] = {0, width_mm}
    for order in orders:
        validate_rectangle(length_mm, width_mm, order.rect)
        if order.verdict not in VALID_VERDICTS:
            raise AccountingError(f"未知结论 {order.verdict!r}，应为 {VALID_VERDICTS}")
        x_coords.add(order.rect.x1)
        x_coords.add(order.rect.x2)
        y_coords.add(order.rect.y1)
        y_coords.add(order.rect.y2)

    xs = sorted(x_coords)
    ys = sorted(y_coords)

    pass_area = 0
    repaint_area = 0
    uninspected_area = 0

    for i in range(len(xs) - 1):
        xa, xb = xs[i], xs[i + 1]
        dx = xb - xa
        if dx <= 0:
            continue
        for j in range(len(ys) - 1):
            ya, yb = ys[j], ys[j + 1]
            dy = yb - ya
            if dy <= 0:
                continue
            cell_area = dx * dy

            winner: InspectionAreaInput | None = None
            for order in orders:
                if order.rect.covers_cell(xa, xb, ya, yb):
                    # 序号板内唯一；严格大于即可，取到的就是最大序号。
                    if winner is None or order.seq > winner.seq:
                        winner = order

            if winner is None:
                uninspected_area += cell_area
            elif winner.verdict == VERDICT_PASS:
                pass_area += cell_area
            else:
                repaint_area += cell_area

    breakdown = AreaBreakdown(pass_area, repaint_area, uninspected_area)
    if breakdown.total_area_mm2 != length_mm * width_mm:
        # 坐标压缩划分理应恰好铺满整板；不相等说明核算逻辑被破坏，宁可失败。
        raise AccountingError(
            f"核算面积不平：合计 {breakdown.total_area_mm2} != 板面积 "
            f"{length_mm * width_mm}"
        )
    return breakdown
