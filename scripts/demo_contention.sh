#!/usr/bin/env bash
# 两笔付款争用通道的合成演示（需要 API 已在 http://localhost:8000 运行）。
#
# 场景：
#   P1 30 聪 S->D：单条路由容量都不够，必须拆到两条路由，锁住 S->A/A->D/S->B/B->D；
#   P2 12 聪 S->D：与 P1 争用同批通道，便宜路由被占后只能退而走 3 跳路由 S-A-B-D。
# 随后演示：无解 409、分片 failed 整笔回滚、全部 ready 后双向余额划转。
#
# 用法：bash scripts/demo_contention.sh [BASE_URL]
set -euo pipefail

BASE="${1:-http://localhost:8000}"
here="$(cd "$(dirname "$0")" && pwd)"

post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { curl -sS "$BASE$1"; }

echo "==> reset 到合成通道初始状态"
post /admin/reset '{}' | jq .

echo "==> 初始通道（双向余额 / 在途锁款 / 可用 / 固定转发费）"
get /channels | jq .

echo "==> P1：30 聪，三条候选路由（最多 3 跳、同起终点、无环）"
p1="$(post /payments "$(cat "$here/../requests/payment1_contend.json")")"
echo "$p1" | jq .
p1_s0="$(echo "$p1" | jq -r '.shards[0].shard_id')"
p1_s1="$(echo "$p1" | jq -r '.shards[1].shard_id')"

echo "==> P1 锁款后，逐方向可用余额（共用通道同向已合计）"
get /channels | jq .

echo "==> P2：12 聪争用同批通道"
p2="$(post /payments "$(cat "$here/../requests/payment2_contend.json")")"
echo "$p2" | jq .
p2_s0="$(echo "$p2" | jq -r '.shards[0].shard_id')"

echo "==> 再来 4 聪：三条路由剩余容量凑不齐 => 409，余额锁款不变"
post /payments "$(jq '.amount_sat=4' "$here/../requests/payment2_contend.json")" | jq . || true

echo "==> P2 分片报 ready（单分片 => 立即结算，锁款划入反向）"
post /shards/report "$(jq -nc --arg id "$p2_s0" '{shard_id:$id,result:"ready"}')" | jq .

echo "==> P1 第一个分片 ready，付款仍 pending"
post /shards/report "$(jq -nc --arg id "$p1_s0" '{shard_id:$id,result:"ready"}')" | jq '.payment_status'

echo "==> P1 第二个分片 failed => 释放本笔全部锁款（含已 ready 的分片），整笔 failed"
post /shards/report "$(jq -nc --arg id "$p1_s1" '{shard_id:$id,result:"failed"}')" | jq .

echo "==> 最终通道状态：P2 已结算（双向余额划转），P1 锁款全部释放"
get /channels | jq .
