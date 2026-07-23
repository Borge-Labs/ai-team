from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_team.orchestrator import TeamOrchestrator
from ai_team.settings import Settings
from ai_team.vertex import GeneratedImage


class BudgetDatabase:
    def __init__(self, usage: float) -> None:
        self.usage = usage
        self.usage_queries: list[dict[str, object]] = []
        self.usage_records: list[dict[str, object]] = []
        self.messages = []

    def usage_today_usd(self, *, local_day, timezone_name):
        self.usage_queries.append({"local_day": local_day, "timezone_name": timezone_name})
        return self.usage

    def record_usage(self, **kwargs):
        self.usage_records.append(kwargs)

    @contextmanager
    def daily_kickoff_lock(self):
        yield True

    def daily_kickoff_exists(self, **kwargs):
        del kwargs
        return False

    def store_message(self, message):
        self.messages.append(message)


def make_team(*, usage: float, image_enabled: bool = False) -> tuple[TeamOrchestrator, BudgetDatabase]:
    db = BudgetDatabase(usage)
    settings = Settings(
        DATABASE_URL="",
        CONFIG_PATH="starter-config",
        SLACK_BOARDROOM_CHANNEL_ID="C1",
        AI_TEAM_TIMEZONE="Europe/Oslo",
        AI_TEAM_DAILY_BUDGET_USD=3.0,
        AI_TEAM_IMAGE_GENERATION_ENABLED=image_enabled,
        AI_TEAM_IMAGE_ESTIMATED_COST_USD=0.07,
    )
    post_message = AsyncMock(return_value={})
    team = TeamOrchestrator(
        settings=settings,
        db=db,  # type: ignore[arg-type]
        slack=SimpleNamespace(post_message=post_message, upload_file=AsyncMock()),  # type: ignore[arg-type]
        vertex=SimpleNamespace(chat=AsyncMock(), generate_image=AsyncMock()),  # type: ignore[arg-type]
        artifacts=SimpleNamespace(store=lambda **kwargs: SimpleNamespace(filename=kwargs["filename"], gcs_uri="gs://draft")),  # type: ignore[arg-type]
    )
    return team, db


async def test_daily_kickoff_budget_preflight_uses_local_day_and_starts_no_model_round(monkeypatch):
    team, db = make_team(usage=3.0)
    run_kickoff = AsyncMock()
    monkeypatch.setattr(team, "_run_daily_kickoff", run_kickoff)

    await team.daily_kickoff(today=date(2026, 7, 11))

    run_kickoff.assert_not_awaited()
    team.vertex.chat.assert_not_awaited()
    team.slack.post_message.assert_awaited_once()
    assert "No new model call" in team.slack.post_message.await_args.kwargs["text"]
    assert db.usage_queries == [{"local_day": date(2026, 7, 11), "timezone_name": "Europe/Oslo"}]


async def test_terminal_dev_team_report_budget_denial_returns_deterministic_fallback(monkeypatch):
    team, _db = make_team(usage=9.0)
    monkeypatch.setattr("ai_team.orchestrator._dev_team_completion_report_context", lambda *args: "verified report")

    text, model = await team._dev_team_terminal_watch_report(
        job={"id": "123e4567-e89b-12d3-a456-426614174000", "status": "completed", "title": "Done"},
        events=[],
        persona_id="architect",
    )

    team.vertex.chat.assert_not_awaited()
    assert "completed" in text
    assert model is None


async def test_image_action_budget_denial_is_visible_and_generates_nothing():
    team, db = make_team(usage=3.0, image_enabled=True)

    await team.generate_image_from_action(channel_id="C1", thread_ts="1.0", prompt="draft")

    team.vertex.generate_image.assert_not_awaited()
    team.slack.post_message.assert_awaited_once()
    assert "was not started" in team.slack.post_message.await_args.kwargs["text"]
    assert db.usage_records == []


async def test_image_action_rejects_missing_or_disallowed_channel_before_provider_call():
    team, db = make_team(usage=0.0, image_enabled=True)

    await team.generate_image_from_action(channel_id="", thread_ts="1.0", prompt="draft")
    await team.generate_image_from_action(channel_id="C_OTHER", thread_ts="1.0", prompt="draft")

    team.vertex.generate_image.assert_not_awaited()
    team.slack.post_message.assert_not_awaited()
    assert db.usage_queries == []


async def test_daily_kickoff_rejects_primary_channel_outside_allowlist():
    team = object.__new__(TeamOrchestrator)
    team.settings = SimpleNamespace(
        primary_slack_channel_id="C_BAD",
        is_slack_channel_allowed=lambda channel_id: False,
    )

    with pytest.raises(RuntimeError, match="not in the Slack channel allow-list"):
        await TeamOrchestrator.daily_kickoff(team, today=date(2026, 7, 11))


async def test_successful_image_generation_records_configured_fixed_estimate_before_delivery():
    team, db = make_team(usage=0.0, image_enabled=True)
    team.vertex.generate_image.return_value = GeneratedImage(
        bytes_data=b"png",
        mime_type="image/png",
        model="imagen/test",
    )

    await team.generate_image_from_action(channel_id="C1", thread_ts="1.0", prompt="draft")

    assert len(db.usage_records) == 1
    usage = db.usage_records[0]
    assert usage["model"] == "imagen/test"
    assert usage["input_tokens"] == usage["output_tokens"] == 0
    assert usage["estimated_cost_usd"] == 0.07
    assert usage["metadata"] == {
        "kind": "image_generation_fixed_estimate",
        "channel_id": "C1",
        "thread_ts": "1.0",
        "estimate_source": "AI_TEAM_IMAGE_ESTIMATED_COST_USD",
        "provider_reported_tokens": False,
        "provider_reported_cost": False,
    }
    team.slack.upload_file.assert_awaited_once()
