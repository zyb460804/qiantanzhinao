"""大模型兜底解析：规则引擎拿不准时，把原始口语交给 LLM 重解析。

与 voice_parser 的分工（刻意设计成"兜底"而不是"替换"）：
  - 规则引擎仍是主路径：离线可用、零调用成本、行为可预测，且由 1000+ 测试锁定。
  - 只有规则解析出现缺失字段/低置信时才调用模型，省 token 也省延迟。
  - 模型只负责"听懂人话"，不负责算账：金额一律在本模块按 数量×单价 重算，
    模型自相矛盾时以重算值为准。
  - 模型结果置信度封顶低于小程序「直接确认」门槛（0.8），必须人工点一次
    确认才入账 —— 账本一致性不接受未经核对的自动写入。
  - 任何网络/解析失败都静默回退规则结果，绝不阻断记账主流程。
  - 成本防护（审计 P2-2）：传入 merchant_id 时按商户做滑动窗口频控 +
    连续失败熔断，超限/熔断期间静默跳过模型调用（进程内存实现，多进程
    部署需换 Redis 集中式存储）。
"""

import json
import logging
import math
import re
import time
import uuid
from collections import OrderedDict

import httpx

from app.config import settings
from app.services.voice_parser import _inherit_product, detect_expense_category


logger = logging.getLogger(__name__)

# 与 confirm 白名单、小程序渲染口径逐字段对齐的事件类型
_EVENT_TYPES = ("purchase", "sale", "waste", "expense", "credit")
_UNITS = ("公斤", "千克", "斤", "个", "把", "箱", "袋", "件", "筐")
# 金额上限与 VoiceCorrection / expense.py / catalog.py 同口径（防脏数据进报表）
_MAX_AMOUNT = 1_000_000.0
_MAX_QUANTITY = 100_000.0
_MAX_PRODUCT_CHARS = 50
_MAX_PARTY_CHARS = 50
_MAX_TIME_HINT_CHARS = 20
# 输入上限与 voice.py 的 500 字校验一致；词表进 prompt 的条数上限控 token
_MAX_TEXT_CHARS = 500
_MAX_CATALOG_TERMS = 80

_SYSTEM_PROMPT = (
    """你是菜市场摊主记账口的解析器。把一段口语（可能带识别错字、方言、汉字数字）
拆成结构化流水，只输出 JSON，不要任何解释文字。

输出格式（严格遵守，字段不得增删）：
{"events":[{"event_type":"purchase|sale|waste|expense|credit","product":"商品标准名或null","""
    """"product_word":"摊主原话里的商品词或null","specification":"摊主提到的商品分级规格词"""
    """（如 精品/大果/小份）或null","quantity":数字或null,"unit":"斤|公斤|个|箱|袋|件|把|筐","""
    """"unit_cost":进货单价或null,"unit_price":销售单价或null,"total_amount":该笔金额或null,"""
    """"party_name":"客户或供应商名或null","is_credit":true|false,"is_repay":true|false,"""
    """"time_hint":"昨天/上周等时间词原文或null"}]}

判定规则：
1. 「进价/进货价/成本价/买价/拿货价」后面的数填 unit_cost；
   「卖价/售价/零售价/出货价」后面的数填 unit_price。两者绝不能互换或混填。
2. 「X元一斤」「X毛一斤」「每斤X元」「一斤X元」说的是单价，不是这一单的总额。
3. 「卖了15斤，卖价1元一斤」是一笔交易：后半句只补价格，不要另起一笔。
4. 「剩余5斤，按8毛一斤卖完了」是一笔，数量取 5 斤（尾货卖出）。
5. 「一共/总共花了40块」是对前一笔的合计，不另起一笔。
6. 同一句话里后面省略商品时，沿用前面已出现的商品，每笔都要填上 product。
7. 只报「摊位费/房租/水电/罚款/税费」这类支出且没有商品时，
   event_type 用 expense，只填 total_amount，其余商品数量字段留 null。
8. 「报损」不走这里；「坏了/扔了/烂了」记 waste，不要记成进货或销售。
9. 数字照实抽取：原文没说的填 null。禁止编造数字，禁止为凑完整而猜测。
10. 一次说多笔交易就输出多个 events，按说话顺序排列。
11. 「精品」「大果」「小份」这类同一商品的分级词填 specification（照抄原词，
    原文没有就填 null；不把规格词并进商品名）。
12. 赊账/欠款/记账/挂账/月结等关键词命中（如「老王赊了20块」「赵老板赊了3斤白菜，15块」）
   或还钱（如「给老王还了50块」）时，event_type 用 credit：party_name 填客户名、
   total_amount 填金额、is_credit=true（欠款）或 is_repay=true（还款）。
   赊账句可以带商品：product/product_word/quantity/unit 照实填写，仅作描述
   （confirm 不动库存），unit_cost/unit_price 留 null；纯还钱句没有商品语义，
   商品/数量留 null。赊账关键词命中时绝不能把该句改判成 purchase 或 sale。

示例
输入：今天买了西瓜20斤，进价5毛一斤，卖了15斤，卖价1元一斤，剩余5斤，按照8毛一斤卖完了
输出：{"events":[{"event_type":"purchase","product":"西瓜","product_word":"西瓜","quantity":20,"unit":"斤","unit_cost":0.5,"unit_price":null,"total_amount":null,"party_name":null,"is_credit":false,"is_repay":false,"time_hint":"今天"},{"event_type":"sale","product":"西瓜","product_word":"西瓜","quantity":15,"unit":"斤","unit_cost":null,"unit_price":1,"total_amount":null,"party_name":null,"is_credit":false,"is_repay":false,"time_hint":null},{"event_type":"sale","product":"西瓜","product_word":"西瓜","quantity":5,"unit":"斤","unit_cost":null,"unit_price":0.8,"total_amount":null,"party_name":null,"is_credit":false,"is_repay":false,"time_hint":null}]}
"""
)


def llm_ready() -> bool:
    """配置是否足以调用模型（未配齐时整条兜底链路静默关闭）。"""
    return bool(settings.llm_enabled and settings.llm_api_key and settings.llm_base_url)


# ── 成本型 DoS 防护（审计 P2-2）：每商户频控 + 连续失败熔断 ──────────────
# 进程内存实现（定位与 core/rate_limiter.MemoryBackend 一致）：多 worker /
# 多实例部署时各进程独立计数，实际放行量为 限额 × 进程数；需要全局精确
# 限额时应改造为 Redis 集中式后端（参照 core/rate_limiter.py 的 RedisBackend）。
_MAX_GUARD_ENTRIES = 10_000
_GUARD_CALLS: OrderedDict[str, list[float]] = OrderedDict()  # 滑动窗口内的调用时间戳
_GUARD_FAILS: OrderedDict[str, int] = OrderedDict()  # 连续失败计数
_GUARD_FAIL_AT: dict[str, float] = {}  # 最近失败时刻（用于 TTL 清理）
_GUARD_OPEN_UNTIL: OrderedDict[str, float] = OrderedDict()  # 熔断打开的截止时刻（monotonic）
_RATE_WINDOW_SECONDS = 60.0


def _reset_guard() -> None:
    """清空频控/熔断状态。仅供测试隔离使用（生产无调用方）。"""
    _GUARD_CALLS.clear()
    _GUARD_FAILS.clear()
    _GUARD_FAIL_AT.clear()
    _GUARD_OPEN_UNTIL.clear()


def _guard_key(merchant_id) -> str:
    return str(merchant_id)


def _purge_guard_entries(now: float) -> None:
    """清理已过期的频控/熔断状态，防止多商户长尾运行内存无界增长。"""
    for k, exp in list(_GUARD_OPEN_UNTIL.items()):
        if now >= exp:
            _GUARD_OPEN_UNTIL.pop(k, None)
    for k in list(_GUARD_CALLS.keys()):
        recent = [t for t in _GUARD_CALLS[k] if now - t < _RATE_WINDOW_SECONDS]
        if recent:
            _GUARD_CALLS[k] = recent
        else:
            _GUARD_CALLS.pop(k, None)
    fail_ttl = max(_RATE_WINDOW_SECONDS, float(settings.llm_breaker_open_seconds))
    for k in list(_GUARD_FAILS.keys()):
        last_fail = _GUARD_FAIL_AT.get(k, 0.0)
        if now - last_fail >= fail_ttl:
            _GUARD_FAILS.pop(k, None)
            _GUARD_FAIL_AT.pop(k, None)


def _ensure_guard_capacity(
    mapping: OrderedDict,
    key: str,
    now: float,
    *,
    on_evict=None,
) -> None:
    max_entries = max(1, _MAX_GUARD_ENTRIES)
    if key in mapping or len(mapping) < max_entries:
        return
    _purge_guard_entries(now)
    while len(mapping) >= max_entries:
        evicted_key, _ = mapping.popitem(last=False)
        if on_evict is not None:
            on_evict(evicted_key)


def _guard_allows(merchant_id) -> bool:
    """只读探测：该商户当前是否被频控/熔断拦截（不记录命中）。"""
    if merchant_id is None:
        return True
    key = _guard_key(merchant_id)
    now = time.monotonic()
    open_until = _GUARD_OPEN_UNTIL.get(key)
    if open_until is not None:
        if now < open_until:
            return False
        _GUARD_OPEN_UNTIL.pop(key, None)
    limit = settings.llm_rate_limit_per_minute
    if limit > 0:
        calls = [t for t in _GUARD_CALLS.get(key, []) if now - t < _RATE_WINDOW_SECONDS]
        if len(calls) >= limit:
            return False
    return True


def _guard_admit(merchant_id) -> bool:
    """放行判定并记录一次调用进滑动窗口（真正发起模型调用前调用）。

    静默跳过是刻意设计：与「兜底链路不得向上抛」的既有原则一致，
    拦截时只留 warning 级日志且不记摊主原文，响应结构不受影响。
    """
    if merchant_id is None:
        return True
    key = _guard_key(merchant_id)
    now = time.monotonic()
    open_until = _GUARD_OPEN_UNTIL.get(key)
    if open_until is not None:
        if now < open_until:
            logger.warning(
                "大模型兜底解析熔断打开中，跳过本次调用（merchant=%s，剩余 %.0f 秒）",
                key,
                open_until - now,
            )
            return False
        _GUARD_OPEN_UNTIL.pop(key, None)
    limit = settings.llm_rate_limit_per_minute
    if limit > 0:
        calls = [t for t in _GUARD_CALLS.get(key, []) if now - t < _RATE_WINDOW_SECONDS]
        if not calls:
            _GUARD_CALLS.pop(key, None)
        if len(calls) >= limit:
            logger.warning(
                "大模型兜底解析触发每商户频控，跳过本次调用（merchant=%s，限额 %d/分钟）",
                key,
                limit,
            )
            return False
        calls.append(now)
        _ensure_guard_capacity(_GUARD_CALLS, key, now)
        _GUARD_CALLS[key] = calls
        _GUARD_CALLS.move_to_end(key)
    return True


def _guard_record_failure(merchant_id) -> None:
    """调用失败（网络/超时/JSON 不可信/事件全被剔除）→ 连续失败 +1，
    达阈值即打开熔断；打开时清零计数，窗口期过后从零重新累计。"""
    if merchant_id is None:
        return
    key = _guard_key(merchant_id)
    now = time.monotonic()
    fails = _GUARD_FAILS.get(key, 0) + 1
    threshold = settings.llm_breaker_fail_threshold
    if threshold > 0 and fails >= threshold:
        _ensure_guard_capacity(_GUARD_OPEN_UNTIL, key, now)
        _GUARD_OPEN_UNTIL[key] = now + settings.llm_breaker_open_seconds
        _GUARD_OPEN_UNTIL.move_to_end(key)
        _GUARD_FAILS.pop(key, None)
        _GUARD_FAIL_AT.pop(key, None)
        logger.warning(
            "大模型兜底解析连续失败达阈值，熔断打开 %d 秒（merchant=%s）",
            settings.llm_breaker_open_seconds,
            key,
        )
    else:
        _ensure_guard_capacity(
            _GUARD_FAILS,
            key,
            now,
            on_evict=lambda k: _GUARD_FAIL_AT.pop(k, None),
        )
        _GUARD_FAILS[key] = fails
        _GUARD_FAILS.move_to_end(key)
        _GUARD_FAIL_AT[key] = now


def _guard_record_success(merchant_id) -> None:
    """成功一次即清零连续失败计数（半开恢复后首个成功即回到健康态）。"""
    if merchant_id is None:
        return
    key = _guard_key(merchant_id)
    _GUARD_FAILS.pop(key, None)
    _GUARD_FAIL_AT.pop(key, None)
    open_until = _GUARD_OPEN_UNTIL.get(key)
    if open_until is not None and time.monotonic() >= open_until:
        _GUARD_OPEN_UNTIL.pop(key, None)


def should_fallback(events: list[dict], merchant_id: str | uuid.UUID | None = None) -> bool:
    """规则结果是否需要模型兜底。

    注意：规则引擎返回空列表是**刻意抑制**（报损话术、纯「数量+单价」短语
    不成业务事件），此处不得复活它们，只在"有事件但信息不全"时出手。

    merchant_id 用于成本防护（频控/熔断只读探测）：持 token 商户可用刻意
    低置信文本高频刷 LLM 账单（审计 P2-2），被拦截时返回 False 以保留
    规则结果。None（默认）不限流，保持向后兼容。
    """
    if not llm_ready() or not events:
        return False
    if not _guard_allows(merchant_id):
        return False
    threshold = settings.llm_fallback_confidence
    return any(
        event.get("missing_fields") or (event.get("confidence") or 0.0) < threshold
        for event in events
    )


def _num(value: object, upper: float) -> float | None:
    """宽松但收紧的数值抽取：非数/负数/越界一律视为未提供。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0 or parsed > upper:
        return None
    return round(parsed, 2)


def _word(value: object, limit: int) -> str | None:
    """短文本字段：非字符串/空/超长一律丢弃（截断会造出假商品名）。"""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > limit:
        return None
    return cleaned


def _sanitize_word(value: object, limit: int) -> str | None:
    """LLM 输出的自由文本字段：长度校验后再过展示名净化（与 asr_text 同规则）。

    规则引擎的 party_name/time_hint 是净化后原文的子串、天然安全，但模型
    输出不受输入字符集约束（幻觉/口语诱导可携带 <>"'`），不过净化就会绕过
    全库「落库回显必净化」不变量直通 VoiceLog.parsed_event 与小程序渲染。
    净化只删字符不增长；净化后为空视为未提供。
    """
    # 延迟导入：catalog 是 router，服务模块顶层 import 会引入环。
    from app.routers.catalog import _sanitize_display_name

    word = _word(value, limit)
    if word is None:
        return None
    return _sanitize_display_name(word) or None


def _coerce_event(raw: object, asr_text: str) -> dict | None:
    """把模型返回的单条事件收敛成本地可信结构；不可信则整条丢弃。"""
    if not isinstance(raw, dict):
        return None
    event_type = raw.get("event_type")
    if event_type not in _EVENT_TYPES:
        return None

    quantity = _num(raw.get("quantity"), _MAX_QUANTITY)
    unit = raw.get("unit") if raw.get("unit") in _UNITS else "斤"
    unit_cost = _num(raw.get("unit_cost"), _MAX_AMOUNT)
    unit_price = _num(raw.get("unit_price"), _MAX_AMOUNT)
    total_amount = _num(raw.get("total_amount"), _MAX_AMOUNT)
    party_name = _sanitize_word(raw.get("party_name"), _MAX_PARTY_CHARS)
    product = _word(raw.get("product"), _MAX_PRODUCT_CHARS)
    product_word = _word(raw.get("product_word"), _MAX_PRODUCT_CHARS) or product
    # 规格收银（V6）：模型报的分级词（精品/大果/小份）。反幻觉同商品口径：
    # 原文找不到的规格词视为编造丢弃，规格映射交由 voice 层的规格索引完成。
    spec_word = _sanitize_word(raw.get("specification"), 30)
    if spec_word and spec_word not in asr_text:
        spec_word = None

    # 反幻觉：模型给的商品名必须能在原文里找到（标准名或摊主原词任一命中），
    # 否则视为编造，丢回商品缺失由人补，绝不替摊主凭空记一个品项。
    if product and product not in asr_text and (product_word or "") not in asr_text:
        product = product_word = None

    missing: list[str] = []
    expense_category: str | None = None

    if event_type == "expense":
        # 费用不碰库存口径：商品/数量/单价一律清空，分类由本地词表决定
        quantity = unit = unit_cost = unit_price = None
        product = product_word = None
        spec_word = None
        expense_category = detect_expense_category(asr_text)
        if total_amount is None:
            missing.append("amount")
    elif event_type == "credit":
        # 赊账/回款直写欠款本（confirm 的 _confirm_credit_event），不碰库存口径。
        # 遗留#5（QA 2026-10-03，对齐规则引擎 voice_parser 的 credit 分支）：
        # 赊账关键词命中即判 credit 且可携带商品名/数量作描述性字段——
        # 「赵老板赊了3斤白菜，15块」在此不得被改写回货物事件或抹掉商品线索；
        # 单价口径字段一律清空。纯回款话术商品无意义，保留置空（与规则引擎
        # 回款分支一致：带数量的回款本来就是货物事件，不会以 credit 到这里）。
        unit_cost = unit_price = None
        if bool(raw.get("is_repay")):
            quantity = unit = None
            product = product_word = None
            spec_word = None
        if total_amount is None:
            missing.append("amount")
        if party_name is None:
            missing.append("party")
    else:
        active = unit_cost if event_type == "purchase" else unit_price
        if active is None and total_amount is not None and quantity:
            derived = round(total_amount / quantity, 2)
            # 隐含单价同样受金额上限约束（极小数量反推天价单价属脏数据）
            if derived <= _MAX_AMOUNT:
                active = derived
        if active is not None and quantity is not None:
            # 金额由本地按 数量×单价 定稿：模型只报单价就不参与算账，
            # 报了又自相矛盾时以重算值为准（与 confirm 的 P0-1 兜底同口径）。
            recomputed = round(active * quantity, 2)
            # 出口复检上限：数量×单价可远超 _num 的单项钳制（1e5×1e6=1e11），
            # 超限按「未提供」处理（与文档第 3 节、VoiceCorrection le 同口径），
            # 不落 Numeric(12,2) 超界的脏值。
            total_amount = recomputed if recomputed <= _MAX_AMOUNT else None
        if event_type == "waste":
            unit_cost = unit_price = None
        elif event_type == "purchase":
            unit_cost, unit_price = active, None
        else:
            unit_cost, unit_price = None, active

        if not product:
            missing.append("product")
        if quantity is None:
            missing.append("quantity")
        if event_type in ("sale", "purchase") and total_amount is None:
            missing.append("amount")
        # 三样全空的噪声事件不值得留一张卡
        if product is None and quantity is None and total_amount is None:
            return None

    confidence = min(settings.llm_max_confidence, max(0.0, 1.0 - 0.15 * len(missing)))

    return {
        "event_type": event_type,
        "product": product,
        "product_word": product_word,
        "specification_word": spec_word,
        "quantity": quantity,
        "unit": unit,
        "unit_cost": unit_cost,
        "unit_price": unit_price,
        "total_cost": total_amount if event_type == "purchase" else None,
        "total_revenue": total_amount if event_type == "sale" else None,
        "total_amount": total_amount,
        "time_hint": _sanitize_word(raw.get("time_hint"), _MAX_TIME_HINT_CHARS),
        "expense_category": expense_category,
        "party_name": party_name,
        "is_credit": bool(raw.get("is_credit")),
        "is_repay": bool(raw.get("is_repay")),
        "confidence": round(confidence, 2),
        "missing_fields": missing,
        "warning": "大模型兜底解析，请核对后再确认",
        "parser": "llm",
    }


def _extract_json(content: str | None) -> dict | None:
    """容错解析：部分服务商不支持 response_format，会带 ```json 围栏或前后缀。"""
    if not content:
        return None
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", content.strip())
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _user_prompt(asr_text: str, product_names: list[str]) -> str:
    catalog = "、".join(dict.fromkeys(product_names[:_MAX_CATALOG_TERMS]))
    return f"【商品词表】{catalog or '（空）'}\n【摊主原话】{asr_text}"


async def _chat_completion(messages: list[dict]) -> str | None:
    """OpenAI 兼容 chat/completions。任何异常都返回 None 交给调用方回退。"""
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
            resp = await client.post(
                url,
                json={
                    "model": settings.llm_model,
                    "messages": messages,
                    "temperature": 0,
                    "max_tokens": 900,
                    "response_format": {"type": "json_object"},
                },
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
    except Exception:  # noqa: BLE001 — 兜底链路不得向上抛
        # 只记失败不记原文：摊主的经营内容不进日志。
        logger.warning("大模型兜底解析调用失败，回退规则解析结果", exc_info=True)
        return None


async def chat_json(
    system_prompt: str, user_prompt: str, merchant_id: str | uuid.UUID | None = None
) -> dict | None:
    """通用「问 LLM 要 JSON」入口（军师自由问数等场景复用）。

    与 parse_events 同一套成本防护（频控/熔断）；任何失败返回 None 由调用方降级。
    """
    if not _guard_admit(merchant_id):
        return None
    content = await _chat_completion(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
    )
    if content is None:
        _guard_record_failure(merchant_id)
        return None
    data = _extract_json(content)
    if not isinstance(data, dict):
        _guard_record_failure(merchant_id)
        return None
    _guard_record_success(merchant_id)
    return data


async def parse_events(
    asr_text: str, product_names: list[str], merchant_id: str | uuid.UUID | None = None
) -> list[dict] | None:
    """让模型重解析整段口语；返回 None 表示不可用，调用方应保留规则结果。

    merchant_id 传入时启用成本防护：频控超限/熔断打开期间直接返回 None
    （静默跳过，不抛错、不影响响应结构），调用结果同时驱动熔断计数——
    成功一次清零连续失败，失败累计达阈值后熔断打开。
    """
    text = asr_text.strip()[:_MAX_TEXT_CHARS]
    if not _guard_admit(merchant_id):
        return None
    content = await _chat_completion(
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _user_prompt(text, product_names)},
        ]
    )
    if content is None:
        _guard_record_failure(merchant_id)
        return None
    data = _extract_json(content)
    if not data or not isinstance(data.get("events"), list):
        logger.warning("大模型兜底解析返回内容不符合 JSON 契约，回退规则解析结果")
        _guard_record_failure(merchant_id)
        return None

    events: list[dict] = []
    for raw in data["events"][: settings.llm_max_events]:
        coerced = _coerce_event(raw, text)
        if coerced is not None:
            events.append(coerced)
    if not events:
        _guard_record_failure(merchant_id)
        return None
    _guard_record_success(merchant_id)
    # 商品继承会给置信度回加 0.05（规则引擎口径），此处重新封顶：
    # 模型解析出来的账不允许摸到「免确认」门槛。
    for event in _inherit_product(events):
        event["confidence"] = min(event["confidence"], settings.llm_max_confidence)
    return events
