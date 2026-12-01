"""SQLite 连接与表结构（含旧库幂等迁移 / 计数补齐支持）。

设计要点
--------
* 每个请求/每次 service 调用使用独立连接（FastAPI 同步端点跑在线程池里），
  连接在事务结束后关闭，不跨线程共享。
* 开启 WAL：读 ``plate_areas`` 已核算结果不阻塞写事务；写事务仍由 SQLite
  串行化，配合 ``BEGIN IMMEDIATE`` 保证同板交错提交时后到的事务能看到
  所有已提交变更并据此重算。
* ``busy_timeout`` 让同板/跨板写竞争在 30s 内等待而不是立刻报 locked。
* 检验单与面积、计数在同一个事务里写入，任何一步失败整体回滚。
* ``plate_areas`` 是“每板一行”的汇总表：三类面积 + 总单数（含已撤单）+
  有效单数。日常 ``GET /plates`` 与单板详情只 JOIN 这张汇总表，不再遍历
  ``inspections`` 历史单据。
* 旧版本数据库的 ``plate_areas`` 可能没有计数字段：``init_schema`` 会
  ``ALTER TABLE ADD COLUMN`` 幂等补列（默认 0、``counts_ready=0``），
  之后由 ``service.backfill_counts`` 逐板补齐；补齐前/补齐失败时读路径
  在同一读快照内用 COUNT 兜底，仍能返回正确数据，补齐可随时重试。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Optional

DEFAULT_DB_PATH = os.environ.get("DB_PATH", "coating.db")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS plates (
    plate_no    TEXT PRIMARY KEY,
    length_mm   INTEGER NOT NULL CHECK (length_mm > 0),
    width_mm    INTEGER NOT NULL CHECK (width_mm > 0),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS inspections (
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
    -- 板内检验序号唯一：撤单只是把 status 置为 cancelled，序号永不复用，
    -- 保证“仍有效且序号最大”的排序在审计轨迹上无歧义。
    UNIQUE (plate_no, seq)
);

CREATE INDEX IF NOT EXISTS idx_inspections_plate_status
    ON inspections (plate_no, status, seq);

CREATE TABLE IF NOT EXISTS plate_areas (
    plate_no             TEXT PRIMARY KEY
                         REFERENCES plates(plate_no) ON DELETE CASCADE,
    pass_area_mm2        INTEGER NOT NULL CHECK (pass_area_mm2 >= 0),
    repaint_area_mm2     INTEGER NOT NULL CHECK (repaint_area_mm2 >= 0),
    uninspected_area_mm2 INTEGER NOT NULL CHECK (uninspected_area_mm2 >= 0),
    total_area_mm2       INTEGER NOT NULL CHECK (total_area_mm2 > 0),
    -- 总单数：该板全部检验单（含 status='cancelled'）。
    total_order_count    INTEGER NOT NULL DEFAULT 0 CHECK (total_order_count >= 0),
    -- 有效单数：仅 status='active'；撤单不做增量扣减，一律由状态聚合得到。
    active_order_count   INTEGER NOT NULL DEFAULT 0 CHECK (active_order_count >= 0),
    -- 汇总计数是否已与 inspections 对齐：新库/新代码写入恒为 1；
    -- 旧库 ALTER 补列后为 0，需 backfill 或由一次写事务自愈。
    counts_ready         INTEGER NOT NULL DEFAULT 1 CHECK (counts_ready IN (0, 1)),
    computed_at          TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# 注意：``idx_plate_areas_ready`` 依赖迁移补出的 ``counts_ready`` 列，
# 不能放在 SCHEMA_SQL 里（旧库 executescript 时列还没 ALTER 出来）；
# 它在 ``init_schema`` 完成 migrate_schema 之后再创建。

# 旧库 ``plate_areas`` 可能缺失的列及其补列定义（ADD COLUMN 时不带
# CHECK，避免旧行默认值与约束兼容问题；新库的完整约束见 SCHEMA_SQL）。
_AREA_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("total_order_count", "INTEGER NOT NULL DEFAULT 0"),
    ("active_order_count", "INTEGER NOT NULL DEFAULT 0"),
    ("counts_ready", "INTEGER NOT NULL DEFAULT 0"),
)


def database_path() -> str:
    """运行时读取 ``DB_PATH``，便于测试用 monkeypatch 切换临时库。"""
    return os.environ.get("DB_PATH", DEFAULT_DB_PATH)


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or database_path()
    parent = Path(path).parent
    if str(parent) not in ("", "."):
        parent.mkdir(parents=True, exist_ok=True)

    # timeout 即 sqlite3 的 busy 等待秒数；再显式设置 busy_timeout 双保险。
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL 是数据库文件级持久属性；每次设置无害。
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    init_schema(conn)
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate_schema(conn: sqlite3.Connection) -> list[str]:
    """对已存在的旧表做幂等补列，返回本次实际新增的列名列表。

    只做 ``ALTER TABLE ... ADD COLUMN``，不删除/不改写历史数据；多个连接
    同时迁移时，后到者会遇到 ``duplicate column name``，按已迁移处理。
    """
    added: list[str] = []
    existing = _table_columns(conn, "plate_areas")
    if not existing:
        # 表不存在：SCHEMA_SQL 已按最新定义创建，无需补列。
        return added
    for name, decl in _AREA_ADDED_COLUMNS:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE plate_areas ADD COLUMN {name} {decl}")
            added.append(f"plate_areas.{name}")
        except sqlite3.OperationalError as exc:  # 并发迁移的竞态兜底
            if "duplicate column name" not in str(exc).lower():
                raise
    return added


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    migrate_schema(conn)
    # 依赖 counts_ready 列：新库该列已在 CREATE TABLE 中；旧库刚由
    # migrate_schema 补出。IF NOT EXISTS 使每次连接幂等。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_plate_areas_ready "
        "ON plate_areas (counts_ready)"
    )
