"""鉴权路由（P0-1）：微信登录、获取当前商户、刷新令牌 + 多摊位绑定/切换。

小程序流程：
  wx.login() → 拿到 code → POST /api/v1/auth/wechat-login {code}
  → 后端 code2session 换 openid → 绑定/创建 Merchant → 签发 JWT
  → 此后所有请求带 Authorization: Bearer <jwt>

多摊位（MVP）：同一微信号可归属多个商户（每摊位=一商户）。
  - owner 归属：Merchant.wechat_openid（登录即选中，行为与历史完全一致）
  - member 归属：merchant_bindings 表（邀请码兑换建立）
  登录响应 data.merchants 附带可用商户列表；/auth/merchants、
  /auth/switch-merchant、/auth/bindings* 提供列表/切换/绑定能力。
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.rate_limiter import check_binding_redeem_rate_limit, check_wechat_login_rate_limit
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import (
    create_access_token,
    decode_access_token,
    get_current_merchant,
    revoke_token,
    wechat_code2session,
)
from app.database import get_db
from app.models.merchant import Merchant
from app.models.merchant_binding import BindingInvite, MerchantBinding
from app.models.saas import Plan, Tenant
from app.routers.staff import require_role
from app.schemas.auth import (
    LogoutResponse,
    MerchantInfo,
    MerchantUpdateRequest,
    MeResponse,
    RefreshResponse,
    TokenData,
    WechatLoginRequest,
)
from app.schemas.common import AnyResponse
from app.schemas.preferences import (
    prune_assignments,
    validate_assignments,
    validate_zones,
)


router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
_oauth2_scheme = HTTPBearer(auto_error=False)

# 新商户/存量未绑定商户统一落入的默认租户。
# slug 唯一，天然幂等：已存在时直接复用，避免重复建租户。
DEFAULT_TENANT_SLUG = "default"

# BUG-12：默认租户兜底套餐。固定 UUID 与 scripts/seed_saas.py 的
# PLAN_FREE_ID 一致——迁移 b3c4d5e6f7a8 已按该 UUID 建好 free 套餐，
# 此处仅按主键取用，取不到（全新未跑迁移的 create_all 库）才补建。
PLAN_FREE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


async def _bind_free_plan(db: AsyncSession, tenant: Tenant) -> None:
    """租户未绑套餐时兜底绑定 free 套餐（幂等，按主键取套餐）。

    BUG-12：check_quota 已改 fail-closed——limit=0（未绑套餐）一律判超限，
    无套餐租户的全部 QuotaCheck 入口会 429。默认租户承载全部演示/存量商户，
    取得/创建时都必须保证有套餐，否则登录后即不可用。
    """
    if tenant.plan_id is not None:
        return
    plan = await db.get(Plan, PLAN_FREE_ID)
    if plan is None:
        from decimal import Decimal

        plan = Plan(
            id=PLAN_FREE_ID,
            code="free",
            name="免费版",
            price_monthly=Decimal("0"),
            price_yearly=Decimal("0"),
            max_merchants=1,
            max_api_calls_monthly=1000,
            max_storage_mb=100,
            features={"ai_advisor": False, "vision": False, "edge_device": False},
            is_public=True,
            is_active=True,
            sort_order=0,
        )
        db.add(plan)
    tenant.plan_id = plan.id


async def _get_or_create_default_tenant(db: AsyncSession) -> Tenant:
    """获取默认租户；不存在则创建（幂等）。

    并发首次登录时可能同时插入相同 slug，捕获 IntegrityError 后回滚重查，
    返回已由其它请求创建的默认租户。
    """
    result = await db.execute(select(Tenant).where(Tenant.slug == DEFAULT_TENANT_SLUG))
    tenant = result.scalar_one_or_none()
    if tenant is not None:
        # BUG-12：存量默认租户 plan_id=NULL 时自愈绑定 free 套餐。
        await _bind_free_plan(db, tenant)
        return tenant

    tenant = Tenant(
        name="默认租户",
        slug=DEFAULT_TENANT_SLUG,
        status="active",
    )
    db.add(tenant)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        result = await db.execute(select(Tenant).where(Tenant.slug == DEFAULT_TENANT_SLUG))
        tenant = result.scalar_one_or_none()
        if tenant is None:
            raise
    # BUG-12：新建默认租户同样兜底绑定 free 套餐。
    await _bind_free_plan(db, tenant)
    return tenant


def _merchant_to_info(m: Merchant) -> MerchantInfo:
    return MerchantInfo(
        id=str(m.id),
        name=m.name,
        role=m.role,
        business_type=m.business_type,
        location=m.location,
    )


# ── 多摊位（MVP）：同一微信号绑定/切换多个商户 ─────────────────
#
# 归属语义：
#   - owner：Merchant.wechat_openid == openid（登录逻辑不变，仍选它）
#   - member：merchant_bindings 行（owner 在另一摊位签码、本微信号兑换）
# 安全基线：openid 只信当前 token 主体商户行（merchant.wechat_openid），
# 绝不取请求体；switch 签发前必须完成真实归属校验，无归属统一 404。

INVITE_TTL_MINUTES = 10  # 邀请码有效期（分钟）
INVITE_REUSE_WINDOW_SECONDS = 60  # 邀请码签发幂等节流窗口（秒）


class SwitchMerchantRequest(BaseModel):
    """切换摊位请求体（schemas/auth.py 冻结，就地定义）。"""

    merchant_id: str


class RedeemInviteRequest(BaseModel):
    """兑换多摊位邀请码请求体。"""

    code: str


def _utcnow_naive() -> datetime:
    """naive UTC 时间（与 core.security.revoke_token 的归一化约定一致，
    避免 tz-aware datetime 写 naive TIMESTAMP 列抛 DataError）。"""
    return datetime.now(UTC).replace(tzinfo=None)


def _ensure_wechat_principal(merchant: Merchant) -> str:
    """多摊位端点的主体校验：必须是摊主本人的微信身份。

    判定（P0-1 九轮审计修复，堵二段提权）：
    - 员工 token（staff_id / role != owner）一律 403：否则收银员可借
      switch-merchant 拿到摊主其它摊位的 owner token（跨摊位提权）；
    - token 携带 openid claim（wechat_login / refresh / switch-merchant
      三处签发点均写入请求者真实 openid）时，claim 必须等于当前商户行的
      wechat_openid —— 即「摊主本人用自己微信登录的 token」。member 经
      binding 切换拿到的 token（sub/role 是目标商户 owner 语义、openid
      是 member 自己）在此被拦截 → 403「仅摊主本人可管理多摊位」，
      member 只能做日常经营，不能列/切/签码摊主的摊位；
    - 过渡期回退：claim 缺失（历史存量 token、worker/测试手工签发）时，
      保持与旧行为等价的判定 —— 商户行 wechat_openid 非空即放行。
      服务器侧新签 token 必带 claim，该回退不构成提权面；待存量 token
      全部过期后可收紧为强制要求 claim 存在。

    返回值即 openid（绑定主体，不信任请求体）；调用方据此做归属校验
    与 binding 写入。
    """
    role = getattr(merchant, "_token_role", None) or merchant.role
    staff_id = getattr(merchant, "_token_staff_id", None)
    if staff_id is not None or role != "owner":
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="仅摊主本人可管理多摊位",
        )
    if not merchant.wechat_openid:
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="当前商户未绑定微信身份",
        )
    token_openid = getattr(merchant, "_token_openid", None)
    if token_openid is not None and token_openid != merchant.wechat_openid:
        # member 经 switch 得到的 token：role/sub 是目标商户 owner 语义，
        # 但 openid 是 member 本人 ≠ 商户行 owner openid → 不是摊主本人。
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="仅摊主本人可管理多摊位",
        )
    return merchant.wechat_openid


async def _list_merchant_choices(
    db: AsyncSession, openid: str, current_merchant_id: uuid.UUID
) -> list[dict]:
    """微信号可用商户列表：owner（openid 归属）∪ member（binding）。

    is_current 标记 token 当前指向的商户；同一商户既有 owner 归属又有
    binding 时以 owner 为准去重；member 条目按绑定时间排序展示。
    """
    choices: dict[uuid.UUID, dict] = {}

    result = await db.execute(select(Merchant).where(Merchant.wechat_openid == openid))
    for m in result.scalars():
        choices[m.id] = {
            "merchant_id": str(m.id),
            "name": m.name,
            "role": "owner",
            "is_current": m.id == current_merchant_id,
        }

    result = await db.execute(
        select(Merchant, MerchantBinding.display_name)
        .join(MerchantBinding, MerchantBinding.merchant_id == Merchant.id)
        .where(MerchantBinding.wechat_openid == openid)
        .order_by(MerchantBinding.created_at)
    )
    for m, display_name in result.all():
        if m.id in choices:
            continue  # owner 归属优先，避免同商户双条目
        choices[m.id] = {
            "merchant_id": str(m.id),
            "name": display_name or m.name,
            "role": "member",
            "is_current": m.id == current_merchant_id,
        }
    return list(choices.values())


@router.post("/wechat-login", response_model=AnyResponse)
async def wechat_login(
    body: WechatLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """微信小程序登录：code → openid → 绑定/创建商户 → 签发 JWT。

    加固（QA P2 修复）：
      - code 形态校验在 WechatLoginRequest schema 完成（trim 后非空、
        ≤128 字符、字符白名单），非法输入 422，不会进入本函数；
      - 进入本函数前先做 IP 维度滑动窗口频控（60 秒 10 次，成功与失败
        都计数），阻断"任意 code 批量创建商户"的资源滥用。dev 环境的
        mock 登录特性保留：合法 code 仍可换 mock openid 正常登录。

    多摊位（MVP，向后兼容）：token 仍签给原逻辑选中的商户（openid 的
    owner 商户；无则新建，行为与历史完全一致）；响应 data 追加
    merchants 列表（owner ∪ member 归属）。响应信封从
    ApiResponse[LoginData] 放宽为 AnyResponse —— schemas/auth.py 冻结，
    新增字段需绕过 response_model 过滤；既有字段（token/expires_in/
    is_new/merchant）的取值与序列化结构保持逐字段一致。
    """
    # 频控先行：超限 429，不再触碰 code2session 与数据库
    await check_wechat_login_rate_limit(request)
    openid = await wechat_code2session(body.code)

    # 按 openid 查找已绑定商户；没有则创建（默认摊主角色）
    result = await db.execute(select(Merchant).where(Merchant.wechat_openid == openid))
    merchant = result.scalar_one_or_none()
    is_new = False
    if merchant is None:
        # 新商户必须绑定默认租户；先确保默认租户存在，再创建商户。
        tenant = await _get_or_create_default_tenant(db)
        merchant = Merchant(
            name=f"摊主{openid[-6:]}",
            wechat_openid=openid,
            role="owner",
            tenant_id=tenant.id,
        )
        db.add(merchant)
        try:
            await db.flush()
            is_new = True
        except IntegrityError:
            # 修复（F4）：并发首次登录同一 openid 时，另一个 session 已 INSERT
            # → IntegrityError（wechat_openid UNIQUE 约束）。rollback 后重新 SELECT
            # 取已建 Merchant，避免 500。
            await db.rollback()
            merchant = (
                await db.execute(select(Merchant).where(Merchant.wechat_openid == openid))
            ).scalar_one_or_none()
            if merchant is None:
                raise  # 不该发生 — IntegrityError 说明 UNIQUE 约束被另一并发请求触发
            # 并发商户可能由旧版本代码创建（tenant_id 为空），补绑默认租户。
            if merchant.tenant_id is None:
                tenant = await _get_or_create_default_tenant(db)
                merchant.tenant_id = tenant.id
    elif merchant.tenant_id is None:
        # 存量老商户登录时自动补绑默认租户（幂等，避免重复建）。
        tenant = await _get_or_create_default_tenant(db)
        merchant.tenant_id = tenant.id

    await db.commit()
    await db.refresh(merchant)

    # 多摊位：该微信号可用的商户列表（owner 归属必含刚选中的 merchant）
    merchants = await _list_merchant_choices(db, openid, merchant.id)

    # P0-1（九轮审计）：token 写入请求者真实 openid —— 多摊位主体校验依据。
    token = create_access_token(merchant.id, merchant.role, openid=openid)
    return AnyResponse(
        code=0,
        data={
            "token": token,
            "expires_in": settings.jwt_expire_minutes * 60,
            "is_new": is_new,
            "merchant": _merchant_to_info(merchant).model_dump(),
            "merchants": merchants,
        },
    )


@router.get("/me", response_model=MeResponse)
async def me(merchant: Merchant = Depends(get_current_merchant)):
    """返回当前登录商户信息（身份来自 token）。"""
    return MeResponse(code=0, data=_merchant_to_info(merchant))


@router.put("/me", response_model=MeResponse)
async def update_me(
    body: MerchantUpdateRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _role=Depends(require_role("owner", "manager")),
):
    """更新当前商户信息。

    BUG-23：name/business_type/location 与 staff/catalog 同款净化 + 限长
    （模型列 String(100)/String(50)/String(200)），此前裸取直落 Merchant 表，
    存储型 XSS 载荷与超长脏数据绕过 B-F01 全站净化链。
    """
    if body.name is not None:
        new_name = _sanitize_display_name(body.name)
        if not new_name:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.PARAM_MISSING,
                detail="商户名称不能为空",
            )
        if len(new_name) > 100:
            raise HTTPException(status_code=422, detail="商户名称不能超过 100 个字")
        merchant.name = new_name
    if body.business_type is not None:
        business_type = _sanitize_display_name(body.business_type) or None
        if business_type and len(business_type) > 50:
            raise HTTPException(status_code=422, detail="经营类型不能超过 50 个字")
        merchant.business_type = business_type
    if body.location is not None:
        location = _sanitize_display_name(body.location) or None
        if location and len(location) > 200:
            raise HTTPException(status_code=422, detail="摊位位置不能超过 200 个字")
        merchant.location = location
    await db.commit()
    await db.refresh(merchant)
    return MeResponse(code=0, data=_merchant_to_info(merchant))


@router.post("/refresh", response_model=RefreshResponse)
async def refresh(
    merchant: Merchant = Depends(get_current_merchant),
    creds: HTTPAuthorizationCredentials | None = Depends(_oauth2_scheme),
    db: AsyncSession = Depends(get_db),
):
    """用有效 token 换发新 token，并吊销旧 token。

    修复（审计 H1）：原实现签发新 token 后旧 token 仍有效，构成 token 泄露窗口。
    现在签发新 token 前先吊销旧 token 的 jti，实现"刷新即轮转"语义。

    修复（F1 权限提升）：原实现用 `merchant.role`（DB 列）签新 token，而
    wechat_login 硬编码 role="owner"，所有微信登录商户的 DB 列恒为 "owner"。
    员工（cashier）通过 /staff/login 拿到带 staff_id claim 的 cashier token 后，
    调 /refresh 会被签成 owner + 无 staff_id 的新 token —— 等同权限提升为摊主全权，
    且旧 token 已被吊销，员工被迫用新 owner token。现从 token claim 读 role/staff_id
    原样轮转，保持员工身份。
    """
    # 提取旧 token 的 jti 并吊销（旧 token 无效不阻断 refresh，幂等）
    if creds and creds.credentials:
        try:
            payload = decode_access_token(creds.credentials)
            jti = payload.get("jti")
            exp = payload.get("exp")
            if jti:
                await revoke_token(db, str(jti), exp)
        except HTTPException:
            pass  # 旧 token 已过期/无效，不阻断 refresh 流程
    # 从当前请求的 token claim 读 role/staff_id，避免员工 refresh 后被升级为 owner；
    # P0-1（九轮审计）：openid claim 同样原样轮转 —— member 切换上下文的 token
    # refresh 后仍是 member 语义（管理端点继续 403），摊主本人 token 保持可用。
    new_role = getattr(merchant, "_token_role", None) or merchant.role
    new_staff_id = getattr(merchant, "_token_staff_id", None)
    new_openid = getattr(merchant, "_token_openid", None)
    token = create_access_token(
        merchant.id, role=new_role, staff_id=new_staff_id, openid=new_openid
    )
    return RefreshResponse(
        code=0,
        data=TokenData(token=token, expires_in=settings.jwt_expire_minutes * 60),
    )


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    creds: HTTPAuthorizationCredentials | None = Depends(_oauth2_scheme),
    db: AsyncSession = Depends(get_db),
):
    """注销：吊销当前令牌，使其后续请求立即失效。

    无 token 也可调用（幂等），便于客户端清理本地状态。
    """
    if creds and creds.credentials:
        try:
            payload = decode_access_token(creds.credentials)
            jti = payload.get("jti")
            if jti:
                await revoke_token(db, str(jti), payload.get("exp"))
        except HTTPException:
            pass  # 令牌已无效，注销幂等成功
    return LogoutResponse(code=0, message="已退出登录")


@router.get("/me/preferences", response_model=AnyResponse)
async def get_preferences(
    merchant: Merchant = Depends(get_current_merchant),
):
    """获取当前商户的经营偏好设置（方言、营业时段、城市、风险偏好等）。

    R2 G4：追加分区字典 zones 与 SKU 归属 zone_assignments。旧数据无这两个
    键时给空值，前端分区筛选不生效；脏类型也降级为空值，绝不把非 list/dict
    回显给客户端。
    """
    prefs = merchant.preferences or {}
    zones = prefs.get("zones")
    if not isinstance(zones, list):
        zones = []
    zone_assignments = prefs.get("zone_assignments")
    if not isinstance(zone_assignments, dict):
        zone_assignments = {}
    return {
        "code": 0,
        "data": {
            "voice_dialect": prefs.get("voice_dialect", "mandarin"),
            "business_hours": prefs.get("business_hours", "morning"),
            # 两个历史键统一到 push_enabled：摊位设置写 notification_enabled、
            # 推送模块读 push_enabled，曾导致「关掉提醒仍然推送」。
            "push_enabled": prefs.get("push_enabled", prefs.get("notification_enabled", True)),
            "notification_enabled": prefs.get(
                "notification_enabled", prefs.get("push_enabled", True)
            ),
            "risk_profile": prefs.get("risk_profile", "neutral"),
            "merchant_city": prefs.get("merchant_city", "上海"),
            # 每日营收目标（0 = 未设置）。存 preferences JSON，无需单独建表。
            "daily_revenue_target": prefs.get("daily_revenue_target", 0),
            # R2 G4：分区字典与 SKU 归属（preferences JSON 内，零新增表）。
            "zones": zones,
            "zone_assignments": zone_assignments,
        },
    }


@router.put("/me/preferences", response_model=AnyResponse)
async def update_preferences(
    body: dict = Body(...),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _role=Depends(require_role("owner", "manager")),
):
    """更新当前商户的经营偏好设置。存入 merchant.preferences JSON 字段。

    P-01（R5）：先在本事务内对商户行加 FOR UPDATE 行锁并重新加载最新
    preferences，再基于锁内值做白名单增量合并，消除并发 PUT 丢更新。
    """
    allowed_keys = {
        "voice_dialect",
        "business_hours",
        "notification_enabled",
        "push_enabled",
        "risk_profile",
        "merchant_city",
        "daily_revenue_target",
        # R2 G4：分区字典 / SKU 归属（追加可选字段，旧请求零影响）。
        "zones",
        "zone_assignments",
    }
    # ── P-01（R5）：事务内先锁商户行，再基于「锁内读到的最新 preferences」
    # 做增量合并，消除并发 PUT 的 read-modify-write 丢更新 ──────────────────
    # 商户 id 只取 get_current_merchant 已认证对象 merchant.id，
    # 绝不信任请求体 / 请求头里的任何 merchant/tenant id。
    #
    # 双库行为（如实说明，不伪称两库都有锁）：
    #   - PostgreSQL 生产库：SELECT ... FOR UPDATE 真实加行锁，把同一商户的
    #     并发 PUT 串行化；锁等待结束后这条 SELECT 读到前一事务已提交的
    #     最新 preferences，增写才不会覆盖对方刚保存的字段（PG 生效）。
    #   - SQLite 开发/测试库：方言静默忽略 FOR UPDATE（无行锁），靠单连接
    #     事务串行化；并发正确性由 PG 行锁保证，测试用顺序 / 事务交错的
    #     read-modify-write 模拟验证语义，不伪造真实并发。
    #
    # execution_options(populate_existing=True)：强制用锁内 SELECT 的结果刷新
    # identity map 中已由鉴权依赖 db.get 加载的 merchant 实例；否则即便 SQL
    # 读到最新值，ORM 仍返回注入时的旧快照，合并照样丢更新。
    locked = await db.scalar(
        select(Merchant)
        .where(Merchant.id == merchant.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        # 鉴权依赖已保证商户存在；无行可锁时须显式失败，不静默放行。
        raise HTTPException(status_code=404, detail="商户不存在")

    # 必须拷贝：直接原地修改再赋回同一对象，SQLAlchemy 不会把 JSON 列标记为脏，
    # 导致「第二次修改偏好不落库」（daily target 用例已复现）。
    current = dict(locked.preferences or {})
    # push_enabled 与 notification_enabled 互为别名，同时写入，兼容新旧客户端。
    if "push_enabled" in body or "notification_enabled" in body:
        enabled = bool(body.get("push_enabled", body.get("notification_enabled")))
        current["push_enabled"] = enabled
        current["notification_enabled"] = enabled
    for key in allowed_keys:
        if key not in body or key in (
            "push_enabled",
            "notification_enabled",
            "zones",
            "zone_assignments",
        ):
            continue
        if key == "daily_revenue_target":
            # 0 = 清除目标；上限与前端/金额口径一致（1000 万）
            try:
                target = float(body[key])
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="每日目标需为数字") from None
            if not (0 <= target <= 1e7):
                raise HTTPException(status_code=422, detail="每日目标需在 0~1000 万之间")
            current[key] = target
        else:
            current[key] = body[key]

    # R2 G4：分区字典 / SKU 归属校验。只在本请求显式提交这两个键时才触发，
    # 旧请求（只含方言/城市/目标等）完全走原有路径，零回归。
    # 租户隔离：数据只写 get_current_merchant 返回的 merchant.preferences，
    # 绝不信任请求体里的任何 merchant/tenant id；写操作沿用原有
    # require_role("owner", "manager") 门禁，未放宽。
    if "zones" in body or "zone_assignments" in body:
        effective_zones = body["zones"] if "zones" in body else current.get("zones", [])
        effective_assignments = (
            body["zone_assignments"]
            if "zone_assignments" in body
            else current.get("zone_assignments", {})
        )
        try:
            zones_clean = validate_zones(effective_zones)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        valid_ids = {z["id"] for z in zones_clean}
        try:
            if "zone_assignments" in body:
                # 客户端显式提交的指派：悬空引用一律 422。
                assignments_clean = validate_assignments(effective_assignments, valid_ids)
            else:
                # 只改了 zones（如删分区）：旧指派里指向已删分区的项自动剔除，
                # 保持库内数据自洽，不因历史悬空引用误报 422。
                assignments_clean = prune_assignments(effective_assignments, valid_ids)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        current["zones"] = zones_clean
        current["zone_assignments"] = assignments_clean

    locked.preferences = current
    await db.commit()
    return {"code": 0, "data": current}


# ── 多摊位端点：列表 / 切换 / 邀请 / 兑换 / 我的绑定 ────────────


@router.get("/merchants", response_model=AnyResponse)
async def list_my_merchants(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """列出当前微信号可用的商户（多摊位切换器数据源）。

    归属 = owner（token 主体商户行上的 wechat_openid）∪ member（bindings）。
    is_current 标记当前 token 指向的商户。
    """
    openid = _ensure_wechat_principal(merchant)
    merchants = await _list_merchant_choices(db, openid, merchant.id)
    return AnyResponse(code=0, data=merchants)


@router.post("/switch-merchant", response_model=AnyResponse)
async def switch_merchant(
    body: SwitchMerchantRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """切换当前操作摊位：真实归属校验通过后签发目标商户 token。

    安全要点：
      - 归属校验先行：目标商户 wechat_openid == 当前 openid（owner）或
        存在对应 merchant_bindings 行（member），二者皆无 → 404，
        与"商户不存在"同文案，不泄漏目标商户的存在性；
      - openid 取自当前 token 主体商户行，不信任请求体；
      - 员工 token 一律 403（防止收银员跨摊位拿 owner token 提权）。
    响应结构与 wechat-login 一致（含 merchants，is_current 指向目标）。
    """
    openid = _ensure_wechat_principal(merchant)

    try:
        target_id = uuid.UUID(body.merchant_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="商户不存在") from None

    target = await db.get(Merchant, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="商户不存在")

    if target.wechat_openid != openid:
        bound = await db.execute(
            select(MerchantBinding).where(
                MerchantBinding.wechat_openid == openid,
                MerchantBinding.merchant_id == target_id,
            )
        )
        if bound.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="商户不存在")

    # P0-1（九轮审计）：签给目标商户的 token 携带**请求者本人** openid。
    # member 经 binding 切来的 token（openid=自己 ≠ 目标商户 owner openid）
    # 会被 _ensure_wechat_principal 拦在管理端点外 —— 只能日常经营；
    # 摊主本人切自己的摊位则 openid 相等，管理端点继续可用。
    token = create_access_token(target.id, target.role, openid=openid)
    merchants = await _list_merchant_choices(db, openid, target.id)
    return AnyResponse(
        code=0,
        data={
            "token": token,
            "expires_in": settings.jwt_expire_minutes * 60,
            "is_new": False,
            "merchant": _merchant_to_info(target).model_dump(),
            "merchants": merchants,
        },
    )


@router.post("/bindings/invite", response_model=AnyResponse)
async def create_binding_invite(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """为当前商户签发多摊位绑定邀请码（仅摊主本人，10 分钟有效）。

    幂等节流：60 秒内重复请求返回同一张未过期、未使用的邀请码
    （防抖动 + 防刷码）。code 形如 secrets.token_hex(5).upper()，
    10 个大写十六进制字符。
    """
    _ensure_wechat_principal(merchant)
    now = _utcnow_naive()

    result = await db.execute(
        select(BindingInvite)
        .where(
            BindingInvite.merchant_id == merchant.id,
            BindingInvite.used_at.is_(None),
            BindingInvite.expires_at > now,
            BindingInvite.created_at >= now - timedelta(seconds=INVITE_REUSE_WINDOW_SECONDS),
        )
        .limit(1)
    )
    invite = result.scalar_one_or_none()

    if invite is None:
        # code 撞唯一键时重试（16^10 空间，概率可忽略，3 次足够）
        for _ in range(3):
            invite = BindingInvite(
                merchant_id=merchant.id,
                code=secrets.token_hex(5).upper(),
                expires_at=now + timedelta(minutes=INVITE_TTL_MINUTES),
                created_at=now,
            )
            db.add(invite)
            try:
                await db.flush()
                break
            except IntegrityError:
                await db.rollback()
                invite = None
        if invite is None:
            raise HTTPException(status_code=500, detail="邀请码生成失败，请稍后重试")

    await db.commit()
    await db.refresh(invite)
    return AnyResponse(
        code=0,
        data={"code": invite.code, "expires_at": invite.expires_at.isoformat()},
    )


@router.post("/bindings/redeem", response_model=AnyResponse)
async def redeem_binding_invite(
    body: RedeemInviteRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """兑换邀请码：把当前微信号绑为目标商户的 member。

    校验顺序（决定幂等 vs 报错）：
      0. IP 频控（BUG-26）：60 秒 10 次，成功与失败都计数 —— code 为
         secrets.token_hex(5) 10 位 hex，无频控时可被登录态高速碰撞
      1. code 不存在 → 400「邀请码无效」
      2. 已过期（expires_at <= now）→ 400「邀请码已过期」
      3. 当前 openid 已 owner/member 归属目标商户 → 幂等成功返回
         （覆盖"同一 code 重复兑换"场景：首次兑换已消费 code 并建 binding）
      4. code 已被他人使用（used_at 非空）→ 400「邀请码已被使用」
      5. 建立 binding + 标记 code used_at → 成功

    并发兜底：UNIQUE(wechat_openid, merchant_id) 冲突时回滚按幂等成功处理。
    """
    # BUG-26：与 staff/login、wechat-login 同款频控（滑动窗口，见
    # rate_limiter.check_binding_redeem_rate_limit）。
    await check_binding_redeem_rate_limit(request)
    openid = _ensure_wechat_principal(merchant)
    code = body.code.strip().upper()
    now = _utcnow_naive()

    result = await db.execute(select(BindingInvite).where(BindingInvite.code == code))
    invite = result.scalar_one_or_none()
    if invite is None:
        raise HTTPException(status_code=400, detail="邀请码无效")
    if invite.expires_at <= now:
        raise HTTPException(status_code=400, detail="邀请码已过期")

    target = await db.get(Merchant, invite.merchant_id)
    if target is None:
        # 邀请码指向的商户已被删除：与无效码同等对待
        raise HTTPException(status_code=400, detail="邀请码无效")

    already_bound = target.wechat_openid == openid
    if not already_bound:
        result = await db.execute(
            select(MerchantBinding).where(
                MerchantBinding.wechat_openid == openid,
                MerchantBinding.merchant_id == target.id,
            )
        )
        already_bound = result.scalar_one_or_none() is not None

    if not already_bound and invite.used_at is not None:
        raise HTTPException(status_code=400, detail="邀请码已被使用")

    if not already_bound:
        db.add(MerchantBinding(wechat_openid=openid, merchant_id=target.id))
        invite.used_at = now
        try:
            await db.commit()
        except IntegrityError:
            # 并发重复兑换：唯一约束兜底，另一请求已建 binding → 幂等成功
            await db.rollback()

    merchants = await _list_merchant_choices(db, openid, merchant.id)
    return AnyResponse(
        code=0,
        data={
            "merchant_id": str(target.id),
            "name": target.name,
            "merchants": merchants,
        },
    )


@router.get("/bindings", response_model=AnyResponse)
async def list_my_bindings(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """我的 member 绑定列表（不含 owner 归属的当前商户）。"""
    openid = _ensure_wechat_principal(merchant)
    result = await db.execute(
        select(MerchantBinding, Merchant)
        .join(Merchant, MerchantBinding.merchant_id == Merchant.id)
        .where(MerchantBinding.wechat_openid == openid)
        .order_by(MerchantBinding.created_at)
    )
    data = [
        {
            "merchant_id": str(m.id),
            "name": b.display_name or m.name,
            "display_name": b.display_name,
            "created_at": b.created_at.isoformat(),
        }
        for b, m in result.all()
    ]
    return AnyResponse(code=0, data=data)
