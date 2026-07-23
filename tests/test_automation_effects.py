from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_team.orchestrator import (
    AI_DEV_TEAM_TOOL_NAME,
    AUTOMATION_TOOL_NAME,
    BROWSER_CAPTURE_TOOL_NAME,
    EffectContext,
    GITHUB_CONTEXT_TOOL_NAME,
    PERSONAS,
    PersonaToolRuntime,
    RoutingDecision,
    SlackMessageEvent,
    TeamOrchestrator,
    WEB_SEARCH_TOOL_NAME,
    _effect_context_for_event,
    _persona_runtime_tool_names,
    _routing_for_effect_context,
)
from ai_team.settings import Settings
from ai_team.vertex import ModelResponse


class MinimalDatabase:
    def __init__(self):
        self.messages = []

    def store_message(self, message):
        self.messages.append(message)

    def usage_today_usd(self, *, local_day, timezone_name):
        del local_day, timezone_name
        return 0.0

    def record_usage(self, **kwargs):
        return None


def _team() -> TeamOrchestrator:
    return TeamOrchestrator(
        settings=Settings(
            DATABASE_URL="",
            CONFIG_PATH="starter-config",
            SLACK_BOARDROOM_CHANNEL_ID="C1",
            AI_TEAM_AUTOMATIONS_ENABLED=True,
            AI_TEAM_WEB_CAPTURE_ENABLED=False,
        ),
        db=MinimalDatabase(),  # type: ignore[arg-type]
        slack=object(),  # type: ignore[arg-type]
        vertex=object(),  # type: ignore[arg-type]
        artifacts=object(),  # type: ignore[arg-type]
    )


def _scheduler_event(text: str, *, files=None) -> SlackMessageEvent:
    return SlackMessageEvent(
        channel_id="C1",
        message_ts="automation:run-1",
        thread_ts="100.200",
        text=text,
        user_id="automation",
        bot_id=None,
        files=list(files or []),
        raw_event={"automation_run": True, "source": "automation_scheduler"},
    )


def _human_event(text: str, *, files=None) -> SlackMessageEvent:
    return SlackMessageEvent(
        channel_id="C1",
        message_ts="200.300",
        thread_ts=None,
        text=text,
        user_id="U1",
        bot_id=None,
        files=list(files or []),
        raw_event={},
    )


def test_browser_capture_setting_defaults_disabled(monkeypatch):
    monkeypatch.delenv("AI_TEAM_WEB_CAPTURE_ENABLED", raising=False)

    assert Settings(DATABASE_URL="", _env_file=None).ai_team_web_capture_enabled is False


def test_optional_model_and_effect_surfaces_default_disabled(monkeypatch):
    for name in (
        "AI_TEAM_WEB_SEARCH_ENABLED",
        "AI_TEAM_EXPERT_CONSULT_ENABLED",
        "AI_TEAM_AUTOMATIONS_ENABLED",
        "AI_TEAM_MEMORY_CURATOR_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = Settings(DATABASE_URL="", _env_file=None)

    assert settings.ai_team_web_search_enabled is False
    assert settings.ai_team_expert_consult_enabled is False
    assert settings.ai_team_automations_enabled is False
    assert settings.ai_team_memory_curator_enabled is False


@pytest.mark.parametrize(
    ("text", "files"),
    [
        ("Update GitHub README.md.\nCONFIRM GITHUB WRITE", []),
        ("Remember the new team direction.", []),
        ("Analyze this image.", [{"id": "F1"}]),
    ],
)
async def test_daily_budget_gate_precedes_every_model_consuming_direct_handler(monkeypatch, text, files):
    team = _team()
    team.db.usage_today_usd = lambda **_kwargs: 999.0  # type: ignore[method-assign]
    post_message = AsyncMock()
    team.slack = SimpleNamespace(post_message=post_message)  # type: ignore[assignment]
    dev = AsyncMock(return_value=False)
    automation = AsyncMock(return_value=False)
    files_handler = AsyncMock()
    repo = AsyncMock()
    doc = AsyncMock()
    route = AsyncMock()
    monkeypatch.setattr(team, "_handle_dev_team_request", dev)
    monkeypatch.setattr(team, "_handle_automation_control", automation)
    monkeypatch.setattr(team, "_handle_files", files_handler)
    monkeypatch.setattr(team, "apply_repo_markdown_update", repo)
    monkeypatch.setattr(team, "apply_doc_update", doc)
    monkeypatch.setattr(team, "route_event", route)

    await team.handle_message(_human_event(text, files=files))

    files_handler.assert_not_awaited()
    repo.assert_not_awaited()
    doc.assert_not_awaited()
    route.assert_not_awaited()
    post_message.assert_awaited_once()
    assert "budget limit reached" in post_message.await_args.kwargs["text"]


@pytest.mark.parametrize(
    "text",
    [
        "Update GitHub README.md with the latest direction.",
        "Remember the new team direction.",
        "Promote 12345678-1234-1234-1234-123456789abc to build.",
    ],
)
async def test_scheduler_message_skips_deterministic_effect_handlers_and_router_actions(monkeypatch, text):
    team = _team()
    route = RoutingDecision(
        personas=[PERSONAS["architect"]],
        use_web_search=True,
        use_browser_capture=True,
        suggest_image_generation=True,
        use_github_live_read=True,
        reason="adversarial_router_flags",
    )
    denied_handlers = {
        "dev": AsyncMock(return_value=False),
        "repo": AsyncMock(),
        "doc": AsyncMock(),
        "memory": AsyncMock(),
        "files": AsyncMock(),
        "housekeeping": AsyncMock(),
        "github": AsyncMock(),
        "browser": AsyncMock(),
        "web": AsyncMock(),
        "image": AsyncMock(),
    }
    monkeypatch.setattr(team, "_handle_dev_team_request", denied_handlers["dev"])
    monkeypatch.setattr(team, "apply_repo_markdown_update", denied_handlers["repo"])
    monkeypatch.setattr(team, "apply_doc_update", denied_handlers["doc"])
    monkeypatch.setattr(team, "auto_curate_memory", denied_handlers["memory"])
    monkeypatch.setattr(team, "_handle_files", denied_handlers["files"])
    monkeypatch.setattr(team, "_post_round_housekeeping", denied_handlers["housekeeping"])
    monkeypatch.setattr(team, "_github_live_read_context", denied_handlers["github"])
    monkeypatch.setattr(team, "_browser_capture_review_context", denied_handlers["browser"])
    monkeypatch.setattr(team, "_web_research_context", denied_handlers["web"])
    monkeypatch.setattr(team, "_post_image_suggestion", denied_handlers["image"])
    monkeypatch.setattr(team, "route_event", AsyncMock(return_value=route))
    respond = AsyncMock()
    monkeypatch.setattr(team, "_respond_as_team", respond)

    await team.handle_message(_scheduler_event(text, files=[{"id": "F1"}]))

    for handler in denied_handlers.values():
        handler.assert_not_awaited()
    respond.assert_awaited_once()
    call = respond.await_args.kwargs
    assert call["web_context"] is None
    assert call["github_context"] is None
    assert call["visual_context"] is None


def test_notify_only_context_clamps_every_router_action_flag():
    routing = RoutingDecision(
        personas=[PERSONAS["architect"]],
        use_web_search=True,
        use_browser_capture=True,
        suggest_image_generation=True,
        use_github_live_read=True,
    )

    clamped = _routing_for_effect_context(routing, EffectContext.SCHEDULER_NOTIFY_ONLY)

    assert not clamped.use_web_search
    assert not clamped.use_browser_capture
    assert not clamped.suggest_image_generation
    assert not clamped.use_github_live_read


def test_scheduler_persona_tools_are_declaration_filtered_to_same_channel_context():
    names = _persona_runtime_tool_names(
        PERSONAS["architect"],
        dev_team_enabled=True,
        effect_context=EffectContext.SCHEDULER_NOTIFY_ONLY,
    )

    assert names == ["slack_context"]
    assert not {AUTOMATION_TOOL_NAME, WEB_SEARCH_TOOL_NAME, GITHUB_CONTEXT_TOOL_NAME, BROWSER_CAPTURE_TOOL_NAME, AI_DEV_TEAM_TOOL_NAME}.intersection(names)


async def test_scheduler_dispatch_ignores_native_and_textual_action_tool_requests(monkeypatch):
    team = _team()
    event = _scheduler_event("Prepare the scheduled report.")
    runtime = PersonaToolRuntime(
        persona=PERSONAS["architect"],
        event=event,
        thread_ts="100.200",
        dev_team_enabled=True,
        effect_context=EffectContext.SCHEDULER_NOTIFY_ONLY,
    )
    blocked_dispatchers = [
        "_persona_automation_note",
        "_persona_web_search_note",
        "_persona_github_context_note",
        "_persona_browser_capture_note",
        "_persona_dev_team_note",
    ]
    spies = {}
    for name in blocked_dispatchers:
        spies[name] = AsyncMock()
        monkeypatch.setattr(team, name, spies[name])
    response = ModelResponse(
        text=(
            "<tool_call><function=ai_dev_team><parameter=action>message</parameter>"
            "<parameter=job_id>job-1</parameter><parameter=message>ship</parameter>"
            "</function></tool_call>"
        ),
        model="test/model",
        raw={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "automation",
                                    "args": {
                                        "action": "create_pending",
                                        "title": "nested",
                                        "task_prompt": "write docs",
                                        "schedule_kind": "daily",
                                    },
                                }
                            },
                            {
                                "functionCall": {
                                    "name": "github_context",
                                    "args": {"repo": "example/repo"},
                                }
                            },
                        ]
                    }
                }
            ]
        },
    )

    note = await team._persona_tool_note_from_response(response, tool_context=runtime)

    assert note == ""
    for spy in spies.values():
        spy.assert_not_awaited()


async def test_disabled_browser_capture_ignores_forged_persona_tool_call(monkeypatch):
    team = _team()
    assert team.settings.ai_team_web_capture_enabled is False
    runtime = PersonaToolRuntime(
        persona=PERSONAS["architect"],
        event=_human_event("Review https://example.com"),
        thread_ts="100.200",
        dev_team_enabled=False,
        effect_context=EffectContext.HUMAN_INTERACTIVE,
    )
    browser_dispatch = AsyncMock()
    monkeypatch.setattr(team, "_persona_browser_capture_note", browser_dispatch)
    response = ModelResponse(
        text="",
        model="test/model",
        raw={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "browser_capture",
                                    "args": {"url": "https://example.com"},
                                }
                            }
                        ]
                    }
                }
            ]
        },
    )

    note = await team._persona_tool_note_from_response(response, tool_context=runtime)

    assert note == ""
    browser_dispatch.assert_not_awaited()


async def test_disabled_web_search_ignores_forged_persona_tool_call(monkeypatch):
    team = _team()
    assert team.settings.ai_team_web_search_enabled is False
    runtime = PersonaToolRuntime(
        persona=PERSONAS["architect"],
        event=_human_event("Read https://example.com"),
        thread_ts="100.200",
        dev_team_enabled=False,
        effect_context=EffectContext.HUMAN_INTERACTIVE,
    )
    web_dispatch = AsyncMock()
    monkeypatch.setattr(team, "_persona_web_search_note", web_dispatch)
    response = ModelResponse(
        text="",
        model="test/model",
        raw={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "web_search",
                                    "args": {"url": "https://example.com"},
                                }
                            }
                        ]
                    }
                }
            ]
        },
    )

    note = await team._persona_tool_note_from_response(response, tool_context=runtime)

    assert note == ""
    web_dispatch.assert_not_awaited()


async def test_disabled_web_search_handler_fails_closed_before_network(monkeypatch):
    team = _team()
    runtime = PersonaToolRuntime(
        persona=PERSONAS["architect"],
        event=_human_event("Read https://example.com"),
        thread_ts="100.200",
        dev_team_enabled=False,
        effect_context=EffectContext.HUMAN_INTERACTIVE,
    )
    direct_read = AsyncMock()
    monkeypatch.setattr(team, "_direct_url_read_context", direct_read)

    note = await team._persona_web_search_note({"url": "https://example.com"}, tool_context=runtime)

    assert note == "## Web/search tool blocked\nPublic web search and URL reading are disabled for this deployment."
    direct_read.assert_not_awaited()


async def test_disabled_browser_capture_handler_fails_closed_before_capture(monkeypatch):
    team = _team()
    runtime = PersonaToolRuntime(
        persona=PERSONAS["architect"],
        event=_human_event("Review https://example.com"),
        thread_ts="100.200",
        dev_team_enabled=False,
        effect_context=EffectContext.HUMAN_INTERACTIVE,
    )
    capture = AsyncMock()
    monkeypatch.setattr(team, "_browser_capture_review_context", capture)

    note = await team._persona_browser_capture_note({"url": "https://example.com"}, tool_context=runtime)

    assert note == "## Browser capture blocked\nBrowser capture is disabled for this deployment."
    capture.assert_not_awaited()


def test_daily_kickoff_event_is_notify_only():
    event = SlackMessageEvent(
        channel_id="C1",
        message_ts="daily",
        thread_ts=None,
        text="daily report",
        user_id="scheduler",
        bot_id=None,
        files=[],
        raw_event={"source": "scheduler", "kind": "daily_kickoff"},
    )

    assert _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY


async def test_scheduler_event_cannot_activate_or_cancel_automation():
    team = _team()

    handled = await team._handle_automation_control(_scheduler_event("activate abc12345"), "100.200")

    assert handled is False
