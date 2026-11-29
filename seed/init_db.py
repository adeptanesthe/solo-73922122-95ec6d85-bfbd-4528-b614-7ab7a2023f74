"""写入合成通道：双向余额与逐方向固定转发费（整数聪），幂等。

拓扑（5 条支付通道，10 个有向边）：

    S ====ch_sa==== A ----ch_ab---- B ====ch_bd==== D
    |                              |
    +============ch_sb============+

    S->D 可选路由：
      r0: S-A-B-D  (3 跳)
      r1: S-B-D    (2 跳)
      r2: S-A-D    (2 跳，通道 ch_ad)

双向余额（两方向容量独立，转发费按出边收）：
  ch_sa: S->A 45/费1,  A->S 30/费1
  ch_sb: S->B 20/费2,  B->S 15/费2
  ch_ab: A->B 25/费1,  B->A 20/费1
  ch_bd: B->D 30/费2,  D->B 30/费2
  ch_ad: A->D 15/费3,  D->A 15/费3
"""
from __future__ import annotations

import sqlite3

from app.db import get_connection, init_schema

# (channel_id, src, dst, balance_sat, forward_fee_sat) —— 每个通道写两个方向
CHANNELS = [
    ("ch_sa", "S", "A", 45, 1),
    ("ch_sa", "A", "S", 30, 1),
    ("ch_sb", "S", "B", 20, 2),
    ("ch_sb", "B", "S", 15, 2),
    ("ch_ab", "A", "B", 25, 1),
    ("ch_ab", "B", "A", 20, 1),
    ("ch_bd", "B", "D", 30, 2),
    ("ch_bd", "D", "B", 30, 2),
    ("ch_ad", "A", "D", 15, 3),
    ("ch_ad", "D", "A", 15, 3),
]


def seed_channels(conn: sqlite3.Connection) -> None:
    existing = conn.execute("SELECT COUNT(*) AS c FROM channels").fetchone()["c"]
    if existing:
        print(f"channels already seeded ({existing} directed edges), skip")
        return
    conn.executemany(
        "INSERT INTO channels(channel_id, src_node, dst_node, balance_sat, forward_fee_sat) VALUES (?,?,?,?,?)",
        CHANNELS,
    )
    print(f"seeded {len(CHANNELS)} directed edges ({len(CHANNELS)//2} channels)")


def main() -> None:
    conn = get_connection()
    try:
        init_schema(conn)
        seed_channels(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
