"""FastAPI application entry point — 千摊智脑."""

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import settings
from app.core.admin_security import get_current_admin
from app.core.error_codes import code_for_status, error_envelope
from app.core.idempotency_middleware import IdempotencyMiddleware
from app.core.middleware import RequestIDMiddleware, get_request_id
from app.core.tenant_context import TenantContextMiddleware
from app.database import get_db, init_db
from app.routers import (
    accounts,
    advice,
    ai_actions,
    anomalies,
    auth,
    behavior,
    catalog,
    customer_order,
    device,
    edge,
    environment,
    expense,
    food_safety,
    insights,
    inventory,
    loyalty,
    market_admin,
    operations,
    password_login,
    pos,
    purchase,
    push,
    reconciliation,
    reports,
    shares,
    staff,
    telemetry,
    twin,
    vision,
    voice,
)
from app.routers.admin import admins as admin_admins
from app.routers.admin import audit as admin_audit
from app.routers.admin import auth as admin_auth
from app.routers.admin import dashboard as admin_dashboard
from app.routers.admin import export as admin_export
from app.routers.admin import invoices as admin_invoices
from app.routers.admin import operations as admin_operations
from app.routers.admin import plans as admin_plans
from app.routers.admin import subscriptions as admin_subscriptions
from app.routers.admin import tenants as admin_tenants
from app.routers.admin import usage as admin_usage
from app.routers.tenant import portal as tenant_portal


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle."""
    import os

    # 生产安全自检：fail-closed，致命误配直接拒绝启动（dev 环境跳过）
    settings.validate_security()

    # Sentry error tracking（未配置 DSN 时静默跳过）
    if settings.sentry_dsn:
        import sentry_sdk

        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            environment=settings.sentry_environment or settings.app_env,
            traces_sample_rate=settings.sentry_traces_sample_rate,
            release=settings.app_version,
        )

    os.makedirs(settings.upload_dir, exist_ok=True)
    os.makedirs(settings.audio_dir, exist_ok=True)

    # Schema bootstrap：以 Alembic 为唯一建表权威（全量基线 5242218be814 +
    # 未来增量迁移），从空库即可建出与 ORM 模型一致的完整 schema。
    # dev/test 若 Alembic 失败（debug 模式）会回退到 create_all 保持便利；
    # 生产（debug=False）失败则 fail-fast，绝不掩盖迁移错误。
    await init_db()

    yield


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 全局异常处理：500 可观测性 + 422 中文摘要 + HTTPException 统一错误信封
# ---------------------------------------------------------------------------


def _validation_error_summary(exc: RequestValidationError) -> str:
    """把 pydantic 422 校验错误翻译成面向用户的中文摘要（取第一条错误）。

    常见类型映射：missing → 缺少字段X；value_error → 原 msg；
    其余类型回退为「字段: 原 msg」，避免向前端暴露 pydantic 内部结构。
    """
    errors = exc.errors()
    if not errors:
        return "请求参数校验失败"
    first = errors[0]
    loc = [
        str(part)
        for part in first.get("loc", ())
        if part not in ("body", "query", "path", "header")
    ]
    field = ".".join(loc) or "请求参数"
    err_type = str(first.get("type", ""))
    msg = str(first.get("msg", ""))
    if err_type == "missing":
        return f"缺少字段{field}"
    if err_type.startswith("value_error"):
        return msg or f"{field}取值不合法"
    if err_type.endswith("_type"):
        return f"{field}类型不正确（{msg}）"
    # 日期/时间解析类错误（date_parsing / date_from_datetime 等）：pydantic 的
    # msg 是英文技术文案，统一翻成用户可懂的格式提示。
    # 注意只匹配 date/datetime/time 根类型的解析错误，uuid_parsing 等不放行。
    if err_type.split("_", 1)[0] in ("date", "datetime", "time") or _looks_like_date_error(msg):
        return f"{field}格式不正确，日期应为 YYYY-MM-DD"
    return f"{field}: {msg}"


def _looks_like_date_error(msg: str) -> bool:
    """识别 pydantic 日期解析错误文案（英文），如 'Input should be a valid date ...'。"""
    return "valid date" in msg or "valid datetime" in msg or "expected range" in msg


@app.exception_handler(FastAPIHTTPException)
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """HTTPException → 统一错误信封（架构审计 P1-4，加法不改写）。

    响应体：``{"code": <业务码>, "message": <detail 字符串>, "detail": <detail 原样>}``
    - 状态码与 headers（如 401 的 WWW-Authenticate）原样保留；
    - **detail 字段必须保留**：小程序 catch 读 ``err.body.detail || err.body.message``
      （miniprogram/app.js、pages/voice/voice.js），只能加字段不能改形状；
    - 业务码默认按 ``code_for_status(status×100)`` 映射（404→40400、409→40900、
      429→42900 …见 app/core/error_codes.py 分段表）；将来精确接入：自定义异常
      子类带 ``biz_code`` 属性即可被下方 getattr 优先取用，路由侧 raise 零改动。

    注册说明：FastAPI 0.115.6 用 ``setdefault`` 在 ``starlette.exceptions.HTTPException``
    key 上注册默认 handler（路由内 ``raise fastapi.HTTPException`` 经 MRO 查找命中
    同一 key）。这里同时注册 fastapi/starlette 两个 key 指向本处理器，双保险覆盖
    「路由内 raise」与「Starlette 内部 raise（如 404 路由未匹配）」；与
    RequestValidationError / Exception 两个既有处理器 key 互不重叠，不构成覆盖。
    """
    code = getattr(exc, "biz_code", None) or code_for_status(exc.status_code)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_envelope(exc.status_code, exc.detail, code=code),
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """422 校验错误 → 中文摘要；状态码保持 422，完整错误列表记 debug 日志。

    信封加法（P1-4）：在既有 ``{"detail"}`` 基础上补 ``code``(=42200)/``message``，
    detail 原样保留——小程序 catch 依赖 detail 字段，不改写形状。
    """
    logger.debug(
        "422 validation failed on %s %s: %s",
        request.method,
        request.url.path,
        exc.errors(),
    )
    return JSONResponse(
        status_code=422,
        content=error_envelope(422, _validation_error_summary(exc)),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底 500：logger.exception 记录完整堆栈（带 request_id），响应统一文案。

    此前未注册 Exception handler，500 时 uvicorn 日志抓不到 traceback，
    线上问题无法定位；现在保证日志与响应同时落地。
    """
    # 异常穿过 BaseHTTPMiddleware 子任务冒泡后 ContextVar 可能已失联，
    # 回退读请求头（RequestIDMiddleware 会接受客户端提供的 X-Request-ID）。
    request_id = get_request_id() or request.headers.get("X-Request-ID", "")
    logger.exception(
        "Unhandled exception on %s %s (request_id=%s)",
        request.method,
        request.url.path,
        request_id or "-",
        extra={"request_id": request_id},
    )
    return JSONResponse(
        status_code=500,
        content=error_envelope(500, "服务器开小差了，请稍后再试"),
    )


# Prometheus metrics — 自动暴露 /metrics 端点并采集 HTTP 耗时/状态码
instrumentator = Instrumentator(
    should_group_status_codes=False,
    should_ignore_untemplated=True,
    should_respect_env_var=True,
)
instrumentator.instrument(app).expose(app)

# CORS：从 settings.cors_origins 读取白名单（逗号分隔）。
# "*" 仅允许本地 dev，且此时关闭 credentials 以避免规范矛盾；
# 生产环境必须配置具体域名（如 https://mp.weixin.qq.com,https://your-domain.com）。
_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
if _origins == ["*"]:
    _allow_origins, _allow_credentials = ["*"], False
else:
    _allow_origins, _allow_credentials = _origins, True

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Request ID middleware — must be first so all downstream code has access
app.add_middleware(RequestIDMiddleware)
# Tenant context middleware — clears tenant_id ContextVar per request
app.add_middleware(TenantContextMiddleware)
# Retry-safe writes with Idempotency-Key are cached across client retries.
app.add_middleware(IdempotencyMiddleware)

# Register routers
app.include_router(voice.router)
app.include_router(vision.router)
app.include_router(inventory.router)
app.include_router(advice.router)
app.include_router(environment.router)
app.include_router(twin.router)
app.include_router(behavior.router)
# 产品意见反馈（原独立 feedback.py 已合并进 behavior，路径保持 /api/v1/feedback）
app.include_router(behavior.feedback_router)
app.include_router(reports.router)
app.include_router(purchase.router)
app.include_router(edge.router)
app.include_router(auth.router)
app.include_router(password_login.router)
app.include_router(accounts.router)
# 顾客扫码点单的商户侧路由必须先于 pos.router 注册：/orders/customer-pending
# 是字面量段，晚于 pos.py 的 /orders/{order_id} 注册会被动态路由抢匹配（422）
app.include_router(customer_order.pos_router)
app.include_router(pos.router)
app.include_router(customer_order.public_router)
app.include_router(push.router)
app.include_router(ai_actions.router)
app.include_router(catalog.router)
app.include_router(operations.router)
# 熟客集点卡（轻营销闭环）：settings 字面量路径在前，注册顺序无动态段冲突
app.include_router(loyalty.router)
app.include_router(food_safety.router)
app.include_router(staff.router)
app.include_router(reconciliation.router)
app.include_router(device.router)
app.include_router(expense.router)
app.include_router(shares.router)
app.include_router(market_admin.router)
app.include_router(anomalies.router)
app.include_router(insights.router)

# Admin panel routers (SaaS management)
app.include_router(admin_auth.router)
app.include_router(admin_dashboard.router)
app.include_router(admin_tenants.router)
app.include_router(admin_plans.router)
app.include_router(admin_subscriptions.router)
app.include_router(admin_invoices.router)
app.include_router(admin_usage.router)
app.include_router(admin_export.router)
app.include_router(admin_admins.router)
app.include_router(admin_audit.router)
app.include_router(admin_operations.router)

# Tenant-side API (merchant-facing)
app.include_router(tenant_portal.router)
# BUG-032：客户端运行时错误上报（免登录、限流、仅收诊断字段）
app.include_router(telemetry.router)


@app.get("/api/v1/health")
async def health_check():
    """Health check endpoint."""
    return {"code": 0, "message": "ok", "data": {"version": settings.app_version}}


@app.get("/api/v1/health/detailed")
async def detailed_health(
    db: AsyncSession = Depends(get_db),
    admin=Depends(get_current_admin),
):
    """Detailed health report — 仅限管理员访问。

    包含数据库连接状态、设备心跳超时数量、当前健康状态等信息。
    不对公网公开，避免泄露内部运行状态。
    """
    from app.core.health_monitor import build_health_report

    report = await build_health_report(db)
    return {"code": 0, "data": report}
