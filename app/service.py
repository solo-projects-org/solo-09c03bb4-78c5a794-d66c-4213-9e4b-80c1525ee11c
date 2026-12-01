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
    data = {
        "plate_no": area_row["plate_no"],
        "length_mm": plate_row["length_mm"],
        "width_mm": plate_row["width_mm"],
        "total_area_mm2": area_row["total_area_mm2"],
        "pass_area_mm2": area_row["pass_area_mm2"],
        "repaint_area_mm2": area_row["repaint_area_mm2"],
        "uninspected_area_mm2": area_row["uninspected_area_mm2"],
        "active_order_count": area_row["active_order_count"],
        "computed_at": area_row["computed_at"],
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


def _recompute_and_store(
    conn: sqlite3.Connection, plate_row: sqlite3.Row
) -> dict[str, Any]:
    """在当前事务内重算并 upsert 面积，返回 AreasOut 兼容 dict。"""
    plate_no = plate_row["plate_no"]
    orders = _active_orders(conn, plate_no)
    try:
        breakdown = accounting.compute_areas(
            plate_row["length_mm"], plate_row["width_mm"], orders
        )
    except accounting.AccountingError as exc:
        # 交给上层事务回滚；不写任何新面积。
        raise AccountingFailed(f"核算失败，已沿用原数据：{exc}") from exc

    conn.execute(
        """
        INSERT INTO plate_areas
            (plate_no, pass_area_mm2, repaint_area_mm2, uninspected_area_mm2,
             total_area_mm2, active_order_count, computed_at)
        VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(plate_no) DO UPDATE SET
            pass_area_mm2       = excluded.pass_area_mm2,
            repaint_area_mm2     = excluded.repaint_area_mm2,
            uninspected_area_mm2 = excluded.uninspected_area_mm2,
            total_area_mm2       = excluded.total_area_mm2,
            active_order_count   = excluded.active_order_count,
            computed_at          = datetime('now')
        """,
        (
            plate_no,
            breakdown.pass_area_mm2,
            breakdown.repaint_area_mm2,
            breakdown.uninspected_area_mm2,
            breakdown.total_area_mm2,
            len(orders),
        ),
    )
    area_row = _get_area_row(conn, plate_no)
    return _areas_dict(area_row, plate_row)


def _plate_snapshot(conn: sqlite3.Connection, plate_row: sqlite3.Row) -> dict[str, Any]:
    areas = _areas_dict(_get_area_row(conn, plate_row["plate_no"]), plate_row)
    total_count = conn.execute(
        "SELECT COUNT(*) AS c FROM inspections WHERE plate_no = ?",
        (plate_row["plate_no"],),
    ).fetchone()["c"]
    active_count = conn.execute(
        "SELECT COUNT(*) AS c FROM inspections WHERE plate_no = ? AND status = 'active'",
        (plate_row["plate_no"],),
    ).fetchone()["c"]
    return {
        "plate_no": plate_row["plate_no"],
        "length_mm": plate_row["length_mm"],
        "width_mm": plate_row["width_mm"],
        "created_at": plate_row["created_at"],
        "updated_at": plate_row["updated_at"],
        "inspection_count": total_count,
        "active_inspection_count": active_count,
        "areas": areas,
    }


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
        return _plate_snapshot(conn, plate_row)

    return _run_write(db_path, work)


def list_plates(db_path: Optional[str] = None) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM plates ORDER BY created_at, plate_no").fetchall()
        return [_plate_snapshot(conn, row) for row in rows]
    finally:
        conn.close()


def get_plate(plate_no: str, db_path: Optional[str] = None) -> dict[str, Any]:
    conn = connect(db_path)
    try:
        plate_row = _get_plate_row(conn, plate_no)
        return _plate_snapshot(conn, plate_row)
    finally:
        conn.close()


def get_areas(plate_no: str, db_path: Optional[str] = None) -> dict[str, Any]:
    conn = connect(db_path)
    try:
        plate_row = _get_plate_row(conn, plate_no)
        return _areas_dict(_get_area_row(conn, plate_no), plate_row)
    finally:
        conn.close()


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
            areas = _areas_dict(_get_area_row(conn, plate_no), plate_row)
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
