"""QA 对抗测试修复验证（2026-10-03）—— 语音赊销方向 + POS 日结并发 + 订单回显。

三个实测缺陷的本文件回归：

  1. P1 赊账方向反向：「赵老板赊了3斤白菜，15块」此前因 quantity 非 None 落
     unknown→purchase 兜底，赊销被记成进货流水、customer_receivables 0 条
     （「张三赊账拿走2斤白菜」同理）。修复后：赊账关键词命中且非回款 →
     event_type 一律 "credit"，无论是否抽到商品；商品/数量仅作描述保留
     （confirm 侧 _confirm_credit_event 本就不碰库存），带商品无金额时
     missing_fields 含 "amount"，confirm 走既有缺字段 400 路径不崩溃。

  2. P1 日结 close 并发双发 → [500, 200]（IntegrityError: UNIQUE constraint
     failed: daily_settlements.merchant_id, daily_settlements.date，在
     Reconciliation 查询触发的 autoflush 处抛出）。修复分两层：①商户行锁
     （settlement_guard.lock_merchant_row，既有）；②受控 flush + IntegrityError
     → rollback → 重查该日 → 对方已 closed 则 409（biz_code 40901）。目标：
     并发双发 [200, 409]，永不 500。

  3. P3 GET /api/v1/pos/orders 响应项缺 client_id（离线补传订单无法在列表
     对上本地单号）。修复后订单序列化 dict 携带 client_id（NULL 回 None）。

诚实边界（同 tests/test_concurrency_regression.py 模块头，先读再读断言）：
测试库是单连接 SQLite（aiosqlite :memory: + StaticPool），全部请求 session
共享同一条物理连接，SELECT ... FOR UPDATE 被 SQLite 静默忽略，事务无法在
共享连接上真正重叠。因此本文件对缺陷 2 分三路验证：
  - 顺序双 close：验证层①的 PG 语义 —— 第二个请求在商户行锁上等待、拿到锁
    后重读必走「已关闭 → 409」，绝不 500；
  - flush 探针（_WinnerBeforeFlushSession）：用同一物理连接在「端点检查通过
    之后、settlement flush 落行之前」确定性提交一条 closed 行，精确复现并发
    赢家竞态窗口，验证层②兜底把 IntegrityError 收敛成 409(biz_code 40901)；
  - gather 并发双发：共享连接下交叉回滚的时序不保证 [200,409] 的精确分布，
    但无论时序如何，500 与 settlement 重复落行都绝不允许。
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_today, utc_now
from app.models.accounts import CustomerReceivable
from app.models.pos import DailySettlement, SaleOrder
from app.services.accounts_service import get_customer_balance
from app.services.voice_parser import parse_voice_text


pytestmark = pytest.mark.asyncio

MID = uuid.UUID(TEST_MERCHANT_ID)

PRODUCT_NAMES = ["白菜", "土豆", "苹果", "猪肉", "西瓜", "豆腐"]

CLOSE_URL = "/api/v1/pos/daily-settlement/{date}/close"
SETTLEMENT_LOCKED_BIZ_CODE = 40901
SETTLEMENT_LOCKED_DETAIL = "该日结已关闭，不可重复关闭"


async def _customer_balance(db_session, name: str) -> Decimal:
    async with db_session() as session:
        return await get_customer_balance(session, MID, name)


async def _receivable_rows(db_session, voice_log_id: str) -> list[CustomerReceivable]:
    async with db_session() as session:
        rows = (
            (
                await session.execute(
                    select(CustomerReceivable).where(
                        CustomerReceivable.merchant_id == MID,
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


# ---------------------------------------------------------------------------
# 缺陷 1：带商品的赊账话术 → credit（方向修复），confirm 落应收
# ---------------------------------------------------------------------------


class TestVoiceCreditWithProduct:
    async def test_credit_with_product_and_amount_confirms_receivable(self, client, db_session):
        """「赵老板赊了3斤白菜，15块」→ credit；confirm 后应收 party=赵老板 15 元。

        缺陷原行为：parsed event_type=purchase（is_credit 被忽略），confirm 落
        进货流水、customer_receivables 0 条 —— 赊销变进货、应收丢失。
        """
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "赵老板赊了3斤白菜，15块"},
        )
        assert resp.status_code == 200, resp.text
        parsed = resp.json()["data"]["parsed"]
        assert parsed is not None
        assert parsed["event_type"] == "credit"
        assert parsed["is_credit"] is True
        assert parsed["is_repay"] is False
        assert parsed["party_name"] == "赵老板"
        assert parsed["total_amount"] == 15.0
        # 商品/数量仅描述性保留（credit 不碰库存，confirm 不走库存链路）
        assert parsed["quantity"] == 3.0
        assert parsed["product"] == "白菜"

        confirm = await client.post(
            "/api/v1/voice/confirm",
            json={"voice_log_id": parsed["voice_log_id"]},
        )
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["data"]["event_type"] == "credit"

        # DB 层：customer_receivables 建了 party=赵老板、amount=15 的应收
        rows = await _receivable_rows(db_session, parsed["voice_log_id"])
        assert len(rows) == 1
        assert rows[0].direction == "charge"
        assert rows[0].amount == Decimal("15.00")
        assert rows[0].customer_name == "赵老板"
        assert await _customer_balance(db_session, "赵老板") == Decimal("15")

    async def test_credit_with_product_without_amount_marks_missing_and_confirm_400(
        self, client, db_session
    ):
        """「张三赊账拿走2斤白菜」→ credit + missing_fields 含 amount；confirm 400 不崩溃。"""
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "张三赊账拿走2斤白菜"},
        )
        assert resp.status_code == 200, resp.text
        parsed = resp.json()["data"]["parsed"]
        assert parsed["event_type"] == "credit"
        assert parsed["is_credit"] is True
        assert parsed["party_name"] == "张三"
        assert parsed["quantity"] == 2.0
        assert "amount" in parsed["missing_fields"]

        # 缺金额走既有缺字段路径：400 引导补全，不落任何账、不崩溃
        confirm = await client.post(
            "/api/v1/voice/confirm",
            json={"voice_log_id": parsed["voice_log_id"]},
        )
        assert confirm.status_code == 400
        assert "金额" in confirm.json()["detail"]
        assert await _customer_balance(db_session, "张三") == Decimal("0")
        rows = await _receivable_rows(db_session, parsed["voice_log_id"])
        assert rows == []

    async def test_regression_credit_directions_and_neutral_phrases(self):
        """回归四连：纯赊账 credit、回款 is_repay、销售 sale、进货 purchase 不回退。"""
        # 「老王赊了20块」→ credit / charge 方向
        r = parse_voice_text("老王赊了20块", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["is_credit"] is True
        assert r["is_repay"] is False
        assert r["party_name"] == "老王"
        assert r["total_amount"] == 20.0

        # 「老王还了20块」→ credit / 回款方向
        r = parse_voice_text("老王还了20块", PRODUCT_NAMES)
        assert r["event_type"] == "credit"
        assert r["is_repay"] is True
        assert r["party_name"] == "老王"
        assert r["total_amount"] == 20.0

        # 「卖白菜100斤200块」→ sale（无赊账关键词不得被拖走）
        r = parse_voice_text("卖白菜100斤200块", PRODUCT_NAMES)
        assert r["event_type"] == "sale"
        assert r["is_credit"] is False
        assert r["total_amount"] == 200.0
        assert r["quantity"] == 100.0

        # 「进了5斤白菜花了10块」→ purchase
        r = parse_voice_text("进了5斤白菜花了10块", PRODUCT_NAMES)
        assert r["event_type"] == "purchase"
        assert r["total_amount"] == 10.0
        assert r["quantity"] == 5.0


# ---------------------------------------------------------------------------
# 缺陷 2：日结 close 幂等 / 并发 —— [200, 409]，永不 500
# ---------------------------------------------------------------------------


class TestDailySettlementCloseConcurrency:
    async def test_close_twice_second_is_409_with_biz_code(self, client, db_session):
        """顺序双 close：[200, 409(biz_code 40901, 文案逐字)]，settlement 恰一行。

        这同时是层①（商户行锁）在 PG 上的语义：并发第二个请求等锁后重读，
        必走此处「已关闭 → 409」分支。
        """
        url = CLOSE_URL.format(date=cst_today().isoformat())
        first = await client.post(url)
        assert first.status_code == 200, first.text
        assert first.json()["data"]["status"] == "closed"

        second = await client.post(url)
        assert second.status_code == 409, second.text
        body = second.json()
        assert body["code"] == SETTLEMENT_LOCKED_BIZ_CODE
        assert body["detail"] == SETTLEMENT_LOCKED_DETAIL

        async with db_session() as session:
            count = await session.scalar(
                select(func.count(DailySettlement.id)).where(
                    DailySettlement.merchant_id == MID,
                    DailySettlement.date == cst_today(),
                )
            )
        assert count == 1

    async def test_close_flush_unique_violation_falls_back_to_409(self, client, db_session):
        """层②兜底：检查通过后、flush 落行前出现并发赢家 → 409 而非 500。

        用 _WinnerBeforeFlushSession 在端点首次 flush 前用同一物理连接提交
        closed 行，确定性复现「并发赢家在竞态窗口内提交」——修复前这里以
        IntegrityError（autoflush）炸成 500。
        """
        from app.database import get_db

        settle_date = cst_today()
        armed: list[bool] = []

        class _WinnerBeforeFlushSession:
            """db 会话代理：首次 flush 前抢先提交并发赢家的 closed settlement。"""

            def __init__(self, real, factory, merchant_id, settle_date):
                self._real = real
                self._factory = factory
                self._merchant_id = merchant_id
                self._settle_date = settle_date

            def __getattr__(self, name):
                return getattr(self._real, name)

            async def flush(self, *args, **kwargs):
                if not armed:
                    armed.append(True)
                    async with self._factory() as winner:
                        winner.add(
                            DailySettlement(
                                merchant_id=self._merchant_id,
                                date=self._settle_date,
                                status="closed",
                                closed_at=utc_now(),
                            )
                        )
                        await winner.commit()
                return await self._real.flush(*args, **kwargs)

        async def sabotaged_get_db():
            async with db_session() as session:
                yield _WinnerBeforeFlushSession(session, db_session, MID, settle_date)

        app = client._transport.app
        app.dependency_overrides[get_db] = sabotaged_get_db
        try:
            resp = await client.post(CLOSE_URL.format(date=settle_date.isoformat()))
        finally:
            app.dependency_overrides.pop(get_db, None)

        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["code"] == SETTLEMENT_LOCKED_BIZ_CODE
        assert body["detail"] == SETTLEMENT_LOCKED_DETAIL

        # 我们的 INSERT 已回滚，只留并发赢家那一行，且状态 closed
        async with db_session() as session:
            rows = (
                (
                    await session.execute(
                        select(DailySettlement).where(
                            DailySettlement.merchant_id == MID,
                            DailySettlement.date == settle_date,
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1
        assert rows[0].status == "closed"

    async def test_close_burst_no_5xx_and_single_row(self, client, db_session):
        """首笔 close 提交后 gather 并发重复 close：无 5xx，settlement 恰一行。

        按 test_concurrency_regression.py 的诚实形态：「首笔写请求已提交 +
        gather 并发放出一批重复请求」（首笔同时预先完成 conftest 的租户绑定，
        避免覆盖依赖自身的并发建租户噪声）。此时并发请求在商户行锁语义下
        等锁重读必走「已关闭 → 409」；无行竞态窗口由上一条 flush 探针用例
        确定性覆盖。任何时序下 500 与重复落行都不允许。
        """
        url = CLOSE_URL.format(date=cst_today().isoformat())
        first = await client.post(url)
        assert first.status_code == 200, first.text

        resps = await asyncio.gather(*[client.post(url) for _ in range(3)])
        for r in resps:
            assert r.status_code < 500, f"unexpected 5xx: {r.status_code} {r.text[:200]}"
            assert r.status_code in (200, 409)

        async with db_session() as session:
            rows = (
                (
                    await session.execute(
                        select(DailySettlement).where(
                            DailySettlement.merchant_id == MID,
                            DailySettlement.date == cst_today(),
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1
        assert rows[0].status == "closed"


# ---------------------------------------------------------------------------
# 缺陷 3：GET /pos/orders 回传 client_id
# ---------------------------------------------------------------------------


class TestOrdersListReturnsClientId:
    async def test_orders_list_items_carry_client_id(self, client, db_session):
        """订单列表项含 client_id（离线单回传原键；无 client_id 回 None）。"""
        from decimal import Decimal

        from app.services.batch import create_batch

        # 开单需要可售库存（create_batch 产 10 斤白菜）
        async with db_session() as session:
            await create_batch(session, MID, 1, "白菜", "qa-client-id-batch", Decimal("10"))
            await session.commit()

        from tests.test_pos_api import _order_payload

        seeded = await client.post("/api/v1/pos/orders", json=_order_payload("qa-client-id-001"))
        assert seeded.status_code == 200, seeded.text

        # 无 client_id 的订单（线下直录）→ client_id 为 None，不报错
        payload = _order_payload("qa-client-id-002")
        payload.pop("client_id")
        bare = await client.post("/api/v1/pos/orders", json=payload)
        assert bare.status_code == 200, bare.text

        resp = await client.get("/api/v1/pos/orders")
        assert resp.status_code == 200, resp.text
        items = resp.json()["data"]
        by_client = {i.get("client_id"): i for i in items if i.get("client_id")}
        assert "qa-client-id-001" in by_client
        assert by_client["qa-client-id-001"]["order_id"] == seeded.json()["data"]["order_id"]
        assert any(i.get("client_id") is None for i in items)

        # 订单落库侧核对：client_id 确实随单存储（可观测性闭环）
        async with db_session() as session:
            order = await session.scalar(
                select(SaleOrder).where(SaleOrder.client_id == "qa-client-id-001")
            )
        assert order is not None
        assert order.merchant_id == MID
