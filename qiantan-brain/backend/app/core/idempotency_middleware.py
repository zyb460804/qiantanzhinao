"""ASGI middleware for persistent idempotency-key handling."""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import jwt
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings
from app.core.error_codes import ErrorCode, error_envelope
from app.core.timezone import utc_now
from app.database import get_db
from app.models.idempotency import IdempotencyRecord


_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_MAX_BODY_BYTES = 10 * 1024 * 1024
# BUG-28：102「处理中」占位的处理超时。正常请求远不会跑这么久；占位行
# 超时仍存在即视为进程崩溃/kill 残留（异常路径清理不会执行），允许同键
# 重试接管，而不是永久 409「相同请求正在处理中」。
_PROCESSING_TIMEOUT_SECONDS = 600


def _is_stale_processing(created_at: datetime | None) -> bool:
    """102 占位是否超时（崩溃残留判定）。created_at 为 DB naive UTC。"""
    if created_at is None:
        # 无时间戳无法判定时长——宁可放行重试也不永久卡死重试链路。
        return True
    return (utc_now() - created_at) > timedelta(seconds=_PROCESSING_TIMEOUT_SECONDS)


# 敏感响应路径：响应体包含 JWT/令牌等凭据，不允许明文写入幂等表。
# 这些路径仍保留幂等记录（用于并发冲突检测），但 response_body 不缓存明文。
_SENSITIVE_NO_BODY_PATHS = {
    "/api/v1/auth/wechat-login",
    "/api/v1/auth/refresh",
    "/api/v1/staff/login",
    "/api/admin/login",
    # 签发 JWT 的端点：响应含 token，禁止明文写入幂等表（BUG-020）
    "/api/v1/auth/switch-merchant",
    "/api/v1/auth/password-login",
}


def _is_sensitive_no_body_path(path: str) -> bool:
    return path.rstrip("/") in _SENSITIVE_NO_BODY_PATHS


@asynccontextmanager
async def _request_session(scope: Scope) -> AsyncIterator[AsyncSession]:
    """Resolve the same DB provider FastAPI uses, including test overrides."""
    app = scope.get("app")
    provider = get_db
    if app is not None:
        provider = app.dependency_overrides.get(get_db, get_db)

    generator = provider()
    session = await anext(generator)
    try:
        yield session
    finally:
        await generator.aclose()


def _scope_identity(headers: Headers, scope: Scope) -> tuple[str, str]:
    """解析幂等作用域，返回 ``(principal, merchant_id)``。

    A2-03：``merchant_id`` **只从已验证的 JWT claim 解析**（本项目 token 的
    ``sub`` 即商户 ID，同时兼容显式 ``merchant_id`` claim），取不到时安全
    降级为空串；绝不信任请求头/查询参数里的 merchant_id（防伪造越权）。
    调用方把 merchant_id 并入 ``tenant_id``，使不同商户的同 Idempotency-Key
    互不干扰（新键带商户后缀不会命中旧记录，旧记录天然失效、不串户）。
    """
    authorization = headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        token = authorization[7:]
        try:
            payload = jwt.decode(
                token,
                settings.jwt_secret,
                algorithms=[settings.jwt_algorithm],
                options={"verify_aud": False},
            )
            issuer = str(payload.get("iss") or "token")
            subject = str(payload.get("sub") or "unknown")
            # sub 即商户 ID；优先取显式 merchant_id claim（若未来签发），
            # 否则回退 sub。无效/缺失一律空串，不读请求头。
            merchant_id = str(payload.get("merchant_id") or payload.get("sub") or "")
            return f"{issuer}:{subject}", merchant_id
        except jwt.PyJWTError:
            digest = hashlib.sha256(token.encode()).hexdigest()[:32]
            return f"invalid-token:{digest}", ""

    api_key = headers.get("x-api-key")
    if api_key:
        digest = hashlib.sha256(api_key.encode()).hexdigest()[:32]
        device_id = headers.get("x-device-id", "unknown")
        return f"device:{digest}:{device_id}", ""

    client = scope.get("client") or ("unknown", 0)
    return f"anonymous:{client[0]}", ""


def _principal_scope(headers: Headers, scope: Scope) -> str:
    """兼容旧调用：仅返回主体作用域字符串（商户维度见 _scope_identity）。"""
    return _scope_identity(headers, scope)[0]


def _request_hash(scope: Scope, headers: Headers, body: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(scope["method"].encode())
    digest.update(scope["path"].encode())
    digest.update(scope.get("query_string", b""))
    digest.update(headers.get("content-type", "").encode())
    digest.update(body)
    return digest.hexdigest()


async def _send_json(send: Send, status_code: int, payload: dict[str, Any]) -> None:
    await JSONResponse(payload, status_code=status_code)(
        {"type": "http"},
        _empty_receive,
        send,
    )


async def _empty_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


class IdempotencyMiddleware:
    """Cache completed unsafe requests when the client supplies a key."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"].upper() in _SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        key = headers.get("idempotency-key") or headers.get("x-idempotency-key")
        if not key:
            await self.app(scope, receive, send)
            return
        if not _KEY_PATTERN.fullmatch(key):
            await _send_json(
                send,
                400,
                error_envelope(400, "Idempotency-Key 格式无效", code=ErrorCode.PARAM_MISSING),
            )
            return

        body_parts: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body_parts.append(message.get("body", b""))
            if sum(map(len, body_parts)) > _MAX_BODY_BYTES:
                await _send_json(
                    send,
                    413,
                    error_envelope(413, "幂等请求体超过 10 MB 限制"),
                )
                return
            if not message.get("more_body", False):
                break
        body = b"".join(body_parts)

        delivered = False

        async def replay_receive() -> Message:
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        principal, merchant_id = _scope_identity(headers, scope)
        # A2-03：把当前商户并入幂等作用域，杜绝跨商户切换同 Key 串响应。
        tenant_id = f"{principal}:{merchant_id}"
        operation = f"{scope['method'].upper()}:{scope['path']}"
        request_hash = _request_hash(scope, headers, body)

        async with _request_session(scope) as db:
            record = IdempotencyRecord(
                idempotency_key=key,
                tenant_id=tenant_id,
                operation=operation,
                request_hash=request_hash,
                status_code=102,
            )
            db.add(record)
            try:
                await db.commit()
                await db.refresh(record)
            except IntegrityError:
                await db.rollback()
                existing = await db.scalar(
                    sa.select(IdempotencyRecord).where(
                        IdempotencyRecord.tenant_id == tenant_id,
                        IdempotencyRecord.operation == operation,
                        IdempotencyRecord.idempotency_key == key,
                    )
                )
                if existing is None:
                    raise
                if existing.request_hash != request_hash:
                    await _send_json(
                        send,
                        409,
                        error_envelope(
                            409, "幂等键已用于不同请求", code=ErrorCode.IDEMPOTENCY_CONFLICT
                        ),
                    )
                    return
                if existing.status_code == 102:
                    # BUG-28：超时的 102 占位 = 崩溃残留，删除后放行本次请求；
                    # 未超时视为真正并发处理中，维持 409。
                    if _is_stale_processing(existing.created_at):
                        await db.delete(existing)
                        await db.commit()
                        # 重绑 record：后续响应落库/异常清理按主键回查新行。
                        record = IdempotencyRecord(
                            idempotency_key=key,
                            tenant_id=tenant_id,
                            operation=operation,
                            request_hash=request_hash,
                            status_code=102,
                        )
                        db.add(record)
                        try:
                            await db.commit()
                            await db.refresh(record)
                        except IntegrityError:
                            # 并发对手刚重建同键：退回「处理中」409。
                            await db.rollback()
                            await _send_json(
                                send,
                                409,
                                error_envelope(
                                    409,
                                    "相同请求正在处理中",
                                    code=ErrorCode.IDEMPOTENCY_CONFLICT,
                                ),
                            )
                            return
                    else:
                        await _send_json(
                            send,
                            409,
                            error_envelope(
                                409,
                                "相同请求正在处理中",
                                code=ErrorCode.IDEMPOTENCY_CONFLICT,
                            ),
                        )
                        return
                if existing.response_body is None:
                    if _is_sensitive_no_body_path(scope["path"]):
                        await _send_json(
                            send,
                            409,
                            error_envelope(
                                409,
                                "敏感请求不缓存响应体，请更换 Idempotency-Key 重试",
                                code=ErrorCode.IDEMPOTENCY_CONFLICT,
                            ),
                        )
                        return
                    if existing.status_code in (204, 304):
                        body_bytes = b""
                    else:
                        await _send_json(
                            send,
                            409,
                            error_envelope(
                                409,
                                "幂等记录响应体缺失，请更换 Idempotency-Key 重试",
                                code=ErrorCode.IDEMPOTENCY_CONFLICT,
                            ),
                        )
                        return
                else:
                    body_bytes = existing.response_body.encode("utf-8")

                response_headers = []
                if existing.content_type:
                    response_headers.append(
                        (b"content-type", existing.content_type.encode("latin-1"))
                    )
                await send(
                    {
                        "type": "http.response.start",
                        "status": existing.status_code,
                        "headers": response_headers,
                    }
                )
                await send({"type": "http.response.body", "body": body_bytes})
                return

        messages: list[Message] = []

        async def capture_send(message: Message) -> None:
            messages.append(message)

        try:
            await self.app(scope, replay_receive, capture_send)
        except Exception:
            async with _request_session(scope) as db:
                stored = await db.get(IdempotencyRecord, record.id)
                if stored is not None:
                    await db.delete(stored)
                    await db.commit()
            raise

        start = next(
            (message for message in messages if message["type"] == "http.response.start"),
            None,
        )
        response_body = b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        )
        if start is not None:
            content_type = None
            for name, value in start.get("headers", []):
                if name.lower() == b"content-type":
                    content_type = value.decode("latin-1")
                    break
            status_code = int(start["status"])
            async with _request_session(scope) as db:
                stored = await db.get(IdempotencyRecord, record.id)
                if stored is not None:
                    if 200 <= status_code < 300:
                        # 修复（F2）：仅在 2xx 下持久化缓存。
                        # 4xx/5xx 删除 IdempotencyRecord，客户端可用同键重试。
                        stored.status_code = status_code
                        stored.content_type = content_type
                        if _is_sensitive_no_body_path(scope["path"]):
                            # 修复（审计 R6）：登录/换发令牌响应包含 JWT，只保留
                            # 状态码/类型/哈希，不落明文响应体。
                            stored.response_body = None
                        else:
                            stored.response_body = response_body.decode("utf-8", errors="replace")
                        await db.commit()
                    else:
                        # 非 2xx：删除记录允许重试（不缓存失败响应）
                        await db.delete(stored)
                        await db.commit()

        for message in messages:
            await send(message)
