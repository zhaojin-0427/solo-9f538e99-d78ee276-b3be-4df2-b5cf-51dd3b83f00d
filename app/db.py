"""SQLite 连接与建表。

设计要点：
- 单文件 SQLite，WAL 模式；写事务统一用 ``BEGIN IMMEDIATE`` 串行化。
- 所有业务写操作都在 service 层的进程内写锁 + 立即事务中完成，
  保证“全部确认后一次性原子交接”以及并发重报不会重复出单。
"""
from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import config

# 进程内写锁：uvicorn 同步端点运行在线程池中，用它把关键写区段串行化。
WRITE_LOCK = threading.RLock()

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS households (
    household_no TEXT PRIMARY KEY,          -- 户编号，如 H01
    name         TEXT NOT NULL,              -- 户名称/称呼，如“小车家”
    created_at   TEXT NOT NULL
);

-- 每户恰好带来一件玩具：household_no 上的 UNIQUE 约束保证一户一件。
CREATE TABLE IF NOT EXISTS toys (
    toy_no                 TEXT PRIMARY KEY,-- 玩具编号，如 T01
    name                   TEXT NOT NULL,    -- 玩具名称，如“小车”
    household_no           TEXT NOT NULL UNIQUE REFERENCES households(household_no),
    wanted_toy_no          TEXT NOT NULL,    -- 愿收的玩具编号
    owner_household_no     TEXT NOT NULL REFERENCES households(household_no), -- 当前持有人
    status                 TEXT NOT NULL DEFAULT 'available',
        -- available：可参加新征询；held：被某个锁定型征询暂留；exchanged：已随办妥的交接换走
    held_by_inquiry_no     TEXT,            -- 暂留它的征询号
    exchanged_by_inquiry_no TEXT,            -- 把它换走的征询号
    registered_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inquiries (
    inquiry_no             TEXT PRIMARY KEY,-- 征询号，如 XQ-0001
    seq                    INTEGER NOT NULL UNIQUE, -- 自增序号，用于生成可读征询号/交接单号
    initiator_household_no TEXT NOT NULL REFERENCES households(household_no),
    reserve_locks          INTEGER NOT NULL,-- 1=暂留本组玩具(锁定)；0=允许本组玩具参加其他征询(共享)
    status                 TEXT NOT NULL,   -- confirming | completed | failed
    cycle_size             INTEGER NOT NULL,
    reason                 TEXT,            -- 失败原因（拒绝/玩具被别组换走/校验不通过）
    note                   TEXT,            -- 发起人备注
    created_at             TEXT NOT NULL,
    finished_at            TEXT
);

-- 征询参与者即闭环快照：创建征询时把“入账时”的顺序与意愿固化下来，
-- 交接时以这份快照为准并回查玩具当前状态。
CREATE TABLE IF NOT EXISTS inquiry_participants (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    inquiry_no       TEXT NOT NULL REFERENCES inquiries(inquiry_no) ON DELETE CASCADE,
    position         INTEGER NOT NULL,      -- 闭环顺序：0=发起人带来的玩具，其后沿愿收链
    household_no     TEXT NOT NULL REFERENCES households(household_no),
    household_name   TEXT NOT NULL,
    toy_no           TEXT NOT NULL,
    toy_name         TEXT NOT NULL,
    wanted_toy_no    TEXT NOT NULL,         -- 该户愿收编号（= 闭环下一个节点的 toy_no）
    receives_toy_no  TEXT NOT NULL,         -- 本闭环中实际将收到的玩具编号
    confirm_status   TEXT NOT NULL DEFAULT 'pending', -- pending | confirmed | rejected
    confirm_note     TEXT,
    confirmed_at     TEXT,
    UNIQUE (inquiry_no, position),
    UNIQUE (inquiry_no, household_no)       -- 同户在同一征询中只有一条确认记录 => 重报幂等
);

CREATE TABLE IF NOT EXISTS handover_orders (
    order_no     TEXT PRIMARY KEY,          -- 交接单号，如 JD-0001
    inquiry_no   TEXT NOT NULL UNIQUE REFERENCES inquiries(inquiry_no), -- 一个征询最多一张交接单
    cycle_size   INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handover_items (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no              TEXT NOT NULL REFERENCES handover_orders(order_no) ON DELETE CASCADE,
    step                  INTEGER NOT NULL, -- 交接顺序（先满足发起人）
    giver_household_no    TEXT NOT NULL,
    giver_household_name  TEXT NOT NULL,
    toy_no                TEXT NOT NULL,    -- 交出的玩具
    toy_name              TEXT NOT NULL,
    receiver_household_no TEXT NOT NULL,    -- 收下这件玩具的户
    receiver_household_name TEXT NOT NULL,
    received_toy_no       TEXT NOT NULL,    -- 接收户愿收的玩具（即本行 toy_no）
    UNIQUE (order_no, step)
);

CREATE INDEX IF NOT EXISTS idx_toys_status ON toys(status);
CREATE INDEX IF NOT EXISTS idx_toys_wanted ON toys(wanted_toy_no);
CREATE INDEX IF NOT EXISTS idx_ip_inquiry ON inquiry_participants(inquiry_no);
CREATE INDEX IF NOT EXISTS idx_ho_inquiry ON handover_orders(inquiry_no);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def ensure_data_dir() -> None:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)


def connect() -> sqlite3.Connection:
    """打开一个新连接（Row 工厂 + 外键）。调用方负责关闭。"""
    ensure_data_dir()
    conn = sqlite3.connect(config.DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db() -> None:
    """建表（幂等）。"""
    with connect() as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()


@contextmanager
def session() -> Iterator[sqlite3.Connection]:
    """请求级连接上下文。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def immediate_tx() -> Iterator[sqlite3.Connection]:
    """在进程写锁内开启 ``BEGIN IMMEDIATE`` 事务的上下文。

    用法::

        with WRITE_LOCK, immediate_tx() as conn:
            ...
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
