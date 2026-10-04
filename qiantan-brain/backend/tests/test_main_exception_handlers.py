"""main.py 全局异常处理器回归：500 可观测性 + 422 中文摘要 + 统一错误信封。

此前未注册 Exception handler，500 时 uvicorn 日志抓不到任何 traceback，
线上问题无法定位；本文件锁定：
1. 未处理异常 → 500 统一文案 + logger.exception 完整堆栈（带 request_id）。
2. pydantic 422 → 中文摘要（missing → 缺少字段X），状态码保持 422。
3. 统一错误信封（架构审计 P1-4）：所有错误响应
   ``{"code": <业务码>, "message": <detail 字符串>, "detail": <detail 原样>}``——
   code 按 app/core/error_codes.py 分段映射（404→40400、409→40900、422→42200、
   500→50000）；**detail 字段必须原样保留**（小程序 catch 读
   ``err.body.detail || err.body.message``，加法不改写）。
4. HTTPException 的 headers（如 401 的 WWW-Authenticate）原样透传。
"""

from __future__ import annotations

import logging

import pytest
from fastapi import APIRouter, HTTPException
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest.mark.asyncio
async def test_unhandled_exception_returns_500_with_unified_detail_and_logs_traceback(caplog):
    """受控异常 → 500 统一文案，且 app.main logger 记录完整堆栈与 request_id。"""

    boom = APIRouter()

    @boom.get("/api/v1/__boom__")
    async def _boom():
        raise RuntimeError("受控异常：验证 500 日志可观测性")

    routes_before = len(app.router.routes)
    app.include_router(boom)
    try:
        with caplog.at_level(logging.ERROR, logger="app.main"):
            # raise_app_exceptions=False：让 ASGI 应用内再抛出的异常被吞掉，
            # 只取 ServerErrorMiddleware 已发送的 500 响应（对齐 uvicorn 行为）。
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                resp = await ac.get("/api/v1/__boom__", headers={"X-Request-ID": "req-boom-001"})
    finally:
        del app.router.routes[routes_before:]

    assert resp.status_code == 500
    assert resp.json()["detail"] == "服务器开小差了，请稍后再试"
    # P1-4 信封加法：code/message 就位，detail 原样保留
    assert resp.json()["code"] == 50000
    assert resp.json()["message"] == "服务器开小差了，请稍后再试"

    error_records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "/api/v1/__boom__" in r.getMessage()
    ]
    assert error_records, "500 必须产生 ERROR 日志（此前 uvicorn 日志 0 条 traceback）"
    record = error_records[0]
    assert record.name == "app.main"
    assert record.exc_info is not None, "必须用 logger.exception 记录完整堆栈"
    assert record.exc_info[0] is RuntimeError
    assert "受控异常：验证 500 日志可观测性" in str(record.exc_info[1])
    assert getattr(record, "request_id", "") == "req-boom-001"


@pytest.mark.asyncio
async def test_validation_error_missing_field_returns_chinese_summary(client):
    """缺字段 422 → 中文摘要「缺少字段content」，状态码保持 422。"""
    resp = await client.post("/api/v1/feedback", json={})
    assert resp.status_code == 422
    assert resp.json()["detail"] == "缺少字段content"
    # P1-4 信封加法：code=42200、message 与 detail 一致
    assert resp.json()["code"] == 42200
    assert resp.json()["message"] == "缺少字段content"


@pytest.mark.asyncio
async def test_validation_error_value_error_keeps_original_msg(client):
    """自定义校验错误（value_error 类）→ 摘要保留原 msg，状态码 422。

    组合支付 credit 无客户名：CreateSaleOrderRequest 的 model_validator
    产生 value_error 类型错误。
    """
    resp = await client.post(
        "/api/v1/pos/orders",
        json={
            "items": [{"product_id": 1, "quantity": 1, "unit": "斤", "unit_price": 3.5}],
            "payments": [{"method": "credit", "amount": 3.5}],
        },
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    # 摘要是面向用户的字符串，不再是 pydantic 错误数组
    assert isinstance(detail, str)
    assert "客户" in detail or "customer" in detail.lower()
    # P1-4 信封加法
    assert resp.json()["code"] == 42200
    assert resp.json()["message"] == detail


@pytest.mark.asyncio
async def test_validation_error_bad_date_returns_chinese_format_hint(client):
    """非法日期 422 → 中文格式提示，而非英文技术文案透传。

    pydantic 对 ?date=2026-13-45 抛 date_parsing / date_from_datetime 类错误，
    msg 为 'Input should be a valid date...'，此前会原样透传给小程序用户。
    """
    resp = await client.get("/api/v1/reports/daily?date=2026-13-45")
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert isinstance(detail, str)
    assert detail.startswith("date格式不正确")
    assert "Input should be" not in detail
    # P1-4 信封加法
    assert resp.json()["code"] == 42200
    assert resp.json()["message"] == detail


@pytest.mark.asyncio
async def test_http_exception_404_real_endpoint_returns_envelope(client):
    """不存在的 voice_log_id（voice.py raise HTTPException(404)）→ 统一信封。

    覆盖路由内 ``raise fastapi.HTTPException`` 路径：
    code=40400、message=detail、detail 原样保留（小程序兼容铁律）。
    """
    resp = await client.post(
        "/api/v1/voice/correct",
        json={
            "voice_log_id": "12345678-1234-1234-1234-123456789012",
            "corrections": {},
        },
    )
    assert resp.status_code == 404
    body = resp.json()
    assert body["detail"] == "Voice log not found"
    assert body["code"] == 40400
    assert body["message"] == "Voice log not found"


@pytest.mark.asyncio
async def test_route_not_found_404_starlette_internal_returns_envelope(client):
    """未匹配路由（Starlette 内部 404，非 fastapi.HTTPException）→ 同样落信封。

    验证处理器同时注册在 starlette.exceptions.HTTPException key 上，
    框架内部 raise（路由未匹配/方法不允许）也走统一信封。
    """
    resp = await client.get("/api/v1/__no_such_route__")
    assert resp.status_code == 404
    body = resp.json()
    assert body["detail"] == "Not Found"
    assert body["code"] == 40400
    assert body["message"] == "Not Found"


@pytest.mark.asyncio
async def test_http_exception_409_returns_envelope(client):
    """409 状态冲突（日结锁定类，voice.py/pos.py raise HTTPException(409)）→ 信封。

    临时挂载路由直接 raise，锁定处理器行为：code=40900、detail 原样。
    """
    conflict = APIRouter()

    @conflict.post("/api/v1/__conflict__")
    async def _conflict():
        raise HTTPException(status_code=409, detail="日结已锁定，不能撤销或修改")

    routes_before = len(app.router.routes)
    app.include_router(conflict)
    try:
        resp = await client.post("/api/v1/__conflict__")
    finally:
        del app.router.routes[routes_before:]

    assert resp.status_code == 409
    body = resp.json()
    assert body["detail"] == "日结已锁定，不能撤销或修改"
    assert body["code"] == 40900
    assert body["message"] == "日结已锁定，不能撤销或修改"


@pytest.mark.asyncio
async def test_http_exception_401_keeps_headers_and_envelope(auth_client):
    """401 未认证 → 信封 code=40100，且 WWW-Authenticate 头原样透传。

    security.get_current_merchant 的 401 携带 headers={"WWW-Authenticate":
    "Bearer"}，统一信封处理器必须保留（exc.headers 转发），否则破坏
    OAuth2 客户端的认证协商。
    """
    resp = await auth_client.get("/api/v1/voice/logs")
    assert resp.status_code == 401
    body = resp.json()
    assert body["detail"] == "未认证"
    assert body["code"] == 40100
    assert body["message"] == "未认证"
    assert resp.headers.get("WWW-Authenticate") == "Bearer"
