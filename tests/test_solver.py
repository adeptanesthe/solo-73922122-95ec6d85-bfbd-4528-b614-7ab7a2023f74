"""求解器纯逻辑单元测试，仅依赖标准库。

运行：PYTHONPATH 不可用时可直接 python3 -I tests/test_solver.py
（脚本内已显式加入项目根目录，兼容隔离模式）。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import solver  # noqa: E402


class SolverTest(unittest.TestCase):
    def test_single_hop_no_fee(self):
        available = {("S", "D"): 100}
        fee = {("S", "D"): 7}  # 单跳没有中继，费用应为 0
        plan = solver.solve([["S", "D"]], 10, available, fee)
        self.assertEqual(plan.total_fee_sat, 0)
        self.assertEqual(plan.total_cost_sat, 10)
        shard = plan.shards[0]
        self.assertEqual(shard.edge_locks[0].lock_sat, 10)

    def test_two_hop_fee_paid_by_incoming_edge(self):
        # S->A->D：中继 A 按出边 A->D 收费 3，由入边 S->A 多付
        available = {("S", "A"): 100, ("A", "D"): 100}
        fee = {("S", "A"): 1, ("A", "D"): 3}
        plan = solver.solve([["S", "A", "D"]], 10, available, fee)
        shard = plan.shards[0]
        self.assertEqual(shard.fee_sat, 3)
        locks = {(h.src_node, h.dst_node): h.lock_sat for h in shard.edge_locks}
        self.assertEqual(locks[("A", "D")], 10)   # 收款方实收
        self.assertEqual(locks[("S", "A")], 13)   # 入边多付中继费
        self.assertEqual(plan.total_cost_sat, 13)

    def test_three_hop_fee_chain(self):
        # S->A->B->D，出边费 A->B=1, B->D=2
        available = {("S", "A"): 50, ("A", "B"): 50, ("B", "D"): 50}
        fee = {("S", "A"): 9, ("A", "B"): 1, ("B", "D"): 2}
        plan = solver.solve([["S", "A", "B", "D"]], 10, available, fee)
        locks = {(h.src_node, h.dst_node): h.lock_sat for h in plan.shards[0].edge_locks}
        self.assertEqual(locks[("B", "D")], 10)
        self.assertEqual(locks[("A", "B")], 12)   # + B->D 费 2
        self.assertEqual(locks[("S", "A")], 13)   # + A->B 费 1 + B->D 费 2
        self.assertEqual(plan.total_fee_sat, 3)
        self.assertEqual(plan.total_cost_sat, 13)

    def test_no_solution_when_capacity_exceeded(self):
        available = {("S", "D"): 5}
        fee = {("S", "D"): 0}
        with self.assertRaises(solver.NoSolutionError):
            solver.solve([["S", "D"]], 6, available, fee)

    def test_no_solution_fee_eats_capacity(self):
        # A->D 可用 10，送达 10 需要 A->D 锁 10 没问题；
        # 但 S->A 只有 11，而需要 10+3=13
        available = {("S", "A"): 11, ("A", "D"): 10}
        fee = {("S", "A"): 0, ("A", "D"): 3}
        with self.assertRaises(solver.NoSolutionError):
            solver.solve([["S", "A", "D"]], 10, available, fee)

    def test_shared_edge_aggregation(self):
        # 两条路由共用 S->A：容量 15；r0 送达 x 需 S->A 锁 x，r1 送达 y 需 S->A 锁 y(+0)
        available = {
            ("S", "A"): 15, ("A", "D"): 100, ("A", "E"): 100,
            ("E", "D"): 100,
        }
        fee = {("S", "A"): 0, ("A", "D"): 0, ("A", "E"): 0, ("E", "D"): 0}
        # 要凑 20 聪，单条 A->D 方向只能 100，约束其实在 S->A=15 => 无解
        with self.assertRaises(solver.NoSolutionError):
            solver.solve([["S", "A", "D"], ["S", "A", "E", "D"]], 20, available, fee)
        # 15 聪可拆，且共用边合计恰为 15
        plan = solver.solve([["S", "A", "D"], ["S", "A", "E", "D"]], 15, available, fee)
        total_on_sa = sum(
            h.lock_sat for s in plan.shards for h in s.edge_locks if (h.src_node, h.dst_node) == ("S", "A")
        )
        self.assertEqual(total_on_sa, 15)

    def test_min_fee_route_preferred(self):
        # r0 便宜（总费 1）且能全额承载 => 不应使用贵路由
        available = {("S", "A"): 100, ("A", "D"): 100, ("S", "B"): 100, ("B", "D"): 100}
        fee = {("S", "A"): 0, ("A", "D"): 1, ("S", "B"): 0, ("B", "D"): 5}
        plan = solver.solve([["S", "A", "D"], ["S", "B", "D"]], 10, available, fee)
        self.assertEqual(len(plan.shards), 1)
        self.assertEqual(plan.shards[0].route, ("S", "A", "D"))
        self.assertEqual(plan.total_fee_sat, 1)

    def test_splitting_when_single_route_insufficient(self):
        # 两条路由各只能承载部分金额，需凑 12 => 必须拆
        # r0(S-A-D, 出边费1): S->A 锁 x+1, A->D 锁 x => x<=7
        # r1(S-B-D, 出边费2): S->B 锁 y+2, B->D 锁 y => y<=6
        available = {
            ("S", "A"): 8, ("A", "D"): 8,
            ("S", "B"): 8, ("B", "D"): 8,
        }
        fee = {("S", "A"): 0, ("A", "D"): 1, ("S", "B"): 0, ("B", "D"): 2}
        plan = solver.solve([["S", "A", "D"], ["S", "B", "D"]], 12, available, fee)
        delivers = sorted(s.deliver_sat for s in plan.shards)
        self.assertEqual(sum(delivers), 12)
        # x<=7、y<=6 且 x+y=12，唯一可行 (x,y)=(6,6)
        self.assertEqual(delivers, [6, 6])
        self.assertEqual(plan.shards[0].route_index, 0)
        self.assertEqual(plan.shards[0].deliver_sat, 6)

    def test_deterministic_tie_break_lexicographic(self):
        # 同费用、同路由数下选字典序最小的金额元组
        available = {("S", "A"): 100, ("A", "D"): 100, ("S", "B"): 100, ("B", "D"): 100}
        fee = {("S", "A"): 0, ("A", "D"): 0, ("S", "B"): 0, ("B", "D"): 0}
        plan = solver.solve([["S", "A", "D"], ["S", "B", "D"]], 10, available, fee)
        # 优先少用路由 => 单路由 (10,0)
        self.assertEqual(len(plan.shards), 1)
        self.assertEqual(plan.shards[0].deliver_sat, 10)

    def test_inflight_reduces_available(self):
        # 调用方传入的 available 已扣除在途锁款：100 容量、在途 95 => 只剩 5
        available = {("S", "D"): 5}
        fee = {("S", "D"): 0}
        with self.assertRaises(solver.NoSolutionError):
            solver.solve([["S", "D"]], 6, available, fee)
        plan = solver.solve([["S", "D"]], 5, available, fee)
        self.assertEqual(plan.shards[0].deliver_sat, 5)

    def test_missing_edge_raises_route_error(self):
        with self.assertRaises(solver.RouteError):
            solver.solve([["S", "X", "D"]], 1, {("S", "D"): 10}, {("S", "D"): 0})

    def test_amount_fees_sum_to_sender_cost(self):
        available = {("S", "A"): 50, ("A", "B"): 50, ("B", "D"): 50}
        fee = {("S", "A"): 0, ("A", "B"): 1, ("B", "D"): 2}
        plan = solver.solve([["S", "A", "B", "D"]], 40, available, fee)
        self.assertEqual(plan.total_cost_sat, 40 + 3)
        self.assertEqual(plan.shards[0].sender_cost_sat, 43)

    # ---------- 关停通道（blocked_edges）不参与拆付 ----------

    def test_blocked_edge_excludes_route(self):
        # 两条路由：r0 经过被关停的 S->B/B->D（ch_sb 方向），r1(S-A-D) 照常可用
        available = {
            ("S", "B"): 100, ("B", "D"): 100,
            ("S", "A"): 100, ("A", "D"): 100,
        }
        fee = {k: 0 for k in available}
        plan = solver.solve(
            [["S", "B", "D"], ["S", "A", "D"]],
            10, available, fee,
            blocked_edges=[("S", "B"), ("B", "D")],
        )
        self.assertEqual(len(plan.shards), 1)
        self.assertEqual(plan.shards[0].route, ("S", "A", "D"))
        self.assertEqual(plan.shards[0].deliver_sat, 10)

    def test_blocked_edge_still_counts_existing_locks(self):
        # 关停边在 available 里即使有余额也不能用：只剩另一条路由
        available = {("S", "B"): 100, ("B", "D"): 100, ("S", "A"): 5, ("A", "D"): 5}
        fee = {k: 0 for k in available}
        with self.assertRaises(solver.NoSolutionError):
            solver.solve(
                [["S", "B", "D"], ["S", "A", "D"]],
                6, available, fee, blocked_edges=[("S", "B"), ("B", "D")],
            )

    def test_blocked_both_directions_of_channel(self):
        # 双向都关停 => 所有候选路由都不可用 => 无解
        available = {("S", "B"): 100, ("B", "D"): 100}
        fee = {k: 0 for k in available}
        with self.assertRaises(solver.NoSolutionError):
            solver.solve(
                [["S", "B", "D"]], 1, available, fee,
                blocked_edges=[("S", "B"), ("B", "D")],
            )

    def test_no_blocked_edges_default_keeps_old_behavior(self):
        available = {("S", "D"): 5}
        fee = {("S", "D"): 0}
        plan = solver.solve([["S", "D"]], 5, available, fee)
        self.assertEqual(plan.shards[0].deliver_sat, 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
