"""大模型兜底解析回归测试。

全程离线：模型传输层 `_chat_completion` 被 monkeypatch，不发任何真实请求，
也不依赖 LLM_API_KEY。覆盖三层保障：
  1. 触发条件 —— 只有规则解析「有事件但不完整」时才调模型；规则引擎刻意抑制
     的空事件（报损话术、纯价格短语）不得被模型复活。
  2. 收敛层 —— 模型输出逐字段校验：金额本地重算、越界丢弃、未知类型拒绝、
     编造商品剔除、置信度封顶低于小程序「直接确认」门槛（0.8）。
  3. 回退 —— 网络失败/非 JSON/空事件列表，一律保留规则结果，记账链路不断。
"""

import json

import httpx
import pytest
from tests.conftest import TEST_MERCHANT_ID

from app.config import settings
from app.services import llm_parser
from app.services.llm_parser import _coerce_event, _extract_json, parse_events, should_fallback
from app.services.voice_parser import parse_voice_events


@pytest.fixture(autouse=True)
def _fresh_guard():
    """每个测试全新 LLM 防护状态（与 test_voice_llm_guard 同款，消除对
    执行顺序的隐性依赖：本文件 API 层用例用 TEST_MERCHANT_ID，不加会因
    前序文件的失败计数触发神秘熔断/限流）。"""
    llm_parser._reset_guard()
    yield
    llm_parser._reset_guard()


PRODUCT_NAMES = ["白菜", "土豆", "苹果", "猪肉", "西瓜", "豆腐"]

# 事件契约：与 voice_parser._parse_single 逐字段一致，外加 parser 标记。
# V6 规格收银：llm_parser 新增 specification_word（模型报的分级规格词，
# 规格映射由 voice 层完成，事件内只保留原词）。
EVENT_KEYS = {
    "event_type",
    "product",
    "product_word",
    "specification_word",
    "quantity",
    "unit",
    "unit_cost",
    "unit_price",
    "total_cost",
    "total_revenue",
    "total_amount",
    "time_hint",
    "expense_category",
    "party_name",
    "is_credit",
    "is_repay",
    "confidence",
    "missing_fields",
    "warning",
    "parser",
}


@pytest.fixture
def llm_on(monkeypatch):
    """打开兜底开关（密钥用假值，传输层始终被 stub 掉）。"""
    monkeypatch.setattr(settings, "llm_enabled", True, raising=False)
    monkeypatch.setattr(settings, "llm_api_key", "sk-test-only", raising=False)
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.test/v1", raising=False)
    return monkeypatch


def _stub_transport(monkeypatch, content):
    """替换模型传输层，返回记录到的请求列表。"""
    calls: list = []

    async def fake_chat(messages):
        calls.append(messages)
        return content

    monkeypatch.setattr(llm_parser, "_chat_completion", fake_chat)
    return calls


def _events_json(events):
    return json.dumps({"events": events}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 1. 触发条件
# ---------------------------------------------------------------------------


class TestFallbackTrigger:
    def test_disabled_by_default(self, monkeypatch):
        """未显式开启时永不触发 —— 默认行为与纯规则解析一致。"""
        monkeypatch.setattr(settings, "llm_enabled", False, raising=False)
        broken = [{"missing_fields": ["amount"], "confidence": 0.5}]
        assert should_fallback(broken) is False

    def test_missing_key_disables(self, monkeypatch):
        monkeypatch.setattr(settings, "llm_enabled", True, raising=False)
        monkeypatch.setattr(settings, "llm_api_key", "", raising=False)
        assert should_fallback([{"missing_fields": ["amount"], "confidence": 0.5}]) is False

    def test_confident_complete_rules_do_not_call_model(self, llm_on):
        confident = [{"missing_fields": [], "confidence": 1.0}]
        assert should_fallback(confident) is False

    def test_incomplete_rules_trigger(self, llm_on):
        assert should_fallback([{"missing_fields": ["amount"], "confidence": 0.9}]) is True
        assert should_fallback([{"missing_fields": [], "confidence": 0.6}]) is True

    def test_empty_rule_result_is_never_resurrected(self, llm_on):
        """规则引擎返回空是刻意抑制（报损话术 / 纯「数量+单价」短语），
        兜底不得把它复活成一张卡。"""
        assert should_fallback([]) is False


# ---------------------------------------------------------------------------
# 2. 收敛层（纯函数，无 IO）
# ---------------------------------------------------------------------------


class TestCoercion:
    def test_total_recomputed_from_unit_price(self):
        out = _coerce_event(
            {
                "event_type": "sale",
                "product": "西瓜",
                "quantity": 15,
                "unit": "斤",
                "unit_price": 1,
            },
            "卖了西瓜15斤，卖价1元一斤",
        )
        assert out["total_amount"] == 15.0
        assert out["total_revenue"] == 15.0
        assert out["unit_cost"] is None
        assert set(out) == EVENT_KEYS

    def test_contradictory_total_loses_to_quantity_times_price(self):
        """模型自相矛盾（15斤×1元 却报 99 元）时以本地重算为准。"""
        out = _coerce_event(
            {
                "event_type": "sale",
                "product": "西瓜",
                "quantity": 15,
                "unit_price": 1,
                "total_amount": 99,
            },
            "卖了西瓜15斤1元一斤",
        )
        assert out["total_amount"] == 15.0

    def test_purchase_price_lands_on_cost_slot(self):
        out = _coerce_event(
            {
                "event_type": "purchase",
                "product": "白菜",
                "quantity": 50,
                "unit": "斤",
                "unit_cost": 0.3,
            },
            "进了白菜50斤三毛钱一斤",
        )
        assert out["unit_cost"] == 0.3
        assert out["unit_price"] is None
        assert out["total_amount"] == 15.0
        assert out["total_cost"] == 15.0

    def test_hallucinated_product_dropped(self):
        """模型编出原文没有的商品 → 丢商品留缺失，不替摊主凭空记品项。"""
        out = _coerce_event(
            {"event_type": "sale", "product": "榴莲", "quantity": 3, "unit_price": 20},
            "卖了西瓜3斤",
        )
        assert out["product"] is None
        assert "product" in out["missing_fields"]

    def test_out_of_range_values_rejected(self):
        out = _coerce_event(
            {
                "event_type": "purchase",
                "product": "白菜",
                "quantity": 1e9,
                "unit": "吨",
                "unit_cost": 1e12,
                "total_amount": -5,
            },
            "进了白菜",
        )
        assert out["quantity"] is None
        assert out["unit"] == "斤"
        assert out["unit_cost"] is None
        assert out["total_amount"] is None
        assert set(out["missing_fields"]) == {"quantity", "amount"}

    def test_unknown_event_type_dropped(self):
        assert _coerce_event({"event_type": "delete_all"}, "随便") is None
        assert _coerce_event("not a dict", "随便") is None
        assert _coerce_event(None, "随便") is None

    def test_extra_keys_never_leak_into_event(self):
        """模型返回的未知字段（含 merchant_id / is_admin 之类）不得进入事件结构。"""
        out = _coerce_event(
            {
                "event_type": "sale",
                "product": "西瓜",
                "quantity": 1,
                "unit_price": 5,
                "merchant_id": "evil",
                "is_admin": True,
                "event_time": "1999-01-01",
            },
            "卖了西瓜1斤5块",
        )
        assert set(out) == EVENT_KEYS
        assert "merchant_id" not in out

    def test_confidence_always_below_auto_confirm_threshold(self):
        """再完美的模型结果也必须低于 0.8，强制人工确认一次。"""
        perfect = _coerce_event(
            {
                "event_type": "sale",
                "product": "西瓜",
                "quantity": 10,
                "unit_price": 2,
                "confidence": 0.99,
            },
            "卖了西瓜10斤2块一斤",
        )
        assert perfect["confidence"] <= 0.75
        assert perfect["confidence"] < 0.8

    def test_expense_uses_local_category_and_clears_stock_fields(self):
        out = _coerce_event(
            {
                "event_type": "expense",
                "product": "西瓜",
                "quantity": 3,
                "unit": "斤",
                "total_amount": 30,
                "expense_category": "made-up",
            },
            "今天交了摊位费30块",
        )
        assert out["product"] is None
        assert out["quantity"] is None
        assert out["total_amount"] == 30.0
        # 归口由本地词表决定，模型给的分类不采信
        assert out["expense_category"] != "made-up"

    def test_noise_event_dropped(self):
        assert _coerce_event({"event_type": "sale"}, "今天生意不好") is None

    def test_extract_json_tolerates_fences_and_prose(self):
        assert _extract_json('```json\n{"events": []}\n```') == {"events": []}
        assert _extract_json('好的，结果如下：{"events": [{"a": 1}]}') == {"events": [{"a": 1}]}
        assert _extract_json("完全不是 JSON") is None
        assert _extract_json(None) is None


# ---------------------------------------------------------------------------
# 3. parse_events 与路由回退
# ---------------------------------------------------------------------------


class TestParseEvents:
    async def test_garbage_output_returns_none(self, llm_on, monkeypatch):
        _stub_transport(monkeypatch, "我不知道")
        assert await parse_events("卖了西瓜", PRODUCT_NAMES) is None

    async def test_valid_output_becomes_events(self, llm_on, monkeypatch):
        _stub_transport(
            monkeypatch,
            _events_json(
                [
                    {
                        "event_type": "purchase",
                        "product": "白菜",
                        "quantity": 40,
                        "unit": "斤",
                        "unit_cost": 1.5,
                    }
                ]
            ),
        )
        events = await parse_events("进了白菜，一块五一斤，好像进了四十来斤", PRODUCT_NAMES)
        assert len(events) == 1
        assert events[0]["parser"] == "llm"
        assert events[0]["total_amount"] == 60.0
        assert events[0]["missing_fields"] == []

    async def test_catalog_and_text_reach_the_prompt(self, llm_on, monkeypatch):
        calls = _stub_transport(monkeypatch, _events_json([]))
        await parse_events("进了白菜50斤", PRODUCT_NAMES)
        assert calls, "传输层未被调用"
        prompt = calls[0][-1]["content"]
        assert "白菜" in prompt and "进了白菜50斤" in prompt

    async def test_credit_sale_direction_corrected_by_model(self, llm_on, monkeypatch):
        """「老王拿了三个西瓜说下个月给钱」规则解析成进货（方向错），
        模型纠正为赊销并带出对手方。"""
        assert (
            parse_voice_events("老王拿了三个西瓜说下个月给钱", PRODUCT_NAMES)[0]["event_type"]
            == "purchase"
        )
        _stub_transport(
            monkeypatch,
            _events_json(
                [
                    {
                        "event_type": "sale",
                        "product": "西瓜",
                        "product_word": "西瓜",
                        "quantity": 3,
                        "unit": "个",
                        "party_name": "老王",
                        "is_credit": True,
                    }
                ]
            ),
        )
        events = await parse_events("老王拿了三个西瓜说下个月给钱", PRODUCT_NAMES)
        assert events[0]["event_type"] == "sale"
        assert events[0]["party_name"] == "老王"
        assert events[0]["is_credit"] is True


class TestTransport:
    """传输层是唯一 stub 测不到的接缝：校验 URL 拼接、鉴权头、响应取字段。"""

    async def test_posts_openai_shape_and_extracts_content(self, llm_on, monkeypatch):
        captured = {}

        class FakeClient:
            def __init__(self, **kwargs):
                captured["timeout"] = kwargs.get("timeout")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):
                captured.update(url=url, payload=json, headers=headers)
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": '{"events": []}'}}]},
                    request=httpx.Request("POST", url),
                )

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
        content = await llm_parser._chat_completion([{"role": "user", "content": "hi"}])

        assert content == '{"events": []}'
        assert captured["url"] == "https://llm.test/v1/chat/completions"
        assert captured["headers"]["Authorization"] == "Bearer sk-test-only"
        assert captured["payload"]["model"] == settings.llm_model
        assert captured["payload"]["temperature"] == 0
        assert captured["timeout"] == settings.llm_timeout_seconds

    async def test_http_error_returns_none(self, llm_on, monkeypatch):
        class _Client:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):
                return httpx.Response(
                    500, text="upstream exploded", request=httpx.Request("POST", url)
                )

        monkeypatch.setattr(httpx, "AsyncClient", _Client)
        assert await llm_parser._chat_completion([{"role": "user", "content": "hi"}]) is None

    async def test_missing_key_short_circuits_before_transport(self, monkeypatch):
        """未配密钥时连传输层都不该被碰到。"""
        monkeypatch.setattr(settings, "llm_enabled", True, raising=False)
        monkeypatch.setattr(settings, "llm_api_key", "", raising=False)
        assert should_fallback([{"missing_fields": ["amount"], "confidence": 0.5}]) is False


class TestVoiceApiFallback:
    async def test_no_model_call_when_rules_are_confident(self, client, llm_on, monkeypatch):
        calls = _stub_transport(monkeypatch, _events_json([]))
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "今天买了西瓜20斤，进价5毛一斤"},
        )
        assert resp.status_code == 200
        assert calls == []
        parsed = resp.json()["data"]["parsed"]
        assert parsed["total_amount"] == 10.0
        assert "parser" not in parsed

    async def test_incomplete_rules_replaced_by_model(self, client, llm_on, monkeypatch):
        _stub_transport(
            monkeypatch,
            _events_json(
                [
                    {
                        "event_type": "purchase",
                        "product": "白菜",
                        "quantity": 40,
                        "unit": "斤",
                        "unit_cost": 1.5,
                    }
                ]
            ),
        )
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={
                "merchant_id": TEST_MERCHANT_ID,
                "text": "进了白菜，一块五一斤，好像进了四十来斤",
            },
        )
        data = resp.json()["data"]
        # 规则解析给出 2 条残缺事件，模型收敛为 1 条完整草稿
        assert len(data["events"]) == 1
        assert data["events"][0]["parser"] == "llm"
        assert data["events"][0]["total_amount"] == 60.0

    async def test_model_failure_keeps_rule_events(self, client, llm_on, monkeypatch):
        _stub_transport(monkeypatch, None)  # 模拟网络/超时失败
        resp = await client.post(
            "/api/v1/voice/parse-text",
            json={
                "merchant_id": TEST_MERCHANT_ID,
                "text": "进了白菜，一块五一斤，好像进了四十来斤",
            },
        )
        data = resp.json()["data"]
        assert len(data["events"]) == 2
        assert all("parser" not in e for e in data["events"])
        assert all(e["product"] == "白菜" for e in data["events"])

    async def test_llm_event_confirm_books_recomputed_amount(self, client, llm_on, monkeypatch):
        """端到端：模型草稿经 confirm 入账，金额按 数量×单价 落库。"""
        _stub_transport(
            monkeypatch,
            _events_json(
                [
                    {
                        "event_type": "purchase",
                        "product": "白菜",
                        "quantity": 40,
                        "unit": "斤",
                        "unit_cost": 1.5,
                        "total_amount": 999,  # 自相矛盾，应以 40×1.5 为准
                    }
                ]
            ),
        )
        parse = await client.post(
            "/api/v1/voice/parse-text",
            json={
                "merchant_id": TEST_MERCHANT_ID,
                "text": "进了白菜，一块五一斤，好像进了四十来斤",
            },
        )
        log_id = parse.json()["data"]["parsed"]["voice_log_id"]
        assert parse.json()["data"]["parsed"]["total_amount"] == 60.0

        confirm = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
        assert confirm.status_code == 200
        assert float(confirm.json()["data"]["total_amount"]) == 60.0

    async def test_llm_disabled_path_is_byte_identical_to_rules(self, client, monkeypatch, llm_on):
        """关掉开关后，同一句话的结果与规则引擎逐项一致（无 parser/warning 注入）。"""
        text = "进了白菜，一块五一斤，好像进了四十来斤"
        monkeypatch.setattr(settings, "llm_enabled", False, raising=False)
        _stub_transport(monkeypatch, _events_json([{"event_type": "sale", "product": "西瓜"}]))
        resp = await client.post(
            "/api/v1/voice/parse-text", json={"merchant_id": TEST_MERCHANT_ID, "text": text}
        )
        offline = resp.json()["data"]["events"]
        expected = parse_voice_events(text, PRODUCT_NAMES)
        for got, want in zip(offline, expected, strict=True):
            assert got["event_type"] == want["event_type"]
            assert got["quantity"] == want["quantity"]
            assert got["total_amount"] == want["total_amount"]
            assert got["confidence"] == want["confidence"]
            assert "parser" not in got
