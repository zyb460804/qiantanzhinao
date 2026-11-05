"""
SaaS seed script: create default plans, a demo tenant with subscription,
and a platform admin account for web management backend.

Run: python -m scripts.seed_saas

This script is idempotent — re-running skips existing records.
Plans are also seeded by the Alembic migration (h9c0d1e2f3a4), but this
script can be used standalone on databases where migrations were stamped
without executing the data-migration INSERTs.
"""

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.database import async_session, init_db
from app.models.saas import (
    Plan,
    PlatformAdmin,
    Subscription,
    Tenant,
    UsageRecord,
)


# ── 固定 UUID（幂等：重复运行跳过）──
PLAN_FREE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
PLAN_PRO_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
PLAN_ENTERPRISE_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")

# 平台管理员
# 修复（审计 P1-6/P0-2）：生产环境强制通过环境变量传入，不提供默认值；
# 仅开发环境（APP_ENV 未设置或为 development）允许默认口令便于本地试用。
# 2026-10-05：与管理小程序登录页统一账号 —— admin / admin123（两处一致）。
_APP_ENV = os.getenv("APP_ENV", "development").lower()
ADMIN_EMAIL = os.getenv("PLATFORM_ADMIN_EMAIL", "admin")
if _APP_ENV in ("production", "staging"):
    ADMIN_PASSWORD = os.environ.get("PLATFORM_ADMIN_PASSWORD") or ""
    if not ADMIN_PASSWORD:
        raise RuntimeError(
            "生产/预发环境必须通过 PLATFORM_ADMIN_PASSWORD 环境变量设置管理员口令，"
            "禁止使用默认口令。"
        )
else:
    ADMIN_PASSWORD = os.getenv("PLATFORM_ADMIN_PASSWORD", "admin123")


def _bcrypt_hash(password: str) -> str:
    """bcrypt 哈希密码。

    修复（审计 P1-6）：删除 sha256 fallback —— admin_security.verify_password 对非 $2 开头的
    哈希一律返回 False，fallback 会造出永远无法登录的管理员账号（可用性缺陷）。
    bcrypt 已在 requirements.txt 声明（==5.0.0），缺失即报错。
    """
    import bcrypt  # type: ignore

    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


async def seed_plans(db) -> None:
    """创建三档默认套餐（幂等）。"""
    plans = [
        Plan(
            id=PLAN_FREE_ID,
            code="free",
            name="免费版",
            price_monthly=0,
            price_yearly=0,
            max_merchants=1,
            max_api_calls_monthly=1000,
            max_storage_mb=100,
            features={"ai_advisor": False, "vision": False, "edge_device": False},
            is_public=True,
            is_active=True,
            sort_order=0,
        ),
        Plan(
            id=PLAN_PRO_ID,
            code="pro",
            name="专业版",
            price_monthly=99,
            price_yearly=999,
            max_merchants=10,
            max_api_calls_monthly=50000,
            max_storage_mb=5000,
            features={"ai_advisor": True, "vision": True, "edge_device": True},
            is_public=True,
            is_active=True,
            sort_order=1,
        ),
        Plan(
            id=PLAN_ENTERPRISE_ID,
            code="enterprise",
            name="企业版",
            price_monthly=299,
            price_yearly=2999,
            max_merchants=100,
            max_api_calls_monthly=500000,
            max_storage_mb=50000,
            features={
                "ai_advisor": True,
                "vision": True,
                "edge_device": True,
                "white_label": True,
            },
            is_public=True,
            is_active=True,
            sort_order=2,
        ),
    ]
    for plan in plans:
        existing = await db.get(Plan, plan.id)
        if existing is None:
            db.add(plan)
            print(f"  [+] Plan: {plan.code} ({plan.name})")
        else:
            print(f"  [=] Plan: {plan.code} already exists, skip")


async def seed_demo_tenant(db) -> None:
    """确保真实演示租户（slug=default）有套餐与订阅（幂等）。

    BUG-21：原实现再造一套 slug=demo 的平行演示租户 + pro 订阅，与现行
    演示数据完全脱节（真实商户全挂在 slug=default 的默认租户下，该租户
    plan_id=NULL 直接触发 BUG-12 的 fail-open 配额）。改为：
      - 演示租户 = 默认租户（复用 app.routers.auth._get_or_create_default_tenant，
        含 free 套餐兜底绑定，与迁移 b3c4d5e6f7a8 同一固定 UUID）；
      - 订阅幂等性交给 DB：直接 INSERT 一条 trialing 订阅，若该租户已有
        有效订阅（trialing/active/past_due），uq_one_active_sub 部分唯一
        索引触发 IntegrityError → 回滚跳过（已有即不重插）。
    """
    from app.routers.auth import _get_or_create_default_tenant

    tenant = await _get_or_create_default_tenant(db)
    await db.commit()
    print(f"  [=] Tenant: {tenant.name} (slug={tenant.slug})")
    print(f"  [.] Tenant plan_id={tenant.plan_id} (free 兜底见 auth._bind_free_plan)")

    now = datetime.now(UTC)
    subscription = Subscription(
        tenant_id=tenant.id,
        plan_id=tenant.plan_id or PLAN_FREE_ID,
        billing_cycle="monthly",
        status="trialing",
        current_period_start=now,
        current_period_end=now + timedelta(days=30),
        auto_renew=True,
    )
    db.add(subscription)
    try:
        await db.commit()
        print("  [+] Subscription: trialing (monthly)")
    except IntegrityError:
        # uq_one_active_sub 冲突 = 该租户已有有效订阅（幂等跳过）。
        await db.rollback()
        print("  [=] Valid subscription already exists, skip")


async def seed_platform_admin(db) -> None:
    """创建平台管理员账号（幂等）。"""
    result = await db.execute(
        select(PlatformAdmin).where(PlatformAdmin.email == ADMIN_EMAIL)
    )
    if result.scalar_one_or_none() is not None:
        print(f"  [=] Platform admin ({ADMIN_EMAIL}) already exists, skip")
        return

    admin = PlatformAdmin(
        email=ADMIN_EMAIL,
        password_hash=_bcrypt_hash(ADMIN_PASSWORD),
        name="超级管理员",
        role="super_admin",
        is_active=True,
    )
    db.add(admin)
    print(f"  [+] Platform admin: {admin.email} (role={admin.role})")
    print("      [!] 密码为环境变量默认值，生产务必修改 PLATFORM_ADMIN_PASSWORD")


async def main():
    print("=" * 60)
    print("千摊智脑 SaaS 种子数据")
    print("=" * 60)

    await init_db()

    async with async_session() as db:
        print("\n[1/3] 套餐 (Plans)")
        await seed_plans(db)

        print("\n[2/3] 演示租户 (Demo Tenant)")
        await seed_demo_tenant(db)

        print("\n[3/3] 平台管理员 (Platform Admin)")
        await seed_platform_admin(db)

        await db.commit()

    print("\n" + "=" * 60)
    print("[OK] SaaS seed complete!")
    print("     Plans: free / pro / enterprise")
    print("     Demo tenant slug: default (真实演示租户，BUG-21 对齐)")
    print(f"     Admin login: {ADMIN_EMAIL}")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
