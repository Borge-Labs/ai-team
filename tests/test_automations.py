from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from ai_team.automations import (
    automation_due_prompt,
    _get_observed_public_url,
    next_run_after,
    parse_automation_control,
)
from ai_team.bounded_http import MAX_PUBLIC_RESPONSE_BYTES, PublicResponseTooLarge
from ai_team.orchestrator import TeamOrchestrator, _get_public_url
from ai_team.settings import Settings


def test_parse_automation_control():
    assert parse_automation_control("aktiver abc12345").action == "activate"
    assert parse_automation_control("avbryt abc12345").action == "cancel"
    assert parse_automation_control("helt vanlig chat") is None


def test_next_daily_run_rolls_to_tomorrow_after_time():
    next_run = next_run_after(
        schedule_kind="daily",
        interval_minutes=None,
        time_of_day="09:00",
        timezone="Europe/Oslo",
        after=datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
    )

    assert next_run == datetime(2026, 6, 2, 7, 0, tzinfo=UTC)


def test_automation_due_prompt_is_notify_only():
    class Automation:
        title = "Check launch page"
        task_prompt = "Check https://example.com every hour"
        kind = "watcher"
        action_policy = "notify_only"
        metadata = {"urls": ["https://example.com"]}

    prompt = automation_due_prompt(Automation())

    assert "report in Slack only" in prompt
    assert "https://example.com" in prompt


def test_runtime_compatibility_ddl_honors_external_migration_management():
    class FakeDatabase:
        def __init__(self):
            self.ddl_calls = 0

        def ensure_automation_schema(self):
            self.ddl_calls += 1

    db = FakeDatabase()
    orchestrator = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", CONFIG_PATH="starter-config", AI_TEAM_RUN_MIGRATIONS=False),
        db=db,  # type: ignore[arg-type]
        slack=object(),  # type: ignore[arg-type]
        vertex=object(),  # type: ignore[arg-type]
        artifacts=object(),  # type: ignore[arg-type]
    )

    orchestrator._ensure_automation_schema_if_enabled()

    assert db.ddl_calls == 0


async def test_observed_url_redirect_target_is_validated_before_following(monkeypatch):
    async def fake_validate_public_url(url):
        if "127.0.0.1" in url:
            raise ValueError("blocked private redirect")
        return url

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
                302,
                headers={"location": "http://127.0.0.1:8080/debug"},
                request=request,
            )

    monkeypatch.setattr("ai_team.automations.validate_public_url", fake_validate_public_url)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="blocked private redirect"):
            await _get_observed_public_url(client, "https://example.com/start", headers={})

    assert calls == ["https://example.com/start"]


@pytest.mark.parametrize(
    ("getter", "validate_target"),
    [
        (_get_observed_public_url, "ai_team.automations.validate_public_url"),
        (_get_public_url, "ai_team.orchestrator.validate_public_url"),
    ],
)
async def test_public_url_paths_reject_declared_oversized_response(monkeypatch, getter, validate_target):
    async def allow(url):
        return url

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-length": str(MAX_PUBLIC_RESPONSE_BYTES + 1)},
            request=request,
        )

    monkeypatch.setattr(validate_target, allow)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PublicResponseTooLarge, match="byte limit"):
            if getter is _get_observed_public_url:
                await getter(client, "https://example.com/large", headers={})
            else:
                await getter(client, "https://example.com/large")


@pytest.mark.parametrize(
    ("getter", "validate_target"),
    [
        (_get_observed_public_url, "ai_team.automations.validate_public_url"),
        (_get_public_url, "ai_team.orchestrator.validate_public_url"),
    ],
)
async def test_public_url_paths_stop_chunked_body_at_shared_byte_cap(monkeypatch, getter, validate_target):
    class OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a" * MAX_PUBLIC_RESPONSE_BYTES
            yield b"b"

    async def allow(url):
        return url

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=OversizedStream(), request=request)

    monkeypatch.setattr(validate_target, allow)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PublicResponseTooLarge, match="byte limit"):
            if getter is _get_observed_public_url:
                await getter(client, "https://example.com/chunked", headers={})
            else:
                await getter(client, "https://example.com/chunked")
