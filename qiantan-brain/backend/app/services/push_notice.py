"""订阅消息推送服务 — 经营日报主动触达（PRD docs/prd-daily-report-push.md R2/R3/R5、P1-2）.

职责链（process_merchant_push，路由 /push/evaluate 与 worker 定时任务共用）：
  1. evaluate_merchant_alerts 事件判定（PRD R3）：
     - 库存低于 1 天用量（销量口径复用 advisor.py 的现成聚合实现）
     - 明日降雨概率 > 50%（environment_records，/env/forecast 落库的预报行）
     - 临期批次（services/batch.count_expiring_batches）
  2. P1-2 频控：同 event_key 24h 内不重复；单商户每 CST 日 ≤ 2 条
     （均查 notification_logs 的 status='sent' 行）
  3. send_biz_notice 下发微信 subscribeMessage.send；未配置凭证时零外呼降级。

合规（PRD §9）：推送文案只含「品类 + 方向性提示」（如"白菜库存不足一天"），
不含金额/销量数字 —— 微信"服务通知"在锁屏可见，经营明细不外泄。
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.timezone import (
    cst_day_bounds_utc,
    cst_days_ago_bounds_utc,
    cst_today,
    format_utc_iso,
    utc_now,
)
from app.models.environment import EnvironmentRecord
from app.models.loyalty import LoyaltyLedger
from app.models.merchant import Merchant
from app.models.pos import SaleOrder
from app.models.preorder import Preorder
from app.models.product import ProductCategory
from app.models.push import NotificationLog, PushConsent
from app.services.advisor import (
    _bucket_qty,
    _current_qty_by_product,
    _resolve_sku_ids,
    _sale_totals_by_product,
)
from app.services.batch import count_expiring_batches


logger = logging.getLogger(__name__)

# 「业务通知」模板（MVP 唯一模板，预留多模板扩展）
TEMPLATE_KEY_BIZ_NOTICE = "biz_notice"

# P1-2 频控参数
DEDUP_WINDOW_HOURS = 24  # 同 event_key 24h 内不重复推送
DAILY_SEND_CAP = 2  # 单商户每 CST 日订阅消息 ≤ 2 条

# R3 判定阈值
RAIN_PROB_THRESHOLD = 50.0  # 明日降雨概率 > 50%

# 微信 API（订阅消息）
_WX_API_BASE = "https://api.weixin.qq.com"
_HTTP_TIMEOUT_SECONDS = 4.0
# subscribe 模板 thing 类字段上限 20 字符，超长截断防 errcode 40070
_MESSAGE_MAX_CHARS = 20

# access_token 进程内存缓存：{"biz_notice": (token, expires_at_unix)}
# 微信 access_token 有效期 7200s，提前 5 分钟刷新；多副本部署各自持 token，
# 微信侧 tolerates 重复获取（旧 token 短窗口内仍有效）。
_access_token_cache: dict[str, tuple[str, float]] = {}


def _reset_access_token_cache() -> None:
    """测试卫生：清空进程级 access_token 缓存（配假凭证的失败用例会把
    假 token 写入缓存，污染同会话后续配凭证用例——测试 teardown 调用）。"""
    _access_token_cache.clear()


# ═══════════════════════════════════════════════════════════════
# 开关 / 授权账本（R5）
# ═══════════════════════════════════════════════════════════════


def push_enabled(merchant: Merchant) -> bool:
    """R5 提醒开关：Merchant.preferences["push_enabled"]，默认开启。

    关闭后不再推送（下发判定记 skipped_disabled），但首页日报卡片不受影响
    （卡片是拉取接口，不依赖授权/开关）。
    """
    prefs = merchant.preferences or {}
    return bool(prefs.get("push_enabled", True))


async def get_or_create_consent(
    db: AsyncSession,
    merchant_id,
    template_key: str = TEMPLATE_KEY_BIZ_NOTICE,
) -> PushConsent:
    """取（或初始化）商户的订阅授权行。(merchant_id, template_key) 唯一。"""
    consent = (
        await db.execute(
            select(PushConsent).where(
                PushConsent.merchant_id == merchant_id,
                PushConsent.template_key == template_key,
            )
        )
    ).scalar_one_or_none()
    if consent is None:
        try:
            async with db.begin_nested():
                consent = PushConsent(
                    merchant_id=merchant_id,
                    template_key=template_key,
                    status="granted",
                    quota_remaining=0,
                )
                db.add(consent)
                await db.flush()
        except IntegrityError:
            consent = (
                await db.execute(
                    select(PushConsent).where(
                        PushConsent.merchant_id == merchant_id,
                        PushConsent.template_key == template_key,
                    )
                )
            ).scalar_one()
    return consent


# ═══════════════════════════════════════════════════════════════
# R3 事件判定
# ═══════════════════════════════════════════════════════════════


async def _tomorrow_rain_prob(db: AsyncSession, city: str = "上海") -> float | None:
    """明日降雨概率（%）。读 environment_records 里日期=明日且匹配商户城市的预报行
    （/env/forecast 落库，QWeather pop 字段）；无预报数据返回 None（不判定）。
    """
    tomorrow: date = cst_today() + timedelta(days=1)
    row = (
        (
            await db.execute(
                select(EnvironmentRecord)
                .where(
                    EnvironmentRecord.date == tomorrow,
                    EnvironmentRecord.city == city,
                )
                .order_by(EnvironmentRecord.fetched_at.desc(), EnvironmentRecord.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if row is None or row.rainfall_prob is None:
        return None
    return float(row.rainfall_prob)


async def evaluate_merchant_alerts(db: AsyncSession, merchant: Merchant) -> list[dict]:
    """PRD R3 关键事件判定：库存 / 降雨 / 临期等事件，返回待触达事件列表。

    每个事件：{"key": "low_stock:{product}|rain_tomorrow|expiring_batch|
              preorder_pickup:{date}|loyalty_ready:{customer}",
              "message": 品类+方向性提示（合规：不含金额/销量数字）,
              "action": 小程序跳转动作说明}
    纯读操作，不写库、不外呼 —— 频控与下发由 process_merchant_push 编排。
    """
    events: list[dict] = []

    # ① 库存低于 1 天用量：销量/库存统计口径复用 advisor.py 的现成实现
    #    （SKU 解析 + 桶聚合，7 日窗口按 CST 业务日切分）
    products = (
        (await db.execute(select(ProductCategory).where(ProductCategory.is_active))).scalars().all()
    )
    if products:
        sku_ids = await _resolve_sku_ids(db, merchant.id, products)
        qty_buckets = await _current_qty_by_product(db, merchant.id)
        since_7d = cst_days_ago_bounds_utc(7)[0]
        sales_buckets = await _sale_totals_by_product(db, merchant.id, since_7d)
        for product in products:
            sku_id = sku_ids[product.id]
            current_qty = _bucket_qty(qty_buckets, product.id, sku_id)
            avg_daily = _bucket_qty(sales_buckets, product.id, sku_id) / 7
            if avg_daily > 0 and current_qty < avg_daily:
                events.append(
                    {
                        "key": f"low_stock:{product.name}",
                        "message": f"{product.name}库存不足一天，建议尽快补货",
                        "action": "查看进货建议",
                    }
                )

    # ② 明日降雨概率 > 50%（按商户所在城市过滤）
    merchant_city = (
        (merchant.preferences or {}).get("merchant_city") if merchant else None
    ) or "上海"
    rain_prob = await _tomorrow_rain_prob(db, city=merchant_city)
    if rain_prob is not None and rain_prob > RAIN_PROB_THRESHOLD:
        events.append(
            {
                "key": "rain_tomorrow",
                "message": "明日预计有雨，客流或减少，建议适当少进货",
                "action": "查看天气与建议",
            }
        )

    # ③ 临期批次（batch.py 的现成口径：24h 内到期且有剩余）
    expiring = await count_expiring_batches(db, merchant.id)
    if expiring > 0:
        events.append(
            {
                "key": "expiring_batch",
                "message": "有食材批次临近保质期，建议尽快出清",
                "action": "查看临期批次",
            }
        )

    # ④ 预订留货待取（2026-10-30 新模块联动）：今日优先，其次明日。
    #    合规（PRD §9）：文案不含数字；key 带日期，每日至多提醒一次。
    today = cst_today()
    tomorrow = today + timedelta(days=1)
    preorder_days = (
        (
            await db.execute(
                select(Preorder.pickup_date).where(
                    Preorder.merchant_id == merchant.id,
                    Preorder.status == Preorder.STATUS_PENDING,
                    Preorder.pickup_date == today,
                )
            )
        )
        .scalars()
        .all()
    )
    if not preorder_days:
        preorder_days = (
            (
                await db.execute(
                    select(Preorder.pickup_date).where(
                        Preorder.merchant_id == merchant.id,
                        Preorder.status == Preorder.STATUS_PENDING,
                        Preorder.pickup_date == tomorrow,
                    )
                )
            )
            .scalars()
            .all()
        )
    if preorder_days:
        when = "今日" if preorder_days[0] == today else "明日"
        events.append(
            {
                "key": f"preorder_pickup:{today.isoformat()}",
                "message": f"{when}有熟客预订待取，记得按单备货",
                "action": "查看预订留货",
            }
        )

    # ⑤ 熟客集满（2026-11-04 新模块联动）：loyalty_ledger 点数达到集满阈值的
    #    熟客，提醒摊主下次收款可用点抵扣立减。key 带客户名 —— 24h 去重窗口
    #    按熟客各自计（同一熟客一天只提醒一次）；文案不含点数/金额数字
    #    （PRD §9 合规口径），单商户日限 2 条由既有频控兜底。
    from app.services.loyalty import normalize_loyalty_settings

    loyalty_settings = normalize_loyalty_settings(merchant)
    if loyalty_settings["enabled"]:
        ready_names = (
            (
                await db.execute(
                    select(LoyaltyLedger.customer_name)
                    .where(
                        LoyaltyLedger.merchant_id == merchant.id,
                        LoyaltyLedger.points >= loyalty_settings["threshold"],
                    )
                    .order_by(LoyaltyLedger.points.desc())
                    .limit(5)
                )
            )
            .scalars()
            .all()
        )
        for name in ready_names:
            events.append(
                {
                    "key": f"loyalty_ready:{name}",
                    "message": "有熟客集满点数，下次来可用点抵扣",
                    "action": "查看熟客集点",
                }
            )

    # ⑥ 顾客自助单待确认（2026-11-14 新模块联动）：顾客扫码下单后摊主端此前
    #    无主动触达，顾客在摊前苦等。合规（PRD §9）：文案不含单量/金额数字；
    #    key 带日期 —— 24h 去重窗口内同一事件至多提醒一次，不催单轰炸。
    pending_customer_orders = (
        await db.execute(
            select(func.count())
            .select_from(SaleOrder)
            .where(
                SaleOrder.merchant_id == merchant.id,
                SaleOrder.status == "pending_confirm",
                SaleOrder.source == "customer",
            )
        )
    ).scalar()
    if pending_customer_orders:
        events.append(
            {
                "key": f"customer_order:{today.isoformat()}",
                "message": "有顾客扫码下单待确认，请在收银台接单",
                "action": "去收银台确认自助单",
            }
        )

    return events


# ═══════════════════════════════════════════════════════════════
# 微信订阅消息下发（R2）
# ═══════════════════════════════════════════════════════════════


def _credentials_configured() -> bool:
    """三项凭证（小程序 appid/secret + 模板 id）任一为空即视为未配置。"""
    return bool(
        settings.wechat_mini_appid and settings.wechat_mini_secret and settings.push_template_id
    )


async def _get_access_token() -> str | None:
    """客户端凭证获取 access_token，进程内存缓存（提前 5 分钟刷新）。"""
    cached = _access_token_cache.get(TEMPLATE_KEY_BIZ_NOTICE)
    now = time.time()
    if cached and cached[1] > now:
        return cached[0]
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.get(
                f"{_WX_API_BASE}/cgi-bin/token",
                params={
                    "grant_type": "client_credential",
                    "appid": settings.wechat_mini_appid,
                    "secret": settings.wechat_mini_secret,
                },
            )
            data = resp.json()
    except Exception as exc:  # noqa: BLE001 — 网络异常静默降级为 failed，不外抛
        logger.warning("wechat access_token fetch failed: %s", exc)
        return None
    token = data.get("access_token")
    if not token:
        logger.warning("wechat access_token response missing token: %s", data)
        return None
    expires_in = int(data.get("expires_in") or 7200)
    _access_token_cache[TEMPLATE_KEY_BIZ_NOTICE] = (token, now + max(expires_in - 300, 60))
    return token


async def send_biz_notice(merchant: Merchant, event: dict) -> dict:
    """下发一条「业务通知」订阅消息（subscribeMessage.send）。

    返回微信风格回执 dict（{"errcode": 0, ...}），绝不抛异常 —— 失败一律
    折算成 errcode != 0，由调用方落 NotificationLog(status='failed')。

    降级（dev/测试零外呼）：凭证未配齐时不发任何网络请求，直接返回
    模拟成功结构（errcode=0 + simulated=True）。返回"成功"使频控去重、
    单日上限、配额扣减在无凭证环境下照常走全链路（可测、可演示）。
    """
    if not _credentials_configured():
        return {
            "errcode": 0,
            "errmsg": "ok",
            "simulated": True,
            "note": "未配置微信订阅消息凭证，跳过外呼（模拟成功）",
        }
    try:
        token = await _get_access_token()
        if token is None:
            return {"errcode": -1, "errmsg": "获取 access_token 失败"}
        payload = {
            "touser": merchant.wechat_openid or "",
            "template_id": settings.push_template_id,
            # R4 点击跳转闭环：落到 AI 参谋页
            "page": "pages/advisor/advisor",
            # 微信 thing 类字段 ≤20 字符；文案本身即品类+方向性提示
            "data": {"thing1": {"value": event["message"][:_MESSAGE_MAX_CHARS]}},
        }
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                f"{_WX_API_BASE}/cgi-bin/message/subscribe/send",
                params={"access_token": token},
                json=payload,
            )
            return resp.json()
    except Exception as exc:  # noqa: BLE001 — 超时/网络异常静默记 failed
        logger.warning(
            "subscribe send failed for merchant=%s event=%s: %s",
            merchant.id,
            event.get("key"),
            exc,
        )
        return {"errcode": -1, "errmsg": str(exc)}


# ═══════════════════════════════════════════════════════════════
# P1-2 频控查询
# ═══════════════════════════════════════════════════════════════


async def _recent_sent_event_keys(db: AsyncSession, merchant_id, now: datetime) -> set[str]:
    """近 24h 已成功下发的事件 key 集合（同事件去重窗口）。"""
    rows = (
        await db.execute(
            select(NotificationLog.event_key).where(
                NotificationLog.merchant_id == merchant_id,
                NotificationLog.status == "sent",
                NotificationLog.created_at >= now - timedelta(hours=DEDUP_WINDOW_HOURS),
            )
        )
    ).scalars()
    return set(rows)


async def _sent_today_count(db: AsyncSession, merchant_id) -> int:
    """今日（CST 业务日）已成功下发条数（单日上限窗口）。"""
    today_start, _ = cst_day_bounds_utc(cst_today())
    count = (
        await db.execute(
            select(func.count())
            .select_from(NotificationLog)
            .where(
                NotificationLog.merchant_id == merchant_id,
                NotificationLog.status == "sent",
                NotificationLog.created_at >= today_start,
            )
        )
    ).scalar()
    return int(count or 0)


def _serialize_log(log: NotificationLog) -> dict:
    return {
        "event_key": log.event_key,
        "status": log.status,
        "detail": log.detail,
        "created_at": format_utc_iso(log.created_at) if log.created_at else None,
    }


# ═══════════════════════════════════════════════════════════════
# 编排：判定 → 频控 → 下发 → 落流水
# ═══════════════════════════════════════════════════════════════


async def process_merchant_push(db: AsyncSession, merchant: Merchant) -> dict:
    """跑一轮完整推送链路，返回 {"events": [...], "log": [...]}。

    每个事件的结局（event["outcome"]）：
      - sent                已下发（含无凭证时的模拟成功，detail 标注）
      - skipped_disabled    商户关闭提醒开关（R5）
      - skipped_no_quota    未授权 / 已拒绝 / 配额为 0
      - failed              微信侧失败（网络异常或 errcode != 0）
      - suppressed_duplicate  24h 同事件去重命中（不外呼、不落流水）
      - suppressed_daily_cap  单日 ≤2 条上限命中（不外呼、不落流水）
    去重/上限的抑制不写 notification_logs —— 它们不是"尝试"，逐小时写会
    自我膨胀；频控窗口只认真正下发过的 status='sent' 行。
    """
    events = await evaluate_merchant_alerts(db, merchant)
    enabled = push_enabled(merchant)
    consent = await get_or_create_consent(db, merchant.id)

    now = utc_now()
    sent_keys = await _recent_sent_event_keys(db, merchant.id, now)
    sent_today = await _sent_today_count(db, merchant.id)

    out_events: list[dict] = []
    log_rows: list[NotificationLog] = []

    for event in events:
        entry = dict(event)
        if not enabled:
            status = "skipped_disabled"
            detail = "商户已关闭经营提醒（R5）"
        elif consent.status != "granted" or (consent.quota_remaining or 0) <= 0:
            status = "skipped_no_quota"
            detail = (
                "用户未授权订阅消息"
                if consent.status != "granted"
                else "订阅配额不足（一次性订阅已用完）"
            )
        elif event["key"] in sent_keys:
            entry["outcome"] = "suppressed_duplicate"
            out_events.append(entry)
            continue
        elif sent_today >= DAILY_SEND_CAP:
            entry["outcome"] = "suppressed_daily_cap"
            out_events.append(entry)
            continue
        else:
            result = await send_biz_notice(merchant, event)
            if result.get("errcode") == 0:
                status = "sent"
                # 一次性订阅配额：下发成功 -1（下发失败不扣，微信侧未消耗订阅次数）
                consent.quota_remaining = max((consent.quota_remaining or 0) - 1, 0)
                sent_keys.add(event["key"])
                sent_today += 1
                detail = event["message"]
                if result.get("simulated"):
                    detail += "（模拟下发：未配置微信凭证，未外呼）"
            else:
                status = "failed"
                detail = f"微信下发失败: {result.get('errmsg', 'unknown')}"

        log = NotificationLog(
            merchant_id=merchant.id,
            event_key=event["key"],
            status=status,
            detail=detail,
            # 全仓约定：时间列写入端统一传 naive UTC（utc_now()）
            created_at=now,
        )
        db.add(log)
        log_rows.append(log)
        entry["outcome"] = status
        out_events.append(entry)

    await db.flush()
    await db.commit()
    return {"events": out_events, "log": [_serialize_log(row) for row in log_rows]}


async def last_event_at(db: AsyncSession, merchant_id) -> str | None:
    """商户最近一条推送流水时间（GET /push/status 展示用）。"""
    latest = (
        await db.execute(
            select(func.max(NotificationLog.created_at)).where(
                NotificationLog.merchant_id == merchant_id
            )
        )
    ).scalar()
    return format_utc_iso(latest) if latest is not None else None
