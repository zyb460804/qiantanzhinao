"""登录限流 — 防止暴力破解。

支持两种后端:
  - memory:  进程内内存（默认，单 worker 开发/测试环境）
  - redis:   集中式 Redis（多 worker/多实例生产环境）

配置通过环境变量 RATE_LIMIT_BACKEND=redis 切换。
Redis 配置: RATE_LIMIT_REDIS_URL=redis://localhost:6379/0

安全增强:
  - 从 X-Forwarded-For / X-Real-IP 获取真实客户端 IP（生产反向代理必备）
  - 全局账号级限流（跨 IP）：同一邮箱 15 分钟内最多 10 次尝试
  - 设备指纹可选支持（cookie 或 header）
"""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import Any

from fastapi import HTTPException, Request, status


# ═══════════════════════════════════════════
# 配置
# ═══════════════════════════════════════════

MAX_ATTEMPTS = 5  # 单 IP + 邮箱 最大尝试次数
WINDOW_SECONDS = 300  # 5 分钟滑动窗口
LOCK_SECONDS = 900  # 锁定 15 分钟

# 全局账号级限流（跨 IP）
GLOBAL_MAX_ATTEMPTS = 10
GLOBAL_WINDOW_SECONDS = 900  # 15 分钟
GLOBAL_LOCK_SECONDS = 3600  # 锁定 1 小时

# 微信登录 code 限流（QA P2 修复）：按来源 IP 维度的滑动窗口。
# 与 staff/admin 登录限流不同：成功与失败尝试都计数（目标是防"任意 code
# 批量建商户"的资源滥用，而非防 PIN/密码爆破），因此不用锁定语义，
# 只做纯滑动窗口——窗口滑过后自动恢复，无需人为解锁。
WECHAT_LOGIN_MAX_ATTEMPTS = 10
WECHAT_LOGIN_WINDOW_SECONDS = 60

MAX_MEMORY_KEYS = 10_000

_DEFAULT_BACKEND = os.getenv("RATE_LIMIT_BACKEND", "memory")
_DEFAULT_REDIS_URL = os.getenv("RATE_LIMIT_REDIS_URL", "redis://localhost:6379/0")
_DEFAULT_TRUSTED_PROXIES = {
    ip.strip() for ip in os.getenv("TRUSTED_PROXIES", "").split(",") if ip.strip()
}

BACKEND = _DEFAULT_BACKEND
REDIS_URL = _DEFAULT_REDIS_URL


# ═══════════════════════════════════════════
# 抽象后端
# ═══════════════════════════════════════════


class RateLimitBackend(ABC):
    """限流后端抽象基类。

    所有方法均为 async —— 即使 MemoryBackend 的内存操作本身不阻塞，
    统一 async 接口可确保 RedisBackend 在 async 路由中不会阻塞事件循环。
    """

    @abstractmethod
    async def check(self, key: str, max_attempts: int, window: int, lock: int) -> None:
        """检查是否超限，超限抛 429。"""
        ...

    @abstractmethod
    async def record(self, key: str, max_attempts: int, window: int, lock: int) -> None:
        """记录一次失败尝试。"""
        ...

    @abstractmethod
    async def clear(self, key: str) -> None:
        """清除记录（登录成功后）。"""
        ...

    @abstractmethod
    async def status(self, key: str, max_attempts: int, window: int) -> dict:
        """获取当前状态。"""
        ...

    @abstractmethod
    async def hit(self, key: str, max_count: int, window: int) -> None:
        """滑动窗口限流：窗口内命中数已达 max_count 时抛 429，否则记录一次命中。

        与 check/record 的区别：check+record 面向"失败尝试 + 锁定"语义，
        成功后 clear；hit 面向"所有尝试都计数"的场景（如微信登录按 IP
        防刷），无锁定、无成功清除，窗口滑过自动恢复。
        """
        ...


# ═══════════════════════════════════════════
# 内存后端（单进程）
# ═══════════════════════════════════════════


class MemoryBackend(RateLimitBackend):
    """进程内内存限流（带 TTL 清理与 LRU 容量上限）。

    注意: 多 worker/多实例不共享状态，仅适用于开发/测试或单 worker 部署。
    生产多实例请使用 RedisBackend。
    """

    def __init__(self, max_keys: int = MAX_MEMORY_KEYS):
        self._max_keys = max(1, max_keys)
        self._attempts: OrderedDict[str, list[float]] = OrderedDict()
        self._attempt_expires_at: dict[str, float] = {}
        self._locked: OrderedDict[str, float] = OrderedDict()

    def _evict_locked(self, now: float) -> None:
        for k, exp in list(self._locked.items()):
            if now >= exp:
                del self._locked[k]
        while len(self._locked) >= self._max_keys:
            self._locked.popitem(last=False)

    def _evict_attempts(self, now: float) -> None:
        for k in list(self._attempts.keys()):
            exp = self._attempt_expires_at.get(k)
            if not self._attempts[k] or (exp is not None and now >= exp):
                self._attempts.pop(k, None)
                self._attempt_expires_at.pop(k, None)
        while len(self._attempts) >= self._max_keys:
            evicted_key, _ = self._attempts.popitem(last=False)
            self._attempt_expires_at.pop(evicted_key, None)

    def _gc(self, key: str, window: int, now: float | None = None) -> list[float]:
        cur = time.time() if now is None else now
        recent = [t for t in self._attempts.get(key, []) if cur - t < window]
        if recent:
            self._attempts[key] = recent
            self._attempts.move_to_end(key)
            self._attempt_expires_at[key] = max(recent) + window
        else:
            self._attempts.pop(key, None)
            self._attempt_expires_at.pop(key, None)
        return recent

    async def check(self, key: str, max_attempts: int, window: int, lock: int) -> None:
        now = time.time()
        if key in self._locked:
            if now < self._locked[key]:
                self._locked.move_to_end(key)
                remaining = int(self._locked[key] - now)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"登录尝试过于频繁，请 {remaining} 秒后再试",
                )
            else:
                del self._locked[key]
                self._attempts.pop(key, None)
                self._attempt_expires_at.pop(key, None)
        recent = self._gc(key, window, now)
        if len(recent) >= max_attempts:
            if key not in self._locked:
                self._evict_locked(now)
            self._locked[key] = now + lock
            self._locked.move_to_end(key)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"登录失败次数过多，账号已锁定 {lock // 60} 分钟",
            )

    async def record(self, key: str, max_attempts: int, window: int, lock: int) -> None:
        now = time.time()
        recent = [t for t in self._attempts.get(key, []) if now - t < window]
        recent.append(now)
        if key not in self._attempts:
            self._evict_attempts(now)
        self._attempts[key] = recent
        self._attempts.move_to_end(key)
        self._attempt_expires_at[key] = now + window
        if len(recent) >= max_attempts:
            if key not in self._locked:
                self._evict_locked(now)
            self._locked[key] = now + lock
            self._locked.move_to_end(key)

    async def clear(self, key: str) -> None:
        self._attempts.pop(key, None)
        self._attempt_expires_at.pop(key, None)
        self._locked.pop(key, None)

    async def status(self, key: str, max_attempts: int, window: int) -> dict:
        now = time.time()
        if key in self._locked:
            if now < self._locked[key]:
                return {
                    "locked": True,
                    "remaining_seconds": int(self._locked[key] - now),
                    "attempts": len(self._attempts.get(key, [])),
                }
            del self._locked[key]
        recent = self._gc(key, window, now)
        return {
            "locked": False,
            "attempts": len(recent),
            "max_attempts": max_attempts,
            "remaining_attempts": max(0, max_attempts - len(recent)),
        }

    async def hit(self, key: str, max_count: int, window: int) -> None:
        now = time.time()
        # 与登录限流共享 _attempts 字典（key 命名空间隔离：wechat-login:{ip}
        # vs {ip}:{email}），先清出窗口外的旧命中再做计数。
        recent = self._gc(key, window, now)
        if len(recent) >= max_count:
            # 提示窗口内最早一次命中滑出窗口还需多久，用户可预期恢复时间。
            retry_after = max(1, int(window - (now - recent[0])) + 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"登录尝试过于频繁，请 {retry_after} 秒后再试",
            )
        recent.append(now)
        if key not in self._attempts:
            self._evict_attempts(now)
        self._attempts[key] = recent
        self._attempts.move_to_end(key)
        self._attempt_expires_at[key] = now + window


# ═══════════════════════════════════════════
# Redis 后端（多实例生产环境）
# ═══════════════════════════════════════════

_LUA_CHECK = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local max_attempts = tonumber(ARGV[3])
local lock_sec = tonumber(ARGV[4])
local lock_until = redis.call('GET', KEYS[1])
if lock_until and tonumber(lock_until) > now then
    return {1, math.floor(tonumber(lock_until) - now)}
end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - window)
local count = redis.call('ZCARD', KEYS[2])
if count >= max_attempts then
    local ttl = math.max(1, math.ceil(lock_sec))
    redis.call('SETEX', KEYS[1], ttl, tostring(now + lock_sec))
    return {2, lock_sec}
end
return {0, 0}
"""

_LUA_RECORD = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local max_attempts = tonumber(ARGV[3])
local lock_sec = tonumber(ARGV[4])
local member = ARGV[5]
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - window)
redis.call('ZADD', KEYS[2], now, member)
redis.call('EXPIRE', KEYS[2], math.max(1, math.ceil(window)))
local count = redis.call('ZCARD', KEYS[2])
if count >= max_attempts then
    local ttl = math.max(1, math.ceil(lock_sec))
    redis.call('SETEX', KEYS[1], ttl, tostring(now + lock_sec))
end
return count
"""

_LUA_HIT = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local max_count = tonumber(ARGV[3])
local member = ARGV[4]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
local count = redis.call('ZCARD', KEYS[1])
if count >= max_count then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    local retry_after = window
    if oldest and #oldest >= 2 then
        local oldest_ts = tonumber(oldest[2])
        retry_after = math.max(1, math.floor(window - (now - oldest_ts)) + 1)
    end
    return {0, retry_after}
end
redis.call('ZADD', KEYS[1], now, member)
redis.call('EXPIRE', KEYS[1], math.max(1, math.ceil(window)))
return {1, count + 1}
"""


class RedisBackend(RateLimitBackend):
    """Redis 集中式限流后端。

    使用 Redis 的 ZSET 滑动窗口 + Lua 原子脚本实现多实例共享限流状态。
    所有方法均为 async，使用 redis.asyncio 客户端，避免在 async 路由中阻塞事件循环。
    依赖: pip install redis[hiredis]
    """

    def __init__(self, redis_url: str | None = None):
        try:
            import redis.asyncio as aioredis
        except ImportError as exc:
            raise ImportError(
                "Redis 限流后端需要 redis 包。安装: pip install redis[hiredis]"
            ) from exc
        resolved_url = redis_url if redis_url is not None else _resolve_redis_url()
        # 显式超时固化行为：限流在登录请求路径上，Redis 挂起时必须快速失败，
        # 不依赖 redis-py 各大版本漂移的默认值（6.0 起默认重试 3 次指数退避，
        # 配合 2s 超时可把最坏延迟约束在秒级）。
        # Any 注解：redis-py 7.x 的方法签名统一写成 Union[Awaitable[Any], Any]
        # （sync/async 共享同一泛型类），mypy 无法区分同步调用，导致下游 float/
        # 比较报假阳性。标注为 Any 让类型检查放行，运行时语义由 decode_responses
        # =True 保证。
        self._client: Any = aioredis.from_url(
            resolved_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )

    @staticmethod
    def _new_member(now: float) -> str:
        return f"{now:.6f}:{uuid.uuid4().hex}"

    async def check(self, key: str, max_attempts: int, window: int, lock: int) -> None:
        lock_key = f"ratelimit:lock:{key}"
        data_key = f"ratelimit:data:{key}"
        now = time.time()
        res = await self._client.eval(
            _LUA_CHECK, 2, lock_key, data_key, now, window, max_attempts, lock
        )
        code, val = int(res[0]), int(res[1])
        if code == 1:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"登录尝试过于频繁，请 {val} 秒后再试",
            )
        if code == 2:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"登录失败次数过多，账号已锁定 {lock // 60} 分钟",
            )

    async def record(self, key: str, max_attempts: int, window: int, lock: int) -> None:
        now = time.time()
        data_key = f"ratelimit:data:{key}"
        lock_key = f"ratelimit:lock:{key}"
        member = self._new_member(now)
        await self._client.eval(
            _LUA_RECORD, 2, lock_key, data_key, now, window, max_attempts, lock, member
        )

    async def clear(self, key: str) -> None:
        await self._client.delete(f"ratelimit:data:{key}", f"ratelimit:lock:{key}")

    async def status(self, key: str, max_attempts: int, window: int) -> dict:
        now = time.time()
        lock_key = f"ratelimit:lock:{key}"
        lock_until = await self._client.get(lock_key)
        if lock_until and float(lock_until) > now:
            return {
                "locked": True,
                "remaining_seconds": int(float(lock_until) - now),
                "attempts": max_attempts,
            }
        data_key = f"ratelimit:data:{key}"
        await self._client.zremrangebyscore(data_key, "-inf", now - window)
        count = int(await self._client.zcard(data_key))
        return {
            "locked": False,
            "attempts": count,
            "max_attempts": max_attempts,
            "remaining_attempts": max(0, max_attempts - count),
        }

    async def hit(self, key: str, max_count: int, window: int) -> None:
        data_key = f"ratelimit:data:{key}"
        now = time.time()
        member = self._new_member(now)
        res = await self._client.eval(_LUA_HIT, 1, data_key, now, window, max_count, member)
        allowed, val = int(res[0]), int(res[1])
        if allowed == 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"登录尝试过于频繁，请 {val} 秒后再试",
            )


# ═══════════════════════════════════════════
# 后端选择
# ═══════════════════════════════════════════

_backend: RateLimitBackend | None = None


def _resolve_backend_name() -> str:
    if BACKEND != _DEFAULT_BACKEND:
        return BACKEND
    return os.getenv("RATE_LIMIT_BACKEND", "memory")


def _resolve_redis_url() -> str:
    if REDIS_URL != _DEFAULT_REDIS_URL:
        return REDIS_URL
    return os.getenv("RATE_LIMIT_REDIS_URL", "redis://localhost:6379/0")


def _get_backend() -> RateLimitBackend:
    global _backend
    if _backend is None:
        if _resolve_backend_name() == "redis":
            _backend = RedisBackend(_resolve_redis_url())
        else:
            _backend = MemoryBackend()
    return _backend


# ═══════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════

# 受信任代理 IP 列表（逗号分隔）
_TRUSTED_PROXIES = set(_DEFAULT_TRUSTED_PROXIES)


def _resolve_trusted_proxies() -> set[str]:
    if _TRUSTED_PROXIES != _DEFAULT_TRUSTED_PROXIES:
        return _TRUSTED_PROXIES
    return {ip.strip() for ip in os.getenv("TRUSTED_PROXIES", "").split(",") if ip.strip()}


def _get_client_ip(request: Request) -> str:
    """获取真实客户端 IP。

    优先从 X-Forwarded-For / X-Real-IP 获取（生产反向代理）。
    仅在 TRUSTED_PROXIES 匹配时才信任代理头。
    """
    client_ip = request.client.host if request.client else "unknown"
    trusted_proxies = _resolve_trusted_proxies()

    if trusted_proxies and client_ip in trusted_proxies:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            # X-Forwarded-For: client, proxy1, proxy2
            return forwarded.split(",")[0].strip()
        real_ip = request.headers.get("X-Real-IP", "")
        if real_ip:
            return real_ip.strip()

    return client_ip


def _get_key(request: Request, email: str) -> str:
    """生成限流 key。"""
    return f"{_get_client_ip(request)}:{email}"


def _get_global_key(email: str) -> str:
    """生成全局限流 key（跨 IP 的账号级限流）。"""
    return f"global:{hashlib.sha256(email.encode()).hexdigest()[:16]}"


# ═══════════════════════════════════════════
# 公共 API（保持向后兼容）
# ═══════════════════════════════════════════


async def check_rate_limit(request: Request, email: str) -> None:
    """检查登录限流（IP + 邮箱）。"""
    backend = _get_backend()
    # 1. 先检查全局账号级限流（跨 IP）
    await backend.check(
        _get_global_key(email), GLOBAL_MAX_ATTEMPTS, GLOBAL_WINDOW_SECONDS, GLOBAL_LOCK_SECONDS
    )
    # 2. 再检查 IP + 邮箱限流
    await backend.check(_get_key(request, email), MAX_ATTEMPTS, WINDOW_SECONDS, LOCK_SECONDS)


async def record_failed_attempt(request: Request, email: str) -> None:
    """记录失败尝试。"""
    backend = _get_backend()
    await backend.record(_get_key(request, email), MAX_ATTEMPTS, WINDOW_SECONDS, LOCK_SECONDS)
    await backend.record(
        _get_global_key(email), GLOBAL_MAX_ATTEMPTS, GLOBAL_WINDOW_SECONDS, GLOBAL_LOCK_SECONDS
    )


async def clear_attempts(request: Request, email: str) -> None:
    """登录成功后清除记录。"""
    backend = _get_backend()
    await backend.clear(_get_key(request, email))
    await backend.clear(_get_global_key(email))


async def get_rate_limit_status(request: Request, email: str) -> dict[str, Any]:
    """获取当前限流状态。"""
    backend = _get_backend()
    return await backend.status(_get_key(request, email), MAX_ATTEMPTS, WINDOW_SECONDS)


# ── 微信登录 code 限流（IP 维度滑动窗口，QA P2 修复）──────────


def get_wechat_login_key(request: Request) -> str:
    """微信登录限流 key：按来源 IP。

    注意：内存后端在 FastAPI 多 worker / 多实例部署下各进程独立计数，
    实际放行总量为 max_attempts × worker 数；生产多实例请设
    RATE_LIMIT_BACKEND=redis 切换集中式后端。
    """
    return f"wechat-login:{_get_client_ip(request)}"


async def check_wechat_login_rate_limit(request: Request) -> None:
    """微信登录频控：60 秒窗口内每 IP 最多 10 次登录尝试，超出抛 429。

    成功与失败尝试都计入（在业务逻辑前调用一次即可）；422 形态校验
    （空/超长/非法字符 code）在 Pydantic schema 层完成，不会进入本函数。
    测试环境通过重置 `_backend = None`（见 tests/conftest.py）获得全新
    限流状态，等效于禁用。
    """
    backend = _get_backend()
    await backend.hit(
        get_wechat_login_key(request),
        WECHAT_LOGIN_MAX_ATTEMPTS,
        WECHAT_LOGIN_WINDOW_SECONDS,
    )


# 邀请码兑换频控（BUG-26）：redeem 此前无任何频控，活跃 10 位 hex 邀请码
# 可被登录态高速碰撞（命中即获目标摊位完整业务操作权）。与微信登录同款
# IP 维度滑动窗口、成功与失败都计数（防的是暴力枚举本身）。
BINDING_REDEEM_MAX_ATTEMPTS = 10
BINDING_REDEEM_WINDOW_SECONDS = 60


def get_binding_redeem_key(request: Request) -> str:
    """邀请码兑换限流 key：按来源 IP（命名空间与登录限流隔离）。"""
    return f"binding-redeem:{_get_client_ip(request)}"


async def check_binding_redeem_rate_limit(request: Request) -> None:
    """邀请码兑换频控：60 秒窗口内每 IP 最多 10 次兑换尝试，超出抛 429。"""
    backend = _get_backend()
    await backend.hit(
        get_binding_redeem_key(request),
        BINDING_REDEEM_MAX_ATTEMPTS,
        BINDING_REDEEM_WINDOW_SECONDS,
    )


# 消费者追溯反馈频控（BUG-29）：/trace/{code}/feedback 匿名可写（扫码场景
# 设计使然），无频控时可被脚本刷量（垃圾反馈 + 审计日志同步膨胀）。按 IP
# 滑动窗口，成功与失败都计数。
TRACE_FEEDBACK_MAX_ATTEMPTS = 5
TRACE_FEEDBACK_WINDOW_SECONDS = 600


def get_trace_feedback_key(request: Request) -> str:
    """追溯反馈限流 key：按来源 IP（命名空间与其他限流隔离）。"""
    return f"trace-feedback:{_get_client_ip(request)}"


async def check_trace_feedback_rate_limit(request: Request) -> None:
    """消费者追溯反馈频控：10 分钟窗口内每 IP 最多 5 次，超出抛 429。"""
    backend = _get_backend()
    await backend.hit(
        get_trace_feedback_key(request),
        TRACE_FEEDBACK_MAX_ATTEMPTS,
        TRACE_FEEDBACK_WINDOW_SECONDS,
    )
