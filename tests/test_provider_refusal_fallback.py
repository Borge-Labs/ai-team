from __future__ import annotations

import httpx

from ai_team import orchestrator
from ai_team.orchestrator import TeamOrchestrator
from ai_team.settings import Settings
from ai_team.vertex import ModelResponse


def test_provider_refusal_detection_is_narrow():
    assert orchestrator._response_is_provider_refusal(
        ModelResponse(
            text="The request was rejected because it was considered high risk",
            model="mimo/mimo-v2.5-pro",
        )
    )
    assert not orchestrator._response_is_provider_refusal(
        ModelResponse(
            text="Dette er høy risiko kommersielt, men vi kan løse det med brukertesting først.",
            model="deepseek/deepseek-v4-pro",
        )
    )


async def test_persona_chat_falls_back_when_provider_returns_refusal_text():
    class RefusalThenAnswerVertex:
        def __init__(self):
            self.calls = []

        async def chat(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["model"] == "mimo/mimo-v2.5-pro":
                return ModelResponse(
                    text="The request was rejected because it was considered high risk",
                    model=kwargs["model"],
                    input_tokens=100,
                    output_tokens=9,
                )
            return ModelResponse(
                text="Her er et kort pitch-utkast.",
                model=kwargs["model"],
                input_tokens=120,
                output_tokens=40,
            )

    vertex = RefusalThenAnswerVertex()
    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", AI_TEAM_FALLBACK_MODELS="openai/gpt-5.4-mini"),
        db=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=vertex,  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )

    response, model_used, fallback_reason = await team._persona_chat(
        requested_model="mimo/mimo-v2.5-pro",
        system="Reply in Norwegian Bokmål.",
        user_text="Skriv en pitch-mail.",
    )

    assert response.text == "Her er et kort pitch-utkast."
    assert model_used != "mimo/mimo-v2.5-pro"
    assert fallback_reason == "provider_refusal_fallback:mimo/mimo-v2.5-pro"
    assert [call["model"] for call in vertex.calls][:2] == ["mimo/mimo-v2.5-pro", model_used]


async def test_model_fallback_handles_provider_http_451():
    class BlockedThenAnswerVertex:
        def __init__(self):
            self.calls = []

        async def chat(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["model"] == "mimo/mimo-v2.5-pro":
                request = httpx.Request("POST", "https://api.xiaomimimo.com/v1/chat/completions")
                response = httpx.Response(
                    451,
                    request=request,
                    text="Access denied due to cross-border isolation policy.",
                )
                raise httpx.HTTPStatusError("451", request=request, response=response)
            if kwargs["model"] == "deepseek/deepseek-v4-pro" and kwargs.get("tools") and kwargs.get("thinking") not in {"low", "minimal"}:
                request = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
                response = httpx.Response(
                    400,
                    request=request,
                    json={"error": {"type": "invalid_request_error", "message": "Thinking mode does not support this tool_choice"}},
                )
                raise httpx.HTTPStatusError("400", request=request, response=response)
            return ModelResponse(
                text='{"teammates":[{"person":"product","prompt":"Svar kort."}]}',
                model=kwargs["model"],
                input_tokens=80,
                output_tokens=20,
            )

    vertex = BlockedThenAnswerVertex()
    team = TeamOrchestrator(
        settings=Settings(
            DATABASE_URL="",
            AI_TEAM_FALLBACK_MODELS="deepseek/deepseek-v4-pro",
        ),
        db=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=vertex,  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )

    response, fallback_reason = await team._chat_with_model_fallback(
        requested_model="mimo/mimo-v2.5-pro",
        system="route",
        messages=[{"role": "user", "content": "Hei"}],
        max_tokens=200,
        temperature=0.1,
        thinking="minimal",
        tools=orchestrator.CHAIR_DELEGATION_TOOLS,
        tool_config=orchestrator.CHAIR_DELEGATION_TOOL_CONFIG,
    )

    assert response.model == "deepseek/deepseek-v4-pro"
    assert fallback_reason == "model_fallback:mimo/mimo-v2.5-pro:http_451:Access denied due to cross-border isolation policy.->deepseek/deepseek-v4-pro"
    assert [call["model"] for call in vertex.calls] == ["mimo/mimo-v2.5-pro", "deepseek/deepseek-v4-pro"]
    assert vertex.calls[1]["thinking"] == "low"


async def test_model_fallback_accepts_empty_content_tool_call_response():
    class ToolCallVertex:
        def __init__(self):
            self.calls = []

        async def chat(self, **kwargs):
            self.calls.append(kwargs)
            return ModelResponse(
                text="",
                model=kwargs["model"],
                input_tokens=50,
                output_tokens=12,
                raw={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "type": "function",
                                        "function": {
                                            "name": "delegate_to_team",
                                            "arguments": '{"teammates":[{"person":"product","prompt":"Svar kort."}]}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )

    vertex = ToolCallVertex()
    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL=""),
        db=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=vertex,  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )

    response, fallback_reason = await team._chat_with_model_fallback(
        requested_model="mimo/mimo-v2.5-pro",
        system="route",
        messages=[{"role": "user", "content": "Hei"}],
        max_tokens=200,
        temperature=0.1,
        thinking="minimal",
        tools=orchestrator.CHAIR_DELEGATION_TOOLS,
        tool_config=orchestrator.CHAIR_DELEGATION_TOOL_CONFIG,
    )

    assert response.model == "mimo/mimo-v2.5-pro"
    assert fallback_reason is None
    assert len(vertex.calls) == 1


async def test_persona_fallback_can_use_local_model_after_external_failures():
    class ExternalFailuresThenLocalVertex:
        def __init__(self):
            self.calls = []

        async def chat(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["model"] in {"mimo/mimo-v2.5-pro", "deepseek/deepseek-v4-pro"}:
                request = httpx.Request("POST", "https://provider.example/chat")
                response = httpx.Response(451 if "mimo" in kwargs["model"] else 500, request=request, text="blocked")
                raise httpx.HTTPStatusError("provider error", request=request, response=response)
            return ModelResponse(
                text="Kort lokalt reservesvar.",
                model=kwargs["model"],
                input_tokens=70,
                output_tokens=20,
            )

    vertex = ExternalFailuresThenLocalVertex()
    team = TeamOrchestrator(
        settings=Settings(
            DATABASE_URL="",
            AI_TEAM_FALLBACK_MODELS="deepseek/deepseek-v4-pro,local/local-ai",
        ),
        db=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=vertex,  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )

    response, model_used, fallback_reason = await team._persona_chat(
        requested_model="mimo/mimo-v2.5-pro",
        system="Svar kort.",
        user_text="Hei",
    )

    assert response.text == "Kort lokalt reservesvar."
    assert model_used == "local/local-ai"
    assert fallback_reason.startswith("provider_error:http_451:blocked")
    assert [call["model"] for call in vertex.calls[:3]] == [
        "mimo/mimo-v2.5-pro",
        "deepseek/deepseek-v4-pro",
        "local/local-ai",
    ]
    assert vertex.calls[2]["thinking"] == "low"


def test_model_fallback_is_disabled_by_default():
    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL=""),
        db=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=object(),  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )

    assert team._fallback_models_for("openai/gpt-5.4") == []


def test_model_fallback_uses_only_the_explicit_ordered_list():
    team = TeamOrchestrator(
        settings=Settings(
            DATABASE_URL="",
            AI_TEAM_PRODUCT_MODEL="openai/implicit-role-model",
            AI_TEAM_SKEPTIC_MODELS="google/implicit-skeptic-model",
            AI_TEAM_FALLBACK_MODELS=(
                "google/gemini-3.1-flash-lite,openai/gpt-5.5,"
                "google/gemini-3.1-flash-lite,not-a-model"
            ),
        ),
        db=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=object(),  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )

    fallbacks = team._fallback_models_for("openai/gpt-5.4")

    assert fallbacks == ["google/gemini-3.1-flash-lite", "openai/gpt-5.5"]


async def test_query_embeddings_are_disabled_without_an_explicit_model():
    class NoEmbeddingVertex:
        async def embed_texts(self, *args, **kwargs):
            raise AssertionError("embedding transport must not be called")

    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", AI_TEAM_EMBEDDING_MODEL=""),
        db=None,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=NoEmbeddingVertex(),  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )

    assert await team._query_embedding("private Slack context") is None
