"""客户端运行时错误上报 — BUG-032。

小程序 `app.onError` / `app.onUnhandledRejection` 的兜底上报通道：
- **免登录**：崩溃可能发生在登录前，不能要求 token（不挂 get_current_merchant）。
- **严格限流 + 字段截断**：按来源每分钟最多 30 条，防止被当日志泵刷。
- **不接收业务/用户数据**：只收 kind/message/stack/page/version/ts。
- 单实例内存滑动窗口；多实例部署需换成 Redis 或网关层限流。

端点：POST /api/v1/telemetry/client-error
"""

from __future__ import annotations

import logging
import time
from collections import deque

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.core.middleware import get_request_id


router = APIRouter(prefix="/api/v1/telemetry", tags=["telemetry"])
logger = logging.getLogger(__name__)

_MAX_PER_MINUTE = 30
_BUCKETS_MAX = 5000
_buckets: dict[str, deque[float]] = {}


class ClientErrorReport(BaseModel):
    """客户端上报体 —— 全部字段限长，pydantic 二次兜底防超大 payload。"""

    kind: str = Field(default="error", max_length=32)
    message: str = Field(default="", max_length=500)
    stack: str = Field(default="", max_length=2000)
    page: str = Field(default="", max_length=200)
    version: str = Field(default="", max_length=64)
    ts: int | None = None


def _client_key(request: Request) -> str:
    """限流来源键：优先反代透传的 X-Forwarded-For 首个地址，否则直连 IP。

    注意：XFF 可被伪造，但这里只用于日志限流、不做安全判定；
    生产若直连公网，应在网关层剥离/重写该头。
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _allow(key: str, now: float) -> bool:
    """滑动窗口限流：同一来源 60 秒内最多 N 条。"""
    bucket = _buckets.get(key)
    if bucket is None:
        if len(_buckets) >= _BUCKETS_MAX:
            # 粗粒度清理，防止来源 IP 无限增长撑爆内存
            for stale in list(_buckets)[: _BUCKETS_MAX // 5]:
                _buckets.pop(stale, None)
        bucket = deque()
        _buckets[key] = bucket
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) >= _MAX_PER_MINUTE:
        return False
    bucket.append(now)
    return True


def _one_line(value: str) -> str:
    """日志注入防护：换行/制表/连续空白折叠为单个空格。"""
    return " ".join(value.split())


@router.post("/client-error")
async def report_client_error(body: ClientErrorReport, request: Request):
    """接收一条客户端运行时错误；限流命中时静默丢弃（仍返回 200，避免客户端重试）。"""
    now = time.time()
    if not _allow(_client_key(request), now):
        return {"code": 0, "data": {"dropped": True}}
    logger.warning(
        "[client-error] rid=%s kind=%s page=%s version=%s ts=%s msg=%s stack=%s",
        get_request_id(),
        _one_line(body.kind),
        _one_line(body.page),
        _one_line(body.version),
        body.ts,
        _one_line(body.message),
        _one_line(body.stack),
    )
    return {"code": 0, "data": {"dropped": False}}
