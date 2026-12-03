"""军师自由问数（2026-10-24 机会 A）：摊主用自己的话问经营问题，LLM 结合摊位真实数据作答。

链路：POST /advisor/ask {question}
  → 拉摊位上下文（dashboard 核心指标 + 库存概况 + 今日建议条数）
  → llm_parser.chat_json（DeepSeek，含频控/熔断防护）
  → 返回 {analysis, strategy, benefit}（与前端军师卡片结构对齐）
  → LLM 不可用/未配 key/超频 → 关键词匹配预设话术降级（演示不断服）

成本口径：与语音兜底同一套 guard（llm_parser.chat_json 内置），
LLM_ENABLED=false 或无 key 时 llm_ready()=False 直接走降级，零外呼。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import cst_day_bounds_utc, cst_today
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.pos import SaleOrder
from app.models.saas import UsageRecord
from app.services.llm_parser import chat_json, llm_ready


logger = logging.getLogger(__name__)

_MAX_QUESTION_CHARS = 200

_SYSTEM_PROMPT = (
    "你是菜市场摊主的经营军师，用摊主听得懂的大白话回答，不堆术语。"
    "必须基于给出的摊位真实数据作答，数据里没有的信息不要编造，缺就说缺。"
    '输出 JSON：{"analysis": "经营研判(≤80字)", "strategy": "具体怎么做(≤100字)", '
    '"benefit": "预计效果(一句话带数字)"}'
)

# 降级话术：LLM 不可用时的关键词路由（与前端 qaPresets 同源题材，后端兜底版）
_FALLBACKS: list[dict] = [
    {
        "keys": ["雨", "天气", "降温"],
        "qa": {
            "analysis": "雨天客流通常降三到四成，叶菜货架期也会缩短。",
            "strategy": "易损叶菜少进三分之一，主推土豆萝卜等耐储菜，早市打包整捆特惠速销。",
            "benefit": "按经验可少亏一天百元上下的报损。",
        },
    },
    {
        "keys": ["临期", "保质", "坏", "损耗", "报损"],
        "qa": {
            "analysis": "临期损耗吃掉的往往就是当天毛利的大头。",
            "strategy": "每天收市前扫一遍临期批次，晚市阶梯打折出清，实在卖不掉的及时报损记账。",
            "benefit": "临期商品折价卖出通常能收回三到五成成本，比烂在手里强。",
        },
    },
    {
        "keys": ["进货", "采购", "备货", "进多少"],
        "qa": {
            "analysis": "进货量看两个数：近七天平均销量和当前剩余库存。",
            "strategy": "打开参谋页的「明天怎么备」，按建议量下单；没把握的商品先按建议的一半进。",
            "benefit": "按建议量备货通常能把缺货和积压都压住。",
        },
    },
    {
        "keys": ["赊账", "欠款", "催"],
        "qa": {
            "analysis": "赊账拖得越久越难收回，账龄三十天以上要重点盯。",
            "strategy": "打开赊账客户页看账龄分布，先用「委婉话术」发微信，大额的月底当面结。",
            "benefit": "及时跟进通常能把回款周期压回两周内。",
        },
    },
]

_GENERIC_FALLBACK = {
    "analysis": "网络军师暂时不在线（可能未配置或已达调用上限）。",
    "strategy": "先看看下面的快捷问题，或稍后再试；记账、库存、报表功能不受影响。",
    "benefit": "常用问题都有现成答案。",
}


def _fallback_answer(question: str) -> dict:
    q = question or ""
    for f in _FALLBACKS:
        if any(k in q for k in f["keys"]):
            return dict(f["qa"], fallback=True)
    return dict(_GENERIC_FALLBACK, fallback=True)


async def _stall_context(db: AsyncSession, merchant_id: uuid.UUID) -> str:
    """拼摊位真实数据上下文（三段小查询，控制在毫秒级）。"""
    # BUG-30：业务日按 CST 口径（date.today() 依赖服务器本地时区，UTC 部署下
    # CST 0-8 点取到 UTC 昨日窗口）；created_at 为 naive UTC，用
    # cst_day_bounds_utc 把「今天」换算成 [日始, 次日始) UTC 半开区间比对，
    # 与日结/交接班汇总同口径。
    day_start, day_end = cst_day_bounds_utc(cst_today())
    lines: list[str] = []

    today_sale = (
        await db.execute(
            select(func.count(SaleOrder.id)).where(
                SaleOrder.merchant_id == merchant_id,
                SaleOrder.created_at >= day_start,
                SaleOrder.created_at < day_end,
                SaleOrder.status.in_(("paid", "credit", "partial", "partial_refund")),
            )
        )
    ).scalar()
    lines.append(f"今日成交单数：{today_sale or 0}")

    inv_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                func.sum(InventoryRecord.quantity),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided.is_(False),
            )
            .group_by(InventoryRecord.product_id)
            .order_by(func.sum(InventoryRecord.quantity).desc())
            .limit(5)
        )
    ).all()
    if inv_rows:
        top = "、".join(f"商品{pid}余{qty:g}" for pid, qty in inv_rows if qty)
        lines.append(f"库存最多的5个：{top}")

    seven_day_qty = (
        await db.execute(
            select(func.sum(func.abs(InventoryRecord.quantity))).where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.event_type == "sale",
                InventoryRecord.is_voided.is_(False),
            )
        )
    ).scalar()
    lines.append(
        f"历史累计销量（斤/件）：{seven_day_qty or 0:g}" if seven_day_qty else "历史销量：暂无记录"
    )

    return "\n".join(lines)


async def _record_ai_ask(db: AsyncSession, merchant_id: uuid.UUID) -> None:
    """AI 问数计量：商户租户当日 ai_ask 指标 +1（UsageRecord 按日 upsert）。

    失败静默（计量不影响问答主链路）；未绑定租户的商户跳过。
    """
    try:
        from sqlalchemy import update as sa_update

        tenant_id = (
            await db.execute(select(Merchant.tenant_id).where(Merchant.id == merchant_id))
        ).scalar()
        if tenant_id is None:
            return
        # BE-028：与 quota.record_usage / admin/operations 统一使用 CST 业务日键。
        today = cst_today().isoformat()
        update_result = cast(
            CursorResult[Any],
            await db.execute(
                sa_update(UsageRecord)
                .where(
                    UsageRecord.tenant_id == tenant_id,
                    UsageRecord.metric == "ai_ask",
                    UsageRecord.recorded_date == today,
                )
                .values(value=UsageRecord.value + 1)
            ),
        )
        if not update_result.rowcount:
            db.add(UsageRecord(tenant_id=tenant_id, metric="ai_ask", recorded_date=today, value=1))
        await db.commit()
    except Exception:  # noqa: BLE001 — 计量兜底不外抛
        logger.warning("ai_ask 计量失败（不影响问答）", exc_info=True)
        await db.rollback()


async def answer_question(db: AsyncSession, merchant_id: uuid.UUID, question: str) -> dict:
    q = (question or "").strip()[:_MAX_QUESTION_CHARS]
    if not q:
        return {"error": "问题不能为空"}

    await _record_ai_ask(db, merchant_id)

    if not llm_ready():
        return {"question": q, "answer": _fallback_answer(q)}

    context = await _stall_context(db, merchant_id)
    data = await chat_json(
        _SYSTEM_PROMPT,
        f"摊位数据：\n{context}\n\n摊主的问题：{q}",
        merchant_id=merchant_id,
    )
    if data and all(k in data for k in ("analysis", "strategy")):
        return {
            "question": q,
            "answer": {
                "analysis": str(data.get("analysis", ""))[:300],
                "strategy": str(data.get("strategy", ""))[:400],
                "benefit": str(data.get("benefit", ""))[:200],
                "fallback": False,
            },
        }
    logger.info("advisor ask fell back (llm unavailable or bad contract)")
    return {"question": q, "answer": _fallback_answer(q)}
