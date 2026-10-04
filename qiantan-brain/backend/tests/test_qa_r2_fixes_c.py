"""QA 第二轮对抗测试修复验证（2026-10-03，Agent C：voice.py + pos.py + llm_parser.py）。

三组缺陷的本文件回归：

  1. N6（P1）：purchase 路径缺换算规则时直接按基准单位入账。实测「进了2箱白菜，
     花了60块」confirm 200、2 箱记成 2 斤。调查结论：confirm 主路径的单位换算
     守卫（F6）位于 event_type 分支之前，对 purchase/waste/sale 全部生效——当前
     工作区代码已拦（409 STATE_CONFLICT，文案含换算），缺陷现象出自 QA 测试时
     仍在运行旧代码的 8000 端口服务。本文件以 API 级回归锁定三段：缺规则 → 409、
     配置「箱→斤」规则 → 按换算入账、斤话术 → 200。同族缺口补齐：voice edit
     链路此前对跨单位编辑（斤→箱）按原数量直接冲正/建批，现与 confirm 同口径
     （缺规则 409 / 有规则换算重摊单价）。

  2. N8（P2）：日结关闭窗口可删除挂单。close 后 DELETE /pos/orders/{id} 返回
     200 把挂单改写为 cancelled，而同一窗口 resume 被 409 拦截，口径自相矛盾。
     修复：cancel_held_order 补与 hold/resume 同款 ensure_settlement_open 守卫
     （商户行锁最先获取，锁序见 settlement_guard 模块头），close 窗口 DELETE
     → 409 与 resume 文案一致；open 窗口行为不变。

     open 窗口 DELETE 的现状语义（保持不变，特此说明）：
       - DELETE held 订单 → 200，status 置 cancelled（挂单只能 resume 或取消，
         DELETE 即「取消挂单」语义，不是物理删除）；
       - DELETE 非 held 订单（paid/cancelled 等）→ 409「只能取消挂单状态的
         订单…」（QA 实测 open 窗口拿到的 409 即此：删的不是 held 单）。

  3. 遗留#5：llm_parser 兜底路径 credit 语义同步——规则引擎已改为「赊账关键词
     命中即判 credit（可带商品）」（voice_parser），LLM prompt 仍写「商品全
     null」且 _coerce_event 把 credit 的商品/数量抹空，兜底启用时会把赊销描述
     改写回无商品事件。同步后：赊账方向保留商品/数量作描述字段、单价清空；
     回款方向置空；prompt 明确赊账关键词命中不得改判 purchase/sale。
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.config import settings
from app.core.timezone import cst_today
from app.models.batch import BatchLifecycle
from app.models.inventory import InventoryRecord
from app.models.pos import SaleOrder
from app.services import llm_parser
from app.services.batch import create_batch
from app.services.llm_parser import _coerce_event


# asyncio_mode=auto（pytest.ini）自动收集 async 用例；同步纯函数用例不打标记。

MID = uuid.UUID(TEST_MERCHANT_ID)

SETTLEMENT_LOCKED_DETAIL_PREFIX = "日结已关闭("


# ---------------------------------------------------------------------------
# 公共小工具（照抄 tests/test_pos_unit_conversion.py / test_settlement_lock.py）
# ---------------------------------------------------------------------------


async def _seed_baicai_sku(client) -> str:
    """经 catalog API 建白菜 SKU（基准单位斤），返回 sku_id（与 N6 实测同口径）。"""
    resp = await client.post("/api/v1/catalog/skus", json={"name": "白菜", "canonical_unit": "斤"})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sku_id"]


async def _add_box_rule(client, sku_id: str, factor: int = 30) -> None:
    """配置「箱→斤 ×factor」SKU 专属换算（照抄 test_catalog_api 的用法）。"""
    resp = await client.post(
        "/api/v1/catalog/unit-conversions",
        json={"from_unit": "箱", "to_unit": "斤", "factor": factor, "sku_id": sku_id},
    )
    assert resp.status_code == 200, resp.text


async def _parse_and_confirm(client, text: str):
    """parse-text → confirm，返回 (parsed, confirm_response)。"""
    parsed_resp = await client.post("/api/v1/voice/parse-text", json={"text": text})
    assert parsed_resp.status_code == 200, parsed_resp.text
    parsed = parsed_resp.json()["data"]["parsed"]
    assert parsed is not None, f"话术未被解析出事件: {text}"
    confirm = await client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": parsed["voice_log_id"]}
    )
    return parsed, confirm


async def _hold_order(client, client_id: str = "r2c-hold-001") -> str:
    """建一张挂单（需先有可售库存），返回 order_id（照抄 test_pos_api 流程）。"""
    hold = await client.post(
        "/api/v1/pos/orders/hold",
        json={
            "client_id": client_id,
            "items": [{"product_id": 1, "quantity": 2, "unit": "斤", "unit_price": 3.5}],
        },
    )
    assert hold.status_code == 200, hold.text
    return hold.json()["data"]["order_id"]


async def _seed_sellable_stock(db_session, qty: str = "10") -> None:
    """种一批可售白菜（pos hold 需要批次库存）。"""
    async with db_session() as session:
        await create_batch(
            session, MID, 1, "白菜", f"r2c-batch-{uuid.uuid4().hex[:8]}", Decimal(qty)
        )
        await session.commit()


# ---------------------------------------------------------------------------
# N6：purchase 路径单位换算防护（confirm 主路径回归锁定 + edit 链路补齐）
# ---------------------------------------------------------------------------


class TestN6PurchaseUnitConversion:
    async def test_purchase_unknown_unit_without_rule_409(self, client, db_session):
        """「进了2箱白菜，花了60块」且无箱→斤换算 → confirm 409 引导补换算。

        缺陷原行为（旧代码）：200 记账成功，2 箱被记成 2 斤、成本 60 元。
        """
        await _seed_baicai_sku(client)
        parsed, confirm = await _parse_and_confirm(client, "进了2箱白菜，花了60块")
        assert parsed["event_type"] == "purchase"
        assert parsed["unit"] == "箱"

        assert confirm.status_code == 409, confirm.text
        body = confirm.json()
        assert body["code"] == 40903  # STATE_CONFLICT（与 sale/pos 同款语义）
        assert "换算" in body["detail"]
        assert "箱" in body["detail"]

        # 不落任何库存流水/批次
        async with db_session() as session:
            records = (await session.execute(select(InventoryRecord))).scalars().all()
            batches = (await session.execute(select(BatchLifecycle))).scalars().all()
        assert records == []
        assert batches == []

    async def test_purchase_with_conversion_rule_books_converted(self, client, db_session):
        """配置箱→斤×30 后同话术 → 200：按 60 斤入账，成本重摊 1 元/斤。"""
        sku_id = await _seed_baicai_sku(client)
        await _add_box_rule(client, sku_id, factor=30)

        parsed, confirm = await _parse_and_confirm(client, "进了2箱白菜，花了60块")
        assert confirm.status_code == 200, confirm.text
        data = confirm.json()["data"]
        assert data["quantity"] == 60.0
        assert data["unit"] == "斤"
        assert data["total_amount"] == 60.0

        async with db_session() as session:
            record = (
                (
                    await session.execute(
                        select(InventoryRecord).where(InventoryRecord.event_type == "purchase")
                    )
                )
                .scalars()
                .one()
            )
            batch = (await session.execute(select(BatchLifecycle))).scalars().one()
        assert float(record.quantity) == 60
        assert record.unit == "斤"
        assert float(record.total_amount) == 60
        assert record.unit_cost is not None and float(record.unit_cost) == 1.0
        assert float(batch.purchase_qty) == 60

    async def test_purchase_base_unit_regression_200(self, client, db_session):
        """「进了2斤白菜」基准单位正常路径回归 → 200，按 2 斤入账。"""
        await _seed_baicai_sku(client)
        parsed, confirm = await _parse_and_confirm(client, "进了2斤白菜，花了6块")
        assert confirm.status_code == 200, confirm.text
        data = confirm.json()["data"]
        assert data["quantity"] == 2.0
        assert data["unit"] == "斤"

        async with db_session() as session:
            batch = (await session.execute(select(BatchLifecycle))).scalars().one()
        assert float(batch.purchase_qty) == 2

    async def test_edit_cross_unit_without_rule_409(self, client, db_session):
        """edit 把已确认的「2斤进货」改成「2箱」且无换算规则 → 409，不冲正。

        同族缺口：edit 链路此前按原数量直接冲正/建批（2 箱记成 2 斤）。
        """
        sku_id = await _seed_baicai_sku(client)
        parsed, confirm = await _parse_and_confirm(client, "进了2斤白菜，花了6块")
        assert confirm.status_code == 200, confirm.text
        log_id = parsed["voice_log_id"]

        edit = await client.put(
            f"/api/v1/voice/{log_id}/edit",
            json={"unit": "箱", "quantity": 2, "reason": "单位记错了"},
        )
        assert edit.status_code == 409, edit.text
        assert edit.json()["code"] == 40903
        assert "换算" in edit.json()["detail"]
        assert sku_id  # SKU 已建（守卫的触发前提）

        # 原记录未被作废、无冲正记录
        async with db_session() as session:
            records = (
                (
                    await session.execute(
                        select(InventoryRecord).where(
                            InventoryRecord.voice_log_id == uuid.UUID(log_id)
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(records) == 1
        assert records[0].is_voided is False
        assert float(records[0].quantity) == 2

    async def test_edit_cross_unit_with_rule_converts_and_re_spreads(self, client, db_session):
        """配置箱→斤×30 后 edit 成「2箱」→ 冲正记录按 60 斤入账、成本重摊。"""
        sku_id = await _seed_baicai_sku(client)
        parsed, confirm = await _parse_and_confirm(client, "进了2斤白菜，花了6块")
        assert confirm.status_code == 200, confirm.text
        log_id = parsed["voice_log_id"]

        await _add_box_rule(client, sku_id, factor=30)
        edit = await client.put(
            f"/api/v1/voice/{log_id}/edit",
            json={"unit": "箱", "quantity": 2, "total_amount": 60, "reason": "整箱进货"},
        )
        assert edit.status_code == 200, edit.text
        assert edit.json()["data"]["quantity"] == 60.0
        assert edit.json()["data"]["unit"] == "斤"

        async with db_session() as session:
            correction = (
                (
                    await session.execute(
                        select(InventoryRecord).where(
                            InventoryRecord.voice_log_id == uuid.UUID(log_id),
                            InventoryRecord.is_correction.is_(True),
                        )
                    )
                )
                .scalars()
                .one()
            )
        assert float(correction.quantity) == 60
        assert correction.unit == "斤"
        assert float(correction.total_amount) == 60
        # 60 元 / 60 斤 = 1 元/斤（按基准单位重摊，不是保留旧 3 元/斤）
        assert correction.unit_cost is not None and float(correction.unit_cost) == 1.0


# ---------------------------------------------------------------------------
# N8：日结关闭窗口不得删除/改写挂单
# ---------------------------------------------------------------------------


class TestN8DeleteHeldSettlementLock:
    async def test_delete_held_after_close_409_and_order_untouched(self, client, db_session):
        """close 后 DELETE held 单 → 409（文案含日结），订单状态保持 held。

        缺陷原行为：200 把挂单改写为 cancelled，而同窗口 resume 409。
        """
        await _seed_sellable_stock(db_session)
        order_id = await _hold_order(client, "r2c-n8-close-001")

        close = await client.post(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/close")
        assert close.status_code == 200, close.text

        deleted = await client.delete(f"/api/v1/pos/orders/{order_id}")
        assert deleted.status_code == 409, deleted.text
        detail = deleted.json()["detail"]
        assert detail.startswith(SETTLEMENT_LOCKED_DETAIL_PREFIX)
        assert str(cst_today()) in detail
        # 与 resume 同款守卫 → 文案逐字一致
        resume = await client.post(f"/api/v1/pos/orders/{order_id}/resume", json={})
        assert resume.status_code == 409
        assert resume.json()["detail"] == detail

        # 关闭窗口内不得改变业务状态：订单仍为 held
        async with db_session() as session:
            order = await session.get(SaleOrder, uuid.UUID(order_id))
        assert order.status == "held"

    async def test_delete_held_open_window_keeps_200_cancel_semantics(self, client, db_session):
        """open 窗口 DELETE held 单 → 200 cancelled（既有语义保持不变）。

        现状语义说明：DELETE 即「取消挂单」，仅 held 状态可删；非 held 单在
        任何窗口都是 409「只能取消挂单状态的订单」（QA 实测 open 窗口的 409
        即此——删的不是 held 单），下一条用例一并锁定。
        """
        await _seed_sellable_stock(db_session)
        order_id = await _hold_order(client, "r2c-n8-open-001")

        deleted = await client.delete(f"/api/v1/pos/orders/{order_id}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["data"]["status"] == "cancelled"

        async with db_session() as session:
            order = await session.get(SaleOrder, uuid.UUID(order_id))
        assert order.status == "cancelled"

    async def test_delete_non_held_order_open_window_409_state_conflict(self, client, db_session):
        """open 窗口 DELETE 非 held 单 → 409 状态冲突（既有语义保持不变）。

        这解释了 QA 报告里「open 时 DELETE → 409」的现象：该单不是 held 状态
        （cancel 路径的状态机检查），与日结锁无关。
        """
        await _seed_sellable_stock(db_session)
        order_id = await _hold_order(client, "r2c-n8-open-002")
        # 先取消成 cancelled（非 held），再删一次
        first = await client.delete(f"/api/v1/pos/orders/{order_id}")
        assert first.status_code == 200
        second = await client.delete(f"/api/v1/pos/orders/{order_id}")
        assert second.status_code == 409
        assert "只能取消挂单状态的订单" in second.json()["detail"]

    async def test_close_reopen_then_delete_held_succeeds(self, client, db_session):
        """close → DELETE 409 → reopen → DELETE held → 200 cancelled。

        reopen 回到 open 窗口后行为与既有语义一致（挂单可取消）。
        """
        await _seed_sellable_stock(db_session)
        order_id = await _hold_order(client, "r2c-n8-reopen-001")

        close = await client.post(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/close")
        assert close.status_code == 200
        assert (await client.delete(f"/api/v1/pos/orders/{order_id}")).status_code == 409

        reopen = await client.post(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/reopen")
        assert reopen.status_code == 200, reopen.text

        deleted = await client.delete(f"/api/v1/pos/orders/{order_id}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["data"]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 回归：挂单全流程 + 语音正常确认
# ---------------------------------------------------------------------------


class TestRegressionHoldResumeAndVoice:
    async def test_hold_resume_paid_full_flow_200(self, client, db_session):
        """挂单 hold → resume（收款）→ paid 全流程 200（N8 修复不伤正常链路）。"""
        await _seed_sellable_stock(db_session)
        order_id = await _hold_order(client, "r2c-reg-flow-001")

        resume = await client.post(
            f"/api/v1/pos/orders/{order_id}/resume",
            json={"payment_method": "cash"},
        )
        assert resume.status_code == 200, resume.text
        data = resume.json()["data"]
        assert data["status"] == "paid"
        assert data["total_amount"] == 7.0

        async with db_session() as session:
            order = await session.get(SaleOrder, uuid.UUID(order_id))
            sale = (
                (
                    await session.execute(
                        select(InventoryRecord).where(InventoryRecord.event_type == "sale")
                    )
                )
                .scalars()
                .one()
            )
            batch = (await session.execute(select(BatchLifecycle))).scalars().one()
        assert order.status == "paid"
        assert float(sale.quantity) == -2
        assert float(batch.remaining_qty) == 8

    async def test_voice_sale_base_unit_still_confirms(self, client, db_session):
        """语音销售（斤）正常确认回归 → 200（N6 守卫不伤基准单位话术）。"""
        await _seed_baicai_sku(client)
        # 先进货建立库存
        _, purchase = await _parse_and_confirm(client, "进了10斤白菜，花了20块")
        assert purchase.status_code == 200, purchase.text

        parsed, confirm = await _parse_and_confirm(client, "卖了3斤白菜，收了9块")
        assert confirm.status_code == 200, confirm.text
        data = confirm.json()["data"]
        assert data["event_type"] == "sale"
        assert data["quantity"] == 3.0
        assert data["unit"] == "斤"


# ---------------------------------------------------------------------------
# 遗留#5：llm_parser 兜底路径 credit 语义同步
# ---------------------------------------------------------------------------


class TestLlmCreditSemantics:
    def test_credit_charge_keeps_product_as_descriptive(self):
        """赊账方向 credit：商品/数量保留作描述（不再抹成全 null），单价清空。"""
        out = _coerce_event(
            {
                "event_type": "credit",
                "product": "白菜",
                "product_word": "白菜",
                "quantity": 3,
                "unit": "斤",
                "unit_cost": 5,
                "unit_price": None,
                "total_amount": 15,
                "party_name": "赵老板",
                "is_credit": True,
                "is_repay": False,
            },
            "赵老板赊了3斤白菜，15块",
        )
        assert out is not None
        assert out["event_type"] == "credit"
        assert out["product"] == "白菜"
        assert out["quantity"] == 3.0
        assert out["unit"] == "斤"
        assert out["unit_cost"] is None and out["unit_price"] is None
        assert out["party_name"] == "赵老板"
        assert out["total_amount"] == 15.0
        assert out["missing_fields"] == []
        assert "amount" not in out["missing_fields"]

    def test_credit_repay_clears_product_fields(self):
        """回款方向 credit：商品/数量置空（与规则引擎回款分支一致）。"""
        out = _coerce_event(
            {
                "event_type": "credit",
                "product": "白菜",
                "quantity": 3,
                "unit": "斤",
                "total_amount": 50,
                "party_name": "老王",
                "is_credit": False,
                "is_repay": True,
            },
            "给老王还了50块",
        )
        assert out is not None
        assert out["is_repay"] is True
        assert out["product"] is None
        assert out["quantity"] is None
        assert out["unit"] is None
        assert out["total_amount"] == 50.0

    def test_credit_missing_amount_still_flagged(self):
        """带商品的赊账缺金额 → missing_fields 含 amount（confirm 走缺字段 400）。"""
        out = _coerce_event(
            {
                "event_type": "credit",
                "product": "白菜",
                "quantity": 2,
                "unit": "斤",
                "total_amount": None,
                "party_name": "张三",
                "is_credit": True,
            },
            "张三赊账拿走2斤白菜",
        )
        assert out is not None
        assert "amount" in out["missing_fields"]

    def test_prompt_documents_credit_with_product(self):
        """prompt 规则 11 已同步「赊账可带商品、不得改判 purchase/sale」。"""
        prompt = llm_parser._SYSTEM_PROMPT
        assert "绝不能把该句改判成 purchase 或 sale" in prompt
        assert "仅作描述" in prompt
        assert "商品/数量/单价全为 null" not in prompt

    async def test_parse_events_end_to_end_credit_with_product(self, monkeypatch):
        """parse_events 全链路：模型返回带商品的 credit → 描述字段保留。"""
        monkeypatch.setattr(settings, "llm_enabled", True, raising=False)
        monkeypatch.setattr(settings, "llm_api_key", "sk-test-only", raising=False)
        monkeypatch.setattr(settings, "llm_base_url", "https://llm.test/v1", raising=False)
        llm_parser._reset_guard()
        try:

            async def fake_chat(messages):
                return json.dumps(
                    {
                        "events": [
                            {
                                "event_type": "credit",
                                "product": "白菜",
                                "product_word": "白菜",
                                "quantity": 3,
                                "unit": "斤",
                                "total_amount": 15,
                                "party_name": "赵老板",
                                "is_credit": True,
                                "is_repay": False,
                            }
                        ]
                    },
                    ensure_ascii=False,
                )

            monkeypatch.setattr(llm_parser, "_chat_completion", fake_chat)
            events = await llm_parser.parse_events("赵老板赊了3斤白菜，15块", ["白菜"], MID)
        finally:
            llm_parser._reset_guard()
        assert events and events[0]["event_type"] == "credit"
        assert events[0]["product"] == "白菜"
        assert events[0]["quantity"] == 3.0
        assert events[0]["total_amount"] == 15.0
