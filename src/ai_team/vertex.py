from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import google.auth
import google.auth.transport.requests
import httpx

from .personal_data_guard import guard_chat_payload


VERTEX_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
RETRYABLE_HTTP_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504, 529}
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelResponse:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class GeneratedImage:
    bytes_data: bytes
    mime_type: str
    model: str
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class WebResearchSource:
    title: str
    url: str
    domain: str


@dataclass(frozen=True)
class WebResearchResponse:
    text: str
    model: str
    sources: list[WebResearchSource]
    input_tokens: int = 0
    output_tokens: int = 0
    raw: dict[str, Any] | None = None


class VertexClient:
    def __init__(
        self,
        *,
        project_id: str,
        location: str = "global",
        openai_api_key: str = "",
        anthropic_api_key: str = "",
        deepseek_api_key: str = "",
        deepseek_base_url: str = "https://api.deepseek.com",
        mimo_api_key: str = "",
        mimo_base_url: str = "https://api.xiaomimimo.com/v1",
        openrouter_api_key: str = "",
        openrouter_base_url: str = "https://openrouter.ai/api/v1",
        local_ai_base_url: str = "",
        local_ai_api_key: str = "",
        embedding_base_url: str = "",
        embedding_api_key: str = "",
        web_research_gateway_url: str = "",
        personal_data_egress: str = "redact",
    ):
        self.project_id = project_id
        self.location = location or "global"
        self.openai_api_key = openai_api_key
        self.anthropic_api_key = anthropic_api_key
        self.deepseek_api_key = deepseek_api_key
        self.deepseek_base_url = deepseek_base_url.rstrip("/")
        self.mimo_api_key = mimo_api_key
        self.mimo_base_url = mimo_base_url.rstrip("/")
        self.openrouter_api_key = openrouter_api_key
        self.openrouter_base_url = openrouter_base_url.rstrip("/")
        self.local_ai_base_url = local_ai_base_url.rstrip("/")
        self.local_ai_api_key = local_ai_api_key
        self.embedding_base_url = embedding_base_url.rstrip("/")
        self.embedding_api_key = embedding_api_key
        self.web_research_gateway_url = web_research_gateway_url.rstrip("/")
        self.personal_data_egress = (personal_data_egress or "redact").strip().lower()
        self._credentials = None
        self._token = ""
        self._token_expiry = datetime.min

    def _api_host(self) -> str:
        if self.location == "global":
            return "https://aiplatform.googleapis.com"
        if self.location in {"eu", "us"}:
            return f"https://aiplatform.{self.location}.rep.googleapis.com"
        return f"https://{self.location}-aiplatform.googleapis.com"

    def _refresh_token_sync(self) -> str:
        if self._token and self._token_expiry > datetime.utcnow() + timedelta(minutes=5):
            return self._token
        if not self.project_id:
            raise RuntimeError(
                "Vertex/GCP access requires an explicit VERTEX_PROJECT or GOOGLE_CLOUD_PROJECT"
            )
        if self._credentials is None:
            self._credentials, _ = google.auth.default(scopes=[VERTEX_SCOPE])
        request = google.auth.transport.requests.Request()
        self._credentials.refresh(request)
        self._token = str(self._credentials.token)
        expiry = getattr(self._credentials, "expiry", None)
        self._token_expiry = expiry if isinstance(expiry, datetime) else datetime.utcnow() + timedelta(minutes=30)
        return self._token

    async def _headers(self) -> dict[str, str]:
        token = await asyncio.to_thread(self._refresh_token_sync)
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def _google_model(self, model: str) -> str:
        return model.split("/", 1)[1] if model.startswith("google/") else model

    def _generate_content_url(self, model: str, *, api_version: str = "v1") -> str:
        publisher, model_id = _publisher_model(model)
        return (
            f"{self._api_host()}/{api_version}/projects/{self.project_id}/locations/{self.location}"
            f"/publishers/{publisher}/models/{model_id}:generateContent"
        )

    def _claude_url(self, model: str) -> str:
        model_id = model.split("/", 1)[1] if model.startswith("anthropic/") else model
        return (
            f"{self._api_host()}/v1/projects/{self.project_id}/locations/{self.location}"
            f"/publishers/anthropic/models/{model_id}:streamRawPredict"
        )

    def _predict_url(self, model: str) -> str:
        model_id = self._google_model(model)
        return (
            f"{self._api_host()}/v1/projects/{self.project_id}/locations/{self.location}"
            f"/publishers/google/models/{model_id}:predict"
        )

    async def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int = 900,
        temperature: float = 0.7,
        thinking: str = "high",
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> ModelResponse:
        if _is_external_egress_model(model):
            system, messages = guard_chat_payload(
                system=system,
                messages=messages,
                model=model,
                mode=self.personal_data_egress,
                logger=logger,
            )
        if _is_openai_api_model(model):
            return await self._chat_openai(
                model=model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=thinking,
            )
        if _is_anthropic_api_model(model):
            return await self._chat_anthropic(
                model=model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        if _is_deepseek_api_model(model):
            return await self._chat_deepseek(
                model=model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=thinking,
                tools=tools,
                tool_config=tool_config,
            )
        if _is_mimo_api_model(model):
            return await self._chat_mimo(
                model=model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                tools=tools,
                tool_config=tool_config,
            )
        if _is_openrouter_api_model(model):
            return await self._chat_openrouter(
                model=model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=thinking,
                tools=tools,
                tool_config=tool_config,
            )
        if _is_local_api_model(model):
            return await self._chat_local(
                model=model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=thinking,
                tools=tools,
                tool_config=tool_config,
            )
        if model.startswith("claude-"):
            return await self._chat_vertex_claude(
                model=model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        return await self._chat_gemini(
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            thinking=thinking,
            tools=tools,
            tool_config=tool_config,
        )

    async def _chat_gemini(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        thinking: str,
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> ModelResponse:
        contents: list[dict[str, Any]] = []
        for message in messages:
            role = "model" if message.get("role") == "assistant" else "user"
            parts = []
            content = message.get("content")
            if isinstance(content, list):
                parts.extend(content)
            else:
                parts.append({"text": str(content or "")})
            contents.append({"role": role, "parts": parts})

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": _gemini_generation_config(
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=thinking,
            ),
        }
        if tools:
            body["tools"] = tools
        if tool_config:
            body["toolConfig"] = tool_config
        api_version = "v1beta1" if _has_function_declarations(tools) else "v1"
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await _post_with_retries(
                client,
                self._generate_content_url(model, api_version=api_version),
                headers=await self._headers(),
                json=body,
            )
            payload = response.json()
        text = _gemini_text(payload)
        usage = payload.get("usageMetadata") or {}
        return ModelResponse(
            text=text,
            model=model,
            input_tokens=int(usage.get("promptTokenCount") or 0),
            output_tokens=int(usage.get("candidatesTokenCount") or 0),
            raw=payload,
        )

    async def _chat_vertex_claude(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
    ) -> ModelResponse:
        body = {
            "anthropic_version": "vertex-2023-10-16",
            "system": system,
            "messages": [
                {"role": "assistant" if item.get("role") == "assistant" else "user", "content": str(item.get("content") or "")}
                for item in messages
                if str(item.get("content") or "").strip()
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await _post_with_retries(client, self._claude_url(model), headers=await self._headers(), json=body)
            raw_text = response.text
        payload = _parse_stream_raw_predict(raw_text)
        text = _claude_text(payload)
        usage = payload.get("usage") if isinstance(payload, dict) else {}
        return ModelResponse(
            text=text,
            model=model,
            input_tokens=int((usage or {}).get("input_tokens") or 0),
            output_tokens=int((usage or {}).get("output_tokens") or 0),
            raw=payload if isinstance(payload, dict) else {"raw": raw_text},
        )

    async def _chat_openai(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        thinking: str,
    ) -> ModelResponse:
        if not self.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        model_id = _provider_model_id(model)
        body: dict[str, Any] = {
            "model": model_id,
            "instructions": system,
            "input": [_openai_message(item) for item in messages if _message_has_content(item)],
            "max_output_tokens": _openai_max_output_tokens(model_id, max_tokens=max_tokens, thinking=thinking),
            "store": False,
        }
        reasoning = _openai_reasoning(model_id, thinking)
        if reasoning:
            body["reasoning"] = reasoning
        else:
            body["temperature"] = temperature
        async with httpx.AsyncClient(timeout=_openai_timeout(model_id)) as client:
            response = await _post_with_retries(
                client,
                "https://api.openai.com/v1/responses",
                headers={
                    "Authorization": f"Bearer {self.openai_api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            payload = response.json()
        usage = payload.get("usage") or {}
        return ModelResponse(
            text=_openai_text(payload),
            model=model,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            raw=payload,
        )

    async def _chat_anthropic(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
    ) -> ModelResponse:
        if not self.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not configured")
        body = _anthropic_messages_body(model=model, system=system, messages=messages, max_tokens=max_tokens)
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await _post_with_retries(
                client,
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": self.anthropic_api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            payload = response.json()
        usage = payload.get("usage") if isinstance(payload, dict) else {}
        return ModelResponse(
            text=_claude_text(payload),
            model=model,
            input_tokens=int((usage or {}).get("input_tokens") or 0),
            output_tokens=int((usage or {}).get("output_tokens") or 0),
            raw=payload,
        )

    async def _chat_deepseek(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        thinking: str,
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> ModelResponse:
        if not self.deepseek_api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is not configured")
        return await self._chat_openai_compatible(
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            api_key=self.deepseek_api_key,
            base_url=self.deepseek_base_url,
            provider="deepseek",
            token_param="max_tokens",
            thinking=thinking,
            tools=tools,
            tool_config=tool_config,
        )

    async def _chat_mimo(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> ModelResponse:
        if not self.mimo_api_key:
            raise RuntimeError("MIMO_API_KEY is not configured")
        return await self._chat_openai_compatible(
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            api_key=self.mimo_api_key,
            base_url=self.mimo_base_url,
            provider="mimo",
            token_param="max_completion_tokens",
            tools=tools,
            tool_config=tool_config,
        )

    async def _chat_openrouter(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        thinking: str,
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> ModelResponse:
        if not self.openrouter_api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not configured")
        return await self._chat_openai_compatible(
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            api_key=self.openrouter_api_key,
            base_url=self.openrouter_base_url,
            provider="openrouter",
            token_param="max_tokens",
            thinking=thinking,
            tools=tools,
            tool_config=tool_config,
        )

    async def _chat_local(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        thinking: str,
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> ModelResponse:
        if not self.local_ai_base_url:
            raise RuntimeError("AI_TEAM_LOCAL_AI_BASE_URL is not configured")
        return await self._chat_openai_compatible(
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            api_key=self.local_ai_api_key,
            base_url=self.local_ai_base_url,
            provider="local",
            token_param="max_tokens",
            thinking=thinking,
            tools=tools,
            tool_config=tool_config,
        )

    async def _chat_openai_compatible(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        api_key: str,
        base_url: str,
        provider: str,
        token_param: str,
        thinking: str = "high",
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> ModelResponse:
        body = _chat_completions_body(
            model=model,
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            token_param=token_param,
            provider=provider,
            thinking=thinking,
            tools=tools,
            tool_config=tool_config,
        )
        if provider == "deepseek" and tools and thinking.strip().lower() in {"minimal", "low"}:
            body["thinking"] = {"type": "disabled"}
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
            headers["api-key"] = api_key
        async with httpx.AsyncClient(timeout=_chat_completions_timeout(model)) as client:
            response = await _post_with_retries(
                client,
                _chat_completions_url(base_url),
                headers=headers,
                json=body,
            )
            payload = response.json()
        usage = payload.get("usage") if isinstance(payload, dict) else {}
        return ModelResponse(
            text=_chat_completions_text(payload),
            model=model,
            input_tokens=int((usage or {}).get("prompt_tokens") or (usage or {}).get("input_tokens") or 0),
            output_tokens=int((usage or {}).get("completion_tokens") or (usage or {}).get("output_tokens") or 0),
            raw={**payload, "provider": provider} if isinstance(payload, dict) else {"raw": payload, "provider": provider},
        )

    async def describe_image(
        self,
        *,
        model: str,
        prompt: str,
        image_bytes: bytes,
        mime_type: str,
    ) -> ModelResponse:
        content = [
            {"text": prompt},
            {
                "inlineData": {
                    "mimeType": mime_type,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            },
        ]
        return await self.chat(
            model=model,
            system="You analyze internal product, marketing and UI mockups. Be concrete and concise.",
            messages=[{"role": "user", "content": content}],
            max_tokens=1200,
            temperature=0.4,
            thinking="minimal",
        )

    async def describe_images(
        self,
        *,
        model: str,
        prompt: str,
        images: list[tuple[str, bytes, str]],
    ) -> ModelResponse:
        content: list[dict[str, Any]] = [{"text": prompt}]
        for label, image_bytes, mime_type in images:
            content.extend(
                [
                    {"text": f"Image: {label}"},
                    {
                        "inlineData": {
                            "mimeType": mime_type,
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        }
                    },
                ]
            )
        return await self.chat(
            model=model,
            system="You analyze internal product, marketing and UI mockups. Be concrete and concise.",
            messages=[{"role": "user", "content": content}],
            max_tokens=1200,
            temperature=0.35,
            thinking="minimal",
        )

    async def web_research(
        self,
        *,
        model: str,
        query: str,
        preferred_domains: list[str] | None = None,
        max_tokens: int = 900,
    ) -> WebResearchResponse:
        if self.web_research_gateway_url:
            return await self._web_research_gateway(
                query=query,
                preferred_domains=preferred_domains,
                max_tokens=max_tokens,
            )
        domain_hint = ""
        if preferred_domains:
            domain_hint = "\nPrefer these domains when they are relevant: " + ", ".join(preferred_domains[:12])
        prompt = (
            "Research this request using public Google Search grounding for the configured internal AI teammate room. "
            "Prioritize current facts, primary sources and concrete caveats. Keep the answer concise. "
            "Do not browse private, logged-in or customer data. Include source URLs when useful."
            f"{domain_hint}\n\nRequest:\n{query}"
        )
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "tools": [{"googleSearch": {}}],
            "generationConfig": _gemini_generation_config(
                model=model,
                max_tokens=max_tokens,
                temperature=0.2,
                thinking="low",
            ),
        }
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await _post_with_retries(client, self._generate_content_url(model), headers=await self._headers(), json=body)
            payload = response.json()
        usage = payload.get("usageMetadata") or {}
        return WebResearchResponse(
            text=_gemini_text(payload),
            model=model,
            sources=_grounding_sources(payload),
            input_tokens=int(usage.get("promptTokenCount") or 0),
            output_tokens=int(usage.get("candidatesTokenCount") or 0),
            raw=payload,
        )

    async def _web_research_gateway(
        self,
        *,
        query: str,
        preferred_domains: list[str] | None,
        max_tokens: int,
    ) -> WebResearchResponse:
        async with httpx.AsyncClient(timeout=90.0) as client:
            search_response = await _post_with_retries(
                client,
                f"{self.web_research_gateway_url}/search",
                json={"query": query, "limit": 5, "category": "general"},
                headers={"Accept": "application/json"},
            )
            search_payload = search_response.json()
            results = _prioritize_gateway_results(list(search_payload.get("results") or []), preferred_domains)
            fetched: list[dict[str, Any]] = []
            for result in results[:3]:
                url = str(result.get("url") or "").strip()
                if not url:
                    continue
                try:
                    fetch_response = await _post_with_retries(
                        client,
                        f"{self.web_research_gateway_url}/fetch",
                        json={"url": url, "max_chars": 5000},
                        headers={"Accept": "application/json"},
                    )
                    fetched.append(fetch_response.json())
                except Exception:
                    fetched.append(result)
        sources = _gateway_sources(fetched or results)
        return WebResearchResponse(
            text=_gateway_research_text(query=query, items=fetched or results, max_chars=max_tokens * 4),
            model="web-research-gateway",
            sources=sources,
            raw={"search": search_payload, "fetched": fetched, "provider": "web_research_gateway"},
        )

    async def embed_texts(self, texts: list[str], *, model: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        if not texts:
            return []
        if self.embedding_base_url:
            body = {"model": model, "input": texts}
            headers = {"Content-Type": "application/json"}
            if self.embedding_api_key:
                headers["Authorization"] = f"Bearer {self.embedding_api_key}"
            async with httpx.AsyncClient(timeout=90.0) as client:
                response = await _post_with_retries(
                    client,
                    f"{self.embedding_base_url}/embeddings",
                    headers=headers,
                    json=body,
                )
                payload = response.json()
            return _openai_compatible_embeddings(payload)
        body = {"instances": [{"content": text, "task_type": task_type} for text in texts]}
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await _post_with_retries(client, self._predict_url(model), headers=await self._headers(), json=body)
            payload = response.json()
        values: list[list[float]] = []
        for prediction in payload.get("predictions") or []:
            embedding = prediction.get("embeddings") if isinstance(prediction, dict) else None
            vector = embedding.get("values") if isinstance(embedding, dict) else None
            if isinstance(vector, list):
                values.append([float(item) for item in vector])
        return values

    async def generate_image(self, *, model: str, prompt: str, sample_count: int = 1) -> GeneratedImage:
        body = {
            "instances": [{"prompt": prompt}],
            "parameters": {"sampleCount": sample_count},
        }
        async with httpx.AsyncClient(timeout=180.0) as client:
            response = await _post_with_retries(client, self._predict_url(model), headers=await self._headers(), json=body)
            payload = response.json()
        predictions = payload.get("predictions") or []
        if not predictions:
            raise RuntimeError("Vertex image generation returned no predictions")
        first = predictions[0]
        b64_data = first.get("bytesBase64Encoded") or first.get("image", {}).get("bytesBase64Encoded")
        if not b64_data:
            raise RuntimeError("Vertex image generation response did not include image bytes")
        mime_type = first.get("mimeType") or "image/png"
        return GeneratedImage(
            bytes_data=base64.b64decode(b64_data),
            mime_type=mime_type,
            model=model,
            raw=payload,
        )


async def _post_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_attempts: int = 4,
    **kwargs: Any,
) -> httpx.Response:
    for attempt in range(max_attempts):
        try:
            response = await client.post(url, **kwargs)
            if _is_retryable_http_response(response) and attempt < max_attempts - 1:
                await _sleep_before_retry(response=response, attempt=attempt)
                continue
            response.raise_for_status()
            return response
        except (httpx.TransportError, httpx.TimeoutException):
            if attempt >= max_attempts - 1:
                raise
            logger.warning("provider_transport_retry", extra={"url": _log_safe_url(url), "attempt": attempt + 1})
            await _sleep_before_retry(response=None, attempt=attempt)
        except httpx.HTTPStatusError as exc:
            if not _is_retryable_http_response(exc.response) or attempt >= max_attempts - 1:
                raise
            logger.warning(
                "provider_http_retry",
                extra={
                    "url": _log_safe_url(url),
                    "attempt": attempt + 1,
                    "status_code": exc.response.status_code,
                },
            )
            await _sleep_before_retry(response=exc.response, attempt=attempt)
    raise RuntimeError("Provider request retry loop exhausted without response")


def _is_retryable_http_response(response: httpx.Response) -> bool:
    return response.status_code in RETRYABLE_HTTP_STATUS_CODES


def _has_function_declarations(tools: list[dict[str, Any]] | None) -> bool:
    return any(isinstance(tool, dict) and bool(tool.get("functionDeclarations")) for tool in tools or [])


async def _sleep_before_retry(*, response: httpx.Response | None, attempt: int) -> None:
    retry_after = response.headers.get("Retry-After") if response is not None else None
    try:
        delay = float(retry_after) if retry_after else 0.4 * (2**attempt)
    except ValueError:
        delay = 0.4 * (2**attempt)
    await asyncio.sleep(min(max(delay, 0.1), 8.0))


def _log_safe_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path
    if "/models/" in path:
        path = path.split("/models/", 1)[0] + "/models/..."
    return f"{parsed.netloc}{path}"


def _gemini_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for candidate in payload.get("candidates") or []:
        content = candidate.get("content") or {}
        for part in content.get("parts") or []:
            if "text" in part:
                parts.append(str(part["text"]))
    return "\n".join(parts).strip()


def _is_openai_api_model(model: str) -> bool:
    if not model.startswith("openai/"):
        return False
    return not _provider_model_id(model).endswith("-maas")


def _is_anthropic_api_model(model: str) -> bool:
    return model.startswith("anthropic/")


def _is_deepseek_api_model(model: str) -> bool:
    clean = model.strip().lower()
    return clean.startswith("deepseek/") or clean in {"deepseek-v4-pro", "deepseek-v4-flash"}


def _is_mimo_api_model(model: str) -> bool:
    clean = model.strip().lower()
    return clean.startswith(("mimo/", "xiaomi/")) or clean.startswith("mimo-v2")


def _is_openrouter_api_model(model: str) -> bool:
    return model.strip().lower().startswith("openrouter/")


def _is_local_api_model(model: str) -> bool:
    clean = model.strip().lower()
    return clean.startswith("local/")


def _is_external_egress_model(model: str) -> bool:
    """True for provider routes covered by the external text-egress guard.

    Vertex (including ``-maas`` Model Garden models) and ``local/`` models are
    excluded from this classifier. That exclusion is not a residency guarantee;
    operators must verify the configured region, endpoint and provider terms.
    """
    return (
        _is_openai_api_model(model)
        or _is_anthropic_api_model(model)
        or _is_deepseek_api_model(model)
        or _is_mimo_api_model(model)
        or _is_openrouter_api_model(model)
    )


def _provider_model_id(model: str) -> str:
    return model.split("/", 1)[1] if "/" in model else model


def _message_has_content(message: dict[str, Any]) -> bool:
    content = message.get("content")
    if isinstance(content, list):
        return any(_part_has_content(part) for part in content)
    return bool(str(content or "").strip())


def _part_has_content(part: Any) -> bool:
    if not isinstance(part, dict):
        return bool(str(part or "").strip())
    if str(part.get("text") or "").strip():
        return True
    inline = part.get("inlineData") or part.get("inline_data")
    return isinstance(inline, dict) and bool(inline.get("data"))


def _openai_message(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant" if message.get("role") == "assistant" else "user",
        "content": _openai_content(message.get("content")),
    }


def _openai_content(content: Any) -> list[dict[str, str]]:
    parts: list[dict[str, str]] = []
    for part in _content_parts(content):
        if part["kind"] == "text":
            parts.append({"type": "input_text", "text": part["text"]})
        elif part["kind"] == "image":
            parts.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{part['mime_type']};base64,{part['data']}",
                }
            )
    return parts


def _anthropic_message(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant" if message.get("role") == "assistant" else "user",
        "content": _anthropic_content(message.get("content")),
    }


def _anthropic_messages_body(
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    max_tokens: int,
) -> dict[str, Any]:
    return {
        "model": _provider_model_id(model),
        "system": system,
        "messages": [_anthropic_message(item) for item in messages if _message_has_content(item)],
        "max_tokens": max_tokens,
    }


def _anthropic_content(content: Any) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for part in _content_parts(content):
        if part["kind"] == "text":
            parts.append({"type": "text", "text": part["text"]})
        elif part["kind"] == "image":
            parts.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": part["mime_type"],
                        "data": part["data"],
                    },
                }
            )
    return parts


def _content_parts(content: Any) -> list[dict[str, str]]:
    if not isinstance(content, list):
        text = str(content or "").strip()
        return [{"kind": "text", "text": text}] if text else []
    parts: list[dict[str, str]] = []
    for item in content:
        if not isinstance(item, dict):
            text = str(item or "").strip()
            if text:
                parts.append({"kind": "text", "text": text})
            continue
        text = str(item.get("text") or "").strip()
        if text:
            parts.append({"kind": "text", "text": text})
        inline = item.get("inlineData") or item.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            parts.append(
                {
                    "kind": "image",
                    "mime_type": str(inline.get("mimeType") or inline.get("mime_type") or "image/png"),
                    "data": str(inline["data"]),
                }
            )
    return parts


def _chat_completions_body(
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    max_tokens: int,
    temperature: float,
    token_param: str,
    provider: str = "",
    thinking: str = "high",
    tools: list[dict[str, Any]] | None = None,
    tool_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    chat_messages = [{"role": "system", "content": system}]
    chat_messages.extend(_chat_completion_message(item) for item in messages if _message_has_content(item))
    body: dict[str, Any] = {
        "model": _provider_model_id(model),
        "messages": chat_messages,
        token_param: max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    openai_tools = _openai_tools_from_gemini_tools(tools)
    if openai_tools:
        body["tools"] = openai_tools
        tool_choice = _openai_tool_choice_from_gemini_config(tool_config, openai_tools)
        if tool_choice:
            body["tool_choice"] = tool_choice
    if provider == "local" and thinking.strip().lower() in {"minimal", "low"}:
        # llama.cpp/Qwen can otherwise spend the whole response budget in
        # preserved reasoning, leaving message.content empty for vision calls.
        body["chat_template_kwargs"] = {"enable_thinking": False}
    return body


def _openai_tools_from_gemini_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        for declaration in tool.get("functionDeclarations") or []:
            if not isinstance(declaration, dict):
                continue
            name = str(declaration.get("name") or "").strip()
            if not name:
                continue
            converted.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(declaration.get("description") or ""),
                        "parameters": _json_schema_for_chat_completions(declaration.get("parameters") or {}),
                    },
                }
            )
    return converted


def _json_schema_for_chat_completions(value: Any) -> Any:
    if isinstance(value, list):
        return [_json_schema_for_chat_completions(item) for item in value]
    if not isinstance(value, dict):
        return value
    converted: dict[str, Any] = {}
    for key, item in value.items():
        if key == "type" and isinstance(item, str):
            converted[key] = item.lower()
        else:
            converted[key] = _json_schema_for_chat_completions(item)
    return converted


def _openai_tool_choice_from_gemini_config(
    tool_config: dict[str, Any] | None,
    openai_tools: list[dict[str, Any]],
) -> str | dict[str, Any] | None:
    if not openai_tools:
        return None
    config = (tool_config or {}).get("functionCallingConfig") if isinstance(tool_config, dict) else None
    if not isinstance(config, dict):
        return None
    mode = str(config.get("mode") or "").strip().upper()
    if mode == "NONE":
        return "none"
    if mode == "AUTO":
        return "auto"
    if mode != "ANY":
        return None
    allowed = [str(name).strip() for name in config.get("allowedFunctionNames") or [] if str(name).strip()]
    available = {
        str((tool.get("function") or {}).get("name") or "")
        for tool in openai_tools
        if isinstance(tool.get("function"), dict)
    }
    allowed = [name for name in allowed if name in available]
    if len(allowed) == 1:
        return {"type": "function", "function": {"name": allowed[0]}}
    return "required"


def _chat_completion_message(message: dict[str, Any]) -> dict[str, Any]:
    content = _chat_completion_content(message.get("content"))
    return {
        "role": "assistant" if message.get("role") == "assistant" else "user",
        "content": content,
    }


def _chat_completion_content(content: Any) -> str | list[dict[str, Any]]:
    parts = _content_parts(content)
    if not parts:
        return ""
    if all(part["kind"] == "text" for part in parts):
        return "\n".join(part["text"] for part in parts if part["text"].strip())
    converted: list[dict[str, Any]] = []
    for part in parts:
        if part["kind"] == "text":
            converted.append({"type": "text", "text": part["text"]})
        elif part["kind"] == "image":
            converted.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{part['mime_type']};base64,{part['data']}",
                        "detail": "high",
                    },
                }
            )
    return converted


def _openai_reasoning(model_id: str, thinking: str) -> dict[str, str] | None:
    lower = model_id.lower()
    if not (lower.startswith("gpt-5") or lower.startswith("o")):
        return None
    effort = {
        "minimal": "minimal",
        "low": "low",
        "medium": "medium",
        "high": "high",
    }.get(thinking.strip().lower(), "high")
    return {"effort": effort}


def _openai_max_output_tokens(model_id: str, *, max_tokens: int, thinking: str) -> int:
    if _openai_reasoning(model_id, thinking):
        return max(max_tokens, 1800)
    return max_tokens


def _openai_timeout(model_id: str) -> float:
    return 420.0 if model_id.lower().endswith("-pro") else 180.0


def _openai_text(payload: dict[str, Any]) -> str:
    output_text = payload.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()
    parts: list[str] = []
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            text = content.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text)
    return "\n".join(parts).strip()


def _chat_completions_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    if clean.endswith("/v1"):
        return f"{clean}/chat/completions"
    return f"{clean}/v1/chat/completions"


def _chat_completions_timeout(model: str) -> float:
    model_id = _provider_model_id(model).lower()
    if model_id.endswith("-pro") or model_id.endswith(".5-pro"):
        return 240.0
    return 180.0


def _chat_completions_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            parts.extend(_message_content_texts(message.get("content")))
        delta = choice.get("delta")
        if isinstance(delta, dict):
            parts.extend(_message_content_texts(delta.get("content")))
    return "\n".join(part for part in parts if part.strip()).strip()


def _message_content_texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [_strip_inline_reasoning(content)]
    if isinstance(content, list):
        texts: list[str] = []
        for item in content:
            if isinstance(item, str):
                texts.append(_strip_inline_reasoning(item))
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    texts.append(_strip_inline_reasoning(text))
        return texts
    return []


def _strip_inline_reasoning(text: str) -> str:
    clean = re.sub(r"<think>.*?</think>", "", text, flags=re.I | re.S)
    clean = re.sub(r"^\s*<think>.*", "", clean, flags=re.I | re.S)
    return clean.strip()


def _gemini_generation_config(*, model: str, max_tokens: int, temperature: float, thinking: str = "high") -> dict[str, Any]:
    config: dict[str, Any] = {
        "maxOutputTokens": max_tokens,
        "temperature": temperature,
    }
    model_id = model.split("/", 1)[1] if model.startswith("google/") else model
    lower = model_id.lower()
    thinking_mode = thinking.strip().lower()
    if lower.startswith("gemini-3"):
        levels = {
            "minimal": "MINIMAL",
            "low": "LOW",
            "medium": "MEDIUM",
            "high": "HIGH",
        }
        config["thinkingConfig"] = {"thinkingLevel": levels.get(thinking_mode, "HIGH")}
    elif lower.startswith("gemini-2.5"):
        budgets = {
            "minimal": 128,
            "low": 256,
            "medium": 512,
            "high": 1024,
        }
        if lower.startswith(("gemini-2.5-flash", "gemini-2.5-flash-lite")) and thinking_mode == "minimal":
            config["thinkingConfig"] = {"thinkingBudget": 0}
        else:
            config["thinkingConfig"] = {"thinkingBudget": budgets.get(thinking_mode, 1024)}
    return config


def _publisher_model(model: str) -> tuple[str, str]:
    if "/" not in model:
        return "google", model
    publisher, model_id = model.split("/", 1)
    return publisher, model_id


def _grounding_sources(payload: dict[str, Any]) -> list[WebResearchSource]:
    sources: list[WebResearchSource] = []
    seen: set[str] = set()
    for candidate in payload.get("candidates") or []:
        grounding = candidate.get("groundingMetadata") or {}
        for chunk in grounding.get("groundingChunks") or []:
            web = chunk.get("web") if isinstance(chunk, dict) else None
            if not isinstance(web, dict):
                continue
            url = str(web.get("uri") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            parsed = urlparse(url)
            domain = str(web.get("domain") or parsed.netloc or "").strip()
            title = str(web.get("title") or domain or url).strip()
            sources.append(WebResearchSource(title=title, url=url, domain=domain))
    return sources


def _openai_compatible_embeddings(payload: dict[str, Any]) -> list[list[float]]:
    values: list[list[float]] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        vector = item.get("embedding")
        if isinstance(vector, list):
            values.append([float(value) for value in vector])
    return values


def _prioritize_gateway_results(
    results: list[dict[str, Any]],
    preferred_domains: list[str] | None,
) -> list[dict[str, Any]]:
    domains = [domain.strip().casefold() for domain in preferred_domains or [] if domain.strip()]
    if not domains:
        return results

    def rank(item: dict[str, Any]) -> tuple[int, str]:
        host = urlparse(str(item.get("url") or "")).hostname or ""
        clean_host = host.casefold()
        preferred = any(clean_host == domain or clean_host.endswith(f".{domain}") for domain in domains)
        return (0 if preferred else 1, clean_host)

    return sorted(results, key=rank)


def _gateway_sources(items: list[dict[str, Any]]) -> list[WebResearchSource]:
    sources: list[WebResearchSource] = []
    seen: set[str] = set()
    for item in items:
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        parsed = urlparse(url)
        title = str(item.get("title") or parsed.netloc or url).strip()
        sources.append(WebResearchSource(title=title, url=url, domain=parsed.netloc))
    return sources


def _gateway_research_text(*, query: str, items: list[dict[str, Any]], max_chars: int) -> str:
    parts = [f"Public web context from the configured web research gateway for query: {query}"]
    for index, item in enumerate(items[:5], start=1):
        title = str(item.get("title") or item.get("url") or f"Result {index}").strip()
        url = str(item.get("url") or "").strip()
        content = str(
            item.get("markdown")
            or item.get("content_markdown")
            or item.get("preview")
            or item.get("content_preview")
            or item.get("snippet")
            or ""
        ).strip()
        if len(content) > max_chars:
            content = content[: max(0, max_chars - 20)].rstrip() + "\n...truncated..."
        parts.append(f"[{index}] {title}\nURL: {url}\n{content}".strip())
    return "\n\n".join(parts).strip()


def _parse_stream_raw_predict(raw_text: str) -> dict[str, Any]:
    latest: dict[str, Any] = {}
    merged_text: list[str] = []
    for line in raw_text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        if clean.startswith("data:"):
            clean = clean[5:].strip()
        if clean == "[DONE]":
            continue
        try:
            event = json.loads(clean)
        except json.JSONDecodeError:
            continue
        latest = event if isinstance(event, dict) else latest
        if isinstance(event, dict):
            delta = event.get("delta") or {}
            if isinstance(delta, dict) and delta.get("text"):
                merged_text.append(str(delta["text"]))
            if event.get("type") == "content_block_delta" and isinstance(delta, dict) and delta.get("text"):
                merged_text.append(str(delta["text"]))
    if merged_text and "content" not in latest:
        latest["content"] = [{"type": "text", "text": "".join(merged_text)}]
    return latest


def _claude_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in payload.get("content") or []:
        if isinstance(item, dict) and item.get("text"):
            parts.append(str(item["text"]))
    if parts:
        return "\n".join(parts).strip()
    if payload.get("text"):
        return str(payload["text"]).strip()
    return ""
