from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import BackgroundTasks

from ai_team.dev_team import AiDevTeamError, encode_dev_team_action_value, parse_dev_team_action_value
from ai_team.main import slack_interactions
from ai_team.orchestrator import (
    DevTeamChannelScopeError,
    EffectContext,
    PersonaToolRuntime,
    SlackMessageEvent,
    TeamOrchestrator,
)
from ai_team.personas import Persona


JOB_ID = "123e4567-e89b-12d3-a456-426614174000"
APPROVAL_ID = "223e4567-e89b-12d3-a456-426614174000"
SOURCE_JOB_ID = "323e4567-e89b-12d3-a456-426614174000"
REPOSITORY = "example/repo"


def origin_event(channel_id: str = "C_ALLOWED", *, promoted: bool = False) -> dict[str, Any]:
    return {
        "type": "session.promoted" if promoted else "ai_team.job",
        "payload": {"channelId": channel_id, "threadTs": "1.0", "repository": REPOSITORY},
    }


class FakeInteractionRequest:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    async def body(self) -> bytes:
        return b"payload=test"

    async def form(self) -> dict[str, str]:
        return {"payload": json.dumps(self.payload)}


class FakeInteractionDatabase:
    def record_slack_interaction(self, interaction_id: str, payload: dict[str, Any]) -> bool:
        del interaction_id, payload
        return True


class FakeDevTeam:
    configured = True

    def __init__(self) -> None:
        self.get_response: dict[str, Any] = {
            "job": {"id": JOB_ID, "status": "pending_approval", "title": "Build"},
            "pendingApproval": {"id": APPROVAL_ID, "action": None},
            "events": [origin_event()],
        }
        self.create_response: dict[str, Any] = {
            "job": {"id": JOB_ID, "status": "pending_approval", "title": "Build"},
            "approvalRequired": True,
            "approval": {"id": APPROVAL_ID, "action": None},
        }
        self.promote_response: dict[str, Any] = {
            "job": {"id": JOB_ID, "status": "pending_approval", "title": "Promoted build"},
            "approvalRequired": True,
            "approval": {"id": APPROVAL_ID, "action": None},
            "approvalPrompt": "Build the approved plan.",
        }
        self.list_response: dict[str, Any] = {"jobs": []}
        self.get_responses: dict[str, dict[str, Any]] = {}
        self.get_calls = 0
        self.get_job_ids: list[str] = []
        self.create_calls: list[dict[str, Any]] = []
        self.promote_calls: list[tuple[str, dict[str, Any]]] = []
        self.approve_calls: list[tuple[str, str, str | None]] = []
        self.deny_calls: list[tuple[str, str, str | None]] = []
        self.abort_calls: list[tuple[str, str | None]] = []
        self.approve_error: AiDevTeamError | None = None

    def job_url(self, job_id: str) -> str:
        return f"https://ai-dev-team.example/jobs/{job_id}"

    async def get_job(self, job_id: str) -> dict[str, Any]:
        self.get_calls += 1
        self.get_job_ids.append(job_id)
        return self.get_responses.get(job_id, self.get_response)

    async def list_jobs(self, limit: int = 10) -> dict[str, Any]:
        del limit
        return self.list_response

    async def create_job(self, **kwargs: Any) -> dict[str, Any]:
        self.create_calls.append(kwargs)
        return self.create_response

    async def promote_job(self, job_id: str, **kwargs: Any) -> dict[str, Any]:
        self.promote_calls.append((job_id, kwargs))
        return self.promote_response

    async def approve_job(self, job_id: str, *, approval_id: str, actor: str | None = None) -> dict[str, Any]:
        self.approve_calls.append((job_id, approval_id, actor))
        if self.approve_error:
            raise self.approve_error
        return {"ok": True}

    async def deny_job(self, job_id: str, *, approval_id: str, actor: str | None = None) -> dict[str, Any]:
        self.deny_calls.append((job_id, approval_id, actor))
        return {"ok": True}

    async def abort_job(self, job_id: str, *, actor: str | None = None) -> dict[str, Any]:
        self.abort_calls.append((job_id, actor))
        return {"ok": True}


def make_team(*, admin: bool = True, channel_allowed: bool = True) -> tuple[TeamOrchestrator, FakeDevTeam, list[dict[str, Any]]]:
    team = object.__new__(TeamOrchestrator)
    dev_team = FakeDevTeam()
    posts: list[dict[str, Any]] = []
    team.dev_team = dev_team
    team.settings = SimpleNamespace(
        is_slack_admin_user=lambda user_id: admin and user_id == "U_ADMIN",
        is_slack_channel_allowed=lambda channel_id: channel_allowed and channel_id == "C_ALLOWED",
        is_ai_dev_team_repo_allowed=lambda channel_id, repository: (
            channel_id == "C_ALLOWED" and repository.casefold() == REPOSITORY.casefold()
        ),
    )

    async def post(**kwargs: Any) -> None:
        posts.append(kwargs)

    team._post_dev_team_text = post
    return team, dev_team, posts


async def test_direct_job_id_approve_fetches_once_and_posts_exact_current_approval():
    team, dev_team, posts = make_team()

    await TeamOrchestrator._resolve_dev_team_job(
        team,
        "C_ALLOWED",
        "1.0",
        JOB_ID,
        action="approve",
        actor="U_ADMIN",
    )

    assert dev_team.get_calls == 1
    assert dev_team.approve_calls == [(JOB_ID, APPROVAL_ID, "U_ADMIN")]
    assert "Approved" in posts[-1]["text"]


@pytest.mark.parametrize(
    "response",
    [
        {
            "job": {"id": JOB_ID, "status": "pending_approval"},
            "pendingApproval": {"id": APPROVAL_ID, "action": "deploy"},
        },
        {"job": {"id": JOB_ID, "status": "running"}, "pendingApproval": None},
        {"job": {"id": JOB_ID, "status": "pending_approval"}, "pendingApproval": None},
    ],
)
async def test_direct_job_id_decision_rejects_action_approval_or_missing_job_approval(response):
    team, dev_team, posts = make_team()
    dev_team.get_response = {**response, "events": [origin_event()]}

    await TeamOrchestrator._resolve_dev_team_job(
        team,
        "C_ALLOWED",
        "1.0",
        JOB_ID,
        action="approve",
        actor="U_ADMIN",
    )

    assert dev_team.get_calls == 1
    assert dev_team.approve_calls == []
    assert "no current job approval" in posts[-1]["text"]


async def test_button_decision_uses_embedded_approval_without_reload_or_fallback():
    team, dev_team, _posts = make_team()

    await TeamOrchestrator._resolve_dev_team_job(
        team,
        "C_ALLOWED",
        "1.0",
        JOB_ID,
        action="deny",
        actor="U_ADMIN",
        approval_id=APPROVAL_ID,
    )

    assert dev_team.get_calls == 0
    assert dev_team.deny_calls == [(JOB_ID, APPROVAL_ID, "U_ADMIN")]


async def test_button_abort_rechecks_job_channel_provenance():
    team, dev_team, _posts = make_team()
    dev_team.get_response = {
        "job": {"id": JOB_ID, "status": "running"},
        "pendingApproval": None,
        "events": [origin_event("C_OTHER")],
    }

    with pytest.raises(DevTeamChannelScopeError, match="not available in this Slack channel"):
        await TeamOrchestrator._resolve_dev_team_job(
            team,
            "C_ALLOWED",
            "1.0",
            JOB_ID,
            action="abort",
            actor="U_ADMIN",
        )

    assert dev_team.get_calls == 1
    assert dev_team.abort_calls == []


async def test_stale_button_409_is_visible_and_never_retried_against_current_approval():
    team, dev_team, posts = make_team()
    dev_team.approve_error = AiDevTeamError("AI Dev Team returned HTTP 409: approval_not_pending")

    await TeamOrchestrator.handle_dev_team_action(
        team,
        action_id="ai_dev_team_approve_job",
        job_id=JOB_ID,
        approval_id=APPROVAL_ID,
        user_id="U_ADMIN",
        channel_id="C_ALLOWED",
        thread_ts="1.0",
    )

    assert dev_team.get_calls == 0
    assert dev_team.approve_calls == [(JOB_ID, APPROVAL_ID, "U_ADMIN")]
    assert "stale" in posts[-1]["text"]
    assert "not applied" in posts[-1]["text"]


async def test_direct_job_id_409_does_one_get_and_one_post_without_retry():
    team, dev_team, _posts = make_team()
    dev_team.approve_error = AiDevTeamError("AI Dev Team returned HTTP 409: approval_not_pending")

    with pytest.raises(AiDevTeamError, match="HTTP 409"):
        await TeamOrchestrator._resolve_dev_team_job(
            team,
            "C_ALLOWED",
            "1.0",
            JOB_ID,
            action="approve",
            actor="U_ADMIN",
        )

    assert dev_team.get_calls == 1
    assert dev_team.approve_calls == [(JOB_ID, APPROVAL_ID, "U_ADMIN")]


async def test_admin_and_channel_checks_still_precede_dev_team_mutations():
    team, dev_team, posts = make_team(admin=False)

    await TeamOrchestrator.handle_dev_team_action(
        team,
        action_id="ai_dev_team_approve_job",
        job_id=JOB_ID,
        approval_id=APPROVAL_ID,
        user_id="U_NOT_ADMIN",
        channel_id="C_ALLOWED",
        thread_ts="1.0",
    )

    assert dev_team.approve_calls == []
    assert "Only configured" in posts[-1]["text"]

    blocked_team, blocked_dev_team, blocked_posts = make_team(channel_allowed=False)
    await TeamOrchestrator.handle_dev_team_action(
        blocked_team,
        action_id="ai_dev_team_abort_job",
        job_id=JOB_ID,
        approval_id=None,
        user_id="U_ADMIN",
        channel_id="C_BLOCKED",
        thread_ts="1.0",
    )
    assert blocked_dev_team.abort_calls == []
    assert blocked_posts == []


async def test_malformed_button_notice_is_visible_and_preserves_admin_check():
    team, _dev_team, posts = make_team()

    await TeamOrchestrator.handle_invalid_dev_team_action(
        team,
        action_id="ai_dev_team_approve_job",
        user_id="U_ADMIN",
        channel_id="C_ALLOWED",
        thread_ts="1.0",
    )

    assert "stale or malformed" in posts[-1]["text"]
    assert "Refresh" in posts[-1]["text"]


async def test_status_reload_offers_job_buttons_only_for_non_action_pending_approval():
    team, dev_team, posts = make_team()

    await TeamOrchestrator._post_dev_team_status(team, "C_ALLOWED", "1.0", JOB_ID)

    actions = posts[-1]["blocks"][-1]["elements"]
    approve = parse_dev_team_action_value("approve", actions[0]["value"])
    assert approve is not None and approve.approval_id == APPROVAL_ID

    dev_team.get_response = {
        "job": {"id": JOB_ID, "status": "pending_approval", "title": "Build"},
        "pendingApproval": {"id": APPROVAL_ID, "action": "deploy"},
        "events": [origin_event()],
    }
    await TeamOrchestrator._post_dev_team_status(team, "C_ALLOWED", "1.0", JOB_ID)
    assert posts[-1]["blocks"] is None


async def test_create_handler_embeds_top_level_response_approval_id():
    team, _dev_team, posts = make_team()
    event = SlackMessageEvent(
        channel_id="C_ALLOWED",
        message_ts="1.0",
        thread_ts="1.0",
        text="Build it",
        user_id="U_ADMIN",
        bot_id=None,
        files=[],
        raw_event={},
    )
    runtime = PersonaToolRuntime(
        persona=Persona(id="architect", display_name="Architect", role="Architect", model_kind="standard", prompt="", tools=()),
        event=event,
        thread_ts="1.0",
        dev_team_enabled=True,
        effect_context=EffectContext.HUMAN_INTERACTIVE,
    )

    result = await TeamOrchestrator._persona_dev_team_note(
        team,
        {"action": "create", "prompt": "Build it", "repository": REPOSITORY, "follow_up_status": False},
        tool_context=runtime,
    )

    assert "job created" in result
    actions = posts[-1]["blocks"][-1]["elements"]
    approve = parse_dev_team_action_value("approve", actions[0]["value"])
    assert approve is not None and approve.approval_id == APPROVAL_ID


async def test_promote_handler_embeds_new_response_approval_id():
    team, dev_team, posts = make_team()
    dev_team.get_response = {
        "job": {
            "id": SOURCE_JOB_ID,
            "status": "completed",
            "mode": "plan",
            "title": "Plan",
            "repository": REPOSITORY,
        },
        "events": [origin_event()],
    }

    await TeamOrchestrator._post_dev_team_promote(
        team,
        channel_id="C_ALLOWED",
        thread_ts="1.0",
        message_ts="1.0",
        job_id=SOURCE_JOB_ID,
        requested_by="U_ADMIN",
        instruction="Build it",
        follow_up_status=False,
    )

    actions = posts[-1]["blocks"][-1]["elements"]
    approve = parse_dev_team_action_value("approve", actions[0]["value"])
    assert approve is not None and approve.job_id == JOB_ID and approve.approval_id == APPROVAL_ID


async def test_missing_creation_approval_id_reports_recoverable_job_link():
    team, dev_team, _posts = make_team()
    dev_team.create_response = {
        "job": {"id": JOB_ID, "status": "pending_approval", "title": "Build"},
        "approvalRequired": True,
        "approval": None,
    }
    event = SlackMessageEvent(
        channel_id="C_ALLOWED",
        message_ts="1.0",
        thread_ts="1.0",
        text="Build it",
        user_id="U_ADMIN",
        bot_id=None,
        files=[],
        raw_event={},
    )
    runtime = PersonaToolRuntime(
        persona=Persona(id="architect", display_name="Architect", role="Architect", model_kind="standard", prompt="", tools=()),
        event=event,
        thread_ts="1.0",
        dev_team_enabled=True,
    )

    result = await TeamOrchestrator._persona_dev_team_note(
        team,
        {"action": "create", "prompt": "Build it", "repository": REPOSITORY, "follow_up_status": False},
        tool_context=runtime,
    )

    assert JOB_ID in result
    assert f"https://ai-dev-team.example/jobs/{JOB_ID}" in result


async def test_cross_channel_status_and_free_text_decisions_fail_closed_without_mutation():
    team, dev_team, posts = make_team()
    dev_team.get_response = {
        "job": {"id": JOB_ID, "status": "pending_approval", "title": "Secret other-channel job"},
        "pendingApproval": {"id": APPROVAL_ID, "action": None},
        "events": [origin_event("C_OTHER")],
    }

    with pytest.raises(DevTeamChannelScopeError, match="not available in this Slack channel") as status_error:
        await TeamOrchestrator._post_dev_team_status(team, "C_ALLOWED", "1.0", JOB_ID)
    assert "Secret" not in str(status_error.value)
    assert posts == []

    with pytest.raises(DevTeamChannelScopeError, match="not available in this Slack channel"):
        await TeamOrchestrator._resolve_dev_team_job(
            team,
            "C_ALLOWED",
            "1.0",
            JOB_ID,
            action="approve",
            actor="U_ADMIN",
        )
    with pytest.raises(DevTeamChannelScopeError, match="not available in this Slack channel"):
        await TeamOrchestrator._resolve_dev_team_job(
            team,
            "C_ALLOWED",
            "1.0",
            JOB_ID,
            action="abort",
            actor="U_ADMIN",
        )
    assert dev_team.approve_calls == []
    assert dev_team.abort_calls == []


async def test_job_list_fetches_details_and_omits_unverified_other_channel_records():
    team, dev_team, _posts = make_team()
    dev_team.list_response = {
        "jobs": [
            {"id": JOB_ID, "title": "Unverified global title"},
            {"id": SOURCE_JOB_ID, "title": "Other global title"},
        ]
    }
    dev_team.get_responses = {
        JOB_ID: {
            "job": {"id": JOB_ID, "status": "running", "title": "Visible verified title"},
            "events": [origin_event()],
        },
        SOURCE_JOB_ID: {
            "job": {"id": SOURCE_JOB_ID, "status": "running", "title": "Secret other-channel title"},
            "events": [origin_event("C_OTHER")],
        },
    }

    jobs = await TeamOrchestrator._list_scoped_dev_team_jobs(team, channel_id="C_ALLOWED")

    assert [job["id"] for job in jobs] == [JOB_ID]
    assert jobs[0]["title"] == "Visible verified title"
    assert dev_team.get_job_ids == [JOB_ID, SOURCE_JOB_ID]


async def test_persona_status_list_is_channel_scoped_and_forged_message_is_blocked():
    team, dev_team, _posts = make_team()
    dev_team.list_response = {"jobs": [{"id": SOURCE_JOB_ID, "title": "Secret global title"}]}
    dev_team.get_responses[SOURCE_JOB_ID] = {
        "job": {"id": SOURCE_JOB_ID, "status": "running", "title": "Secret detailed title"},
        "events": [origin_event("C_OTHER")],
    }
    runtime = PersonaToolRuntime(
        persona=Persona(id="architect", display_name="Architect", role="Architect", model_kind="standard", prompt="", tools=()),
        event=SlackMessageEvent(
            channel_id="C_ALLOWED",
            message_ts="1.0",
            thread_ts="1.0",
            text="list jobs",
            user_id="U_ADMIN",
            bot_id=None,
            files=[],
            raw_event={},
        ),
        thread_ts="1.0",
        dev_team_enabled=True,
    )

    listed = await TeamOrchestrator._persona_dev_team_note(team, {"action": "list"}, tool_context=runtime)
    blocked = await TeamOrchestrator._persona_dev_team_note(
        team,
        {"action": "message", "job_id": JOB_ID, "message": "steer now"},
        tool_context=runtime,
    )

    assert "No recent AI Dev Team jobs" in listed
    assert "Secret" not in listed
    assert "action blocked" in blocked
    assert "no coding-job request was sent" in blocked


async def test_persona_create_requires_exact_channel_action_scope():
    team, dev_team, _posts = make_team()
    runtime = PersonaToolRuntime(
        persona=Persona(id="architect", display_name="Architect", role="Architect", model_kind="standard", prompt="", tools=()),
        event=SlackMessageEvent(
            channel_id="C_ALLOWED",
            message_ts="1.0",
            thread_ts="1.0",
            text="build",
            user_id="U_ADMIN",
            bot_id=None,
            files=[],
            raw_event={},
        ),
        thread_ts="1.0",
        dev_team_enabled=True,
    )

    missing = await TeamOrchestrator._persona_dev_team_note(
        team,
        {"action": "create", "prompt": "Build it"},
        tool_context=runtime,
    )
    wrong = await TeamOrchestrator._persona_dev_team_note(
        team,
        {"action": "create", "prompt": "Build it", "repository": "other/repo"},
        tool_context=runtime,
    )

    assert "create blocked" in missing
    assert "create blocked" in wrong
    assert dev_team.create_calls == []


async def test_promote_requires_source_channel_provenance_and_repository_action_scope():
    team, dev_team, _posts = make_team()
    dev_team.get_response = {
        "job": {
            "id": SOURCE_JOB_ID,
            "status": "completed",
            "mode": "plan",
            "repository": REPOSITORY,
        },
        "events": [origin_event("C_OTHER")],
    }
    with pytest.raises(DevTeamChannelScopeError, match="not available in this Slack channel"):
        await TeamOrchestrator._post_dev_team_promote(
            team,
            channel_id="C_ALLOWED",
            thread_ts="1.0",
            message_ts="1.0",
            job_id=SOURCE_JOB_ID,
            requested_by="U_ADMIN",
            instruction="Build",
            follow_up_status=False,
        )
    assert dev_team.promote_calls == []

    dev_team.get_response = {
        "job": {
            "id": SOURCE_JOB_ID,
            "status": "completed",
            "mode": "plan",
            "repository": "other/repo",
        },
        "events": [origin_event()],
    }
    with pytest.raises(AiDevTeamError, match="promotion is disabled"):
        await TeamOrchestrator._post_dev_team_promote(
            team,
            channel_id="C_ALLOWED",
            thread_ts="1.0",
            message_ts="1.0",
            job_id=SOURCE_JOB_ID,
            requested_by="U_ADMIN",
            instruction="Build",
            follow_up_status=False,
        )
    assert dev_team.promote_calls == []


async def test_main_interaction_routes_structured_exact_ids(monkeypatch):
    monkeypatch.setattr("ai_team.main.verify_slack_signature", lambda **kwargs: True)
    background = BackgroundTasks()
    value = encode_dev_team_action_value("approve", job_id=JOB_ID, approval_id=APPROVAL_ID)
    payload = {
        "actions": [{"action_id": "ai_dev_team_approve_job", "value": value}],
        "channel": {"id": "C_ALLOWED"},
        "user": {"id": "U_ADMIN"},
        "message": {"ts": "1.0"},
    }
    settings = SimpleNamespace(slack_signing_secret="secret", is_slack_channel_allowed=lambda channel: True)

    response = await slack_interactions(
        FakeInteractionRequest(payload),
        background,
        settings,
        FakeInteractionDatabase(),
        SimpleNamespace(handle_dev_team_action=lambda **kwargs: None),
        x_slack_request_timestamp="1",
        x_slack_signature="v0=test",
    )

    assert response.status_code == 200
    assert len(background.tasks) == 1
    assert background.tasks[0].kwargs["job_id"] == JOB_ID
    assert background.tasks[0].kwargs["approval_id"] == APPROVAL_ID


async def test_main_interaction_rejects_legacy_value_and_schedules_visible_refresh_notice(monkeypatch):
    monkeypatch.setattr("ai_team.main.verify_slack_signature", lambda **kwargs: True)
    background = BackgroundTasks()
    payload = {
        "actions": [{"action_id": "ai_dev_team_approve_job", "value": JOB_ID}],
        "channel": {"id": "C_ALLOWED"},
        "user": {"id": "U_ADMIN"},
        "message": {"ts": "1.0"},
    }
    settings = SimpleNamespace(slack_signing_secret="secret", is_slack_channel_allowed=lambda channel: True)

    response = await slack_interactions(
        FakeInteractionRequest(payload),
        background,
        settings,
        FakeInteractionDatabase(),
        SimpleNamespace(handle_invalid_dev_team_action=lambda **kwargs: None),
        x_slack_request_timestamp="1",
        x_slack_signature="v0=test",
    )

    assert response.status_code == 200
    assert b"invalid_action_value" in response.body
    assert len(background.tasks) == 1
    assert background.tasks[0].func.__name__ == "<lambda>"
