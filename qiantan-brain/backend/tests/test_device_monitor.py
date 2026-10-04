"""设备故障检测服务测试 — app/services/device_monitor。

覆盖清单（公开函数：detect_device_faults、get_device_fault_summary）：
1. 心跳分级：活跃设备 >24h 未上报 → alert；2-24h → warning；<2h → 不上报
2. 设备上报错误：active 且 last_error 非空 → device_error warning，detail 原样透传
3. 组合故障：同一设备既心跳超 24h 又有 last_error → 产生两条故障记录
4. 停用过滤：is_active=False 的设备即使心跳超期/有错误也不上报
5. 空库：detect 返回空列表；summary 全 0
6. summary 汇总：total/alert/warning 与 detect 结果按严重程度正确归集
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from app.core.timezone import utc_now
from app.models.device import Device
from app.services.device_monitor import detect_device_faults, get_device_fault_summary


MERCHANT_ID = uuid.uuid4()


def _make_device(
    *,
    device_type="scale",
    device_name="智能秤",
    last_heartbeat=None,
    last_error=None,
    is_active=True,
):
    return Device(
        merchant_id=MERCHANT_ID,
        device_type=device_type,
        device_name=device_name,
        serial_number=uuid.uuid4().hex[:16],
        is_active=is_active,
        last_heartbeat=last_heartbeat,
        last_error=last_error,
    )


async def _seed_devices(db_session, devices):
    async with db_session() as session:
        session.add_all(devices)
        await session.commit()


class TestDetectDeviceFaults:
    async def test_empty_db_returns_no_faults(self, db_session):
        """空库 → 空故障列表。"""
        async with db_session() as session:
            faults = await detect_device_faults(session)
        assert faults == []

    async def test_heartbeat_over_24h_is_alert(self, db_session):
        """心跳超过 24 小时 → severity=alert、type=heartbeat_timeout。"""
        stale = _make_device(
            device_name="老秤",
            last_heartbeat=utc_now() - timedelta(hours=25),
        )
        await _seed_devices(db_session, [stale])

        async with db_session() as session:
            faults = await detect_device_faults(session)

        assert len(faults) == 1
        fault = faults[0]
        assert fault["severity"] == "alert"
        assert fault["type"] == "heartbeat_timeout"
        assert "24 小时" in fault["detail"]
        assert fault["device_id"] == str(stale.id)
        assert fault["device_name"] == "老秤"
        assert fault["device_type"] == "scale"
        assert fault["last_heartbeat"] == stale.last_heartbeat.isoformat()

    async def test_heartbeat_between_2h_and_24h_is_warning(self, db_session):
        """心跳 2-24 小时之间 → severity=warning、提示"超过 2 小时"。"""
        device = _make_device(
            device_name="半天没动静的秤",
            last_heartbeat=utc_now() - timedelta(hours=3),
        )
        await _seed_devices(db_session, [device])

        async with db_session() as session:
            faults = await detect_device_faults(session)

        assert len(faults) == 1
        assert faults[0]["severity"] == "warning"
        assert faults[0]["type"] == "heartbeat_timeout"
        assert "2 小时" in faults[0]["detail"]
        assert "24" not in faults[0]["detail"]

    async def test_fresh_heartbeat_reports_nothing(self, db_session):
        """心跳 30 分钟前（且无错误）→ 不产生任何故障。"""
        device = _make_device(
            device_name="新秤",
            last_heartbeat=utc_now() - timedelta(minutes=30),
        )
        await _seed_devices(db_session, [device])

        async with db_session() as session:
            faults = await detect_device_faults(session)
        assert faults == []

    async def test_last_error_surfaces_as_device_error_warning(self, db_session):
        """心跳新鲜但 last_error 非空 → device_error warning，detail 原样透传。"""
        device = _make_device(
            device_name="报错秤",
            device_type="esl",
            last_heartbeat=utc_now() - timedelta(minutes=5),
            last_error="同步失败：网络超时",
        )
        await _seed_devices(db_session, [device])

        async with db_session() as session:
            faults = await detect_device_faults(session)

        assert len(faults) == 1
        fault = faults[0]
        assert fault["severity"] == "warning"
        assert fault["type"] == "device_error"
        assert fault["detail"] == "同步失败：网络超时"

    async def test_stale_heartbeat_with_error_yields_both_faults(self, db_session):
        """组合故障：心跳超 24h 且有 last_error → alert 心跳 + warning 错误两条。"""
        device = _make_device(
            device_name="又老又报错",
            last_heartbeat=utc_now() - timedelta(hours=30),
            last_error="固件异常",
        )
        await _seed_devices(db_session, [device])

        async with db_session() as session:
            faults = await detect_device_faults(session)

        assert len(faults) == 2
        by_type = {f["type"]: f for f in faults}
        assert by_type["heartbeat_timeout"]["severity"] == "alert"
        assert by_type["device_error"]["severity"] == "warning"
        assert by_type["device_error"]["detail"] == "固件异常"

    async def test_inactive_devices_are_ignored_entirely(self, db_session):
        """停用设备：即使心跳超 24h、last_error 非空也不上报。"""
        devices = [
            _make_device(
                device_name="退役秤",
                last_heartbeat=utc_now() - timedelta(hours=48),
                last_error="已下线",
                is_active=False,
            ),
            _make_device(
                device_name="停用摄像头",
                device_type="camera",
                last_heartbeat=utc_now() - timedelta(hours=10),
                is_active=False,
            ),
        ]
        await _seed_devices(db_session, devices)

        async with db_session() as session:
            faults = await detect_device_faults(session)
        assert faults == []

    async def test_alert_and_warning_devices_are_reported_separately(self, db_session):
        """多设备混合：25h/3h/新鲜各一台 → 1 条 alert + 1 条 warning，互不吞并。"""
        devices = [
            _make_device(
                device_name="秤A",
                last_heartbeat=utc_now() - timedelta(hours=25),
            ),
            _make_device(
                device_name="秤B",
                last_heartbeat=utc_now() - timedelta(hours=3),
            ),
            _make_device(
                device_name="秤C",
                last_heartbeat=utc_now() - timedelta(minutes=10),
            ),
        ]
        await _seed_devices(db_session, devices)

        async with db_session() as session:
            faults = await detect_device_faults(session)

        assert len(faults) == 2
        severities = sorted(f["severity"] for f in faults)
        assert severities == ["alert", "warning"]
        reported = {f["device_name"] for f in faults}
        assert reported == {"秤A", "秤B"}  # 秤C 心跳新鲜不上报


class TestGetDeviceFaultSummary:
    async def test_summary_counts_by_severity(self, db_session):
        """汇总口径：total/alert/warning 与故障明细一致。"""
        devices = [
            _make_device(
                device_name="alert秤",
                last_heartbeat=utc_now() - timedelta(hours=26),
            ),
            _make_device(
                device_name="warn秤",
                last_heartbeat=utc_now() - timedelta(hours=4),
            ),
            _make_device(
                device_name="错误秤",
                last_heartbeat=utc_now() - timedelta(minutes=1),
                last_error="E-01",
            ),
        ]
        await _seed_devices(db_session, devices)

        async with db_session() as session:
            faults = await detect_device_faults(session)
            summary = await get_device_fault_summary(session)

        alert_count = sum(1 for f in faults if f["severity"] == "alert")
        warning_count = sum(1 for f in faults if f["severity"] == "warning")
        assert summary == {
            "total": len(faults),
            "alert": alert_count,
            "warning": warning_count,
        }
        assert summary == {"total": 3, "alert": 1, "warning": 2}

    async def test_summary_is_zeroed_for_empty_db(self, db_session):
        """空库 → 全 0 汇总。"""
        async with db_session() as session:
            summary = await get_device_fault_summary(session)
        assert summary == {"total": 0, "alert": 0, "warning": 0}
