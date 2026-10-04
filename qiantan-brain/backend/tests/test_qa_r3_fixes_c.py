"""QA 第三轮多 Agent 测试修复回归（2026-10-04，Agent C 域：pos/voice/staff/expense）。

三类实测缺陷的本文件回归（日志证据：这三类 500 占本轮全部 38 次 500 的 100%，
均为 IntegrityError 唯一约束冲突未映射）：

  1. X8（P2，28 次，最高频）：POST /api/v1/pos/orders/hold 相同 client_id
     重复/并发提交 → uq_sale_order_client_per_merchant 唯一约束 IntegrityError
     未捕获 → 500（POST /pos/orders 下单同场景已有兜底，hold 此前没有）。
     修复后：幂等预检 + flush 段兜底 —— 重复/并发提交 200 幂等重放既有挂单
     （message 注明「已存在」，duplicate=True）；client_id 被非挂单态订单
     （如已支付单）占用且无挂单可重放时 409(biz_code 40903)。

  2. X9（P2，9 次）：POST /api/v1/voice/confirm 并发重放同一 voice_log →
     InventoryRecord 幂等键 voice:{log.id}（uq_inventory_idempotency_per_merchant）
     / 应收键 voice:{log.id}:* 唯一约束在落账段冲突 → 500（顺序重放幂等一直
     正常，数据恒正确，纯响应问题）。修复后：confirm 三个落账段（expense /
     credit / 库存主路径）commit 段 try/except IntegrityError → rollback →
     重读锚点行 → 已 confirmed 则返回与顺序重放一致的「该记录已记账」幂等
     响应；锚点未确认（真实数据约束错误）原样抛出。

  3. X15（P1）：POST /api/v1/staff name 300 字、POST /api/v1/expenses
     description 300 字此前 200 落库（SQLite 动态类型不拦超长，PG 会 500）。
     修复后：员工姓名 ≤50 字（对齐 catalog 商品名口径）、费用描述 ≤200 字
     （对齐 shares note 的 max_length=200 口径），超限 422，边界值放行，
     必填/空白校验保留。

诚实边界（同 tests/test_concurrency_regression.py / test_qa_voice_credit_pos_20261003.py
模块头，先读再读断言）：测试库是单连接 SQLite（aiosqlite :memory: + StaticPool），
全部请求 session 共享同一条物理连接，SELECT ... FOR UPDATE 被静默忽略，事务无法
真正重叠；多个事件循环线程（ThreadPoolExecutor）会撞 aiosqlite 的单 loop 绑定，
无法在本 harness 使用。因此并发场景一律按既有「首笔写请求已提交 + gather 并发
重复请求」的诚实形态覆盖；真正的事务竞态输者路径用定向注入确定性复现
（hold：flush 前预检查落空 + INSERT 撞唯一约束，同
test_pos_order_client_id_unique_race_loser_returns_existing；voice confirm：
状态检查通过后、commit 前并发赢家抢先入账 —— _WinnerBeforeCommitSession 探针，
同该文件的 _WinnerBeforeFlushSession 模式）。任何时序下 500 都不允许出现。
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_today, utc_now
from app.models.inventory import InventoryRecord
from app.models.pos import SaleOrder
from app.models.staff import StaffMember
from app.models.voice import VoiceLog
from app.services.batch import create_batch


pytestmark = pytest.mark.asyncio

MID = uuid.UUID(TEST_MERCHANT_ID)

HOLD_URL = "/api/v1/pos/orders/hold"
STAFF_URL = "/api/v1/staff"
EXPENSE_URL = "/api/v1/expenses"
VOICE_CONFIRM_URL = "/api/v1/voice/confirm"

STATE_CONFLICT_BIZ_CODE = 40903


def _hold_payload(client_id: str, quantity: float = 2.0) -> dict:
    return {
        "client_id": client_id,
        "items": [{"product_id": 1, "quantity": quantity, "unit": "斤", "unit_price": 3.5}],
    }


async def _seed_stock(db_session, quantity: float = 10) -> None:
    """给 resume（取单扣库存）准备可售批次。"""
    async with db_session() as session:
        await create_batch(
            session,
            MID,
            1,
            "白菜",
            "qa-r3c-" + uuid.uuid4().hex[:8],
            Decimal(str(quantity)),
        )
        await session.commit()


async def _sale_orders_for(db_session, client_id: str) -> list[SaleOrder]:
    async with db_session() as session:
        rows = (
            (
                await session.execute(
                    select(SaleOrder).where(
                        SaleOrder.merchant_id == MID,
                        SaleOrder.client_id == client_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


# ---------------------------------------------------------------------------
# 缺陷 1（X8）：挂单重复 client_id → 幂等重放既有挂单，不再 500
# ---------------------------------------------------------------------------


class TestHoldDuplicateClientId:
    async def test_hold_same_client_id_twice_returns_same_order(self, client, db_session):
        """顺序重复提交同 client_id：[200, 200] 同一单，第二次 message 注明已存在。"""
        cid = "hold-dup-seq-" + uuid.uuid4().hex[:8]
        first = await client.post(HOLD_URL, json=_hold_payload(cid))
        assert first.status_code == 200, first.text
        assert first.json()["data"]["status"] == "held"

        second = await client.post(HOLD_URL, json=_hold_payload(cid))
        assert second.status_code == 200, second.text
        body = second.json()
        assert body["data"]["order_id"] == first.json()["data"]["order_id"]
        assert body["data"]["duplicate"] is True
        assert "已存在" in body["message"]

        orders = await _sale_orders_for(db_session, cid)
        assert len(orders) == 1
        assert orders[0].status == "held"

    async def test_hold_duplicate_burst_no_5xx_single_order(self, client, db_session):
        """首笔挂单提交后 gather 并发重复提交：无 5xx，全部指向同一单，恰 1 条挂单。

        按 test_concurrency_regression.py 的诚实形态（首笔已提交 + gather 并发
        重复请求）：重复请求在幂等预检处重放既有挂单，任何时序下不允许 500。
        """
        cid = "hold-dup-burst-" + uuid.uuid4().hex[:8]
        first = await client.post(HOLD_URL, json=_hold_payload(cid))
        assert first.status_code == 200, first.text
        winner_order_id = first.json()["data"]["order_id"]

        resps = await asyncio.gather(
            *[client.post(HOLD_URL, json=_hold_payload(cid)) for _ in range(3)]
        )
        for r in resps:
            assert r.status_code < 500, f"unexpected 5xx: {r.status_code} {r.text[:200]}"
            assert r.status_code == 200, r.text
            assert r.json()["data"]["order_id"] == winner_order_id

        orders = await _sale_orders_for(db_session, cid)
        assert len(orders) == 1
        assert orders[0].status == "held"

    async def test_hold_flush_race_loser_returns_existing_held(
        self, client, db_session, monkeypatch
    ):
        """真时序竞态输者（X8 核心兜底）：预检查落空 + flush 撞唯一约束 → 幂等重放。

        单连接 harness 无法让两事务真实重叠（模块 docstring），按生产时序做
        定向注入：scalar 仅对 SaleOrder 预检查语句放空一次（模拟赢家尚未提交）；
        flush 仅在刷入目标 SaleOrder 时抛一次 IntegrityError（模拟
        uq_sale_order_client_per_merchant 在 INSERT 触发）。修复前这里 500，
        修复后回滚重查按幂等重放返回赢家的既有挂单。
        """
        cid = "hold-race-" + uuid.uuid4().hex[:8]
        winner_id = uuid.uuid4()
        async with db_session() as s:
            s.add(
                SaleOrder(
                    id=winner_id,
                    merchant_id=MID,
                    order_no="HOLD-RACE-" + uuid.uuid4().hex[:10],
                    status="held",
                    client_id=cid,
                    total_amount=Decimal("7"),
                    held_at=utc_now(),
                )
            )
            await s.commit()

        real_scalar, real_flush = AsyncSession.scalar, AsyncSession.flush
        fired = {"scalar": False, "flush": False}

        async def racy_scalar(self, statement, *a, **k):
            entity = None
            try:
                entity = statement.column_descriptions[0]["entity"]
            except Exception:
                pass
            if entity is SaleOrder and not fired["scalar"]:
                fired["scalar"] = True  # 模拟赢家此刻尚未提交，幂等预检落空
                return None
            return await real_scalar(self, statement, *a, **k)

        async def racy_flush(self, *a, **k):
            target = any(
                isinstance(o, SaleOrder) and getattr(o, "client_id", None) == cid
                for o in list(self.new)
            )
            if target and not fired["flush"]:
                fired["flush"] = True  # 模拟唯一约束在 INSERT（flush）时触发
                raise IntegrityError(
                    "INSERT INTO sale_orders ...",
                    None,
                    Exception(
                        "UNIQUE constraint failed: sale_orders.merchant_id, sale_orders.client_id"
                    ),
                )
            return await real_flush(self, *a, **k)

        monkeypatch.setattr(AsyncSession, "scalar", racy_scalar)
        monkeypatch.setattr(AsyncSession, "flush", racy_flush)

        resp = await client.post(HOLD_URL, json=_hold_payload(cid))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["data"]["order_id"] == str(winner_id)
        assert data["data"]["duplicate"] is True
        assert "已存在" in data["message"]
        assert fired == {"scalar": True, "flush": True}

        orders = await _sale_orders_for(db_session, cid)
        assert len(orders) == 1
        assert orders[0].id == winner_id
        assert orders[0].status == "held"

    async def test_hold_resume_paid_flow_regression_and_rehold_conflict(self, client, db_session):
        """回归：hold → resume → paid 正常流转；同一 client_id 再挂单 → 409(40903)。

        取单支付后该 client_id 被非挂单态订单占用：再挂单在 flush 处撞唯一约束
        （真实 SQLite 约束，非注入），回滚后无挂单可重放 → 409 状态冲突，
        已支付订单不受影响。
        """
        await _seed_stock(db_session, quantity=10)
        cid = "hold-resume-paid-" + uuid.uuid4().hex[:8]
        hold = await client.post(HOLD_URL, json=_hold_payload(cid))
        assert hold.status_code == 200, hold.text
        order_id = hold.json()["data"]["order_id"]

        resume = await client.post(
            f"/api/v1/pos/orders/{order_id}/resume", json={"payment_method": "cash"}
        )
        assert resume.status_code == 200, resume.text
        assert resume.json()["data"]["status"] == "paid"

        rehold = await client.post(HOLD_URL, json=_hold_payload(cid))
        assert rehold.status_code == 409, rehold.text
        assert rehold.json()["code"] == STATE_CONFLICT_BIZ_CODE

        orders = await _sale_orders_for(db_session, cid)
        assert len(orders) == 1
        assert orders[0].status == "paid"


# ---------------------------------------------------------------------------
# 缺陷 2（X9）：voice confirm 并发碰撞 → 幂等响应，不再 500
# ---------------------------------------------------------------------------


class _WinnerBeforeCommitSession:
    """db 会话代理：首次 commit 前用同一物理连接抢先提交并发赢家的入账结果。

    复现 X9 竞态：幽灵重放请求已通过 status 检查（读到赢家提交前的 parsed
    状态），其 commit 因 InventoryRecord 幂等键 voice:{log.id} 已被赢家占用而
    唯一约束冲突 —— 探针在真实 commit 之前提交赢家（锚点 confirmed + 入账流水）
    并抛 IntegrityError，确定性复现「commit 段唯一约束冲突」窗口
    （模式同 test_concurrency_regression._WinnerBeforeFlushSession）。
    """

    def __init__(self, real, factory, log_id: uuid.UUID):
        self._real = real
        self._factory = factory
        self._log_id = log_id
        self.armed = True

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def commit(self, *args, **kwargs):
        if self.armed:
            self.armed = False
            async with self._factory() as winner:
                log_row = await winner.get(VoiceLog, self._log_id)
                log_row.status = "confirmed"
                winner.add(
                    InventoryRecord(
                        merchant_id=MID,
                        product_id=1,
                        quantity=Decimal("50"),
                        unit="斤",
                        event_type="purchase",
                        event_time=utc_now(),
                        source="voice",
                        voice_log_id=self._log_id,
                        idempotency_key=f"voice:{self._log_id}",
                    )
                )
                await winner.commit()
            raise IntegrityError(
                "INSERT INTO inventory_records ...",
                None,
                Exception(
                    "UNIQUE constraint failed: inventory_records.merchant_id, "
                    "inventory_records.idempotency_key"
                ),
            )
        return await self._real.commit(*args, **kwargs)


class TestVoiceConfirmCollision:
    async def test_confirm_sequential_replay_idempotent_regression(self, client, db_session):
        """顺序重放幂等回归（X9 基线，修复前后都必须绿）：[记账成功, 已记账]。"""
        parse = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "进了白菜50斤，三毛钱一斤"},
        )
        assert parse.status_code == 200, parse.text
        voice_log_id = parse.json()["data"]["parsed"]["voice_log_id"]

        first = await client.post(VOICE_CONFIRM_URL, json={"voice_log_id": voice_log_id})
        assert first.status_code == 200, first.text
        assert first.json()["data"]["event_type"] == "purchase"

        replay = await client.post(VOICE_CONFIRM_URL, json={"voice_log_id": voice_log_id})
        assert replay.status_code == 200, replay.text
        assert replay.json()["message"] == "该记录已记账，无需重复确认"
        assert replay.json()["data"]["idempotent"] is True

        async with db_session() as session:
            count = await session.scalar(
                select(func.count(InventoryRecord.id)).where(
                    InventoryRecord.voice_log_id == uuid.UUID(voice_log_id)
                )
            )
        assert count == 1

    async def test_confirm_commit_collision_returns_idempotent_replay(self, client, db_session):
        """并发碰撞（X9 兜底）：commit 段唯一约束冲突 → 200 幂等响应，恰 1 条流水。

        幽灵请求带着「赢家提交前的旧状态视角」通过 status 检查，其 commit 撞
        赢家已入账的幂等键。修复前 IntegrityError 直接 500；修复后回滚重读
        锚点行，返回与顺序重放一致的「该记录已记账」响应，且账本仍只有赢家
        那一条流水（不吞异常假成功——赢家数据为准）。
        """
        parse = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "进了白菜50斤，三毛钱一斤"},
        )
        assert parse.status_code == 200, parse.text
        voice_log_id = parse.json()["data"]["parsed"]["voice_log_id"]
        log_id = uuid.UUID(voice_log_id)

        from app.database import get_db

        async def sabotaged_get_db():
            async with db_session() as session:
                yield _WinnerBeforeCommitSession(session, db_session, log_id)

        app = client._transport.app
        app.dependency_overrides[get_db] = sabotaged_get_db
        try:
            ghost = await client.post(VOICE_CONFIRM_URL, json={"voice_log_id": voice_log_id})
        finally:
            app.dependency_overrides.pop(get_db, None)

        assert ghost.status_code == 200, ghost.text
        body = ghost.json()
        assert body["message"] == "该记录已记账，无需重复确认"
        assert body["data"]["idempotent"] is True
        assert body["data"]["voice_log_id"] == voice_log_id
        assert body["data"]["event_type"] == "purchase"
        assert body["data"]["total_amount"] == 15.0

        # 账本恰好赢家那一条：幂等键 voice:{log.id}、数量 50，锚点已 confirmed
        async with db_session() as session:
            records = (
                (
                    await session.execute(
                        select(InventoryRecord).where(InventoryRecord.voice_log_id == log_id)
                    )
                )
                .scalars()
                .all()
            )
            log_row = await session.get(VoiceLog, log_id)
        assert len(records) == 1
        assert records[0].idempotency_key == f"voice:{voice_log_id}"
        assert records[0].quantity == Decimal("50")
        assert log_row is not None and log_row.status == "confirmed"


# ---------------------------------------------------------------------------
# 缺陷 3（X15）：员工姓名 ≤50 字 / 费用描述 ≤200 字
# ---------------------------------------------------------------------------


class TestStaffNameLengthLimit:
    async def test_create_staff_name_over_50_rejected_50_ok(self, client, db_session):
        """创建：name 300 字 → 422（此前 200 落库）；恰 50 字 → 200。"""
        over = await client.post(
            STAFF_URL,
            json={"name": "长" * 300, "role": "cashier", "pin_code": "1234"},
        )
        assert over.status_code == 422, over.text
        assert "50" in over.json()["detail"]

        boundary = await client.post(
            STAFF_URL,
            json={"name": "短" * 50, "role": "cashier", "pin_code": "1234"},
        )
        assert boundary.status_code == 200, boundary.text
        assert boundary.json()["data"]["name"] == "短" * 50

        async with db_session() as session:
            rows = (
                (
                    await session.execute(
                        select(StaffMember).where(
                            StaffMember.merchant_id == MID,
                            StaffMember.name == "长" * 300,
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert rows == []

    async def test_update_staff_name_over_50_rejected(self, client, db_session):
        """更新路径同款上限：改名 300 字 → 422，原名不受影响；50 字 → 200。"""
        created = await client.post(
            STAFF_URL,
            json={"name": "张三", "role": "cashier", "pin_code": "1234"},
        )
        assert created.status_code == 200, created.text
        staff_id = created.json()["data"]["staff_id"]

        over = await client.put(f"{STAFF_URL}/{staff_id}", json={"name": "长" * 300})
        assert over.status_code == 422, over.text

        async with db_session() as session:
            row = await session.get(StaffMember, uuid.UUID(staff_id))
        assert row.name == "张三"

        ok = await client.put(f"{STAFF_URL}/{staff_id}", json={"name": "李" * 50})
        assert ok.status_code == 200, ok.text
        assert ok.json()["data"]["name"] == "李" * 50


class TestExpenseDescriptionLengthLimit:
    async def test_create_expense_description_over_200_rejected_200_ok(self, client, db_session):
        """创建：description 300 字 → 422（此前 200 落库）；恰 200 字 → 200。"""
        payload = {
            "category": "rent",
            "amount": 100,
            "expense_date": cst_today().isoformat(),
        }
        over = await client.post(EXPENSE_URL, json={**payload, "description": "租" * 300})
        assert over.status_code == 422, over.text
        assert "200" in over.json()["detail"]

        boundary = await client.post(EXPENSE_URL, json={**payload, "description": "租" * 200})
        assert boundary.status_code == 200, boundary.text

        async with db_session() as session:
            from app.models.expense import Expense

            rows = (
                (
                    await session.execute(
                        select(Expense).where(
                            Expense.merchant_id == MID,
                            Expense.expense_date == cst_today(),
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1
        assert rows[0].description == "租" * 200
