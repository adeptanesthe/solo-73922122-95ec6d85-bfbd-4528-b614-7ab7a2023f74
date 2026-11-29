"""数据库编排：读取可用余额、落锁、就绪结算、失败释放。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Dict, List, Tuple

from . import closures, solver
from .db import transaction
from .models import PaymentIn, ReportIn

Direction = Tuple[str, str]


class PaymentError(Exception):
    """4xx 业务错误。"""


class NotFound(PaymentError):
    """404。"""


class Conflict(PaymentError):
    """409：无解或状态冲突。"""


# ---------- 通道读取 ----------

def _load_channel_state(conn: sqlite3.Connection):
    rows = conn.execute(
        "SELECT channel_id, src_node, dst_node, balance_sat, forward_fee_sat, edge_status "
        "FROM channels"
    ).fetchall()
    if not rows:
        raise Conflict("数据库中没有任何通道，请先执行 seed 初始化")
    fee: Dict[Direction, int] = {}
    balance: Dict[Direction, int] = {}
    meta = {}
    statuses: Dict[Direction, str] = {}
    for r in rows:
        d = (r["src_node"], r["dst_node"])
        fee[d] = r["forward_fee_sat"]
        balance[d] = r["balance_sat"]
        meta[d] = r["channel_id"]
        statuses[d] = r["edge_status"]
    # 逐方向在途锁款（仅 pending 的跳计入）
    locks: Dict[Direction, int] = {}
    for r in conn.execute(
        "SELECT src_node, dst_node, SUM(lock_sat) AS s FROM hops WHERE status='pending' GROUP BY src_node, dst_node"
    ):
        locks[(r["src_node"], r["dst_node"])] = r["s"]
    available = {d: balance[d] - locks.get(d, 0) for d in balance}
    return fee, balance, available, meta, statuses


def list_channels(conn: sqlite3.Connection) -> List[dict]:
    fee, balance, available, meta, statuses = _load_channel_state(conn)
    out = []
    for (u, v), bal in balance.items():
        out.append(
            {
                "channel_id": meta[(u, v)],
                "direction": f"{u}->{v}",
                "src_node": u,
                "dst_node": v,
                "balance_sat": bal,
                "locked_sat": bal - available[(u, v)],
                "available_sat": available[(u, v)],
                "forward_fee_sat": fee[(u, v)],
                "edge_status": statuses[(u, v)],
            }
        )
    out.sort(key=lambda x: x["direction"])
    return out


# ---------- 付款创建（锁款） ----------

def _validate(payment: PaymentIn) -> List[List[str]]:
    routes = []
    for r in payment.routes:
        nodes = r.nodes
        if nodes[0] != payment.sender or nodes[-1] != payment.receiver:
            raise PaymentError(f"路由 {nodes} 的起终点必须与付款 sender/receiver 一致")
        routes.append(nodes)
    return routes


def create_payment(conn: sqlite3.Connection, payment: PaymentIn) -> dict:
    routes = _validate(payment)

    with transaction(conn):
        fee, balance, available, _meta, _statuses = _load_channel_state(conn)
        # 已受理关停/已关闭通道的双向边不接新锁款，其余候选路由照常参与拆付
        blocked = closures.blocked_directions(conn)
        # 锁款时的可用余额求解；无解直接抛错，本事务不写任何数据
        try:
            plan = solver.solve(routes, payment.amount_sat, available, fee, blocked)
        except solver.RouteError as e:
            raise PaymentError(str(e))
        except solver.NoSolutionError as e:
            raise Conflict(str(e))

        payment_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO payments(payment_id, sender, receiver, amount_sat, total_fee_sat, status) "
            "VALUES (?,?,?,?,?, 'pending')",
            (payment_id, payment.sender, payment.receiver, payment.amount_sat, plan.total_fee_sat),
        )
        for idx, shard in enumerate(plan.shards):
            shard_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO shards(shard_id, payment_id, shard_index, route, deliver_sat, fee_sat, status) "
                "VALUES (?,?,?,?,?,?,'pending')",
                (shard_id, payment_id, idx, json.dumps(list(shard.route)),
                 shard.deliver_sat, shard.fee_sat),
            )
            for h, lock in enumerate(shard.edge_locks):
                conn.execute(
                    "INSERT INTO hops(hop_id, payment_id, shard_id, hop_index, src_node, dst_node, lock_sat, status) "
                    "VALUES (?,?,?,?,?,?,?,'pending')",
                    (uuid.uuid4().hex, payment_id, shard_id, h, lock.src_node, lock.dst_node, lock.lock_sat),
                )

    return get_payment(conn, payment_id)


# ---------- 分片就绪/失败回报 ----------

def _get_shard(conn: sqlite3.Connection, shard_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM shards WHERE shard_id=?", (shard_id,)).fetchone()
    if row is None:
        raise NotFound(f"分片 {shard_id} 不存在")
    return row


def report_shard(conn: sqlite3.Connection, report: ReportIn) -> dict:
    with transaction(conn):
        shard = _get_shard(conn, report.shard_id)
        payment_id = shard["payment_id"]
        payment = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()

        if payment["status"] != "pending" or shard["status"] != "pending":
            raise Conflict(
                f"分片当前状态 {shard['status']} / 付款状态 {payment['status']}，不再接受回报"
            )

        if report.result == "failed":
            # 任一失败：释放本笔全部锁款，整笔结束
            conn.execute("UPDATE hops SET status='released' WHERE payment_id=? AND status='pending'",
                         (payment_id,))
            conn.execute("UPDATE shards SET status='released' WHERE payment_id=? AND status IN ('pending','ready')",
                         (payment_id,))
            conn.execute("UPDATE shards SET status='failed' WHERE shard_id=?", (report.shard_id,))
            conn.execute("UPDATE payments SET status='failed' WHERE payment_id=?", (payment_id,))
            # 在途付款办结：若有关停单在等该通道，推动其生成关闭交易
            closures.on_payment_finished(conn)
        else:  # ready
            conn.execute("UPDATE shards SET status='ready' WHERE shard_id=? AND status='pending'",
                         (report.shard_id,))
            remaining = conn.execute(
                "SELECT COUNT(*) AS c FROM shards WHERE payment_id=? AND status='pending'", (payment_id,)
            ).fetchone()["c"]
            if remaining == 0:
                # 全部就绪：各跳锁款从付款方向划入反向
                _settle(conn, payment_id)
                conn.execute("UPDATE payments SET status='settled' WHERE payment_id=?", (payment_id,))
                closures.on_payment_finished(conn)

        result = get_payment(conn, payment_id)
    return {
        "shard_id": report.shard_id,
        "result": report.result,
        "payment_id": payment_id,
        "payment_status": result["status"],
        "payment": result,
    }


def _settle(conn: sqlite3.Connection, payment_id: str) -> None:
    """逐跳：付款方向余额减少 lock，反向余额增加 lock；锁款标记 settled。"""
    hops = conn.execute(
        "SELECT hop_id, src_node, dst_node, lock_sat FROM hops WHERE payment_id=? AND status='pending'",
        (payment_id,),
    ).fetchall()
    for h in hops:
        conn.execute(
            "UPDATE channels SET balance_sat = balance_sat - ? WHERE src_node=? AND dst_node=?",
            (h["lock_sat"], h["src_node"], h["dst_node"]),
        )
        conn.execute(
            "UPDATE channels SET balance_sat = balance_sat + ? WHERE src_node=? AND dst_node=?",
            (h["lock_sat"], h["dst_node"], h["src_node"]),
        )
        conn.execute("UPDATE hops SET status='settled' WHERE hop_id=?", (h["hop_id"],))
    conn.execute("UPDATE shards SET status='settled' WHERE payment_id=? AND status='ready'", (payment_id,))


# ---------- 查询 ----------

def _row_to_payment(row: sqlite3.Row, shard_rows, hop_rows) -> dict:
    shards = []
    for s in shard_rows:
        hops = [
            {
                "hop_index": h["hop_index"],
                "src_node": h["src_node"],
                "dst_node": h["dst_node"],
                "lock_sat": h["lock_sat"],
                "status": h["status"],
            }
            for h in hop_rows if h["shard_id"] == s["shard_id"]
        ]
        hops.sort(key=lambda x: x["hop_index"])
        route = json.loads(s["route"])
        shards.append(
            {
                "shard_id": s["shard_id"],
                "shard_index": s["shard_index"],
                "route": route,
                "deliver_sat": s["deliver_sat"],
                "fee_sat": s["fee_sat"],
                "sender_cost_sat": hops[0]["lock_sat"] if hops else s["deliver_sat"] + s["fee_sat"],
                "status": s["status"],
                "hops": hops,
            }
        )
    shards.sort(key=lambda x: x["shard_index"])
    return {
        "payment_id": row["payment_id"],
        "sender": row["sender"],
        "receiver": row["receiver"],
        "amount_sat": row["amount_sat"],
        "total_fee_sat": row["total_fee_sat"],
        "total_cost_sat": row["amount_sat"] + row["total_fee_sat"],
        "status": row["status"],
        "shards": shards,
    }


def get_payment(conn: sqlite3.Connection, payment_id: str) -> dict:
    row = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
    if row is None:
        raise NotFound(f"付款 {payment_id} 不存在")
    shard_rows = conn.execute(
        "SELECT * FROM shards WHERE payment_id=? ORDER BY shard_index", (payment_id,)
    ).fetchall()
    hop_rows = conn.execute("SELECT * FROM hops WHERE payment_id=? ORDER BY hop_index", (payment_id,)).fetchall()
    return _row_to_payment(row, shard_rows, hop_rows)


def list_payments(conn: sqlite3.Connection) -> List[dict]:
    rows = conn.execute("SELECT payment_id FROM payments ORDER BY rowid").fetchall()
    return [get_payment(conn, r["payment_id"]) for r in rows]


def reset(conn: sqlite3.Connection) -> None:
    """清空业务数据并重新写入合成通道（仅演示/自测用）。"""
    from seed.init_db import seed_channels

    # 演练重置：先清关闭单（含外键无关，hops/shards/payments 随后清空）
    closures.reset_closures(conn)
    conn.execute("DELETE FROM hops")
    conn.execute("DELETE FROM shards")
    conn.execute("DELETE FROM payments")
    conn.execute("DELETE FROM channels")
    seed_channels(conn)
