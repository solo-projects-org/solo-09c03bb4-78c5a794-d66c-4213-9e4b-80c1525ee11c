"""请求/响应模型。

规范字段（README 与 /docs 以此为准）：

* 登记钢板：``{"plate_no": "P-001", "length_mm": 1200, "width_mm": 600}``
* 补录检验单：
  ``{"seq": 1, "x1": 0, "y1": 0, "x2": 1200, "y2": 600, "verdict": "pass"}``

为了方便不同调用方，入站解析同时接受常见别名（``sequence``、
``conclusion``/``结论``、嵌套 ``rect``、``x/y/width/height`` 等），
规范响应始终使用下文定义的字段名。
"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .accounting import VERDICT_PASS, VERDICT_REPAINT

_PASS_WORDS = {
    "pass", "passed", "passing", "qualified", "qualify", "accepted", "accept",
    "ok", "okay", "good", "success", "successful",
    "合格", "通过", "验收合格", "检验合格", "符合要求",
}
_REPAINT_WORDS = {
    "repaint", "repainted", "repainting", "re-paint", "re-painted",
    "recoat", "recoated", "re-coat", "rework", "reworked",
    "fail", "failed", "failure", "unqualified", "reject", "rejected",
    "返涂", "返工", "补涂", "重涂", "不合格", "需返涂", "需要返涂", "涂层不合格",
}


def normalize_verdict(raw: Any) -> str:
    """把中英文各种写法归一为 ``pass`` / ``repaint``。"""
    if raw is None:
        raise ValueError("缺少结论字段 verdict（pass=合格，repaint=返涂）")
    if isinstance(raw, bool):
        raise ValueError(f"结论不能是布尔值 {raw!r}")
    text = str(raw).strip().lower()
    compact = text.replace(" ", "").replace("-", "").replace("_", "")
    if text in _PASS_WORDS or compact in {w.replace(" ", "").replace("-", "").replace("_", "") for w in _PASS_WORDS}:
        return VERDICT_PASS
    if text in _REPAINT_WORDS or compact in {w.replace(" ", "").replace("-", "").replace("_", "") for w in _REPAINT_WORDS}:
        return VERDICT_REPAINT
    raise ValueError(
        f"无法识别的结论 {raw!r}；请使用 'pass'（合格）或 'repaint'（返涂）"
    )


def _case_insensitive_get(d: dict[str, Any], names: tuple[str, ...]) -> Any:
    lower_map = {str(k).strip().lower(): k for k in d}
    for name in names:
        key = lower_map.get(name.lower())
        if key is not None:
            return d[key]
    return None


_PLATE_NO_NAMES = ("plate_no", "plate-number", "plateno", "plate", "plate_id", "plateid", "板号", "钢板号", "钢板编号")
_LENGTH_NAMES = ("length_mm", "length-mm", "length", "len", "l", "plate_length", "长度", "板长", "钢板长度")
_WIDTH_NAMES = ("width_mm", "width-mm", "width", "w", "plate_width", "宽度", "板宽", "钢板宽度")

_SEQ_NAMES = ("seq", "sequence", "seq_no", "seqno", "seq_num", "sequence_no",
              "inspection_seq", "inspection_seq_no", "inspection_no", "inspection_id",
              "order_seq", "序号", "检验序号", "检验单号", "检验顺序号")
_VERDICT_NAMES = ("verdict", "conclusion", "result", "decision", "judgement",
                  "judgment", "inspection_result", "state", "status_verdict",
                  "结论", "判定", "检验结论", "检验结果", "验收结论")
_X1_NAMES = ("x1", "x_min", "xmin", "x0", "left", "x_start", "xstart",
             "x起点", "起始x", "x最小", "左上角x")
_Y1_NAMES = ("y1", "y_min", "ymin", "y0", "top", "y_start", "ystart",
             "y起点", "起始y", "y最小", "左上角y")
_X2_NAMES = ("x2", "x_max", "xmax", "x3", "right", "x_end", "xend",
             "x终点", "终止x", "x最大", "右下角x")
_Y2_NAMES = ("y2", "y_max", "ymax", "y3", "bottom", "y_end", "yend",
             "y终点", "终止y", "y最大", "右下角y")
_RECT_NAMES = ("rect", "rectangle", "range", "region", "bounds", "box",
               "area_rect", "rect_region", "coordinates", "rectangle_range",
               "矩形", "矩形范围", "范围", "区域", "坐标范围")
_WIDTH_SIZE_NAMES = ("width", "w", "size_width", "dx", "宽度", "宽")
_HEIGHT_SIZE_NAMES = ("height", "h", "size_height", "dy", "高度", "高")
_X_ORIGIN_NAMES = ("x", "x_origin", "origin_x", "x坐标", "x坐标(mm)")
_Y_ORIGIN_NAMES = ("y", "y_origin", "origin_y", "y坐标", "y坐标(mm)")


class PlateCreate(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    plate_no: str = Field(min_length=1, max_length=64)
    length_mm: int = Field(gt=0, le=10_000_000)
    width_mm: int = Field(gt=0, le=10_000_000)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if out.get("plate_no") is None:
            value = _case_insensitive_get(out, _PLATE_NO_NAMES)
            if value is not None:
                out["plate_no"] = value
        if out.get("length_mm") is None:
            value = _case_insensitive_get(out, _LENGTH_NAMES)
            if value is not None:
                out["length_mm"] = value
        if out.get("width_mm") is None:
            value = _case_insensitive_get(out, _WIDTH_NAMES)
            if value is not None:
                out["width_mm"] = value
        return out

    @field_validator("plate_no")
    @classmethod
    def _strip_plate_no(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("plate_no 不能为空")
        return value


class InspectionCreate(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    seq: int = Field(ge=1, le=10_000_000)
    x1: int
    y1: int
    x2: int
    y2: int
    verdict: str
    note: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)

        if out.get("seq") is None:
            value = _case_insensitive_get(out, _SEQ_NAMES)
            if value is not None:
                out["seq"] = value

        if out.get("verdict") is None:
            value = _case_insensitive_get(out, _VERDICT_NAMES)
            if value is not None:
                out["verdict"] = value

        # 嵌套矩形：{"rect": {"x1":..,"y1":..,"x2":..,"y2":..}} 或
        # {"range": {"x":..,"y":..,"width":..,"height":..}} 等。
        nested: Optional[dict[str, Any]] = None
        for name in _RECT_NAMES:
            value = _case_insensitive_get(out, (name,))
            if isinstance(value, dict):
                nested = value
                break

        def coord(top_names: tuple[str, ...], nested_names: tuple[str, ...]) -> Any:
            value = _case_insensitive_get(out, top_names)
            if value is not None:
                return value
            if nested is not None:
                return _case_insensitive_get(nested, nested_names)
            return None

        x1 = coord(_X1_NAMES, _X1_NAMES + _X_ORIGIN_NAMES)
        y1 = coord(_Y1_NAMES, _Y1_NAMES + _Y_ORIGIN_NAMES)
        x2 = coord(_X2_NAMES, _X2_NAMES)
        y2 = coord(_Y2_NAMES, _Y2_NAMES)

        # x/y + width/height 风格（顶层或嵌套）：x2 = x1 + width。
        if x2 is None and x1 is not None:
            size = _case_insensitive_get(out, _WIDTH_SIZE_NAMES)
            if size is None and nested is not None:
                size = _case_insensitive_get(nested, _WIDTH_SIZE_NAMES)
            if size is not None:
                x2 = _as_int(size) + _as_int(x1)
        if y2 is None and y1 is not None:
            size = _case_insensitive_get(out, _HEIGHT_SIZE_NAMES)
            if size is None and nested is not None:
                size = _case_insensitive_get(nested, _HEIGHT_SIZE_NAMES)
            if size is not None:
                y2 = _as_int(size) + _as_int(y1)

        if x1 is not None:
            out["x1"] = x1
        if y1 is not None:
            out["y1"] = y1
        if x2 is not None:
            out["x2"] = x2
        if y2 is not None:
            out["y2"] = y2
        return out

    @field_validator("verdict")
    @classmethod
    def _normalize_verdict_value(cls, value: str) -> str:
        return normalize_verdict(value)

    @model_validator(mode="after")
    def _check_non_degenerate(self) -> "InspectionCreate":
        if self.x2 <= self.x1 or self.y2 <= self.y1:
            raise ValueError(
                f"矩形必须是非退化区间：x2>x1 且 y2>y1，"
                f"收到 x=[{self.x1},{self.x2}] y=[{self.y1},{self.y2}]"
            )
        return self


def _as_int(value: Any) -> int:
    """把宽高别名值转成 int（pydantic 之后还会再校验类型）。"""
    if isinstance(value, bool):
        raise ValueError("坐标不能是布尔值")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"坐标必须是整数毫米，收到 {value!r}")
        return int(value)
    return int(str(value).strip())


class AreasOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    plate_no: str
    length_mm: int
    width_mm: int
    total_area_mm2: int
    pass_area_mm2: int
    repaint_area_mm2: int
    uninspected_area_mm2: int
    # 总单数（含已撤单）与有效单数（active），与三类面积同属一行汇总。
    total_order_count: int = 0
    active_order_count: int
    computed_at: str


class InspectionOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    plate_no: str
    seq: int
    x1: int
    y1: int
    x2: int
    y2: int
    verdict: str
    status: str
    note: Optional[str] = None
    created_at: str
    cancelled_at: Optional[str] = None


class InspectionResultOut(BaseModel):
    # extra=allow：端点会把 areas 的字段同时平铺到响应顶层，
    # 方便直接读取 r.json()["pass_area_mm2"] 的调用方；嵌套 areas 仍规范提供。
    model_config = ConfigDict(extra="allow")

    inspection: InspectionOut
    areas: AreasOut
    changed: bool = True


class PlateOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    plate_no: str
    length_mm: int
    width_mm: int
    created_at: str
    updated_at: str
    # 总单数（含已撤单）/ 有效单数；与 areas 内同名字段一致。
    inspection_count: int
    active_inspection_count: int
    total_order_count: int = 0
    active_order_count: int = 0
    areas: AreasOut
