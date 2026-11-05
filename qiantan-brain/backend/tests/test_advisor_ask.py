"""军师自由问数端点测试（机会 A，2026-10-24）。

覆盖：鉴权、空问题 422、LLM 未启用时的关键词降级、通用降级。
LLM 真链路（chat_json 成功路径）以 monkeypatch 模拟，不打真实 API。
"""

import uuid

import pytest


TEST_MERCHANT_ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def auth_headers(client):
    from app.core.security import create_access_token

    token = create_access_token(uuid.UUID(TEST_MERCHANT_ID))
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_ask_empty_question_rejected(client, auth_headers):
    resp = await client.post("/api/v1/advisor/ask", headers=auth_headers, json={"question": ""})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_ask_fallback_keyword_match(client, auth_headers):
    """LLM 未配置（默认 dev）→ 降级话术按关键词路由，fallback=True。"""
    resp = await client.post(
        "/api/v1/advisor/ask", headers=auth_headers, json={"question": "明天下大雨叶菜怎么进"}
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["question"].startswith("明天下大雨")
    ans = data["answer"]
    assert ans["fallback"] is True
    assert "叶菜" in ans["strategy"]


@pytest.mark.asyncio
async def test_ask_fallback_generic(client, auth_headers):
    resp = await client.post(
        "/api/v1/advisor/ask", headers=auth_headers, json={"question": "随便问点什么"}
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["answer"]["fallback"] is True


@pytest.mark.asyncio
async def test_ask_llm_path_with_mock(client, auth_headers, monkeypatch):
    """LLM 就绪时走 chat_json，返回三段结构且 fallback=False。"""
    from app.services import advisor_qa

    async def fake_chat_json(system_prompt, user_prompt, merchant_id=None):
        assert "摊主的问题" in user_prompt
        return {
            "analysis": "研判",
            "strategy": "策略",
            "benefit": "效益",
        }

    async def fake_ready():
        return True

    monkeypatch.setattr(advisor_qa, "chat_json", fake_chat_json)
    monkeypatch.setattr(advisor_qa, "llm_ready", fake_ready)

    resp = await client.post(
        "/api/v1/advisor/ask", headers=auth_headers, json={"question": "白菜定价多少合适"}
    )
    assert resp.status_code == 200
    ans = resp.json()["data"]["answer"]
    assert ans["fallback"] is False
    assert ans["analysis"] == "研判"
    assert ans["strategy"] == "策略"


@pytest.mark.asyncio
async def test_ask_llm_failure_falls_back(client, auth_headers, monkeypatch):
    """chat_json 返回 None（超频/网络）→ 降级不断服。"""
    from app.services import advisor_qa

    async def fake_chat_json(system_prompt, user_prompt, merchant_id=None):
        return None

    async def fake_ready():
        return True

    monkeypatch.setattr(advisor_qa, "chat_json", fake_chat_json)
    monkeypatch.setattr(advisor_qa, "llm_ready", fake_ready)

    resp = await client.post(
        "/api/v1/advisor/ask", headers=auth_headers, json={"question": "临期怎么办"}
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["answer"]["fallback"] is True
