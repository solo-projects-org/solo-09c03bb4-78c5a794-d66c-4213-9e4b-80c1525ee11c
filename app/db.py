"""SQLite 连接与表结构。

设计要点
--------
* 每个请求/每次 service 调用使用独立连接（FastAPI 同步端点跑在线程池里），
  连接在事务结束后关闭，不跨线程共享。
* 开启 WAL：读 ``plate_areas`` 已核算结果不阻塞写事务；写事务仍由 SQLite
  串行化，配合 ``BEGIN IMMEDIATE`` 保证同板交错提交时后到的事务能看到
  所有已提交变更并据此重算。
* ``busy_timeout`` 让同板/跨板写竞争在 30s 内等待而不是立刻报 locked。
* 检验单与面积在同一个事务里写入，任何一步失败整体回滚。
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
    active_order_count   INTEGER NOT NULL DEFAULT 0 CHECK (active_order_count >= 0),
    computed_at          TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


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


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
