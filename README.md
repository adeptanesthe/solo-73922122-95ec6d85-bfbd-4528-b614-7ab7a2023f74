# Lightning 离线拆付 API（FastAPI + SQLite）

模拟闪电网络钱包操作员的付款拆分（split payment）决策：给定合成通道的**双向余额**与
**逐方向固定转发费**（整数聪），按**锁款时刻的可用余额**求**总费用最低**的拆法，
落锁各跳 HTLC 金额，并支持按分片回报 `ready` / `failed` 的两阶段结算。

另支持节点运营员**关停通道取回双方资金**：按通道编号申请关停，在途付款办结后生成
唯一模拟关闭交易，凭交易号回报合成链头/主链入块高度，按确认数把两端固定返还额列可用，
并正确处理重组撤回。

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
  db.py        SQLite 连接、建表、BEGIN IMMEDIATE 写事务、旧库迁移
  models.py    Pydantic 入参/出参（1~40、≤4 路由、≤3 跳、无环、关停/链上回报校验）
  solver.py    纯函数求解器：枚举各路由分片金额，共用边合计剪枝，停用边退出候选
  service.py   DB 编排：锁款、就绪结算、失败释放、查询、reset
  closures.py  通道关停编排：申请、在途办结生成关闭交易、链上确认/重组、查询
  main.py      FastAPI 路由与异常处理
seed/init_db.py 合成通道幂等播种（5 通道 / 10 个有向边）
requests/      两笔争用通道的合成请求体
scripts/demo_contention.sh  端到端演示（curl+jq）
scripts/demo_closure.sh     通道关停 + 确认/重组端到端演示（curl+jq）
tests/
  test_solver.py       求解器单元测试（仅标准库，16 例，含停用边）
  e2e_test.py          付款 API 端到端自测（67 项断言，含并发无超卖）
  e2e_closure_test.py  关停 API 端到端自测（43 项断言，含确认/重组/重启/重置）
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

演示通道关停、在途办结后关闭与链上重组撤回：

```bash
bash scripts/demo_closure.sh
```

## 5. HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/channels` | 全部有向边：余额、在途锁款、可用余额、固定费、边状态（active/closing/closed） |
| POST | `/payments` | 创建付款并锁款；无解 409，入参非法 422，起终点不符 400；停用通道不参与拆付 |
| GET | `/payments` / `/payments/{id}` | 查询付款（含分片与每跳锁款） |
| POST | `/shards/report` |  body `{"shard_id","result":"ready|failed"}`，回执带完整付款结果 |
| POST | `/channels/{channel_id}/closure` | 申请关停（body `{"channel_id"}`，须与路径一致）；重复申请沿用原关停单 |
| GET | `/channels/{channel_id}/closure` | 按通道查关停进度、交易号、两端返还额/可用额 |
| GET | `/closures` | 全部关停单 |
| POST | `/closures/report` | 凭交易号回报 `{close_txid, tip_height, inclusion_height?}`，算确认数并翻转可用 |
| POST | `/admin/reset` | 清空业务数据（含关停单）并重新播种（演示/自测用） |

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

## 7. 通道关停与模拟关闭交易

### 业务规则

| 主题 | 规则 |
| --- | --- |
| 申请 | `POST /channels/{id}/closure`，按通道编号申请；受理后该通道**双向**边置 `closing` 停接新锁款 |
| 路由影响 | 经过停用通道的候选路由整体退出拆付，**其余候选路由照常参与**；只走停用通道的付款返回 409 |
| 在途付款 | 已锁款付款不受影响，仍按原 `ready`/`failed` 规则办结 |
| 关闭交易 | 等用到该通道的在途付款（存在 pending 跳的不同付款）全部结束，按**两端各自最终余额**固定返还额（整数聪），生成**唯一**模拟关闭交易（`tx_` 前缀），边置 `closed` |
| 重复申请 | 同通道重复申请沿用原关停单（`closure_id` 不变），不新建、不重算 |
| 链上回报 | `POST /closures/report` 凭 `close_txid` 报 `tip_height` 与可选 `inclusion_height`；未入块留空 |
| 确认数 | 入块当块算第 1 个确认：`confirmations = tip - inclusion + 1`；未入块为 0 |
| 可用 | 满 **2** 个确认才把两端固定返还额列为可用；返还额在生成关闭交易时一次性固定，之后不变 |
| 重组 | 回报后确认数不足 2（含链头回退）→ 关停单回 `closing`，**收回可用额为 0**，通道继续停用 |
| 幂等 | 重复回报/重新确认只翻转可用性，固定返还额与可用额**只计原额一次**，不翻倍 |
| 查询 | 按通道查关停进度、交易号、两端返还额/可用额；另有 `GET /closures` 列表 |
| 持久化 | 关停单与边状态落 SQLite，**重启后续办**；`POST /admin/reset` 演练重置时清空关闭单并恢复 `active` |

### 关停单状态机

```
edge_status:   active ──申请关停──> closing ──在途清空、生成关闭交易──> closed
closure.status (requested)          (closing)                              (confirmed)
                   │                    │  ▲                            ▲      │
                   └── 在途未清，等待 ──┘  └──── 重组不足2确认，收回可用 ──────┘
                                         满2确认 confirmed，重组可再退回 closing
```

### 响应示例（`GET /channels/ch_sb/closure`，已上 2 确认）

```json
{
  "closure_id": "cl_...", "channel_id": "ch_sb", "status": "confirmed",
  "in_flight_count": 0, "close_txid": "tx_...", "confirmations": 2,
  "tip_height": 101, "inclusion_height": 100, "reported_count": 4,
  "endpoints": [
    {"node": "B", "direction": "B->S", "return_sat": 32, "available_sat": 32},
    {"node": "S", "direction": "S->B", "return_sat": 3,  "available_sat": 3}
  ]
}
```

## 8. 本地自测（无需 Docker）

```bash
# 求解器单元测试（标准库即可，隔离模式）
python3 -I tests/test_solver.py

# API 端到端自测（需要 fastapi/uvicorn，可用 PYTHONPATH 指向依赖目录）
PYTHONPATH=<依赖目录> python3 tests/e2e_test.py
PYTHONPATH=<依赖目录> python3 tests/e2e_closure_test.py
```

付款 E2E 覆盖：播种、拆分锁款、逐方向可用余额与共用边合计、争用改道、无解 409 回滚、
failed 整笔释放（含已 ready 分片）、全部 ready 双向划转、重复回报 409、
入参 422/400/404、以及 10 笔并发付款不超卖。

关停 E2E 覆盖：在途时申请关停、停用边退出拆付而其它路由照常、重复申请幂等、
在途 settled/failed 办结后自动生成唯一关闭交易且返还额=最终余额、
未入块/1 确认/2 确认的可用性、重复回报不翻倍、重组收回可用且通道继续停用、
重新确认恢复原额、非法高度 409/未知交易 404、重启续办持久化、reset 清空关闭单。

## 9. 设计说明与边界

- 每条路由至多一个分片（金额 0 = 不使用），枚举空间 ≤ 41^4 ≈ 280 万，
  DFS 中带「后续路由容量」与「共用边合计」两道剪枝，40 聪规模毫秒级返回。
- 写事务使用 `BEGIN IMMEDIATE` 串行化，并发付款按提交顺序拿锁，杜绝超卖。
- 状态机：payment `pending → settled | failed`；shard `pending → ready → settled`
  或 `pending → failed/released`；hop `pending → settled | released`。
- 关停复用同一套串行化写事务：申请关停、付款办结触发收尾、链上回报都在
  `BEGIN IMMEDIATE` 内完成，关停与锁款/结算互不竞争。
- 停用边通过求解器 `blocked_edges` 入参实现（`max_deliver=-1` 的路由只取 0 分片），
  不改写余额、不删除通道，因此重启后边状态与在途数据可完整恢复。
- 返还额在关闭交易生成瞬间固定，链上回报只改可用性，天然保证重复/重组回报只计原额一次。
- 未实现项：HTLC 哈希/超时等真实闪电协议细节、节点身份与鉴权、退款手续费、
  多通道并行费用模型（当前为每方向一条固定费）、真实链节点与 P2P 重组探测
  （链头/入块高度由运营员通过回报接口离线给出），均不在本离线模拟范围内。
