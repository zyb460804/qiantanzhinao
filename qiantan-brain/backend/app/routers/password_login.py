"""账号密码登录（演示/开发环境专用）— /api/v1/auth/password-login。

为什么独立成文件：dev 模式的 mock openid 带进程级随机盐（审计 P1-5），
每次 wechat-login 都会创建新商户——小程序「一刷新（清缓存/401 重登）
数据就没了」的根因。本路由登录到 settings 指定的固定演示商户
（DEMO_MERCHANT_ID），清缓存后重新登录也能回到原摊位数据。

安全口径（与 wechat_code2session 的 dev mock 完全一致，fail-closed）：
- 仅 app_env 属 development/test 且 debug=True 时可用，否则 403，
  不因配置疏忽把后门带进生产；
- 账号/密码来自 settings（DEMO_LOGIN_USERNAME/DEMO_LOGIN_PASSWORD，
  默认 admin/admin123，可环境变量覆盖），core/demo_auth 常数时间比较；
- 复用微信登录同款 IP 滑动窗口频控，防在线暴力枚举；
- 商户定位用主键 db.get（settings 固定 UUID），不存在任何
  拼接/比较型查询面；商户缺失时按该主键补建。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.demo_auth import verify_demo_credentials
from app.core.rate_limiter import check_wechat_login_rate_limit
from app.core.security import create_access_token
from app.database import get_db
from app.models.merchant import Merchant
from app.routers.auth import (
    _get_or_create_default_tenant,
    _list_merchant_choices,
    _merchant_to_info,
)
from app.schemas.auth import PasswordLoginRequest
from app.schemas.common import AnyResponse


router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.post("/password-login", response_model=AnyResponse)
async def password_login(
    body: PasswordLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """账号密码换 JWT：登录到固定演示商户，响应结构与 wechat-login 逐字段一致。"""
    if not (settings.app_env in ("development", "test") and settings.debug):
        raise HTTPException(status_code=403, detail="账号密码登录仅在开发环境可用")
    await check_wechat_login_rate_limit(request)

    if not verify_demo_credentials(body.username, body.password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    # 固定演示商户：主键直取（settings 配置的 UUID），不存在则按主键补建
    demo_id = uuid.UUID(settings.demo_merchant_id)
    merchant = await db.get(Merchant, demo_id)
    is_new = False
    if merchant is None:
        tenant = await _get_or_create_default_tenant(db)
        merchant = Merchant(
            id=demo_id,
            name="演示摊位",
            wechat_openid="dev_demo_owner",
            role="owner",
            tenant_id=tenant.id,
        )
        db.add(merchant)
        try:
            await db.flush()
            is_new = True
        except IntegrityError:
            # 并发首次登录：另一 session 已按同主键 INSERT，回滚重取
            await db.rollback()
            merchant = await db.get(Merchant, demo_id)
            if merchant is None:
                raise

    await db.commit()
    await db.refresh(merchant)

    if merchant.wechat_openid:
        merchants = await _list_merchant_choices(db, merchant.wechat_openid, merchant.id)
    else:
        merchants = [
            {
                "merchant_id": str(merchant.id),
                "name": merchant.name,
                "role": "owner",
                "is_current": True,
            }
        ]
    token = create_access_token(merchant.id, merchant.role, openid=merchant.wechat_openid)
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
