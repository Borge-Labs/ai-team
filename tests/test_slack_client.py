from __future__ import annotations

from typing import Any

import httpx
import pytest

from ai_team.slack_client import SlackClient


class RecordingSlackClient(SlackClient):
    def __init__(self):
        super().__init__(bot_token="xoxb-shared", persona_tokens={})
        self.calls: list[dict[str, Any]] = []

    async def _post(self, method: str, *, token: str, json_body=None, data=None):
        self.calls.append({"method": method, "token": token, "json_body": json_body, "data": data})
        return {"ok": True, "ts": "123.45"}


async def test_shared_bot_token_posts_with_persona_identity():
    slack = RecordingSlackClient()

    await slack.post_message(persona_id="architect", channel="C1", text="Use one Slack app.")

    body = slack.calls[0]["json_body"]
    assert slack.calls[0]["token"] == "xoxb-shared"
    assert body["username"] == "Sindre (Technical Architect)"
    assert body["icon_emoji"] == ":building_construction:"


async def test_legal_avatar_uses_core_slack_emoji():
    slack = RecordingSlackClient()

    await slack.post_message(persona_id="legal", channel="C1", text="Brief legal assessment.")

    body = slack.calls[0]["json_body"]
    assert body["username"] == "Thea (Legal Counsel)"
    assert body["icon_emoji"] == ":memo:"


async def test_shared_bot_token_can_append_model_family_to_persona_identity():
    slack = RecordingSlackClient()

    await slack.post_message(persona_id="legal", channel="C1", text="Brief legal assessment.", model="google/gemini-3.1-pro-preview")
    await slack.post_message(persona_id="architect", channel="C1", text="Technical review.", model="openrouter/z-ai/glm-5.2")
    await slack.post_message(persona_id="product", channel="C1", text="Product review.", model="openrouter/qwen/qwen3.7-plus")
    await slack.post_message(persona_id="craft", channel="C1", text="Content review.", model="openrouter/moonshotai/kimi-k2.5")
    await slack.post_message(persona_id="business", channel="C1", text="Cost review.", model="deepseek/deepseek-v4-pro")
    await slack.post_message(persona_id="skeptic", channel="C1", text="Second opinion.", model="anthropic/claude-opus-4-8")
    await slack.post_message(persona_id="advisor", channel="C1", text="Senior review.", model="anthropic/claude-opus-4-8")
    await slack.post_message(persona_id="gpt_advisor", channel="C1", text="GPT review.", model="openai/gpt-5.5")
    await slack.post_message(persona_id="chair", channel="C1", text="Framing.", model="mimo/mimo-v2.5-pro")

    assert [call["json_body"]["username"] for call in slack.calls] == [
        "Thea (Legal Counsel) (gemini)",
        "Sindre (Technical Architect) (glm)",
        "Nora (Product Lead) (qwen)",
        "Oda (Craft Lead) (kimi)",
        "Emil (Business Lead) (ds)",
        "Liv (Quality Reviewer) (opus)",
        "Rakel (Opus Advisor) (opus)",
        "Vilde (GPT Advisor) (gpt)",
        "Aksel (Chief of Staff) (mimo)",
    ]


async def test_slack_post_retries_transient_connect_error(monkeypatch):
    calls = 0

    async def no_sleep(_delay):
        return None

    async def fake_post(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("temporary", request=httpx.Request("POST", "https://slack.com/api/chat.postMessage"))
        return httpx.Response(
            200,
            json={"ok": True, "ts": "123.45"},
            request=httpx.Request("POST", "https://slack.com/api/chat.postMessage"),
        )

    monkeypatch.setattr("ai_team.slack_client.asyncio.sleep", no_sleep)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    slack = SlackClient(bot_token="xoxb-shared", persona_tokens={})

    response = await slack.post_message(persona_id="product", channel="C1", text="Hei")

    assert response["ts"] == "123.45"
    assert calls == 2


async def test_slack_post_raises_after_retry_exhaustion(monkeypatch):
    calls = 0

    async def no_sleep(_delay):
        return None

    async def fake_post(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("temporary", request=httpx.Request("POST", "https://slack.com/api/chat.postMessage"))

    monkeypatch.setattr("ai_team.slack_client.asyncio.sleep", no_sleep)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    slack = SlackClient(bot_token="xoxb-shared", persona_tokens={})

    with pytest.raises(httpx.ConnectError):
        await slack.post_message(persona_id="product", channel="C1", text="Hei")

    assert calls == 4
