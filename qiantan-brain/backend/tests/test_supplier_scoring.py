"""供应商评分服务测试 — app/services/supplier_scoring.calculate_supplier_score。

覆盖清单（公开函数仅一个：calculate_supplier_score，返回 SupplierScore | None）：
1. 空数据：无采购记录 → None（路由层据此提示"暂无采购记录"）
2. 完美供应商：缺斤/退货/质量问题率全 0、准时率 100、综合评分 100
3. 混合缺陷精确数值：缺斤 5% / 退货 10% / 质量问题率 50% / 准时率 50% / 综合 71.25
   （权重：缺斤 0.25 + 退货 0.25 + 质量 0.35 + 迟到 0.15）
4. 分母语义：total_expected 只累计正数 actual_qty；qty=0 不进分母（不虚降费率）
5. 未验收项（accepted_at=None）：不参与质量问题率与迟到率分母
6. 无预计到货时间的单据：不计迟到，准时率保持 100（不谎报）
7. quality_ok=None 的已验收项按"质量不合格"保守计分
8. total_orders 按去重采购单数计（同一单 3 个明细 → 1 单）
9. 商户隔离：其他商户同供应商的记录不影响本商户评分
10. 综合评分下限 clamp：缺斤量超实收量导致扣分为负 → 钳到 0
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

import pytest

from app.models.purchase import PurchaseItem, PurchaseList
from app.services.supplier_scoring import calculate_supplier_score


MERCHANT_A = uuid.uuid4()
SUPPLIER_X = uuid.uuid4()


def _make_list(merchant_id, expected_arrival=None, **kwargs):
    return PurchaseList(
        # 显式预生成 id：明细构造时需要引用，避免依赖 flush 后的 Python 端默认值
        id=uuid.uuid4(),
        merchant_id=merchant_id,
        status=kwargs.get("status", "accepted"),
        expected_arrival_date=expected_arrival,
    )


def _make_item(
    list_id,
    merchant_id,
    supplier_id,
    *,
    actual_qty="100",
    shortage="0",
    returned="0",
    damaged="0",
    accepted_at=None,
    quality_ok=None,
    product_id=1,
):
    return PurchaseItem(
        list_id=list_id,
        merchant_id=merchant_id,
        supplier_id=supplier_id,
        product_id=product_id,
        actual_qty=Decimal(actual_qty),
        unit="斤",
        shortage_qty=Decimal(shortage),
        returned_qty=Decimal(returned),
        damaged_qty=Decimal(damaged),
        accepted_at=accepted_at,
        quality_ok=quality_ok,
    )


async def _seed(db_session, purchase_lists, items):
    """落库并返回 (lists, items) 的 id 元组，便于断言引用。"""
    async with db_session() as session:
        session.add_all(purchase_lists)
        await session.flush()
        session.add_all(items)
        await session.commit()
        await session.refresh(purchase_lists[0])
    return purchase_lists, items


class TestCalculateSupplierScore:
    async def test_returns_none_when_no_purchase_records(self, db_session):
        """空数据：无任何验收明细 → None，由路由层转为业务提示。"""
        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)
        assert score is None

    async def test_perfect_supplier_gets_full_score(self, db_session):
        """两单两项全部足量、合格、准时 → 全 0 费率 + 综合 100。"""
        base = datetime(2026, 9, 1, 9, 0, 0)
        plist_a = _make_list(MERCHANT_A, expected_arrival=base)
        plist_b = _make_list(MERCHANT_A, expected_arrival=base)
        items = [
            _make_item(
                plist_a.id,
                MERCHANT_A,
                SUPPLIER_X,
                accepted_at=datetime(2026, 9, 1, 8, 0, 0),
                quality_ok=True,
            ),
            _make_item(
                plist_b.id,
                MERCHANT_A,
                SUPPLIER_X,
                accepted_at=datetime(2026, 9, 1, 9, 0, 0),  # 恰好等于预计时间=准时
                quality_ok=True,
            ),
        ]
        await _seed(db_session, [plist_a, plist_b], items)

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        assert score is not None
        assert float(score.shortage_rate) == 0.0
        assert float(score.return_rate) == 0.0
        assert float(score.quality_issue_rate) == 0.0
        assert float(score.on_time_rate) == 100.0
        assert float(score.composite_score) == 100.0
        assert score.total_orders == 2
        assert score.total_expected == Decimal("200")
        assert score.total_shortage == Decimal("0")
        assert score.total_returned == Decimal("0")

    async def test_mixed_defects_hit_exact_weighted_rates(self, db_session):
        """缺斤 5%、退货 10%、质量问题率 50%、准时率 50% → 综合 71.25。"""
        expected_time = datetime(2026, 9, 1, 9, 0, 0)
        # 单 1：数量足、质量合格，但验收晚于预计到货 1 小时 → 迟到
        plist_late = _make_list(MERCHANT_A, expected_arrival=expected_time)
        item_late = _make_item(
            plist_late.id,
            MERCHANT_A,
            SUPPLIER_X,
            actual_qty="100",
            accepted_at=datetime(2026, 9, 1, 10, 0, 0),
            quality_ok=True,
        )
        # 单 2：准时验收，但缺斤 10、退货 20、质量不合格
        plist_bad = _make_list(MERCHANT_A, expected_arrival=expected_time)
        item_bad = _make_item(
            plist_bad.id,
            MERCHANT_A,
            SUPPLIER_X,
            actual_qty="100",
            shortage="10",
            returned="20",
            damaged="5",
            accepted_at=datetime(2026, 9, 1, 8, 0, 0),
            quality_ok=False,
        )
        await _seed(db_session, [plist_late, plist_bad], [item_late, item_bad])

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        assert score is not None
        # 10/200=5%，20/200=10%；验收 2 项合格 1 项 → 质量问题率 50%；迟到 1/2 → 准时率 50%
        assert float(score.shortage_rate) == pytest.approx(5.0)
        assert float(score.return_rate) == pytest.approx(10.0)
        assert float(score.quality_issue_rate) == pytest.approx(50.0)
        assert float(score.on_time_rate) == pytest.approx(50.0)
        # 100 - 5*0.25 - 10*0.25 - 50*0.35 - 50*0.15 = 100 - 1.25 - 2.5 - 17.5 - 7.5
        assert float(score.composite_score) == pytest.approx(71.25)
        assert score.total_orders == 2
        assert score.total_shortage == Decimal("10")
        assert score.total_returned == Decimal("20")

    async def test_zero_qty_items_are_excluded_from_denominator(self, db_session):
        """actual_qty=0 的明细不进 total_expected 分母，避免虚降费率。"""
        plist = _make_list(MERCHANT_A, expected_arrival=datetime(2026, 9, 1, 9, 0, 0))
        real = _make_item(
            plist.id,
            MERCHANT_A,
            SUPPLIER_X,
            actual_qty="100",
            shortage="10",
            accepted_at=datetime(2026, 9, 1, 8, 0, 0),
            quality_ok=True,
        )
        ghost = _make_item(plist.id, MERCHANT_A, SUPPLIER_X, actual_qty="0", shortage="0")
        await _seed(db_session, [plist], [real, ghost])

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        assert score.total_expected == Decimal("100")
        # 若 0 量项计入分母会是 5%，正确语义是 10/100=10%
        assert float(score.shortage_rate) == pytest.approx(10.0)

    async def test_unaccepted_items_skip_quality_and_punctuality_denominators(self, db_session):
        """未验收（accepted_at=None）明细：不计质量问题率分母，也不计迟到。"""
        expected_time = datetime(2026, 9, 1, 9, 0, 0)
        plist = _make_list(MERCHANT_A, expected_arrival=expected_time)
        accepted_ok = _make_item(
            plist.id,
            MERCHANT_A,
            SUPPLIER_X,
            accepted_at=datetime(2026, 9, 1, 10, 0, 0),  # 明明迟到
            quality_ok=True,
        )
        pending = _make_item(plist.id, MERCHANT_A, SUPPLIER_X)  # 未验收
        await _seed(db_session, [plist], [accepted_ok, pending])

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        # 分母只有 1 个已验收项：迟到率 100% → 准时 0；质量问题率 0
        assert float(score.quality_issue_rate) == 0.0
        assert float(score.on_time_rate) == pytest.approx(0.0)

    async def test_missing_expected_arrival_does_not_fabricate_lateness(self, db_session):
        """未设预计到货时间：即使验收很晚也不计迟到，准时率保持 100%。"""
        plist = _make_list(MERCHANT_A, expected_arrival=None)
        item = _make_item(
            plist.id,
            MERCHANT_A,
            SUPPLIER_X,
            accepted_at=datetime(2026, 9, 30, 23, 0, 0),
            quality_ok=True,
        )
        await _seed(db_session, [plist], [item])

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        assert float(score.on_time_rate) == 100.0
        assert float(score.composite_score) == 100.0

    async def test_none_quality_flag_counts_as_issue_conservatively(self, db_session):
        """已验收但 quality_ok=None：保守按不合格计分（质量问题率 100%）。"""
        expected_time = datetime(2026, 9, 1, 9, 0, 0)
        plist = _make_list(MERCHANT_A, expected_arrival=expected_time)
        item = _make_item(
            plist.id,
            MERCHANT_A,
            SUPPLIER_X,
            accepted_at=datetime(2026, 9, 1, 8, 0, 0),
            quality_ok=None,
        )
        await _seed(db_session, [plist], [item])

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        assert float(score.quality_issue_rate) == 100.0
        assert float(score.composite_score) == pytest.approx(65.0)  # 100 - 100*0.35

    async def test_total_orders_counts_distinct_lists(self, db_session):
        """同一采购单下 3 个明细 → total_orders=1（按单去重）。"""
        plist = _make_list(MERCHANT_A)
        items = [
            _make_item(
                plist.id,
                MERCHANT_A,
                SUPPLIER_X,
                product_id=pid,
                accepted_at=datetime(2026, 9, 1, 8, 0, 0),
                quality_ok=True,
            )
            for pid in (1, 2, 3)
        ]
        await _seed(db_session, [plist], items)

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        assert score.total_orders == 1
        assert score.total_expected == Decimal("300")

    async def test_other_merchant_records_do_not_leak_into_score(self, db_session):
        """商户隔离：商户 B 同供应商的劣迹不影响商户 A 的评分。"""
        merchant_b = uuid.uuid4()
        expected_time = datetime(2026, 9, 1, 9, 0, 0)

        # 商户 A：完美记录
        plist_a = _make_list(MERCHANT_A, expected_arrival=expected_time)
        item_a = _make_item(
            plist_a.id,
            MERCHANT_A,
            SUPPLIER_X,
            accepted_at=datetime(2026, 9, 1, 8, 0, 0),
            quality_ok=True,
        )
        # 商户 B：同供应商，缺斤+不合格
        plist_b = _make_list(merchant_b, expected_arrival=expected_time)
        item_b = _make_item(
            plist_b.id,
            merchant_b,
            SUPPLIER_X,
            actual_qty="100",
            shortage="80",
            returned="50",
            accepted_at=datetime(2026, 9, 1, 12, 0, 0),
            quality_ok=False,
        )
        await _seed(db_session, [plist_a, plist_b], [item_a, item_b])

        async with db_session() as session:
            score_a = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)
            score_b = await calculate_supplier_score(session, merchant_b, SUPPLIER_X)

        assert float(score_a.composite_score) == 100.0
        assert float(score_b.composite_score) < 100.0

        # 商户 B 视角下不存在"商户 A 的记录"：换一对无记录组合 → None
        score_none = await calculate_supplier_score(session, uuid.uuid4(), SUPPLIER_X)
        assert score_none is None

    async def test_composite_score_clamps_to_zero_on_huge_shortage(self, db_session):
        """缺斤量数倍于实收量 → 扣分为负时钳到 0，不出现负分。"""
        plist = _make_list(MERCHANT_A, expected_arrival=datetime(2026, 9, 1, 9, 0, 0))
        item = _make_item(
            plist.id,
            MERCHANT_A,
            SUPPLIER_X,
            actual_qty="100",
            shortage="500",  # 缺斤率 500% → 0.25*500 = 125 分扣减
            accepted_at=datetime(2026, 9, 1, 8, 0, 0),
            quality_ok=True,
        )
        await _seed(db_session, [plist], [item])

        async with db_session() as session:
            score = await calculate_supplier_score(session, MERCHANT_A, SUPPLIER_X)

        assert float(score.shortage_rate) == pytest.approx(500.0)
        assert float(score.composite_score) == 0.0
