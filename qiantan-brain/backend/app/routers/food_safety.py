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

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.security import get_current_merchant
from app.core.timezone import utc_now
from app.database import get_db
from app.models.audit import AuditLog
from app.models.batch import BatchLifecycle
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.routers.staff import require_permission
from app.schemas.common import AnyResponse
from app.services.batch import (
    destroy_batch,
    get_batch_trace_data,
    lock_batch,
    recall_batch,
    unlock_batch,
)


router = APIRouter(prefix="/api/v1/food-safety", tags=["food-safety"])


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
                .limit(min(limit, 200))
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
    return {"code": 0, "data": data}


@router.post("/batches/{batch_id}/generate-qr", response_model=AnyResponse)
async def generate_batch_qr(
    batch_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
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

    # Build QR payload — public-safe subset (no cost data)
    trace_code = str(uuid.uuid4())
    qr_payload = {
        "trace_code": trace_code,
        "batch_label": batch.batch_label,
        "product_name": trace_data.get("product_name"),
        "supplier_name": trace_data.get("supplier_name"),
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

    # Search all batches for this trace_code in qr_data JSON（autoescape 转义 LIKE 通配符）
    query = (
        select(BatchLifecycle)
        .where(BatchLifecycle.qr_data.contains(trace_code, autoescape=True))
        .limit(1)
    )
    result = await db.execute(query)
    batch = result.scalar_one_or_none()

    if not batch:
        raise HTTPException(status_code=404, detail="追溯码无效或已过期")

    # Parse QR data
    qr_data = json.loads(batch.qr_data) if batch.qr_data else {}

    # Return public subset only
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

    # 查找 batch（autoescape=True 转义 LIKE 通配符）
    query = (
        select(BatchLifecycle)
        .where(BatchLifecycle.qr_data.contains(trace_code, autoescape=True))
        .limit(1)
    )
    result = await db.execute(query)
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="追溯码无效")

    # 微信扫普通二维码打开小程序：二维码内容必须是已备案的 HTTPS URL，
    # 在 mp.weixin.qq.com「普通链接二维码」规则里指向本小程序 pages/trace/trace。
    # trace.js onLoad 已支持 options.q 解析 ?code=<trace_code>，故 URL 用查询串承载。
    # 占位域名 qiantan.example.com 仅作 default；部署时必须替换为商户备案的 H5 域名
    # 并通过环境变量 TRACE_QR_BASE_URL 覆盖（暂未抽出 settings，留作 TODO）。
    trace_qr_base = "https://qiantan.example.com/t"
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
    body: dict = Body(default={}),
    db: AsyncSession = Depends(get_db),
):
    """消费者扫码后的公开反馈通道 — 无需商户 token。

    消费者扫码场景下，调用 /feedback（依赖 get_merchant_id）会强制走 ensureLogin，
    把匿名消费者错绑为商户账号。这里改由后端根据 trace_code 反查批次归属商户，
    将反馈写入同一张 merchant_feedback，从而避开身份冲突。

    body: { content: str, page?: str }
    """
    content = (body.get("content") or "").strip()
    if len(content) < 2 or len(content) > 2000:
        raise HTTPException(status_code=400, detail="反馈内容长度需在 2-2000 字之间")

    # 格式白名单（与 lookup_trace 一致）：阻断 LIKE 通配符注入
    if not re.fullmatch(r"[A-Za-z0-9\-]{8,64}", trace_code):
        raise HTTPException(status_code=400, detail="追溯码格式无效")

    # 反查批次 → 拿到批次归属商户（autoescape=True 转义 LIKE 通配符）
    query = (
        select(BatchLifecycle)
        .where(BatchLifecycle.qr_data.contains(trace_code, autoescape=True))
        .limit(1)
    )
    result = await db.execute(query)
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="追溯码无效，无法提交反馈")

    # 写入与商户反馈同一张表，便于商户在「我的-意见反馈」里统一查看。
    # 延迟导入避免循环依赖。
    from app.models.feedback import MerchantFeedback

    feedback = MerchantFeedback(
        id=uuid.uuid4(),
        merchant_id=batch.merchant_id,
        content="[消费者追溯反馈] " + content,
        page=body.get("page") or f"pages/trace/trace?code={trace_code}",
        app_version=None,
        created_at=utc_now().date(),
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
    # Expired batches
    expired = (
        await db.execute(
            select(func.count(BatchLifecycle.id)).where(
                BatchLifecycle.merchant_id == merchant.id,
                BatchLifecycle.remaining_qty > 0,
                BatchLifecycle.expiry_date < utc_now(),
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
