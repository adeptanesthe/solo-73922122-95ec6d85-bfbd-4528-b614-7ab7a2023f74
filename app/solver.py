"""离线拆付求解器（纯函数，不接触数据库）。

费用模型
========
每个中继节点按“出边”收一笔固定转发费，由“入边”多付。
路由 n0 -> n1 -> ... -> nk，分片送达金额为 x：
  - 最后一条边 e_{k-1} 上的金额 = x（收款方实收）
  - 倒数第二跳：节点 n_{k-1} 按出边 e_{k-1} 收费 fee(e_{k-1})，
    入边 e_{k-2} 金额 = x + fee(e_{k-1})
  - 依次向前推：edge_i 金额 = x + sum(fee(edge_j), j>i)
即每条边的锁款 = 送达额 + 该边之后所有出边固定费之和。
分片费用 = 前 k-1 条边的出边费之和（最后一条边之后没有中继），
与分片金额无关，只取决于走了哪些边。

每条路由至多承载一个分片（分片金额为 0 表示不使用该路由）。
共用通道同方向的锁款要合计后再与该方向可用余额比较。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

Direction = Tuple[str, str]


class RouteError(ValueError):
    """路由本身不合法（通道不存在等）。"""


class NoSolutionError(Exception):
    """当前可用余额下不存在满足金额的拆法。"""


@dataclass(frozen=True)
class EdgeLock:
    src_node: str
    dst_node: str
    lock_sat: int


@dataclass(frozen=True)
class ShardPlan:
    route_index: int
    route: Tuple[str, ...]
    deliver_sat: int          # 该分片送达收款方的金额
    fee_sat: int              # 该分片各中继固定费之和
    edge_locks: Tuple[EdgeLock, ...]

    @property
    def sender_cost_sat(self) -> int:
        # 付款方在第一跳上的出资 = 送达额 + 全部分片中付费
        return self.edge_locks[0].lock_sat


@dataclass(frozen=True)
class PaymentPlan:
    shards: Tuple[ShardPlan, ...]
    total_fee_sat: int
    total_cost_sat: int      # 付款方总出资 = 收款额 + 总费用


@dataclass(frozen=True)
class _RouteSpec:
    edges: Tuple[Direction, ...]
    suffix_fee: Tuple[int, ...]   # suffix_fee[i] = 边 i 之后所有出边费之和
    route_fee: int
    max_deliver: int              # 单看本路由各边余额能承载的最大送达额（<1 即不可用）


def _build_route_spec(
    route: Sequence[str],
    available: Dict[Direction, int],
    fee: Dict[Direction, int],
    blocked: frozenset[Direction] = frozenset(),
) -> _RouteSpec:
    edges: List[Direction] = []
    for u, v in zip(route, route[1:]):
        if (u, v) not in available:
            raise RouteError(f"通道方向 {u}->{v} 不存在，路由 {list(route)} 不可用")
        edges.append((u, v))

    suffix = [0] * len(edges)
    running = 0
    for i in range(len(edges) - 1, -1, -1):
        suffix[i] = running
        running += fee[edges[i]]
    route_fee = suffix[0]

    if any(e in blocked for e in edges):
        # 路由经过已受理关停/已关闭通道：该路由整体不参与拆付
        max_deliver = -1
    else:
        max_deliver = min(available[e] - suffix[i] for i, e in enumerate(edges))
    return _RouteSpec(tuple(edges), tuple(suffix), route_fee, max_deliver)


def _edge_amount(spec: _RouteSpec, edge_index: int, deliver: int) -> int:
    return deliver + spec.suffix_fee[edge_index]


def solve(
    routes: Sequence[Sequence[str]],
    amount_sat: int,
    available: Dict[Direction, int],
    fee: Dict[Direction, int],
    blocked_edges: Sequence[Direction] | None = None,
) -> PaymentPlan:
    """在给定逐方向可用余额下找总费用最低的拆法。

    无解抛 NoSolutionError；调用方负责不改动任何余额/锁款。
    同费用时确定性地优先：使用路由数更少 → 分片金额字典序更小。
    blocked_edges 中的方向（关停中/已关闭通道）不承载任何新锁款，
    经过这些方向的路由整体退出候选，其余候选路由照常参与拆付。
    """
    if amount_sat <= 0:
        raise RouteError("amount_sat 必须为正整数")

    blocked = frozenset(blocked_edges or ())
    specs: List[_RouteSpec] = []
    for r in routes:
        specs.append(_build_route_spec(r, available, fee, blocked))

    n = len(specs)
    best: Tuple[Tuple[ShardPlan, ...], int, int, Tuple[int, ...]] | None = None
    # usage 累积当前 DFS 分支每个方向已占锁款，用于剪枝与共用通道合计校验
    usage: Dict[Direction, int] = {}
    chosen: List[int] = [0] * n

    def aggregate_ok(idx: int, deliver: int) -> bool:
        """试把路由 idx 上 deliver 聪的分片并入，检查共用方向合计是否超额。"""
        spec = specs[idx]
        for i, e in enumerate(spec.edges):
            need = _edge_amount(spec, i, deliver)
            if usage.get(e, 0) + need > available[e]:
                return False
        return True

    def apply(idx: int, deliver: int, sign: int) -> None:
        spec = specs[idx]
        for i, e in enumerate(spec.edges):
            usage[e] = usage.get(e, 0) + sign * _edge_amount(spec, i, deliver)

    def dfs(idx: int, remaining: int) -> None:
        nonlocal best
        if idx == n:
            if remaining != 0:
                return
            plans: List[ShardPlan] = []
            tuple_key: List[int] = []
            total_fee = 0
            used = 0
            for j, x in enumerate(chosen):
                tuple_key.append(x)
                if x == 0:
                    continue
                used += 1
                spec = specs[j]
                total_fee += spec.route_fee
                plans.append(
                    ShardPlan(
                        route_index=j,
                        route=tuple(routes[j]),
                        deliver_sat=x,
                        fee_sat=spec.route_fee,
                        edge_locks=tuple(
                            EdgeLock(e[0], e[1], _edge_amount(spec, i, x))
                            for i, e in enumerate(spec.edges)
                        ),
                    )
                )
            key = (total_fee, used, tuple(tuple_key))
            if best is None or key < (best[1], best[2], best[3]):
                best = (tuple(plans), total_fee, used, tuple(tuple_key))
            return

        spec = specs[idx]
        # 选完当前路由后，后续路由最多还能送达多少，用于剪枝
        forward_cap = sum(max(specs[j].max_deliver, 0) for j in range(idx + 1, n))
        # 被关停通道的路由 max_deliver=-1：只能选 0（不使用），不能进入正数枚举
        upper = min(max(spec.max_deliver, 0), remaining)
        # x 从小到大：字典序优先天然成立
        for x in range(0, upper + 1):
            if remaining - x > forward_cap:
                continue  # 后面路由凑不齐
            if x > 0 and not aggregate_ok(idx, x):
                continue
            chosen[idx] = x
            if x > 0:
                apply(idx, x, 1)
            dfs(idx + 1, remaining - x)
            if x > 0:
                apply(idx, x, -1)
        chosen[idx] = 0

    dfs(0, amount_sat)

    if best is None:
        raise NoSolutionError(
            f"现有路由与逐方向可用余额无法完成 {amount_sat} 聪的付款（已含固定转发费）"
        )

    shards, total_fee, _used, _key = best
    total_cost = amount_sat + total_fee
    return PaymentPlan(shards=shards, total_fee_sat=total_fee, total_cost_sat=total_cost)
