"""SQLite 连接与建表。

表结构说明
==========
channels：一条双向支付通道按两个有向边存储两行（同一 channel_id）。
  balance_sat       该方向的总余额（初始容量，结算时会被更新）
  forward_fee_sat   该方向作为出边时，中继节点收取的固定转发费（聪）
payments：一笔付款（可包含多个分片）。
shards：一个分片 = 一条路由上的一次性金额，shard_index 在付款内唯一。
hops：分片上每一跳的锁款，direction 记 "A->B"，状态随分片/付款流转。

可用余额（逐方向）= 该方向 balance_sat - 该方向在途锁款合计（pending 状态跳）。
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
"""


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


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
