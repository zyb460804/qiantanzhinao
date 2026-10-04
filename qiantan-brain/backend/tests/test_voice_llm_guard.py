"""大模型兜底解析的成本防护测试（频控 + 熔断，审计 P2-2）。

全程离线：传输层 `_chat_completion` 被 monkeypatch 计数，不发真实请求。
覆盖三层：
  1. 频控 —— 每商户每分钟滑动窗口超限后不再触达传输层（保留规则结果），
     限额 0 = 关闭不拦，merchant_id=None（向后兼容）不限流。
  2. 熔断 —— 连续失败达阈值后打开，窗口期内所有调用直接跳过；窗口期
     过后自动恢复；成功一次即清零连续失败计数。
  3. 静默 —— 拦截不抛错、不影响响应结构（parse-text 返回规则解析结果）。
"""

import json
import time

import pytest
from tests.conftest import TEST_MERCHANT_ID

from app.config import settings
from app.services import llm_parser
from app.services.llm_parser import parse_events, should_fallback


PRODUCT_NAMES = ["白菜", "土豆", "苹果", "猪肉", "西瓜", "豆腐"]

MERCHANT_A = "00000000-0000-0000-0000-0000000000a1"
MERCHANT_B = "00000000-0000-0000-0000-0000000000b2"

# 一条规则引擎解析不出完整事件的口述（缺金额 → 触发兜底）
FUZZY_TEXT = "进了白菜，一块五一斤，好像进了四十来斤"

# 可用的模型输出（触发成功路径）
GOOD_OUTPUT = json.dumps(
    {
        "events": [
            {
                "event_type": "purchase",
                "product": "白菜",
                "quantity": 40,
                "unit": "斤",
                "unit_cost": 1.5,
            }
        ]
    },
    ensure_ascii=False,
)


@pytest.fixture
def llm_on(monkeypatch):
    """打开兜底开关 + 设定小额防护参数（密钥假值，传输层始终被 stub）。"""
    monkeypatch.setattr(settings, "llm_enabled", True, raising=False)
    monkeypatch.setattr(settings, "llm_api_key", "sk-test-only", raising=False)
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.test/v1", raising=False)
    monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 3, raising=False)
    monkeypatch.setattr(settings, "llm_breaker_fail_threshold", 3, raising=False)
    monkeypatch.setattr(settings, "llm_breaker_open_seconds", 60, raising=False)
    return monkeypatch


@pytest.fixture(autouse=True)
def _fresh_guard():
    """每个测试全新防护状态（与 conftest 重置限流后端同思路）。"""
    llm_parser._reset_guard()
    yield
    llm_parser._reset_guard()


def _stub_transport(monkeypatch, content):
    """替换模型传输层，返回记录到的调用次数。"""
    calls: list = []

    async def fake_chat(messages):
        calls.append(messages)
        return content

    monkeypatch.setattr(llm_parser, "_chat_completion", fake_chat)
    return calls


def _expire_breaker(merchant_id) -> None:
    """把熔断窗口拨到过去，模拟「窗口期结束自动恢复」。"""
    llm_parser._GUARD_OPEN_UNTIL[str(merchant_id)] = time.monotonic() - 1


# ---------------------------------------------------------------------------
# 1. 频控（每商户滑动窗口）
# ---------------------------------------------------------------------------


class TestRateLimit:
    async def test_calls_beyond_limit_skip_transport(self, llm_on, monkeypatch):
        """限额 3 → 前 3 次触达传输层，之后静默返回 None 且不再调用。"""
        calls = _stub_transport(monkeypatch, GOOD_OUTPUT)
        for _ in range(3):
            events = await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
            assert events is not None
        assert len(calls) == 3

        for _ in range(5):
            assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A) is None
        assert len(calls) == 3  # 超限后传输层零调用

    async def test_limit_per_merchant_isolated(self, llm_on, monkeypatch):
        """A 商户刷爆不影响 B 商户 —— 频控按 merchant_id 隔离。"""
        calls = _stub_transport(monkeypatch, GOOD_OUTPUT)
        for _ in range(3):
            await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
        assert len(calls) == 3

        assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_B) is not None
        assert len(calls) == 4  # B 商户照常放行

    async def test_disabled_limit_never_blocks(self, llm_on, monkeypatch):
        """LLM_RATE_LIMIT_PER_MINUTE=0 → 关闭频控，不限次数。"""
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 0, raising=False)
        calls = _stub_transport(monkeypatch, GOOD_OUTPUT)
        for _ in range(10):
            assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A) is not None
        assert len(calls) == 10

    async def test_merchant_none_bypasses_guard(self, llm_on, monkeypatch):
        """merchant_id=None（旧调用方式）不限流 —— 向后兼容。"""
        calls = _stub_transport(monkeypatch, GOOD_OUTPUT)
        for _ in range(10):
            assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES) is not None
        assert len(calls) == 10

    async def test_rate_limited_returns_false_in_should_fallback(self, llm_on, monkeypatch):
        """should_fallback 的只读探测同样被频控拦下。"""
        _stub_transport(monkeypatch, GOOD_OUTPUT)
        broken = [{"missing_fields": ["amount"], "confidence": 0.5}]
        for _ in range(3):
            assert should_fallback(broken, MERCHANT_A) is True
            await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
        assert should_fallback(broken, MERCHANT_A) is False


# ---------------------------------------------------------------------------
# 2. 熔断（连续失败）
# ---------------------------------------------------------------------------


class TestCircuitBreaker:
    """熔断专项：频控关闭（限额 0），只考察连续失败计数与窗口恢复。"""

    async def test_opens_after_consecutive_failures(self, llm_on, monkeypatch):
        """连续失败达阈值（3）→ 熔断打开：此后传输层零调用、直接 None。"""
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 0, raising=False)
        calls = _stub_transport(monkeypatch, None)  # 模拟网络/超时失败
        for _ in range(3):
            assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A) is None
        assert len(calls) == 3

        # 熔断已打开：即使换成好的输出也不再触达传输层
        good_calls = _stub_transport(monkeypatch, GOOD_OUTPUT)
        for _ in range(4):
            assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A) is None
        assert good_calls == []

    async def test_recovers_after_open_window(self, llm_on, monkeypatch):
        """窗口期结束自动恢复（半开）：放行一次并按结果重计。"""
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 0, raising=False)
        _stub_transport(monkeypatch, None)
        for _ in range(3):
            await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
        assert llm_parser._GUARD_OPEN_UNTIL  # 熔断确已打开

        _expire_breaker(MERCHANT_A)
        calls = _stub_transport(monkeypatch, GOOD_OUTPUT)
        events = await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
        assert events is not None and events[0]["parser"] == "llm"
        assert len(calls) == 1

    async def test_success_resets_failure_streak(self, llm_on, monkeypatch):
        """成功一次即清零连续失败 —— 2败1成2败不熔断，再1败才熔断。"""
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 0, raising=False)
        fail_calls = _stub_transport(monkeypatch, None)
        for _ in range(2):
            await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
        assert not llm_parser._GUARD_OPEN_UNTIL

        _stub_transport(monkeypatch, GOOD_OUTPUT)
        assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A) is not None

        _stub_transport(monkeypatch, None)
        for _ in range(2):
            await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
        assert not llm_parser._GUARD_OPEN_UNTIL  # 2+2 < 3 阈值未到（成功清零过）
        assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A) is None
        assert llm_parser._GUARD_OPEN_UNTIL  # 第 3 次连续失败 → 熔断打开

    async def test_breaker_skip_is_silent_in_should_fallback(self, llm_on, monkeypatch):
        """熔断打开期间 should_fallback 直接 False（规则结果保留）。"""
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 0, raising=False)
        _stub_transport(monkeypatch, None)
        broken = [{"missing_fields": ["amount"], "confidence": 0.5}]
        for _ in range(3):
            await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A)
        assert should_fallback(broken, MERCHANT_A) is False
        # 其他商户不受影响
        assert should_fallback(broken, MERCHANT_B) is True

    async def test_breaker_threshold_zero_disables_breaker(self, llm_on, monkeypatch):
        """LLM_BREAKER_FAIL_THRESHOLD=0 → 关闭熔断，失败再多也不拦。"""
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 0, raising=False)
        monkeypatch.setattr(settings, "llm_breaker_fail_threshold", 0, raising=False)
        calls = _stub_transport(monkeypatch, None)
        for _ in range(8):
            assert await parse_events(FUZZY_TEXT, PRODUCT_NAMES, MERCHANT_A) is None
        assert len(calls) == 8
        assert not llm_parser._GUARD_OPEN_UNTIL


# ---------------------------------------------------------------------------
# 3. API 层：拦截静默、响应结构不变
# ---------------------------------------------------------------------------


class TestGuardViaApi:
    async def test_rate_limited_parse_keeps_rule_events(self, client, llm_on, monkeypatch):
        """频控超限后 parse-text 仍 200，返回规则解析结果，模型层零调用。"""
        calls = _stub_transport(monkeypatch, GOOD_OUTPUT)
        for _ in range(3):
            resp = await client.post(
                "/api/v1/voice/parse-text",
                json={"merchant_id": TEST_MERCHANT_ID, "text": FUZZY_TEXT},
            )
            assert resp.status_code == 200
        assert len(calls) == 3

        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": FUZZY_TEXT},
        )
        assert resp.status_code == 200
        assert len(calls) == 3  # 第 4 次未触达传输层
        data = resp.json()["data"]
        # 与模型失败路径同契约：规则事件原样保留，无 parser 标记
        assert data["events"]
        assert all("parser" not in e for e in data["events"])
        assert all(e["product"] == "白菜" for e in data["events"])
        assert data["voice_log_id"]

    async def test_breaker_via_api_recovers_to_llm_events(self, client, llm_on, monkeypatch):
        """API 层熔断：失败达阈值 → 跳过；窗口过后恢复，模型结果再次生效。"""
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 0, raising=False)
        _stub_transport(monkeypatch, None)
        for _ in range(3):
            resp = await client.post(
                "/api/v1/voice/parse-text",
                json={"merchant_id": TEST_MERCHANT_ID, "text": FUZZY_TEXT},
            )
            assert resp.status_code == 200

        blocked = _stub_transport(monkeypatch, GOOD_OUTPUT)
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": FUZZY_TEXT},
        )
        assert resp.status_code == 200
        assert blocked == []  # 熔断打开：好的输出也不被调用
        assert all("parser" not in e for e in resp.json()["data"]["events"])

        _expire_breaker(TEST_MERCHANT_ID)
        recovered = _stub_transport(monkeypatch, GOOD_OUTPUT)
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": FUZZY_TEXT},
        )
        assert resp.status_code == 200
        assert len(recovered) == 1
        assert resp.json()["data"]["events"][0]["parser"] == "llm"
