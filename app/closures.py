"""通道关停编排：申请关停、在途办结后生成关闭交易、链上回报与重组撤回、查询。

状态机
======
通道边状态 edge_status：active -> closing（受理关停，双向停接新锁款）-> closed（关闭交易已生成）。
关停单 status：
  requested  已受理，等待使用该通道的在途付款全部办结
  closing    在途清空，关闭交易已生成、固定返还额已定，等待链上确认
  confirmed  满 2 个确认，固定返还额列为可用
重组后确认数不足 2：confirmed 回退到 closing，可用额收回为 0，通道继续停用。

固定返还额
==========
关闭交易生成瞬间，两端各自的最终余额（该方向 balance_sat，整数聪）一次性固定，
此后任何回报/重组都不再改变返还额，只改变其是否可用；重复回报只计原额一次。
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Dict, List, Optional, Set, Tuple

from .db import transaction
from .models import ChainReportIn

Direction = Tuple[str, str]
CONFIRMATION_TARGET = 2


class ClosureError(Exception):
    """4xx 关停业务错误。"""


class ClosureNotFound(ClosureError):
    """404。"""


class ClosureConflict(ClosureError):
    """409。"""


# ---------- 通道边状态读取 ----------

def blocked_directions(conn: sqlite3.Connection) -> Set[Direction]:
    """所有已受理关停/已关闭通道的有向边（求解器不得在这些边上落新锁款）。"""
    rows = conn.execute(
        "SELECT src_node, dst_node FROM channels WHERE edge_status != 'active'"
    ).fetchall()
    return {(r["src_node"], r["dst_node"]) for r in rows}


def _channel_edges(conn: sqlite3.Connection, channel_id: str) -> List[sqlite3.Row]:
    rows = conn.execute(
        "SELECT * FROM channels WHERE channel_id=? ORDER BY src_node, dst_node", (channel_id,)
    ).fetchall()
    if not rows:
        raise ClosureNotFound(f"通道 {channel_id} 不存在")
    return rows


def _in_flight_payments(conn: sqlite3.Connection, channel_id: str) -> int:
    """使用该通道且仍在途（存在 pending 跳）的不同付款数。"""
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT h.payment_id) AS c
        FROM hops h
        JOIN channels c ON c.src_node = h.src_node AND c.dst_node = h.dst_node
        WHERE c.channel_id = ? AND h.status = 'pending'
        """,
        (channel_id,),
    ).fetchone()
    return row["c"]


# ---------- 申请关停 ----------

def apply_closure(conn: sqlite3.Connection, channel_id: str) -> dict:
    with transaction(conn):
        existing = conn.execute(
            "SELECT closure_id FROM channel_closures WHERE channel_id=?", (channel_id,)
        ).fetchone()
        if existing is not None:
            # 重复申请沿用原关闭单，不新建
            return _get_closure_locked(conn, channel_id)

        edges = _channel_edges(conn, channel_id)
        node_a, node_b = edges[0]["src_node"], edges[1]["src_node"]
        in_flight = _in_flight_payments(conn, channel_id)
        closure_id = "cl_" + uuid.uuid4().hex
        conn.execute(
            """
            INSERT INTO channel_closures(
                closure_id, channel_id, node_a, node_b, status, in_flight_count)
            VALUES (?,?,?,?, 'requested', ?)
            """,
            (closure_id, channel_id, node_a, node_b, in_flight),
        )
        # 受理即双向停接新锁款；已锁款的付款仍按原规则办结
        conn.execute(
            "UPDATE channels SET edge_status='closing' WHERE channel_id=?", (channel_id,)
        )
        result = _get_closure_locked(conn, channel_id)
    return result


# ---------- 在途办结后生成唯一关闭交易 ----------

def _try_finalize(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    """requested 状态下若在途已清空，则按两端最终余额固定返还额并生成关闭交易。"""
    if row["status"] != "requested":
        return row
    in_flight = _in_flight_payments(conn, row["channel_id"])
    if in_flight > 0:
        conn.execute(
            "UPDATE channel_closures SET in_flight_count=?, updated_at=datetime('now') "
            "WHERE closure_id=?",
            (in_flight, row["closure_id"]),
        )
        return conn.execute(
            "SELECT * FROM channel_closures WHERE closure_id=?", (row["closure_id"],)
        ).fetchone()

    edges = _channel_edges(conn, row["channel_id"])
    # 两端各自的最终余额 = 自己一侧有向边当前余额（在途已全部办结，余额即最终值）
    balances: Dict[str, int] = {e["src_node"]: e["balance_sat"] for e in edges}
    txid = "tx_" + uuid.uuid4().hex
    conn.execute(
        """
        UPDATE channel_closures
        SET status='closing',
            in_flight_count=0,
            close_txid=?,
            finalized_at=datetime('now'),
            return_a_sat=?,
            return_b_sat=?,
            available_a_sat=0,
            available_b_sat=0,
            confirmations=0,
            updated_at=datetime('now')
        WHERE closure_id=?
        """,
        (txid, balances[row["node_a"]], balances[row["node_b"]], row["closure_id"]),
    )
    conn.execute(
        "UPDATE channels SET edge_status='closed' WHERE channel_id=?", (row["channel_id"],)
    )
    return conn.execute(
        "SELECT * FROM channel_closures WHERE closure_id=?", (row["closure_id"],)
    ).fetchone()


def progress_closure(conn: sqlite3.Connection, channel_id: str) -> dict:
    with transaction(conn):
        row = _get_closure_row(conn, channel_id)
        row = _try_finalize(conn, row)
        result = _row_to_closure(conn, row)
    return result


def _refresh_all_requested(conn: sqlite3.Connection) -> None:
    """付款办结后驱动所有 requested 关停单（在途可能刚好清零）。"""
    rows = conn.execute(
        "SELECT * FROM channel_closures WHERE status='requested'"
    ).fetchall()
    for row in rows:
        _try_finalize(conn, row)


# ---------- 链上回报 ----------

def report_chain(conn: sqlite3.Connection, report: ChainReportIn) -> dict:
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM channel_closures WHERE close_txid=?", (report.close_txid,)
        ).fetchone()
        if row is None:
            raise ClosureNotFound(f"关闭交易 {report.close_txid} 不存在或尚未生成")

        tip = report.tip_height
        inclusion = report.inclusion_height
        if inclusion is not None and inclusion > tip:
            raise ClosureConflict(
                f"入块高度 {inclusion} 不能高于链头高度 {tip}"
            )

        # 确认数：入块当块算第 1 个确认；未入块为 0
        confirmations = 0 if inclusion is None else tip - inclusion + 1

        # 返还额早已固定，这里只翻转可用性；重复回报/重新确认只计原额一次
        if confirmations >= CONFIRMATION_TARGET:
            new_status = "confirmed"
            avail_a, avail_b = row["return_a_sat"], row["return_b_sat"]
        else:
            # 含重组撤回：曾满 2 确认但当前不足 -> 收回可用额，通道继续停用
            new_status = "closing"
            avail_a, avail_b = 0, 0

        conn.execute(
            """
            UPDATE channel_closures
            SET status=?,
                tip_height=?,
                inclusion_height=?,
                confirmations=?,
                available_a_sat=?,
                available_b_sat=?,
                reported_count=reported_count+1,
                updated_at=datetime('now')
            WHERE closure_id=?
            """,
            (new_status, tip, inclusion, confirmations, avail_a, avail_b, row["closure_id"]),
        )
        refreshed = conn.execute(
            "SELECT * FROM channel_closures WHERE closure_id=?", (row["closure_id"],)
        ).fetchone()
        result = _row_to_closure(conn, refreshed)
    return result


# ---------- 查询 ----------

def _get_closure_row(conn: sqlite3.Connection, channel_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM channel_closures WHERE channel_id=?", (channel_id,)
    ).fetchone()
    if row is None:
        raise ClosureNotFound(f"通道 {channel_id} 没有关停单")
    return row


def _row_to_closure(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    edges = conn.execute(
        "SELECT src_node, dst_node FROM channels WHERE channel_id=? ORDER BY src_node, dst_node",
        (row["channel_id"],),
    ).fetchall()
    edge_by_node = {e["src_node"]: (e["src_node"], e["dst_node"]) for e in edges}

    def endpoint(node: str, return_sat: Optional[int], available_sat: int) -> dict:
        u, v = edge_by_node[node]
        return {
            "node": node,
            "direction": f"{u}->{v}",
            "return_sat": return_sat,
            "available_sat": available_sat,
        }

    return {
        "closure_id": row["closure_id"],
        "channel_id": row["channel_id"],
        "status": row["status"],
        "in_flight_count": row["in_flight_count"],
        "close_txid": row["close_txid"],
        "finalized_at": row["finalized_at"],
        "tip_height": row["tip_height"],
        "inclusion_height": row["inclusion_height"],
        "confirmations": row["confirmations"],
        "reported_count": row["reported_count"],
        "endpoints": [
            endpoint(row["node_a"], row["return_a_sat"], row["available_a_sat"]),
            endpoint(row["node_b"], row["return_b_sat"], row["available_b_sat"]),
        ],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _get_closure_locked(conn: sqlite3.Connection, channel_id: str) -> dict:
    """事务内调用：顺带尝试在途清零后生成关闭交易。"""
    row = _get_closure_row(conn, channel_id)
    row = _try_finalize(conn, row)
    return _row_to_closure(conn, row)


def get_closure(conn: sqlite3.Connection, channel_id: str) -> dict:
    # 即使是 GET 也用写事务：查询时可能正好在途清零，需要顺手生成关闭交易（写库）
    with transaction(conn):
        return _get_closure_locked(conn, channel_id)


def list_closures(conn: sqlite3.Connection) -> List[dict]:
    # 同上：列表查询会驱动每个 requested 关停单尝试收尾，可能写库
    with transaction(conn):
        rows = conn.execute(
            "SELECT * FROM channel_closures ORDER BY rowid"
        ).fetchall()
        return [_row_to_closure(conn, _try_finalize(conn, row)) for row in rows]


def reset_closures(conn: sqlite3.Connection) -> None:
    """演练重置：清空关闭单并恢复通道边状态（在 reset 事务内调用）。"""
    conn.execute("DELETE FROM channel_closures")
    conn.execute("UPDATE channels SET edge_status='active'")


def on_payment_finished(conn: sqlite3.Connection) -> None:
    """付款状态办结（settled/failed）后调用，推动关停单收尾。"""
    _refresh_all_requested(conn)
