"""QA R3 修复验证 A 组（2026-10-04 多 Agent 测试）— food_safety / operations / edge。

对应对抗实测缺陷的回归覆盖：

X1（P1）食安批次五端点无角色权限：
   cashier（仅 credit_sale/order_refund）此前可 lock/unlock/recall/destroy/inspect
   任意批次 —— 锁定后摊位 POS 直接停售该批次。修复后：
   - lock/unlock    → require_permission("batch_lock")   （owner 独有）
   - recall/destroy → require_permission("batch_destroy")（owner 独有）
   - inspect        → require_permission("record_waste") （owner/manager/stocker）
   读端点（batches/trace/daily-checklist/affected-orders）与消费者扫码
   /trace/{code} 维持原状，不在本缺陷范围。

X11（P2）ops 四导出无权限：sales/inventory/waste/accounts 统一挂
   require_permission("export_data")（owner/manager）—— 此前 cashier 可导出
   营收与供应商应付/客户应收账款。

X12（P2）edge/ingest 无凭证无校验：普通商户 token + 垃圾 payload 此前
   200 accepted 并落 edge_event。修复：body 收紧为 EdgeIngestRequest
   （类型/长度约束 + extra=forbid）→ 垃圾 payload 422。
   凭证体系说明：设备密钥存于 ApiKey 表（租户维度 SHA-256 哈希），Device 表
   本身无凭证字段，商户 Bearer Token 链路无法要求设备密钥 —— 设备级鉴权已由
   /ingest/device 的 DeviceAuth（X-Api-Key + 防重放 + scope）覆盖；商户级
   /ingest 的设备绑定密钥体系缺失，建议后续补（见修复 findings）。
"""

from __future__ import annotations

import sys
import uuid
from decimal import Decimal
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from sqlalchemy import func, select
from tests.conftest import TEST_MERCHANT_ID

from app.models.edge_event import EdgeEvent
from app.models.staff import StaffMember
from app.services.batch import create_batch, lock_batch, recall_batch


pytestmark = pytest.mark.asyncio


async def _create_staff(db_session, role="cashier", pin_code="1234") -> str:
    """Seed 员工并返回 staff_id（client fixture 用 X-Staff-Id 模拟员工身份）。"""
    async with db_session() as session:
        s = StaffMember(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name=f"员工-R3-{role}",
            role=role,
            is_active=True,
            pin_code=pin_code,
        )
        session.add(s)
        await session.commit()
        await session.refresh(s)
        return str(s.id)


async def _seed_batch(db_session, label: str | None = None) -> uuid.UUID:
    """Seed 一个可售批次（复用 test_food_safety_state_machine 同款建批链路）。"""
    async with db_session() as session:
        batch = await create_batch(
            session,
            uuid.UUID(TEST_MERCHANT_ID),
            1,
            "白菜",
            label or f"r3-foodsafe-{uuid.uuid4().hex[:6]}",
            Decimal("10"),
        )
        await session.commit()
        await session.refresh(batch)
        return batch.id


# ═══════════════════════════════════════════════════════════════════
# X1：食安批次五端点权限
# ═══════════════════════════════════════════════════════════════════


class TestBatchEndpointsPermission:
    async def test_cashier_cannot_lock(self, client, db_session):
        """cashier 锁批次 → 403（此前 200，锁完 POS 停售）。"""
        sid = await _create_staff(db_session, "cashier")
        bid = await _seed_batch(db_session)
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/lock",
            json={"reason": "收银员越权锁批"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_unlock(self, client, db_session):
        """cashier 解锁已锁批次 → 403（解锁会让不合格批次恢复销售）。"""
        sid = await _create_staff(db_session, "cashier")
        bid = await _seed_batch(db_session)
        async with db_session() as session:
            await lock_batch(session, bid, uuid.UUID(TEST_MERCHANT_ID), "快检不合格", "merchant")
            await session.commit()
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/unlock", headers={"X-Staff-Id": sid}
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_recall(self, client, db_session):
        """cashier 召回已锁批次 → 403。"""
        sid = await _create_staff(db_session, "cashier")
        bid = await _seed_batch(db_session)
        async with db_session() as session:
            await lock_batch(session, bid, uuid.UUID(TEST_MERCHANT_ID), "快检不合格", "merchant")
            await session.commit()
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/recall",
            json={"reason": "越权召回"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_destroy(self, client, db_session):
        """cashier 销毁已召回批次 → 403（销毁不可逆并写报损）。"""
        sid = await _create_staff(db_session, "cashier")
        bid = await _seed_batch(db_session)
        mid = uuid.UUID(TEST_MERCHANT_ID)
        async with db_session() as session:
            await lock_batch(session, bid, mid, "快检不合格", "merchant")
            await recall_batch(session, bid, mid, "食品安全召回")
            await session.commit()
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/destroy",
            json={"reason": "越权销毁"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_inspect(self, client, db_session):
        """cashier 改写批次快检结论 → 403（此前 200 可伪造 pass）。"""
        sid = await _create_staff(db_session, "cashier")
        bid = await _seed_batch(db_session)
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/inspect",
            json={"result": "pass"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_owner_full_lifecycle_200(self, client, db_session):
        """owner 正常链路不被误伤：lock → unlock → inspect → recall → destroy 全 200。"""
        mid = uuid.UUID(TEST_MERCHANT_ID)

        # lock / unlock
        bid = await _seed_batch(db_session, "r3-owner-lock")
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/lock", json={"reason": "快检不合格"}
        )
        assert res.status_code == 200, res.text
        res = await client.post(f"/api/v1/food-safety/batches/{bid}/unlock")
        assert res.status_code == 200, res.text

        # inspect（可售批次即可记录快检）
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/inspect", json={"result": "pass"}
        )
        assert res.status_code == 200, res.text

        # recall / destroy（须先锁定）
        bid2 = await _seed_batch(db_session, "r3-owner-recall")
        async with db_session() as session:
            await lock_batch(session, bid2, mid, "快检不合格", "merchant")
            await session.commit()
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid2}/recall", json={"reason": "食品安全召回"}
        )
        assert res.status_code == 200, res.text
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid2}/destroy", json={"reason": "不合格销毁"}
        )
        assert res.status_code == 200, res.text

    async def test_manager_can_inspect_but_not_lock(self, client, db_session):
        """manager 有 record_waste → inspect 200；无 batch_lock → lock 403。"""
        sid = await _create_staff(db_session, "manager")
        bid = await _seed_batch(db_session)
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/inspect",
            json={"result": "fail"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 200, res.text
        res = await client.post(
            f"/api/v1/food-safety/batches/{bid}/lock",
            json={"reason": "越权"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_read_endpoints_stay_open_to_owner(self, client):
        """读端点不挂写权限（回归）：batches / daily-checklist 维持 200。"""
        res = await client.get("/api/v1/food-safety/batches")
        assert res.status_code == 200, res.text
        res = await client.get("/api/v1/food-safety/daily-checklist")
        assert res.status_code == 200, res.text


# ═══════════════════════════════════════════════════════════════════
# X11：ops 四导出权限
# ═══════════════════════════════════════════════════════════════════


EXPORT_PATHS = [
    "/api/v1/ops/export/sales?start_date=2026-01-01&end_date=2026-01-31",
    "/api/v1/ops/export/inventory",
    "/api/v1/ops/export/waste?start_date=2026-01-01&end_date=2026-01-31",
    "/api/v1/ops/export/accounts",
]


class TestOpsExportPermission:
    async def test_cashier_cannot_export_any(self, client, db_session):
        """cashier 调四个导出 → 全 403（此前 200 泄营收/成本/账款）。"""
        sid = await _create_staff(db_session, "cashier")
        for path in EXPORT_PATHS:
            res = await client.get(path, headers={"X-Staff-Id": sid})
            assert res.status_code == 403, f"{path} → {res.status_code}: {res.text}"

    async def test_owner_can_export_all(self, client):
        """owner 四导出全 200（正常功能不被误伤）。"""
        for path in EXPORT_PATHS:
            res = await client.get(path)
            assert res.status_code == 200, f"{path} → {res.status_code}: {res.text}"
            assert res.json()["code"] == 0

    async def test_manager_can_export_all(self, client, db_session):
        """manager 有 export_data → 200（权限矩阵正向验证）。"""
        sid = await _create_staff(db_session, "manager")
        for path in EXPORT_PATHS:
            res = await client.get(path, headers={"X-Staff-Id": sid})
            assert res.status_code == 200, f"{path} → {res.status_code}: {res.text}"


# ═══════════════════════════════════════════════════════════════════
# X12：edge/ingest schema 校验
# ═══════════════════════════════════════════════════════════════════


class TestEdgeIngestValidation:
    async def test_garbage_types_rejected_422(self, client, db_session):
        """类型垃圾（detections 非数组 / weight_g 非数值）→ 422 且不落库。"""
        res = await client.post(
            "/api/v1/edge/ingest",
            json={"detections": "tomato", "weight_g": "abc", "event_type": 123},
        )
        assert res.status_code == 422, res.text
        async with db_session() as session:
            count = (await session.execute(select(func.count(EdgeEvent.id)))).scalar()
            assert count == 0, "垃圾 payload 不得落 edge_events"

    async def test_unknown_fields_rejected_422(self, client, db_session):
        """未知字段（extra=forbid）→ 422。"""
        res = await client.post(
            "/api/v1/edge/ingest",
            json={"totally_unknown": "junk", "another": 1},
        )
        assert res.status_code == 422, res.text

    async def test_oversize_event_id_rejected_422(self, client, db_session):
        """event_id 超过列宽 64 → 422（此前静默入库，PG 会炸）。"""
        res = await client.post(
            "/api/v1/edge/ingest",
            json={"event_id": "x" * 65, "detections": []},
        )
        assert res.status_code == 422, res.text

    async def test_valid_payload_still_accepted(self, client):
        """正常上报路径回归：与 test_edge_auth 同款 payload → 200 accepted。"""
        res = await client.post(
            "/api/v1/edge/ingest",
            json={"detections": ["tomato"], "weight_g": 250},
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["accepted"] is True
        assert data["detection_count"] == 1
        assert data["weight_g"] == 250

    async def test_body_merchant_id_mismatch_still_403(self, client):
        """既有契约回归：body merchant_id 与 token 商户不符 → 403。"""
        res = await client.post(
            "/api/v1/edge/ingest",
            json={
                "merchant_id": str(uuid.uuid4()),
                "detections": [],
            },
        )
        assert res.status_code == 403, res.text

    async def test_event_id_type_garbage_rejected_422(self, client):
        """event_id 传数字（应为字符串）→ 422。"""
        res = await client.post(
            "/api/v1/edge/ingest",
            json={"event_id": 12345, "detections": []},
        )
        assert res.status_code == 422, res.text
