# Lightning 离线拆付 API（FastAPI + SQLite）

模拟闪电网络钱包操作员的付款拆分（split payment）决策：给定合成通道的**双向余额**与
**逐方向固定转发费**（整数聪），按**锁款时刻的可用余额**求**总费用最低**的拆法，
落锁各跳 HTLC 金额，并支持按分片回报 `ready` / `failed` 的两阶段结算。

全程离线，金额一律整数聪。

## 1. 业务规则与关键约定

| 主题 | 规则 |
| --- | --- |
| 收款额 | 每笔 1～40 聪（整数），收款方实收等于该金额 |
| 路由 | 至多 4 条，同起终点、无环，每条最多 3 跳（4 个节点） |
| 分片 | 每条路由**至多承载一个分片**，分片金额 0 表示不使用该路由；各分片送达额之和 = 收款额 |
| 转发费 | 每个中继按**出边**收一笔固定费，由**入边多付**；最后一跳之后无中继，故单跳路由费用为 0 |
| 优化目标 | 总转发费最低；同费用确定性地优先「使用路由数更少 → 分片金额字典序更小」 |
| 可用余额 | 逐方向 `available = balance − 该方向 pending 锁款合计`；共用通道**同向金额合计**后再比较 |
| 无解 | 返回 `409`，不写任何数据，余额与在途锁款保持不变 |
| 有解 | 落锁各跳金额，返回付款号、分片号、各跳锁款、分片费用与总费用 |
| 回报 | 凭 `shard_id` 报 `ready` 或 `failed`；**全部** ready 才把每跳锁款从付款方向划入反向 |
| 失败 | 任一分片 failed 即释放**本笔全部**锁款（含已 ready 的分片），整笔置 failed |
| 回报回执 | 无论 ready/failed，响应都原样带回该笔付款的当前完整结果 |

### 转发费与各跳锁款的计算

路由 `n0 -> n1 -> ... -> nk`，分片送达额 `x`，边 `e_i = (n_i, n_{i+1})`：

```
lock(e_{k-1}) = x
lock(e_i)     = x + Σ fee(e_j)  (j > i)      # 入边替后面的中继多付
分片费用        = Σ fee(e_j)  (j = 0..k-2)    # 即除最后一条出边外的固定费之和
付款方出资      = x + 分片费用 = lock(e_0)
```

例：`S->A->B->D`，出边费 A->B=1、B->D=2，送达 12 聪：
B->D 锁 12，A->B 锁 14（12+2），S->A 锁 15（12+2+1），分片费 3。

## 2. 目录结构

```
app/
  db.py        SQLite 连接、建表、BEGIN IMMEDIATE 写事务
  models.py    Pydantic 入参/出参（1~40、≤4 路由、≤3 跳、无环校验）
  solver.py    纯函数求解器：枚举各路由分片金额，共用边合计剪枝
  service.py   DB 编排：锁款、就绪结算、失败释放、查询、reset
  main.py      FastAPI 路由与异常处理
seed/init_db.py 合成通道幂等播种（5 通道 / 10 个有向边）
requests/      两笔争用通道的合成请求体
scripts/demo_contention.sh  端到端演示（curl+jq）
tests/
  test_solver.py  求解器单元测试（仅标准库，12 例）
  e2e_test.py     API 端到端自测（67 项断言，含并发无超卖）
docker-compose.yml / Dockerfile
```

## 3. 合成通道拓扑

```
S ====ch_sa==== A ----ch_ab---- B ====ch_bd==== D
|                              |
+============ch_sb============+
A 与 D 之间另有 ch_ad
```

| 通道 | 方向余额（聪） | 方向固定费（聪） |
| --- | --- | --- |
| ch_sa | S->A 45 / A->S 30 | 1 / 1 |
| ch_sb | S->B 20 / B->S 15 | 2 / 2 |
| ch_ab | A->B 25 / B->A 20 | 1 / 1 |
| ch_bd | B->D 30 / D->B 30 | 2 / 2 |
| ch_ad | A->D 15 / D->A 15 | 3 / 3 |

S->D 候选路由：`r0 = S-A-B-D`（3 跳，费 3）、`r1 = S-B-D`（2 跳，费 2）、
`r2 = S-A-D`（2 跳，费 3）。

## 4. 用 Docker Compose 启动

```bash
docker compose up --build
# API: http://localhost:8000  文档: http://localhost:8000/docs
# SQLite 持久化在 ./data/lightning.db（容器启动时幂等播种）
```

演示两笔付款争用通道（另开终端）：

```bash
bash scripts/demo_contention.sh
```

## 5. HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/channels` | 全部有向边：余额、在途锁款、可用余额、固定费 |
| POST | `/payments` | 创建付款并锁款；无解 409，入参非法 422，起终点不符 400 |
| GET | `/payments` / `/payments/{id}` | 查询付款（含分片与每跳锁款） |
| POST | `/shards/report` |  body `{"shard_id","result":"ready|failed"}`，回执带完整付款结果 |
| POST | `/admin/reset` | 清空业务数据并重新播种（演示/自测用） |

### 创建付款请求体（`requests/payment1_contend.json`）

```json
{
  "sender": "S", "receiver": "D", "amount_sat": 30,
  "routes": [
    {"nodes": ["S", "A", "B", "D"]},
    {"nodes": ["S", "B", "D"]},
    {"nodes": ["S", "A", "D"]}
  ]
}
```

响应（节选）：`payment_id`、每个分片的 `shard_id` / `route` / `deliver_sat` /
`fee_sat` / `sender_cost_sat` / `hops[].lock_sat`，以及付款级 `total_fee_sat`、
`total_cost_sat`、`status`。

## 6. 争用场景的实测拆法

1. **P1（30 聪）**：三条路由单条都送不满 30。求解器枚举后选费用 5 的组合
   `r1 送 15 + r2 送 15`（r0 受 A->B 容量限制只能送 13，且同费用下 r2 可送 15）。
   锁款：S->B 17、B->D 15、S->A 18、A->D 15；总费 5，付款方总出资 35。
2. **P2（12 聪，争用同批通道）**：r2 的 A->D 已锁满、r1 的 S->B 只剩 3 聪额度，
   仅剩 3 跳路由 r0 可行：锁 S->A 15、A->B 14、B->D 12，费 3。
   共用方向 S->A 合计 18+15=33、B->D 合计 15+12=27。
3. **再提 4 聪**：r0 余 3、r1 余 1、r2 为 0，凑不齐 → `409`，通道状态不变。
4. P2 报 ready → 单分片立即结算，三跳锁款逐边从付款方向划入反向。
5. P1 一个分片 ready 后仍 pending；另一个报 failed → 两分片锁款全部 released，
   整笔 failed，余额恢复到 P2 结算后的状态。

## 7. 本地自测（无需 Docker）

```bash
# 求解器单元测试（标准库即可，隔离模式）
python3 -I tests/test_solver.py

# API 端到端自测（需要 fastapi/uvicorn，可用 PYTHONPATH 指向依赖目录）
PYTHONPATH=<依赖目录> python3 tests/e2e_test.py
```

E2E 覆盖：播种、拆分锁款、逐方向可用余额与共用边合计、争用改道、无解 409 回滚、
failed 整笔释放（含已 ready 分片）、全部 ready 双向划转、重复回报 409、
入参 422/400/404、以及 10 笔并发付款不超卖。

## 8. 设计说明与边界

- 每条路由至多一个分片（金额 0 = 不使用），枚举空间 ≤ 41^4 ≈ 280 万，
  DFS 中带「后续路由容量」与「共用边合计」两道剪枝，40 聪规模毫秒级返回。
- 写事务使用 `BEGIN IMMEDIATE` 串行化，并发付款按提交顺序拿锁，杜绝超卖。
- 状态机：payment `pending → settled | failed`；shard `pending → ready → settled`
  或 `pending → failed/released`；hop `pending → settled | released`。
- 未实现项：HTLC 哈希/超时等真实闪电协议细节、节点身份与鉴权、退款手续费、
  多通道并行费用模型（当前为每方向一条固定费），均不在本离线模拟范围内。
