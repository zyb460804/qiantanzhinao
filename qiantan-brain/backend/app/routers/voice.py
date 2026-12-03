"""Voice accounting API router — core Phase 1 module."""

import json
import logging
import re
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.pagination import paged_envelope, sanitize_limit, sanitize_page
from app.core.security import get_current_merchant
from app.core.timezone import cst_day_bounds_utc, cst_now, cst_today, utc_now
from app.database import get_db
from app.models.ai_action import AIAction
from app.models.audit import AuditLog
from app.models.batch import BatchLifecycle
from app.models.catalog import ProductAlias, ProductSKU, ProductSpecification
from app.models.expense import Expense
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.product import ProductCategory
from app.models.staff import ROLE_PERMISSIONS
from app.models.voice import VoiceLog

# QA-08：语音→费用链路把 ASR 原文未净化写入 expenses.description（存储型 XSS
# 载体），直接复用 catalog 的名称净化函数剥 <> " ' `，不复制粘贴实现。
from app.routers.catalog import _sanitize_display_name
from app.routers.staff import _resolve_operator_role, require_permission
from app.schemas.voice import (
    VoiceConfirmRequest,
    VoiceConfirmResponse,
    VoiceCorrectRequest,
    VoiceCorrectResponse,
    VoiceEditRequest,
    VoiceEditResponse,
    VoiceLogsResponse,
    VoiceParseTextRequest,
    VoiceParseTextResponse,
    VoiceTodayCountResponse,
    VoiceUploadResponse,
    VoiceVoidRequest,
    VoiceVoidResponse,
)
from app.services import asr_iflytek, llm_parser
from app.services.accounts_service import get_customer_balance, record_customer_receivable
from app.services.advisor_qa import answer_question
from app.services.batch import consume_batches_fifo, create_batch, rollback_batch_on_void
from app.services.settlement_guard import ensure_settlement_open
from app.services.sku_service import resolve_sku_id
from app.services.unit_conversion import convert_to_base_unit
from app.services.voice_ledger import (
    prune_stale_parsed_logs,
    sync_voice_receivables,
    void_voice_confirmed_record,
)
from app.services.voice_parser import (
    classify_intent,
    detect_expense_category,
    detect_unsupported_waste_report,
    parse_voice_events,
)


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/voice", tags=["voice"])


_RULES_DIR = Path(__file__).parent.parent / "rules"

# 修复 C-9：音频上传大小/类型上限（参照 vision.py 的 _MAX_IMAGE_SIZE 模式）。
_MAX_AUDIO_SIZE = 25 * 1024 * 1024
_AUDIO_EXT_WHITELIST = {".wav", ".mp3", ".m4a", ".amr", ".aac", ".ogg", ".opus"}

# QA-30：音频魔数嗅探——扩展名/Content-Type 均可伪造（exe 字节改名 .wav 此前
# 被接受落盘）。按扩展名核对文件头真实格式，不匹配一律拒绝。
#   WAV=RIFF....WAVE；MP3=ID3 或 MPEG 帧同步(FF Ex)；AAC=ADTS 同步(FF Fx)；
#   AMR=#!AMR；M4A=偏移4的 ftyp 盒；OGG/OPUS=OggS 容器。
_AUDIO_MAGIC_CHECKS = {
    ".wav": lambda b: b[:4] == b"RIFF" and b[8:12] == b"WAVE",
    ".mp3": lambda b: b[:3] == b"ID3" or (len(b) >= 2 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0),
    ".aac": lambda b: len(b) >= 2 and b[0] == 0xFF and (b[1] & 0xF0) == 0xF0,
    ".amr": lambda b: b[:5] == b"#!AMR",
    ".m4a": lambda b: len(b) >= 8 and b[4:8] == b"ftyp",
    ".ogg": lambda b: b[:4] == b"OggS",
    ".opus": lambda b: b[:4] == b"OggS",
}


def _mp3_carries_executable(audio_bytes: bytes) -> bool:
    """QA2-11：mp3 容器剥掉 ID3v2 标签后扫描可执行头（B-204 防线补口）。

    ID3v2 头 10 字节，其中字节 6-9 是 synchsafe 编码的标签体大小（每字节
    仅用低 7 位）；跳过「头 + 标签体」后再看有效载荷的前 4KB 是否携带
    MZ（DOS/PE 头）或 PE 签名——命中即视为借合法容器夹带可执行内容。
    """
    if not audio_bytes.startswith(b"ID3") or len(audio_bytes) < 10:
        return False
    tag_size = (
        ((audio_bytes[6] & 0x7F) << 21)
        | ((audio_bytes[7] & 0x7F) << 14)
        | ((audio_bytes[8] & 0x7F) << 7)
        | (audio_bytes[9] & 0x7F)
    )
    payload = audio_bytes[10 + tag_size :]
    window = payload[:4096]
    if not window:
        return False
    if window.startswith(b"MZ"):
        return True
    return b"PE\x00\x00" in window


def _load_product_names() -> list[str]:
    config_path = _RULES_DIR / "product_categories.json"
    if config_path.exists():
        with open(config_path, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("product_names", [])
    return ["白菜", "土豆", "豆腐", "猪肉"]


def _json_safe(value):
    """JSON 列不能存 Decimal：parsed_event 里的数值统一 float 化。

    旧代码往 parsed_event 塞 Decimal 却因 JSON 列原地变更不被追踪而从未
    真正落库；flag_modified 修复后 flush 会真实序列化，必须先转 float。
    """
    if isinstance(value, Decimal):
        return float(value)
    return value


def _dec(value) -> Decimal | None:
    """宽松转 Decimal；None/非法值返回 None。"""
    if value is None:
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse_decimal(value, field_label: str = "数值") -> Decimal:
    """严格解析数值为有限 Decimal；非法/NaN/Inf 抛出 400 而非 500（BE-022）。"""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail=f"{field_label}格式不正确",
        ) from None
    if not d.is_finite():
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail=f"{field_label}格式不正确",
        )
    return d


# BE-014：允许使用语音上传/解析/日志的角色（拒绝停用员工、viewer 只读角色及未授权角色）
_VOICE_ALLOWED_ROLES: frozenset[str] = frozenset(
    {"owner", "manager", "cashier", "purchaser", "stocker", "accountant"}
)


async def _require_voice_access(
    request: Request,
    merchant: Merchant,
    db: AsyncSession,
) -> tuple[str, uuid.UUID | None]:
    """校验操作者在职状态与语音功能访问权限（BE-014）。"""
    role, staff_id = await _resolve_operator_role(db, merchant, request)
    if role not in _VOICE_ALLOWED_ROLES:
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail=f"角色 {role} 无权限使用语音记账功能",
        )
    return role, staff_id


async def _validate_voice_credit_allowed(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    customer_name: str,
    credit_amount: Decimal,
) -> None:
    """语音赊账前校验客户信用档案（停赊/超额拒绝，BE-022）。"""
    clean_name = (customer_name or "").strip()
    if not clean_name or credit_amount <= 0:
        return
    from app.models.accounts import CustomerCreditProfile

    profile = (
        await db.execute(
            select(CustomerCreditProfile).where(
                CustomerCreditProfile.merchant_id == merchant_id,
                CustomerCreditProfile.customer_name == clean_name,
            )
        )
    ).scalar_one_or_none()
    if profile is None:
        return
    if profile.is_blocked:
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail=f"客户「{clean_name}」已被停赊：{profile.block_reason or '请联系老板解冻'}",
        )
    if profile.credit_limit is not None:
        current_balance = await get_customer_balance(db, merchant_id, clean_name)
        if current_balance + credit_amount > profile.credit_limit:
            remaining = max(profile.credit_limit - current_balance, Decimal("0"))
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail=(
                    f"客户「{clean_name}」超出信用额度（额度 ¥{float(profile.credit_limit):.2f}，"
                    f"当前欠款 ¥{float(current_balance):.2f}，可用 ¥{float(remaining):.2f}）"
                ),
            )


async def _validate_voice_repay_allowed(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    customer_name: str,
    repay_amount: Decimal,
) -> None:
    """语音回款前校验欠款余额（不得写穿应收变成负数，BE-022）。"""
    clean_name = (customer_name or "").strip()
    _dialect = getattr(db.bind.dialect, "name", "") if db.bind is not None else ""
    if _dialect == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"customer-repay:{merchant_id}:{clean_name}"},
        )
    current_balance = await get_customer_balance(db, merchant_id, clean_name)
    if current_balance <= 0:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="该客户当前没有欠款",
        )
    if repay_amount > current_balance:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail=f"回款金额不能超过当前欠款 ¥{float(current_balance):.2f}",
        )


def _recompute_amounts(merged: dict, prev: dict, corrections_keys: set) -> dict:
    """P0-1 修复：数量/单价被修正时同步重算金额。

    规则（用户显式修正 total_amount 时尊重用户输入，不重算）：
      - 事件单价存在（sale→unit_price，purchase→unit_cost）且数量存在：
        total = 数量 × 单价；
      - 单价缺失但修正了数量，且旧值可折算隐含单价（旧total/旧数量）：
        total = 隐含单价 × 新数量；
      - 只修正了单价且数量存在：total = 数量 × 新单价。
    同步回写 total_revenue（sale）/ total_cost（purchase）保持口径一致。
    """
    if "total_amount" in corrections_keys:
        return merged
    etype = merged.get("event_type") or prev.get("event_type")
    qty = _dec(merged.get("quantity"))
    if qty is None or qty <= 0:
        return merged
    price = _dec(merged.get("unit_price")) if etype == "sale" else _dec(merged.get("unit_cost"))
    if price is None and ("unit_price" in corrections_keys or "unit_cost" in corrections_keys):
        # 用户显式清空/未给单价时不猜
        return merged
    if price is None:
        # 修正了数量但无单价：按旧值折算隐含单价
        if "quantity" not in corrections_keys:
            return merged
        prev_qty = _dec(prev.get("quantity"))
        prev_total = _dec(
            prev.get("total_amount") or prev.get("total_revenue") or prev.get("total_cost")
        )
        if prev_qty is None or prev_qty <= 0 or prev_total is None or prev_total <= 0:
            return merged
        price = (prev_total / prev_qty).quantize(Decimal("0.0001"))
    total = (qty * price).quantize(Decimal("0.01"))
    merged["total_amount"] = float(total)
    if etype == "sale":
        merged["total_revenue"] = float(total)
    elif etype == "purchase":
        merged["total_cost"] = float(total)
    return merged


async def _lookup_product(db: AsyncSession, name: str) -> int | None:
    """Look up product_id by name. Returns None if not found."""
    if not name:
        return None
    query = select(ProductCategory.id).where(ProductCategory.name == name)
    result = await db.execute(query)
    pid = result.scalar_one_or_none()
    return pid


def _normalize_sku_key(value: str | None) -> str:
    """QA2-18：SKU 匹配的归一键 —— 连字符/下划线/空格在口述中不可闻。

    「F测加权菜」与建档名「F测-加权菜」两侧按同规则归一后比对；命中后
    入账仍用 SKU 原名（product 保留原样，展示不受影响）。
    """
    return re.sub(r"[-_\s]+", "", str(value or ""))


class _SkuMatchIndex:
    """SKU 匹配的内存索引：一次预取本商户全部 SKU + 别名，逐事件匹配零 SQL。

    匹配语义与 _match_merchant_sku 的逐查询路径逐字一致（顺序即优先级）：
      1. 标准名精确（仅活跃 SKU；uq_active_sku_name_per_merchant 保证活跃名
         唯一，dict 映射与 scalar_one_or_none 等价）
      2. 别名精确（uq_alias_per_merchant 保证每商户别名唯一；注意原路径
         此步不过滤 SKU.is_active —— 别名挂到停用 SKU 仍可命中，保持同口径）
      3. len(w)>=2：别名模糊包含（原路径此步同样不过滤 is_active，按行序取首个）
      4. len(w)>=2：标准名模糊包含（仅活跃 SKU，按行序取首个）
      5. len(w)>=2：归一键（剥 -/_/空格）先比活跃 SKU 名、再比活跃 SKU 的别名
    差异说明：模糊包含用 Python 子串比对，词中含 SQL LIKE 通配符（%/_）时
    不再按通配符解释 —— 摊主口述词经 _sanitize_display_name 净化后不含这些
    字符，实际语义不受影响。
    """

    def __init__(
        self,
        skus: list[ProductSKU],
        alias_rows: list[tuple[ProductSKU, str]],
        specs: list[ProductSpecification] | None = None,
    ):
        self._all = skus
        self._active = [s for s in skus if s.is_active]
        self._name_exact = {s.name: s for s in self._active}
        self._alias_exact = {alias: sku for sku, alias in alias_rows}
        self._alias_rows = alias_rows  # 保持 DB 返回行序（模糊/归一比对取首个）
        # V6 规格收银：本商户活跃规格按 SKU 分组（匹配零额外 SQL）。
        self._specs_by_sku: dict[uuid.UUID, list[ProductSpecification]] = {}
        for spec in specs or []:
            if spec.is_active and spec.sku_id:
                self._specs_by_sku.setdefault(spec.sku_id, []).append(spec)

    def terms(self) -> list[str]:
        """解析器词表：活跃 SKU 名 + 全部别名（与旧 _load_sku_terms 输出同序）。"""
        names = [s.name for s in self._all if s.is_active and s.name]
        aliases = [alias for _, alias in self._alias_rows if alias]
        return [*names, *aliases]

    def match(self, word: str | None) -> ProductSKU | None:
        if not word:
            return None
        w = word.strip()
        if not w:
            return None
        sku = self._name_exact.get(w)
        if sku is None:
            sku = self._alias_exact.get(w)
        if sku is None and len(w) >= 2:
            sku = next((s for s, alias in self._alias_rows if w in alias), None)
        if sku is None and len(w) >= 2:
            sku = next((s for s in self._active if w in s.name), None)
        if sku is None and len(w) >= 2:
            key = _normalize_sku_key(w)
            if key:
                sku = next((s for s in self._active if _normalize_sku_key(s.name) == key), None)
            if sku is None and key:
                sku = next(
                    (
                        s
                        for s, alias in self._alias_rows
                        if s.is_active and _normalize_sku_key(alias) == key
                    ),
                    None,
                )
        return sku

    def match_spec(
        self,
        sku_id: uuid.UUID | None,
        spec_word: str | None,
        word: str | None,
        asr_text: str,
    ) -> ProductSpecification | None:
        """V6 规格收银：sale 事件的规格映射（活跃规格内取最长名命中）。

        三条路径按优先级（命中即候选，名字最长者胜出——「大果」压过「大」）：
          1. LLM/解析层显式规格词：与规格名相等或互为包含（模型已做原文
             反幻觉，这里只做归位）
          2. 商品原词包含规格名（如口述「精品番茄」直接带分级词）
          3. 原文扫描包含规格名 —— 仅限长度 ≥2 的规格名；单字规格名（如
             「大」「小」）极易撞上「大概」「大小」等常用词，一律不参与
             模糊匹配，只认显式词与原词精确等于。
        """
        if sku_id is None:
            return None
        specs = self._specs_by_sku.get(sku_id)
        if not specs:
            return None
        best: ProductSpecification | None = None
        best_len = 0
        w = (word or "").strip()
        sw = (spec_word or "").strip()
        for spec in specs:
            name = (spec.name or "").strip()
            if not name:
                continue
            hit = False
            if sw and (
                sw == name or (len(name) >= 2 and name in sw) or (len(sw) >= 2 and sw in name)
            ):
                hit = True
            elif w and (w == name or (len(name) >= 2 and name in w)):
                hit = True
            elif len(name) >= 2 and name in (asr_text or ""):
                hit = True
            if hit and len(name) > best_len:
                best = spec
                best_len = len(name)
        return best


async def _load_merchant_sku_index(db: AsyncSession, merchant_id: uuid.UUID) -> _SkuMatchIndex:
    """一次性取本商户全部 SKU 与别名行，构建内存匹配索引（两条查询）。"""
    skus = (
        (await db.execute(select(ProductSKU).where(ProductSKU.merchant_id == merchant_id)))
        .scalars()
        .all()
    )
    alias_rows = (
        await db.execute(
            select(ProductSKU, ProductAlias.alias)
            .join(ProductAlias, ProductAlias.sku_id == ProductSKU.id)
            .where(ProductAlias.merchant_id == merchant_id)
        )
    ).all()
    # V6 规格收银：规格随索引一次预取，解析/确认链路的规格匹配零额外 SQL。
    specs = (
        (
            await db.execute(
                select(ProductSpecification).where(
                    ProductSpecification.merchant_id == merchant_id,
                    ProductSpecification.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return _SkuMatchIndex(list(skus), [tuple(row) for row in alias_rows], list(specs))


async def _match_merchant_sku(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    word: str | None,
    prefetched: _SkuMatchIndex | None = None,
) -> ProductSKU | None:
    """按用户原词匹配商户 SKU：标准名精确 → 别名精确 → 模糊包含 → 归一比对。

    prefetched 传入时走内存索引（批量预取路径，逐事件零 SQL，语义见
    _SkuMatchIndex）；None 走原逐查询路径 —— confirm/correct/edit 等
    单事件调用保持原样。
    """
    if prefetched is not None:
        return prefetched.match(word)
    if not word:
        return None
    w = word.strip()
    if not w:
        return None
    q_name = select(ProductSKU).where(
        ProductSKU.merchant_id == merchant_id,
        ProductSKU.name == w,
        ProductSKU.is_active == True,  # noqa: E712
    )
    sku = (await db.execute(q_name)).scalar_one_or_none()
    if sku is None:
        q_alias = (
            select(ProductSKU)
            .join(ProductAlias, ProductAlias.sku_id == ProductSKU.id)
            .where(ProductAlias.merchant_id == merchant_id, ProductAlias.alias == w)
        )
        sku = (await db.execute(q_alias)).scalar_one_or_none()
    if sku is None and len(w) >= 2:
        like = f"%{w}%"
        q_alias_like = (
            select(ProductSKU)
            .join(ProductAlias, ProductAlias.sku_id == ProductSKU.id)
            .where(ProductAlias.merchant_id == merchant_id, ProductAlias.alias.like(like))
            .limit(1)
        )
        sku = (await db.execute(q_alias_like)).scalars().first()
    if sku is None and len(w) >= 2:
        q_name_like = (
            select(ProductSKU)
            .where(
                ProductSKU.merchant_id == merchant_id,
                ProductSKU.is_active == True,  # noqa: E712
                ProductSKU.name.like(f"%{w}%"),
            )
            .limit(1)
        )
        sku = (await db.execute(q_name_like)).scalars().first()
    # QA2-18：以上字面匹配都未命中时，按归一键（剥 -/_/空格）比对本商户
    # 活跃 SKU 名与别名——口述「F测加权菜」应命中建档名「F测-加权菜」。
    if sku is None and len(w) >= 2:
        key = _normalize_sku_key(w)
        if key:
            candidates = (
                (
                    await db.execute(
                        select(ProductSKU).where(
                            ProductSKU.merchant_id == merchant_id,
                            ProductSKU.is_active == True,  # noqa: E712
                        )
                    )
                )
                .scalars()
                .all()
            )
            for cand in candidates:
                if _normalize_sku_key(cand.name) == key:
                    sku = cand
                    break
        if sku is None and key:
            alias_rows = (
                await db.execute(
                    select(ProductSKU, ProductAlias.alias)
                    .join(ProductAlias, ProductAlias.sku_id == ProductSKU.id)
                    .where(
                        ProductAlias.merchant_id == merchant_id,
                        ProductSKU.is_active == True,  # noqa: E712
                    )
                )
            ).all()
            for cand, alias in alias_rows:
                if _normalize_sku_key(alias) == key:
                    sku = cand
                    break
    return sku


async def _ensure_category_id(db: AsyncSession, sku: ProductSKU) -> int:
    """SKU 命中但全局品类缺失时按 SKU 名补建品类（product_id 非空约束兜底）。"""
    pid = await _lookup_product(db, sku.name)
    if pid is not None:
        return pid
    category = ProductCategory(
        name=sku.name,
        unit=sku.canonical_unit or "斤",
        shelf_life_hours=sku.shelf_life_hours or 72,
        category_group=sku.category_group,
        default_price=sku.default_sale_price,
    )
    db.add(category)
    await db.flush()
    return category.id


async def _enrich_event_with_sku(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    event: dict,
    prefetched: _SkuMatchIndex | None = None,
    asr_text: str = "",
) -> dict:
    """SKU 优先回填：命中 → product=SKU 标准名 + sku_id；未命中 → 回退品类表。

    prefetched 为批量预取的内存索引（多事件解析路径传入，避免逐事件全表扫描）。
    asr_text 供 V6 规格收银做原文规格扫描（「精品番茄两斤」→ 精品规格）。
    """
    word = event.get("product") or event.get("product_word")
    sku = await _match_merchant_sku(db, merchant_id, word, prefetched)
    if sku is not None:
        event["product_word"] = word
        event["product"] = sku.name
        event["sku_id"] = str(sku.id)
        event["product_id"] = await _lookup_product(db, sku.name)
        # V6 规格收银：只有销售事件挂规格价（进货进价/报损无价，赊账不碰库存）
        if event.get("event_type") == "sale":
            _apply_event_specification(event, sku, prefetched, word, asr_text)
    else:
        event["sku_id"] = None
        product = event.get("product")
        event["product_id"] = await _lookup_product(db, product) if product else None
        if product and word and word != product:
            event["note"] = f"未找到商品“{word}”，已按品类记录"
    return event


async def _parse_events_with_context(
    db: AsyncSession, merchant_id: uuid.UUID, asr_text: str
) -> list[dict]:
    """带商户上下文解析：SKU 词表并入品类词表，逐事件做 SKU 优先回填。

    规则引擎是主路径；只有它解析出缺失字段或低置信时，才让大模型重解析一次
    （见 llm_parser 的收敛与封顶策略）。模型不可用/输出不可信时保留规则结果，
    记账链路不因外部依赖中断。
    """
    # SKU 批量预取（P2 性能）：整个解析流程只查 2 次目录表 —— 一次取本商户
    # 全部活跃 SKU + 别名构建内存匹配索引，词表与逐事件 SKU 回填都从索引取，
    # 替代旧路径「词表 2 查 + 逐事件最多 5 类查询」（一句话 8 个事件最多 8 次
    # 全表扫描）。匹配语义与 _match_merchant_sku 落库路径逐字一致（见
    # _SkuMatchIndex）。
    match_index = await _load_merchant_sku_index(db, merchant_id)
    product_names = list(dict.fromkeys([*match_index.terms(), *_load_product_names()]))
    events = parse_voice_events(asr_text, product_names)
    # merchant_id 传入成本防护（审计 P2-2）：频控超限/熔断打开时 should_fallback
    # 直接 False，模型层零调用，规则结果原样保留。
    if llm_parser.should_fallback(events, merchant_id):
        llm_events = await llm_parser.parse_events(asr_text, product_names, merchant_id)
        if llm_events:
            events = llm_events
    for event in events:
        if event.get("event_type") == "credit":
            # 赊账/回款不挂 SKU/品类账本：品名仅作展示线索保留原词
            continue
        await _enrich_event_with_sku(db, merchant_id, event, match_index, asr_text=asr_text)
    return events


def _apply_event_specification(
    event: dict,
    sku: ProductSKU,
    match_index: _SkuMatchIndex | None,
    word: str | None,
    asr_text: str,
) -> None:
    """V6 规格收银：sale 事件映射规格，缺价时按「默认价 + price_delta」补价重算。

    摊主口述了单价（unit_price）即视为成交价，不叠加 delta（防双重计价，
    与 confirm 的补价兜底同规则）；缺价时补价并把 missing_fields 的 amount
    摘掉、置信度按 _inherit_product 同款回加 0.05 ——「精品番茄两斤」因此
    能整卡带出规格价与重算金额。
    """
    if match_index is None:
        return
    spec = match_index.match_spec(sku.id, event.get("specification_word"), word, asr_text)
    if spec is None:
        return
    event["specification"] = {
        "spec_id": str(spec.id),
        "name": spec.name,
        "price_delta": float(spec.price_delta or 0),
    }
    if event.get("unit_price") is not None or sku.default_sale_price is None:
        return
    price = (Decimal(str(sku.default_sale_price)) + Decimal(str(spec.price_delta or 0))).quantize(
        Decimal("0.01")
    )
    if price <= 0:
        return
    event["unit_price"] = float(price)
    qty = _dec(event.get("quantity"))
    if qty is not None and qty > 0:
        total = (qty * price).quantize(Decimal("0.01"))
        if total <= Decimal("1000000"):
            event["total_amount"] = float(total)
            event["total_revenue"] = float(total)
    event["missing_fields"] = [f for f in (event.get("missing_fields") or []) if f != "amount"]
    event["confidence"] = round(min(1.0, (event.get("confidence") or 0.0) + 0.05), 2)


def _multi_event_warning(events: list[dict]) -> str | None:
    """多意图提示文案（与小程序端约定字段一字不差）。

    QA-25：解析器已支持混合句拆笔并全量返回，旧文案「仅返回第1笔」与实际
    行为矛盾（前端按 events 全量渲染确认卡），改为如实提示。
    """
    if len(events) > 1:
        return f"检测到{len(events)}笔，已全部拆分，请逐笔确认"
    return None


# QA2-12（B-205）：报损话术引导文案。解析器不产出报损事件（见
# voice_parser.detect_unsupported_waste_report），前端凭该 warning
# 引导摊主去经营管理页手动报损，而不是留一张误记进货的确认卡。
_UNSUPPORTED_WASTE_WARNING = "语音报损暂不支持，请在经营管理页手动报损"


def _parse_response_warning(events: list[dict], asr_text: str) -> str | None:
    """解析响应的 warning：多意图提示优先，报损话术兜底引导。"""
    multi = _multi_event_warning(events)
    if multi is not None:
        return multi
    if not events and detect_unsupported_waste_report(asr_text):
        return _UNSUPPORTED_WASTE_WARNING
    return None


# ── 语音问经营（2026-11）：意图分流 + 军师问数转调 ────────────────────
#
# 「今天卖了多少」「哪些菜快断货」是问数不是记账：硬走解析链路会兜底成
# purchase 误记卡。此处只补「语音→意图分流」一层：
#   - 规则先行（classify_intent），拿不准时 LLM 二次确认（与记账兜底同一套
#     频控/熔断防护），任何失败默认 ledger —— 未命中查询意图零行为改变。
#   - question 分支转调 advisor_qa.answer_question（数据上下文组装 + LLM
#     防护 + 关键词降级全复用），不碰库存/费用/往来账任何账本表。
#   - 问数仅留一条 status='question' 的统计行（intent_flag='question'）+
#     一条 ai_actions 审计（action_type=advisor_ask，status=executed，
#     不进 /ai-actions/pending 待办）。
_INTENT_SYSTEM_PROMPT = (
    "你是摊主语音意图分类器。判断这句话是「记账」（陈述一笔交易：进货/卖出/"
    "损耗/支出/赊账/回款，通常带商品、数量或金额）还是「问经营」（提问或"
    "征询建议：卖了多少/哪些快断货/怎么进货/行情如何）。"
    '只输出 JSON：{"intent": "ledger" 或 "question"}'
)


async def _resolve_voice_intent(asr_text: str, merchant_id: uuid.UUID) -> str:
    """意图分流：规则先行，规则拿不准时 LLM 二次确认，失败默认 ledger。

    LLM 确认复用 chat_json 的每商户频控与熔断（与记账兜底同一预算池），
    超频/未配置/返回不可信时静默按 ledger 兜底，记账链路行为不受影响。
    """
    rule = classify_intent(asr_text)
    if rule is not None:
        return rule
    if llm_parser.llm_ready():
        data = await llm_parser.chat_json(
            _INTENT_SYSTEM_PROMPT,
            f"摊主的话：{asr_text}",
            merchant_id=merchant_id,
        )
        intent = (data or {}).get("intent")
        if intent in ("ledger", "question"):
            return intent
    return "ledger"


async def _handle_voice_question(
    db: AsyncSession,
    merchant: Merchant,
    asr_text: str,
    client_id: str | None,
    audio_url: str | None = None,
) -> dict:
    """问数分支：转调军师问数，不落正式记账流，仅记问数统计与审计。

    - voice_logs：一条 status='question' 行（intent_flag='question'），在
      pending→parsed→confirmed 生命周期之外——confirm 因 parsed_event 为
      空自然拒绝，today-count 只数 confirmed，/voice/logs 列表按新状态
      过滤，均不受污染；
    - ai_actions：advisor_ask 审计一条（问数频次/复盘可查）；
    - 答案经 advisor_qa.answer_question：LLM 不可用时走其关键词降级话术，
      问数不断服。
    """
    result = await answer_question(db, merchant.id, asr_text)
    answer = result.get("answer") or {}
    question = result.get("question") or asr_text
    row = VoiceLog(
        merchant_id=merchant.id,
        audio_url=audio_url,
        asr_text=asr_text,
        parsed_event=None,
        status="question",
        client_id=client_id,
        intent_flag="question",
    )
    audit = AIAction(
        merchant_id=merchant.id,
        action_type="advisor_ask",
        status="executed",
        title=f"语音问经营：{question[:40]}",
        payload={"question": question, "source": "voice"},
        result={"fallback": bool(answer.get("fallback"))},
        executed_by="merchant",
        executed_at=utc_now(),
    )
    db.add_all([row, audit])
    await db.commit()

    return {
        "code": 0,
        "message": "已识别为经营问题，军师来答",
        "data": {
            "voice_log_id": str(row.id),
            "asr_text": asr_text,
            "intent_hint": "question",
            "parsed": None,
            "event": None,
            "events": [],
            "warning": None,
            "advisor": {"question": question, "answer": answer},
        },
    }


async def _persist_voice_logs(
    db: AsyncSession,
    *,
    merchant_id: uuid.UUID,
    asr_text: str,
    events: list[dict],
    client_id: str | None,
    audio_url: str | None = None,
    intent_flag: str = "ledger",
) -> list[VoiceLog]:
    """一次话语的事件各建一条独立 VoiceLog（多意图前后端契约修复）。

    旧实现整句只建 1 条 log，events[1:] 是「展示卡不可确认」：前端逐卡
    「确认入账」时对缺 voice_log_id 的事件回退顶层 id，第二笔起与第一笔
    共用同一 log id，被 confirm 幂等键 voice:{log.id} 误去重（只入第一
    笔的账）。

    现约定：len(events)>1 时每笔事件独立成单（同 asr_text、各自
    parsed_event=该事件、各自待确认状态），confirm/void/edit 按 log 行
    天然隔离；len(events)<=1 时恰好一条，行为与旧版逐字段一致（无事件
    时 parsed_event=None、status=pending）。提交后把各自 voice_log_id
    回填进 events[i]——仅响应携带，落库值与旧版一致不含该字段。

    intent_flag 为语音问经营的意图冗余标记（ledger/question），记账链路
    恒为 ledger，不影响任何确认/撤销行为。
    """
    logs = [
        VoiceLog(
            merchant_id=merchant_id,
            audio_url=audio_url,
            asr_text=asr_text,
            parsed_event=events[i] if events else None,
            status="parsed" if events else "pending",
            client_id=client_id,
            intent_flag=intent_flag,
        )
        for i in range(max(len(events), 1))
    ]
    db.add_all(logs)
    await db.commit()
    for log in logs:
        await db.refresh(log)
    for event, log in zip(events, logs, strict=False):
        event["voice_log_id"] = str(log.id)
    # 解析草稿治理：parsed 只保留最新 20 条，防止反复试口音造成无限累积
    await prune_stale_parsed_logs(db, merchant_id)
    return logs


# 单位换算（A1 契约）：convert_to_base_unit(session, sku_id, quantity, from_unit)
# 返回 (换算数量, 基准单位) 或 None（SKU 未配置该换算）。
async def _convert_to_base(db: AsyncSession, sku_id: uuid.UUID, quantity: Decimal, from_unit: str):
    """调用单位换算服务，把任意单位数量换到 SKU 基准单位。"""
    return await convert_to_base_unit(db, sku_id, quantity, from_unit)


async def _sellable_qty(db: AsyncSession, merchant_id: uuid.UUID, product_id: int) -> float:
    """可售批次余量（基准单位），用于单位换算缺失时的 409 文案。"""
    q = select(func.coalesce(func.sum(BatchLifecycle.remaining_qty), 0)).where(
        BatchLifecycle.merchant_id == merchant_id,
        BatchLifecycle.product_id == product_id,
        BatchLifecycle.status.in_(("sellable", "near_expiry")),
    )
    return float((await db.execute(q)).scalar() or 0)


@router.post("/upload", response_model=VoiceUploadResponse)
async def upload_voice(
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    dialect: str = Form("mandarin"),
    client_id: str | None = Form(None),
    audio: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """Upload audio for ASR transcription and automatic semantic parsing.

    If iFlytek ASR credentials are configured, transcribes the audio and runs
    the parser. Otherwise returns an empty ``asr_text`` so the client can
    prompt the user to switch to text input.
    """
    await _require_voice_access(request, merchant, db)
    audio_dir = Path(settings.audio_dir)
    audio_dir.mkdir(parents=True, exist_ok=True)

    audio_bytes = await audio.read()
    # 修复 C-9：校验大小 / 扩展名 / content-type，参照 vision.py 的防护模式。
    if len(audio_bytes) > _MAX_AUDIO_SIZE:
        raise HTTPException(413, "音频文件不能超过25MB")
    ext = Path(audio.filename or "").suffix.lower() or ".wav"
    if ext not in _AUDIO_EXT_WHITELIST:
        raise HTTPException(400, f"不支持的音频格式: {ext}")
    if audio.content_type and not audio.content_type.startswith("audio/"):
        raise HTTPException(400, "仅支持音频文件")
    # QA-30：魔数校验在落盘之前——文件头与扩展名声明格式不符即 400，
    # 伪造的「.wav」（实为 exe/其他字节）不再被接受保存。
    magic_check = _AUDIO_MAGIC_CHECKS.get(ext)
    if magic_check is None or not magic_check(audio_bytes):
        raise HTTPException(400, "音频文件格式不正确")
    # QA2-11（B-204）：合法 ID3 头的 mp3 容器此前只验前缀即放行整个文件，
    # ID3 标签后夹带 MZ/PE 可执行字节可借容器头绕过魔数防线。容器头校验
    # 通过后剥离 ID3v2 标签（按头部长度字段），再扫标签后的前 4KB。
    if ext == ".mp3" and _mp3_carries_executable(audio_bytes):
        raise HTTPException(400, "音频文件格式不正确")
    saved_name = f"{uuid.uuid4()}{ext}"
    saved_path = audio_dir / saved_name
    saved_path.write_bytes(audio_bytes)
    audio_url = f"/uploads/audio/{saved_name}"

    asr_text = ""
    events: list[dict] = []

    # BE-022：落盘后任意校验失败（如 >500 字）或异常均清理临时音频，防孤儿文件泄漏。
    try:
        # Only attempt transcription when full credentials are present.
        if settings.asr_app_id and settings.asr_api_key and settings.asr_api_secret:
            try:
                asr_text = await asr_iflytek.transcribe_audio(str(saved_path), dialect=dialect)
            except Exception as e:
                logger.error("ASR transcription failed: %s", e, exc_info=True)
                asr_text = ""

            if asr_text:
                # QA2-01：转写原文同款净化后再解析/落库/回显（与 parse-text 入口一致）。
                asr_text = _sanitize_display_name(asr_text)
            # QA-29 同口径：转写文本同样受 500 字上限约束（此前只有 parse-text 拦，
            # 25MB 长音频的转写文本可无限入 Text 列）。净化只删字符不增长。
            if len(asr_text) > 500:
                raise HTTPException(status_code=422, detail="语音内容不能超过500字，请精简后重试")
            if asr_text:
                # 语音问经营：转写成功后先判意图，question 转调军师问数（不落
                # 记账流）；ledger 走原解析链路，行为与旧版完全一致。
                intent = await _resolve_voice_intent(asr_text, merchant.id)
                if intent == "question":
                    return await _handle_voice_question(
                        db, merchant, asr_text, client_id, audio_url=audio_url
                    )
                events = await _parse_events_with_context(db, merchant.id, asr_text)
        else:
            logger.warning("ASR credentials not configured; upload saved without transcription")

        # 多意图契约：每笔事件各建一条 VoiceLog（events[i] 内嵌各自
        # voice_log_id）；识别失败/单意图仍恰好一条，行为与旧版一致。
        logs = await _persist_voice_logs(
            db,
            merchant_id=merchant.id,
            asr_text=asr_text,
            events=events,
            client_id=client_id,
            audio_url=audio_url,
        )
    except BaseException:
        saved_path.unlink(missing_ok=True)
        raise

    voice_log = logs[0]
    parsed = events[0] if events else None

    message = (
        "ASR transcription and parsing completed" if asr_text else "语音识别未成功，请使用文字输入"
    )
    return {
        "code": 0,
        "message": message,
        "data": {
            "voice_log_id": str(voice_log.id),
            "asr_text": asr_text,
            "intent_hint": "ledger",
            "parsed": parsed,
            "event": parsed,
            "events": events,
            "warning": _parse_response_warning(events, asr_text),
        },
    }


@router.post("/parse-text", response_model=VoiceParseTextResponse)
async def parse_text(
    body: VoiceParseTextRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Submit text for semantic parsing. Creates voice log with parsed event.

    身份来自 token（get_current_merchant），不再信任客户端 merchant_id。
    """
    await _require_voice_access(request, merchant, db)
    asr_text = body.text
    # QA2-01：ASR 原文与 SKU 名同款净化（QA-08 只净化了语音→费用的 description
    # 派生路径，voice_logs.asr_text 本体此前仍原样落库+回显，`<svg onload=…>`、
    # `' or '1'='1` 等注入串直通存储）。解析、落库、响应回显统一使用净化后文本；
    # 库内既有 payload 行是回归证据，不做数据清洗。
    asr_text = _sanitize_display_name(asr_text)
    # 空内容（空串/纯空格/剥净后为空）直接 422，不再产出垃圾语音记录。
    if not asr_text.strip():
        raise BizHTTPException(
            status_code=422,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="请说出或输入要记的内容",
        )
    # QA-29：语音文本长度上限（此前 3000 字照单全收入库，对照 SKU 名 50 字上限）。
    # 净化只删字符不增长，对净化后文本校验即可保证落库长度受控。
    if len(asr_text) > 500:
        raise HTTPException(status_code=422, detail="语音内容不能超过500字，请精简后重试")

    # 语音问经营：先判意图。question 转调军师问数（不落记账流）；ledger 走
    # 原解析链路，行为与旧版完全一致。
    intent = await _resolve_voice_intent(asr_text, merchant.id)
    if intent == "question":
        return await _handle_voice_question(db, merchant, asr_text, body.client_id)

    # SKU 优先：商户 SKU 名称/别名并入词表，命中带 sku_id 并以 SKU 名为 product。
    events = await _parse_events_with_context(db, merchant.id, asr_text)

    # 多意图契约：每笔事件各建一条 VoiceLog，events[i] 内嵌各自
    # voice_log_id 供前端逐卡 confirm；单意图路径行为与旧版完全一致
    # （voice_log_id 即 events[0] 的，兼容旧客户端）。
    logs = await _persist_voice_logs(
        db, merchant_id=merchant.id, asr_text=asr_text, events=events, client_id=body.client_id
    )
    # QA-27：纯「数量+单价」短语不产出事件 → parsed 为 None，仅留一条
    # pending 记录（与识别失败路径一致），confirm 自然拒绝。
    parsed = events[0] if events else None
    voice_log = logs[0]

    return {
        "code": 0,
        "data": {
            "voice_log_id": str(voice_log.id),
            "asr_text": asr_text,
            "intent_hint": "ledger",
            "parsed": parsed,
            "event": parsed,
            "events": events,
            "warning": _parse_response_warning(events, asr_text),
        },
    }


@router.get("/today-count", response_model=VoiceTodayCountResponse)
async def get_today_voice_count(
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Return the exact number of voice records created today."""
    await _require_voice_access(request, merchant, db)
    merchant_id = merchant.id
    # F3 口径修复：日界从 UTC 零点改为 CST 业务日（cst_day_bounds_utc），与
    # /reports/daily 的 voice_count 对齐——此前 CST 0-8 点两处数字打架
    # （today_count 把昨晚的记录算进"今天"）。created_at 为 UTC naive，比较不变。
    # UI 口径修复：只统计已入账（confirmed）——此前 pending/parsed 的解析残留
    # 也计数，「今日已记 7」里 4 条其实是失败残条，虚高误导。
    today_start = cst_day_bounds_utc(cst_today())[0]
    query = select(func.count(VoiceLog.id)).where(
        VoiceLog.merchant_id == merchant_id,
        VoiceLog.created_at >= today_start,
        VoiceLog.status == "confirmed",
    )
    result = await db.execute(query)
    return {"code": 0, "data": {"today_count": int(result.scalar() or 0)}}


@router.get("/logs", response_model=VoiceLogsResponse)
async def get_voice_logs(
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    page: int = 1,
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
):
    """Query voice log history for a merchant."""
    await _require_voice_access(request, merchant, db)
    merchant_id = merchant.id
    # RA-12（voice 侧补口，对齐 QA2-13 语义）：limit≤0 → 空列表。此前负
    # limit 直通 SQL，SQLite 把 LIMIT -N 视作无上限返回全量。
    # P1-1：clamp 收口到 core/pagination，另补 page<1 归 1（防 PG 负
    # OFFSET 500）与 limit 上限 100（防大 limit 拉全表）。
    limit = sanitize_limit(limit)
    page = sanitize_page(page)
    if limit <= 0:
        return {"code": 0, "data": [], "meta": paged_envelope([], page, 0, 0)}
    offset = (page - 1) * limit
    # 语音问经营：status='question' 的问数统计行不进「最近说过」列表
    # （该列表展示记账状态标签，question 行会误标「待确认」）；仅入库供
    # intent_flag 问数频次统计。
    query = (
        select(VoiceLog)
        .where(VoiceLog.merchant_id == merchant_id, VoiceLog.status != "question")
        .order_by(VoiceLog.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    result = await db.execute(query)
    logs = result.scalars().all()

    data = [
        {
            "id": str(log.id),
            "merchant_id": str(log.merchant_id),
            "audio_url": log.audio_url,
            "asr_text": log.asr_text,
            "parsed_event": log.parsed_event,
            "status": log.status,
            # UI 修复：「最近说过」列表直接可绑定的金额（此前只有嵌套 parsed_event）
            "total_amount": (
                (log.parsed_event or {}).get("total_amount") if log.parsed_event else None
            ),
            "created_at": log.created_at.isoformat() if log.created_at else None,
        }
        for log in logs
    ]
    # A3-04：补 meta.total（复用同一过滤条件计数，data 仍为数组、形状不变）。
    total = (
        await db.execute(
            select(func.count())
            .select_from(VoiceLog)
            .where(
                VoiceLog.merchant_id == merchant_id,
                VoiceLog.status != "question",
            )
        )
    ).scalar_one()
    return {
        "code": 0,
        "data": data,
        "meta": paged_envelope(data, page, limit, total),
    }


# ── P1-1（九轮审计）：confirm/correct 按事件类型的权限门禁 ──────────
#
# 缺口：/voice/confirm 与 /voice/correct 此前只要求登录（get_current_merchant），
# 任意员工（如理货员）可先 correct 改 party_name/is_repay，再 confirm 直写
# CustomerReceivable 销账客户欠款；waste/purchase/expense 同理可被无权角色入账。
#
# 矩阵选择（权限名全部取自 app/models/staff.py ROLE_PERMISSIONS，不新造权限点）：
#   credit   → credit_sale      赊账/回款改动客户欠款本，矩阵内 owner/manager/cashier 持有
#   waste    → record_waste     报损扣库存，owner/manager/stocker 持有
#   purchase → purchase_confirm 进货入批次，owner/manager/purchaser 持有
#   sale     → credit_sale      矩阵没有 record_sale 专项权限；credit_sale 的持有集
#                                恰为收银组（owner/manager/cashier），以它作 cashier 级门槛
#   expense  → credit_sale      费用直接进月报 expenses/net_profit 口径，金额敏感度
#                                与 sale 同级，取同级收银门槛而非放行
_VOICE_EVENT_PERMISSIONS: dict[str, str] = {
    "credit": "credit_sale",
    "waste": "record_waste",
    "purchase": "purchase_confirm",
    "sale": "credit_sale",
    "expense": "credit_sale",
}


async def _require_voice_event_permission(
    request: Request, merchant: Merchant, db: AsyncSession, event_type: str
) -> None:
    """按事件类型执行 ROLE_PERMISSIONS 权限检查（require_permission 的函数式等价）。

    event_type 只有在运行时读到 parsed_event 后才知道，无法用
    Depends(require_permission(...)) 静态挂载；这里复用同一套机制
    （_resolve_operator_role + ROLE_PERMISSIONS 矩阵，与路由级依赖零口径漂移）。
    owner 全权限全过（既有 voice 测试的 client 注入 owner 商户，不受影响）。
    """
    permission = _VOICE_EVENT_PERMISSIONS.get(event_type)
    if permission is None:
        return  # 未知事件类型：不在此处拦，交由 confirm 的白名单校验报 400
    role, _staff_id = await _resolve_operator_role(db, merchant, request)
    if permission not in ROLE_PERMISSIONS.get(role, set()):
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail=f"角色 {role} 无权限语音确认{event_type}记账（需要 {permission}）",
        )


@router.post("/correct", response_model=VoiceCorrectResponse)
async def correct_voice(
    body: VoiceCorrectRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Correct parsed fields — user edits misrecognized values before confirming.

    P1-1（九轮审计）：correct 是确认前的入账内容改写（可改 party_name/
    is_repay/金额/数量），权限门槛与 confirm 同级 —— 按该记录的事件类型
    走同一张 _VOICE_EVENT_PERMISSIONS 矩阵，防止无权角色先改后让人代确认。
    """
    # 锚点行锁 + 状态守卫（V2-M1）：correct 曾无锁且无状态检查，对已 confirmed
    # 的单调用会把状态打回 parsed → 二次 confirm 撞 voice:{log.id} 幂等唯一键
    # → 500。已确认的单只能走 void/edit 链路（那里才有批次/往来账回滚）。
    query = select(VoiceLog).where(VoiceLog.id == body.voice_log_id).with_for_update()
    result = await db.execute(query)
    log = result.scalar_one_or_none()

    if not log:
        raise HTTPException(status_code=404, detail="Voice log not found")
    if log.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="Voice log not found")
    if log.status not in ("pending", "parsed"):
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"只能修正未确认的记录（当前状态: {log.status}），已确认请使用撤销/修改",
        )

    # P1-1：按记录的事件类型挂与 confirm 同级的权限（parsed_event 缺失时与
    # confirm 的默认口径一致按 purchase 判）。
    await _require_voice_event_permission(
        request, merchant, db, (log.parsed_event or {}).get("event_type", "purchase")
    )

    if log.parsed_event:
        # 修复 C-1：corrections 已是强类型 VoiceCorrection，白名单字段 + 范围约束。
        # 只取非 None 字段合并进 parsed_event，杜绝任意键注入。
        updates = {
            k: _json_safe(v) for k, v in body.corrections.model_dump(exclude_none=True).items()
        }

        # RA-01：纠错自由文本与 asr_text 同规则净化后再写回 parsed_event ——
        # 此前 correct 的 product/party_name/unit 原样落库并经 /voice/logs
        # 回显（`<img src=x onerror=…>白菜` 直通小程序渲染）。净化只删字符
        # 不增长；product 净化后为空按 422 拒绝（与目录建名口径一致），
        # party_name/unit 净化后为空视为未指定（None，confirm 走默认口径）。
        for _text_field in ("party_name", "unit"):
            if _text_field in updates:
                updates[_text_field] = _sanitize_display_name(updates[_text_field]) or None
        if "product" in updates:
            updates["product"] = _sanitize_display_name(updates["product"])
            if not updates["product"]:
                raise BizHTTPException(
                    status_code=422,
                    biz_code=ErrorCode.PARAM_MISSING,
                    detail="商品名称不能为空",
                )

        # 商品修正走 SKU 优先解析：命中则以 SKU 标准名入账并带 sku_id。
        if "product" in updates:
            corrected_name = updates["product"]
            sku = await _match_merchant_sku(db, merchant.id, corrected_name)
            if sku is not None:
                updates["product"] = sku.name
                updates["product_word"] = corrected_name
                updates["sku_id"] = str(sku.id)
                updates["product_id"] = await _lookup_product(db, sku.name)
            else:
                updates["sku_id"] = None
                updates["product_id"] = await _lookup_product(db, corrected_name)

        # P0：parsed_event 是 JSON 列，原地 .update() 不会被 SQLAlchemy 变更追踪，
        # commit 不生成 UPDATE → 用户修正静默丢失。必须赋新 dict + flag_modified。
        prev_event = dict(log.parsed_event)
        merged = {
            **prev_event,
            **updates,
            "missing_fields": [],
            "confidence": 1.0,
        }
        # V6：商品被修正换绑后旧规格不再可信（可能挂在别的 SKU 上），剥离；
        # 确认卡重新解析时按新商品词重映射（confirm 无规格则按标准价口径）。
        if "product" in updates:
            merged.pop("specification", None)
        # P0-1 修复：数量/单价被修正时重算金额，防止「100斤200元改成2斤」仍按 200 元入账。
        merged = _recompute_amounts(merged, prev_event, set(updates.keys()))
        log.parsed_event = merged
        flag_modified(log, "parsed_event")

    log.status = "parsed"
    log.correction_count = (log.correction_count or 0) + 1
    await db.commit()

    return {
        "code": 0,
        "data": {
            "voice_log_id": str(log.id),
            "parsed": log.parsed_event,
        },
    }


async def _cleanup_stale_voice_logs(db: AsyncSession, merchant_id: uuid.UUID) -> None:
    """P2-7：顺带清理本商户 7 天前的 parsed 残留日志（解析失败/未确认的
    垃圾行此前永久堆积）。best-effort：失败不影响记账主流程。"""
    from datetime import timedelta as _td

    try:
        cutoff = utc_now() - _td(days=7)
        stale = (
            (
                await db.execute(
                    select(VoiceLog).where(
                        VoiceLog.merchant_id == merchant_id,
                        VoiceLog.status.in_(("pending", "parsed")),
                        VoiceLog.created_at < cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        for stale_log in stale:
            await db.delete(stale_log)
        if stale:
            await db.commit()
    except Exception:  # noqa: BLE001 — 清理失败静默跳过
        logger.warning("清理过期 parsed 语音日志失败", exc_info=True)


def _voice_confirmed_response(log: VoiceLog, parsed: dict) -> dict:
    """已确认语音单的幂等响应 —— 顺序重放与并发碰撞（X9）共用同一形态。"""
    return {
        "code": 0,
        "message": "该记录已记账，无需重复确认",
        "data": {
            "voice_log_id": str(log.id),
            "event_type": parsed.get("event_type", "purchase"),
            "product": parsed.get("product")
            or parsed.get("product_word")
            or ("经营费用" if parsed.get("event_type") == "expense" else "未知商品"),
            "product_id": parsed.get("product_id"),
            "quantity": abs(parsed.get("quantity") or 0),
            "unit": parsed.get("unit") or ("元" if parsed.get("event_type") == "expense" else "斤"),
            "total_amount": parsed.get("total_amount") or 0,
            # V6：幂等重放同样回显规格（parsed_event 内已带解析层映射）
            "specification": (
                parsed.get("specification")
                if isinstance(parsed.get("specification"), dict)
                else None
            ),
            "consumed_from_batches": None,
            "idempotent": True,
        },
    }


async def _voice_confirm_replay_response(db: AsyncSession, voice_log_id: uuid.UUID) -> dict | None:
    """X9（QA 2026-10-04）：落账段唯一约束兜底的幂等重放。

    并发重放同一 voice_log 时双过状态检查，InventoryRecord 幂等键
    voice:{log.id}（uq_inventory_idempotency_per_merchant）或应收键
    voice:{log.id}:* 在落账段冲突 → 此前 IntegrityError 未捕获 → 500
    （本轮 9 次）。调用方在 except IntegrityError 中 rollback 后调用本函数：
    锚点已 confirmed → 返回与顺序重放一致的幂等响应；尚未确认（真实数据
    约束错误）→ 返回 None，由调用方原样 re-raise，绝不吞异常假成功。
    """
    refreshed = await db.scalar(select(VoiceLog).where(VoiceLog.id == voice_log_id))
    if refreshed is not None and refreshed.status == "confirmed":
        return _voice_confirmed_response(refreshed, refreshed.parsed_event or {})
    return None


async def _confirm_expense_event(db: AsyncSession, log: VoiceLog, parsed: dict) -> dict:
    """expense 事件确认：归口经营费用（expenses 表），不产生任何库存/销售/成本流水。

    「摊位费花了30块」此前被当成进货 → 错账。费用与商品无关：不建
    InventoryRecord、不建/核销批次、不落往来账；月报/日报的收入与成本
    均按 InventoryRecord 聚合，天然不受影响；费用金额经 expenses 表进入
    月报 expenses/net_profit 口径（复用现有费用模型，最小侵入）。

    撤销锚点：费用行 id 写回 parsed_event.expense_id，void 据此删除费用行，
    幂等语义与库存事件一致（状态翻转 + 唯一费用行删除）。
    """
    total_amount = (
        parsed.get("total_amount") or parsed.get("total_cost") or parsed.get("total_revenue")
    )
    if total_amount is None:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="费用缺少金额，请补全金额后再确认",
        )
    amount = _parse_decimal(total_amount, "费用金额").quantize(Decimal("0.01"))
    if amount <= 0 or amount > Decimal("1000000"):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="费用金额必须在 0 到 1000000 之间",
        )

    # 费用归口：解析阶段已带 expense_category；历史行/纠错行回退按 ASR 原文识别
    category = parsed.get("expense_category") or detect_expense_category(log.asr_text or "")
    if category not in ("rent", "utility", "labor", "fee", "other"):
        category = "other"

    # QA-08：ASR 原文未经净化直写 expenses.description（库内曾有
    # `<script>alert('v')</script>摊位费花了20块`），落库前剥掉 <> " ' `
    description = _sanitize_display_name(log.asr_text or "")[:200] or None

    expense = Expense(
        merchant_id=log.merchant_id,
        category=category,
        amount=amount,
        description=description,
        expense_date=cst_today(),
    )
    db.add(expense)
    await db.flush()

    # JSON 列不能原地改：新 dict + flag_modified 才会生成 UPDATE
    parsed = {**parsed, "expense_id": str(expense.id)}
    log.parsed_event = parsed
    flag_modified(log, "parsed_event")
    log.status = "confirmed"
    # X9：rollback 会 expire 实例，兜底回查用本地值（QA-10/F-02 同款）
    voice_log_id = log.id
    try:
        await db.commit()
    except IntegrityError:
        # X9（QA 2026-10-04）：并发重放双过状态检查时的唯一约束冲突收敛为
        # 幂等重放；锚点未确认（真实数据约束错误）则原样抛出。
        await db.rollback()
        replay = await _voice_confirm_replay_response(db, voice_log_id)
        if replay is not None:
            return replay
        raise
    await _cleanup_stale_voice_logs(db, log.merchant_id)

    return {
        "code": 0,
        "message": "记账成功",
        "data": {
            "voice_log_id": str(log.id),
            "event_type": "expense",
            "product": parsed.get("product_word") or "经营费用",
            "product_id": None,
            "quantity": 0,
            "unit": "元",
            "total_amount": float(amount),
            "consumed_from_batches": None,
        },
    }


async def _confirm_credit_event(db: AsyncSession, log: VoiceLog, parsed: dict) -> dict:
    """credit 事件确认：赊账/回款直写欠款本，不碰库存/批次/费用。

    「老王赊了20块」此前兜底成 purchase，confirm 被「未找到商品」拦死，
    摊主记一笔欠款只能去 POS 走完整收银流程（选品→购物车→支付方式）。
    credit 事件把往来账从重流程里解放出来：charge/repay 落
    CustomerReceivable，幂等键与 sale+赊账同前缀（voice:{log.id}:charge/
    repay），撤销经 sync_voice_receivables 按前缀聚合冲平，不新增模型字段。
    """
    party_name = str(parsed.get("party_name") or "").strip()
    if not party_name:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="赊账/回款需要客户名字，请在纠错卡补上客户名",
        )
    total_amount = (
        parsed.get("total_amount") or parsed.get("total_cost") or parsed.get("total_revenue")
    )
    if total_amount is None:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="缺少金额，请补全金额后再确认",
        )
    amount = _parse_decimal(total_amount, "费用金额").quantize(Decimal("0.01"))
    if amount <= 0 or amount > Decimal("1000000"):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="金额必须在 0 到 1000000 之间",
        )

    is_repay = bool(parsed.get("is_repay"))
    direction = "repay" if is_repay else "charge"
    label = "回款" if is_repay else "赊账"
    if is_repay:
        # BUG-02：回款不得写穿客户欠款本。与 /operations/customers/repay 同口径——
        # 余额 <=0 或金额超过当前欠款时显式 400，防止余额被记成负数（资金口径失真）。
        # PG 事务级 advisory lock 串行化同商户同客户并发回款（TOCTOU 防线）。
        _dialect = getattr(db.bind.dialect, "name", "") if db.bind is not None else ""
        if _dialect == "postgresql":
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"customer-repay:{log.merchant_id}:{party_name}"},
            )
        current_balance = await get_customer_balance(db, log.merchant_id, party_name)
        if current_balance <= 0:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="该客户当前没有欠款",
            )
        if amount > current_balance:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail=f"回款金额不能超过当前欠款 ¥{float(current_balance):.2f}",
            )
    await record_customer_receivable(
        db,
        merchant_id=log.merchant_id,
        customer_name=party_name,
        amount=amount,
        direction=direction,
        note=f"语音{label} {party_name}",
        idempotency_key=f"voice:{log.id}:{direction}",
    )
    log.status = "confirmed"
    # X9：rollback 会 expire 实例，兜底回查用本地值（QA-10/F-02 同款）
    voice_log_id = log.id
    try:
        await db.commit()
    except IntegrityError:
        # X9（QA 2026-10-04）：并发重放双过状态检查时，应收幂等键
        # voice:{log.id}:{direction} 唯一约束在 commit 冲突 → 收敛为幂等重放；
        # 锚点未确认（真实数据约束错误）则原样抛出。
        await db.rollback()
        replay = await _voice_confirm_replay_response(db, voice_log_id)
        if replay is not None:
            return replay
        raise
    await _cleanup_stale_voice_logs(db, log.merchant_id)

    return {
        "code": 0,
        "message": "记账成功",
        "data": {
            "voice_log_id": str(log.id),
            "event_type": "credit",
            "product": f"{party_name}（{label}）",
            "product_id": None,
            "quantity": 0,
            "unit": "元",
            "total_amount": float(amount),
            "consumed_from_batches": None,
        },
    }


async def _resolve_parsed_spec(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    payload: object,
    sku_id: uuid.UUID | None,
) -> ProductSpecification | None:
    """V6 规格收银：confirm 前对 parsed_event.specification 做归属/活性复核。

    解析层映射的规格在确认时可能已被停用/改挂 SKU，或客户端伪造 spec_id
    注入跨商户规格改价 —— 这里按「本商户 + 活跃 + 挂在该行 SKU 上」三条件
    复核，任一不满足直接 400（与 POS 的规格校验口径一致），不静默降级。
    """
    if not isinstance(payload, dict):
        return None
    raw_id = payload.get("spec_id")
    if not raw_id:
        return None
    try:
        candidate = await db.get(ProductSpecification, uuid.UUID(str(raw_id)))
    except (ValueError, TypeError):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="所选规格不存在，请重新解析或修正后再确认",
        ) from None
    if candidate is None or candidate.merchant_id != merchant_id or not candidate.is_active:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="所选规格已停用或不存在，请重新解析或修正后再确认",
        )
    if sku_id is None or candidate.sku_id != sku_id:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="所选规格与商品不匹配，请修正后再确认",
        )
    return candidate


@router.post("/confirm", response_model=VoiceConfirmResponse)
async def confirm_voice(
    body: VoiceConfirmRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Confirm parsed result and persist as an inventory record.

    P1-1（九轮审计）：按事件类型分挂权限（_VOICE_EVENT_PERMISSIONS）——
    credit→credit_sale、waste→record_waste、purchase→purchase_confirm、
    sale/expense→credit_sale（收银级）。判定在 dispatch 之前完成，
    _confirm_credit_event / _confirm_expense_event 分支同样受控。
    """
    # P1-3：日结锁定统一拦截（与 POS 下单同判定）。
    # P2-3：挪到锁 VoiceLog 之前 —— 全库锁序为 Merchant → VoiceLog →
    # InventoryRecord → 批次（settlement_guard 模块头），此前先锁 log 再
    # 调守卫属于违序（Merchant 锁在 VoiceLog 之后获取，构成 ABBA 风险）；
    # 共享守卫先锁商户行，也把「日结 close 与本次记账」串行化，堵住
    # check-then-act 竞态（日结快照漏记并发流水）。
    await ensure_settlement_open(db, merchant.id, cst_today())
    # 锚点行锁：把整个多步记账（库存流水/批次/往来账/状态翻转）按 log 行
    # 串行化，弱网双击/重试的第二个请求会在锁上等待并看到已确认状态，
    # 与 pos.py pay_sale_order 的既有做法一致（SQLite 静默忽略 FOR UPDATE，
    # PG16 生效；SQLite 下由下方幂等键唯一约束兜底）。
    query = select(VoiceLog).where(VoiceLog.id == body.voice_log_id).with_for_update()
    result = await db.execute(query)
    log = result.scalar_one_or_none()

    if not log:
        raise HTTPException(status_code=404, detail="Voice log not found")
    if log.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="Voice log not found")
    if not log.parsed_event:
        raise HTTPException(status_code=400, detail="No parsed event to confirm")

    parsed = log.parsed_event
    if log.status == "confirmed":
        # X9：顺序重放与并发碰撞共用同一幂等响应形态（_voice_confirmed_response）
        return _voice_confirmed_response(log, parsed)
    event_type = parsed.get("event_type", "purchase")
    # 修复 C-1：白名单校验 event_type。非 sale/waste/purchase/expense/credit
    # 直接 400，防止注入任意类型时 else 分支（record_qty=qty 不取 abs）落负库存。
    ALLOWED_EVENT_TYPES = ("purchase", "sale", "waste", "expense", "credit")
    if event_type not in ALLOWED_EVENT_TYPES:
        raise HTTPException(400, f"不支持的事件类型: {event_type}")
    # P1-1：dispatch（expense/credit/库存入账）之前完成按事件类型的权限判定，
    # 无权角色在触碰任何账本（欠款本/费用/库存/批次）前被 403 拦截。
    await _require_voice_event_permission(request, merchant, db, event_type)
    # 经营费用分支：不碰库存/批次/往来账，归口 expenses 表（含独立金额校验）
    if event_type == "expense":
        return await _confirm_expense_event(db, log, parsed)
    # 赊账/回款分支：不碰库存/批次/费用，直写欠款本 CustomerReceivable
    if event_type == "credit":
        return await _confirm_credit_event(db, log, parsed)
    # 保留用户原词：商品未识别时错误提示不再丢失原词（“火龙果”≠“未知商品”）。
    product_word = parsed.get("product_word") or parsed.get("product")
    product_name = parsed.get("product") or product_word or "未知商品"

    # SKU 优先校验（与 parse-text 同一套）：缓存 sku_id / 原词匹配商户 SKU
    # （名称+别名，模糊包含），命中则挂 SKU 账本并以 SKU 名为 product；
    # 未命中回退全局品类表。
    sku = None
    cached_sku_id = parsed.get("sku_id")
    if cached_sku_id:
        try:
            candidate = await db.get(ProductSKU, uuid.UUID(str(cached_sku_id)))
        except (ValueError, TypeError):
            candidate = None
        # 跨商户 sku_id 注入与停用 SKU 防护：只认本商户且在售的 SKU（BE-022）。
        if (
            candidate is not None
            and candidate.merchant_id == log.merchant_id
            and candidate.is_active
        ):
            sku = candidate
    if sku is None and product_word:
        sku = await _match_merchant_sku(db, log.merchant_id, product_word)

    sku_id: uuid.UUID | None = None
    product_id: int | None = None
    if sku is not None:
        sku_id = sku.id
        product_name = sku.name
        product_id = await _ensure_category_id(db, sku)
    else:
        # P0-B: 解析本商户 SKU（按名/别名），让账本挂到 SKU 上，category 仅兼容。
        sku_id = await resolve_sku_id(db, log.merchant_id, product_name=product_name)
        raw_pid = parsed.get("product_id")
        if raw_pid is not None:
            try:
                product_id = int(raw_pid)
            except (ValueError, TypeError):
                product_id = None
        if product_id is None and product_name:
            product_id = await _lookup_product(db, product_name)
        if product_id is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"未找到商品“{product_word or '未知商品'}”，请先在商品目录添加该商品或品类"
                ),
            )

    # V6 规格收银：解析层映射的规格在确认时复核归属/活性/挂载 SKU。
    spec = await _resolve_parsed_spec(db, log.merchant_id, parsed.get("specification"), sku_id)

    qty = parsed.get("quantity") or 0
    # 单位换算：账本/批次统一以 SKU 基准单位入账，换算只在语音边界完成
    # （catalog 模型设计约定）。服务返回 None 且单位非基准 → 409 引导补
    # 换算规则，而不是把「2箱」当「2斤」直接入账。注意此守卫在 event_type
    # 分支之前，对 purchase/waste/sale 全部生效（N6 修复确认：进货 2箱 无
    # 换算规则同样被 409 拦截，不是只护 sale）；edit 链路的对齐防护见
    # edit_confirmed_record 内 N6 同族注释。
    user_unit = parsed.get("unit") or "斤"
    book_qty = abs(_parse_decimal(qty, "数量"))
    book_unit = user_unit
    converted = False
    if sku is not None and book_qty > 0:
        conv = await _convert_to_base(db, sku.id, book_qty, user_unit)
        if conv is None:
            if user_unit != sku.canonical_unit:
                available = await _sellable_qty(db, log.merchant_id, product_id)
                # F6 修复：缺的是换算规则不是库存——与 pos 同款 STATE_CONFLICT
                # 语义（40903），文案不再误导性地说「库存不足」。
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.STATE_CONFLICT,
                    detail=(
                        f"按“{user_unit}”记账需先在商品目录设置单位换算"
                        f"（当前可用{available}{sku.canonical_unit}）"
                    ),
                )
        else:
            new_qty, base_unit = _parse_decimal(conv[0], "换算数量"), str(conv[1])
            converted = new_qty != book_qty or base_unit != user_unit
            book_qty, book_unit = abs(new_qty), base_unit

    if event_type in ("sale", "waste"):
        record_qty = -book_qty
    else:
        record_qty = book_qty

    batch_label = f"{product_name}-{cst_now().strftime('%m%d%H%M')}"

    total_amount = (
        parsed.get("total_amount") or parsed.get("total_cost") or parsed.get("total_revenue")
    )
    if total_amount is not None:
        total_amount = _parse_decimal(total_amount, "总金额")
    unit_cost = parsed.get("unit_cost")
    if unit_cost is not None:
        unit_cost = _parse_decimal(unit_cost, "采购单价")
    unit_price = parsed.get("unit_price")
    if unit_price is not None:
        unit_price = _parse_decimal(unit_price, "销售单价")
    # V6 规格补价：解析层未能带出单价（摊主没说价/历史数据）时按默认价+delta
    # 兜底，规则与解析层 _apply_event_specification 一致；口述价仍优先不叠加。
    if (
        spec is not None
        and unit_price is None
        and sku is not None
        and sku.default_sale_price is not None
    ):
        unit_price = (
            Decimal(str(sku.default_sale_price)) + Decimal(str(spec.price_delta or 0))
        ).quantize(Decimal("0.01"))
        if unit_price <= 0:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail=f"{product_name}规格「{spec.name}」最终售价必须大于0",
            )
        if total_amount is None and book_qty > 0:
            total_amount = (book_qty * unit_price).quantize(Decimal("0.01"))
    # 换算后数量变了：单价/成本按基准单位重摊（80元/2箱 → 每基准单位重算）。
    if converted and total_amount is not None and book_qty > 0:
        if unit_cost is not None:
            unit_cost = (total_amount / book_qty).quantize(Decimal("0.01"))
        if unit_price is not None:
            unit_price = (total_amount / book_qty).quantize(Decimal("0.01"))
    # P0-1 兜底：parsed_event 的 total_amount 与 数量×单价 明显不一致时
    # （纠错/历史脏数据），以 数量×单价 为准重算，最多容忍 0.05 元舍入差。
    _check_price = unit_price if event_type == "sale" else unit_cost
    if (
        total_amount is not None
        and _check_price is not None
        and book_qty > 0
        and abs(total_amount - book_qty * _check_price) > Decimal("0.05")
    ):
        total_amount = (book_qty * _check_price).quantize(Decimal("0.01"))
    # P1 出口复检：金额/数量上限统一拦截（与 VoiceCorrection 的 le 同口径）。
    # LLM 兜底重算、纠错重算、历史脏数据在这里最后拦一道——否则 Numeric(12,2)
    # 超界在 PG 上 500（弱网反复失败），SQLite 上静默落脏值进报表。
    if total_amount is not None and (total_amount <= 0 or total_amount > Decimal("1000000")):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="金额必须在 0 到 1000000 之间",
        )
    if book_qty > Decimal("100000"):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.QUANTITY_INVALID,
            detail="数量不能超过 100000",
        )
    record = InventoryRecord(
        merchant_id=log.merchant_id,
        product_id=product_id,
        sku_id=sku_id,
        # V6：规格随销售流水落库（NULL=标准价口径），供报表规格占比聚合
        specification_id=spec.id if spec is not None else None,
        quantity=record_qty,
        unit=book_unit,
        unit_cost=unit_cost if event_type == "purchase" else None,
        unit_price=unit_price if event_type == "sale" else None,
        total_amount=total_amount,
        event_type=event_type,
        event_time=utc_now(),
        source="voice",
        voice_log_id=log.id,
        batch_label=batch_label if event_type == "purchase" else None,
        # 跨端幂等兜底：uq_inventory_idempotency_per_merchant 唯一约束保证
        # 同一语音单最多入账一条库存流水（状态检查 + 锚点锁是第一道防线）。
        idempotency_key=f"voice:{log.id}",
    )
    db.add(record)
    # X9：rollback 会 expire 实例，兜底回查用本地值（QA-10/F-02 同款）
    voice_log_id = log.id
    try:
        # Track batch lifecycle: create on purchase, consume FIFO on sale/waste.
        consumed_from_batches = None
        if event_type == "purchase":
            await create_batch(
                db,
                merchant_id=log.merchant_id,
                product_id=product_id,
                product_name=product_name,
                batch_label=batch_label,
                quantity=book_qty,
                purchase_time=record.event_time,
                sku_id=sku_id,
                unit_cost=unit_cost,
            )
        elif event_type in ("sale", "waste"):
            # QA2-02（B-202）：语音进货批次 sku_id=NULL，商户事后建档后 SKU 过滤
            # 恒「可售 0」。与 POS/offline-sync 一致启用无主批次回退消耗。
            consumed_from_batches = await consume_batches_fifo(
                db,
                log.merchant_id,
                product_id,
                book_qty,
                sku_id=sku_id,
                fallback_to_unowned=True,
            )
            # F3: reject instead of silently under-consuming — otherwise the
            # InventoryRecord (already db.add-ed above) would book a sale/waste
            # that FIFO could not fulfil, driving stock negative.
            if consumed_from_batches < book_qty:
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.INSUFFICIENT_STOCK,
                    detail=(
                        f"库存不足，需要{float(book_qty)}{book_unit}，"
                        f"可用{float(consumed_from_batches)}"
                    ),
                )

        # P1-D: 语音记账触发的往来账流水。
        # 解析到交易对手 & 赊账/回款关键词时，分别落客户应收或供应商付款。
        party_name = str(parsed.get("party_name") or "").strip()
        is_credit = parsed.get("is_credit", False)
        is_repay = parsed.get("is_repay", False)
        total_amount_for_debt = (
            parsed.get("total_amount") or parsed.get("total_revenue") or parsed.get("total_cost")
        )
        if total_amount_for_debt and party_name:
            debt_amount = _parse_decimal(total_amount_for_debt, "往来金额").quantize(
                Decimal("0.01")
            )
            if event_type == "sale" and is_credit:
                await _validate_voice_credit_allowed(db, log.merchant_id, party_name, debt_amount)
                await record_customer_receivable(
                    db,
                    merchant_id=log.merchant_id,
                    customer_name=party_name,
                    amount=debt_amount,
                    direction="charge",
                    note=f"语音销售赊账 {product_name} x{abs(qty)}",
                    idempotency_key=f"voice:{log.id}:charge",
                )
            elif is_repay:
                # BE-022：与 _confirm_credit_event 同口径，回款必须校验欠款余额，
                # 避免无欠款或超额回款写穿应收为负数。
                await _validate_voice_repay_allowed(db, log.merchant_id, party_name, debt_amount)
                await record_customer_receivable(
                    db,
                    merchant_id=log.merchant_id,
                    customer_name=party_name,
                    amount=debt_amount,
                    direction="repay",
                    note=f"语音回款/结算 {party_name}",
                    idempotency_key=f"voice:{log.id}:repay",
                )

        log.status = "confirmed"
        await db.commit()
    except IntegrityError:
        # X9（QA 2026-10-04）：并发重放同一 voice_log 双过状态检查时，
        # InventoryRecord 幂等键 voice:{log.id} / 应收键 voice:{log.id}:* 的
        # 唯一约束在落账段（create_batch/consume FIFO 的内部 flush 或最终
        # commit）冲突 → 此前未捕获 500（本轮 9 次）。回滚后重读锚点行：
        # 已 confirmed → 与顺序重放一致的幂等响应；尚未确认（真实数据约束
        # 错误）→ 原样抛出，绝不吞异常假成功。
        await db.rollback()
        replay = await _voice_confirm_replay_response(db, voice_log_id)
        if replay is not None:
            return replay
        raise
    await _cleanup_stale_voice_logs(db, log.merchant_id)

    return {
        "code": 0,
        "message": "记账成功",
        "data": {
            "voice_log_id": str(log.id),
            "event_type": event_type,
            "product": product_name,
            "product_id": product_id,
            "quantity": float(book_qty),
            "unit": book_unit,
            "total_amount": parsed.get("total_amount") or 0,
            # V6：规格回显（NULL→None），前端确认成功提示可带规格名
            "specification": (
                {"spec_id": str(spec.id), "name": spec.name} if spec is not None else None
            ),
            "consumed_from_batches": consumed_from_batches,
        },
    }


@router.post("/{voice_log_id}/void", response_model=VoiceVoidResponse)
async def void_voice_record(
    voice_log_id: uuid.UUID,
    body: VoiceVoidRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("void_record")),
):
    """Void a confirmed voice record — rolls back inventory and batches.

    Soft-delete: marks voided, never physically deletes. Creates audit log.
    """
    # P1-3：日结锁定统一拦截（与 POS 退款同判定，防日结后被冲正破坏口径）。
    # P2-3：挪到锁 VoiceLog 之前 —— 锁序 Merchant → VoiceLog →
    # InventoryRecord → 批次（settlement_guard 模块头），先锁 log 再守卫
    # 属于违序；共享守卫先锁商户行，把日结 close 与本次冲正串行化。
    await ensure_settlement_open(db, merchant.id, cst_today())
    # 锚点行锁：撤销与确认/修改按 log 行串行化，防止并发撤销+确认交错记账
    # （SQLite 忽略 FOR UPDATE，由状态检查幂等语义兜底）。
    # 加锁次序 VoiceLog → InventoryRecord → 批次，与 inventory.py 的语音
    # 分支共用 void_voice_confirmed_record 核心消除跨路径双撤销（V2-H1）。
    query = select(VoiceLog).where(VoiceLog.id == voice_log_id).with_for_update()
    result = await db.execute(query)
    log = result.scalar_one_or_none()
    if not log:
        raise HTTPException(status_code=404, detail="语音记录不存在")
    if log.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="语音记录不存在")

    record, batch_summary = await void_voice_confirmed_record(
        db, log, body.reason, voided_by="voice"
    )

    if record is None:
        await db.commit()
        return {
            "code": 0,
            "message": "记录已撤销（无关联库存记录）",
            "data": {"voice_log_id": str(log.id)},
        }

    await db.commit()

    return {
        "code": 0,
        "message": "记录已撤销，库存和批次已回滚",
        "data": {
            "voice_log_id": str(log.id),
            "record_id": str(record.id),
            "batch_summary": batch_summary,
        },
    }


@router.put("/{voice_log_id}/edit", response_model=VoiceEditResponse)
async def edit_confirmed_record(
    voice_log_id: uuid.UUID,
    body: VoiceEditRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("void_record")),
):
    """Edit a confirmed record: void old + create corrected record (full audit trail).

    Body: { "product"?, "quantity"?, "unit"?, "unit_cost"?, "unit_price"?, "reason"? }
    """
    # P1-3：日结锁定统一拦截（修改=作废+冲正，与 POS 退款同判定）。
    # P2-3：挪到锁 VoiceLog 之前 —— 锁序 Merchant → VoiceLog →
    # InventoryRecord → 批次（settlement_guard 模块头），先锁 log 再守卫
    # 属于违序；共享守卫先锁商户行，把日结 close 与本次修改串行化。
    await ensure_settlement_open(db, merchant.id, cst_today())
    # 锚点行锁：与 confirm/void 按 log 行串行化，防止并发修改交错冲正
    # （SQLite 忽略 FOR UPDATE，由冲正记录幂等键唯一约束兜底）。
    query = select(VoiceLog).where(VoiceLog.id == voice_log_id).with_for_update()
    result = await db.execute(query)
    log = result.scalar_one_or_none()
    if not log:
        raise HTTPException(status_code=404, detail="语音记录不存在")
    if log.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="语音记录不存在")
    if log.status != "confirmed":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="只能修改已确认的记录",
        )

    # BE-022：支持已确认的 expense / credit 语音记录编辑（二者不产生 InventoryRecord）。
    parsed_existing = log.parsed_event or {}
    parsed_event_type = parsed_existing.get("event_type")
    edit_seq = (log.correction_count or 0) + 1

    if parsed_event_type == "expense":
        raw_expense_id = parsed_existing.get("expense_id")
        expense = None
        if raw_expense_id:
            try:
                expense = await db.get(Expense, uuid.UUID(str(raw_expense_id)))
            except (ValueError, TypeError):
                expense = None
        if expense is None or expense.merchant_id != merchant.id:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.STATE_CONFLICT,
                detail="未找到关联的费用记录，无法修改",
            )
        old_amount = Decimal(str(expense.amount))
        raw_new_amt = body.total_amount if body.total_amount is not None else old_amount
        new_amount = _parse_decimal(raw_new_amt, "费用金额").quantize(Decimal("0.01"))
        if new_amount <= 0 or new_amount > Decimal("1000000"):
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="费用金额必须在 0 到 1000000 之间",
            )
        expense.amount = new_amount
        if body.product:
            cleaned_desc = _sanitize_display_name(body.product)[:200]
            if cleaned_desc:
                expense.description = cleaned_desc
        updated_parsed = {
            **parsed_existing,
            "total_amount": float(new_amount),
        }
        if body.product and _sanitize_display_name(body.product):
            updated_parsed["product_word"] = _sanitize_display_name(body.product)
        log.parsed_event = updated_parsed
        flag_modified(log, "parsed_event")
        log.correction_count = edit_seq
        db.add(
            AuditLog(
                merchant_id=log.merchant_id,
                action="edit",
                target_table="expenses",
                target_id=str(expense.id),
                before_data={"amount": float(old_amount), "description": expense.description},
                after_data={"amount": float(new_amount), "description": expense.description},
                reason=body.reason,
                operator="merchant",
            )
        )
        await db.commit()
        return {
            "code": 0,
            "message": "费用记录已修改",
            "data": {
                "voice_log_id": str(log.id),
                "old_record_id": str(expense.id),
                "new_record_id": str(expense.id),
                "product": updated_parsed.get("product_word") or "经营费用",
                "quantity": Decimal("0"),
                "unit": "元",
                "consumed_from_batches": None,
            },
        }

    if parsed_event_type == "credit":
        party_name = str(parsed_existing.get("party_name") or "").strip()
        if not party_name:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.STATE_CONFLICT,
                detail="赊账/回款记录缺少客户信息，无法修改",
            )
        old_raw = (
            parsed_existing.get("total_amount")
            or parsed_existing.get("total_revenue")
            or parsed_existing.get("total_cost")
            or 0
        )
        old_amount = _parse_decimal(old_raw, "原金额").quantize(Decimal("0.01"))
        raw_new_amt = body.total_amount if body.total_amount is not None else old_amount
        new_amount = _parse_decimal(raw_new_amt, "金额").quantize(Decimal("0.01"))
        if new_amount <= 0 or new_amount > Decimal("1000000"):
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="金额必须在 0 到 1000000 之间",
            )
        is_repay = bool(parsed_existing.get("is_repay"))
        delta_amt = new_amount - old_amount
        if is_repay and delta_amt > 0:
            await _validate_voice_repay_allowed(db, log.merchant_id, party_name, delta_amt)
        elif not is_repay and delta_amt > 0:
            await _validate_voice_credit_allowed(db, log.merchant_id, party_name, delta_amt)
        target_net = -new_amount if is_repay else new_amount
        await sync_voice_receivables(
            db,
            log,
            adjustment_key=f"voice:{log.id}:edit{edit_seq}",
            target_party=party_name,
            target_net=target_net,
        )
        updated_parsed = {**parsed_existing, "total_amount": float(new_amount)}
        log.parsed_event = updated_parsed
        flag_modified(log, "parsed_event")
        log.correction_count = edit_seq
        label = "回款" if is_repay else "赊账"
        db.add(
            AuditLog(
                merchant_id=log.merchant_id,
                action="edit",
                target_table="customer_receivables",
                target_id=str(log.id),
                before_data={"party_name": party_name, "amount": float(old_amount)},
                after_data={"party_name": party_name, "amount": float(new_amount)},
                reason=body.reason,
                operator="merchant",
            )
        )
        await db.commit()
        return {
            "code": 0,
            "message": f"{label}记录已修改，应收账本已同步更新",
            "data": {
                "voice_log_id": str(log.id),
                "old_record_id": f"voice:{log.id}",
                "new_record_id": f"voice:{log.id}:edit{edit_seq}",
                "product": f"{party_name}（{label}）",
                "quantity": Decimal("0"),
                "unit": "元",
                "consumed_from_batches": None,
            },
        }

    # 流水行锁（V2-H1）：撤销/修改与 inventory.py 的 record-void 会在同一条
    # source="voice" 流水上交汇，必须在已持有 log 锁的前提下再锁流水行，
    # 维持 VoiceLog → InventoryRecord → 批次 的统一加锁次序。
    record_query = (
        select(InventoryRecord)
        .where(
            InventoryRecord.voice_log_id == log.id,
            InventoryRecord.is_voided.is_(False),
        )
        .with_for_update()
    )
    record_result = await db.execute(record_query)
    old_record = record_result.scalar_one_or_none()
    if not old_record:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="未找到关联的库存记录",
        )
    if old_record.source == "pos":
        # 订单体系另有完整退款链路（pos.py refund），语音修改不得绕过其核销逻辑。
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="POS订单流水不支持语音修改，请通过订单退款链路处理",
        )

    parsed = log.parsed_event or {}
    event_type = old_record.event_type
    # RA-01 同族：edit 的自由文本（product/unit）同样净化后才写回
    # parsed_event / 冲正记录，净化后为空则回退解析值，不让 payload 落库。
    _edit_product_input = _sanitize_display_name(body.product) if body.product else None
    _edit_unit_input = _sanitize_display_name(body.unit) if body.unit else None
    new_product_name = _edit_product_input or parsed.get("product", "未知商品")
    new_qty = _parse_decimal(
        body.quantity if body.quantity is not None else abs(old_record.quantity),
        "数量",
    )
    new_unit = _edit_unit_input or old_record.unit
    new_unit_cost = body.unit_cost if body.unit_cost is not None else old_record.unit_cost
    new_unit_price = body.unit_price if body.unit_price is not None else old_record.unit_price
    new_total = body.total_amount if body.total_amount is not None else old_record.total_amount
    # P0-1 同族修复：只改数量/单价而未显式给金额时，重算金额，防止
    # 「2斤4元改成1斤」冲正记录仍按 4 元入账。
    if body.total_amount is None:
        _edit_price = None
        if event_type == "sale" and new_unit_price is not None:
            _edit_price = _parse_decimal(new_unit_price, "销售单价")
        elif event_type == "purchase" and new_unit_cost is not None:
            _edit_price = _parse_decimal(new_unit_cost, "采购单价")
        if _edit_price is not None and new_qty > 0:
            new_total = (new_qty * _edit_price).quantize(Decimal("0.01"))
        elif body.quantity is not None and new_qty > 0 and old_record.total_amount:
            _prev_qty = abs(_parse_decimal(old_record.quantity, "原数量"))
            if _prev_qty > 0:
                _implied = _parse_decimal(old_record.total_amount, "原总金额") / _prev_qty
                new_total = (new_qty * _implied).quantize(Decimal("0.01"))

    old_before = {
        "quantity": float(old_record.quantity),
        "event_type": old_record.event_type,
        "product_id": old_record.product_id,
    }
    batch_summary = await rollback_batch_on_void(
        db, log.merchant_id, old_record.product_id, old_record
    )
    old_record.is_voided = True
    old_record.voided_at = utc_now()
    old_record.void_reason = body.reason or "修改后冲正"
    old_record.voided_by = "edit"

    # SKU 优先（与 confirm 同一套）：命中则以 SKU 名入账并补建品类兜底。
    edit_sku = await _match_merchant_sku(db, merchant.id, new_product_name)
    new_sku_id: uuid.UUID | None = None
    new_product_id: int
    if edit_sku is not None:
        new_sku_id = edit_sku.id
        new_product_name = edit_sku.name
        new_product_id = await _ensure_category_id(db, edit_sku)
    else:
        looked_up_pid = await _lookup_product(db, new_product_name)
        if looked_up_pid is None:
            raise HTTPException(
                status_code=400,
                detail=f"未找到商品“{new_product_name}”，请先在商品目录添加该商品或品类",
            )
        new_product_id = looked_up_pid
        # P0-B: 解析本商户 SKU（按名/别名），让冲正后的账本也挂到 SKU 上。
        new_sku_id = await resolve_sku_id(db, merchant.id, product_name=new_product_name)

    # N6 同族修复（QA 2026-10-03）：编辑链路与 confirm 同口径——账本/批次统一
    # 以 SKU 基准单位入账。跨单位编辑（如把已确认的「2斤进货」改成「2箱」）
    # 此前按原数量直接冲正/建批，缺换算规则时把 2 箱记成 2 斤（与 confirm 的
    # F6 防护同款缺口）。补齐：规则缺失 → 409 引导补换算（文案与 confirm 一致）；
    # 规则存在 → 换算后入账，单价/成本按换算后数量重摊。无 SKU（品类兜底）的
    # 记录保持现状（品类无换算概念，与 confirm 的 sku=None 路径同口径）。
    if (
        edit_sku is not None
        and event_type in ("purchase", "sale", "waste")
        and new_qty > 0
        and new_unit != edit_sku.canonical_unit
    ):
        conv = await _convert_to_base(db, edit_sku.id, abs(new_qty), new_unit)
        if conv is None:
            available = await _sellable_qty(db, log.merchant_id, new_product_id)
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.STATE_CONFLICT,
                detail=(
                    f"按“{new_unit}”记账需先在商品目录设置单位换算"
                    f"（当前可用{available}{edit_sku.canonical_unit}）"
                ),
            )
        new_qty, new_unit = _parse_decimal(conv[0], "换算数量"), str(conv[1])
        # 换算后数量变了：单价/成本按基准单位重摊（与 confirm 的 converted
        # 分支同口径，2箱60元 → 每基准单位重算）。
        if new_total is not None and new_qty > 0:
            if new_unit_cost is not None:
                new_unit_cost = (_parse_decimal(new_total, "总金额") / new_qty).quantize(
                    Decimal("0.01")
                )
            if new_unit_price is not None:
                new_unit_price = (_parse_decimal(new_total, "总金额") / new_qty).quantize(
                    Decimal("0.01")
                )

    if event_type in ("sale", "waste"):
        record_qty = -abs(new_qty)
    else:
        record_qty = abs(new_qty)

    batch_label = f"{new_product_name}-{cst_now().strftime('%m%d%H%M')}"
    unit_cost = None
    if new_unit_cost is not None:
        unit_cost = _parse_decimal(new_unit_cost, "采购单价") if event_type == "purchase" else None
    unit_price = None
    if new_unit_price is not None:
        unit_price = _parse_decimal(new_unit_price, "销售单价") if event_type == "sale" else None
    total_amount = None
    if new_total is not None:
        total_amount = _parse_decimal(new_total, "总金额")
        # P1 出口复检（与 confirm 同口径）：编辑链路的金额/数量同样受上限约束
        if total_amount <= 0 or total_amount > Decimal("1000000"):
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="金额必须在 0 到 1000000 之间",
            )
    if abs(new_qty) > Decimal("100000"):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.QUANTITY_INVALID,
            detail="数量不能超过 100000",
        )
    corrected_record = InventoryRecord(
        merchant_id=log.merchant_id,
        product_id=new_product_id,
        sku_id=new_sku_id,
        # V6：编辑不提供规格改选——SKU 未变沿用旧规格；商品换绑后旧规格
        # 不再可信，冲正记录按标准价口径剥离。
        specification_id=(old_record.specification_id if new_sku_id == old_record.sku_id else None),
        quantity=Decimal(str(record_qty)),
        unit=new_unit,
        unit_cost=unit_cost,
        unit_price=unit_price,
        total_amount=total_amount,
        event_type=event_type,
        event_time=utc_now(),
        source="voice",
        voice_log_id=log.id,
        batch_label=batch_label if event_type == "purchase" else None,
        is_correction=True,
        original_record_id=old_record.id,
        # 跨端幂等兜底：每次编辑的冲正记录用独立序号键，与原记录的
        # voice:{log.id} 键共存且互不冲突。
        idempotency_key=f"voice:{log.id}:edit{edit_seq}",
    )
    db.add(corrected_record)

    consumed = None
    if event_type == "purchase":
        await create_batch(
            db,
            merchant_id=log.merchant_id,
            product_id=new_product_id,
            product_name=new_product_name,
            batch_label=batch_label,
            quantity=Decimal(str(abs(new_qty))),
            purchase_time=corrected_record.event_time,
            sku_id=new_sku_id,
            unit_cost=unit_cost,
        )
    elif event_type in ("sale", "waste"):
        requested_qty = Decimal(str(abs(new_qty)))
        # QA2-02：冲正卖出与 confirm 同口径——启用无主批次回退消耗。
        consumed = await consume_batches_fifo(
            db,
            log.merchant_id,
            new_product_id,
            requested_qty,
            sku_id=new_sku_id,
            fallback_to_unowned=True,
        )
        # F3 对齐 confirm_voice：FIFO 消耗不足即 409（本次事务内的回滚/作废
        # 随请求异常一并回退），防止冲正记录把库存改负。
        if consumed < requested_qty:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.INSUFFICIENT_STOCK,
                detail=(f"库存不足，需要{float(requested_qty)}{new_unit}，可用{float(consumed)}"),
            )

    parsed = {
        **parsed,
        "product": new_product_name,
        "product_id": new_product_id,
        "sku_id": str(new_sku_id) if new_sku_id else None,
        "quantity": float(abs(new_qty)),
        "unit": new_unit,
    }
    if new_sku_id != old_record.sku_id or new_product_id != old_record.product_id:
        parsed.pop("specification", None)
    if new_unit_cost is not None:
        parsed["unit_cost"] = _json_safe(new_unit_cost)
    if new_unit_price is not None:
        parsed["unit_price"] = _json_safe(new_unit_price)
    if new_total is not None:
        parsed["total_amount"] = _json_safe(new_total)
    # JSON 列不能原地赋同一对象：新 dict + flag_modified 才会生成 UPDATE。
    log.parsed_event = dict(parsed)
    flag_modified(log, "parsed_event")
    log.correction_count = (log.correction_count or 0) + 1

    # 往来账对齐：把该语音单名下应收净额冲平后按修正后金额重新入账
    # （非赊账/无对手方时目标为 0，即纯冲销）。金额口径与 confirm 的
    # P1-D 分支一致：total_amount → total_revenue → total_cost。
    debt_party_name = parsed.get("party_name")
    total_for_debt = (
        parsed.get("total_amount") or parsed.get("total_revenue") or parsed.get("total_cost")
    )
    # 变量名与上方「按金额编辑」分支的 target_* 区分，避免 mypy no-redef
    debt_party: str | None = None
    debt_net: Decimal | None = None
    if debt_party_name and total_for_debt is not None:
        target_amount = _parse_decimal(total_for_debt, "往来金额").quantize(Decimal("0.01"))
        if target_amount > 0:
            if event_type == "sale" and parsed.get("is_credit", False):
                debt_party, debt_net = str(debt_party_name), target_amount
            elif parsed.get("is_repay", False):
                debt_party, debt_net = str(debt_party_name), -target_amount
    await sync_voice_receivables(
        db,
        log,
        adjustment_key=f"voice:{log.id}:edit{edit_seq}",
        target_party=debt_party,
        target_net=debt_net,
    )

    audit = AuditLog(
        merchant_id=log.merchant_id,
        action="edit",
        target_table="inventory_records",
        target_id=str(old_record.id),
        before_data=old_before,
        after_data={
            # 审计 JSON 列不能存 Decimal，金额/数量统一 float 化。
            "new_record": {
                "product_id": new_product_id,
                "quantity": float(record_qty),
                "unit_cost": float(new_unit_cost) if new_unit_cost is not None else None,
                "unit_price": float(new_unit_price) if new_unit_price is not None else None,
            },
            "batch_summary": {
                **batch_summary,
                "qty_adjusted": float(batch_summary["qty_adjusted"]),
            },
        },
        reason=body.reason,
        operator="merchant",
    )
    db.add(audit)
    await db.commit()

    return {
        "code": 0,
        "message": "记录已修改，库存和批次已更新",
        "data": {
            "voice_log_id": str(log.id),
            "old_record_id": str(old_record.id),
            "new_record_id": str(corrected_record.id),
            "product": new_product_name,
            "quantity": abs(new_qty),
            "unit": new_unit,
            "consumed_from_batches": consumed,
        },
    }
