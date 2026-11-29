#!/usr/bin/env bash
# 通道关停 + 模拟关闭交易上链确认的端到端演示（需要 API 已在 BASE 运行）。
#
# 覆盖两段流程：
#   A. 在途付款办结后关闭：
#      先建一笔占用 ch_sb 的在途付款 -> 申请关停（双向停接新锁款、其余路由照常）
#      -> 新付款改道 -> 在途付款办结 -> 自动生成唯一关闭交易、按两端最终余额固定返还额。
#   B. 链上确认与重组撤回：
#      凭交易号回报链头/入块高度：未入块 -> 入块(第1确认) -> 第2确认(返还可用)
#      -> 重组后不足 2 确认(收回可用、通道继续停用) -> 重新确认(恢复可用，原额不变)。
#
# 用法：bash scripts/demo_closure.sh [BASE_URL]
set -euo pipefail

BASE="${1:-http://localhost:8000}"

post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { curl -sS "$BASE$1"; }

echo "==> reset 到合成通道初始状态"
post /admin/reset '{}' >/dev/null

echo "==> 1. 建一笔在途付款 P1：30 聪 S->D（r1=S-B-D 与 r2=S-A-D 拆分，占用 ch_sb）"
p1="$(post /payments '{
  "sender":"S","receiver":"D","amount_sat":30,
  "routes":[
    {"nodes":["S","A","B","D"]},
    {"nodes":["S","B","D"]},
    {"nodes":["S","A","D"]}
  ]
}')"
echo "$p1" | jq '{payment_id,status,shards:[.shards[]|{route,deliver_sat,shard_id}]}'
mapfile -t sids < <(echo "$p1" | jq -r '.shards[].shard_id')

echo "==> 2. 按通道编号申请关停 ch_sb（重复申请会沿用同一张关停单）"
cl="$(post /channels/ch_sb/closure '{"channel_id":"ch_sb"}')"
echo "$cl" | jq '{closure_id,channel_id,status,in_flight_count,close_txid,endpoints}'
post /channels/ch_sb/closure '{"channel_id":"ch_sb"}' \
  | jq -r '"   重复申请 closure_id 不变 => " + .closure_id'

echo "==> 3. 受理后 ch_sb 双向停接新锁款（edge_status=closing），其余候选路由照常"
get /channels | jq '[.[]|select(.channel_id=="ch_sb")|{direction,edge_status,available_sat}]'
echo "   只走 ch_sb 的新付款被拒："
post /payments '{"sender":"S","receiver":"D","amount_sat":1,"routes":[{"nodes":["S","B","D"]}]}' \
  | jq -r '"   409 " + .detail'
echo "   走其它通道（r0=S-A-B-D）的 2 聪小付款照常落锁："
p_small="$(post /payments '{"sender":"S","receiver":"D","amount_sat":2,"routes":[{"nodes":["S","A","B","D"]}]}')"
small_sid="$(echo "$p_small" | jq -r '.shards[0].shard_id')"
echo "$p_small" | jq -r '"   已落锁，路由=" + (.shards[0].route|join("-")) + "，status=" + .status'

echo "==> 4. 已锁款付款按原规则办结：小额先 ready（不影响关停单，P1 仍在途）"
post /shards/report "$(jq -nc --arg id "$small_sid" '{shard_id:$id,result:"ready"}')" >/dev/null
get /channels/ch_sb/closure | jq -r '"   关停单状态=" + .status + "，在途=" + (.in_flight_count|tostring)'

echo "==> 5. 在途 P1 全部就绪办结 => 自动生成唯一模拟关闭交易，返还额按最终余额固定"
for sid in "${sids[@]}"; do
  post /shards/report "$(jq -nc --arg id "$sid" '{shard_id:$id,result:"ready"}')" >/dev/null
done
cl="$(get /channels/ch_sb/closure)"
echo "$cl" | jq '{status,close_txid,in_flight_count,endpoints,confirmations}'
txid="$(echo "$cl" | jq -r '.close_txid')"
get /channels | jq '[.[]|select(.channel_id=="ch_sb")|{direction,edge_status,balance_sat}]'

echo "==> 6. 凭交易号回报链上高度（未入块时 inclusion 留空）"
post /closures/report "$(jq -nc --arg t "$txid" '{close_txid:$t,tip_height:100}')" \
  | jq -r '"   tip=100 未入块：确认=" + (.confirmations|tostring) + "，可用=" + ([.endpoints[].available_sat]|join("/"))'
post /closures/report "$(jq -nc --arg t "$txid" '{close_txid:$t,tip_height:100,inclusion_height:100}')" \
  | jq -r '"   tip=100 入块100（当块=第1确认）：确认=" + (.confirmations|tostring) + "，可用=" + ([.endpoints[].available_sat]|join("/"))'
post /closures/report "$(jq -nc --arg t "$txid" '{close_txid:$t,tip_height:101,inclusion_height:100}')" \
  | jq -r '"   tip=101 第2确认：状态=" + .status + "，返还额列为可用=" + ([.endpoints[]|"\(.node):\(.available_sat)"]|join(", "))'

echo "==> 7. 重复同样回报：可用额不翻倍（只计原额一次）"
post /closures/report "$(jq -nc --arg t "$txid" '{close_txid:$t,tip_height:101,inclusion_height:100}')" \
  | jq -r '"   仍可用=" + ([.endpoints[]|"\(.node):\(.available_sat)/\(.return_sat)"]|join(", ")) + "，回报次数=" + (.reported_count|tostring)'

echo "==> 8. 重组：链头回退到 90、入块 90 => 只 1 确认，收回可用额，通道继续停用"
post /closures/report "$(jq -nc --arg t "$txid" '{close_txid:$t,tip_height:90,inclusion_height:90}')" \
  | jq '{status,confirmations,endpoints}'
get /channels | jq -r '"   ch_sb 通道状态=" + ([.[]|select(.channel_id=="ch_sb")|.edge_status]|unique|join(",")) + "（继续停用）"'

echo "==> 9. 重新进块并满 2 确认：可用恢复，固定返还额始终不变"
post /closures/report "$(jq -nc --arg t "$txid" '{close_txid:$t,tip_height:95,inclusion_height:94}')" \
  | jq -r '"   状态=" + .status + "，确认=" + (.confirmations|tostring) + "，可用=" + ([.endpoints[]|"\(.node):\(.available_sat)"]|join(", "))'

echo "==> 10. 按通道查关停进度（交易号、两端返还额/可用额）"
get /channels/ch_sb/closure | jq .
echo "==> 全部关停单："; get /closures | jq 'length'
