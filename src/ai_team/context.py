from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .db import Database
from .settings import Settings


@dataclass(frozen=True)
class RetrievedContext:
    prompt_text: str
    citations: list[str]


def _format_thread(messages: list[dict[str, Any]], *, max_messages: int) -> str:
    lines: list[str] = []
    for msg in messages[-max(1, max_messages) :]:
        who = msg.get("persona_id") or msg.get("slack_user_id") or msg.get("bot_id") or "user"
        text = str(msg.get("text") or "").strip()
        if text:
            lines.append(f"{who}: {text}")
    return "\n".join(lines)


def format_channel_messages(messages: list[dict[str, Any]]) -> tuple[str, list[str]]:
    lines: list[str] = []
    citations: list[str] = []
    for msg in messages:
        who = msg.get("persona_id") or msg.get("slack_user_id") or msg.get("bot_id") or "user"
        text = str(msg.get("text") or "").strip()
        if not text:
            continue
        citation = f"slack:{msg.get('channel_id')}:{msg.get('message_ts')}"
        citations.append(citation)
        lines.append(f"Slack message {citation} - {who}: {text}")
    return "\n".join(lines), citations


def format_previous_threads(messages: list[dict[str, Any]]) -> tuple[str, list[str]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for msg in messages:
        root_ts = str(msg.get("root_thread_ts") or msg.get("thread_ts") or msg.get("message_ts") or "")
        if not root_ts:
            continue
        grouped.setdefault(root_ts, []).append(msg)

    blocks: list[str] = []
    citations: list[str] = []
    for root_ts, thread_messages in grouped.items():
        last_at = thread_messages[0].get("last_message_at") if thread_messages else None
        header = f"## Previous thread {root_ts}"
        if last_at:
            header += f" (latest stored message: {last_at})"
        lines = [header]
        for msg in thread_messages:
            who = msg.get("persona_id") or msg.get("slack_user_id") or msg.get("bot_id") or "user"
            text = str(msg.get("text") or "").strip()
            if not text:
                continue
            citation = f"slack:{msg.get('channel_id')}:{msg.get('message_ts')}"
            citations.append(citation)
            lines.append(f"Slack message {citation} - {who}: {text}")
        if len(lines) > 1:
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks), citations


def _format_repo_chunks(chunks: list[dict[str, Any]]) -> tuple[str, list[str]]:
    blocks: list[str] = []
    citations: list[str] = []
    for chunk in chunks:
        citation = f"{chunk['repo']}:{chunk['path']}@{str(chunk['commit_sha'])[:12]}#{chunk['chunk_index']}"
        citations.append(citation)
        content = str(chunk.get("content") or "").strip()
        blocks.append(f"Source: {chunk['repo']}:{chunk['path']} " f"(internal id: {citation})\n{content}")
    return "\n\n".join(blocks), citations


def _format_channel_profile(settings: Settings, channel_id: str) -> str:
    profile = settings.channel_profile_for(channel_id)
    if not profile:
        return ""
    lines = [f"Slack channel: #{profile.name}" if profile.name else f"Slack channel id: {channel_id}"]
    if profile.kind:
        lines.append(f"Workstream kind: {profile.kind}")
    if profile.workstream:
        lines.append(f"Workstream: {profile.workstream}")
    if profile.context_label:
        lines.append(f"Primary context: {profile.context_label}")
    if profile.topic:
        lines.append(f"Channel topic: {profile.topic}")
    if profile.focus:
        lines.append(f"Primary work here: {profile.focus}")
    if profile.lead_persona_ids:
        lines.append(f"Natural lead teammates in this channel: {', '.join(profile.lead_persona_ids)}")
    if profile.connector_specs:
        lines.append(f"Connector scope for this channel: {', '.join(profile.connector_specs)}")
    if profile.repo_specs:
        lines.append(f"Legacy GitHub repository scope for this channel: {', '.join(profile.repo_specs)}")
    if profile.artifact_type_ids:
        lines.append(f"Likely artifact types: {', '.join(profile.artifact_type_ids)}")
    if profile.memory_scope:
        lines.append(f"Memory scope: {profile.memory_scope}")
    lines.append(
        "Boundary: answer from this channel's workstream and primary context first. Do not bring in other channels, "
        "clients, departments or products unless the user asks, it is explicitly relevant as a comparison, or it is "
        "stable shared company context. If you cross-reference another workstream, label it as a comparison."
    )
    return "\n".join(lines)


def _repo_search_query(query: str, thread_messages: list[dict[str, Any]]) -> str:
    clean_query = query.strip()
    if not clean_query:
        return clean_query
    tail_texts = [
        str(message.get("text") or "").strip()
        for message in thread_messages[-6:]
        if str(message.get("text") or "").strip()
    ]
    if not tail_texts:
        return clean_query
    return f"{clean_query}\n" + "\n".join(tail_texts)[-2500:]


def build_context(
    *,
    settings: Settings,
    db: Database,
    channel_id: str,
    thread_ts: str | None,
    query: str,
    query_embedding: str | None = None,
    thread_context_limit: int | None = None,
    recent_channel_context_limit: int | None = None,
    repo_context_limit: int | None = None,
    memory_context_limit: int | None = None,
    include_team_docs: bool = True,
) -> RetrievedContext:
    thread_context_limit = (
        settings.ai_team_thread_context_limit if thread_context_limit is None else thread_context_limit
    )
    thread_context_limit = max(0, thread_context_limit)
    thread_messages = (
        db.thread_messages(channel_id, thread_ts, limit=thread_context_limit)
        if thread_ts and thread_context_limit > 0
        else []
    )
    thread = _format_thread(thread_messages, max_messages=thread_context_limit) if thread_messages else ""
    recent_channel_context_limit = (
        settings.ai_team_recent_channel_context_limit
        if recent_channel_context_limit is None
        else recent_channel_context_limit
    )
    recent_channel_context_limit = max(0, recent_channel_context_limit)
    recent_channel_messages = (
        db.recent_channel_messages(
            channel_id,
            days=max(1, settings.ai_team_recent_channel_context_days),
            limit=recent_channel_context_limit,
            exclude_thread_ts=thread_ts,
        )
        if recent_channel_context_limit > 0
        else []
    )
    recent_channel_text, recent_channel_citations = format_channel_messages(recent_channel_messages)
    repo_context_limit = 8 if repo_context_limit is None else repo_context_limit
    repo_context_limit = max(0, repo_context_limit)
    repo_query = _repo_search_query(query, thread_messages)
    allowed_repo_specs = settings.repo_specs_for_channel(channel_id)
    repo_chunks = (
        db.search_repo_chunks(
            repo_query,
            limit=repo_context_limit,
            query_embedding=query_embedding,
            repo_specs=allowed_repo_specs,
        )
        if query.strip() and repo_context_limit > 0 and allowed_repo_specs
        else []
    )
    repo_text, citations = _format_repo_chunks(repo_chunks)
    memory_context_limit = (
        settings.ai_team_memory_context_limit if memory_context_limit is None else memory_context_limit
    )
    memory_context_limit = max(0, memory_context_limit)
    memories = (
        db.recent_memories(limit=memory_context_limit, channel_id=channel_id)
        if memory_context_limit > 0
        else []
    )
    memory_text = "\n".join(f"- {m['kind']}: {m['title']} - {m['body']}" for m in memories)
    include_project_docs = include_team_docs and settings.uses_project_context_docs(channel_id)
    docs = db.team_docs() if include_project_docs else []
    docs_text = "\n\n".join(f"## {doc['title']}\n{doc['body']}" for doc in docs)
    channel_profile_text = _format_channel_profile(settings, channel_id)

    parts = [
        "# Operating Context",
        (
            "Conversational memory is intentionally human-like and channel-scoped: recent channel messages from the "
            f"last {max(1, settings.ai_team_recent_channel_context_days)} day(s) may be included below. The current "
            f"Slack thread includes up to the latest {thread_context_limit} stored messages. When more Slack context "
            "is needed, use the private slack_context tool instead of guessing from this base context."
        ),
    ]
    if include_project_docs:
        parts.append(
            "The live workspace context for this channel is stored in Postgres team_docs. The bootstrap markdown is "
            "not a runtime source after initial seeding."
        )
    else:
        parts.append(
            "This Slack channel does not use configured live team_docs. Use only same-channel conversation, "
            "same-channel memory and retrieved connector/repository context scoped for this channel."
        )
    if channel_profile_text:
        parts.extend(["# Slack Channel Profile", channel_profile_text])
    if docs_text:
        parts.extend(["# Editable Team Docs", docs_text])
    if memory_text:
        parts.extend(["# Recent Team Memory", memory_text])
    if thread:
        parts.extend(["# Current Slack Thread", thread])
    if recent_channel_text:
        parts.extend(["# Recent Channel Conversation", recent_channel_text])
    if repo_text:
        parts.extend(["# Retrieved Repo Context", repo_text])
    parts.append(
        "# Grounding Rule\n"
        "Use retrieved connector/workspace context for grounding, but do not paste raw internal source IDs, commit hashes "
        "or chunk IDs in visible Slack replies. If source precision matters, mention sources in a human-readable way "
        "such as PRODUCT.md, docs/roadmap.md, an about page, or a short Sources line with file names. "
        "When context is missing, say it is an assumption."
    )
    return RetrievedContext(
        prompt_text="\n\n".join(part for part in parts if part.strip()),
        citations=[*recent_channel_citations, *citations],
    )
