from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from .personas import PERSONAS


SLACK_API = "https://slack.com/api"
logger = logging.getLogger(__name__)

PERSONA_ICONS = {
    "chair": ":spiral_note_pad:",
    "product": ":compass:",
    "craft": ":art:",
    "editor": ":newspaper:",
    "growth": ":chart_with_upwards_trend:",
    "user_insight": ":busts_in_silhouette:",
    "design": ":art:",
    "frontend": ":desktop_computer:",
    "sources": ":mag:",
    "architect": ":building_construction:",
    "business": ":moneybag:",
    "legal": ":memo:",
    "skeptic": ":thinking_face:",
    "advisor": ":briefcase:",
    "gpt_advisor": ":gem:",
}


@dataclass(frozen=True)
class SlackFile:
    id: str
    name: str
    mimetype: str
    url_private: str
    size: int = 0


class SlackClient:
    def __init__(self, *, bot_token: str = "", listener_token: str = "", persona_tokens: dict[str, str]):
        self.bot_token = bot_token
        self.listener_token = listener_token or bot_token
        self.persona_tokens = {key: value for key, value in persona_tokens.items() if value}
        self._persona_user_id_cache: dict[str, str] | None = None

    def token_for_persona(self, persona_id: str) -> str:
        token = self.persona_tokens.get(persona_id) or self.bot_token
        if not token:
            raise RuntimeError(f"Slack bot token for persona {persona_id!r} is not configured")
        return token

    async def post_message(
        self,
        *,
        persona_id: str,
        channel: str,
        text: str,
        thread_ts: str | None = None,
        blocks: list[dict[str, Any]] | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        token = self.token_for_persona(persona_id)
        body: dict[str, Any] = {"channel": channel, "text": text}
        if token == self.bot_token:
            persona = PERSONAS.get(persona_id)
            if persona:
                body["username"] = _persona_display_name(persona_id, model=model)
                body["icon_emoji"] = PERSONA_ICONS.get(persona_id, ":speech_balloon:")
        if thread_ts:
            body["thread_ts"] = thread_ts
        if blocks:
            body["blocks"] = blocks
        return await self._post("chat.postMessage", token=token, json_body=body)

    async def persona_user_ids(self) -> dict[str, str]:
        if self._persona_user_id_cache is not None:
            return dict(self._persona_user_id_cache)
        user_ids: dict[str, str] = {}
        for persona_id, token in self.persona_tokens.items():
            if not token or token == self.bot_token:
                continue
            payload = await self._post("auth.test", token=token)
            user_id = str(payload.get("user_id") or "").strip()
            if user_id:
                user_ids[persona_id] = user_id
        self._persona_user_id_cache = user_ids
        return dict(user_ids)

    async def get_file_info(self, file_id: str) -> SlackFile:
        if not self.listener_token:
            raise RuntimeError("Slack listener/bot token is not configured")
        payload = await self._post("files.info", token=self.listener_token, data={"file": file_id})
        file_obj = payload.get("file") or {}
        return SlackFile(
            id=str(file_obj.get("id") or file_id),
            name=str(file_obj.get("name") or file_obj.get("title") or file_id),
            mimetype=str(file_obj.get("mimetype") or ""),
            url_private=str(file_obj.get("url_private_download") or file_obj.get("url_private") or ""),
            size=int(file_obj.get("size") or 0),
        )

    async def download_file(self, file_info: SlackFile, *, max_bytes: int = 10_000_000) -> bytes:
        if not file_info.url_private:
            raise RuntimeError(f"Slack file {file_info.id} does not expose a private download URL")
        if not self.listener_token:
            raise RuntimeError("Slack listener/bot token is not configured")
        if file_info.size and file_info.size > max_bytes:
            raise RuntimeError(f"Slack file {file_info.id} exceeds the configured size limit")
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            async with client.stream(
                "GET",
                file_info.url_private,
                headers={"Authorization": f"Bearer {self.listener_token}"},
            ) as response:
                response.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError(f"Slack file {file_info.id} exceeds the configured size limit")
                    chunks.append(chunk)
                return b"".join(chunks)

    async def channel_info(self, channel_id: str) -> dict[str, Any]:
        if not self.bot_token:
            raise RuntimeError("Slack bot token is not configured")
        payload = await self._post("conversations.info", token=self.bot_token, data={"channel": channel_id})
        channel = payload.get("channel")
        return channel if isinstance(channel, dict) else {}

    async def create_public_channel(self, name: str) -> dict[str, Any]:
        if not self.bot_token:
            raise RuntimeError("Slack bot token is not configured")
        payload = await self._post(
            "conversations.create",
            token=self.bot_token,
            data={"name": name, "is_private": "false"},
        )
        channel = payload.get("channel")
        return channel if isinstance(channel, dict) else {}

    async def rename_channel(self, channel_id: str, name: str) -> dict[str, Any]:
        if not self.bot_token:
            raise RuntimeError("Slack bot token is not configured")
        payload = await self._post("conversations.rename", token=self.bot_token, data={"channel": channel_id, "name": name})
        channel = payload.get("channel")
        return channel if isinstance(channel, dict) else {}

    async def set_channel_topic(self, channel_id: str, topic: str) -> dict[str, Any]:
        if not self.bot_token:
            raise RuntimeError("Slack bot token is not configured")
        return await self._post("conversations.setTopic", token=self.bot_token, data={"channel": channel_id, "topic": topic})

    async def set_channel_purpose(self, channel_id: str, purpose: str) -> dict[str, Any]:
        if not self.bot_token:
            raise RuntimeError("Slack bot token is not configured")
        return await self._post(
            "conversations.setPurpose",
            token=self.bot_token,
            data={"channel": channel_id, "purpose": purpose},
        )

    async def upload_file(
        self,
        *,
        persona_id: str,
        channel: str,
        filename: str,
        content: bytes,
        mime_type: str,
        initial_comment: str,
        thread_ts: str | None = None,
    ) -> dict[str, Any]:
        token = self.token_for_persona(persona_id)
        upload = await self._post(
            "files.getUploadURLExternal",
            token=token,
            data={
                "filename": filename,
                "length": str(len(content)),
            },
        )
        upload_url = upload.get("upload_url")
        file_id = upload.get("file_id")
        if not upload_url or not file_id:
            raise RuntimeError("Slack did not return upload_url and file_id")
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await client.post(
                upload_url,
                content=content,
                headers={"Content-Type": mime_type or "application/octet-stream"},
            )
            response.raise_for_status()
        complete_body: dict[str, Any] = {
            "channel_id": channel,
            "files": json.dumps([{"id": file_id, "title": filename}]),
            "initial_comment": initial_comment,
        }
        if thread_ts:
            complete_body["thread_ts"] = thread_ts
        return await self._post("files.completeUploadExternal", token=token, data=complete_body)

    async def _post(
        self,
        method: str,
        *,
        token: str,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] | None = None
        async with httpx.AsyncClient(timeout=60.0) as client:
            for attempt in range(4):
                try:
                    response = await client.post(
                        f"{SLACK_API}/{method}",
                        headers={"Authorization": f"Bearer {token}"},
                        json=json_body,
                        data=data,
                    )
                    if response.status_code == 429:
                        await _sleep_before_slack_retry(response, attempt)
                        continue
                    response.raise_for_status()
                    payload = response.json()
                    break
                except httpx.ConnectError:
                    if attempt >= 3:
                        raise
                    logger.warning("slack_connect_retry", extra={"method": method, "attempt": attempt + 1})
                    await asyncio.sleep(0.4 * (2**attempt))
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in {500, 502, 503, 504} or attempt >= 3:
                        raise
                    logger.warning(
                        "slack_http_retry",
                        extra={"method": method, "attempt": attempt + 1, "status_code": exc.response.status_code},
                    )
                    await asyncio.sleep(0.4 * (2**attempt))
        if payload is None:
            raise RuntimeError(f"Slack API {method} did not return a response payload")
        if not payload.get("ok"):
            raise RuntimeError(f"Slack API {method} failed: {payload}")
        return payload


async def _sleep_before_slack_retry(response: httpx.Response, attempt: int) -> None:
    retry_after = response.headers.get("Retry-After")
    try:
        delay = float(retry_after) if retry_after else 0.4 * (2**attempt)
    except ValueError:
        delay = 0.4 * (2**attempt)
    await asyncio.sleep(min(max(delay, 0.1), 8.0))


def _persona_display_name(persona_id: str, *, model: str | None = None) -> str:
    persona = PERSONAS.get(persona_id)
    base_name = persona.display_name if persona else persona_id
    label = _model_display_label(model or "")
    return f"{base_name} ({label})" if label else base_name


def _model_display_label(model: str) -> str:
    clean = model.strip().lower()
    if not clean:
        return ""
    if "mimo" in clean or clean.startswith("xiaomi/"):
        return "mimo"
    if "deepseek" in clean or clean.startswith("ds-"):
        return "ds"
    if "glm" in clean or clean.startswith(("z-ai/", "zhipu/")):
        return "glm"
    if "claude" in clean or clean.startswith("anthropic/"):
        if "opus" in clean:
            return "opus"
        if "sonnet" in clean:
            return "sonnet"
        return "claude"
    if "gpt-oss" in clean:
        return "gpt-oss"
    if "gpt" in clean or clean.startswith("openai/"):
        return "gpt-pro" if "pro" in clean else "gpt"
    if "gemini" in clean or clean.startswith("google/"):
        return "gemini"
    if clean.startswith("local/") or "local-ai" in clean:
        return "local"
    if "qwen" in clean:
        return "qwen"
    if "kimi" in clean or clean.startswith("moonshotai/"):
        return "kimi"
    if "minimax" in clean:
        return "minimax"
    return ""
