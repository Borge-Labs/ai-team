from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from .artifacts import ArtifactStore
from .db import Database
from .dev_team import parse_dev_team_action_value
from .github_context import ingest_repos
from .orchestrator import SlackMessageEvent, TeamOrchestrator
from .personas import TEAM_CONFIG, ChannelProfile, routing_roster
from .settings import Settings, get_settings
from .slack_client import SlackClient
from .slack_security import verify_slack_signature
from .vertex import VertexClient


logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

def _public_docs_enabled() -> bool:
    return os.environ.get("AI_TEAM_PUBLIC_DOCS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


app = FastAPI(
    title="AI Team",
    version="0.1.0",
    docs_url="/docs" if _public_docs_enabled() else None,
    redoc_url="/redoc" if _public_docs_enabled() else None,
    openapi_url="/openapi.json" if _public_docs_enabled() else None,
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


def get_db(settings: Annotated[Settings, Depends(get_settings)]) -> Database:
    return Database(settings.database_url)


def get_slack(settings: Annotated[Settings, Depends(get_settings)]) -> SlackClient:
    return SlackClient(
        bot_token=settings.slack_bot_token,
        listener_token=settings.slack_listener_bot_token,
        persona_tokens=settings.persona_tokens,
    )


def get_vertex(settings: Annotated[Settings, Depends(get_settings)]) -> VertexClient:
    return VertexClient(
        project_id=settings.project_id,
        location=settings.vertex_location,
        openai_api_key=settings.openai_api_key,
        anthropic_api_key=settings.anthropic_api_key,
        deepseek_api_key=settings.deepseek_api_key,
        deepseek_base_url=settings.deepseek_base_url,
        mimo_api_key=settings.mimo_api_key,
        mimo_base_url=settings.mimo_base_url,
        openrouter_api_key=settings.openrouter_api_key,
        openrouter_base_url=settings.openrouter_base_url,
        local_ai_base_url=settings.ai_team_local_ai_base_url,
        local_ai_api_key=settings.ai_team_local_ai_api_key,
        embedding_base_url=settings.ai_team_embedding_base_url,
        embedding_api_key=settings.ai_team_embedding_api_key,
        web_research_gateway_url=settings.ai_team_web_research_gateway_url,
        personal_data_egress=settings.ai_team_personal_data_egress,
    )


def get_orchestrator(
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[Database, Depends(get_db)],
    slack: Annotated[SlackClient, Depends(get_slack)],
    vertex: Annotated[VertexClient, Depends(get_vertex)],
) -> TeamOrchestrator:
    return TeamOrchestrator(
        settings=settings,
        db=db,
        slack=slack,
        vertex=vertex,
        artifacts=ArtifactStore(
            bucket_name=settings.ai_team_gcs_bucket,
            db=db,
            artifact_dir=settings.ai_team_artifact_dir,
            artifact_base_url=settings.ai_team_artifact_base_url,
        ),
    )


@app.on_event("startup")
def seed_bootstrap_context() -> None:
    settings = get_settings()
    if not settings.database_url:
        return
    body = settings.context_pack()
    try:
        db = Database(settings.database_url)
        if settings.ai_team_run_migrations:
            db.ensure_automation_schema()
        if not body:
            return
        db.seed_team_doc_once(
            doc_key=TEAM_CONFIG.context_doc_key,
            title=TEAM_CONFIG.context_doc_title,
            body=body,
            metadata={"source": "context_pack.md"},
        )
        db.upsert_team_doc(
            doc_key=TEAM_CONFIG.identity_doc_key,
            title=TEAM_CONFIG.identity_doc_title,
            body=_team_identity_doc(),
            updated_by="code_bootstrap",
            metadata={"source": "code_bootstrap", "version": 8},
        )
    except Exception:
        # The container should still start so health checks and logs expose the issue.
        return


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/slack/events")
async def slack_events(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[Database, Depends(get_db)],
    orchestrator: Annotated[TeamOrchestrator, Depends(get_orchestrator)],
    x_slack_request_timestamp: Annotated[str | None, Header()] = None,
    x_slack_signature: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    body = await request.body()
    if not verify_slack_signature(
        signing_secret=settings.slack_signing_secret,
        timestamp=x_slack_request_timestamp,
        body=body,
        signature=x_slack_signature,
    ):
        raise HTTPException(status_code=401, detail="Invalid Slack signature")
    payload = json.loads(body.decode("utf-8"))
    if payload.get("type") == "url_verification":
        return JSONResponse({"challenge": payload.get("challenge")})
    event = payload.get("event") or {}
    if _should_ignore_slack_event(settings, event):
        return JSONResponse({"ok": True, "ignored": "channel_not_allowed"})
    event_id = str(payload.get("event_id") or "")
    if event_id and not db.record_slack_event(event_id, payload):
        return JSONResponse({"ok": True, "duplicate": True})
    if event.get("type") == "message":
        subtype = str(event.get("subtype") or "")
        if _is_dispatchable_slack_message_subtype(subtype):
            background_tasks.add_task(orchestrator.handle_message, _message_event(event))
        elif subtype == "message_deleted":
            channel_id, message_ts = _deleted_message_ref(event)
            background_tasks.add_task(
                orchestrator.handle_message_deleted,
                channel_id=channel_id,
                message_ts=message_ts,
            )
    return JSONResponse({"ok": True})


@app.post("/slack/interactions")
async def slack_interactions(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[Database, Depends(get_db)],
    orchestrator: Annotated[TeamOrchestrator, Depends(get_orchestrator)],
    x_slack_request_timestamp: Annotated[str | None, Header()] = None,
    x_slack_signature: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    body = await request.body()
    if not verify_slack_signature(
        signing_secret=settings.slack_signing_secret,
        timestamp=x_slack_request_timestamp,
        body=body,
        signature=x_slack_signature,
    ):
        raise HTTPException(status_code=401, detail="Invalid Slack signature")
    form = await request.form()
    payload = json.loads(str(form.get("payload") or "{}"))
    actions = payload.get("actions") or []
    if not actions:
        return JSONResponse({"ok": True})
    action = actions[0]
    action_id = str(action.get("action_id") or "")
    value = str(action.get("value") or "")
    channel_id = str((payload.get("channel") or {}).get("id") or "")
    if channel_id and not settings.is_slack_channel_allowed(channel_id):
        return JSONResponse({"ok": True, "ignored": "channel_not_allowed"})
    interaction_id = _slack_interaction_id(body)
    if not db.record_slack_interaction(interaction_id, payload):
        return JSONResponse({"ok": True, "duplicate": True})
    message = payload.get("message") or {}
    thread_ts = str(message.get("thread_ts") or message.get("ts") or "")

    dev_team_action = {
        "ai_dev_team_approve_job": "approve",
        "ai_dev_team_deny_job": "deny",
        "ai_dev_team_abort_job": "abort",
    }.get(action_id)
    if dev_team_action:
        user_id = str((payload.get("user") or {}).get("id") or "")
        action_ref = parse_dev_team_action_value(dev_team_action, value)
        if action_ref is None:
            background_tasks.add_task(
                orchestrator.handle_invalid_dev_team_action,
                action_id=action_id,
                user_id=user_id,
                channel_id=channel_id,
                thread_ts=thread_ts,
            )
            return JSONResponse({"ok": True, "ignored": "invalid_action_value"})
        background_tasks.add_task(
            orchestrator.handle_dev_team_action,
            action_id=action_id,
            job_id=action_ref.job_id,
            approval_id=action_ref.approval_id or None,
            user_id=user_id,
            channel_id=channel_id,
            thread_ts=thread_ts,
        )
        return JSONResponse({"ok": True})

    if action_id == "generate_image":
        background_tasks.add_task(
            orchestrator.generate_image_from_action,
            channel_id=channel_id,
            thread_ts=thread_ts,
            prompt=value,
        )
    return JSONResponse({"ok": True})


@app.post("/internal/daily-kickoff")
async def daily_kickoff(
    authorization: Annotated[str | None, Header()] = None,
    settings: Settings = Depends(get_settings),
    orchestrator: TeamOrchestrator = Depends(get_orchestrator),
) -> dict[str, bool]:
    _require_internal_token(settings, authorization)
    await orchestrator.daily_kickoff()
    return {"ok": True}


@app.post("/internal/bootstrap-context")
async def bootstrap_context(
    authorization: Annotated[str | None, Header()] = None,
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_db),
) -> dict[str, bool]:
    _require_internal_token(settings, authorization)
    inserted = db.seed_team_doc_once(
        doc_key=TEAM_CONFIG.context_doc_key,
        title=TEAM_CONFIG.context_doc_title,
        body=settings.context_pack(),
        metadata={"source": "context_pack.md", "manual": True},
    )
    identity_inserted = db.seed_team_doc_once(
        doc_key=TEAM_CONFIG.identity_doc_key,
        title=TEAM_CONFIG.identity_doc_title,
        body=_team_identity_doc(),
        metadata={"source": "code_bootstrap", "manual": True},
    )
    return {"ok": True, "inserted": inserted, "identity_inserted": identity_inserted}


@app.post("/internal/ingest-repos")
async def ingest_repo_context(
    authorization: Annotated[str | None, Header()] = None,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    _require_internal_token(settings, authorization)
    return {"ok": True, "results": await ingest_repos()}


@app.post("/internal/run-automations")
async def run_automations(
    authorization: Annotated[str | None, Header()] = None,
    settings: Settings = Depends(get_settings),
    orchestrator: TeamOrchestrator = Depends(get_orchestrator),
) -> dict[str, Any]:
    _require_internal_token(settings, authorization)
    return await orchestrator.run_due_automations()


@app.post("/internal/sync-slack-channels")
async def sync_slack_channels(
    authorization: Annotated[str | None, Header()] = None,
    dry_run: bool = True,
    settings: Settings = Depends(get_settings),
    slack: SlackClient = Depends(get_slack),
) -> dict[str, Any]:
    _require_internal_token(settings, authorization)
    results = []
    for profile in settings.configured_channel_profiles():
        if profile.name:
            results.append(await _sync_slack_channel_profile(slack, profile, dry_run=dry_run))
    return {"ok": True, "dry_run": dry_run, "results": results}


def _message_event(event: dict[str, Any]) -> SlackMessageEvent:
    return SlackMessageEvent(
        channel_id=str(event.get("channel") or ""),
        message_ts=str(event.get("ts") or ""),
        thread_ts=event.get("thread_ts"),
        text=str(event.get("text") or ""),
        user_id=event.get("user"),
        bot_id=event.get("bot_id"),
        files=list(event.get("files") or []),
        raw_event=event,
    )


def _is_dispatchable_slack_message_subtype(subtype: str | None) -> bool:
    return (subtype or "").strip() in {"", "file_share"}


def _deleted_message_ref(event: dict[str, Any]) -> tuple[str, str]:
    previous = event.get("previous_message") if isinstance(event.get("previous_message"), dict) else {}
    channel_id = str(event.get("channel") or previous.get("channel") or "")
    message_ts = str(event.get("deleted_ts") or previous.get("ts") or "")
    return channel_id, message_ts


def _should_ignore_slack_event(settings: Settings, event: dict[str, Any]) -> bool:
    if event.get("type") != "message":
        return True
    channel_id = _event_channel_id(event)
    return not channel_id or not settings.is_slack_channel_allowed(channel_id)


def _event_channel_id(event: dict[str, Any]) -> str:
    channel_id = str(event.get("channel") or "")
    if channel_id:
        return channel_id
    previous = event.get("previous_message") if isinstance(event.get("previous_message"), dict) else {}
    return str(previous.get("channel") or "")


def _slack_interaction_id(body: bytes) -> str:
    return f"sha256:{hashlib.sha256(body).hexdigest()}"


def _require_internal_token(settings: Settings, authorization: str | None) -> None:
    expected = settings.ai_team_internal_token
    if not expected:
        raise HTTPException(status_code=503, detail="AI_TEAM_INTERNAL_TOKEN is not configured")
    if not hmac.compare_digest(authorization or "", f"Bearer {expected}"):
        raise HTTPException(status_code=401, detail="Invalid internal token")


async def _sync_slack_channel_profile(
    slack: SlackClient,
    profile: ChannelProfile,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "key": profile.key,
        "configured_id": profile.id,
        "configured_name": profile.name,
        "manage_slack": profile.manage_slack,
        "actions": [],
    }
    if not profile.manage_slack:
        result["status"] = "skipped"
        result["reason"] = "manage_slack is false for this configured workstream"
        return result
    try:
        channel_id = profile.id
        if channel_id:
            info = await slack.channel_info(channel_id)
            current_name = str(info.get("name") or "").strip()
            result["current_name"] = current_name
            if profile.name and current_name and current_name != profile.name:
                result["actions"].append({"action": "rename", "from": current_name, "to": profile.name})
                if not dry_run:
                    renamed = await slack.rename_channel(channel_id, profile.name)
                    result["current_name"] = str(renamed.get("name") or profile.name)
        else:
            result["actions"].append({"action": "create_public_channel", "name": profile.name})
            if not dry_run:
                created = await slack.create_public_channel(profile.name)
                channel_id = str(created.get("id") or "")
                result["created_id"] = channel_id
                result["current_name"] = str(created.get("name") or profile.name)
        if channel_id and profile.topic:
            result["actions"].append({"action": "set_topic", "topic": profile.topic})
            if not dry_run:
                await slack.set_channel_topic(channel_id, profile.topic)
        if channel_id and profile.purpose:
            result["actions"].append({"action": "set_purpose", "purpose": profile.purpose})
            if not dry_run:
                await slack.set_channel_purpose(channel_id, profile.purpose)
        result["channel_id"] = channel_id
        result["status"] = "planned" if dry_run else "synced"
    except Exception as exc:
        result["status"] = "error"
        result["error"] = str(exc)
    return result


def _team_identity_doc() -> str:
    roster = "\n".join(f"- {persona.display_name}: {persona.role}." for persona in routing_roster())
    org_line = f" for {TEAM_CONFIG.organization}" if TEAM_CONFIG.organization else ""
    connectors = "\n".join(
        f"- {connector.name} ({connector.type}): {connector.description or 'configured connector'}"
        for connector in TEAM_CONFIG.connector_configs()
        if connector.enabled
    )
    artifact_types = "\n".join(
        f"- {artifact.name}: {artifact.description or 'configured artifact type'}"
        for artifact in TEAM_CONFIG.artifact_type_configs()
    )
    return f"""This workspace is {TEAM_CONFIG.name}, an internal AI teammate room{org_line}.

The team exists to discuss company workstreams: strategy, product/service direction, growth, sales, customer understanding, content, design, operations, technology, legal/privacy, finance and other configured business questions. The company/domain setup lives in CONFIG_PATH, connector config and persona markdown files, not in application code. It should feel like a lively team chat with smart, warm AI teammates, but all members are AI teammates, not human employees.

Team members:

{roster}

Configured connectors:

{connectors or "- No connectors configured."}

Configured artifact types:

{artifact_types or "- No artifact types configured."}

Capabilities:

- Discuss in Slack channels and threads.
- Use live workspace/team documents, short recent channel context and configured connectors as context.
- Treat ordinary channel conversation as human-like short-term memory: use recent same-channel messages, and use the Slack context tool when more same-channel history is needed.
- Let configured teammates call public web, GitHub, browser/screenshot and automation tools when their own reasoning says the task needs them.
- Analyze uploaded screenshots, mockups and images.
- Capture desktop and mobile screenshots of public URLs when UI/UX/frontend review needs live visuals.
- Suggest image drafts and generate them only after user confirmation.
- Draft structured artifacts such as decision memos, launch plans, customer replies, meeting summaries, policies, briefs and coding-agent prompts when the configured team needs them.
- Update live team documents directly when the user asks the team to remember or change durable context.
- Update only exactly allowlisted Markdown documents when a configured Slack admin gives an affirmative request ending in `CONFIRM GITHUB WRITE`.
- If memory later turns out to be wrong, treat the newest correction as authoritative and update the relevant live document.

Boundaries:

- The team is not a real employee list and must not represent AI teammates as human employees.
- Team answers are advisory and are not formal legal advice.
- The team does not autonomously write code, run tests, inspect databases, validate production rows, deploy, publish public copy, monitor/scale cloud resources, send outreach or change billing.
- GitHub writing requires an exact Markdown target allowlist, a configured Slack admin, the final `CONFIRM GITHUB WRITE` marker and an unchanged source blob SHA.
- If context is missing, say so and label assumptions.
"""
