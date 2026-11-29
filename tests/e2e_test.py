"""端到端自测：启动 uvicorn → 跑完整业务场景 → 校验余额/锁款/状态。

仅依赖标准库（urllib），FastAPI/uvicorn 通过 PYTHONPATH 提供。
用法：
  PYTHONPATH=/tmp/pylibs python3 tests/e2e_test.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


BASE = f"http://127.0.0.1:{_free_port()}"
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def call(method: str, path: str, body: dict | None = None, expect: int = 200):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            payload = json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        status = e.code
        payload = json.loads(e.read() or b"null")
    assert status == expect, f"{method} {path} expected {expect}, got {status}: {payload}"
    return payload


def wait_healthy(proc) -> None:
    for _ in range(60):
        if proc.poll() is not None:
            raise RuntimeError("server exited early")
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=2) as r:
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError("server did not become healthy")


def edge(channels, direction):
    for c in channels:
        if c["direction"] == direction:
            return c
    raise KeyError(direction)


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="ln-e2e-")
    db_path = os.path.join(tmpdir, "e2e.db")
    env = os.environ.copy()
    env["LN_DB_PATH"] = db_path
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", BASE.rsplit(":", 1)[1]],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        wait_healthy(proc)
        # 本地直跑 uvicorn 时没有 Docker CMD 的播种步骤，用 reset 完成幂等播种
        call("POST", "/admin/reset")

        print("== 0. 初始化合成通道 ==")
        ch = call("GET", "/channels")
        check("10 个有向边", len(ch) == 10, str(len(ch)))
        sa = edge(ch, "S->A")
        check("S->A 初始余额45/可用45/锁0/费1",
              sa["balance_sat"] == 45 and sa["available_sat"] == 45
              and sa["locked_sat"] == 0 and sa["forward_fee_sat"] == 1)

        print("== 1. P1: 30 聪 S->D，三条路由（含 3 跳），单路由凑不齐必须拆分 ==")
        routes3 = [
            {"nodes": ["S", "A", "B", "D"]},
            {"nodes": ["S", "B", "D"]},
            {"nodes": ["S", "A", "D"]},
        ]
        p1 = call("POST", "/payments",
                  {"sender": "S", "receiver": "D", "amount_sat": 30, "routes": routes3}, expect=201)
        check("P1 pending", p1["status"] == "pending")
        # r0 受 A->B 容量限制只能送 13；同费用组合里 r1(费2)+r2(费3)=5 且 r2 可送 15
        check("P1 总费用=5 (r1费2 + r2费3)", p1["total_fee_sat"] == 5, str(p1["total_fee_sat"]))
        check("P1 总出资=35", p1["total_cost_sat"] == 35)
        check("P1 两个分片", len(p1["shards"]) == 2, str(len(p1["shards"])))
        s0, s1 = p1["shards"]
        # 字典序最小金额元组：r0 不用 (0)，r1/r2 各 15
        check("分片0 走 r1(S-B-D) 送达15", s0["route"] == ["S", "B", "D"]
              and s0["deliver_sat"] == 15, json.dumps(s0["route"]))
        check("分片1 走 r2(S-A-D) 送达15", s1["route"] == ["S", "A", "D"]
              and s1["deliver_sat"] == 15, json.dumps(s1["route"]))
        lk0 = {(h["src_node"], h["dst_node"]): h["lock_sat"] for h in s0["hops"]}
        check("r1 S->B 锁 17 (15+2)", lk0[("S", "B")] == 17, str(lk0))
        check("r1 B->D 锁 15", lk0[("B", "D")] == 15)
        check("r1 分片费 2", s0["fee_sat"] == 2)
        lk1 = {(h["src_node"], h["dst_node"]): h["lock_sat"] for h in s1["hops"]}
        check("r2 S->A 锁 18 (15+3)", lk1[("S", "A")] == 18, str(lk1))
        check("r2 A->D 锁 15", lk1[("A", "D")] == 15)
        check("r2 分片费 3", s1["fee_sat"] == 3)

        print("== 2. 锁款后逐方向可用余额 ==")
        ch = call("GET", "/channels")
        check("S->A 锁定18 可用27", edge(ch, "S->A")["locked_sat"] == 18
              and edge(ch, "S->A")["available_sat"] == 27)
        check("B->D 锁定15 可用15", edge(ch, "B->D")["locked_sat"] == 15
              and edge(ch, "B->D")["available_sat"] == 15)
        check("S->B 锁定17 可用3", edge(ch, "S->B")["locked_sat"] == 17
              and edge(ch, "S->B")["available_sat"] == 3)
        check("A->D 锁定15 可用0", edge(ch, "A->D")["locked_sat"] == 15
              and edge(ch, "A->D")["available_sat"] == 0)
        check("余额本身未变", edge(ch, "S->A")["balance_sat"] == 45)

        print("== 3. P2: 争用通道，12 聪，r2 已堵、r1 余量不足，只能走 3 跳 r0 ==")
        p2 = call("POST", "/payments",
                  {"sender": "S", "receiver": "D", "amount_sat": 12, "routes": routes3}, expect=201)
        check("P2 单分片走 r0 (3跳)", len(p2["shards"]) == 1
              and p2["shards"][0]["route"] == ["S", "A", "B", "D"],
              json.dumps(p2["shards"], ensure_ascii=False))
        check("P2 费用 3（A->B 费1 + B->D 费2）", p2["total_fee_sat"] == 3, str(p2["total_fee_sat"]))
        lk2 = {(h["src_node"], h["dst_node"]): h["lock_sat"] for h in p2["shards"][0]["hops"]}
        check("P2 S->A 锁 15 (12+1+2)", lk2[("S", "A")] == 15, str(lk2))
        check("P2 A->B 锁 14 (12+2)", lk2[("A", "B")] == 14)
        check("P2 B->D 锁 12", lk2[("B", "D")] == 12)
        ch = call("GET", "/channels")
        check("S->A 共用同向合计锁定 33 (18+15)、可用 12",
              edge(ch, "S->A")["locked_sat"] == 33 and edge(ch, "S->A")["available_sat"] == 12)
        check("B->D 共用同向合计锁定 27 (15+12)、可用 3",
              edge(ch, "B->D")["locked_sat"] == 27 and edge(ch, "B->D")["available_sat"] == 3)

        print("== 4. P3: 无解（r0 上限3、r1 上限1、r2 为0，凑不齐4），409 且余额/锁款照旧 ==")
        before = call("GET", "/channels")
        err = call("POST", "/payments",
                   {"sender": "S", "receiver": "D", "amount_sat": 4, "routes": routes3}, expect=409)
        check("409 含无解说明", "无法完成" in err["detail"], err["detail"])
        after = call("GET", "/channels")
        check("无解后通道状态照旧", before == after)
        pays = call("GET", "/payments")
        check("无解付款不落库", len(pays) == 2, str(len(pays)))

        print("== 5. P4: 小金额走仍有余量的 r0，回报 failed => 整笔回滚 ==")
        p4 = call("POST", "/payments", {
            "sender": "S", "receiver": "D", "amount_sat": 2,
            "routes": [{"nodes": ["S", "A", "B", "D"]}],
        }, expect=201)
        sh = p4["shards"][0]
        lk4 = {(h["src_node"], h["dst_node"]): h["lock_sat"] for h in sh["hops"]}
        check("P4 S->A 锁5 (2+1+2)、A->B 锁4 (2+2)、B->D 锁2",
              lk4[("S", "A")] == 5 and lk4[("A", "B")] == 4 and lk4[("B", "D")] == 2)
        rep = call("POST", "/shards/report", {"shard_id": sh["shard_id"], "result": "failed"})
        check("P4 failed", rep["payment_status"] == "failed")
        check("回报照回原付款结果", rep["payment"]["payment_id"] == p4["payment_id"]
              and rep["payment"]["status"] == "failed"
              and rep["payment"]["shards"][0]["status"] == "failed")
        ch = call("GET", "/channels")
        check("失败后 S->A 锁款释放回 33", edge(ch, "S->A")["locked_sat"] == 33,
              str(edge(ch, "S->A")["locked_sat"]))
        check("失败后 A->B 锁款释放回 14", edge(ch, "A->B")["locked_sat"] == 14)
        check("失败后 B->D 锁款释放回 27", edge(ch, "B->D")["locked_sat"] == 27)
        check("失败后余额未动 S->A=45", edge(ch, "S->A")["balance_sat"] == 45)
        check("P4 跳全部 released",
              all(h["status"] == "released" for s in rep["payment"]["shards"] for h in s["hops"]))

        print("== 6. 重复回报被拒（409）==")
        call("POST", "/shards/report", {"shard_id": sh["shard_id"], "result": "ready"}, expect=409)

        print("== 7. P2 全部就绪 => 结算，锁款从付款方向划入反向 ==")
        rep = call("POST", "/shards/report",
                   {"shard_id": p2["shards"][0]["shard_id"], "result": "ready"})
        check("P2 settled", rep["payment_status"] == "settled")
        ch = call("GET", "/channels")
        # P2 锁：S->A 15, A->B 14, B->D 12
        check("S->A 余额 45-15=30", edge(ch, "S->A")["balance_sat"] == 30)
        check("A->S 余额 30+15=45", edge(ch, "A->S")["balance_sat"] == 45)
        check("A->B 余额 25-14=11", edge(ch, "A->B")["balance_sat"] == 11)
        check("B->A 余额 20+14=34", edge(ch, "B->A")["balance_sat"] == 34)
        check("B->D 余额 30-12=18", edge(ch, "B->D")["balance_sat"] == 18)
        check("D->B 余额 30+12=42", edge(ch, "D->B")["balance_sat"] == 42)
        check("结算后跳状态 settled",
              all(h["status"] == "settled" for s in rep["payment"]["shards"] for h in s["hops"]))
        # 在途只剩 P1：S->A 18, S->B 17, B->D 15, A->D 15
        check("已结算跳不计在途，S->A 在途只剩 P1 的 18", edge(ch, "S->A")["locked_sat"] == 18)
        # 已结算分片重复 ready 必须拒绝，防止二次划转
        call("POST", "/shards/report",
             {"shard_id": p2["shards"][0]["shard_id"], "result": "ready"}, expect=409)

        print("== 8. P1 两分片：一个 ready 后仍 pending，全部 ready 才 settled ==")
        rep1 = call("POST", "/shards/report",
                    {"shard_id": p1["shards"][0]["shard_id"], "result": "ready"})
        check("仅一个就绪时 P1 仍 pending", rep1["payment_status"] == "pending", rep1["payment_status"])
        rep2 = call("POST", "/shards/report",
                    {"shard_id": p1["shards"][1]["shard_id"], "result": "ready"})
        check("全部就绪 P1 settled", rep2["payment_status"] == "settled")
        ch = call("GET", "/channels")
        # P1 锁：r1 S->B17 B->D15；r2 S->A18 A->D15
        check("S->A 再减18 => 12", edge(ch, "S->A")["balance_sat"] == 30 - 18)
        check("A->S 再加18 => 63", edge(ch, "A->S")["balance_sat"] == 45 + 18)
        check("A->D 15-15=0", edge(ch, "A->D")["balance_sat"] == 0)
        check("D->A 15+15=30", edge(ch, "D->A")["balance_sat"] == 30)
        check("B->D 18-15=3", edge(ch, "B->D")["balance_sat"] == 3)
        check("D->B 42+15=57", edge(ch, "D->B")["balance_sat"] == 57)
        check("S->B 20-17=3", edge(ch, "S->B")["balance_sat"] == 3)
        check("B->S 15+17=32", edge(ch, "B->S")["balance_sat"] == 32)
        check("全部在途清零", all(c["locked_sat"] == 0 for c in ch))

        print("== 9. 输入校验 ==")
        call("POST", "/payments", {
            "sender": "S", "receiver": "D", "amount_sat": 41,
            "routes": [{"nodes": ["S", "D"]}],
        }, expect=422)
        call("POST", "/payments", {
            "sender": "S", "receiver": "D", "amount_sat": 0,
            "routes": [{"nodes": ["S", "D"]}],
        }, expect=422)
        call("POST", "/payments", {
            "sender": "S", "receiver": "D", "amount_sat": 10,
            "routes": [{"nodes": ["S", "A", "X", "Y", "D"]}],
        }, expect=422)  # 4 跳超限
        call("POST", "/payments", {
            "sender": "S", "receiver": "D", "amount_sat": 10,
            "routes": [{"nodes": ["S", "A", "S", "D"]}],
        }, expect=422)  # 有环
        call("POST", "/payments", {
            "sender": "S", "receiver": "D", "amount_sat": 10,
            "routes": [{"nodes": ["A", "D"]}],
        }, expect=400)  # 起终点不符
        call("POST", "/shards/report", {"shard_id": "nope", "result": "ready"}, expect=404)

        print("== 10. reset 后：多分片付款，先 ready 再 failed => 已就绪分片也释放 ==")
        call("POST", "/admin/reset")
        ch = call("GET", "/channels")
        check("reset 后全部锁款清零", all(c["locked_sat"] == 0 for c in ch))
        p5 = call("POST", "/payments", {
            "sender": "S", "receiver": "D", "amount_sat": 30,
            "routes": [
                {"nodes": ["S", "A", "D"]},
                {"nodes": ["S", "A", "B", "D"]},
                {"nodes": ["S", "B", "D"]},
            ],
        }, expect=201)
        check("P5 必须多分片", len(p5["shards"]) >= 2, str(len(p5["shards"])))
        ch_mid = call("GET", "/channels")
        check("P5 已产生在途锁款", any(c["locked_sat"] > 0 for c in ch_mid))
        ids = [s["shard_id"] for s in p5["shards"]]
        call("POST", "/shards/report", {"shard_id": ids[0], "result": "ready"})
        call("POST", "/shards/report", {"shard_id": ids[-1], "result": "failed"})
        p5b = call("GET", f"/payments/{p5['payment_id']}")
        check("P5 failed", p5b["status"] == "failed")
        check("所有分片 released/failed",
              all(s["status"] in ("released", "failed") for s in p5b["shards"]))
        check("所有跳 released",
              all(h["status"] == "released" for s in p5b["shards"] for h in s["hops"]))
        ch = call("GET", "/channels")
        check("回滚后在途全部为 0、余额恢复初始",
              all(c["locked_sat"] == 0 for c in ch)
              and edge(ch, "S->A")["balance_sat"] == 45
              and edge(ch, "B->D")["balance_sat"] == 30)

        print("== 11. 并发争用：10 笔 5 聪同时提交，串行化锁款不允许超卖 ==")
        import concurrent.futures

        def submit_raw(_):
            req = urllib.request.Request(
                BASE + "/payments",
                data=json.dumps({
                    "sender": "S", "receiver": "D", "amount_sat": 5,
                    "routes": [
                        {"nodes": ["S", "A", "D"]},
                        {"nodes": ["S", "B", "D"]},
                        {"nodes": ["S", "A", "B", "D"]},
                    ],
                }).encode(), method="POST", headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(submit_raw, range(10)))
        ok = [r for s, r in results if s == 201]
        rejected = [s for s, _ in results if s == 409]
        check("存在成功也存在拒绝（容量有限）", len(ok) >= 1 and len(rejected) >= 1,
              f"ok={len(ok)} rejected={len(rejected)}")
        ch = call("GET", "/channels")
        check("任何方向锁款都不超过余额（无超卖）",
              all(c["locked_sat"] <= c["balance_sat"] for c in ch),
              json.dumps([c for c in ch if c["locked_sat"] > c["balance_sat"]], ensure_ascii=False))
        check("在途锁款 = 成功付款各跳锁款之和",
              sum(c["locked_sat"] for c in ch)
              == sum(h["lock_sat"] for p in ok for s in p["shards"] for h in s["hops"]))

    finally:
        # 沙箱可能禁止向子进程发信号：尽力终止，失败也不阻塞（动态端口+临时库无副作用）
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except (PermissionError, subprocess.TimeoutExpired, ProcessLookupError):
            try:
                proc.kill()
                proc.wait(timeout=3)
            except (PermissionError, subprocess.TimeoutExpired, ProcessLookupError):
                pass
        if FAIL:
            try:
                import select
                ready, _, _ = select.select([proc.stdout], [], [], 0.1)
                out = ready[0].read() if ready else ""
            except (OSError, ValueError):
                out = ""
            if out:
                print("\n--- server log (tail) ---\n", "\n".join(out.splitlines()[-30:]))

    print(f"\n结果: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
