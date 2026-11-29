"""FastAPI 离线应用入口。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .db import get_connection, init_schema
from .models import PaymentIn, PaymentOut, ReportIn, ReportOut, ChannelEdgeOut


@asynccontextmanager
async def lifespan(_: FastAPI):
    conn = get_connection()
    try:
        init_schema(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="Lightning 离线拆付 API",
    description="合成通道双向余额 + 固定转发费，按锁款时可用余额求最低费用拆法，支持分片就绪/失败两阶段结算。",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(service.NotFound)
async def _not_found(_: Request, exc: service.NotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(service.Conflict)
async def _conflict(_: Request, exc: service.Conflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(service.PaymentError)
async def _bad_request(_: Request, exc: service.PaymentError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/channels", response_model=list[ChannelEdgeOut])
def get_channels() -> list[dict]:
    conn = get_connection()
    try:
        return service.list_channels(conn)
    finally:
        conn.close()


@app.post("/payments", response_model=PaymentOut, status_code=201)
def create_payment(payment: PaymentIn) -> dict:
    conn = get_connection()
    try:
        return service.create_payment(conn, payment)
    finally:
        conn.close()


@app.get("/payments", response_model=list[PaymentOut])
def get_payments() -> list[dict]:
    conn = get_connection()
    try:
        return service.list_payments(conn)
    finally:
        conn.close()


@app.get("/payments/{payment_id}", response_model=PaymentOut)
def get_payment(payment_id: str) -> dict:
    conn = get_connection()
    try:
        return service.get_payment(conn, payment_id)
    finally:
        conn.close()


@app.post("/shards/report", response_model=ReportOut)
def report_shard(report: ReportIn) -> dict:
    conn = get_connection()
    try:
        return service.report_shard(conn, report)
    finally:
        conn.close()


@app.post("/admin/reset", status_code=200)
def admin_reset() -> dict:
    conn = get_connection()
    try:
        init_schema(conn)
        service.reset(conn)
        return {"status": "reset"}
    finally:
        conn.close()
