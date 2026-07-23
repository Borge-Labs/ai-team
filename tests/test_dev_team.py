from typing import Any

import pytest

from ai_team.dev_team import (
    AiDevTeamClient,
    AiDevTeamError,
    approval_id_from_creation_response,
    encode_dev_team_action_value,
    parse_dev_team_action_value,
    parse_dev_team_intent,
    pending_job_approval_id,
)


JOB_ID = "123e4567-e89b-12d3-a456-426614174000"
APPROVAL_ID = "223e4567-e89b-12d3-a456-426614174000"


def test_dev_team_create_request_is_left_for_persona_tool_call():
    assert parse_dev_team_intent("get our dev team to work on repo Borge-Labs/ai-dev-team fix the failing test") is None


def test_ai_dev_team_colon_create_is_left_for_persona_tool_call():
    assert parse_dev_team_intent("ai-dev-team: add budget cap tests") is None


def test_dev_team_review_request_is_left_for_persona_tool_call():
    assert parse_dev_team_intent("get our dev team to review only repo Borge-Labs/ai-dev-team and recommend refactors") is None


def test_ambiguous_norwegian_smoke_request_is_left_for_persona_tool_call():
    assert (
        parse_dev_team_intent(
            "kan dere teste om dere får til å kjøre en smoke med ai-dev-team? "
            "feks en review av example-repoet eller noe? og at dere klarer sjekke status innimellom?"
        )
        is None
    )


async def test_create_job_with_repository_does_not_send_workspace_fallback():
    client = RecordingAiDevTeamClient()

    await client.create_job(
        prompt="Review example-api",
        repository="example-org/example-api",
        requested_by="U123",
        workspace_id="",
        channel_id="C123",
        thread_ts="171000.0001",
        message_ts="171000.0001",
        require_approval=True,
    )

    assert client.last_json is not None
    assert client.last_json["repository"] == "example-org/example-api"
    assert "workspaceId" not in client.last_json
    assert "mode" not in client.last_json


def test_parse_status_job_id():
    job_id = "123e4567-e89b-12d3-a456-426614174000"
    intent = parse_dev_team_intent(f"check status of dev team job {job_id}")

    assert intent is not None
    assert intent.action == "status"
    assert intent.job_id == job_id

def test_parse_direct_status_without_job_id():
    intent = parse_dev_team_intent("ai-dev-team status")

    assert intent is not None
    assert intent.action == "status"
    assert intent.job_id == ""


def test_parse_promote_to_build_without_job_id_is_left_for_persona_tool_call():
    assert parse_dev_team_intent("promoter til bygging") is None


def test_parse_promote_to_build_with_job_id():
    job_id = "123e4567-e89b-12d3-a456-426614174000"
    intent = parse_dev_team_intent(f"promote ai-dev-team job {job_id} to build")

    assert intent is not None
    assert intent.action == "promote"
    assert intent.job_id == job_id


async def test_promote_job_uses_internal_promote_endpoint():
    client = RecordingAiDevTeamClient()

    await client.promote_job(
        "123e4567-e89b-12d3-a456-426614174000",
        prompt="Use the approved plan exactly.",
        requested_by="U123",
        channel_id="C123",
        thread_ts="171000.0001",
        message_ts="171000.0002",
        require_approval=True,
    )

    assert client.last_method == "POST"
    assert client.last_path == "/internal/jobs/123e4567-e89b-12d3-a456-426614174000/promote"
    assert client.last_json is not None
    assert client.last_json["prompt"] == "Use the approved plan exactly."
    assert client.last_json["requireApproval"] is True


async def test_approve_and_deny_send_the_exact_approval_id():
    client = RecordingAiDevTeamClient()

    await client.approve_job(JOB_ID, approval_id=APPROVAL_ID, actor="U123")
    assert client.last_path == f"/internal/jobs/{JOB_ID}/approve"
    assert client.last_json == {"approvalId": APPROVAL_ID, "actor": "U123"}

    await client.deny_job(JOB_ID, approval_id=APPROVAL_ID, actor="U123", reason="No")
    assert client.last_path == f"/internal/jobs/{JOB_ID}/deny"
    assert client.last_json == {"approvalId": APPROVAL_ID, "actor": "U123", "reason": "No"}


async def test_decision_client_rejects_a_missing_or_malformed_approval_id_before_http():
    client = RecordingAiDevTeamClient()

    with pytest.raises(AiDevTeamError, match="approval_id must be a UUID"):
        await client.approve_job(JOB_ID, approval_id="", actor="U123")

    assert client.last_method == ""


def test_creation_response_extracts_only_a_non_action_approval_id():
    assert approval_id_from_creation_response({"approval": {"id": APPROVAL_ID, "action": None}}) == APPROVAL_ID
    assert approval_id_from_creation_response({"approval": {"id": APPROVAL_ID, "action": "deploy"}}) == ""
    assert approval_id_from_creation_response({"approval": {"id": APPROVAL_ID}}) == ""
    assert approval_id_from_creation_response({"approval": None}) == ""


def test_status_response_extracts_only_current_job_approval():
    response = {
        "job": {"id": JOB_ID, "status": "pending_approval"},
        "pendingApproval": {"id": APPROVAL_ID, "action": None},
    }
    assert pending_job_approval_id(response) == APPROVAL_ID
    assert pending_job_approval_id({**response, "pendingApproval": {"id": APPROVAL_ID, "action": "deploy"}}) == ""
    assert pending_job_approval_id({**response, "pendingApproval": {"id": APPROVAL_ID}}) == ""
    assert pending_job_approval_id({**response, "job": {"id": JOB_ID, "status": "running"}}) == ""


def test_slack_decision_values_round_trip_exact_job_and_approval_ids():
    value = encode_dev_team_action_value("approve", job_id=JOB_ID, approval_id=APPROVAL_ID)

    parsed = parse_dev_team_action_value("approve", value)

    assert parsed is not None
    assert parsed.job_id == JOB_ID
    assert parsed.approval_id == APPROVAL_ID
    assert len(value) < 200


def test_slack_abort_value_is_structured_but_job_bound():
    value = encode_dev_team_action_value("abort", job_id=JOB_ID)

    parsed = parse_dev_team_action_value("abort", value)

    assert parsed is not None
    assert parsed.job_id == JOB_ID
    assert parsed.approval_id == ""


@pytest.mark.parametrize(
    "value",
    [
        JOB_ID,
        "not-json",
        "{}",
        '{"v":1,"action":"approve","jobId":"bad","approvalId":"bad"}',
        '{"v":1,"action":"approve","jobId":"123e4567-e89b-12d3-a456-426614174000"}',
        '{"v":1,"action":"approve","jobId":"123e4567-e89b-12d3-a456-426614174000","approvalId":"223e4567-e89b-12d3-a456-426614174000","extra":true}',
        '{"v":1,"action":"deny","action":"approve","jobId":"123e4567-e89b-12d3-a456-426614174000","approvalId":"223e4567-e89b-12d3-a456-426614174000"}',
        "x" * 513,
    ],
)
def test_slack_decision_parser_fails_closed_on_legacy_or_malformed_values(value):
    assert parse_dev_team_action_value("approve", value) is None


def test_slack_decision_parser_rejects_cross_action_replay():
    approve_value = encode_dev_team_action_value("approve", job_id=JOB_ID, approval_id=APPROVAL_ID)

    assert parse_dev_team_action_value("deny", approve_value) is None



def test_ignores_regular_team_message():
    assert parse_dev_team_intent("can the product team review this positioning?") is None


class RecordingAiDevTeamClient(AiDevTeamClient):
    def __init__(self) -> None:
        super().__init__(base_url="http://ai-dev-team", token="token")
        self.last_json: dict[str, Any] | None = None
        self.last_method = ""
        self.last_path = ""

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del params
        self.last_method = method
        self.last_path = path
        self.last_json = json
        return {"job": {"id": "job-1", "status": "pending_approval"}}
