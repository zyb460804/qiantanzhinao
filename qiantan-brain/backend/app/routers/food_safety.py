"""食品安全与批次追溯 API (sections 4.13, 4.14).

- 批次锁定/解锁/召回/销毁
- 批次追溯二维码生成
- 每日自查任务
- 不合格下架流程
"""

from __future__ import annotations

import io
import json
import re
import uuid
from datetime import timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.rate_limiter import check_trace_feedback_rate_limit
from app.core.security import get_current_merchant
from app.core.timezone import cst_date_of_utc_naive, cst_day_bounds_utc, cst_today, utc_now
from app.database import get_db
from app.models.audit import AuditLog
from app.models.batch import BatchLifecycle
from app.models.catalog import ProductSKU
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.product import ProductCategory
from app.routers.staff import _resolve_operator_role, require_permission
from app.schemas.common import AnyResponse
from app.services.batch import (
    destroy_batch,
    get_batch_trace_data,
    lock_batch,
    recall_batch,
    unlock_batch,
)


router = APIRouter(prefix="/api/v1/food-safety", tags=["food-safety"])


async def _resolve_batch_product_name(db: AsyncSession, batch: BatchLifecycle) -> str | None:
    """Resolve human-readable product name for a batch (SKU first, category fallback)."""
    if batch.sku_id is not None:
        sku = await db.get(ProductSKU, batch.sku_id)
        if sku and sku.name:
            return sku.name
    if batch.product_id is not None:
        product = await db.get(ProductCategory, batch.product_id)
        if product and product.name:
            return product.name
    return None


async def _find_batch_by_trace_code(
    db: AsyncSession, trace_code: str
) -> tuple[BatchLifecycle, dict] | None:
    """精确匹配追溯码：先用 LIKE 缩小候选集，再解析 JSON 严格比对 trace_code 字段相等。

    BE-012：避免 qr_data.contains(trace_code) 命中 JSON 结构子串（如 certificates / 2026-11-）。
    """
    result = await db.execute(
        select(BatchLifecycle).where(BatchLifecycle.qr_data.contains(trace_code, autoescape=True))
    )
    for candidate in result.scalars().all():
        if not candidate.qr_data:
            continue
        try:
            parsed = json.loads(candidate.qr_data)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and parsed.get("trace_code") == trace_code:
            return candidate, parsed
    return None


# ═══════════════════════════════════════════════════════════
# 批次管理
# ═══════════════════════════════════════════════════════════


@router.get("/batches", response_model=AnyResponse)
async def list_batches(
    status: str | None = None,
    limit: int = 50,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """List batches, optionally filtered by status."""
    filters = [BatchLifecycle.merchant_id == merchant.id]
    if status:
        filters.append(BatchLifecycle.status == status)
    rows = (
        (
            await db.execute(
                select(BatchLifecycle)
                .where(*filters)
                .order_by(BatchLifecycle.purchase_date.desc())
                .limit(min(limit, 100))
            )
        )
        .scalars()
        .all()
    )
    return {
        "code": 0,
        "data": [
            {
                "batch_id": str(b.id),
                "batch_label": b.batch_label,
                "product_id": b.product_id,
                "sku_id": str(b.sku_id) if b.sku_id else None,
                "supplier_name": b.supplier_name,
                "origin": b.origin,
                "purchase_qty": float(b.purchase_qty),
                "remaining_qty": float(b.remaining_qty),
                "unit_cost": float(b.unit_cost) if b.unit_cost else None,
                "status": b.status,
                "expiry_date": b.expiry_date.isoformat() if b.expiry_date else None,
                "inspection_result": b.inspection_result,
                "locked_reason": b.locked_reason,
                "purchase_date": b.purchase_date.isoformat() if b.purchase_date else None,
            }
            for b in rows
        ],
    }


@router.get("/batches/{batch_id}/trace", response_model=AnyResponse)
async def batch_trace(
    batch_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Generate full traceability data for QR code (section 4.13)."""
    data = await get_batch_trace_data(db, batch_id, merchant.id)
    if not data:
        raise HTTPException(status_code=404, detail="批次不存在")
    if not data.get("product_name"):
        batch = await db.get(BatchLifecycle, batch_id)
        if batch and batch.merchant_id == merchant.id:
            data["product_name"] = await _resolve_batch_product_name(db, batch)
    return {"code": 0, "data": data}


@router.post("/batches/{batch_id}/generate-qr", response_model=AnyResponse)
async def generate_batch_qr(
    batch_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # BE-014：批次追溯二维码生成属写操作，与 record_inspection 同口径挂 record_waste 权限。
    _perm=Depends(require_permission("record_waste")),
):
    """Generate and persist QR code data for a batch (section 4.13).

    The QR code encodes a trace_code UUID that links to the full trace data.
    Consumers can scan the QR to verify origin, inspection, and recall status
    without exposing cost/profit data.
    """
    batch = await db.get(BatchLifecycle, batch_id)
    if not batch or batch.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="批次不存在")

    # Generate trace data first
    trace_data = await get_batch_trace_data(db, batch_id, merchant.id)
    if not trace_data:
        raise HTTPException(status_code=500, detail="无法生成追溯数据")

    # BE-028：补齐真实 product_name 与 supplier_name，避免 qr_data 写入 None。
    product_name = trace_data.get("product_name") or await _resolve_batch_product_name(db, batch)
    supplier_name = (
        trace_data.get("supplier_name") or trace_data.get("supplier") or batch.supplier_name
    )

    # Build QR payload — public-safe subset (no cost data)
    trace_code = str(uuid.uuid4())
    qr_payload = {
        "trace_code": trace_code,
        "batch_label": batch.batch_label,
        "product_name": product_name,
        "supplier_name": supplier_name,
        "origin": trace_data.get("origin"),
        "purchase_date": trace_data.get("purchase_date"),
        "inspection_result": trace_data.get("inspection_result"),
        "certificates": trace_data.get("certificates"),
        "status": batch.status,
        "expiry_date": batch.expiry_date.isoformat() if batch.expiry_date else None,
        "generated_at": utc_now().isoformat(),
        # URL path for the trace lookup page (mini-program or web)
        "trace_url": f"/trace/{trace_code}",
    }

    # Persist QR data on the batch
    batch.qr_data = json.dumps(qr_payload, ensure_ascii=False)

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="batch_generate_qr",
            target_table="batch_lifecycles",
            target_id=str(batch.id),
            after_data={"trace_code": trace_code},
            operator="merchant",
        )
    )
    await db.commit()

    return {
        "code": 0,
        "message": f"批次 {batch.batch_label} 二维码已生成",
        "data": {
            "batch_id": str(batch.id),
            "trace_code": trace_code,
            "qr_payload": qr_payload,
        },
    }


@router.get("/trace/{trace_code}", response_model=AnyResponse)
async def lookup_trace(
    trace_code: str,
    db: AsyncSession = Depends(get_db),
):
    """Public trace lookup by QR trace_code — no auth required (consumer-facing).

    Only exposes public-safe fields: product name, supplier, origin,
    inspection result, certificates, and recall status. Never exposes cost/profit.

    安全（审计 P1-9）：trace_code 来自路径参数，进入 LIKE 查询前必须转义通配符，
    否则 `?trace_code=%25`（URL 编码的 %）即可匹配任意含 qr_data 的批次，
    无鉴权枚举全平台批次与供应商信息。现用 autoescape=True 并校验格式。
    """
    # 格式白名单：仅允许 32 位 hex 或 UUID（与 generate_trace_code 的输出格式一致）
    if not re.fullmatch(r"[A-Za-z0-9\-]{8,64}", trace_code):
        raise HTTPException(status_code=400, detail="追溯码格式无效")

    # BE-012：先按 LIKE 缩小候选集，再解析 JSON 严格校验 data.get("trace_code") == trace_code
    matched = await _find_batch_by_trace_code(db, trace_code)
    if matched is None:
        raise HTTPException(status_code=404, detail="追溯码无效或已过期")
    batch, qr_data = matched

    # Return public subset only — 诚实口径（对外虚假合规陈述修复）：
    # 检测/产地/冷链等字段只透传 qr_data 中真实记录的内容，缺失即返回 None，
    # 由前端明示「暂无快检记录」，绝不兜底伪造合格结论（原实现曾兜底
    # inspection_result='pass'/抑制率 1.2%/检测员/仪器，属虚假合规展示）。
    has_inspection = bool(qr_data.get("inspection_result"))
    return {
        "code": 0,
        "data": {
            "trace_code": trace_code,
            "batch_label": batch.batch_label,
            "product_name": qr_data.get("product_name"),
            "supplier_name": qr_data.get("supplier_name"),
            "origin": qr_data.get("origin"),
            "purchase_date": qr_data.get("purchase_date"),
            "expiry_date": batch.expiry_date.isoformat() if batch.expiry_date else None,
            "inspection_result": qr_data.get("inspection_result"),
            "has_inspection_record": has_inspection,
            "inhibition_rate": qr_data.get("inhibition_rate"),
            "test_standard": qr_data.get("test_standard"),
            "test_device": qr_data.get("test_device"),
            "inspector": qr_data.get("inspector"),
            "market_name": qr_data.get("market_name"),
            "cold_chain_temp": qr_data.get("cold_chain_temp"),
            "certificates": qr_data.get("certificates"),
            "status": batch.status,
            "is_recalled": batch.status in ("recalled", "destroyed"),
            "generated_at": qr_data.get("generated_at"),
        },
    }


@router.get("/trace/{trace_code}/qr-image")
async def trace_qr_image(
    trace_code: str,
    db: AsyncSession = Depends(get_db),
):
    """返回追溯码的二维码 PNG 图片 — 无需认证，用于打印标签。

    图片大小 400×400px，含高纠错级别，适合打印后张贴。

    安全（审计 P1-9 同 lookup_trace）：trace_code 进入 LIKE 查询前需格式校验
    + autoescape，防通配符注入无鉴权枚举全平台批次。
    """
    import qrcode

    # 格式白名单（与 lookup_trace 一致）：阻断 LIKE 通配符注入
    if not re.fullmatch(r"[A-Za-z0-9\-]{8,64}", trace_code):
        raise HTTPException(status_code=400, detail="追溯码格式无效")

    # BE-012：解析 JSON 精确匹配 trace_code 字段，拒绝匹配 JSON 结构子串
    matched = await _find_batch_by_trace_code(db, trace_code)
    if matched is None:
        raise HTTPException(status_code=404, detail="追溯码无效")
    batch, _qr_data = matched

    # 微信扫普通二维码打开小程序：二维码内容必须是已备案的 HTTPS URL，
    # 在 mp.weixin.qq.com「普通链接二维码」规则里指向本小程序 pages/trace/trace。
    # trace.js onLoad 已支持 options.q 解析 ?code=<trace_code>，故 URL 用查询串承载。
    # 修复（MOD-101）：域名经 settings.trace_qr_base_url 配置（环境变量
    # TRACE_QR_BASE_URL）；未配置时拒绝生成——占位域名二维码印出去即无效页，
    # 明确报错优于产出假码。
    trace_qr_base = (settings.trace_qr_base_url or "").rstrip("/")
    if not trace_qr_base:
        raise HTTPException(
            status_code=503,
            detail="追溯二维码未配置：请在环境变量 TRACE_QR_BASE_URL 设置备案 H5 域名后再打印",
        )
    if not trace_qr_base.startswith("https://"):
        raise HTTPException(status_code=503, detail="TRACE_QR_BASE_URL 必须为 https 地址")
    trace_url = f"{trace_qr_base}?code={trace_code}"

    qr = qrcode.QRCode(
        version=2,
        error_correction=qrcode.constants.ERROR_CORRECT_H,  # 高纠错，允许贴纸磨损
        box_size=10,
        border=2,
    )
    qr.add_data(trace_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#123D30", back_color="#FFFFFF")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


@router.post("/trace/{trace_code}/feedback", response_model=AnyResponse)
async def submit_consumer_trace_feedback(
    trace_code: str,
    request: Request,
    body: dict = Body(default={}),
    db: AsyncSession = Depends(get_db),
):
    """消费者扫码后的公开反馈通道 — 无需商户 token。

    消费者扫码场景下，调用 /feedback（依赖 get_merchant_id）会强制走 ensureLogin，
    把匿名消费者错绑为商户账号。这里改由后端根据 trace_code 反查批次归属商户，
    将反馈写入同一张 merchant_feedback，从而避开身份冲突。

    body: { content: str, page?: str }
    """
    # B-F01（QA 2026-10-10）：消费者反馈内容同样净化后再入库（同 merchant_feedback 表）。
    from app.core.sanitize import sanitize_display_name as _sanitize_display_name

    # BUG-29：匿名写入面按 IP 频控（10 分钟 5 次），阻断脚本刷量
    # （垃圾反馈 + 每条反馈各写一条 AuditLog 的审计膨胀）。
    await check_trace_feedback_rate_limit(request)

    content = _sanitize_display_name(body.get("content"))
    if len(content) < 2 or len(content) > 2000:
        raise HTTPException(status_code=400, detail="反馈内容长度需在 2-2000 字之间")
    # BUG-29：page 此前未净化直接落库，与 content 同款净化 + 限长；
    # 净化后为空回退默认追溯页路径。
    page = body.get("page")
    if page is not None:
        page = _sanitize_display_name(str(page)) or None
        if page and len(page) > 200:
            raise HTTPException(status_code=422, detail="页面路径不能超过 200 个字")

    # 格式白名单（与 lookup_trace 一致）：阻断 LIKE 通配符注入
    if not re.fullmatch(r"[A-Za-z0-9\-]{8,64}", trace_code):
        raise HTTPException(status_code=400, detail="追溯码格式无效")

    # BE-012：反查批次时解析 JSON 精确匹配 trace_code 字段，避免命中 JSON 结构子串
    matched = await _find_batch_by_trace_code(db, trace_code)
    if matched is None:
        raise HTTPException(status_code=404, detail="追溯码无效，无法提交反馈")
    batch, _qr_data = matched

    # 写入与商户反馈同一张表，便于商户在「我的-意见反馈」里统一查看。
    # 延迟导入避免循环依赖。
    from app.models.feedback import MerchantFeedback

    feedback = MerchantFeedback(
        id=uuid.uuid4(),
        merchant_id=batch.merchant_id,
        content="[消费者追溯反馈] " + content,
        page=page or f"pages/trace/trace?code={trace_code}",
        app_version=None,
        # BUG-44：naive UTC 时间戳（原 utc_now().date() 把 date 对象写进 DATETIME 列）
        created_at=utc_now(),
    )
    db.add(feedback)
    # 留痕：消费者反馈也记一条 AuditLog，便于商户后台追溯。
    db.add(
        AuditLog(
            merchant_id=batch.merchant_id,
            action="consumer_trace_feedback",
            target_table="merchant_feedback",
            target_id=str(feedback.id),
            after_data={"trace_code": trace_code, "content_preview": content[:80]},
            operator="consumer",
        )
    )
    await db.commit()
    return {
        "code": 0,
        "message": "反馈已提交，感谢你的反馈！",
        "data": {"feedback_id": str(feedback.id)},
    }


@router.post("/batches/{batch_id}/inspect", response_model=AnyResponse)
async def record_inspection(
    batch_id: uuid.UUID,
    body: dict,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X1：质检记录属高危写操作 — 复用 record_waste 权限（owner/manager/stocker），
    # 此前 cashier 可随意改写任意批次的快检结论。
    _perm=Depends(require_permission("record_waste")),
):
    """Record a quick-test inspection result for a batch."""
    batch = await db.get(BatchLifecycle, batch_id)
    if not batch or batch.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="批次不存在")
    result = body.get("result", "pass")
    if result not in ("pass", "fail", "pending"):
        raise HTTPException(status_code=400, detail="快检结果必须为 pass/fail/pending")
    batch.inspection_result = result

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="batch_inspect",
            target_table="batch_lifecycles",
            target_id=str(batch.id),
            after_data={"result": result},
            operator="merchant",
        )
    )
    await db.commit()
    return {"code": 0, "message": f"快检结果已记录: {result}"}


# ═══════════════════════════════════════════════════════════
# 锁定/解锁/召回/销毁 (section 4.14 不合格流程)
# ═══════════════════════════════════════════════════════════


@router.post("/batches/{batch_id}/lock", response_model=AnyResponse)
async def lock(
    batch_id: uuid.UUID,
    body: dict = Body(default={}),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X1：锁定批次会让 POS 立即停售该批次 — batch_lock 为 owner 独有权限，
    # 此前 cashier 可锁批次导致摊位无法售卖。
    _perm=Depends(require_permission("batch_lock")),
):
    """Lock a batch — POS will immediately stop selling from this batch."""
    try:
        batch = await lock_batch(
            db, batch_id, merchant.id, reason=body.get("reason", "快检不合格"), locked_by="merchant"
        )
    except ValueError as e:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=str(e),
        ) from e

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="batch_lock",
            target_table="batch_lifecycles",
            target_id=str(batch.id),
            after_data={"status": "locked", "reason": batch.locked_reason},
            operator="merchant",
        )
    )
    await db.commit()

    # Calculate remaining stock and affected orders
    remaining = float(batch.remaining_qty)
    return {
        "code": 0,
        "message": f"批次已锁定，剩余 {remaining} 禁止销售",
        "data": {"batch_id": str(batch.id), "remaining_qty": remaining, "status": "locked"},
    }


@router.post("/batches/{batch_id}/unlock", response_model=AnyResponse)
async def unlock(
    batch_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X1：解锁与锁定同权（batch_lock，owner 独有）— 解锁会让不合格批次恢复销售。
    _perm=Depends(require_permission("batch_lock")),
):
    """Unlock a batch (re-inspection passed)."""
    try:
        batch = await unlock_batch(db, batch_id, merchant.id)
    except ValueError as e:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=str(e),
        ) from e
    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="batch_unlock",
            target_table="batch_lifecycles",
            target_id=str(batch.id),
            after_data={"status": "sellable"},
            operator="merchant",
        )
    )
    await db.commit()
    return {"code": 0, "message": "批次已解锁，恢复正常销售"}


@router.post("/batches/{batch_id}/recall", response_model=AnyResponse)
async def recall(
    batch_id: uuid.UUID,
    body: dict = Body(default={}),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X1：召回触发存量订单追溯通知 — batch_destroy 为 owner 独有权限。
    _perm=Depends(require_permission("batch_destroy")),
):
    """Recall a locked batch."""
    try:
        batch = await recall_batch(
            db, batch_id, merchant.id, reason=body.get("reason", "食品安全召回")
        )
    except ValueError as e:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=str(e),
        ) from e
    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="batch_recall",
            target_table="batch_lifecycles",
            target_id=str(batch.id),
            after_data={"status": "recalled"},
            reason=body.get("reason"),
            operator="merchant",
        )
    )
    await db.commit()
    return {"code": 0, "message": "批次已召回"}


@router.post("/batches/{batch_id}/destroy", response_model=AnyResponse)
async def destroy(
    batch_id: uuid.UUID,
    body: dict = Body(default={}),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X1：销毁不可逆并写报损流水 — batch_destroy 为 owner 独有权限。
    _perm=Depends(require_permission("batch_destroy")),
):
    """Destroy a recalled batch — final disposal with waste record."""
    try:
        batch = await destroy_batch(
            db, batch_id, merchant.id, reason=body.get("reason", "不合格销毁")
        )
    except ValueError as e:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=str(e),
        ) from e
    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="batch_destroy",
            target_table="batch_lifecycles",
            target_id=str(batch.id),
            after_data={"status": "destroyed", "remaining_qty": float(batch.remaining_qty)},
            reason=body.get("reason"),
            operator="merchant",
        )
    )
    await db.commit()
    return {"code": 0, "message": f"批次已销毁，剩余 {float(batch.remaining_qty)} 已记录报损"}


# ═══════════════════════════════════════════════════════════
# 每日自查
# ═══════════════════════════════════════════════════════════


@router.get("/daily-checklist", response_model=AnyResponse)
async def daily_checklist(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Return daily food safety checklist with current status."""
    # Expired batches (BE-028: 排除已销毁/已召回/已报损批次)
    expired = (
        await db.execute(
            select(func.count(BatchLifecycle.id)).where(
                BatchLifecycle.merchant_id == merchant.id,
                BatchLifecycle.remaining_qty > 0,
                BatchLifecycle.expiry_date < utc_now(),
                BatchLifecycle.status.notin_(("destroyed", "recalled", "wasted")),
            )
        )
    ).scalar() or 0

    # Locked batches
    locked = (
        await db.execute(
            select(func.count(BatchLifecycle.id)).where(
                BatchLifecycle.merchant_id == merchant.id, BatchLifecycle.status == "locked"
            )
        )
    ).scalar() or 0

    # Batches without inspection
    uninspected = (
        await db.execute(
            select(func.count(BatchLifecycle.id)).where(
                BatchLifecycle.merchant_id == merchant.id,
                BatchLifecycle.remaining_qty > 0,
                BatchLifecycle.inspection_result.is_(None),
            )
        )
    ).scalar() or 0

    # Failed inspection batches
    failed = (
        (
            await db.execute(
                select(BatchLifecycle).where(
                    BatchLifecycle.merchant_id == merchant.id,
                    BatchLifecycle.inspection_result == "fail",
                    BatchLifecycle.status != "destroyed",
                )
            )
        )
        .scalars()
        .all()
    )

    return {
        "code": 0,
        "data": {
            "expired_batches": int(expired),
            "locked_batches": int(locked),
            "uninspected_batches": int(uninspected),
            "failed_inspections": [
                {"batch_id": str(b.id), "batch_label": b.batch_label, "status": b.status}
                for b in failed
            ],
            "checklist": [
                {"item": "检查过期批次", "status": "danger" if expired > 0 else "ok"},
                {"item": "检查快检未完成批次", "status": "warn" if uninspected > 0 else "ok"},
                {"item": "检查锁定批次", "status": "danger" if locked > 0 else "ok"},
                {"item": "检查不合格批次是否已处理", "status": "danger" if failed else "ok"},
                {"item": "冷柜温度检查", "status": "pending"},
                {"item": "环境清洁", "status": "pending"},
            ],
        },
    }


@router.get("/batches/{batch_id}/affected-orders", response_model=AnyResponse)
async def affected_orders(
    batch_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Find all sale orders that consumed from this batch (for recall notification)."""
    batch = await db.get(BatchLifecycle, batch_id)
    if not batch or batch.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="批次不存在")

    # Find inventory records linked to this batch
    inv_records = (
        (
            await db.execute(
                select(InventoryRecord).where(
                    InventoryRecord.merchant_id == merchant.id,
                    InventoryRecord.batch_label == batch.batch_label,
                    InventoryRecord.event_type.in_(("sale", "refund")),
                )
            )
        )
        .scalars()
        .all()
    )

    return {
        "code": 0,
        "data": {
            "batch_id": str(batch.id),
            "batch_label": batch.batch_label,
            "remaining_qty": float(batch.remaining_qty),
            "affected_records": [
                {
                    "record_id": str(r.id),
                    "qty": float(r.quantity),
                    "notes": r.notes,
                    "time": r.event_time.isoformat() if r.event_time else None,
                }
                for r in inv_records
            ],
        },
    }


# ═══════════════════════════════════════════════════════════
# 市场办公室监管大屏 API
# ═══════════════════════════════════════════════════════════

# 监管大屏只出真实聚合。此前这里有一组「挑战杯演示口径」的回退数据
# （_DEMO_TREND_RATES / _DEMO_CATEGORY / _DEMO_ORIGIN：98.8% 合格率、
# 420 批抽检、「寿光蔬菜合作社基地」产地占比等），在没有真实批次的日期和维度
# 被当作全市场快检态势展示给市场管理方；summary 里另有两项恒定写死的指标。
# 这些都属于面向监管方的虚假合规统计，已全部移除：无数据如实留空（None / []）。
_ORIGIN_COLORS = ["#1b7a44", "#d99a26", "#2f6bc4", "#7050b8", "#64748b"]


async def build_market_overview_data(db: AsyncSession, days: int) -> dict:
    """聚合全市场批次快检态势（供本路由与 admin 转发端点共用）。

    修复（BUG-01）：原实现在 /api/v1 匿名可访问且 days 无界（range(1e9) 可打挂
    worker），聚合为无租户过滤的全库口径。现在：
      - 路由层要求市场/租户/平台管理员角色（本函数不做鉴权，由调用方负责）；
      - days 由 Query(ge=1, le=90) 约束，range(days) 有界；
      - 走势/分类/产地/告警一律为真实批次聚合；无数据的日期与维度如实留空
        （pass_rate=None、列表为空），不回退任何演示序列。
    """
    # R9 / BE-028：走势窗口统一按 CST 业务日换算为 naive UTC（purchase_date 为 naive UTC）
    today = cst_today()
    window_start, _ = cst_day_bounds_utc(today - timedelta(days=days - 1))

    # 真实聚合：窗口内按 CST 业务日统计批次总数与不合格数（避免 UTC 日界偏移与方言差异）
    batch_rows = (
        await db.execute(
            select(
                BatchLifecycle.purchase_date,
                BatchLifecycle.inspection_result,
            ).where(BatchLifecycle.purchase_date >= window_start)
        )
    ).all()
    real_by_day: dict[str, tuple[int, int]] = {}
    for pdate, insp_res in batch_rows:
        if pdate is None:
            continue
        day_key = cst_date_of_utc_naive(pdate).isoformat()
        prev_total, prev_fail = real_by_day.get(day_key, (0, 0))
        real_by_day[day_key] = (
            prev_total + 1,
            prev_fail + (1 if insp_res == "fail" else 0),
        )

    trend = []
    real_total = real_fail = 0
    for i in range(days):
        day_date = today - timedelta(days=(days - 1 - i))
        real_cnt, real_fail_cnt = real_by_day.get(day_date.isoformat(), (0, 0))
        real_total += real_cnt
        real_fail += real_fail_cnt
        trend.append(
            {
                "date": day_date.strftime("%m-%d"),
                "full_date": day_date.isoformat(),
                "inspected_count": real_cnt,
                "pass_count": real_cnt - real_fail_cnt,
                "fail_count": real_fail_cnt,
                # 该日无抽检记录时合格率留空，不用演示序列填
                "pass_rate": round((real_cnt - real_fail_cnt) / real_cnt * 100, 1)
                if real_cnt
                else None,
                "avg_inhibition": None,  # 批次未录入抑制率，不伪造数值
            }
        )

    base_pass_rate = round((real_total - real_fail) / real_total * 100, 1) if real_total else None

    # 分类拆解：批次 → SKU 品类分组真实聚合
    cat_rows = (
        await db.execute(
            select(
                func.coalesce(ProductSKU.category_group, "其他").label("cg"),
                func.count(BatchLifecycle.id),
                func.sum(case((BatchLifecycle.inspection_result == "fail", 1), else_=0)),
            )
            .join(ProductSKU, ProductSKU.id == BatchLifecycle.sku_id, isouter=True)
            .where(BatchLifecycle.purchase_date >= window_start)
            .group_by(func.coalesce(ProductSKU.category_group, "其他"))
        )
    ).all()
    category_breakdown = [
        {
            "category": cg,
            "inspected": cnt,
            "pass_rate": round((cnt - (fl or 0)) / cnt * 100, 1),
            "avg_inhibition": None,
            "risk_level": "正常",
        }
        for cg, cnt, fl in cat_rows
    ]

    # 产地分布：按批次产地真实聚合（TOP5）
    origin_rows = (
        await db.execute(
            select(
                func.coalesce(BatchLifecycle.origin, "未知产地").label("o"),
                func.count(BatchLifecycle.id),
            )
            .where(BatchLifecycle.purchase_date >= window_start)
            .group_by(func.coalesce(BatchLifecycle.origin, "未知产地"))
            .order_by(func.count(BatchLifecycle.id).desc())
            .limit(5)
        )
    ).all()
    origin_distribution = [
        {"name": name, "value": cnt, "color": _ORIGIN_COLORS[idx % len(_ORIGIN_COLORS)]}
        for idx, (name, cnt) in enumerate(origin_rows)
    ]

    # 近期处置告警：真实不合格/锁定/销毁批次（TOP3）
    alert_rows = (
        await db.execute(
            select(BatchLifecycle, Merchant.name.label("merchant_name"))
            .join(Merchant, Merchant.id == BatchLifecycle.merchant_id, isouter=True)
            .where(
                or_(
                    BatchLifecycle.inspection_result == "fail",
                    BatchLifecycle.status.in_(("locked", "recalled", "destroyed")),
                )
            )
            .order_by(BatchLifecycle.last_check.desc())
            .limit(3)
        )
    ).all()
    status_text = {
        "fail": "复检不合格已处置",
        "locked": "批次已锁定",
        "recalled": "批次已召回",
        "destroyed": "已无害化销毁",
    }
    recent_alerts = [
        {
            "id": f"ALT-{b.id.hex[:10].upper()}",
            "stall": merchant_name or "未知摊位",
            "product": b.batch_label,
            "inhibition": "-",
            "status": status_text.get(
                b.status if b.inspection_result != "fail" else "fail", "已处置"
            ),
            "action_time": b.last_check.strftime("%m-%d %H:%M") if b.last_check else "-",
            "level": "danger" if b.inspection_result == "fail" else "warn",
        }
        for b, merchant_name in alert_rows
    ]

    # 闭环处置率：窗口内快检不合格批次中，已锁定 / 召回 / 销毁的占比。
    # 没有不合格批次时留空（此前恒定返回 100.0，与真实数据无关）。
    fail_status_rows = (
        (
            await db.execute(
                select(BatchLifecycle.status).where(
                    BatchLifecycle.purchase_date >= window_start,
                    BatchLifecycle.inspection_result == "fail",
                )
            )
        )
        .scalars()
        .all()
    )
    disposed_count = sum(1 for s in fail_status_rows if s in ("locked", "recalled", "destroyed"))
    closed_loop_rate = (
        round(disposed_count / len(fail_status_rows) * 100, 1) if fail_status_rows else None
    )

    return {
        "summary": {
            "total_inspections": sum(item["inspected_count"] for item in trend),
            "overall_pass_rate": base_pass_rate,
            # 批次表未登记酶抑制率，没有真实数据来源：留空而不写死 94.8
            "excellent_inhibition_rate": None,
            "closed_loop_disposal_rate": closed_loop_rate,
            "active_stalls_covered": (
                await db.execute(
                    select(func.count(func.distinct(BatchLifecycle.merchant_id))).where(
                        BatchLifecycle.purchase_date >= window_start
                    )
                )
            ).scalar()
            or 0,
            "fair_scale_records": real_total,
        },
        "trend_14d": trend,
        "category_breakdown": category_breakdown,
        "origin_distribution": origin_distribution,
        "recent_alerts": recent_alerts,
    }


@router.get("/market-overview", response_model=AnyResponse)
async def market_food_safety_overview(
    request: Request,
    days: int = Query(14, ge=1, le=90),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """农贸市场管理办公室大屏：全市场食品安全与农残快检合格率监管态势。

    修复（BUG-01 / BE-013）：原实现完全无鉴权（匿名可拉全库跨租户聚合）且 days 无界
    （?days=1e9 触发 range 无界循环耗尽 CPU/内存）。现在：
      - 必须登录且经 DB 核验角色为市场/租户/平台管理员（大屏本就面向市场方）；
      - days 经 Query(ge=1, le=90) 校验，非法值 422。
    """
    role, _ = await _resolve_operator_role(db, merchant, request)
    if role not in ("market_admin", "tenant_admin", "platform_admin"):
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="仅市场/租户/平台管理员可查看监管大屏",
        )
    data = await build_market_overview_data(db, days)
    return {"code": 0, "data": data}
