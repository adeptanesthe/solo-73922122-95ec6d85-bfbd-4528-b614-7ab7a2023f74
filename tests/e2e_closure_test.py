"""通道关停端到端自测：申请关停 -> 在途办结 -> 关闭交易 -> 确认/重组 -> 重置/重启。

仅依赖标准库（urllib），FastAPI/uvicorn 通过 PYTHONPATH 提供。
用法：
  PYTHONPATH=/tmp/pylibs python3 tests/e2e_closure_test.py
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


def free_port() -> int:
    """让内核分配一个当前空闲端口，避免与历史自测残留实例冲突。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT1 = free_port()
PORT2 = free_port()
BASE = f"http://127.0.0.1:{PORT1}"
BASE2 = f"http://127.0.0.1:{PORT2}"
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


def call(method: str, path: str, body: dict | None = None, expect: int = 200, base: str = BASE):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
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


def wait_healthy(proc, base: str) -> None:
    for _ in range(60):
        if proc.poll() is not None:
            raise RuntimeError("server exited early")
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as r:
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


ROUTES3 = [
    {"nodes": ["S", "A", "B", "D"]},
    {"nodes": ["S", "B", "D"]},
    {"nodes": ["S", "A", "D"]},
]


def start_server(db_path: str, port: int):
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["LN_DB_PATH"] = db_path
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    wait_healthy(proc, base)
    return proc


def stop(proc) -> None:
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


def drain_log(proc) -> str:
    try:
        import select
        ready, _, _ = select.select([proc.stdout], [], [], 0.1)
        return ready[0].read() if ready else ""
    except (OSError, ValueError):
        return ""


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="ln-closure-")
    db_path = os.path.join(tmpdir, "closure.db")
    proc = start_server(db_path, PORT1)
    try:
        call("POST", "/admin/reset")

        print("== 1. 在途付款 P1（30 聪，r1+r2，占用 ch_sb / ch_ad）后申请关停 ch_sb ==")
        p1 = call("POST", "/payments",
                  {"sender": "S", "receiver": "D", "amount_sat": 30, "routes": ROUTES3}, expect=201)
        check("P1 pending 且两个分片", p1["status"] == "pending" and len(p1["shards"]) == 2)
        closure = call("POST", "/channels/ch_sb/closure", {"channel_id": "ch_sb"}, expect=201)
        check("关停单 requested", closure["status"] == "requested")
        check("在途计数=1", closure["in_flight_count"] == 1, str(closure["in_flight_count"]))
        check("关闭交易尚未生成", closure["close_txid"] is None)
        check("返还额尚未固定", all(e["return_sat"] is None for e in closure["endpoints"]))
        check("可用额为 0", all(e["available_sat"] == 0 for e in closure["endpoints"]))
        closure_id = closure["closure_id"]

        print("== 2. 受理后双向停接新锁款，其余候选路由照常拆付 ==")
        ch = call("GET", "/channels")
        check("ch_sb 两边均 closing",
              edge(ch, "S->B")["edge_status"] == "closing" and edge(ch, "B->S")["edge_status"] == "closing")
        # 只走关停通道的付款无解 409
        call("POST", "/payments",
             {"sender": "S", "receiver": "D", "amount_sat": 1,
              "routes": [{"nodes": ["S", "B", "D"]}]}, expect=409)
        # 其它通道（ch_sa/ch_ab/ch_bd）照常可锁：走 r0 的小额付款成功
        p_small = call("POST", "/payments",
                       {"sender": "S", "receiver": "D", "amount_sat": 2,
                        "routes": [{"nodes": ["S", "A", "B", "D"]}]}, expect=201)
        check("小额付款走 r0 不经 ch_sb",
              all(tuple(s["route"]) != ("S", "B", "D") for s in p_small["shards"]))
        check("小额付款正常 pending", p_small["status"] == "pending")

        print("== 3. 重复申请沿用原关闭单 ==")
        again = call("POST", "/channels/ch_sb/closure", {"channel_id": "ch_sb"}, expect=201)
        check("closure_id 不变", again["closure_id"] == closure_id)
        check("关停单总数仍为 1", len(call("GET", "/closures")) == 1)

        print("== 4. 已锁款付款按原规则办结（小额先 ready 结算，不影响关停单）==")
        small_sid = p_small["shards"][0]["shard_id"]
        rep = call("POST", "/shards/report", {"shard_id": small_sid, "result": "ready"})
        check("小额付款 settled", rep["payment_status"] == "settled")
        still = call("GET", "/channels/ch_sb/closure")
        check("P1 未办结，关停单仍 requested", still["status"] == "requested")
        check("在途仍计 1", still["in_flight_count"] == 1)

        print("== 5. P1 全部就绪 => 自动生成唯一关闭交易，返还额按最终余额固定 ==")
        for s in p1["shards"]:
            call("POST", "/shards/report", {"shard_id": s["shard_id"], "result": "ready"})
        final = call("GET", "/channels/ch_sb/closure")
        check("状态转 closing", final["status"] == "closing")
        check("生成唯一交易号", isinstance(final["close_txid"], str) and final["close_txid"].startswith("tx_"))
        check("在途清零", final["in_flight_count"] == 0)
        txid = final["close_txid"]
        # P1 的 r1 分片在 S->B 锁 17、B->D 锁 15：结算后 S->B=20-17=3，B->S=15+17=32
        by_node = {e["node"]: e for e in final["endpoints"]}
        check("S 侧固定返还 3", by_node["S"]["return_sat"] == 3, str(by_node["S"]))
        check("B 侧固定返还 32", by_node["B"]["return_sat"] == 32, str(by_node["B"]))
        check("确认前可用额为 0", by_node["S"]["available_sat"] == 0 and by_node["B"]["available_sat"] == 0)
        ch = call("GET", "/channels")
        check("ch_sb 两边转 closed 且余额冻结",
              edge(ch, "S->B")["edge_status"] == "closed" and edge(ch, "S->B")["balance_sat"] == 3
              and edge(ch, "B->S")["edge_status"] == "closed" and edge(ch, "B->S")["balance_sat"] == 32)

        print("== 6. 链上回报：未入块 -> 1 确认 -> 2 确认可用 ==")
        r = call("POST", "/closures/report", {"close_txid": txid, "tip_height": 100})
        check("未入块确认数 0、仍 closing", r["confirmations"] == 0 and r["status"] == "closing")
        check("未入块 inclusion 留空", r["inclusion_height"] is None and r["tip_height"] == 100)
        r = call("POST", "/closures/report",
                 {"close_txid": txid, "tip_height": 100, "inclusion_height": 100})
        check("入块当块算第 1 确认、不可用",
              r["confirmations"] == 1 and r["status"] == "closing"
              and all(e["available_sat"] == 0 for e in r["endpoints"]))
        r = call("POST", "/closures/report",
                 {"close_txid": txid, "tip_height": 101, "inclusion_height": 100})
        check("满 2 确认转 confirmed、返还额列可用",
              r["confirmations"] == 2 and r["status"] == "confirmed"
              and r["endpoints"][0]["available_sat"] == r["endpoints"][0]["return_sat"]
              and r["endpoints"][1]["available_sat"] == r["endpoints"][1]["return_sat"])

        print("== 7. 重复回报只计原额一次（不翻倍）==")
        r = call("POST", "/closures/report",
                 {"close_txid": txid, "tip_height": 101, "inclusion_height": 100})
        check("重复回报可用额不变",
              r["endpoints"][0]["available_sat"] == r["endpoints"][0]["return_sat"]
              and r["endpoints"][1]["available_sat"] == r["endpoints"][1]["return_sat"])
        check("回报次数累加", r["reported_count"] == 4, str(r["reported_count"]))

        print("== 8. 重组后不足 2 确认 => 收回可用额，通道继续停用 ==")
        r = call("POST", "/closures/report",
                 {"close_txid": txid, "tip_height": 90, "inclusion_height": 90})
        check("回退 closing、确认 1、可用收回",
              r["status"] == "closing" and r["confirmations"] == 1
              and all(e["available_sat"] == 0 for e in r["endpoints"]))
        check("固定返还额不变",
              by_node["S"]["return_sat"] == 3 and by_node["B"]["return_sat"] == 32)
        ch = call("GET", "/channels")
        check("通道保持 closed 停用",
              edge(ch, "S->B")["edge_status"] == "closed" and edge(ch, "B->S")["edge_status"] == "closed")
        # 重新确认后可用恢复，仍是原额
        r = call("POST", "/closures/report",
                 {"close_txid": txid, "tip_height": 95, "inclusion_height": 94})
        check("重新满 2 确认恢复可用、原额不变",
              r["status"] == "confirmed" and r["confirmations"] == 2
              and {e["node"]: e["available_sat"] for e in r["endpoints"]} == {"S": 3, "B": 32})

        print("== 9. 回报校验与异常路径 ==")
        call("POST", "/closures/report",
             {"close_txid": txid, "tip_height": 50, "inclusion_height": 51}, expect=409)
        call("POST", "/closures/report", {"close_txid": "tx_nope", "tip_height": 10}, expect=404)
        call("GET", "/channels/ch_sa/closure", expect=404)
        call("POST", "/channels/ch_xx/closure", {"channel_id": "ch_xx"}, expect=404)
        call("POST", "/channels/ch_sa/closure", {"channel_id": "ch_sb"}, expect=400)

        print("== 10. 无在途时申请关停：立即生成关闭交易 ==")
        # 申请前先取该通道两端当前余额，返还额应与之完全一致
        ch = call("GET", "/channels")
        ad_bal = {c["src_node"]: c["balance_sat"] for c in ch if c["channel_id"] == "ch_ad"}
        c2 = call("POST", "/channels/ch_ad/closure", {"channel_id": "ch_ad"}, expect=201)
        check("无在途直接 closing 并带交易号",
              c2["status"] == "closing" and isinstance(c2["close_txid"], str))
        check("返还额=申请时两端最终余额",
              {e["node"]: e["return_sat"] for e in c2["endpoints"]} == ad_bal,
              f"{ad_bal} vs {c2['endpoints']}")

        print("== 11. failed 路径也会释放并触发关停收尾 ==")
        p3 = call("POST", "/payments",
                  {"sender": "S", "receiver": "D", "amount_sat": 3,
                   "routes": [{"nodes": ["S", "A", "B", "D"]}]}, expect=201)
        call("POST", "/channels/ch_ab/closure", {"channel_id": "ch_ab"}, expect=201)
        mid = call("GET", "/channels/ch_ab/closure")
        check("ch_ab 关停单 requested、在途 1",
              mid["status"] == "requested" and mid["in_flight_count"] == 1)
        # failed 不划转余额，因此办结后最终余额应等于当前（关停申请时）余额
        ch = call("GET", "/channels")
        ab_bal = {c["src_node"]: c["balance_sat"] for c in ch if c["channel_id"] == "ch_ab"}
        call("POST", "/shards/report",
             {"shard_id": p3["shards"][0]["shard_id"], "result": "failed"})
        done = call("GET", "/channels/ch_ab/closure")
        check("failed 释放后关停单自动收尾", done["status"] == "closing" and done["in_flight_count"] == 0)
        check("failed 不改变通道余额，返还额=最终余额",
              {e["node"]: e["return_sat"] for e in done["endpoints"]} == ab_bal,
              f"{ab_bal} vs {done['endpoints']}")

    finally:
        stop(proc)

    print("== 12. 重启续办：关停状态与固定返还额持久化 ==")
    proc2 = start_server(db_path, PORT2)
    try:
        closures = call("GET", "/closures", base=BASE2)
        ids = {c["channel_id"]: c for c in closures}
        check("重启后 3 张关停单都在", set(ids) == {"ch_sb", "ch_ad", "ch_ab"}, str(set(ids)))
        sb = ids["ch_sb"]
        check("ch_sb 重启后仍 confirmed、返还额/可用额持久",
              sb["status"] == "confirmed"
              and {e["node"]: (e["return_sat"], e["available_sat"]) for e in sb["endpoints"]}
              == {"S": (3, 3), "B": (32, 32)})
        check("交易号持久", isinstance(sb["close_txid"], str))
        ch = call("GET", "/channels", base=BASE2)
        check("重启后关停通道仍停用",
              all(c["edge_status"] != "active" for c in ch if c["channel_id"] in ids))

        print("== 13. 演练重置：清空关闭单、通道恢复 active ==")
        call("POST", "/admin/reset", base=BASE2)
        check("重置后无关停单", call("GET", "/closures", base=BASE2) == [])
        ch = call("GET", "/channels", base=BASE2)
        check("全部边恢复 active", all(c["edge_status"] == "active" for c in ch))
        check("余额恢复播种值", edge(ch, "S->B")["balance_sat"] == 20
              and edge(ch, "B->S")["balance_sat"] == 15)
        call("GET", "/channels/ch_sb/closure", expect=404, base=BASE2)
    finally:
        stop(proc2)
        if FAIL:
            out = drain_log(proc2)
            if out:
                print("\n--- server log (tail) ---\n", "\n".join(out.splitlines()[-30:]))

    print(f"\n结果: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
