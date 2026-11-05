"""赊账/回款语音直记（credit 事件）全链路测试。

产品缺口（2026-10 产品审计 Top1）：赊账是摊主高频动作，此前语音层没有
credit 事件，记一笔欠款只能走 POS 收银重流程（选品→购物车→支付方式）。

本批新增 credit 事件，覆盖：
  1. 规则解析：「老王赊了20块」「给老王还了50块」→ credit，不再兜底成
     purchase 留误记进货卡；混合句「卖了白菜10块，老王还了5块」拆两笔
  2. 回归：带商品/数量的赊账话术（「老王赊账买了20斤白菜」）也判 credit
     （2026-10-03 QA 修方向后契约；商品/数量仅描述保留，confirm 不碰库存）
  3. confirm 直写 CustomerReceivable（charge/repay），不碰库存/费用
  4. 撤销 → 往来账净额冲平（sync_voice_receivables 前缀聚合）
  5. 缺客户名 → 400 引导，correct 补客户名后可确认
  6. 双重 confirm 幂等
  7. LLM 兜底收敛：credit 事件、party_name 净化（P1-1）、重算金额上限
     （P1-2）回归
"""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.models.accounts import CustomerReceivable
from app.models.inventory import InventoryRecord
from app.services.accounts_service import get_customer_balance
from app.services.llm_parser import _coerce_event
from app.services.voice_parser import parse_voice_events, parse_voice_text


pytestmark = pytest.mark.asyncio

PRODUCT_NAMES = [
    "白菜",
    "土豆",
    "苹果",
    "猪肉",
    "西瓜",
    "豆腐",
]

MERCHANT_ID = uuid.UUID(TEST_MERCHANT_ID)


async def _customer_balance(db_session, name: str) -> Decimal:
    async with db_session() as session:
        return await get_customer_balance(session, MERCHANT_ID, name)


async def _receivable_rows(db_session, voice_log_id: str) -> list[CustomerReceivable]:
    async with db_session() as session:
        rows = (
            (
                await session.execute(
                    select(CustomerReceivable).where(
                        CustomerReceivable.merchant_id == MERCHANT_ID,
                        CustomerReceivable.idempotency_key.startswith(
                            f"voice:{voice_log_id}:", autoescape=True
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


async def _parse_and_confirm(client, text: str) -> dict:
    resp = await client.post(
        "/api/v1/voice/parse-text",
        json={"merchant_id": TEST_MERCHANT_ID, "text": text},
    )
    assert resp.status_code == 200, resp.text
    parsed = resp.json()["data"]["parsed"]
    assert parsed is not None, text
    resp = await client.post(
        "/api/v1/voice/confirm",
        json={"voice_log_id": parsed["voice_log_id"]},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


# ---------------------------------------------------------------------------
# 1. 规则解析（parser 单元）
# ---------------------------------------------------------------------------


class TestCreditParsing:
    """赊账/回款话术 → credit 事件：只带 party_name + total_amount。"""

    def test_credit_note(self):
        """「老王赊了20块」→ credit，party=老王，金额 20。"""
        r = parse_voice_text("老王赊了20块", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["party_name"] == "老王"
        assert r["total_amount"] == 20.0
        assert r["is_credit"] is True
        assert r["is_repay"] is False
        assert r["quantity"] is None
        assert r["product"] is None
        assert r["unit_cost"] is None
        assert r["unit_price"] is None
        assert r["missing_fields"] == []

    def test_repay_note_subject_first(self):
        """「老王还了50块」→ credit 回款（主语在前的还账话术）。"""
        r = parse_voice_text("老王还了50块", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["party_name"] == "老王"
        assert r["total_amount"] == 50.0
        assert r["is_repay"] is True

    def test_repay_note_with_preposition(self):
        """「给老王还了50块」→ credit 回款（介词结构）。"""
        r = parse_voice_text("给老王还了50块", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["party_name"] == "老王"
        assert r["total_amount"] == 50.0
        assert r["is_repay"] is True

    def test_credit_note_without_party_marks_missing(self):
        """「赊账20块」无客户名 → credit + missing party（纠错卡补名字）。"""
        r = parse_voice_text("赊账20块", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["total_amount"] == 20.0
        assert "party" in r["missing_fields"]

    def test_mixed_sale_and_repay_split(self):
        """「卖了白菜10块，老王还了5块」拆两笔：销售 10 + 回款 5。"""
        events = parse_voice_events("卖了白菜10块，老王还了5块", PRODUCT_NAMES)
        assert len(events) == 2
        assert events[0]["event_type"] == "sale"
        assert events[0]["total_amount"] == 10.0
        assert events[1]["event_type"] == "credit"
        assert events[1]["party_name"] == "老王"
        assert events[1]["total_amount"] == 5.0
        assert events[1]["is_repay"] is True

    def test_regression_credit_purchase_with_quantity(self):
        """回归（2026-10-03 QA 修方向后更新）：「老王赊账买了20斤白菜」→ credit。

        原设计：有数量/有交易动词的赊账话术仍是货物事件 + is_credit 标记。
        2026-10-03 对抗测试实测该设计反向伤账：「赵老板赊了3斤白菜，15块」
        被记成进货、应收丢失 —— 规则改为赊账关键词命中且非回款一律判 credit
        （商品/数量仅描述保留，confirm 不碰库存），本用例随之对齐新契约。
        """
        r = parse_voice_text("老王赊账买了20斤白菜", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["is_credit"] is True
        assert r["is_repay"] is False
        assert r["product"] == "白菜"
        assert r["quantity"] == 20.0
        assert r["party_name"] == "老王"

    def test_regression_credit_note_with_product_word_only(self):
        """「老王赊了20块的肉」词表无「肉」→ credit，不误记进货。"""
        r = parse_voice_text("老王赊了20块的肉", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["party_name"] == "老王"
        assert r["total_amount"] == 20.0


# ---------------------------------------------------------------------------
# 2. confirm / void API（全链路）
# ---------------------------------------------------------------------------


class TestCreditConfirmApi:
    async def test_credit_confirm_writes_receivable_only(self, client, db_session):
        """确认赊账 → 只落 CustomerReceivable，不产生库存流水。"""
        data = await _parse_and_confirm(client, "老王赊了20块")
        assert data["event_type"] == "credit"
        assert data["total_amount"] == 20.0

        assert await _customer_balance(db_session, "老王") == Decimal("20")
        rows = await _receivable_rows(db_session, data["voice_log_id"])
        assert len(rows) == 1
        assert rows[0].direction == "charge"
        assert rows[0].amount == Decimal("20")

        async with db_session() as session:
            records = (
                (
                    await session.execute(
                        select(InventoryRecord).where(
                            InventoryRecord.voice_log_id == uuid.UUID(data["voice_log_id"])
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert records == []

    async def test_credit_repay_confirm(self, client, db_session):
        """确认回款 → repay 方向，余额按欠款冲抵。

        BUG-02 修复后口径与 /operations/customers/repay 一致：无欠款回款 400
        （此前直接 repay 落账把余额记成负数——正是被修复的缺陷）。
        """
        # 无欠款回款 → 400「该客户当前没有欠款」，余额不变
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "给老王还了50块"},
        )
        log_id = resp.json()["data"]["parsed"]["voice_log_id"]
        resp = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
        assert resp.status_code == 400, resp.text
        assert "没有欠款" in resp.json()["detail"]
        assert await _customer_balance(db_session, "老王") == Decimal("0")

        # 正常流：赊 30 → 回款 50 超欠款 → 400；回款 30 → 余额归 0
        charge = await _parse_and_confirm(client, "老王赊了30块")
        assert await _customer_balance(db_session, "老王") == Decimal("30")
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "给老王还了50块"},
        )
        log_id = resp.json()["data"]["parsed"]["voice_log_id"]
        resp = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
        assert resp.status_code == 400, resp.text
        assert "不能超过当前欠款" in resp.json()["detail"]
        assert await _customer_balance(db_session, "老王") == Decimal("30")

        repay = await _parse_and_confirm(client, "给老王还了30块")
        assert repay["event_type"] == "credit"
        assert await _customer_balance(db_session, "老王") == Decimal("0")
        rows = await _receivable_rows(db_session, repay["voice_log_id"])
        assert len(rows) == 1
        assert rows[0].direction == "repay"

    async def test_credit_void_reverses_receivable(self, client, db_session):
        """撤销赊账 → 往来账净额冲平（charge + 反向 repay）。"""
        data = await _parse_and_confirm(client, "老王赊了20块")
        resp = await client.post(
            f"/api/v1/voice/{data['voice_log_id']}/void",
            json={"reason": "记错了"},
        )
        assert resp.status_code == 200, resp.text
        assert await _customer_balance(db_session, "老王") == Decimal("0")
        rows = await _receivable_rows(db_session, data["voice_log_id"])
        assert {(r.direction, r.amount) for r in rows} == {
            ("charge", Decimal("20")),
            ("repay", Decimal("20")),
        }

    async def test_credit_confirm_without_party_rejected(self, client, db_session):
        """缺客户名 → 400 引导补全，不落任何往来账。"""
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "赊账20块"},
        )
        log_id = resp.json()["data"]["parsed"]["voice_log_id"]
        resp = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
        assert resp.status_code == 400
        assert "客户名字" in resp.json()["detail"]
        assert await _customer_balance(db_session, "老王") == Decimal("0")

    async def test_credit_correct_party_then_confirm(self, client, db_session):
        """纠错卡补客户名（corrections.party_name）后确认成功。"""
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "赊账20块"},
        )
        log_id = resp.json()["data"]["parsed"]["voice_log_id"]
        resp = await client.post(
            "/api/v1/voice/correct",
            json={
                "voice_log_id": log_id,
                "corrections": {"party_name": "老王", "event_type": "credit"},
            },
        )
        assert resp.status_code == 200, resp.text
        resp = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
        assert resp.status_code == 200, resp.text
        assert await _customer_balance(db_session, "老王") == Decimal("20")

    async def test_credit_double_confirm_idempotent(self, client, db_session):
        """双重确认 → 只落一条 charge，第二次返回幂等。"""
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "老王赊了20块"},
        )
        log_id = resp.json()["data"]["parsed"]["voice_log_id"]
        first = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
        second = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
        assert first.status_code == 200
        assert second.status_code == 200
        assert second.json()["data"]["idempotent"] is True
        assert await _customer_balance(db_session, "老王") == Decimal("20")
        rows = await _receivable_rows(db_session, log_id)
        assert len(rows) == 1

    async def test_correction_quantity_over_limit_422(self, client):
        """VoiceCorrection 数量上限（P1-2）：le=100000，超限 422。"""
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "进了白菜50斤，三毛钱一斤"},
        )
        log_id = resp.json()["data"]["parsed"]["voice_log_id"]
        resp = await client.post(
            "/api/v1/voice/correct",
            json={
                "voice_log_id": log_id,
                "corrections": {"quantity": 200000},
            },
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 3. LLM 兜底收敛（单元，无网络）
# ---------------------------------------------------------------------------


class TestLlmCreditCoercion:
    def test_credit_event_coerced(self):
        raw = {
            "event_type": "credit",
            "product": None,
            "product_word": None,
            "quantity": None,
            "unit": None,
            "unit_cost": None,
            "unit_price": None,
            "total_amount": 20,
            "party_name": "老王",
            "is_credit": True,
            "is_repay": False,
            "time_hint": None,
        }
        ev = _coerce_event(raw, "老王赊了20块")
        assert ev is not None
        assert ev["event_type"] == "credit"
        assert ev["party_name"] == "老王"
        assert ev["total_amount"] == 20.0
        assert ev["product"] is None
        assert ev["quantity"] is None
        assert ev["missing_fields"] == []

    def test_llm_party_name_sanitized(self):
        """P1-1：模型输出的 party_name 必须过展示名净化，不带 <> 等载荷。"""
        raw = {
            "event_type": "credit",
            "total_amount": 20,
            "party_name": "<svg onload=alert(1)>老王",
            "is_credit": True,
        }
        ev = _coerce_event(raw, "老王赊了20块")
        assert ev is not None
        assert "<" not in ev["party_name"]
        assert ">" not in ev["party_name"]
        assert "老王" in ev["party_name"]

    def test_llm_time_hint_sanitized(self):
        """P1-1：time_hint 同样净化（会经 /voice/logs 回显到小程序渲染）。"""
        raw = {
            "event_type": "sale",
            "product": "白菜",
            "quantity": 2,
            "unit_price": 3,
            "time_hint": '昨天" onmouseover="x',
        }
        ev = _coerce_event(raw, "白菜昨天卖了2斤3元一斤")
        assert ev is not None
        assert '"' not in ev["time_hint"]

    def test_llm_recomputed_amount_capped(self):
        """P1-2：数量×单价重算超 100 万 → 视为未提供（missing amount）。"""
        raw = {
            "event_type": "sale",
            "product": "白菜",
            "quantity": 100000,
            "unit_price": 999999,
        }
        ev = _coerce_event(raw, "白菜卖了100000斤999999元一斤")
        assert ev is not None
        assert ev["total_amount"] is None
        assert "amount" in ev["missing_fields"]

    def test_llm_poisoned_product_rejected_by_substring_rule(self):
        """带注入载荷的商品名无法命中净化后的原文 → 反幻觉规则丢弃。"""
        raw = {
            "event_type": "sale",
            "product": "<img src=x onerror=y>白菜",
            "quantity": 2,
            "unit_price": 3,
        }
        ev = _coerce_event(raw, "白菜卖了2斤3元一斤")
        assert ev is not None
        assert ev["product"] is None
        assert "product" in ev["missing_fields"]
