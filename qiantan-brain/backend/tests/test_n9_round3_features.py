"""N9 第三轮 · G1 / G2 / G3 后端功能回归测试（A12b）。

覆盖：
- G1 供应商证照结构化：合法/非法 type 422、非法日期 422、非数组 422、
  历史自由文本兼容读取不 500、30/7/0 天分档边界、days 窗口、租户隔离、
  cashier 无 view_profit → 403、证照号 XSS 净化、CST 业务日（cst_today）。
- G2 历史进价行情：纯读断言（不产生 InventoryRecord / 金额流水 / 采购明细）、
  空数据 / 全零、SKU×供应商交叉、CST 跨日边界、分页 clamp、租户隔离、
  sku_id 过滤、区间校验、无 N+1（SELECT 查询计数不随记录数增长）。
- G3 称重计价码：barcode 精确匹配 + 租户隔离、不存在返回空、
  POS 服务端重算金额（伪造计价码金额位 / 单价位被忽略）。

全部走现有 fixtures（内存 SQLite + dependency override），不触碰 qiantan_dev.db。
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import event, func, select
from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_day_bounds_utc, cst_today
from app.models.catalog import ProductSKU, Supplier
from app.models.inventory import InventoryRecord
from app.models.pos import SaleOrder
from app.models.purchase import PurchaseItem
from app.schemas.certificates import CERTIFICATE_TYPES
from app.services.batch import create_batch


MERCHANT = uuid.UUID(TEST_MERCHANT_ID)
OTHER = uuid.UUID("00000000-0000-0000-0000-000000000999")

SUPPLIERS = "/api/v1/catalog/suppliers"
SKUS = "/api/v1/catalog/skus"
EXPIRING = "/api/v1/insights/expiring-certificates"
TREND = "/api/v1/reports/purchase-price-trend"
POS_ORDERS = "/api/v1/pos/orders"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _iso(d: date) -> str:
    return d.isoformat()


def _cert(cert_type="business_license", no="NO-001", *, expires=None, issued=None, note=None):
    """构造一张证照（契约字段固定，不得改名）。"""
    return {
        "type": cert_type,
        "no": no,
        "issued_at": issued,
        "expires_at": expires,
        "note": note,
    }


async def _create_supplier(client, name="老王蔬菜"):
    r = await client.post(SUPPLIERS, json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["data"]["supplier_id"]


async def _put_certs(client, supplier_id, certs):
    return await client.put(f"{SUPPLIERS}/{supplier_id}", json={"certificates": certs})


async def _seed_catalog(db_session, merchant_id=MERCHANT, n_sku=1, n_sup=1):
    """批量造 SKU / 供应商（名称各异，避开 uq_active_sku_name_per_merchant）。"""
    sku_ids = [uuid.uuid4() for _ in range(n_sku)]
    sup_ids = [uuid.uuid4() for _ in range(n_sup)]
    async with db_session() as s:
        for i, sid in enumerate(sku_ids):
            s.add(ProductSKU(id=sid, merchant_id=merchant_id, name=f"SKU-{i}", canonical_unit="斤"))
        for i, sid in enumerate(sup_ids):
            s.add(Supplier(id=sid, merchant_id=merchant_id, name=f"供应商-{i}"))
        await s.commit()
    return sku_ids, sup_ids


def _pi(
    merchant_id,
    sku_id,
    supplier_id,
    unit_cost,
    purchased_at,
    *,
    qty=Decimal("10"),
    status="purchased",
):
    """一条采购明细（不建 purchase_lists 父行：SQLite 内存库不强制外键，
    但 list_id 列 NOT NULL 必须给值）。"""
    return PurchaseItem(
        id=uuid.uuid4(),
        list_id=uuid.uuid4(),
        merchant_id=merchant_id,
        sku_id=sku_id,
        supplier_id=supplier_id,
        product_id=1,
        actual_qty=qty,
        accepted_qty=qty,
        unit="斤",
        actual_unit_cost=unit_cost,
        status=status,
        purchased_at=purchased_at,
        created_at=purchased_at,
    )


def _day_ts(day: date, *, hours=1, minutes=0):
    """CST 业务日 day 内某时刻的 naive UTC（供 purchased_at 落库）。"""
    return cst_day_bounds_utc(day)[0] + timedelta(hours=hours, minutes=minutes)


# ===========================================================================
# G1 · 供应商证照结构化台账 + 到期红条
# ===========================================================================


async def test_g1_all_valid_types_roundtrip_and_get_returns_array(client):
    sid = await _create_supplier(client)
    today = cst_today()
    certs = [
        _cert(t, no=f"NO-{t}", expires=_iso(today + timedelta(days=20)))
        for t in CERTIFICATE_TYPES
    ]
    r = await _put_certs(client, sid, certs)
    assert r.status_code == 200, r.text

    got = (await client.get(f"{SUPPLIERS}/{sid}")).json()["data"]["certificates"]
    assert isinstance(got, list) and len(got) == len(CERTIFICATE_TYPES)
    for item in got:
        assert set(item) == {"type", "no", "issued_at", "expires_at", "note"}
        assert item["type"] in CERTIFICATE_TYPES
        assert item["expires_at"] == _iso(today + timedelta(days=20))


async def test_g1_invalid_type_422(client):
    sid = await _create_supplier(client)
    r = await _put_certs(client, sid, [_cert("not_a_license")])
    assert r.status_code == 422


async def test_g1_invalid_date_422(client):
    sid = await _create_supplier(client)
    bad = _cert()
    bad["expires_at"] = "2026-13-40"
    r = await _put_certs(client, sid, [bad])
    assert r.status_code == 422


async def test_g1_non_array_422(client):
    sid = await _create_supplier(client)
    r = await _put_certs(client, sid, "营业执照自由文本")
    assert r.status_code == 422


async def test_g1_history_free_text_compat_no_500(client, db_session):
    """历史 sa.Text 自由文本：GET / PUT 读取均不 500，解析为 []（诚实口径）。"""
    sid = uuid.uuid4()
    async with db_session() as s:
        s.add(
            Supplier(
                id=sid,
                merchant_id=MERCHANT,
                name="老供应商",
                certificates="营业执照已核验（历史自由文本）",
            )
        )
        await s.commit()
    r = await client.get(f"{SUPPLIERS}/{sid}")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["certificates"] == []
    # 到期端点读同一行也不 500
    r2 = await client.get(EXPIRING)
    assert r2.status_code == 200, r2.text


async def test_g1_certificate_no_and_note_xss_sanitized(client):
    sid = await _create_supplier(client)
    payload = _cert(no="<script>alert(1)</script>NO-9", note="<img src=x onerror=1>")
    payload["expires_at"] = _iso(cst_today() + timedelta(days=10))
    r = await _put_certs(client, sid, [payload])
    assert r.status_code == 200, r.text
    got = (await client.get(f"{SUPPLIERS}/{sid}")).json()["data"]["certificates"][0]
    for field in ("no", "note"):
        text = got[field] or ""
        # 净化口径 = 剥 <> " ' ` 与零宽/双向控制字符：标签无法闭合即不构成
        # 存储型 XSS；普通词（如 script）残留不是漏洞，故只断言尖括号被剥。
        assert "<" not in text and ">" not in text
        assert "<script>" not in text


async def test_g1_expiring_level_boundaries_30_7_0(client):
    """30 / 8 / 7 / 0 / -1 / -10 天分档；31 天超出 30 天窗口不返回。"""
    sid = await _create_supplier(client)
    today = cst_today()
    specs = [
        (31, None),       # 窗口外
        (30, "warn"),
        (8, "warn"),
        (7, "danger"),
        (0, "danger"),    # 今天到期仍属 danger（未过期）
        (-1, "expired"),
        (-10, "expired"),
    ]
    certs = [
        _cert("health_cert", no=f"NO-{i}", expires=_iso(today + timedelta(days=d)))
        for i, (d, _) in enumerate(specs)
    ]
    assert (await _put_certs(client, sid, certs)).status_code == 200
    r = await client.get(EXPIRING, params={"days": 30})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == sum(1 for _, lv in specs if lv is not None)
    for it in data["items"]:
        assert set(it) == {
            "supplier_id", "supplier_name", "type", "expires_at", "days_left", "level"
        }
        assert it["supplier_id"] == sid
        assert it["level"] in {"warn", "danger", "expired"}
    actual = {(it["days_left"], it["level"]) for it in data["items"]}
    assert actual == {(d, lv) for d, lv in specs if lv is not None}


async def test_g1_expiring_empty_and_days_window(client):
    r = await client.get(EXPIRING)
    assert r.status_code == 200
    assert r.json()["data"] == {"total": 0, "items": []}

    sid = await _create_supplier(client)
    today = cst_today()
    certs = [
        _cert("health_cert", "A", expires=_iso(today + timedelta(days=20))),
        _cert("health_cert", "B", expires=_iso(today + timedelta(days=5))),
        _cert("health_cert", "C", expires=_iso(today - timedelta(days=3))),
    ]
    assert (await _put_certs(client, sid, certs)).status_code == 200
    data = (await client.get(EXPIRING, params={"days": 7})).json()["data"]
    assert data["total"] == 2
    assert {it["level"] for it in data["items"]} == {"danger", "expired"}


async def test_g1_expiring_tenant_isolation(client, db_session):
    today = cst_today()
    own_sid, other_sid = uuid.uuid4(), uuid.uuid4()
    certs_json = json.dumps(
        [_cert("health_cert", "X", expires=_iso(today + timedelta(days=3)))],
        ensure_ascii=False,
    )
    async with db_session() as s:
        s.add(Supplier(id=own_sid, merchant_id=MERCHANT, name="自家", certificates=certs_json))
        s.add(Supplier(id=other_sid, merchant_id=OTHER, name="别家", certificates=certs_json))
        await s.commit()
    data = (await client.get(EXPIRING)).json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["supplier_id"] == str(own_sid)
    assert all(it["supplier_id"] != str(other_sid) for it in data["items"])


async def test_g1_expiring_cashier_without_view_profit_403(client):
    denied = await client.get(EXPIRING, headers={"X-Test-Token-Role": "cashier"})
    assert denied.status_code == 403
    allowed = await client.get(EXPIRING)  # 默认 owner
    assert allowed.status_code == 200


async def test_g1_expiring_uses_cst_today(client, monkeypatch):
    """钉住端点走 core/timezone.cst_today（CST 业务日），不裸用 date.today()。"""
    import app.routers.insights as insights_mod

    fixed = date(2026, 6, 15)
    monkeypatch.setattr(insights_mod, "cst_today", lambda: fixed)
    sid = await _create_supplier(client)
    certs = [_cert("health_cert", "A", expires="2026-06-22")]  # 固定日 +7 → danger
    assert (await _put_certs(client, sid, certs)).status_code == 200
    data = (await client.get(EXPIRING)).json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["days_left"] == 7
    assert data["items"][0]["level"] == "danger"


# ===========================================================================
# G2 · 历史进价行情趋势（纯读）
# ===========================================================================


async def test_g2_empty_structure(client):
    r = await client.get(TREND)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {"items", "total", "page", "limit"}
    assert data["items"] == [] and data["total"] == 0
    assert data["page"] == 1 and data["limit"] == 20


async def test_g2_all_zero_costs(client, db_session):
    sku_ids, sup_ids = await _seed_catalog(db_session)
    day = cst_today()
    async with db_session() as s:
        s.add(_pi(MERCHANT, sku_ids[0], sup_ids[0], Decimal("0"), _day_ts(day)))
        await s.commit()
    r = await client.get(TREND, params={"from": _iso(day), "to": _iso(day)})
    assert r.status_code == 200, r.text
    item = r.json()["data"]["items"][0]
    assert item["avg_unit_cost"] == 0.0
    assert item["min_unit_cost"] == 0.0
    assert item["max_unit_cost"] == 0.0


async def test_g2_pure_read_no_inventory_or_money_rows(client, db_session):
    """纯读断言：端点不产生任何 InventoryRecord / 金额流水 / 采购明细。"""
    sku_ids, sup_ids = await _seed_catalog(db_session)
    day = cst_today()
    async with db_session() as s:
        s.add(_pi(MERCHANT, sku_ids[0], sup_ids[0], Decimal("2.5"), _day_ts(day)))
        await s.commit()

    async def _counts():
        async with db_session() as s:
            inv = (await s.execute(select(func.count()).select_from(InventoryRecord))).scalar()
            orders = (await s.execute(select(func.count()).select_from(SaleOrder))).scalar()
            items = (await s.execute(select(func.count()).select_from(PurchaseItem))).scalar()
            return inv, orders, items

    before = await _counts()
    r = await client.get(TREND, params={"from": _iso(day), "to": _iso(day)})
    assert r.status_code == 200, r.text
    after = await _counts()
    assert after == before
    assert after[0] == 0  # InventoryRecord 恒为 0，端点绝不写进销存流水


async def test_g2_sku_supplier_cross(client, db_session):
    sku_ids, sup_ids = await _seed_catalog(db_session, n_sku=2, n_sup=2)
    day = cst_today()
    ts = _day_ts(day)
    rows = [
        _pi(MERCHANT, sku, sup, Decimal(str(1 + i + j)), ts)
        for i, sku in enumerate(sku_ids)
        for j, sup in enumerate(sup_ids)
    ]
    async with db_session() as s:
        s.add_all(rows)
        await s.commit()
    r = await client.get(TREND, params={"from": _iso(day), "to": _iso(day)})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == 4
    pairs = {(it["sku_id"], it["supplier_id"]) for it in data["items"]}
    assert pairs == {(str(a), str(b)) for a in sku_ids for b in sup_ids}
    for it in data["items"]:
        assert it["sku_name"] and it["supplier_name"]
        assert it["period"] == _iso(day)
        assert it["record_count"] == 1


async def test_g2_cst_cross_day_boundary(client, db_session):
    """同一 UTC 自然日、跨 CST 业务日的两笔进货必须分到不同 period。"""
    sku_ids, sup_ids = await _seed_catalog(db_session)
    d1 = cst_today() - timedelta(days=2)
    d2 = d1 + timedelta(days=1)
    d1_start_utc = cst_day_bounds_utc(d1)[0]
    t1 = d1_start_utc + timedelta(hours=23, minutes=30)   # d1 CST 23:30
    t2 = d1_start_utc + timedelta(hours=24, minutes=30)   # d2 CST 00:30（同一 UTC 日）
    async with db_session() as s:
        s.add(_pi(MERCHANT, sku_ids[0], sup_ids[0], Decimal("2"), t1))
        s.add(_pi(MERCHANT, sku_ids[0], sup_ids[0], Decimal("4"), t2))
        await s.commit()
    r = await client.get(TREND, params={"from": _iso(d1), "to": _iso(d2)})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == 2
    assert {it["period"] for it in data["items"]} == {_iso(d1), _iso(d2)}
    by_period = {it["period"]: it for it in data["items"]}
    assert by_period[_iso(d1)]["avg_unit_cost"] == 2.0
    assert by_period[_iso(d2)]["avg_unit_cost"] == 4.0


async def test_g2_pagination_clamp(client, db_session):
    sku_ids, sup_ids = await _seed_catalog(db_session, n_sku=3, n_sup=1)
    day = cst_today()
    ts = _day_ts(day)
    async with db_session() as s:
        for i, sku in enumerate(sku_ids):
            s.add(_pi(MERCHANT, sku, sup_ids[0], Decimal(str(i + 1)), ts))
        await s.commit()
    params = {"from": _iso(day), "to": _iso(day)}

    capped = (await client.get(TREND, params={**params, "limit": 500})).json()["data"]
    assert capped["limit"] == 100 and capped["total"] == 3  # cap=100 clamp

    zero = (await client.get(TREND, params={**params, "limit": 0})).json()["data"]
    assert zero["items"] == [] and zero["limit"] == 0  # limit<=0 空列表

    pg = (await client.get(TREND, params={**params, "page": -3})).json()["data"]
    assert pg["page"] == 1  # page<1 clamp 到 1

    p2 = (await client.get(TREND, params={**params, "page": 2, "limit": 2})).json()["data"]
    assert len(p2["items"]) == 1


async def test_g2_tenant_isolation(client, db_session):
    sku_ids, sup_ids = await _seed_catalog(db_session)
    day = cst_today()
    ts = _day_ts(day)
    async with db_session() as s:
        s.add(_pi(MERCHANT, sku_ids[0], sup_ids[0], Decimal("3"), ts))
        s.add(_pi(OTHER, uuid.uuid4(), uuid.uuid4(), Decimal("99"), ts))
        await s.commit()
    r = await client.get(TREND, params={"from": _iso(day), "to": _iso(day)})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["avg_unit_cost"] == 3.0


async def test_g2_invalid_range_and_sku_filter(client, db_session):
    assert (
        await client.get(TREND, params={"from": "2026-06-10", "to": "2026-06-01"})
    ).status_code == 422
    assert (
        await client.get(TREND, params={"from": "2024-01-01", "to": "2026-01-01"})
    ).status_code == 422

    sku_ids, sup_ids = await _seed_catalog(db_session, n_sku=2, n_sup=1)
    day = cst_today()
    ts = _day_ts(day)
    async with db_session() as s:
        for sku in sku_ids:
            s.add(_pi(MERCHANT, sku, sup_ids[0], Decimal("5"), ts))
        await s.commit()
    r = await client.get(
        TREND, params={"from": _iso(day), "to": _iso(day), "sku_id": str(sku_ids[0])}
    )
    assert r.json()["data"]["total"] == 1
    assert r.json()["data"]["items"][0]["sku_id"] == str(sku_ids[0])


async def test_g2_cashier_without_view_profit_403(client):
    denied = await client.get(TREND, headers={"X-Test-Token-Role": "cashier"})
    assert denied.status_code == 403
    allowed = await client.get(TREND)
    assert allowed.status_code == 200


async def test_g2_no_n1_query_count(client, db_session):
    """无 N+1：SELECT 次数不随采购明细行数增长，且固定在一个小常数内。"""
    sku_ids, sup_ids = await _seed_catalog(db_session, n_sku=3, n_sup=1)
    day = cst_today()
    ts = _day_ts(day)
    params = {"from": _iso(day), "to": _iso(day)}
    # warmup：让租户 / 套餐 / 角色解析的一次性查询先落地
    await client.get(TREND, params=params)

    def _attach_counter():
        engine = db_session.kw["bind"]
        sync = getattr(engine, "sync_engine", engine)
        seen = {"n": 0}

        def _on(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                seen["n"] += 1

        event.listen(sync, "before_cursor_execute", _on)
        return sync, _on, seen

    async with db_session() as s:
        s.add(_pi(MERCHANT, sku_ids[0], sup_ids[0], Decimal("2"), ts))
        await s.commit()
    sync, cb, seen1 = _attach_counter()
    try:
        await client.get(TREND, params=params)
    finally:
        event.remove(sync, "before_cursor_execute", cb)
    n1 = seen1["n"]

    async with db_session() as s:
        for i in range(9):  # 共 10 行，跨 3 个 SKU 分组
            s.add(_pi(MERCHANT, sku_ids[i % 3], sup_ids[0], Decimal(str(i + 3)), ts))
        await s.commit()
    sync, cb, seen2 = _attach_counter()
    try:
        await client.get(TREND, params=params)
    finally:
        event.remove(sync, "before_cursor_execute", cb)
    n2 = seen2["n"]

    assert n1 > 0  # 监听器确实捕获到 SELECT（防假阳性）
    assert n1 == n2, f"SELECT 次数随记录数增长（N+1）：{n1} -> {n2}"
    assert n2 <= 20


# ===========================================================================
# G3 · 称重计价码（零新增端点）
# ===========================================================================


async def _create_sku(client, *, name, barcode, price):
    r = await client.post(
        SKUS,
        json={
            "name": name,
            "barcode": barcode,
            "default_sale_price": price,
            "canonical_unit": "斤",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]["sku_id"]


async def test_g3_barcode_exact_match_tenant_isolation(client, db_session):
    barcode = "6901234567892"
    own = await _create_sku(client, name="本地白菜", barcode=barcode, price=3.5)
    async with db_session() as s:
        s.add(
            ProductSKU(
                id=uuid.uuid4(),
                merchant_id=OTHER,
                name="别家白菜",
                canonical_unit="斤",
                barcode=barcode,
                default_sale_price=Decimal("99"),
            )
        )
        await s.commit()
    r = await client.get(SKUS, params={"barcode": barcode})
    assert r.status_code == 200, r.text
    assert {d["sku_id"] for d in r.json()["data"]} == {own}
    assert r.json()["meta"]["total"] == 1
    assert r.json()["meta"] == {"page": 1, "limit": 20, "total": 1}  # 形状不变


async def test_g3_barcode_not_found_returns_empty(client):
    r = await client.get(SKUS, params={"barcode": "0000000000000"})
    assert r.status_code == 200, r.text
    assert r.json()["data"] == []
    assert r.json()["meta"]["total"] == 0


async def test_g3_pos_server_recomputes_amount_ignores_barcode_amount(client, db_session):
    """扫码 → 查 SKU → 下单：金额一律服务端 SKU 单价 × 数量重算，
    客户端伪造的计价码金额位 / 单价位 / 总价字段全部被忽略。"""
    barcode = "2012345000000"  # 前缀 20 的生鲜称重计价码形态
    sku_id = await _create_sku(client, name="称重白菜", barcode=barcode, price=3.5)
    sku_uuid = uuid.UUID(sku_id)
    async with db_session() as s:
        await create_batch(
            s,
            MERCHANT,
            1,
            "称重白菜",
            f"n9-batch-{uuid.uuid4().hex[:6]}",
            Decimal("100"),
            sku_id=sku_uuid,
            unit_cost=Decimal("1"),
        )
        await s.commit()

    found = await client.get(SKUS, params={"barcode": barcode})
    assert found.json()["data"][0]["default_sale_price"] == 3.5

    payload = {
        "client_id": "n9-g3-recompute-0001",
        "payment_method": "cash",
        # 顶层伪造金额位（计价码金额 / 总价）：Schema 无此字段，Pydantic 忽略
        "total_amount": 0.01,
        "barcode_amount": 8888,
        "items": [
            {
                "product_id": 1,
                "sku_id": sku_id,
                "quantity": 2,
                "unit": "斤",
                # item 级伪造金额位 / 伪造单价位
                "line_total": 99999,
                "total_amount": 0.01,
                "amount": 0.01,
                "barcode_amount": 0.01,
                "weighed_unit_price": 0.01,
            }
        ],
    }
    r = await client.post(POS_ORDERS, json=payload)
    assert r.status_code == 200, r.text
    # 3.5（SKU 单价）× 2（重量/数量）= 7.00，与任何伪造金额位无关
    assert r.json()["data"]["total_amount"] == 7.0
    async with db_session() as s:
        orders = (await s.execute(select(func.count()).select_from(SaleOrder))).scalar()
        assert orders == 1
