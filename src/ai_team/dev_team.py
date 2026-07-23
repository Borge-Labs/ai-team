from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import httpx


TRIGGER_RE = re.compile(r"\b(ai[- ]?dev[- ]?team|dev(?:eloper)? team|coding team)\b", re.IGNORECASE)
JOB_ID_RE = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.IGNORECASE)
DEV_TEAM_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
DEV_TEAM_ACTION_VALUE_MAX_CHARS = 512
DEV_TEAM_DECISION_ACTIONS = {"approve", "deny"}
DEV_TEAM_BUTTON_ACTIONS = DEV_TEAM_DECISION_ACTIONS | {"abort"}


@dataclass(frozen=True)
class DevTeamIntent:
    action: str
    job_id: str = ""


@dataclass(frozen=True)
class DevTeamActionRef:
    action: str
    job_id: str
    approval_id: str = ""


class AiDevTeamError(RuntimeError):
    pass


class AiDevTeamClient:
    def __init__(self, *, base_url: str, token: str, web_url: str = "", timeout_seconds: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.web_url = web_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_settings(cls, settings: Any) -> AiDevTeamClient:
        return cls(
            base_url=str(getattr(settings, "ai_dev_team_base_url", "") or ""),
            token=str(getattr(settings, "ai_dev_team_internal_token", "") or ""),
            web_url=str(getattr(settings, "ai_dev_team_web_url", "") or ""),
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.token)

    def job_url(self, job_id: str) -> str:
        return f"{self.web_url}/jobs/{job_id}" if self.web_url and job_id else ""

    async def create_job(
        self,
        *,
        prompt: str,
        repository: str = "",
        requested_by: str | None = None,
        workspace_id: str = "",
        channel_id: str | None = None,
        thread_ts: str | None = None,
        message_ts: str | None = None,
        require_approval: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "prompt": prompt,
            "requestedBy": requested_by,
            "channelId": channel_id,
            "threadTs": thread_ts,
            "messageTs": message_ts,
            "requireApproval": require_approval,
        }
        if repository:
            payload["repository"] = repository
        if workspace_id:
            payload["workspaceId"] = workspace_id
        return await self._request("POST", "/internal/jobs", json=payload)

    async def get_job(self, job_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/internal/jobs/{job_id}")

    async def list_jobs(self, limit: int = 10) -> dict[str, Any]:
        return await self._request("GET", "/internal/jobs", params={"limit": limit})

    async def send_message(self, job_id: str, *, message: str, requested_by: str | None = None) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/internal/jobs/{job_id}/messages",
            json={"message": message, "requestedBy": requested_by},
        )

    async def promote_job(
        self,
        job_id: str,
        *,
        prompt: str = "",
        requested_by: str | None = None,
        channel_id: str | None = None,
        thread_ts: str | None = None,
        message_ts: str | None = None,
        require_approval: bool = True,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/internal/jobs/{job_id}/promote",
            json={
                "prompt": prompt,
                "requestedBy": requested_by,
                "channelId": channel_id,
                "threadTs": thread_ts,
                "messageTs": message_ts,
                "requireApproval": require_approval,
            },
        )

    async def approve_job(self, job_id: str, *, approval_id: str, actor: str | None = None) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/internal/jobs/{job_id}/approve",
            json={"approvalId": _required_dev_team_id(approval_id, "approval_id"), "actor": actor},
        )

    async def deny_job(
        self,
        job_id: str,
        *,
        approval_id: str,
        actor: str | None = None,
        reason: str = "Denied from AI Team",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/internal/jobs/{job_id}/deny",
            json={"approvalId": _required_dev_team_id(approval_id, "approval_id"), "actor": actor, "reason": reason},
        )

    async def abort_job(self, job_id: str, *, actor: str | None = None) -> dict[str, Any]:
        return await self._request("POST", f"/internal/jobs/{job_id}/abort", json={"actor": actor})

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.configured:
            raise AiDevTeamError("AI Dev Team integration is not configured")
        url = f"{self.base_url}{path}"
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            try:
                response = await client.request(method, url, headers=headers, json=json, params=params)
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                detail = _error_detail(exc.response)
                raise AiDevTeamError(f"AI Dev Team returned HTTP {exc.response.status_code}: {detail}") from exc
            except httpx.HTTPError as exc:
                raise AiDevTeamError(f"AI Dev Team request failed: {type(exc).__name__}") from exc
        try:
            parsed = response.json()
        except ValueError as exc:
            raise AiDevTeamError("AI Dev Team returned a non-JSON response") from exc
        return parsed if isinstance(parsed, dict) else {"data": parsed}


def approval_id_from_creation_response(response: dict[str, Any]) -> str:
    approval = response.get("approval")
    if not isinstance(approval, dict) or "action" not in approval or approval.get("action") is not None:
        return ""
    return _dev_team_id(approval.get("id"))


def pending_job_approval_id(response: dict[str, Any]) -> str:
    job = response.get("job")
    if not isinstance(job, dict) or str(job.get("status") or "") != "pending_approval":
        return ""
    approval = response.get("pendingApproval")
    if not isinstance(approval, dict) or "action" not in approval or approval.get("action") is not None:
        return ""
    return _dev_team_id(approval.get("id"))


def encode_dev_team_action_value(action: str, *, job_id: str, approval_id: str = "") -> str:
    clean_action = action.strip().lower()
    if clean_action not in DEV_TEAM_BUTTON_ACTIONS:
        raise ValueError("unsupported AI Dev Team button action")
    clean_job_id = _required_dev_team_id(job_id, "job_id")
    clean_approval_id = _dev_team_id(approval_id)
    if clean_action in DEV_TEAM_DECISION_ACTIONS and not clean_approval_id:
        raise ValueError("approval_id is required for AI Dev Team decision buttons")
    if clean_action == "abort" and clean_approval_id:
        raise ValueError("abort buttons must remain job-bound")
    payload: dict[str, Any] = {"v": 1, "action": clean_action, "jobId": clean_job_id}
    if clean_approval_id:
        payload["approvalId"] = clean_approval_id
    value = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    if len(value) > DEV_TEAM_ACTION_VALUE_MAX_CHARS:
        raise ValueError("AI Dev Team button value is too long")
    return value


def parse_dev_team_action_value(expected_action: str, value: str) -> DevTeamActionRef | None:
    clean_action = expected_action.strip().lower()
    if clean_action not in DEV_TEAM_BUTTON_ACTIONS or not value or len(value) > DEV_TEAM_ACTION_VALUE_MAX_CHARS:
        return None
    try:
        payload = json.loads(value, object_pairs_hook=_unique_json_object)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or type(payload.get("v")) is not int or payload.get("v") != 1:
        return None
    required_keys = {"v", "action", "jobId", "approvalId"} if clean_action in DEV_TEAM_DECISION_ACTIONS else {"v", "action", "jobId"}
    if set(payload) != required_keys or payload.get("action") != clean_action:
        return None
    job_id = _dev_team_id(payload.get("jobId"))
    approval_id = _dev_team_id(payload.get("approvalId"))
    if not job_id or (clean_action in DEV_TEAM_DECISION_ACTIONS and not approval_id):
        return None
    if clean_action == "abort" and approval_id:
        return None
    return DevTeamActionRef(action=clean_action, job_id=job_id, approval_id=approval_id)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def parse_dev_team_intent(text: str) -> DevTeamIntent | None:
    clean = _strip_slack_mentions(text)
    job_id = _job_id(clean)
    lowered = clean.lower()
    if _is_promote_to_build_command(clean):
        return DevTeamIntent(action="promote", job_id=job_id)
    if not TRIGGER_RE.search(clean):
        return None
    if any(word in lowered for word in ("approve", "approved", "godkjenn")):
        return DevTeamIntent(action="approve", job_id=job_id)
    if any(word in lowered for word in ("deny", "reject", "rejected", "avvis")):
        return DevTeamIntent(action="deny", job_id=job_id)
    if any(word in lowered for word in ("abort", "cancel", "stop", "avbryt")):
        return DevTeamIntent(action="abort", job_id=job_id)
    status_words = ("status", "progress", "state", "how is", "sjekk status", "sjekke status")
    if any(word in lowered for word in status_words) and (
        job_id or "job" in lowered or _is_direct_dev_team_command(clean)
    ):
        return DevTeamIntent(action="status", job_id=job_id)
    return None


def _is_direct_dev_team_command(text: str) -> bool:
    return re.match(r"^\s*(?:ai[- ]?dev[- ]?team|dev(?:eloper)? team|coding team)\b", text, flags=re.IGNORECASE) is not None


def _is_promote_to_build_command(text: str) -> bool:
    lowered = text.lower()
    has_job_id = _job_id(text) != ""
    if not has_job_id:
        return False
    promote_terms = r"(?:promote|promoter|promotere|promoterer|promoteres)"
    build_terms = r"(?:build|full|bygg|bygging|byggjobb)"
    if re.search(rf"\b{promote_terms}\b.{{0,80}}\b{build_terms}\b", lowered):
        return True
    if re.search(rf"\b{build_terms}\b.{{0,80}}\b{promote_terms}\b", lowered):
        return True
    if re.search(rf"\b{promote_terms}\b", lowered):
        return True
    return False


def _job_id(text: str) -> str:
    match = JOB_ID_RE.search(text)
    return match.group(1) if match else ""


def _dev_team_id(value: Any) -> str:
    clean = str(value or "").strip()
    return clean if DEV_TEAM_ID_RE.fullmatch(clean) else ""


def _required_dev_team_id(value: Any, field: str) -> str:
    clean = _dev_team_id(value)
    if not clean:
        raise AiDevTeamError(f"AI Dev Team {field} must be a UUID")
    return clean


def _strip_slack_mentions(text: str) -> str:
    return re.sub(r"<@[A-Z0-9]+>", "", text).strip()


def _error_detail(response: httpx.Response) -> str:
    try:
        parsed = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(parsed, dict):
        return str(parsed.get("message") or parsed.get("error") or parsed)[:300]
    return str(parsed)[:300]
