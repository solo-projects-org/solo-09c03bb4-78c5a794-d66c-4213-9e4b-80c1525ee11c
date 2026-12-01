"""FastAPI 应用：钢板涂层复检核算 API。

启动（本地）::

    uvicorn app.main:app --host 0.0.0.0 --port 8000

容器内由 Dockerfile / docker-compose 启动。交互式文档：/docs。

路由同时挂在根路径与 ``/api`` 前缀下（例如 ``/plates`` 与
``/api/plates`` 等价），方便不同核对脚本对接。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import service
from .errors import ApiError
from .schemas import (
    AreasOut,
    InspectionCreate,
    InspectionOut,
    InspectionResultOut,
    PlateCreate,
    PlateOut,
)

app = FastAPI(
    title="钢板涂层复检核算 API",
    version="1.0.0",
    description=(
        "按板号登记钢板长宽；补录板内唯一序号的矩形检验单（整数毫米坐标，"
        "结论 pass=合格 / repaint=返涂）或撤单。重叠区域采用仍有效且序号"
        "最大的检验单（与到达顺序无关）。按板号读取已核算的合格 / 返涂 / "
        "未检面积。检验单与面积在同一 SQLite 事务内生效，核算失败整体回滚。"
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _flatten_areas(result: dict) -> dict:
    """把 ``areas`` 内的面积字段平铺到响应顶层（嵌套结构同时保留）。"""
    areas = result.get("areas")
    if isinstance(areas, dict):
        return {**result, **areas}
    return result


def _flatten_plate(snapshot: dict) -> dict:
    areas = snapshot.get("areas")
    if isinstance(areas, dict):
        return {**snapshot, **areas}
    return snapshot

api_router = APIRouter()


@app.exception_handler(ApiError)
async def api_error_handler(_request, exc: ApiError) -> JSONResponse:
    # 同时给出 detail（FastAPI 生态惯例）与结构化 error。
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.message,
            "error": {"code": exc.code, "message": exc.message},
        },
    )


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "coating-accounting-api",
        "version": app.version,
        "docs": "/docs",
        "health": "/health",
        "endpoints": [
            "POST /plates",
            "GET  /plates",
            "GET  /plates/{plate_no}",
            "GET  /plates/{plate_no}/areas",
            "POST /plates/{plate_no}/recalculate",
            "POST /plates/{plate_no}/inspections",
            "GET  /plates/{plate_no}/inspections",
            "GET  /plates/{plate_no}/inspections/{seq}",
            "POST /plates/{plate_no}/inspections/{seq}/cancel",
            "DELETE /plates/{plate_no}/inspections/{seq}",
            "GET  /maintenance/backfill",
            "POST /maintenance/backfill[?plate_no=...]",
        ],
        "api_prefix_alias": "/api",
    }


@api_router.get("/health", tags=["meta"])
def health() -> dict:
    from .db import connect

    conn = connect()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "service": "coating-accounting-api"}


# --------------------------------------------------------------------------- #
# 钢板
# --------------------------------------------------------------------------- #

@api_router.post("/plates", response_model=PlateOut, status_code=201, tags=["plates"])
def create_plate(body: PlateCreate) -> dict:
    return _flatten_plate(service.register_plate(body.plate_no, body.length_mm, body.width_mm))


@api_router.get("/plates", response_model=list[PlateOut], tags=["plates"])
def list_plates() -> list[dict]:
    return [_flatten_plate(item) for item in service.list_plates()]


@api_router.get("/plates/{plate_no}", response_model=PlateOut, tags=["plates"])
def get_plate(plate_no: str) -> dict:
    return _flatten_plate(service.get_plate(plate_no))


@api_router.get("/plates/{plate_no}/areas", response_model=AreasOut, tags=["areas"])
def get_areas(plate_no: str) -> dict:
    return service.get_areas(plate_no)


@api_router.post(
    "/plates/{plate_no}/recalculate", response_model=AreasOut, tags=["areas"]
)
def recalculate(plate_no: str) -> dict:
    return service.recalculate(plate_no)


# --------------------------------------------------------------------------- #
# 检验单
# --------------------------------------------------------------------------- #

@api_router.post(
    "/plates/{plate_no}/inspections",
    response_model=InspectionResultOut,
    status_code=201,
    tags=["inspections"],
)
def create_inspection(plate_no: str, body: InspectionCreate) -> dict:
    return _flatten_areas(service.add_inspection(plate_no, body.model_dump()))


@api_router.get(
    "/plates/{plate_no}/inspections",
    response_model=list[InspectionOut],
    tags=["inspections"],
)
def list_inspections(
    plate_no: str,
    include_cancelled: bool = Query(default=True, description="是否包含已撤单"),
    status: Optional[str] = Query(
        default=None, pattern="^(active|cancelled)$", description="按状态过滤"
    ),
) -> list[dict]:
    return service.list_inspections(
        plate_no, include_cancelled=include_cancelled, status=status
    )


@api_router.get(
    "/plates/{plate_no}/inspections/{seq}",
    response_model=InspectionOut,
    tags=["inspections"],
)
def get_inspection(plate_no: str, seq: int) -> dict:
    return service.get_inspection(plate_no, seq)


@api_router.post(
    "/plates/{plate_no}/inspections/{seq}/cancel",
    response_model=InspectionResultOut,
    tags=["inspections"],
)
def cancel_inspection(plate_no: str, seq: int) -> dict:
    return _flatten_areas(service.cancel_inspection(plate_no, seq))


@api_router.delete(
    "/plates/{plate_no}/inspections/{seq}",
    response_model=InspectionResultOut,
    tags=["inspections"],
)
def delete_inspection(plate_no: str, seq: int) -> dict:
    """撤单的 REST 风格别名：等价于 POST .../cancel（软撤单，保留记录）。"""
    return _flatten_areas(service.cancel_inspection(plate_no, seq))


# --------------------------------------------------------------------------- #
# 旧库计数补齐 / 重试（维护接口）
# --------------------------------------------------------------------------- #

@api_router.get("/maintenance/backfill", tags=["maintenance"])
def backfill_status() -> dict:
    """旧库计数补齐进度：就绪板数与待补齐板号。"""
    return service.backfill_status()


@api_router.post("/maintenance/backfill", tags=["maintenance"])
def run_backfill(plate_no: Optional[str] = Query(default=None)) -> dict:
    """逐板补齐总/有效计数与面积汇总；单板失败隔离，可重复调用重试。

    不传 ``plate_no`` 补齐所有待补齐板；传 ``?plate_no=P-001`` 强制重对齐
    指定板（例如该板上次补齐失败后的重试）。报告中 ``ok=false`` 表示至少
    一块板失败，失败板仍可被查询（读路径同快照 COUNT 兜底）且可再次重试。
    """
    return service.backfill_counts(plate_no=plate_no)


# 同一套路由同时暴露在根路径与 /api 前缀下。
app.include_router(api_router)
app.include_router(api_router, prefix="/api")
