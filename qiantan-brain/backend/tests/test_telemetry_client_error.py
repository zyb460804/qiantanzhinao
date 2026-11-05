"""BUG-032：客户端运行时错误上报端点契约。

覆盖：
- 合法上报返回 {code:0, data:{dropped:false}}；
- 超长字段被 pydantic 拦截（422），防止被当日志泵；
- 端点免登录（不带业务鉴权依赖）。
"""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_client_error_report_accepted(client):
    resp = await client.post(
        "/api/v1/telemetry/client-error",
        json={
            "kind": "error",
            "message": "TypeError: boom",
            "stack": "at pages/index/index.js:1:1",
            "page": "pages/index/index",
            "version": "develop",
            "ts": 1700000000,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["dropped"] is False


@pytest.mark.asyncio
async def test_client_error_report_rejects_oversize(client):
    """message 上限 500：超长直接 422，避免超大 payload 落日志。"""
    resp = await client.post(
        "/api/v1/telemetry/client-error",
        json={"message": "x" * 501},
    )
    assert resp.status_code == 422
