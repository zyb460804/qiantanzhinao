"""语音问经营（2026-11）意图分流测试。

覆盖：
- voice_parser.classify_intent 规则：疑问词→question、记账动词+数字→ledger、
  问号→question、拿不准（单个商品词/裸单价短语）→None 交 LLM 二次确认；
- /voice/parse-text question 分支：intent_hint=question + advisor 降级话术
  （LLM 默认关闭 → answer.fallback=True），只落 status='question' 统计行
  （parsed_event 为空，confirm 无法确认）+ ai_actions 审计，账本零写入；
- ledger 分支：intent_hint=ledger、VoiceLog.intent_flag='ledger'，
  parsed/parsed_event 与既有行为逐字段一致（回归锚）；
- /voice/logs 列表过滤 question 统计行；
- 规则拿不准时 LLM 二次确认路径（monkeypatch classify_intent→None +
  chat_json→question）。

注：本文件全部走 SQLAlchemy ORM（select/get），ORM 的 == 条件由引擎自动
参数绑定，无任何字符串拼接 SQL。
"""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from tests.conftest import TEST_MERCHANT_ID

from app.models.ai_action import AIAction
from app.models.expense import Expense
from app.models.inventory import InventoryRecord
from app.models.voice import VoiceLog
from app.services.voice_parser import classify_intent


MERCHANT_UUID = uuid.UUID(TEST_MERCHANT_ID)


@pytest_asyncio.fixture
async def session(db_session):
    """conftest 的 db_session 是 async_sessionmaker：开启真实 session 使用。"""
    async with db_session() as s:
        yield s


async def _fetch_advisor_ask_audits(session) -> list[AIAction]:
    query = select(AIAction).where(
        AIAction.merchant_id == MERCHANT_UUID,
        AIAction.action_type == "advisor_ask",
    )
    return list((await session.execute(query)).scalars().all())


async def _count_rows(session, model) -> int:
    return int((await session.execute(select(func.count(model.id)))).scalar() or 0)


class TestClassifyIntent:
    """规则引擎：疑问词表 + 句式。"""

    @pytest.mark.parametrize(
        "text,expected",
        [
            # 问数：疑问词命中、无「动词+数字」组合
            ("今天卖了多少", "question"),
            ("哪些菜快断货", "question"),
            ("临期批次怎么处理", "question"),
            ("行情怎么样", "question"),
            ("明天进多少货合适", "question"),
            ("欠款还有多少", "question"),
            # 记账：动词+数字组合优先于疑问词（记错账比答错问题代价高）
            ("卖了15斤30块", "ledger"),
            ("进了白菜50斤，三毛钱一斤", "ledger"),
            ("老王赊了20块", "ledger"),
            ("给老王还了50块", "ledger"),
            ("白菜进了100斤花了80块", "ledger"),
            ("摊位费花了30块", "ledger"),
            # 记账动词无疑问词
            ("扔了烂豆腐2斤", "ledger"),
            # 问号/语气词结尾且无记账动词
            ("今天生意好吗", "question"),
            # 拿不准：交 LLM 二次确认（LLM 不可用时默认 ledger）
            ("白菜", None),
            ("1斤2块", None),
            ("买", None),
        ],
    )
    def test_rules(self, text, expected):
        assert classify_intent(text) == expected

    def test_empty_defaults_ledger(self):
        assert classify_intent("") == "ledger"

    def test_verb_with_number_beats_question_word(self):
        """「卖了15斤，怎么样」动词+数字优先 → 记账。"""
        assert classify_intent("卖了15斤，怎么样") == "ledger"

    def test_question_word_without_number_beats_verb(self):
        """「今天卖了多少」有动词但无数字 → 问数。"""
        assert classify_intent("今天卖了多少") == "question"


class TestParseTextQuestionBranch:
    """POST /voice/parse-text question 分支：军师问数 + 统计行 + 审计。"""

    @pytest.mark.asyncio
    async def test_question_intent_returns_advisor_fallback(self, client):
        """LLM 未配置（默认 dev）→ answer 走关键词降级，intent_hint=question。"""
        resp = await client.post("/api/v1/voice/parse-text", json={"text": "今天卖了多少"})
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["intent_hint"] == "question"
        assert body["events"] == []
        assert body["parsed"] is None
        advisor = body["advisor"]
        assert advisor["question"].startswith("今天卖了多少")
        answer = advisor["answer"]
        assert answer["fallback"] is True
        # 降级话术三段结构与军师卡片对齐
        assert "analysis" in answer and "strategy" in answer and "benefit" in answer

    @pytest.mark.asyncio
    async def test_question_rows_do_not_pollute_ledger(self, client, session):
        """问数只落 status='question' 统计行 + advisor_ask 审计，不产生待确认卡。"""
        resp = await client.post("/api/v1/voice/parse-text", json={"text": "哪些菜快断货"})
        assert resp.status_code == 200
        log_id = resp.json()["data"]["voice_log_id"]

        row = await session.get(VoiceLog, uuid.UUID(log_id))
        assert row is not None
        assert row.status == "question"  # 记账生命周期之外，confirm 自然拒绝
        assert row.intent_flag == "question"
        assert row.parsed_event is None

        audits = await _fetch_advisor_ask_audits(session)
        assert len(audits) == 1
        assert audits[0].status == "executed"
        assert audits[0].payload["source"] == "voice"

    @pytest.mark.asyncio
    async def test_question_rows_hidden_from_voice_logs_list(self, client):
        """/voice/logs「最近说过」列表不展示 question 统计行。"""
        await client.post("/api/v1/voice/parse-text", json={"text": "今天卖了多少"})
        resp = await client.get("/api/v1/voice/logs")
        assert resp.status_code == 200
        rows = resp.json()["data"]
        assert all(r["status"] != "question" for r in rows)

    @pytest.mark.asyncio
    async def test_question_intent_no_ledger_tables_written(self, client, session):
        """问数分支不产生任何库存/费用流水（不碰账本）。"""
        inv_before = await _count_rows(session, InventoryRecord)
        exp_before = await _count_rows(session, Expense)
        resp = await client.post("/api/v1/voice/parse-text", json={"text": "行情怎么样"})
        assert resp.status_code == 200
        inv_after = await _count_rows(session, InventoryRecord)
        exp_after = await _count_rows(session, Expense)
        assert inv_after == inv_before
        assert exp_after == exp_before


class TestParseTextLedgerBranch:
    """ledger 分支：行为与旧版一致，仅新增 intent_hint / intent_flag。"""

    @pytest.mark.asyncio
    async def test_ledger_intent_unchanged_parsing(self, client, session):
        resp = await client.post(
            "/api/v1/voice/parse-text", json={"text": "今天进了白菜50斤，三毛钱一斤"}
        )
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["intent_hint"] == "ledger"
        assert body["advisor"] is None
        parsed = body["parsed"]
        assert parsed["event_type"] == "purchase"
        assert parsed["product"] == "白菜"
        assert parsed["quantity"] == 50.0

        row = await session.get(VoiceLog, uuid.UUID(parsed["voice_log_id"]))
        assert row is not None
        assert row.intent_flag == "ledger"
        assert row.status == "parsed"

    @pytest.mark.asyncio
    async def test_ambiguous_text_defaults_ledger(self, client):
        """规则拿不准（「白菜」）且 LLM 未配置 → 默认记账，解析行为与旧版一致。"""
        resp = await client.post("/api/v1/voice/parse-text", json={"text": "白菜"})
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["intent_hint"] == "ledger"
        # 白菜在品类词典内：旧版解析出 purchase 缺数量/金额事件，行为不变
        assert body["parsed"]["event_type"] == "purchase"
        assert "quantity" in body["parsed"]["missing_fields"]


class TestLLMIntentConfirmation:
    """规则拿不准 → LLM 二次确认路径。"""

    @pytest.mark.asyncio
    async def test_llm_confirms_question(self, client, monkeypatch):
        import app.routers.voice as voice_router
        from app.services import advisor_qa

        async def fake_chat_json(system_prompt, user_prompt, merchant_id=None):
            # 意图分类 prompt 必须只要求 intent 字段
            assert "intent" in system_prompt
            return {"intent": "question"}

        monkeypatch.setattr(voice_router, "classify_intent", lambda t: None)
        monkeypatch.setattr(voice_router.llm_parser, "llm_ready", lambda: True)
        monkeypatch.setattr(voice_router.llm_parser, "chat_json", fake_chat_json)
        # 问数答案本身仍走降级（本测试关注意图分流，不关注答案质量）
        monkeypatch.setattr(advisor_qa, "llm_ready", lambda: False)

        resp = await client.post("/api/v1/voice/parse-text", json={"text": "白菜"})
        assert resp.status_code == 200
        assert resp.json()["data"]["intent_hint"] == "question"

    @pytest.mark.asyncio
    async def test_llm_unusable_defaults_ledger(self, client, monkeypatch):
        import app.routers.voice as voice_router

        async def fail_chat_json(system_prompt, user_prompt, merchant_id=None):
            return None

        monkeypatch.setattr(voice_router, "classify_intent", lambda t: None)
        monkeypatch.setattr(voice_router.llm_parser, "llm_ready", lambda: True)
        monkeypatch.setattr(voice_router.llm_parser, "chat_json", fail_chat_json)

        resp = await client.post("/api/v1/voice/parse-text", json={"text": "白菜"})
        assert resp.status_code == 200
        assert resp.json()["data"]["intent_hint"] == "ledger"
