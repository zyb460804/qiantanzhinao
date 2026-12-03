"""Unit tests for batch lifecycle tracking service.

Covers batch creation (shelf-life derived expiry), FIFO consumption,
and the expiry-counting query that powers dashboard alerts.

Uses the shared ``db_session`` fixture from conftest, which seeds:
  product 1 = 白菜 (叶菜类, 72h), 2 = 土豆 (根茎类, 168h),
  product 3 = 豆腐 (豆制品, 24h),   4 = 猪肉 (肉类, 48h)
"""

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.models.batch import BatchLifecycle
from app.models.inventory import InventoryRecord
from app.services.batch import (
    consume_batches_fifo,
    consume_batches_fifo_costed,
    count_expiring_batches,
    create_batch,
    get_active_batches,
    reduce_batches_on_purchase_return,
    return_to_batches,
    rollback_batch_on_void,
)


# Matches the merchant seeded by conftest.db_session.
MERCHANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


# ── create_batch ──────────────────────────────────────────────────────


async def test_create_batch_sets_expiry_from_shelf_life(db_session):
    """白菜 (叶菜类) → expiry = purchase_time + 72h."""
    purchase_time = datetime(2026, 7, 11, 8, 0, 0)
    async with db_session() as session:
        batch = await create_batch(
            session,
            merchant_id=MERCHANT_ID,
            product_id=1,
            product_name="白菜",
            batch_label="白菜-0701",
            quantity=50,
            purchase_time=purchase_time,
        )
        await session.commit()

        assert batch.purchase_qty == 50
        assert batch.remaining_qty == 50
        assert batch.status == "sellable"
        assert batch.expiry_date == purchase_time + timedelta(hours=72)


async def test_create_batch_uses_correct_shelf_life_per_category(db_session):
    """豆腐 24h vs 土豆 168h vs 猪肉 48h."""
    now = datetime.now()
    async with db_session() as session:
        tofu = await create_batch(session, MERCHANT_ID, 3, "豆腐", "豆腐-1", 10, now)
        potato = await create_batch(session, MERCHANT_ID, 2, "土豆", "土豆-1", 20, now)
        pork = await create_batch(session, MERCHANT_ID, 4, "猪肉", "猪肉-1", 15, now)
        await session.commit()

        assert tofu.expiry_date == now + timedelta(hours=24)
        assert potato.expiry_date == now + timedelta(hours=168)
        assert pork.expiry_date == now + timedelta(hours=48)


# ── consume_batches_fifo ──────────────────────────────────────────────


async def test_consume_fifo_drains_oldest_batch_first(db_session):
    """Oldest batch is consumed before newer ones."""
    old_time = datetime(2026, 7, 9, 8, 0, 0)
    new_time = datetime(2026, 7, 11, 8, 0, 0)
    async with db_session() as session:
        await create_batch(session, MERCHANT_ID, 1, "白菜", "白菜-old", 30, old_time)
        await create_batch(session, MERCHANT_ID, 1, "白菜", "白菜-new", 30, new_time)
        await session.commit()

        consumed = await consume_batches_fifo(session, MERCHANT_ID, 1, 25)
        await session.commit()

        assert consumed == 25

        batches = (
            (
                await session.execute(
                    select(BatchLifecycle)
                    .where(BatchLifecycle.merchant_id == MERCHANT_ID)
                    .order_by(BatchLifecycle.purchase_date)
                )
            )
            .scalars()
            .all()
        )
        assert float(batches[0].remaining_qty) == 5  # old: 30 - 25
        assert float(batches[1].remaining_qty) == 30  # new untouched


async def test_consume_fifo_spans_multiple_batches(db_session):
    """Consumption larger than one batch spills into the next."""
    old_time = datetime(2026, 7, 9, 8, 0, 0)
    new_time = datetime(2026, 7, 11, 8, 0, 0)
    async with db_session() as session:
        await create_batch(session, MERCHANT_ID, 1, "白菜", "白菜-old", 20, old_time)
        await create_batch(session, MERCHANT_ID, 1, "白菜", "白菜-new", 20, new_time)
        await session.commit()

        consumed = await consume_batches_fifo(session, MERCHANT_ID, 1, 30)
        await session.commit()

        assert consumed == 30
        batches = (
            (
                await session.execute(
                    select(BatchLifecycle)
                    .where(BatchLifecycle.merchant_id == MERCHANT_ID)
                    .order_by(BatchLifecycle.purchase_date)
                )
            )
            .scalars()
            .all()
        )
        assert float(batches[0].remaining_qty) == 0  # old fully drained
        assert float(batches[1].remaining_qty) == 10  # new: 20 - 10


async def test_consume_fifo_returns_actual_when_stock_insufficient(db_session):
    """Insufficient stock returns only what was available, not the request."""
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-1",
            10,
            datetime(2026, 7, 11),
        )
        await session.commit()

        consumed = await consume_batches_fifo(session, MERCHANT_ID, 1, 25)

        assert consumed == 10


async def test_consume_fifo_zero_quantity_is_noop(db_session):
    """Consuming zero quantity changes nothing."""
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-1",
            10,
            datetime(2026, 7, 11),
        )
        await session.commit()

        consumed = await consume_batches_fifo(session, MERCHANT_ID, 1, 0)

        assert consumed == 0


async def test_consume_fifo_isolates_by_product(db_session):
    """Consuming product A must not touch product B's batches."""
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-1",
            20,
            datetime(2026, 7, 11),
        )
        await create_batch(
            session,
            MERCHANT_ID,
            2,
            "土豆",
            "土豆-1",
            20,
            datetime(2026, 7, 11),
        )
        await session.commit()

        await consume_batches_fifo(session, MERCHANT_ID, 1, 20)
        await session.commit()

        cabbage = (
            await session.execute(select(BatchLifecycle).where(BatchLifecycle.product_id == 1))
        ).scalar_one()
        potato = (
            await session.execute(select(BatchLifecycle).where(BatchLifecycle.product_id == 2))
        ).scalar_one()
        assert float(cabbage.remaining_qty) == 0
        assert float(potato.remaining_qty) == 20


# ── count_expiring_batches / get_active_batches ───────────────────────


async def test_count_expiring_catches_batch_within_window(db_session):
    """A batch expiring inside the window is counted; a fresh one is not."""
    async with db_session() as session:
        # Entered 70h ago → expires in 2h (within the 24h window).
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-临期",
            15,
            datetime.now() - timedelta(hours=70),
        )
        # Fresh batch → expires in 72h.
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-新鲜",
            15,
            datetime.now(),
        )
        await session.commit()

        count = await count_expiring_batches(session, MERCHANT_ID, within_hours=24)

        assert count == 1


async def test_count_expiring_excludes_depleted_batch(db_session):
    """A fully-consumed batch is not counted even if it is near expiry."""
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-临期",
            15,
            datetime.now() - timedelta(hours=70),
        )
        await session.commit()

        await consume_batches_fifo(session, MERCHANT_ID, 1, 15)
        await session.commit()

        count = await count_expiring_batches(session, MERCHANT_ID, within_hours=24)

        assert count == 0


async def test_get_active_batches_ordered_by_expiry(db_session):
    """Active batches are returned soonest-expiring first."""
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-晚",
            10,
            datetime.now(),
        )
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-早",
            10,
            datetime.now() - timedelta(hours=60),
        )
        await session.commit()

        batches = await get_active_batches(session, MERCHANT_ID)

        assert len(batches) == 2
        assert batches[0].expiry_date <= batches[1].expiry_date


async def test_rollback_partially_consumed_purchase_keeps_decimal_quantities(db_session):
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-rollback-purchase",
            Decimal("10"),
            datetime.now(),
        )
        await session.commit()
        assert await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("4")) == Decimal(
            "4.00"
        )

        record = InventoryRecord(
            merchant_id=MERCHANT_ID,
            product_id=1,
            quantity=Decimal("10"),
            unit="斤",
            event_type="purchase",
            event_time=datetime.now(),
            batch_label="白菜-rollback-purchase",
        )
        summary = await rollback_batch_on_void(session, MERCHANT_ID, 1, record)
        await session.flush()

        batch = (
            await session.execute(
                select(BatchLifecycle).where(
                    BatchLifecycle.merchant_id == MERCHANT_ID,
                    BatchLifecycle.batch_label == "白菜-rollback-purchase",
                )
            )
        ).scalar_one()
        assert batch.purchase_qty == Decimal("4.00")
        assert batch.remaining_qty == Decimal("0.00")
        assert summary == {
            "event_type": "purchase",
            "batches_affected": 1,
            "qty_adjusted": Decimal("-6.00"),
            "action": "reduced",
        }


async def test_rollback_sale_restores_consumed_batch(db_session):
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-rollback-sale",
            Decimal("10"),
            datetime.now(),
        )
        await session.commit()
        await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("4"))

        record = InventoryRecord(
            merchant_id=MERCHANT_ID,
            product_id=1,
            quantity=Decimal("-4"),
            unit="斤",
            event_type="sale",
            event_time=datetime.now(),
        )
        summary = await rollback_batch_on_void(session, MERCHANT_ID, 1, record)
        await session.flush()

        batch = (
            await session.execute(
                select(BatchLifecycle).where(
                    BatchLifecycle.merchant_id == MERCHANT_ID,
                    BatchLifecycle.batch_label == "白菜-rollback-sale",
                )
            )
        ).scalar_one()
        assert batch.remaining_qty == Decimal("10.00")
        assert summary["qty_adjusted"] == Decimal("4.00")
        assert summary["action"] == "restored"


async def test_fifo_consumption_returns_weighted_actual_batch_cost(db_session):
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-cost-old",
            Decimal("3"),
            datetime.now() - timedelta(hours=2),
            unit_cost=Decimal("2"),
        )
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-cost-new",
            Decimal("4"),
            datetime.now() - timedelta(hours=1),
            unit_cost=Decimal("4"),
        )
        await session.commit()

        consumption = await consume_batches_fifo_costed(
            session,
            MERCHANT_ID,
            1,
            Decimal("5"),
        )
        # 2026-11-20 起 BatchConsumption 多带回 FIFO 实际消耗的批次
        # （batch_label=首个批次，batch_labels=按先进先出顺序）——供销售流水落
        # batch_label 做追溯；金额口径（旧批 3×2 + 新批 2×4 = 14）不变。
        assert consumption == {
            "quantity": Decimal("5.00"),
            "total_cost": Decimal("14.00"),
            "missing_cost_quantity": Decimal("0.00"),
            "batch_label": "白菜-cost-old",
            "batch_labels": ["白菜-cost-old", "白菜-cost-new"],
        }


# ── return_to_batches / 锁定排序回归 ─────────────────────────────────
# SQLite 忽略 FOR UPDATE（生产 PG16 生效），以下测试锁定「加锁后逻辑无回归」：
# 读-改-写累计正确、ORDER BY 追加 id 仅作 tie-breaker 不改变 FEFO 主序。


async def test_return_to_batches_accumulates_across_repeated_returns(db_session):
    """两次退货回库 → remaining_qty 逐次累计，不丢更新、不产生幻影批次。"""
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-return-acc",
            Decimal("10"),
            datetime.now(),
        )
        await session.commit()
        assert await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("6")) == Decimal(
            "6.00"
        )
        # remaining=4, consumed=6

        first = await return_to_batches(session, MERCHANT_ID, 1, Decimal("2"))
        second = await return_to_batches(session, MERCHANT_ID, 1, Decimal("2"))
        await session.commit()

        assert first == Decimal("2.00")
        assert second == Decimal("2.00")
        batch = (
            await session.execute(
                select(BatchLifecycle).where(
                    BatchLifecycle.batch_label == "白菜-return-acc"
                )
            )
        ).scalar_one()
        assert batch.remaining_qty == Decimal("8.00")  # 4 + 2 + 2，两次都累计
        # 未超出总消耗 → 不应创建 surplus 批次
        labels = (
            (
                await session.execute(
                    select(BatchLifecycle).where(BatchLifecycle.product_id == 1)
                )
            )
            .scalars()
            .all()
        )
        assert len(labels) == 1


async def test_fifo_expiry_order_unaffected_by_id_tiebreaker(db_session):
    """id 仅作 tie-breaker：FEFO（最早到期优先）主序不变。

    先插入"晚到期"批次、后插入"早到期"批次，使 id 顺序与到期顺序无关，
    消费仍必须先耗尽早到期批次。
    """
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-fifo-later",  # 先插入（晚入库/晚到期）
            Decimal("10"),
            datetime.now() - timedelta(hours=1),
        )
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            "白菜-fifo-earlier",  # 后插入（早入库/早到期）
            Decimal("10"),
            datetime.now() - timedelta(hours=3),
        )
        await session.commit()

        consumed = await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("5"))
        await session.commit()

        assert consumed == Decimal("5.00")
        later = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-fifo-later")
            )
        ).scalar_one()
        earlier = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-fifo-earlier")
            )
        ).scalar_one()
        assert float(earlier.remaining_qty) == 5  # 早到期先被消耗
        assert float(later.remaining_qty) == 10  # 晚到期不动


async def test_fifo_tiebreak_is_deterministic_for_identical_keys(db_session):
    """同 expiry/purchase_date 的批次：id tie-breaker 保证加锁/消费全序确定。

    两次部分消费必须持续落在同一批次（同一总序），不随调用漂移。
    """
    same_time = datetime(2026, 7, 11, 8, 0, 0)
    async with db_session() as session:
        await create_batch(session, MERCHANT_ID, 1, "白菜", "白菜-tie-a", Decimal("10"), same_time)
        await create_batch(session, MERCHANT_ID, 1, "白菜", "白菜-tie-b", Decimal("10"), same_time)
        await session.commit()

        assert await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("3")) == Decimal("3.00")
        assert await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("3")) == Decimal("3.00")
        await session.commit()

        remainders = sorted(
            float(b.remaining_qty)
            for b in (
                await session.execute(
                    select(BatchLifecycle).where(
                        BatchLifecycle.batch_label.in_(("白菜-tie-a", "白菜-tie-b"))
                    )
                )
            )
            .scalars()
            .all()
        )
        # 全序确定：两次都命中同一批次（10-3-3=4），另一批次保持 10。
        assert remainders == [4.0, 10.0]


# ── 锁序统一回归（第五轮 V2-C1）────────────────────────────────────────
# 所有批次 SELECT 统一 ORDER BY id ASC 加锁；业务分配方向（FEFO 正序 /
# 反 FEFO 倒序）改由应用层重排实现。以下多批次场景锁定「方向语义不变」：
# 若有人误把 SQL 的 id 升序直接当业务序迭代，这些断言会立刻失败。


async def test_rollback_sale_restores_newest_batch_first(db_session):
    """多批次回补方向：restore 先落最新批次（旧 purchase_date DESC 语义保持）。

    old=10 / new=10，FIFO 消耗 15（old 耗尽 10、new 耗 5）后回补 6：
    最新批次先回补其已消耗的 5，剩余 1 落到 old → old=1, new=10。
    方向若反（id 升序直接迭代）会得到 old=6, new=5 —— 断言锁定正确方向。
    """
    async with db_session() as session:
        await create_batch(
            session, MERCHANT_ID, 1, "白菜", "白菜-lifo-old", Decimal("10"),
            datetime(2026, 7, 9, 8, 0, 0),
        )
        await create_batch(
            session, MERCHANT_ID, 1, "白菜", "白菜-lifo-new", Decimal("10"),
            datetime(2026, 7, 11, 8, 0, 0),
        )
        await session.commit()
        assert await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("15")) == Decimal(
            "15.00"
        )

        record = InventoryRecord(
            merchant_id=MERCHANT_ID,
            product_id=1,
            quantity=Decimal("-6"),
            unit="斤",
            event_type="sale",
            event_time=datetime.now(),
        )
        summary = await rollback_batch_on_void(session, MERCHANT_ID, 1, record)
        await session.commit()

        old = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-lifo-old")
            )
        ).scalar_one()
        new = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-lifo-new")
            )
        ).scalar_one()
        assert old.remaining_qty == Decimal("1.00")
        assert new.remaining_qty == Decimal("10.00")
        assert summary["qty_adjusted"] == Decimal("6.00")
        assert summary["batches_affected"] == 2


async def test_return_to_batches_refills_newest_batch_first(db_session):
    """return_to_batches 多批次方向：最新批次先回库（与 rollback 同向）。"""
    async with db_session() as session:
        await create_batch(
            session, MERCHANT_ID, 1, "白菜", "白菜-ret-lifo-old", Decimal("10"),
            datetime(2026, 7, 9, 8, 0, 0),
        )
        await create_batch(
            session, MERCHANT_ID, 1, "白菜", "白菜-ret-lifo-new", Decimal("10"),
            datetime(2026, 7, 11, 8, 0, 0),
        )
        await session.commit()
        assert await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("15")) == Decimal(
            "15.00"
        )
        # old=0（耗尽 10）、new=5（耗 5）

        returned = await return_to_batches(session, MERCHANT_ID, 1, Decimal("4"))
        await session.commit()

        assert returned == Decimal("4.00")
        old = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-ret-lifo-old")
            )
        ).scalar_one()
        new = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-ret-lifo-new")
            )
        ).scalar_one()
        assert new.remaining_qty == Decimal("9.00")  # 最新批次先回库：5 + 4
        assert old.remaining_qty == Decimal("0.00")  # 旧批次不动


# ── 采购退货批次缩减（第五轮 V2-H4）─────────────────────────────────────


async def test_reduce_batches_on_purchase_return_by_label(db_session):
    """按 label 命中：remaining/purchase 等量压降。"""
    async with db_session() as session:
        await create_batch(
            session, MERCHANT_ID, 1, "白菜", "白菜-pr-label", Decimal("10"), datetime.now()
        )
        await session.commit()

        removed = await reduce_batches_on_purchase_return(
            session, MERCHANT_ID, 1, Decimal("4"), batch_label="白菜-pr-label"
        )
        await session.commit()

        batch = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-pr-label")
            )
        ).scalar_one()
        assert removed == Decimal("4.00")
        assert batch.remaining_qty == Decimal("6.00")
        assert batch.purchase_qty == Decimal("6.00")


async def test_reduce_batches_purchase_return_shortfall_reduces_history_only(db_session):
    """缺口（退货量 > 批次现存余量）：remaining 扣到 0，差额只压 purchase_qty。

    与 rollback purchase 分支「缩减至已消耗量」同口径：缺口对应已售出部分，
    从未留在现存批次里，只调减历史入库量，保持 purchase_qty >= remaining_qty。
    """
    async with db_session() as session:
        await create_batch(
            session, MERCHANT_ID, 1, "白菜", "白菜-pr-short", Decimal("10"), datetime.now()
        )
        await session.commit()
        await consume_batches_fifo(session, MERCHANT_ID, 1, Decimal("8"))  # remaining=2

        removed = await reduce_batches_on_purchase_return(
            session, MERCHANT_ID, 1, Decimal("5"), batch_label="白菜-pr-short"
        )
        await session.commit()

        batch = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-pr-short")
            )
        ).scalar_one()
        assert removed == Decimal("2.00")  # 现存只有 2 可从 remaining 移除
        assert batch.remaining_qty == Decimal("0.00")
        assert batch.purchase_qty == Decimal("5.00")  # 10 - 5：缺口 3 只压历史


async def test_reduce_batches_purchase_return_falls_back_to_live_batches(db_session):
    """label 未命中（批次已被回滚删除等）→ 回退该商品现存可售批次扣减。"""
    async with db_session() as session:
        await create_batch(
            session, MERCHANT_ID, 1, "白菜", "白菜-pr-live", Decimal("10"), datetime.now()
        )
        await session.commit()

        removed = await reduce_batches_on_purchase_return(
            session, MERCHANT_ID, 1, Decimal("3"), batch_label="不存在的批次标签"
        )
        await session.commit()

        batch = (
            await session.execute(
                select(BatchLifecycle).where(BatchLifecycle.batch_label == "白菜-pr-live")
            )
        ).scalar_one()
        assert removed == Decimal("3.00")
        assert batch.remaining_qty == Decimal("7.00")
