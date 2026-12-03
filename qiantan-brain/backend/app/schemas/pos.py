"""POS request/response schemas — 组合支付 / 退款退货 / 挂单取单."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.common import ApiResponse, DecimalNum


PaymentMethod = Literal["cash", "wechat", "alipay", "card", "credit"]
# 订单级支付方式多接受 "combined"：组合支付时 payments 数组优先，此字段仅作
# 客户端语义标识（sale_orders 无 payment_method 列，支付方式由 payments
# 流水逐笔承载；此前第三方传 "combined" 会被 422 直接拒绝）。
OrderPaymentMethod = Literal["cash", "wechat", "alipay", "card", "credit", "combined"]


# ---------------------------------------------------------------------------
# 组合支付
# ---------------------------------------------------------------------------


class PaymentItem(BaseModel):
    """单笔支付项 — 组合支付时一笔订单可拆成多笔。"""

    method: PaymentMethod
    amount: DecimalNum = Field(gt=0, le=1000000)


class CreateSaleOrderItem(BaseModel):
    product_id: int
    sku_id: uuid.UUID | None = None
    # 规格收银（V6）：可选规格 id —— 必须属于当前商户、活跃且挂在该行 sku 上；
    # 未带 unit_price 时按 SKU 默认价 + spec.price_delta 计价，显式价仍优先。
    specification_id: uuid.UUID | None = None
    quantity: DecimalNum = Field(gt=0, le=100000)
    unit_price: DecimalNum | None = Field(default=None, gt=0)
    unit: str = Field(default="斤", min_length=1, max_length=20)


class CreateSaleOrderRequest(BaseModel):
    items: list[CreateSaleOrderItem] = Field(min_length=1, max_length=100)
    payment_method: OrderPaymentMethod = "cash"  # 保留兼容：单一支付方式
    payments: list[PaymentItem] | None = Field(
        default=None, max_length=10
    )  # 新：组合支付（优先于 payment_method）
    discount_amount: DecimalNum = Field(default=Decimal("0"), ge=0)
    customer_name: str | None = Field(default=None, max_length=100)
    client_id: str | None = Field(default=None, min_length=8, max_length=64)
    note: str | None = Field(default=None, max_length=500)
    # 熟客集点：选熟客后用点抵扣（集满解锁一次性立减，后端事务内扣点+金额重算）
    deduct_points: bool = False

    @model_validator(mode="after")
    def validate_payments(self):
        # 组合支付模式下，每笔 credit 都需要客户名
        payments = self.payments or []
        has_credit = any(p.method == "credit" for p in payments)
        if has_credit or self.payment_method == "credit":
            if not (self.customer_name or "").strip():
                raise ValueError("赊账订单必须填写客户名称")
            # 赊账单没有真实收款，集点立减只对现收订单开放
            if self.deduct_points:
                raise ValueError("赊账订单不支持用点抵扣")
        # "combined" 只是语义标识：必须携带 payments 明细，否则无从落支付流水
        if self.payment_method == "combined" and not payments:
            raise ValueError("组合支付必须提供 payments 明细")
        return self


class PaySaleOrderRequest(BaseModel):
    # BUG-002：组合支付只传 payments，amount 由 payments 求和得出，不必填；
    # 单笔支付则必须提供 amount。校验在 model_validator 收口，避免 422 拦在
    # Pydantic 层让组合支付链路完全不可用。
    amount: DecimalNum | None = Field(default=None, gt=0)
    method: Literal["cash", "wechat", "alipay", "card"] = "cash"
    payments: list[PaymentItem] | None = Field(
        default=None, max_length=10
    )  # 组合支付（优先于 method）
    transaction_id: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _amount_required_for_single_payment(self) -> PaySaleOrderRequest:
        if not self.payments and self.amount is None:
            raise ValueError("单笔支付必须提供 amount")
        return self


# ---------------------------------------------------------------------------
# 退款 / 退货
# ---------------------------------------------------------------------------


class RefundItemRequest(BaseModel):
    """单品退款行。不传 items 则整单退款。"""

    item_id: uuid.UUID
    quantity: DecimalNum = Field(gt=0)  # 退款数量，不能超过原购买量
    return_to_stock: bool = True  # 是否退回可售库存


class RefundOrderRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    items: list[RefundItemRequest] | None = Field(default=None, max_length=100)  # None = 整单退款
    return_to_stock: bool = True  # 整单退款时是否全部退回库存


class RefundResultItem(BaseModel):
    item_id: str
    product_name: str
    original_qty: DecimalNum
    refund_qty: DecimalNum
    refund_amount: DecimalNum
    returned_to_stock: bool


class RefundResult(BaseModel):
    order_id: str
    order_no: str
    refunded_amount: DecimalNum
    remaining_amount: DecimalNum
    new_status: str
    items: list[RefundResultItem]


# ---------------------------------------------------------------------------
# 挂单 / 取单
# ---------------------------------------------------------------------------


class HoldOrderRequest(BaseModel):
    items: list[CreateSaleOrderItem] = Field(min_length=1, max_length=100)
    discount_amount: DecimalNum = Field(default=Decimal("0"), ge=0)
    customer_name: str | None = Field(default=None, max_length=100)
    client_id: str | None = Field(default=None, min_length=8, max_length=64)
    note: str | None = Field(default=None, max_length=500)


class ResumeHeldOrderRequest(BaseModel):
    payment_method: OrderPaymentMethod = "cash"
    payments: list[PaymentItem] | None = Field(default=None, max_length=10)
    customer_name: str | None = Field(default=None, max_length=100)
    discount_amount: DecimalNum | None = Field(default=None, ge=0)
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_resume_payments(self):
        payments = self.payments or []
        if any(p.method == "credit" for p in payments) or self.payment_method == "credit":
            if not (self.customer_name or "").strip():
                raise ValueError("赊账订单必须填写客户名称")
        if self.payment_method == "combined" and not payments:
            raise ValueError("组合支付必须提供 payments 明细")
        return self


class HeldOrderSummary(BaseModel):
    order_id: str
    order_no: str
    item_count: int
    total_amount: DecimalNum
    customer_name: str | None = None
    held_at: str | None = None


# ---------------------------------------------------------------------------
# 响应
# ---------------------------------------------------------------------------


class SaleOrderItemData(BaseModel):
    product_id: int
    product_name: str
    quantity: DecimalNum
    unit_price: DecimalNum
    line_total: DecimalNum


class SaleOrderData(BaseModel):
    order_id: str
    order_no: str
    status: str
    total_amount: DecimalNum
    paid_amount: DecimalNum
    refunded_amount: DecimalNum | None = None
    item_count: int
    items: list[dict] | None = None
    created_at: str | None = None


class PaymentData(BaseModel):
    payment_id: str
    order_id: str
    amount: DecimalNum
    method: str
    paid_at: str | None = None


class DailySettlementData(BaseModel):
    settle_date: str
    status: str
    total_orders: int
    total_revenue: DecimalNum
    total_cost: DecimalNum
    gross_profit: DecimalNum
    payments: list[dict] | None = None
    reconciliation: dict | None = None


class OrderListItem(BaseModel):
    id: str
    order_no: str
    status: str
    total_amount: DecimalNum
    created_at: str | None = None


CreateOrderResponse = ApiResponse[SaleOrderData]
ListOrdersResponse = ApiResponse[list[OrderListItem]]
PayOrderResponse = ApiResponse[PaymentData]
RefundOrderResponse = ApiResponse[RefundResult]
HoldOrderResponse = ApiResponse[SaleOrderData]
ListHeldOrdersResponse = ApiResponse[list[HeldOrderSummary]]
CloseSettlementResponse = ApiResponse[DailySettlementData]
GetSettlementResponse = ApiResponse[DailySettlementData]
