from __future__ import annotations

import httpx
import pytest

from ai_team.vertex import (
    ModelResponse,
    VertexClient,
    _anthropic_messages_body,
    _anthropic_message,
    _chat_completions_body,
    _chat_completions_text,
    _chat_completions_url,
    _gemini_generation_config,
    _grounding_sources,
    _has_function_declarations,
    _is_deepseek_api_model,
    _is_local_api_model,
    _is_mimo_api_model,
    _is_openai_api_model,
    _is_openrouter_api_model,
    _openai_message,
    _openai_compatible_embeddings,
    _openai_tool_choice_from_gemini_config,
    _openai_tools_from_gemini_tools,
    _openai_text,
    _openai_timeout,
    _gateway_research_text,
    _gateway_sources,
    _post_with_retries,
    _prioritize_gateway_results,
)


def test_grounding_sources_extracts_unique_web_chunks():
    payload = {
        "candidates": [
            {
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"uri": "https://example.com/a", "title": "Example A"}},
                        {"web": {"uri": "https://example.com/a", "title": "Duplicate"}},
                        {"web": {"uri": "https://news.example/b", "title": "News B", "domain": "news.example"}},
                    ]
                }
            }
        ]
    }

    sources = _grounding_sources(payload)

    assert [source.url for source in sources] == ["https://example.com/a", "https://news.example/b"]
    assert sources[0].domain == "example.com"
    assert sources[1].title == "News B"


def test_generate_content_url_supports_maas_publishers():
    client = VertexClient(project_id="project", location="global")

    assert (
        client._generate_content_url("deepseek-ai/deepseek-v3.2-maas")
        == "https://aiplatform.googleapis.com/v1/projects/project/locations/global"
        "/publishers/deepseek-ai/models/deepseek-v3.2-maas:generateContent"
    )
    assert (
        client._generate_content_url("google/gemini-2.5-flash", api_version="v1beta1")
        == "https://aiplatform.googleapis.com/v1beta1/projects/project/locations/global"
        "/publishers/google/models/gemini-2.5-flash:generateContent"
    )


def test_vertex_auth_requires_an_explicit_project(monkeypatch):
    called = False

    def unexpected_default(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("ambient project discovery must not run")

    monkeypatch.setattr("ai_team.vertex.google.auth.default", unexpected_default)
    client = VertexClient(project_id="", location="global")

    with pytest.raises(RuntimeError, match="explicit VERTEX_PROJECT or GOOGLE_CLOUD_PROJECT"):
        client._refresh_token_sync()

    assert not called


def test_function_declaration_detection_uses_beta_generate_content_api():
    assert _has_function_declarations([{"functionDeclarations": [{"name": "delegate_to_team"}]}])
    assert not _has_function_declarations([{"googleSearch": {}}])
    assert not _has_function_declarations(None)


async def test_chat_dispatches_direct_providers_without_breaking_vertex_maas():
    class RecordingClient(VertexClient):
        async def _chat_openai(self, **kwargs):
            return ModelResponse(text="openai", model=kwargs["model"])

        async def _chat_anthropic(self, **kwargs):
            return ModelResponse(text="anthropic", model=kwargs["model"])

        async def _chat_deepseek(self, **kwargs):
            return ModelResponse(text="deepseek", model=kwargs["model"])

        async def _chat_mimo(self, **kwargs):
            return ModelResponse(text="mimo", model=kwargs["model"])

        async def _chat_openrouter(self, **kwargs):
            return ModelResponse(text="openrouter", model=kwargs["model"])

        async def _chat_local(self, **kwargs):
            return ModelResponse(text="local", model=kwargs["model"])

        async def _chat_vertex_claude(self, **kwargs):
            return ModelResponse(text="vertex-claude", model=kwargs["model"])

        async def _chat_gemini(self, **kwargs):
            return ModelResponse(text="vertex-gemini", model=kwargs["model"])

    client = RecordingClient(project_id="project", location="global")
    kwargs = {"system": "system", "messages": [{"role": "user", "content": "hello"}]}

    assert (await client.chat(model="openai/gpt-5.5", **kwargs)).text == "openai"
    assert (await client.chat(model="anthropic/claude-sonnet-4-6", **kwargs)).text == "anthropic"
    assert (await client.chat(model="deepseek/deepseek-v4-pro", **kwargs)).text == "deepseek"
    assert (await client.chat(model="mimo/mimo-v2.5-pro", **kwargs)).text == "mimo"
    assert (await client.chat(model="openrouter/z-ai/glm-5.2", **kwargs)).text == "openrouter"
    assert (await client.chat(model="local/local-ai", **kwargs)).text == "local"
    assert (await client.chat(model="claude-sonnet-4-6", **kwargs)).text == "vertex-claude"
    assert (await client.chat(model="openai/gpt-oss-120b-maas", **kwargs)).text == "vertex-gemini"


def test_openai_maas_names_stay_on_vertex():
    assert _is_openai_api_model("openai/gpt-5.5")
    assert not _is_openai_api_model("openai/gpt-oss-120b-maas")


def test_direct_chat_completion_provider_model_detection():
    assert _is_deepseek_api_model("deepseek/deepseek-v4-pro")
    assert _is_deepseek_api_model("deepseek-v4-flash")
    assert _is_mimo_api_model("mimo/mimo-v2.5-pro")
    assert _is_mimo_api_model("xiaomi/mimo-v2.5-pro")
    assert _is_mimo_api_model("mimo-v2-pro")
    assert _is_openrouter_api_model("openrouter/z-ai/glm-5.2")
    assert not _is_openrouter_api_model("mimo/mimo-v2.5-pro")
    assert _is_local_api_model("local/local-ai")


def test_openai_pro_models_get_longer_timeout():
    assert _openai_timeout("gpt-5.5-pro") == 420.0
    assert _openai_timeout("gpt-5.5") == 180.0


def test_direct_provider_message_conversion_handles_images():
    content = [
        {"text": "Review this."},
        {"inlineData": {"mimeType": "image/png", "data": "abc123"}},
    ]

    openai = _openai_message({"role": "user", "content": content})
    anthropic = _anthropic_message({"role": "user", "content": content})

    assert openai["content"] == [
        {"type": "input_text", "text": "Review this."},
        {"type": "input_image", "image_url": "data:image/png;base64,abc123"},
    ]
    assert anthropic["content"] == [
        {"type": "text", "text": "Review this."},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "abc123"}},
    ]


def test_local_minimal_thinking_disables_llama_cpp_reasoning():
    body = _chat_completions_body(
        model="local/local-ai",
        system="System.",
        messages=[{"role": "user", "content": "Review this."}],
        max_tokens=1200,
        temperature=0.2,
        token_param="max_tokens",
        provider="local",
        thinking="minimal",
    )

    assert body["chat_template_kwargs"] == {"enable_thinking": False}


async def test_describe_images_uses_minimal_thinking():
    class RecordingClient(VertexClient):
        def __init__(self):
            super().__init__(project_id="project")
            self.kwargs = {}

        async def chat(self, **kwargs):
            self.kwargs = kwargs
            return ModelResponse(text="visible review", model=kwargs["model"])

    client = RecordingClient()

    response = await client.describe_images(
        model="local/local-ai",
        prompt="Review.",
        images=[("desktop", b"png-bytes", "image/png")],
    )

    assert response.text == "visible review"
    assert client.kwargs["thinking"] == "minimal"
    assert client.kwargs["max_tokens"] == 1200


def test_anthropic_messages_body_omits_temperature_for_new_claude_models():
    body = _anthropic_messages_body(
        model="anthropic/claude-opus-4-8",
        system="System.",
        messages=[{"role": "user", "content": "Hei"}],
        max_tokens=900,
    )

    assert body == {
        "model": "claude-opus-4-8",
        "system": "System.",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Hei"}]}],
        "max_tokens": 900,
    }
    assert "temperature" not in body


def test_openai_text_extracts_response_output_text():
    assert _openai_text({"output_text": "Concise answer."}) == "Concise answer."
    assert (
        _openai_text({"output": [{"content": [{"type": "output_text", "text": "Fallback answer."}]}]})
        == "Fallback answer."
    )


def test_openai_compatible_embeddings_extracts_vectors():
    assert _openai_compatible_embeddings(
        {"data": [{"embedding": [1, "2.5"]}, {"embedding": [3]}]}
    ) == [[1.0, 2.5], [3.0]]


def test_gateway_web_research_helpers_format_sources_and_prioritize_domains():
    results = [
        {"title": "Other", "url": "https://other.example/page", "snippet": "Other result"},
        {"title": "Preferred", "url": "https://docs.example.com/page", "markdown": "Preferred result"},
    ]

    prioritized = _prioritize_gateway_results(results, ["example.com"])
    sources = _gateway_sources(prioritized)
    text = _gateway_research_text(query="hello", items=prioritized, max_chars=100)

    assert prioritized[0]["title"] == "Preferred"
    assert sources[0].domain == "docs.example.com"
    assert "Preferred result" in text


def test_chat_completions_body_and_text_ignore_reasoning_content():
    body = _chat_completions_body(
        model="mimo/mimo-v2.5-pro",
        system="Reply in English.",
        messages=[{"role": "user", "content": "Hello"}],
        max_tokens=900,
        temperature=0.4,
        token_param="max_completion_tokens",
    )

    assert body == {
        "model": "mimo-v2.5-pro",
        "messages": [
            {"role": "system", "content": "Reply in English."},
            {"role": "user", "content": "Hello"},
        ],
        "max_completion_tokens": 900,
        "temperature": 0.4,
        "stream": False,
    }
    assert _chat_completions_url("https://api.xiaomimimo.com/v1") == "https://api.xiaomimimo.com/v1/chat/completions"
    assert _chat_completions_url("https://api.deepseek.com") == "https://api.deepseek.com/v1/chat/completions"
    assert (
        _chat_completions_text(
            {
                "choices": [
                    {
                        "message": {
                            "content": "Kun svaret.",
                            "reasoning_content": "Ikke vis dette.",
                        }
                    }
                ]
            }
        )
        == "Kun svaret."
    )
    assert (
        _chat_completions_text({"choices": [{"message": {"content": "<think>Skjult</think>\nSynlig svar."}}]})
        == "Synlig svar."
    )


def test_openrouter_body_keeps_namespaced_model_id():
    body = _chat_completions_body(
        model="openrouter/z-ai/glm-5.2",
        system="Reply in English.",
        messages=[{"role": "user", "content": "Hello"}],
        max_tokens=900,
        temperature=0.4,
        token_param="max_tokens",
        provider="openrouter",
    )

    assert body["model"] == "z-ai/glm-5.2"
    assert body["max_tokens"] == 900
    assert _chat_completions_url("https://openrouter.ai/api/v1") == "https://openrouter.ai/api/v1/chat/completions"


def test_chat_completions_body_supports_gemini_style_function_declarations():
    tools = [
        {
            "functionDeclarations": [
                {
                    "name": "delegate_to_team",
                    "description": "Delegate a turn.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "teammates": {
                                "type": "ARRAY",
                                "items": {
                                    "type": "OBJECT",
                                    "properties": {"person": {"type": "STRING"}},
                                },
                            },
                            "use_web_search": {"type": "BOOLEAN"},
                        },
                        "required": ["teammates", "use_web_search"],
                    },
                }
            ]
        }
    ]
    tool_config = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["delegate_to_team"]}}

    body = _chat_completions_body(
        model="deepseek/deepseek-v4-pro",
        system="Plan.",
        messages=[{"role": "user", "content": "Hei"}],
        max_tokens=800,
        temperature=0.1,
        token_param="max_tokens",
        tools=tools,
        tool_config=tool_config,
    )

    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "delegate_to_team",
                "description": "Delegate a turn.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "teammates": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {"person": {"type": "string"}},
                            },
                        },
                        "use_web_search": {"type": "boolean"},
                    },
                    "required": ["teammates", "use_web_search"],
                },
            },
        }
    ]
    assert body["tool_choice"] == {"type": "function", "function": {"name": "delegate_to_team"}}


def test_openai_tool_choice_from_gemini_config_can_require_any_tool():
    openai_tools = _openai_tools_from_gemini_tools(
        [
            {
                "functionDeclarations": [
                    {"name": "one", "parameters": {"type": "OBJECT"}},
                    {"name": "two", "parameters": {"type": "OBJECT"}},
                ]
            }
        ]
    )

    assert (
        _openai_tool_choice_from_gemini_config(
            {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["one", "two"]}},
            openai_tools,
        )
        == "required"
    )


async def test_provider_post_retries_transient_connect_error(monkeypatch):
    class RetryClient:
        def __init__(self):
            self.calls = 0

        async def post(self, url, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ConnectError("temporary", request=httpx.Request("POST", url))
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    async def no_sleep(*args, **kwargs):
        return None

    client = RetryClient()
    monkeypatch.setattr("ai_team.vertex.asyncio.sleep", no_sleep)

    response = await _post_with_retries(client, "https://api.example/test")  # type: ignore[arg-type]

    assert response.json() == {"ok": True}
    assert client.calls == 2


async def test_provider_post_does_not_retry_permanent_http_error(monkeypatch):
    class FailingClient:
        def __init__(self):
            self.calls = 0

        async def post(self, url, **kwargs):
            self.calls += 1
            return httpx.Response(400, json={"error": "bad"}, request=httpx.Request("POST", url))

    async def no_sleep(*args, **kwargs):
        return None

    client = FailingClient()
    monkeypatch.setattr("ai_team.vertex.asyncio.sleep", no_sleep)

    with pytest.raises(httpx.HTTPStatusError):
        await _post_with_retries(client, "https://api.example/test")  # type: ignore[arg-type]

    assert client.calls == 1


def test_generation_config_limits_gemini_thinking():
    assert _gemini_generation_config(model="google/gemini-3.5-flash", max_tokens=100, temperature=0.2) == {
        "maxOutputTokens": 100,
        "temperature": 0.2,
        "thinkingConfig": {"thinkingLevel": "HIGH"},
    }
    assert _gemini_generation_config(
        model="google/gemini-3.5-flash",
        max_tokens=100,
        temperature=0.2,
        thinking="low",
    ) == {
        "maxOutputTokens": 100,
        "temperature": 0.2,
        "thinkingConfig": {"thinkingLevel": "LOW"},
    }
    assert _gemini_generation_config(
        model="google/gemini-3.5-flash",
        max_tokens=100,
        temperature=0.2,
        thinking="minimal",
    ) == {
        "maxOutputTokens": 100,
        "temperature": 0.2,
        "thinkingConfig": {"thinkingLevel": "MINIMAL"},
    }
    assert _gemini_generation_config(model="google/gemini-2.5-flash", max_tokens=100, temperature=0.2) == {
        "maxOutputTokens": 100,
        "temperature": 0.2,
        "thinkingConfig": {"thinkingBudget": 1024},
    }
    assert _gemini_generation_config(model="google/gemini-2.5-pro", max_tokens=100, temperature=0.2) == {
        "maxOutputTokens": 100,
        "temperature": 0.2,
        "thinkingConfig": {"thinkingBudget": 1024},
    }
    assert _gemini_generation_config(
        model="google/gemini-2.5-pro",
        max_tokens=100,
        temperature=0.2,
        thinking="minimal",
    ) == {
        "maxOutputTokens": 100,
        "temperature": 0.2,
        "thinkingConfig": {"thinkingBudget": 128},
    }
    assert _gemini_generation_config(model="deepseek-ai/deepseek-v3.2-maas", max_tokens=100, temperature=0.2) == {
        "maxOutputTokens": 100,
        "temperature": 0.2,
    }
