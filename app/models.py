"""Pydantic 请求/响应模型，金额一律整数聪。"""
from __future__ import annotations

from typing import List, Literal

from pydantic import BaseModel, Field, field_validator

# 业务上限：收款额 1~40 聪；至多 4 条路由；每条至多 3 跳
MIN_AMOUNT = 1
MAX_AMOUNT = 40
MAX_ROUTES = 4
MAX_HOPS = 3


class RouteIn(BaseModel):
    nodes: List[str] = Field(..., description="路由节点序列，例如 [S, A, B, D]，节点数-1 为跳数")

    @field_validator("nodes")
    @classmethod
    def _check_nodes(cls, v: List[str]) -> List[str]:
        if not v or len(v) < 2:
            raise ValueError("路由至少包含起、终两个节点（至少 1 跳）")
        if len(v) - 1 > MAX_HOPS:
            raise ValueError(f"每条路由最多 {MAX_HOPS} 跳（{MAX_HOPS + 1} 个节点）")
        if any(not isinstance(n, str) or not n.strip() for n in v):
            raise ValueError("节点名必须是非空字符串")
        v = [n.strip() for n in v]
        if len(set(v)) != len(v):
            raise ValueError("路由必须无环：节点不能重复")
        return v


class PaymentIn(BaseModel):
    sender: str = Field(..., min_length=1)
    receiver: str = Field(..., min_length=1)
    amount_sat: int = Field(..., description="收款方实收金额（整数聪）", ge=MIN_AMOUNT, le=MAX_AMOUNT)
    routes: List[RouteIn] = Field(..., min_length=1, max_length=MAX_ROUTES)

    @field_validator("sender", "receiver")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("routes")
    @classmethod
    def _same_endpoints(cls, v: List[RouteIn], info) -> List[RouteIn]:
        # 跨字段校验放到 service 里做（需要拿到 sender/receiver），这里只防完全重复路由
        seen = set()
        for r in v:
            key = tuple(r.nodes)
            if key in seen:
                raise ValueError("路由不能重复")
            seen.add(key)
        return v


class HopOut(BaseModel):
    hop_index: int
    src_node: str
    dst_node: str
    lock_sat: int
    status: str


class ShardOut(BaseModel):
    shard_id: str
    shard_index: int
    route: List[str]
    deliver_sat: int
    fee_sat: int
    sender_cost_sat: int
    status: str
    hops: List[HopOut]


class PaymentOut(BaseModel):
    payment_id: str
    sender: str
    receiver: str
    amount_sat: int
    total_fee_sat: int
    total_cost_sat: int
    status: str
    shards: List[ShardOut]


class ReportIn(BaseModel):
    shard_id: str
    result: Literal["ready", "failed"]


class ReportOut(BaseModel):
    shard_id: str
    result: str
    payment_id: str
    payment_status: str
    payment: PaymentOut


class ChannelEdgeOut(BaseModel):
    channel_id: str
    direction: str
    src_node: str
    dst_node: str
    balance_sat: int
    locked_sat: int
    available_sat: int
    forward_fee_sat: int
    edge_status: str = Field(..., description="active=正常；closing=已受理关停停接新锁款；closed=已关闭")


class ClosureApplyIn(BaseModel):
    channel_id: str = Field(..., min_length=1)

    @field_validator("channel_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class ClosureEndpointOut(BaseModel):
    node: str
    direction: str = Field(..., description="该节点资金所在的有向边，例如 S->A 表示 S 在 ch_sa 里的资金")
    return_sat: int | None = Field(..., description="固定返还额；关闭交易生成前为 null")
    available_sat: int = Field(..., description="当前可用返还额；满 2 确认前/重组撤回后为 0")


class ClosureOut(BaseModel):
    closure_id: str
    channel_id: str
    status: str = Field(..., description="requested=等待在途办结；closing=关闭交易已生成待确认；confirmed=满2确认可用")
    in_flight_count: int
    close_txid: str | None
    finalized_at: str | None
    tip_height: int | None
    inclusion_height: int | None
    confirmations: int
    reported_count: int
    endpoints: List[ClosureEndpointOut]
    created_at: str
    updated_at: str


class ChainReportIn(BaseModel):
    close_txid: str = Field(..., min_length=1)
    tip_height: int = Field(..., ge=0, description="合成链头高度（非负整数）")
    inclusion_height: int | None = Field(
        None, ge=0, description="主链入块高度；未入块留空（null）"
    )

    @field_validator("close_txid")
    @classmethod
    def _strip_txid(cls, v: str) -> str:
        return v.strip()


class ErrorOut(BaseModel):
    detail: str
