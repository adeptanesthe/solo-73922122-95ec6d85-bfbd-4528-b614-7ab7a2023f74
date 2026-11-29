"""SQLite 连接与建表。

表结构说明
==========
channels：一条双向支付通道按两个有向边存储两行（同一 channel_id）。
  balance_sat       该方向的总余额（初始容量，结算时会被更新；关停后冻结）
  forward_fee_sat   该方向作为出边时，中继节点收取的固定转发费（聪）
  edge_status       active=正常；closing=已受理关停，停接新锁款；closed=关闭交易已生成
payments：一笔付款（可包含多个分片）。
shards：一个分片 = 一条路由上的一次性金额，shard_index 在付款内唯一。
hops：分片上每一跳的锁款，direction 记 "A->B"，状态随分片/付款流转。
channel_closures：每条通道至多一张关停单（重复申请沿用原单）。
  status            requested=等在途办结；closing=关闭交易已生成，等链上确认；
                    confirmed=满 2 确认，返还额可用；重组撤回时退回 closing
  返还额在关闭交易生成时按两端最终余额固定（整数聪），之后不再变化；
  available 只表示该固定返还额当前是否可用（重组不足 2 确认即收回）。

可用余额（逐方向）= 该方向 balance_sat - 该方向在途锁款合计（pending 状态跳）。
关停中/已关闭通道的方向一律不接新锁款（求解器视为不可用边）。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.environ.get("LN_DB_PATH", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "lightning.db"))

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS channels (
    channel_id      TEXT NOT NULL,
    src_node        TEXT NOT NULL,
    dst_node        TEXT NOT NULL,
    balance_sat     INTEGER NOT NULL CHECK (balance_sat >= 0),
    forward_fee_sat INTEGER NOT NULL CHECK (forward_fee_sat >= 0),
    edge_status     TEXT NOT NULL DEFAULT 'active'
                    CHECK (edge_status IN ('active','closing','closed')),
    PRIMARY KEY (channel_id, src_node, dst_node)
);

CREATE TABLE IF NOT EXISTS payments (
    payment_id   TEXT PRIMARY KEY,
    sender       TEXT NOT NULL,
    receiver     TEXT NOT NULL,
    amount_sat   INTEGER NOT NULL,
    total_fee_sat INTEGER NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('pending','settled','failed')),
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS shards (
    shard_id     TEXT PRIMARY KEY,
    payment_id   TEXT NOT NULL REFERENCES payments(payment_id),
    shard_index  INTEGER NOT NULL,
    route        TEXT NOT NULL,           -- JSON: 节点名数组
    deliver_sat  INTEGER NOT NULL,        -- 该分片送达收款方的金额
    fee_sat      INTEGER NOT NULL,        -- 该分片各中继固定费之和
    status       TEXT NOT NULL CHECK (status IN ('pending','ready','failed','released','settled')),
    UNIQUE (payment_id, shard_index)
);

CREATE TABLE IF NOT EXISTS hops (
    hop_id       TEXT PRIMARY KEY,
    payment_id   TEXT NOT NULL REFERENCES payments(payment_id),
    shard_id     TEXT NOT NULL REFERENCES shards(shard_id),
    hop_index    INTEGER NOT NULL,        -- 0 = 第一跳
    src_node     TEXT NOT NULL,
    dst_node     TEXT NOT NULL,
    lock_sat     INTEGER NOT NULL CHECK (lock_sat > 0),
    status       TEXT NOT NULL CHECK (status IN ('pending','settled','released')),
    UNIQUE (shard_id, hop_index)
);

CREATE INDEX IF NOT EXISTS idx_hops_direction ON hops(src_node, dst_node, status);
CREATE INDEX IF NOT EXISTS idx_shards_payment ON shards(payment_id);

CREATE TABLE IF NOT EXISTS channel_closures (
    closure_id        TEXT PRIMARY KEY,
    channel_id        TEXT NOT NULL UNIQUE,
    node_a            TEXT NOT NULL,
    node_b            TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('requested','closing','confirmed')),
    in_flight_count   INTEGER NOT NULL DEFAULT 0,   -- 最近一次核算时该通道上的在途付款数
    close_txid        TEXT UNIQUE,                   -- 唯一关闭交易号（在途清空时生成，未生成时为 NULL）
    finalized_at      TEXT,                          -- 关闭交易生成时间
    return_a_sat      INTEGER,                       -- node_a 固定返还额（最终余额，整数聪）
    return_b_sat      INTEGER,                       -- node_b 固定返还额
    available_a_sat   INTEGER NOT NULL DEFAULT 0,    -- 当前可用返还额（满 2 确认=固定额，否则 0）
    available_b_sat   INTEGER NOT NULL DEFAULT 0,
    tip_height        INTEGER,                       -- 最近回报的合成链头高度
    inclusion_height  INTEGER,                       -- 主链入块高度；未入块为 NULL
    confirmations     INTEGER NOT NULL DEFAULT 0,    -- 最近一次回报核算的确认数
    reported_count    INTEGER NOT NULL DEFAULT 0,    -- 回报次数（重复回报不重复计额）
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """兼容旧库：为早期 channels 表补 edge_status 列。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(channels)").fetchall()}
    if cols and "edge_status" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN edge_status TEXT NOT NULL DEFAULT 'active'")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)


@contextmanager
def transaction(conn: sqlite3.Connection):
    """串行化写事务，避免两笔并发付款同时锁款造成超卖。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
