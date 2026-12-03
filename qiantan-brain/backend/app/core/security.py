"""鉴权核心（P0-1）：JWT 签发/校验 + 微信 code2session + 获取当前商户。

设计原则（详见 team-code-quality-guidance.md §三.5）：
- 身份只来自 Bearer token，绝不信任请求体/查询参数里的 merchant_id。
- 过渡期：无 token 时允许从 query/header 取 merchant_id（仅 dev/测试），
  上线前必须删除该回退分支，强制走 token。

测试：通过 monkeypatch `app.core.security.wechat_code2session` 替换微信网络调用。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models.merchant import Merchant


ALGO = settings.jwt_algorithm
_oauth2_scheme = HTTPBearer(auto_error=False)


def create_access_token(
    merchant_id: uuid.UUID,
    role: str | None = None,
    staff_id: uuid.UUID | None = None,
    openid: str | None = None,
) -> str:
    """签发 JWT：sub=商户ID，role=角色，staff_id=员工ID（员工身份时），iat/exp 用 UTC。

    P0-1（九轮审计）：新增可选 openid claim，记录「实际使用者的真实微信
    openid」。switch-merchant 给 member 签目标商户 token 时，sub/role 是
    目标商户的 owner 语义，但 openid 仍是 member 本人 —— 下游
    （auth._ensure_wechat_principal）据此区分「摊主本人」与「member 切换
    上下文」。三处签发点（wechat_login / refresh / switch-merchant）都写入；
    worker/测试手工签发不带 openid 时视为无 principal，走过渡期判定。
    """
    now = datetime.now(UTC)
    payload = {
        "sub": str(merchant_id),
        "role": role or "owner",
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_expire_minutes),
        "iss": "qiantan-brain",
    }
    if staff_id is not None:
        payload["staff_id"] = str(staff_id)
    if openid:
        payload["openid"] = openid
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGO)


def decode_access_token(token: str) -> dict:
    """校验签名、过期与签发方，返回 payload；失败抛 401。"""
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGO],
            issuer="qiantan-brain",
            options={"require": ["exp", "sub", "iss"]},
        )
    except jwt.ExpiredSignatureError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已过期，请重新登录",
        ) from err
    except jwt.InvalidTokenError as err:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效令牌",
        ) from err
    return payload


async def wechat_code2session(code: str) -> str:
    """调用微信 jscode2session 换 openid。

    生产需配置 settings.wechat_appid / wechat_secret。
    测试通过 monkeypatch 本函数替换网络调用，避免真实请求。

    Dev 模式（debug=True）：未配置微信凭证时自动使用 mock openid，
    使前端小程序开发环境无需真实 AppID/Secret 即可正常登录。
    """
    # 无微信凭证时的策略：
    #  - dev/test 且 debug=True：生成 mock openid，允许本地开发跑通完整登录流程
    #  - 生产：直接 503，绝不降级（fail-closed）
    # 修复（审计 P1-5）：原仅判 settings.debug，与 debug 默认 True 叠加构成生产认证绕过。
    #  现改为按 app_env 判定，且 mock openid 加入进程级随机盐避免客户端可预测。
    if not settings.wechat_appid or not settings.wechat_secret:
        if settings.app_env in ("development", "test") and settings.debug:
            import hashlib

            # A4-01：dev mock 由「每次随机盐」改为同一 code 稳定派生 openid，
            # 使 E2E / 联调重复登录复用同一商户、不再每次 INSERT 新商户。
            # 仅限 dev/test + debug 分支：生产 fail-closed（下方 503）完全不变；
            # 用固定前缀 + sha256(code) 与真实微信 openid 形态区分。
            mock = hashlib.sha256(f"qiantan-dev:{code}".encode()).hexdigest()
            return f"dev_openid_{mock[:24]}"
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="服务端未配置微信 AppID/Secret",
        )
    url = "https://api.weixin.qq.com/sns/jscode2session"
    params = {
        "appid": settings.wechat_appid,
        "secret": settings.wechat_secret,
        "js_code": code,
        "grant_type": "authorization_code",
    }
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(url, params=params)
        data = resp.json()
    if data.get("errcode"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"微信登录失败: {data.get('errmsg', 'unknown')}",
        )
    openid = data.get("openid")
    if not openid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="微信未返回 openid")
    return openid


# BUG-001：SaaS 门禁豁免路径。欠费/停用租户仍必须能访问订阅、用量、发票，
# 否则连「去哪续费」都看不到；登录/切换商户/健康检查同理不纳入门禁。
# 管理后台（/api/admin/*）、顾客免登录点单（/customer/*）本就不经过
# get_current_merchant，天然在门禁之外。
_SAAS_GATE_EXEMPT_PREFIXES = (
    "/api/v1/tenant/",
    "/api/v1/auth/",
    "/api/v1/staff/login",
    "/api/v1/health",
)


def _plan_feature_map() -> dict[str, str]:
    """解析 PLAN_FEATURE_ENDPOINT_MAP；未配置返回空字典（零行为变化）。"""
    raw = getattr(settings, "plan_feature_endpoint_map", "") or ""
    mapping: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        prefix, feature = part.split("=", 1)
        prefix, feature = prefix.strip(), feature.strip()
        if prefix.startswith("/") and feature:
            mapping[prefix] = feature
    return mapping


async def _enforce_saas_gate(request: Request, db: AsyncSession) -> None:
    """在 get_current_merchant 完成 tenant_id 注入后执行 SaaS 门禁链。

    复用 tenant_context 现成的 require_active_tenant / require_active_subscription，
    避免门禁口径漂移。生产默认开启；dev/test 默认关闭（见 config.saas_gate_enabled），
    保证本地库无订阅数据时不会全站 402，既有测试亦不受影响。
    """
    if not settings.saas_gate_enabled:
        return
    path = request.url.path
    if any(path.startswith(p) for p in _SAAS_GATE_EXEMPT_PREFIXES):
        return

    from app.core.tenant_context import require_active_subscription, require_active_tenant

    # 显式传 db 覆盖 Depends 默认值；tenant_id 已由 set_tenant_id 写入 ContextVar。
    tenant = await require_active_tenant(db=db)
    await require_active_subscription(tenant=tenant, db=db)

    # 门禁 3：套餐功能。映射由产品口径通过环境变量配置，默认空则不拦截。
    feature_map = _plan_feature_map()
    if feature_map:
        from app.core.tenant_context import require_plan_feature

        for prefix, feature in feature_map.items():
            if path.startswith(prefix):
                await require_plan_feature(feature, tenant=tenant, db=db)
                break


async def get_current_merchant(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Merchant:
    """从 Bearer token 解析当前商户。

    安全原则：身份只来自可信凭证（token）。`auth_allow_fallback` 为 True 时
    才允许过渡期从 query/header 取 merchant_id（仅 dev/测试）。生产必须为 False。
    """
    merchant_id: uuid.UUID | None = None
    jti: str | None = None
    token_payload: dict | None = None

    if creds and creds.credentials:
        token_payload = decode_access_token(creds.credentials)
        merchant_id = uuid.UUID(token_payload["sub"])
        jti = token_payload.get("jti")
    elif settings.auth_allow_fallback:
        # ⚠️ 仅 dev/测试过渡：无 token 时从 query/header 取 merchant_id。
        raw = request.query_params.get("merchant_id") or request.headers.get("X-Merchant-Id")
        if raw:
            try:
                merchant_id = uuid.UUID(raw)
            except ValueError:
                merchant_id = None
    # 注意：生产环境（auth_allow_fallback=False）且缺 token → 直接 401，不回退。

    if merchant_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未认证",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 令牌吊销检查（注销后失效）
    if jti and await _is_token_revoked(db, jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="令牌已失效，请重新登录",
        )

    merchant = await db.get(Merchant, merchant_id)
    if merchant is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="商户不存在")

    # 注入 token 信息（仅本次请求内存，不持久化）—— 供 require_permission 等下游使用
    # 修复（审计 P1-7）：让下游从 token 取 role，而非硬编码 "owner"，
    # 避免员工通过省略 X-Staff-Id 头冒充 owner 执行高风险操作。
    if token_payload is not None:
        object.__setattr__(merchant, "_token_role", token_payload.get("role", "owner"))
        object.__setattr__(merchant, "_token_staff_id", token_payload.get("staff_id"))
        # P0-1（九轮审计）：透传 openid claim，供 auth._ensure_wechat_principal
        # 做「摊主本人微信身份」判定（token openid == 商户行 wechat_openid）。
        object.__setattr__(merchant, "_token_openid", token_payload.get("openid"))
    else:
        object.__setattr__(merchant, "_token_role", "owner")
        object.__setattr__(merchant, "_token_staff_id", None)
        object.__setattr__(merchant, "_token_openid", None)

    # ── 注入租户上下文（SaaS 多租户门禁链的入口）──
    # 过渡期：tenant_id 可为空（旧商户未回填），跳过但不阻断
    # 迁移完成后：改为 if merchant.tenant_id is None → 403 FORBIDDEN
    from app.core.tenant_context import set_tenant_id

    set_tenant_id(merchant.tenant_id)

    # ── SaaS 执行门禁（BUG-001）──
    # 停用/删除租户 → 403；无有效订阅/已过期 → 402。豁免路径见
    # _SAAS_GATE_EXEMPT_PREFIXES，生产由 config.saas_gate_enabled 控制。
    await _enforce_saas_gate(request, db)
    return merchant


async def get_merchant_id(merchant: Merchant = Depends(get_current_merchant)) -> uuid.UUID:
    """依赖注入：返回已验证的商户 ID。

    用于路由处理函数签名，FastAPI 会用此依赖提供 merchant_id，
    **忽略** 任何客户端传入的 merchant_id（query/body/header），从根源杜绝越权。
    """
    return merchant.id


async def _is_token_revoked(db: AsyncSession, jti: str) -> bool:
    """查询令牌是否已被吊销（注销）。"""
    from app.models.auth import AuthRevokedToken

    result = await db.execute(select(AuthRevokedToken).where(AuthRevokedToken.jti == jti))
    return result.scalar_one_or_none() is not None


async def revoke_token(db: AsyncSession, jti: str, expires_at=None) -> None:
    """吊销（注销）一个令牌，使其后续请求失效。

    修复（审计 P1-8）：原实现把 tz-aware datetime 直接写入 AuthRevokedToken.expires_at
    （naive TIMESTAMP 列），asyncpg/PostgreSQL 会抛 DataError，导致 logout 500、
    jti 未入吊销表 → 令牌在剩余有效期内继续可用。现与 admin_security.revoke_admin_token
    对齐，归一化为 naive UTC datetime。

    修复（F3 并发同 jti 二次 INSERT 500）：AuthRevokedToken.jti 是 primary key，
    并发 /refresh（或 logout 重放）同 token 时两次 INSERT 同 jti → IntegrityError → 500。
    改为幂等：捕获 IntegrityError 后 rollback，不阻断上层流程（吊销语义已达成）。
    """
    from sqlalchemy.exc import IntegrityError

    from app.models.auth import AuthRevokedToken

    if isinstance(expires_at, (int, float)):
        expires_at = datetime.fromtimestamp(expires_at, tz=UTC)
    if isinstance(expires_at, datetime) and expires_at.tzinfo is not None:
        expires_at = expires_at.astimezone(UTC).replace(tzinfo=None)
    db.add(AuthRevokedToken(jti=jti, expires_at=expires_at))
    try:
        await db.commit()
    except IntegrityError:
        # jti 已存在（并发 refresh / 重复 logout），吊销语义已达成，幂等返回
        await db.rollback()


def merchant_id_from_token(token: str) -> uuid.UUID:
    """供需要 merchant_id 字符串的调用方使用（如日志/审计）。"""
    return uuid.UUID(decode_access_token(token)["sub"])
