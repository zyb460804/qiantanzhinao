"""后台任务 Worker — APScheduler 定时任务调度。

启动方式: python -m app.worker

职责:
  - 订阅到期提醒与自动过期
  - 账单周期生成
  - 配额月度重置
  - 租户试用到期自动停服
  - 过期 Token 清理
  - 审计日志归档
  - 离线同步死信队列定时重放
  - 经营事件订阅消息推送（PRD docs/prd-daily-report-push.md R3，营业时段每小时）

架构:
  - AsyncIOScheduler 在独立线程运行
  - 每个 Job 使用独立 DB session
  - Redis 分布式锁防止多 Worker 重复执行（可选）
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import signal
import sys
import uuid
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import delete, select, update

from app.config import settings
from app.core.invoicing import get_overlapping_invoice, insert_invoice
from app.core.plan_rules import is_free_plan
from app.core.timezone import utc_now
from app.database import async_session
from app.models.auth import AuthRevokedToken
from app.models.dead_letter import DeadLetterEvent
from app.models.idempotency import IdempotencyRecord
from app.models.merchant import Merchant
from app.models.push import PushConsent
from app.models.saas import (
    Invoice,
    Plan,
    Subscription,
    Tenant,
)
from app.services.audit_archiver import archive_old_audit_logs
from app.services.offline_sync import replay_dead_letter
from app.services.push_notice import (
    TEMPLATE_KEY_BIZ_NOTICE,
    process_merchant_push,
    push_enabled,
)
from app.services.state_machine import validate_invoice_transition


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [worker] %(levelname)s %(message)s",
)
logger = logging.getLogger("qiantan.worker")

scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")

# 业务调度时区：所有 CronTrigger 显式钉在 CST（BE-033），不受容器本地时区（通常 UTC）影响。
SCHEDULER_TZ = "Asia/Shanghai"

# ═══════════════════════════════════════════════════════════════
# Redis 分布式锁（BE-033）：多 Worker 副本同时在线时，同一任务同一时刻只有一个实例执行。
# 仅当 RATE_LIMIT_BACKEND=redis 时启用；Redis 不可用/未配置则降级为本地单实例直接执行。
# ═══════════════════════════════════════════════════════════════

_JOB_LOCK_PREFIX = "qiantan:worker:lock:"
_RELEASE_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _redis_lock_enabled() -> bool:
    return os.getenv("RATE_LIMIT_BACKEND", "memory").lower() == "redis"


async def _acquire_job_lock(name: str, ttl_s: int):
    """尝试获取任务锁。返回 (client, token)；无需加锁返回 (None, "")；被占用返回 (None, None)。"""
    if not _redis_lock_enabled():
        return None, ""
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(
            os.getenv("RATE_LIMIT_REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True,
        )
        token = uuid.uuid4().hex
        acquired = await client.set(_JOB_LOCK_PREFIX + name, token, nx=True, ex=ttl_s)
        if acquired:
            return client, token
        await client.aclose()
        return None, None
    except Exception:  # noqa: BLE001 — Redis 故障降级为直接执行，宁可偶发重复也不停摆
        logger.warning("job lock backend unavailable, run %s without lock", name, exc_info=True)
        return None, ""


def locked_job(name: str, ttl_s: int = 600):
    """为定时任务加 Redis 分布式锁，注册调度时包装；直接调用原函数（测试）不受影响。"""

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            client, token = await _acquire_job_lock(name, ttl_s)
            if token is None:
                logger.info("job %s skipped: lock held by another worker", name)
                return None
            try:
                return await fn(*args, **kwargs)
            finally:
                if client is not None:
                    try:
                        await client.eval(_RELEASE_LOCK_LUA, 1, _JOB_LOCK_PREFIX + name, token)
                        await client.aclose()
                    except Exception:  # noqa: BLE001
                        logger.warning("release job lock %s failed", name, exc_info=True)

        return wrapper

    return decorator


# ═══════════════════════════════════════════════════════════════
# 定时任务定义
# ═══════════════════════════════════════════════════════════════


async def check_trial_expiry():
    """每小时检查试用到期租户 → 切换为 active 或 expired。"""
    async with async_session() as db:
        now = utc_now()
        result = await db.execute(
            select(Tenant).where(
                Tenant.status == "trial",
                Tenant.trial_ends_at.isnot(None),
                Tenant.trial_ends_at <= now + timedelta(hours=1),
            )
        )
        expiring = result.scalars().all()

        for tenant in expiring:
            if tenant.trial_ends_at <= now:
                # 试用到期 → 检查是否有有效订阅
                sub_result = await db.execute(
                    select(Subscription).where(
                        Subscription.tenant_id == tenant.id,
                        Subscription.status.in_(("active", "trialing")),
                    )
                )
                # 免费档是永久权益（plan_rules）：没有有效订阅也不算过期——
                # 否则免费租户在管理端会被标成「已过期」，与门禁的放行口径打架
                on_free_plan = is_free_plan(
                    await db.get(Plan, tenant.plan_id) if tenant.plan_id is not None else None
                )
                if sub_result.scalar_one_or_none() or on_free_plan:
                    tenant.status = "active"
                    logger.info("tenant=%s 试用到期，订阅有效或免费套餐，切换为 active", tenant.id)
                else:
                    tenant.status = "expired"
                    logger.info("tenant=%s 试用到期，无有效订阅，切换为 expired", tenant.id)
            else:
                logger.info("tenant=%s 试用即将在 %s 到期", tenant.id, tenant.trial_ends_at)

        await db.commit()


def _as_naive_utc(value: datetime | None) -> datetime | None:
    """DB 时间列为 naive UTC；存量行可能带 tz（seed 用的是 aware datetime），比较前归一。"""
    if value is None:
        return None
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


async def _roll_free_plan_subscriptions(db, now: datetime) -> int:
    """¥0 套餐的 trialing/active 订阅到了周期末：不逾期，转 active 并把周期滚到未来。

    付费套餐靠「续期票已付 → 推进周期」续命；¥0 套餐没有可付的票（出票也
    无人会去标记已付），如果照搬到期即 past_due，免费摊主试用期满就被 402。
    这里把免费订阅的周期按计费周期长度（月 30 天 / 年 365 天）整段前移，直到
    周期末晚于 now——worker 停跑数月后重启也能一次补齐。返回滚动的订阅数。
    """
    ended = (
        await db.scalars(
            select(Subscription).where(
                Subscription.status.in_(("trialing", "active")),
                Subscription.current_period_end.isnot(None),
                now >= Subscription.current_period_end,
            )
        )
    ).all()
    rolled = 0
    for sub in ended:
        if not is_free_plan(await db.get(Plan, sub.plan_id)):
            continue  # 付费套餐交给后续 past_due 扫描
        cycle_days = 365 if sub.billing_cycle == "yearly" else 30
        end = _as_naive_utc(sub.current_period_end)
        start = _as_naive_utc(sub.current_period_start) or end
        guard = 0
        while end is not None and end <= now and guard < 240:  # 240 期 = 月付 20 年，防脏数据死循环
            start = end
            end = end + timedelta(days=cycle_days)
            guard += 1
        sub.status = "active"
        sub.current_period_start = start
        sub.current_period_end = end
        rolled += 1
        logger.info("subscription=%s 免费套餐周期已滚动至 %s（不逾期）", sub.id, end)
    return rolled


async def check_subscription_expiry():
    """每天检查订阅状态，处理过期、逾期。"""
    async with async_session() as db:
        now = utc_now()

        # 0) 免费套餐订阅到期不逾期：先滚周期并转 active。
        #    必须先于 1)——否则同一轮扫描会把免费版的 trialing 直接标 past_due。
        await _roll_free_plan_subscriptions(db, now)
        await db.commit()

        # 1) active/trialing 订阅 → period_end 已过 → 标记 past_due（仅付费套餐）
        #    免费套餐即使漏滚（如套餐行被删导致判不出免费以外的异常路径）也不在此兜底逾期
        free_plan_ids = select(Plan.id).where(Plan.price_monthly <= 0, Plan.price_yearly <= 0)
        await db.execute(
            update(Subscription)
            .where(
                Subscription.status.in_(("active", "trialing")),
                Subscription.current_period_end.isnot(None),
                Subscription.current_period_end <= now,
                ~Subscription.plan_id.in_(free_plan_ids),
            )
            .values(status="past_due")
        )
        await db.commit()

        # 2) past_due 超过 15 天 → expired
        await db.execute(
            update(Subscription)
            .where(
                Subscription.status == "past_due",
                Subscription.current_period_end.isnot(None),
                Subscription.current_period_end <= now - timedelta(days=15),
            )
            .values(status="expired")
        )
        await db.commit()

        # 3) expired 订阅对应的 tenant → 自动停服（active 与 trial 租户均需停服）。
        #    只扫描「仍处于 active/trial 的租户」所属的过期订阅，已停服租户不再被反复加载。
        result = await db.execute(
            select(Subscription)
            .join(Tenant, Tenant.id == Subscription.tenant_id)
            .where(
                Subscription.status == "expired",
                Tenant.status.in_(("active", "trial")),
            )
        )
        expired_subs = result.scalars().all()
        for sub in expired_subs:
            tenant = await db.get(Tenant, sub.tenant_id)
            if tenant is None or tenant.status not in ("active", "trial"):
                continue
            # 免费档永不停服（plan_rules）：订阅套餐或租户当前套餐任一为 ¥0 即跳过。
            # 后者覆盖「付费订阅过期后管理员已把租户降回免费套餐」的情形——
            # 此时租户的权益是免费档，不该被一张旧付费订阅的过期连坐停服。
            if is_free_plan(await db.get(Plan, sub.plan_id)):
                continue
            if tenant.plan_id is not None and is_free_plan(await db.get(Plan, tenant.plan_id)):
                continue
            tenant.status = "suspended"
            logger.info("tenant=%s 订阅已过期 15 天，自动停服", tenant.id)
        await db.commit()


async def generate_invoices():
    """每天检查需要生成账单的订阅 — 同订阅同周期只出一票。

    幂等保证：插入走方言感知 INSERT ... ON CONFLICT DO NOTHING +
    (subscription_id, period_start) 唯一约束（uq_invoice_subscription_period），
    两个 worker 并发跑同一周期也只出一票；invoice_no 数据库侧 MAX+1 发号，
    撞号竞态自动重试（见 app/core/invoicing.py）。

    续期票语义：票覆盖「下一计费周期」，period_start = current_period_end
    （该周期的起点），period_end 按计费周期长度推进（monthly 30d / yearly
    365d）。与 admin generate-from-subscription 入共用一键，跨入口重试幂等；
    周期起点漂移（activate 续期）形成的重叠期票由 get_overlapping_invoice
    拦截（V1-H1）。
    """
    async with async_session() as db:
        now = utc_now()
        # 查找 period_end 在 3 天内的 active 订阅
        result = await db.execute(
            select(Subscription).where(
                Subscription.status == "active",
                Subscription.current_period_end.isnot(None),
                Subscription.current_period_end <= now + timedelta(days=3),
                Subscription.current_period_end >= now,
                Subscription.auto_renew == True,  # noqa: E712
            )
        )
        due_subs = result.scalars().all()

        for sub in due_subs:
            plan = await db.get(Plan, sub.plan_id)
            if not plan:
                continue
            if sub.current_period_end is None:
                continue  # 上方过滤已保证，防御性兜底

            period_start = sub.current_period_end
            # 续期票覆盖下一整个计费周期：monthly 30 天 / yearly 365 天（V1-M2）。
            # 原实现固定 +30 天，年度订阅 12 张续期票的覆盖区间会互相重叠。
            cycle_days = 365 if sub.billing_cycle == "yearly" else 30
            period_end = period_start + timedelta(days=cycle_days)

            # 重叠守卫（V1-H1）：约束只拦周期起点相等的重复。订阅被 activate
            # 续期后 current_period_end 漂移，本周期目标可能与既有票区间重叠
            # （键不等，约束拦不住）——跳过并不出票，宁可少出不可重出。
            overlapping = await get_overlapping_invoice(db, sub.id, period_start, period_end)
            if overlapping is not None and overlapping.period_start != period_start:
                logger.warning(
                    "subscription=%s 目标周期 [%s, %s) 与已有发票 %s (%s) 重叠，跳过出票",
                    sub.id,
                    period_start,
                    period_end,
                    overlapping.invoice_no,
                    overlapping.period_start,
                )
                continue

            amount = plan.price_yearly if sub.billing_cycle == "yearly" else plan.price_monthly
            if amount is None or amount <= 0:
                # ¥0 套餐不出续期票（plan_rules）：零元票没有任何人会去标记已付，
                # 只会每月堆一张永远挂账的 sent 单，还会误导「欠费」口径。
                continue
            values = {
                "tenant_id": sub.tenant_id,
                "subscription_id": sub.id,
                "amount": amount,
                "currency": "CNY",
                "status": "draft",
                "period_start": period_start,
                "period_end": period_end,
                "due_date": period_start + timedelta(days=7),
                "line_items": [
                    {
                        "name": f"{plan.name} - {sub.billing_cycle}",
                        "amount": str(amount),
                    }
                ],
            }
            inv, created = await insert_invoice(db, values, now=now)
            if created:
                logger.info(
                    "generated invoice=%s for tenant=%s amount=%s",
                    inv.invoice_no,
                    sub.tenant_id,
                    amount,
                )
            else:
                logger.info(
                    "invoice already exists for tenant=%s period=%s, skipped (idempotent)",
                    sub.tenant_id,
                    period_start,
                )

        await db.commit()


async def send_draft_invoices(session_factory=None) -> dict:
    """每天把「账期已开始」的 draft 续费票推进为 sent（B-03）。

    generate_invoices 提前 3 天预生成下一计费周期的 draft 票；票覆盖周期
    开始（period_start <= now）即视为已发送/已出账，按 INVOICE_TRANSITIONS
    推进 draft→sent，使 /mark-paid 与逾期扫描有合法起点。手工开票（无
    period_start）的 draft 票仍由管理员 PUT 显式发送，不在此自动推进。
    只改状态字段，不动任何金额计算。
    """
    factory = session_factory or async_session
    stats = {"scanned": 0, "sent": 0}
    async with factory() as db:
        now = utc_now()
        result = await db.execute(
            select(Invoice).where(
                Invoice.status == "draft",
                Invoice.period_start.isnot(None),
                Invoice.period_start <= now,
            )
        )
        invoices = result.scalars().all()
        stats["scanned"] = len(invoices)
        for inv in invoices:
            validate_invoice_transition(inv.status, "sent")
            inv.status = "sent"
            stats["sent"] += 1
        await db.commit()
    if stats["sent"]:
        logger.info("send draft invoices: %s", stats)
    return stats


async def mark_overdue_invoices(session_factory=None) -> dict:
    """每天把「已发送且过 due_date」的票置 overdue（B-03）。

    sent→overdue 是 INVOICE_TRANSITIONS 声明的合法流转；overdue 票仍可经
    /mark-paid 登记回款，运营台「逾期账单待办」从此有真实数据。只改状态字段。
    """
    factory = session_factory or async_session
    stats = {"scanned": 0, "overdue": 0}
    async with factory() as db:
        now = utc_now()
        result = await db.execute(
            select(Invoice).where(
                Invoice.status == "sent",
                Invoice.due_date.isnot(None),
                Invoice.due_date <= now,
            )
        )
        invoices = result.scalars().all()
        stats["scanned"] = len(invoices)
        for inv in invoices:
            validate_invoice_transition(inv.status, "overdue")
            inv.status = "overdue"
            stats["overdue"] += 1
        await db.commit()
    if stats["overdue"]:
        logger.info("mark overdue invoices: %s", stats)
    return stats


async def reset_monthly_quotas():
    """每月 1 号：月度用量记录归档（当前版本不做物理重置，仅打日志）。"""
    logger.info(
        "monthly quota reset check — current design uses rolling window, no physical reset needed"
    )


async def clean_expired_tokens():
    """每天物理删除过期的吊销 Token 记录（保留 30 天）。

    expires_at 早于 cutoff 的吊销记录对应的 JWT 本身已过期，继续保留无意义；
    原实现仅把 expires_at 置 NULL（"soft delete"）会让表无界膨胀，且 NULL 行永不再被清理。
    """
    async with async_session() as db:
        cutoff = utc_now() - timedelta(days=30)
        result = await db.execute(
            delete(AuthRevokedToken).where(
                AuthRevokedToken.expires_at.isnot(None),
                AuthRevokedToken.expires_at < cutoff,
            )
        )
        await db.commit()
        count = result.rowcount or 0  # type: ignore[attr-defined]
        if count > 0:
            logger.info("cleaned %d expired revoked tokens", count)


# BUG-28：幂等记录 TTL —— 2xx 缓存保留 7 天（客户端重放窗口过后无保留
# 价值）；102「处理中」占位 60 分钟后删除（正常请求远不会跑这么久，属
# 崩溃/kill 残留；中间件侧另有 10 分钟 stale 接管兜底，此处只防表无界
# 增长拖慢 uq_idempotency_per_tenant_operation 唯一索引）。
IDEMPOTENCY_COMPLETED_TTL_DAYS = 7
IDEMPOTENCY_PROCESSING_TTL_MINUTES = 60


async def clean_stale_idempotency_records(session_factory=async_session) -> dict:
    """每天清理过期幂等记录（completed 7 天 / processing 60 分钟）。

    按主键分批删除（ORM session.delete），单批 500 行，防止大表一次性
    锁行过久；返回清理计数。session_factory 可注入供测试。
    """
    stats = {"processing": 0, "completed": 0}
    processing_cutoff = utc_now() - timedelta(minutes=IDEMPOTENCY_PROCESSING_TTL_MINUTES)
    completed_cutoff = utc_now() - timedelta(days=IDEMPOTENCY_COMPLETED_TTL_DAYS)
    async with session_factory() as db:
        while True:
            rows = (
                (
                    await db.execute(
                        select(IdempotencyRecord)
                        .where(
                            IdempotencyRecord.status_code.in_((102,)),
                            IdempotencyRecord.created_at < processing_cutoff,
                        )
                        .limit(500)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                break
            for row in rows:
                await db.delete(row)
            await db.commit()
            stats["processing"] += len(rows)
        while True:
            rows = (
                (
                    await db.execute(
                        select(IdempotencyRecord)
                        .where(
                            IdempotencyRecord.status_code.not_in((102,)),
                            IdempotencyRecord.created_at < completed_cutoff,
                        )
                        .limit(500)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                break
            for row in rows:
                await db.delete(row)
            await db.commit()
            stats["completed"] += len(rows)
    if any(stats.values()):
        logger.info("idempotency record cleanup: %s", stats)
    return stats


async def archive_audit_logs():
    """每天归档超过保留期的审计日志（保留天数由 settings.audit_archive_days 控制）。"""
    async with async_session() as db:
        result = await archive_old_audit_logs(db)
        logger.info("audit log archive result: %s", result)


async def process_dead_letter_retries(
    session_factory=async_session,
    batch_size: int = 50,
) -> dict:
    """扫描到期的 pending 死信并重放（每分钟）。

    成功 → resolved；失败 → 计数+1、指数退避 next_retry_at；超上限 → failed
    （状态迁移逻辑统一在 app.services.offline_sync.replay_dead_letter）。
    每条事件独立提交，单条崩溃不影响本批其余事件。session_factory 可注入，
    供测试用内存库验证，不碰生产 DB。
    """
    stats = {"scanned": 0, "resolved": 0, "pending": 0, "failed": 0}
    async with session_factory() as db:
        result = await db.execute(
            select(DeadLetterEvent)
            .where(
                DeadLetterEvent.status == "pending",
                DeadLetterEvent.next_retry_at.isnot(None),
                DeadLetterEvent.next_retry_at <= utc_now(),
            )
            .order_by(DeadLetterEvent.next_retry_at)
            .limit(batch_size)
        )
        events = result.scalars().all()
        stats["scanned"] = len(events)

        for event in events:
            try:
                outcome = await replay_dead_letter(db, event)
                await db.commit()
            except Exception:  # noqa: BLE001 — 单条异常不拖垮整批
                await db.rollback()
                logger.exception("dead-letter %s replay crashed", event.id)
                continue
            stats[outcome["status"]] = stats.get(outcome["status"], 0) + 1
            logger.info(
                "dead-letter %s replay -> %s (%s)",
                event.id,
                outcome["status"],
                outcome.get("message", ""),
            )

    if stats["scanned"]:
        logger.info("dead-letter retry pass: %s", stats)
    return stats


# ── 辅助 ──
# 发号已迁移至 app/core/invoicing.py（数据库侧 MAX+1，进程重启/双副本安全），
# 原 _next_invoice_no 的 ts % 10000 在同秒多票/跨进程下必然撞号，已移除。


async def run_biz_notice_push(session_factory=async_session) -> dict:
    """营业时段每小时：扫描 push_enabled 且配额 > 0 的商户跑事件判定与下发。

    PRD R3（关键事件判定）+ P1-2（频控在 process_merchant_push 内统一执行：
    同事件 24h 去重、单商户日 ≤2 条）。未配置微信凭证时 send 侧自动降级为
    模拟成功（零外呼），链路照常走。单商户异常不拖垮整轮扫描。
    """
    stats = {"scanned": 0, "sent": 0, "failed": 0}
    async with session_factory() as db:
        rows = (
            await db.execute(
                select(Merchant, PushConsent).join(
                    PushConsent,
                    (PushConsent.merchant_id == Merchant.id)
                    & (PushConsent.template_key == TEMPLATE_KEY_BIZ_NOTICE)
                    & (PushConsent.status == "granted")
                    & (PushConsent.quota_remaining > 0),
                )
            )
        ).all()
        stats["scanned"] = len(rows)
        for merchant, _consent in rows:
            if not push_enabled(merchant):
                continue  # R5：商户关闭提醒开关，跳过（不判定不落流水）
            try:
                result = await process_merchant_push(db, merchant)
            except Exception:  # noqa: BLE001 — 单商户异常不拖垮整轮
                await db.rollback()
                logger.exception("biz notice push crashed for merchant=%s", merchant.id)
                continue
            for log in result["log"]:
                if log["status"] == "sent":
                    stats["sent"] += 1
                elif log["status"] == "failed":
                    stats["failed"] += 1
    if stats["scanned"]:
        logger.info("biz notice push pass: %s", stats)
    return stats


# ═══════════════════════════════════════════════════════════════
# 调度器启动
# ═══════════════════════════════════════════════════════════════


def _cron(**kwargs) -> CronTrigger:
    """所有 Cron 统一钉在 CST，避免 UTC 容器里任务错点执行（BE-033）。"""
    return CronTrigger(timezone=SCHEDULER_TZ, **kwargs)


def start_scheduler():
    """注册所有定时任务并启动调度器。每个任务经 Redis 分布式锁包装（多副本只跑一个）。"""
    jobs = [
        # (func, trigger, id, name, lock_ttl_s)
        (check_trial_expiry, IntervalTrigger(hours=1), "check_trial_expiry", "试用到期检查", 600),
        (
            check_subscription_expiry,
            _cron(hour=2, minute=0),
            "check_subscription_expiry",
            "订阅过期检查",
            1800,
        ),
        (generate_invoices, _cron(hour=3, minute=0), "generate_invoices", "账单生成", 1800),
        # B-03 发票生命周期闭环：账期已开始的 draft 续费票推进 sent
        (send_draft_invoices, _cron(hour=3, minute=10), "send_draft_invoices", "续费票发送", 900),
        # 已发送且过 due_date 的票置 overdue
        (
            mark_overdue_invoices,
            _cron(hour=3, minute=20),
            "mark_overdue_invoices",
            "发票逾期扫描",
            900,
        ),
        (
            reset_monthly_quotas,
            _cron(day=1, hour=4, minute=0),
            "reset_monthly_quotas",
            "月度配额重置",
            300,
        ),
        (
            clean_expired_tokens,
            _cron(hour=5, minute=0),
            "clean_expired_tokens",
            "过期 Token 清理",
            900,
        ),
        # BUG-28：幂等记录清理（102 占位 60 分钟 / 2xx 缓存 7 天）
        (
            clean_stale_idempotency_records,
            _cron(hour=5, minute=30),
            "clean_stale_idempotency_records",
            "幂等记录清理",
            1800,
        ),
        (archive_audit_logs, _cron(hour=6, minute=0), "archive_audit_logs", "审计日志归档", 3600),
        (
            process_dead_letter_retries,
            IntervalTrigger(minutes=1),
            "process_dead_letter_retries",
            "死信队列重放",
            55,
        ),
        # 营业时段每小时（CST 5-21 点）：经营事件订阅消息判定与下发（PRD R3）
        (
            run_biz_notice_push,
            _cron(hour="5-21", minute=25),
            "run_biz_notice_push",
            "经营事件订阅消息推送",
            1800,
        ),
    ]
    for func, trigger, job_id, name, ttl in jobs:
        scheduler.add_job(
            locked_job(job_id, ttl)(func),
            trigger,
            id=job_id,
            name=name,
            replace_existing=True,
        )

    scheduler.start()
    logger.info("worker scheduler started with %d jobs", len(scheduler.get_jobs()))


def stop_scheduler():
    """优雅停止调度器。"""
    scheduler.shutdown(wait=False)
    logger.info("worker scheduler stopped")


# ── 入口 ──

if __name__ == "__main__":
    logger.info("千摊智脑后台 Worker 启动 (env=%s)", settings.app_env)

    # 信号处理（P2-6）：Windows 事件循环（Proactor/Selector）都不支持
    # add_signal_handler —— 直接抛 NotImplementedError，导致
    # ``python -m app.worker`` 在 Windows 本机启动即失败。非 Windows 才注册；
    # Windows 下跳过并打日志说明，退出走下方 KeyboardInterrupt 分支
    # （Ctrl+C 同样触发 stop_scheduler 优雅停止）。
    loop = asyncio.new_event_loop()
    # BE-033：AsyncIOScheduler.start() 通过 get_event_loop() 取循环，必须先把新建的
    # loop 设为当前循环，否则 job 会挂在另一个未运行的循环上永不触发。
    asyncio.set_event_loop(loop)
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(_shutdown(loop)))
    else:
        logger.info(
            "Windows 平台：事件循环不支持 add_signal_handler，已跳过信号注册；"
            "使用 Ctrl+C（KeyboardInterrupt）优雅退出"
        )

    async def _shutdown(event_loop):
        logger.info("收到退出信号...")
        stop_scheduler()
        await asyncio.sleep(1)
        event_loop.stop()

    try:
        start_scheduler()
        loop.run_forever()
    except KeyboardInterrupt:
        stop_scheduler()
    finally:
        loop.close()
