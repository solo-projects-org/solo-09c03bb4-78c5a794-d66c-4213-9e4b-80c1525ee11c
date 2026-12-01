"""业务服务层：所有“写检验单 + 重算面积”都在一个 SQLite 立即事务里完成。

并发策略
--------
* 每次操作开新连接，``BEGIN IMMEDIATE`` 立刻取得写锁：同一板号（乃至同一
  数据库）的交错提交被 SQLite 串行化。
* 事务内先写入/变更检验单，再读取该板全部 active 单重算，最后 upsert
  ``plate_areas``，一起 commit。因此任意时刻读到的面积都与已生效的检验单
  集合一致；核算或写入失败则 rollback，检验单与面积都沿用原数据。
* WAL 下普通 GET 读取已提交的 ``plate_areas`` 不会被写事务阻塞；重算 A 板
  期间 B 板的报检/查询只在极短的写锁上等待（busy_timeout 30s）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from . import accounting
from .db import connect
from .errors import (
    AccountingFailed,
    InspectionNotFound,
    PlateAlreadyExists,
    PlateNotFound,
    SeqConflict,
    ValidationFailed,
)


# --------------------------------------------------------------------------- #
# 行 -> dict
# --------------------------------------------------------------------------- #

def _col(row: sqlite3.Row, name: str, default: Any = None) -> Any:
    """按列名取 Row 值；旧库缺列（迁移前的极端情况）时回退 default。"""
    try:
        return row[name]
    except (IndexError, KeyError):
        return default

def _inspection_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = {
        "id": row["id"],
        "plate_no": row["plate_no"],
        "seq": row["seq"],
        "x1": row["x1"],
        "y1": row["y1"],
        "x2": row["x2"],
        "y2": row["y2"],
        "verdict": row["verdict"],
        "status": row["status"],
        "note": row["note"],
        "created_at": row["created_at"],
        "cancelled_at": row["cancelled_at"],
    }
    # 兼容性别名（规范字段仍是上面的命名）。
    data["sequence"] = data["seq"]
    data["conclusion"] = data["verdict"]
    data["rect"] = {
        "x1": data["x1"], "y1": data["y1"],
        "x2": data["x2"], "y2": data["y2"],
    }
    return data


def _areas_dict(area_row: sqlite3.Row, plate_row: sqlite3.Row) -> dict[str, Any]:
    return _areas_dict_from_values(
        plate_row,
        pass_area_mm2=area_row["pass_area_mm2"],
        repaint_area_mm2=area_row["repaint_area_mm2"],
        uninspected_area_mm2=area_row["uninspected_area_mm2"],
        total_area_mm2=area_row["total_area_mm2"],
        total_order_count=int(_col(area_row, "total_order_count", 0) or 0),
        active_order_count=int(_col(area_row, "active_order_count", 0) or 0),
        computed_at=area_row["computed_at"],
    )


def _areas_dict_from_values(
    plate_row: sqlite3.Row,
    *,
    pass_area_mm2: int,
    repaint_area_mm2: int,
    uninspected_area_mm2: int,
    total_area_mm2: int,
    total_order_count: int,
    active_order_count: int,
    computed_at: Optional[str],
) -> dict[str, Any]:
    data = {
        "plate_no": plate_row["plate_no"],
        "length_mm": plate_row["length_mm"],
        "width_mm": plate_row["width_mm"],
        "total_area_mm2": total_area_mm2,
        "pass_area_mm2": pass_area_mm2,
        "repaint_area_mm2": repaint_area_mm2,
        "uninspected_area_mm2": uninspected_area_mm2,
        # 总单数含已撤单；有效单数仅 active。两者与三类面积同处一行汇总。
        "total_order_count": total_order_count,
        "active_order_count": active_order_count,
        "computed_at": computed_at or datetime.now(timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
    }
    # 常见命名别名，方便不同核对脚本取值。
    data["qualified_area_mm2"] = data["pass_area_mm2"]
    data["pass_area"] = data["pass_area_mm2"]
    data["qualified_area"] = data["pass_area_mm2"]
    data["repaint_area"] = data["repaint_area_mm2"]
    data["rework_area_mm2"] = data["repaint_area_mm2"]
    data["untested_area_mm2"] = data["uninspected_area_mm2"]
    data["uninspected_area"] = data["uninspected_area_mm2"]
    data["untested_area"] = data["uninspected_area_mm2"]
    return data


def _get_plate_row(conn: sqlite3.Connection, plate_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM plates WHERE plate_no = ?", (plate_no,)
    ).fetchone()
    if row is None:
        raise PlateNotFound(plate_no)
    return row


def _get_area_row(conn: sqlite3.Connection, plate_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM plate_areas WHERE plate_no = ?", (plate_no,)
    ).fetchone()
    if row is None:  # 理论上登记时必建；兜底直接现算一次。
        raise PlateNotFound(plate_no)
    return row


def _active_orders(conn: sqlite3.Connection, plate_no: str) -> list[accounting.InspectionAreaInput]:
    rows = conn.execute(
        "SELECT seq, x1, y1, x2, y2, verdict FROM inspections "
        "WHERE plate_no = ? AND status = 'active' ORDER BY seq",
        (plate_no,),
    ).fetchall()
    return [
        accounting.InspectionAreaInput(
            seq=row["seq"],
            rect=accounting.Rectangle(
                row["x1"], row["y1"], row["x2"], row["y2"]
            ),
            verdict=row["verdict"],
        )
        for row in rows
    ]


def _order_counts(conn: sqlite3.Connection, plate_no: str) -> tuple[int, int]:
    """同一事务/快照内聚合 ``(总单数含已撤, 有效单数)``。

    计数永远由 ``inspections.status`` 聚合得到，不做增量加减：
    撤单只改状态，重复撤单天然不会多扣有效数。
    """
    row = conn.execute(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END), 0) AS active "
        "FROM inspections WHERE plate_no = ?",
        (plate_no,),
    ).fetchone()
    return int(row["total"]), int(row["active"])


def _recompute_and_store(
    conn: sqlite3.Connection, plate_row: sqlite3.Row
) -> dict[str, Any]:
    """在当前事务内重算并 upsert 面积+计数，返回 AreasOut 兼容 dict。"""
    plate_no = plate_row["plate_no"]
    orders = _active_orders(conn, plate_no)
    try:
        breakdown = accounting.compute_areas(
            plate_row["length_mm"], plate_row["width_mm"], orders
        )
    except accounting.AccountingError as exc:
        # 交给上层事务回滚；不写任何新面积/计数。
        raise AccountingFailed(f"核算失败，已沿用原数据：{exc}") from exc

    # 计数与面积在同一事务内取自同一份 inspections 状态；
    # len(orders) 应与 active 聚合一致，这里以 SQL 聚合为准（含并发保护下
    # 同一事务读到的快照）。
    total_count, active_count = _order_counts(conn, plate_no)
    if active_count != len(orders):  # 理论上不可能；防御性断言式兜底
        active_count = len(orders)

    conn.execute(
        """
        INSERT INTO plate_areas
            (plate_no, pass_area_mm2, repaint_area_mm2, uninspected_area_mm2,
             total_area_mm2, total_order_count, active_order_count,
             counts_ready, computed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, datetime('now'))
        ON CONFLICT(plate_no) DO UPDATE SET
            pass_area_mm2       = excluded.pass_area_mm2,
            repaint_area_mm2     = excluded.repaint_area_mm2,
            uninspected_area_mm2 = excluded.uninspected_area_mm2,
            total_area_mm2       = excluded.total_area_mm2,
            total_order_count    = excluded.total_order_count,
            active_order_count   = excluded.active_order_count,
            counts_ready         = 1,
            computed_at          = datetime('now')
        """,
        (
            plate_no,
            breakdown.pass_area_mm2,
            breakdown.repaint_area_mm2,
            breakdown.uninspected_area_mm2,
            breakdown.total_area_mm2,
            total_count,
            active_count,
        ),
    )
    area_row = _get_area_row(conn, plate_no)
    return _areas_dict(area_row, plate_row)


def _build_snapshot(conn: sqlite3.Connection, plate_row: sqlite3.Row) -> dict[str, Any]:
    """组装一个板的响应快照（总单数/有效单数/三类面积）。

    调用方必须已在一个事务/读快照内（公开查询用显式 ``BEGIN`` 包住整个
    列表/详情；写路径则处在 ``BEGIN IMMEDIATE`` 写事务中）。这样本函数内
    对 ``plate_areas`` 汇总行与 ``inspections`` 计数的读取都落在**同一个
    已提交快照**上，不会出现“新单数 + 旧返涂面积”的拼接。

    * 汇总行 ``counts_ready=1``（新库或经过新代码写入/补齐）：计数直接取
      汇总列，日常查板不遍历历史单据；
    * ``counts_ready=0``（旧库刚补列、补齐尚未成功/失败）：面积仍取汇总行，
      计数在同一快照内实时聚合兜底，保证补齐失败也能正确取数；
    * 连汇总行都缺失的极旧库：同一快照内现算面积与计数（只读）。
    """
    plate_no = plate_row["plate_no"]
    area_row = conn.execute(
        "SELECT * FROM plate_areas WHERE plate_no = ?", (plate_no,)
    ).fetchone()

    if area_row is not None and int(_col(area_row, "counts_ready", 0) or 0) == 1:
        areas = _areas_dict(area_row, plate_row)
        total_count = int(areas["total_order_count"])
        active_count = int(areas["active_order_count"])
    elif area_row is not None:
        # 旧库计数未就绪：面积用已提交汇总行，计数在同一快照内实时聚合兜底，
        # 并把正确计数写回 areas，保证嵌套 areas 与顶层计数一致。
        areas = _areas_dict(area_row, plate_row)
        total_count, active_count = _order_counts(conn, plate_no)
        areas["total_order_count"] = total_count
        areas["active_order_count"] = active_count
    else:
        # 极旧库没有 plate_areas 行：在同一快照内按当前有效单现算（只读）。
        orders = _active_orders(conn, plate_no)
        try:
            breakdown = accounting.compute_areas(
                plate_row["length_mm"], plate_row["width_mm"], orders
            )
        except accounting.AccountingError as exc:
            raise AccountingFailed(f"核算失败，无法生成板快照：{exc}") from exc
        total_count, active_count = _order_counts(conn, plate_no)
        areas = _areas_dict_from_values(
            plate_row,
            pass_area_mm2=breakdown.pass_area_mm2,
            repaint_area_mm2=breakdown.repaint_area_mm2,
            uninspected_area_mm2=breakdown.uninspected_area_mm2,
            total_area_mm2=breakdown.total_area_mm2,
            total_order_count=total_count,
            active_order_count=active_count,
            computed_at=None,
        )

    return {
        "plate_no": plate_no,
        "length_mm": plate_row["length_mm"],
        "width_mm": plate_row["width_mm"],
        "created_at": plate_row["created_at"],
        "updated_at": plate_row["updated_at"],
        # 规范字段：inspection_count=总单数（含已撤），
        # active_inspection_count=有效单数；另给语义化别名。
        "inspection_count": total_count,
        "active_inspection_count": active_count,
        "total_order_count": total_count,
        "active_order_count": active_count,
        "areas": areas,
    }


# 向后兼容旧的私有函数名（语义已升级为“在调用方事务/快照内组装”）。
_plate_snapshot = _build_snapshot


def _read_snapshot(
    db_path: Optional[str], plate_no: Optional[str]
) -> list[dict[str, Any]]:
    """在单个读事务/快照内读取全部（或单板）快照。

    WAL 下显式 ``BEGIN`` 的只读事务不会阻塞写事务；事务只覆盖几条短查询，
    清单读取期间检验员仍可补单/撤单。
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        try:
            if plate_no is None:
                plate_rows = conn.execute(
                    "SELECT * FROM plates ORDER BY created_at, plate_no"
                ).fetchall()
            else:
                plate_rows = conn.execute(
                    "SELECT * FROM plates WHERE plate_no = ?", (plate_no,)
                ).fetchall()
                if not plate_rows:
                    raise PlateNotFound(plate_no)
            snapshots = [_build_snapshot(conn, row) for row in plate_rows]
            conn.execute("COMMIT")
            return snapshots
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


def _run_write(db_path: Optional[str], fn) -> Any:
    """开连接、立即事务、执行 fn(conn)，成功提交、异常回滚并关闭。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = fn(conn)
        conn.commit()
        return result
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 钢板登记 / 查询
# --------------------------------------------------------------------------- #

def register_plate(
    plate_no: str,
    length_mm: int,
    width_mm: int,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    def work(conn: sqlite3.Connection) -> dict[str, Any]:
        existing = conn.execute(
            "SELECT 1 FROM plates WHERE plate_no = ?", (plate_no,)
        ).fetchone()
        if existing is not None:
            raise PlateAlreadyExists(plate_no)

        conn.execute(
            "INSERT INTO plates (plate_no, length_mm, width_mm) VALUES (?, ?, ?)",
            (plate_no, length_mm, width_mm),
        )
        plate_row = _get_plate_row(conn, plate_no)
        # 没有任何检验单：整板都是未检面积。与登记同一事务生效。
        _recompute_and_store(conn, plate_row)
        return _build_snapshot(conn, plate_row)

    return _run_write(db_path, work)


def list_plates(db_path: Optional[str] = None) -> list[dict[str, Any]]:
    """全部钢板的汇总快照；整个列表在单个读事务/同一快照内组装。"""
    return _read_snapshot(db_path, None)


def get_plate(plate_no: str, db_path: Optional[str] = None) -> dict[str, Any]:
    """单板详情：总单数/有效单数/三类面积取自同一已提交快照。"""
    snapshots = _read_snapshot(db_path, plate_no)
    return snapshots[0]


def get_areas(plate_no: str, db_path: Optional[str] = None) -> dict[str, Any]:
    # 复用同一快照组装：旧库未补齐时面积取汇总行、计数同快照兜底。
    return _read_snapshot(db_path, plate_no)[0]["areas"]


# --------------------------------------------------------------------------- #
# 检验单：补录 / 撤单 / 查询 / 重算
# --------------------------------------------------------------------------- #

def add_inspection(
    plate_no: str,
    payload: dict[str, Any],
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """补录一张检验单并立刻重算面积；单与面积同事务生效。"""
    seq = payload["seq"]
    rect = accounting.Rectangle(
        payload["x1"], payload["y1"], payload["x2"], payload["y2"]
    )
    verdict = payload["verdict"]
    note = payload.get("note")

    def work(conn: sqlite3.Connection) -> dict[str, Any]:
        plate_row = _get_plate_row(conn, plate_no)  # 未知板 -> 404 并回滚
        try:
            accounting.validate_rectangle(
                plate_row["length_mm"], plate_row["width_mm"], rect
            )
        except accounting.AccountingError as exc:
            raise ValidationFailed(str(exc)) from exc

        try:
            cursor = conn.execute(
                """
                INSERT INTO inspections
                    (plate_no, seq, x1, y1, x2, y2, verdict, note, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')
                """,
                (plate_no, seq, rect.x1, rect.y1, rect.x2, rect.y2, verdict, note),
            )
        except sqlite3.IntegrityError as exc:
            # UNIQUE(plate_no, seq) 冲突（含并发下的竞态）。
            raise SeqConflict(plate_no, seq) from exc

        inspection_id = cursor.lastrowid
        areas = _recompute_and_store(conn, plate_row)
        inspection_row = conn.execute(
            "SELECT * FROM inspections WHERE id = ?", (inspection_id,)
        ).fetchone()
        return {
            "inspection": _inspection_dict(inspection_row),
            "areas": areas,
            "changed": True,
        }

    return _run_write(db_path, work)


def cancel_inspection(
    plate_no: str,
    seq: int,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """撤单（软删除：status='cancelled'）并重算。重复撤单幂等返回当前状态。"""

    def work(conn: sqlite3.Connection) -> dict[str, Any]:
        plate_row = _get_plate_row(conn, plate_no)
        row = conn.execute(
            "SELECT * FROM inspections WHERE plate_no = ? AND seq = ?",
            (plate_no, seq),
        ).fetchone()
        if row is None:
            raise InspectionNotFound(plate_no, seq)

        if row["status"] == "cancelled":
            # 重复撤单幂等：不做任何写操作、不重复扣减；在当前事务快照内
            # 返回与查询路径一致的汇总（旧库未补齐时计数走兜底聚合）。
            areas = _build_snapshot(conn, plate_row)["areas"]
            return {
                "inspection": _inspection_dict(row),
                "areas": areas,
                "changed": False,
            }

        conn.execute(
            "UPDATE inspections SET status = 'cancelled', "
            "cancelled_at = datetime('now') WHERE id = ?",
            (row["id"],),
        )
        # 撤单后重算：被撤单若曾是重叠处最大序号，较早判定自然恢复。
        areas = _recompute_and_store(conn, plate_row)
        updated = conn.execute(
            "SELECT * FROM inspections WHERE id = ?", (row["id"],)
        ).fetchone()
        return {
            "inspection": _inspection_dict(updated),
            "areas": areas,
            "changed": True,
        }

    return _run_write(db_path, work)


def recalculate(plate_no: str, db_path: Optional[str] = None) -> dict[str, Any]:
    """按当前全部有效单强制重算并落库（幂等）。"""

    def work(conn: sqlite3.Connection) -> dict[str, Any]:
        plate_row = _get_plate_row(conn, plate_no)
        return _recompute_and_store(conn, plate_row)

    return _run_write(db_path, work)


# --------------------------------------------------------------------------- #
# 旧库计数补齐 / 重试
# --------------------------------------------------------------------------- #

def backfill_status(db_path: Optional[str] = None) -> dict[str, Any]:
    """汇总补齐进度：总板数、计数已就绪板数、待补齐板号列表。"""
    conn = connect(db_path)
    try:
        total_plates = conn.execute(
            "SELECT COUNT(*) AS c FROM plates"
        ).fetchone()["c"]
        ready = conn.execute(
            "SELECT COUNT(*) AS c FROM plate_areas WHERE counts_ready = 1"
        ).fetchone()["c"]
        pending_rows = conn.execute(
            "SELECT p.plate_no AS plate_no FROM plates p "
            "LEFT JOIN plate_areas a ON a.plate_no = p.plate_no "
            "WHERE a.plate_no IS NULL OR COALESCE(a.counts_ready, 0) = 0 "
            "ORDER BY p.created_at, p.plate_no"
        ).fetchall()
        return {
            "total_plates": int(total_plates),
            "ready_plates": int(ready),
            "pending": len(pending_rows),
            "pending_plates": [row["plate_no"] for row in pending_rows],
        }
    finally:
        conn.close()


def backfill_counts(
    plate_no: Optional[str] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """旧库计数补齐（可重复执行、可失败重试）。

    * 启动时 ``connect`` 已完成幂等补列；本函数逐板在**独立的
      ``BEGIN IMMEDIATE`` 事务**内把三类面积 + 总/有效计数与
      ``inspections`` 对齐，并置 ``counts_ready=1``。
    * 不传 ``plate_no`` 时只处理待补齐板（无汇总行或 ``counts_ready=0``）；
      显式传 ``plate_no`` 时强制重对齐该板（用于失败后重试）。
    * 单板失败只回滚该板并记录到报告，不影响其他板，也不影响在线查询与
      补撤：读路径对未就绪板用同一快照 COUNT 兜底，写路径会在同一事务内
      自愈该板汇总。
    """
    conn = connect(db_path)
    report: dict[str, Any] = {
        "ok": True,
        "plate_no": plate_no,
        "scanned": 0,
        "backfilled": 0,
        "skipped": 0,
        "failed": 0,
        "plates": [],
    }
    try:
        if plate_no is not None:
            plate_rows = conn.execute(
                "SELECT * FROM plates WHERE plate_no = ?", (plate_no,)
            ).fetchall()
            if not plate_rows:
                raise PlateNotFound(plate_no)
        else:
            plate_rows = conn.execute(
                "SELECT * FROM plates ORDER BY created_at, plate_no"
            ).fetchall()

        for plate_row in plate_rows:
            pn = plate_row["plate_no"]
            entry: dict[str, Any] = {"plate_no": pn}
            report["scanned"] += 1
            try:
                conn.execute("BEGIN IMMEDIATE")
                area_row = conn.execute(
                    "SELECT counts_ready FROM plate_areas WHERE plate_no = ?",
                    (pn,),
                ).fetchone()
                already_ready = (
                    area_row is not None
                    and int(_col(area_row, "counts_ready", 0) or 0) == 1
                )
                if already_ready and plate_no is None:
                    conn.execute("COMMIT")
                    report["skipped"] += 1
                    entry["status"] = "ready"
                else:
                    # 复用统一的“重算面积 + 聚合计数 + upsert”逻辑，
                    # 成功后 counts_ready=1，与单据变更走完全相同的生效路径。
                    _recompute_and_store(conn, plate_row)
                    conn.execute("COMMIT")
                    report["backfilled"] += 1
                    entry["status"] = "backfilled"
            except Exception as exc:  # 单板隔离：记录后继续处理其余板
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                report["failed"] += 1
                report["ok"] = False
                entry["status"] = "failed"
                entry["error"] = f"{type(exc).__name__}: {exc}"
            report["plates"].append(entry)
        return report
    finally:
        conn.close()


def list_inspections(
    plate_no: str,
    include_cancelled: bool = True,
    status: Optional[str] = None,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        _get_plate_row(conn, plate_no)
        sql = "SELECT * FROM inspections WHERE plate_no = ?"
        params: list[Any] = [plate_no]
        if status in ("active", "cancelled"):
            sql += " AND status = ?"
            params.append(status)
        elif not include_cancelled:
            sql += " AND status = 'active'"
        sql += " ORDER BY seq ASC, id ASC"
        rows = conn.execute(sql, params).fetchall()
        return [_inspection_dict(row) for row in rows]
    finally:
        conn.close()


def get_inspection(
    plate_no: str, seq: int, db_path: Optional[str] = None
) -> dict[str, Any]:
    conn = connect(db_path)
    try:
        _get_plate_row(conn, plate_no)
        row = conn.execute(
            "SELECT * FROM inspections WHERE plate_no = ? AND seq = ?",
            (plate_no, seq),
        ).fetchone()
        if row is None:
            raise InspectionNotFound(plate_no, seq)
        return _inspection_dict(row)
    finally:
        conn.close()
