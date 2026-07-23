from __future__ import annotations

import json
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg.rows import dict_row


def _tsquery_token(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "", value.lower())


def _repo_scope_sql(repo_specs: list[str] | None) -> tuple[str, list[Any]]:
    if repo_specs is None:
        # None is reserved for explicitly trusted internal callers. An empty or
        # malformed configured scope must never widen to every indexed repo.
        return "", []
    exact_repos: list[str] = []
    owners: list[str] = []
    for spec in repo_specs or []:
        clean = spec.strip().lower()
        if not clean:
            continue
        if clean.endswith("/*") and "/" in clean:
            owners.append(clean[:-2])
        elif "/" in clean:
            exact_repos.append(clean)
    clauses: list[str] = []
    params: list[Any] = []
    if exact_repos:
        clauses.append("lower(repo) = ANY(%s::text[])")
        params.append(exact_repos)
    if owners:
        clauses.append("split_part(lower(repo), '/', 1) = ANY(%s::text[])")
        params.append(owners)
    if not clauses:
        return " AND FALSE", []
    return f" AND ({' OR '.join(clauses)})", params


@dataclass(frozen=True)
class StoredMessage:
    channel_id: str
    message_ts: str
    thread_ts: str | None
    text: str
    persona_id: str | None = None
    slack_user_id: str | None = None
    bot_id: str | None = None
    files: list[dict[str, Any]] | None = None
    raw_event: dict[str, Any] | None = None


@dataclass(frozen=True)
class AutomationRecord:
    id: str
    title: str
    description: str
    task_prompt: str
    kind: str
    status: str
    schedule_kind: str
    interval_minutes: int | None
    time_of_day: str | None
    timezone: str
    action_policy: str
    post_policy: str
    owner_persona_id: str | None
    channel_id: str
    thread_ts: str | None
    created_by: str | None
    source_message_ts: str | None
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_result_hash: str | None
    last_observed_hash: str | None
    metadata: dict[str, Any]


@dataclass(frozen=True)
class VisualArtifactRecord:
    id: str
    slack_file_id: str | None
    slack_channel_id: str
    slack_thread_ts: str | None
    gcs_uri: str
    mime_type: str
    source: str
    prompt: str | None
    model: str | None
    metadata: dict[str, Any]
    created_at: datetime


class Database:
    REPO_INGESTION_LOCK_ID = 8715143001
    AUTOMATION_RUNNER_LOCK_ID = 8715143002
    DAILY_KICKOFF_LOCK_ID = 8715143003

    def __init__(self, database_url: str):
        self.database_url = database_url

    @contextmanager
    def connect(self) -> Iterator[psycopg.Connection]:
        if not self.database_url:
            raise RuntimeError("DATABASE_URL is not configured")
        with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
            yield conn

    def record_slack_event(self, event_id: str, payload: dict[str, Any]) -> bool:
        with self.connect() as conn:
            result = conn.execute(
                """
                INSERT INTO slack_events (event_id, payload)
                VALUES (%s, %s::jsonb)
                ON CONFLICT (event_id) DO NOTHING
                RETURNING event_id
                """,
                (event_id, json.dumps(payload)),
            ).fetchone()
            conn.commit()
            return result is not None

    def record_slack_interaction(self, interaction_id: str, payload: dict[str, Any]) -> bool:
        with self.connect() as conn:
            result = conn.execute(
                """
                INSERT INTO slack_interactions (interaction_id, payload)
                VALUES (%s, %s::jsonb)
                ON CONFLICT (interaction_id) DO NOTHING
                RETURNING interaction_id
                """,
                (interaction_id, json.dumps(payload)),
            ).fetchone()
            conn.commit()
            return result is not None

    @contextmanager
    def repo_ingestion_lock(self) -> Iterator[bool]:
        with self.connect() as conn:
            row = conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (self.REPO_INGESTION_LOCK_ID,)).fetchone()
            locked = bool(row["locked"]) if row else False
            try:
                yield locked
            finally:
                if locked:
                    conn.execute("SELECT pg_advisory_unlock(%s)", (self.REPO_INGESTION_LOCK_ID,))
                    conn.commit()

    @contextmanager
    def automation_runner_lock(self) -> Iterator[bool]:
        with self.connect() as conn:
            row = conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (self.AUTOMATION_RUNNER_LOCK_ID,)).fetchone()
            locked = bool(row["locked"]) if row else False
            try:
                yield locked
            finally:
                if locked:
                    conn.execute("SELECT pg_advisory_unlock(%s)", (self.AUTOMATION_RUNNER_LOCK_ID,))
                    conn.commit()

    @contextmanager
    def daily_kickoff_lock(self) -> Iterator[bool]:
        with self.connect() as conn:
            row = conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (self.DAILY_KICKOFF_LOCK_ID,)).fetchone()
            locked = bool(row["locked"]) if row else False
            try:
                yield locked
            finally:
                if locked:
                    conn.execute("SELECT pg_advisory_unlock(%s)", (self.DAILY_KICKOFF_LOCK_ID,))
                    conn.commit()

    def ensure_automation_schema(self) -> None:
        with self.connect() as conn:
            conn.execute(SECURITY_SCHEMA_SQL)
            conn.execute(AUTOMATION_SCHEMA_SQL)
            conn.execute(OPEN_LOOPS_SCHEMA_SQL)
            conn.execute(PERSONA_SIGNALS_SCHEMA_SQL)
            conn.commit()

    def daily_kickoff_exists(self, *, channel_id: str, kickoff_date: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM slack_messages
                WHERE channel_id = %s
                  AND raw_event->>'source' = 'scheduler'
                  AND raw_event->>'kind' = 'daily_kickoff'
                  AND raw_event->>'date' = %s
                LIMIT 1
                """,
                (channel_id, kickoff_date),
            ).fetchone()
        return row is not None

    def store_message(self, message: StoredMessage) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO slack_messages (
                    channel_id, thread_ts, message_ts, slack_user_id, bot_id,
                    persona_id, text, files, raw_event
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                ON CONFLICT (channel_id, message_ts) DO UPDATE SET
                    text = EXCLUDED.text,
                    files = EXCLUDED.files,
                    raw_event = EXCLUDED.raw_event
                """,
                (
                    message.channel_id,
                    message.thread_ts,
                    message.message_ts,
                    message.slack_user_id,
                    message.bot_id,
                    message.persona_id,
                    message.text,
                    json.dumps(message.files or []),
                    json.dumps(message.raw_event or {}),
                ),
            )
            conn.commit()

    def delete_slack_message_and_derived_context(self, *, channel_id: str, message_ts: str) -> dict[str, int]:
        with self.connect() as conn:
            rolled_back_docs = 0
            deleted_docs = 0
            doc_rows = conn.execute(
                """
                SELECT doc_key, metadata
                FROM team_docs
                WHERE metadata->>'slack_message_ts' = %s
                  AND COALESCE(metadata->>'slack_channel_id', %s) = %s
                """,
                (message_ts, channel_id, channel_id),
            ).fetchall()
            for row in doc_rows:
                metadata = row.get("metadata") or {}
                previous_doc = metadata.get("previous_doc") if isinstance(metadata, dict) else None
                if isinstance(previous_doc, dict) and previous_doc.get("exists"):
                    result = conn.execute(
                        """
                        UPDATE team_docs
                        SET title = %s,
                            body = %s,
                            updated_by = %s,
                            metadata = %s::jsonb,
                            updated_at = now()
                        WHERE doc_key = %s
                          AND metadata->>'slack_message_ts' = %s
                          AND COALESCE(metadata->>'slack_channel_id', %s) = %s
                        """,
                        (
                            str(previous_doc.get("title") or ""),
                            str(previous_doc.get("body") or ""),
                            str(previous_doc.get("updated_by") or "system"),
                            json.dumps(previous_doc.get("metadata") or {}),
                            row["doc_key"],
                            message_ts,
                            channel_id,
                            channel_id,
                        ),
                    )
                    rolled_back_docs += max(0, result.rowcount)
                else:
                    result = conn.execute(
                        """
                        DELETE FROM team_docs
                        WHERE doc_key = %s
                          AND metadata->>'slack_message_ts' = %s
                          AND COALESCE(metadata->>'slack_channel_id', %s) = %s
                        """,
                        (row["doc_key"], message_ts, channel_id, channel_id),
                    )
                    deleted_docs += max(0, result.rowcount)

            deleted_memories = conn.execute(
                """
                DELETE FROM agent_memories
                WHERE metadata->>'slack_message_ts' = %s
                  AND COALESCE(metadata->>'slack_channel_id', %s) = %s
                """,
                (message_ts, channel_id, channel_id),
            ).rowcount
            deleted_artifacts = conn.execute(
                """
                DELETE FROM visual_artifacts
                WHERE slack_channel_id = %s
                  AND (
                    metadata->>'message_ts' = %s
                    OR metadata->>'source_message_ts' = %s
                  )
                """,
                (channel_id, message_ts, message_ts),
            ).rowcount
            cancelled_automations = conn.execute(
                """
                UPDATE automations
                SET status = 'cancelled',
                    updated_at = now(),
                    metadata = metadata || %s::jsonb
                WHERE channel_id = %s
                  AND status IN ('pending', 'active')
                  AND source_message_ts = %s
                """,
                (json.dumps({"cancelled_by_deleted_message_ts": message_ts}), channel_id, message_ts),
            ).rowcount
            deleted_messages = conn.execute(
                """
                DELETE FROM slack_messages
                WHERE channel_id = %s
                  AND (
                    message_ts = %s
                    OR raw_event->>'source_message_ts' = %s
                  )
                """,
                (channel_id, message_ts, message_ts),
            ).rowcount
            conn.commit()
        return {
            "slack_messages": max(0, deleted_messages),
            "agent_memories": max(0, deleted_memories),
            "team_docs_rolled_back": rolled_back_docs,
            "team_docs_deleted": deleted_docs,
            "visual_artifacts": max(0, deleted_artifacts),
            "automations_cancelled": max(0, cancelled_automations),
        }

    def thread_messages(self, channel_id: str, thread_ts: str | None, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT persona_id, slack_user_id, bot_id, text, files, message_ts, created_at
                FROM slack_messages
                WHERE channel_id = %s
                  AND COALESCE(thread_ts, message_ts) = %s
                ORDER BY message_ts DESC
                LIMIT %s
                """,
                (channel_id, thread_ts, limit),
            ).fetchall()
        return list(reversed(rows))

    def latest_visual_artifacts_for_thread(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        source: str = "browser_screenshot",
        limit: int = 6,
        url: str | None = None,
    ) -> list[VisualArtifactRecord]:
        clean_url = (url or "").strip()
        url_filter_sql = ""
        params: list[Any] = [channel_id, thread_ts, source]
        if clean_url:
            url_filter_sql = """
                      AND (
                          metadata->>'url' = %s
                          OR metadata->>'final_url' = %s
                      )
            """
            params.extend([clean_url, clean_url])
        params.append(max(1, limit))
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                WITH scoped AS (
                    SELECT id,
                           slack_file_id,
                           slack_channel_id,
                           slack_thread_ts,
                           gcs_uri,
                           mime_type,
                           source,
                           prompt,
                           model,
                           metadata,
                           created_at,
                           COALESCE(metadata->>'message_ts', id::text)
                               || ':'
                               || COALESCE(metadata->>'final_url', metadata->>'url', '') AS capture_key
                    FROM visual_artifacts
                    WHERE slack_channel_id = %s
                      AND slack_thread_ts = %s
                      AND source = %s
                      {url_filter_sql}
                ),
                latest AS (
                    SELECT capture_key
                    FROM scoped
                    ORDER BY created_at DESC
                    LIMIT 1
                )
                SELECT id,
                       slack_file_id,
                       slack_channel_id,
                       slack_thread_ts,
                       gcs_uri,
                       mime_type,
                       source,
                       prompt,
                       model,
                       metadata,
                       created_at
                FROM scoped
                WHERE capture_key = (SELECT capture_key FROM latest)
                ORDER BY created_at ASC
                LIMIT %s
                """,
                tuple(params),
            ).fetchall()
        return [
            VisualArtifactRecord(
                id=str(row["id"]),
                slack_file_id=row.get("slack_file_id"),
                slack_channel_id=str(row["slack_channel_id"]),
                slack_thread_ts=row.get("slack_thread_ts"),
                gcs_uri=str(row["gcs_uri"]),
                mime_type=str(row["mime_type"]),
                source=str(row["source"]),
                prompt=row.get("prompt"),
                model=row.get("model"),
                metadata=row.get("metadata") if isinstance(row.get("metadata"), dict) else {},
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def update_visual_artifact_metadata(
        self,
        *,
        artifact_ids: list[str],
        metadata: dict[str, Any],
        model: str | None = None,
    ) -> int:
        if not artifact_ids:
            return 0
        with self.connect() as conn:
            result = conn.execute(
                """
                UPDATE visual_artifacts
                SET metadata = metadata || %s::jsonb,
                    model = COALESCE(%s, model)
                WHERE id = ANY(%s::uuid[])
                """,
                (json.dumps(metadata), model, artifact_ids),
            )
            conn.commit()
        return max(0, result.rowcount)

    def recent_channel_messages(
        self,
        channel_id: str,
        *,
        days: int = 2,
        limit: int = 24,
        exclude_thread_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT channel_id, persona_id, slack_user_id, bot_id, text, files, message_ts, thread_ts, created_at
                FROM slack_messages
                WHERE channel_id = %s
                  AND text <> ''
                  AND created_at >= now() - (%s::int * interval '1 day')
                  AND (%s::text IS NULL OR COALESCE(thread_ts, message_ts) <> %s::text)
                ORDER BY message_ts DESC
                LIMIT %s
                """,
                (channel_id, max(1, days), exclude_thread_ts, exclude_thread_ts, limit),
            ).fetchall()
        return list(reversed(rows))

    def previous_thread_messages(
        self,
        channel_id: str,
        *,
        days: int = 14,
        thread_limit: int = 3,
        messages_per_thread: int = 18,
        exclude_thread_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                WITH previous_threads AS (
                    SELECT COALESCE(thread_ts, message_ts) AS root_thread_ts,
                           max(created_at) AS last_message_at
                    FROM slack_messages
                    WHERE channel_id = %s
                      AND text <> ''
                      AND created_at >= now() - (%s::int * interval '1 day')
                      AND (%s::text IS NULL OR COALESCE(thread_ts, message_ts) <> %s::text)
                    GROUP BY COALESCE(thread_ts, message_ts)
                    ORDER BY last_message_at DESC
                    LIMIT %s
                ),
                ranked_messages AS (
                    SELECT sm.channel_id,
                           sm.persona_id,
                           sm.slack_user_id,
                           sm.bot_id,
                           sm.text,
                           sm.files,
                           sm.message_ts,
                           sm.thread_ts,
                           sm.created_at,
                           pt.root_thread_ts,
                           pt.last_message_at,
                           row_number() OVER (
                               PARTITION BY pt.root_thread_ts
                               ORDER BY sm.created_at ASC, sm.message_ts ASC
                           ) AS first_rank,
                           row_number() OVER (
                               PARTITION BY pt.root_thread_ts
                               ORDER BY sm.created_at DESC, sm.message_ts DESC
                           ) AS recent_rank
                    FROM slack_messages sm
                    JOIN previous_threads pt
                      ON COALESCE(sm.thread_ts, sm.message_ts) = pt.root_thread_ts
                    WHERE sm.channel_id = %s
                      AND sm.text <> ''
                )
                SELECT channel_id, persona_id, slack_user_id, bot_id, text, files, message_ts, thread_ts,
                       created_at, root_thread_ts, last_message_at
                FROM ranked_messages
                WHERE first_rank = 1
                   OR recent_rank <= GREATEST(1, %s::int - 1)
                ORDER BY last_message_at DESC, root_thread_ts, created_at ASC, message_ts ASC
                """,
                (
                    channel_id,
                    max(1, days),
                    exclude_thread_ts,
                    exclude_thread_ts,
                    max(1, thread_limit),
                    channel_id,
                    max(1, messages_per_thread),
                ),
            ).fetchall()
        return rows

    def search_channel_messages(
        self,
        channel_id: str,
        *,
        terms: list[str],
        limit: int = 12,
        exclude_thread_ts: str | None = None,
        older_than_days: int | None = None,
    ) -> list[dict[str, Any]]:
        tsquery = " | ".join(_tsquery_token(term) for term in terms if _tsquery_token(term))
        if not tsquery:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT channel_id, persona_id, slack_user_id, bot_id, text, files, message_ts, thread_ts, created_at,
                       ts_rank(to_tsvector('simple', text), to_tsquery('simple', %s)) AS rank
                FROM slack_messages
                WHERE channel_id = %s
                  AND text <> ''
                  AND to_tsvector('simple', text) @@ to_tsquery('simple', %s)
                  AND (%s::text IS NULL OR COALESCE(thread_ts, message_ts) <> %s::text)
                  AND (%s::int IS NULL OR created_at < now() - (%s::int * interval '1 day'))
                ORDER BY rank DESC, message_ts DESC
                LIMIT %s
                """,
                (
                    tsquery,
                    channel_id,
                    tsquery,
                    exclude_thread_ts,
                    exclude_thread_ts,
                    older_than_days,
                    older_than_days,
                    limit,
                ),
            ).fetchall()
        return rows

    def recent_memories(self, limit: int = 20, channel_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT kind, title, body, metadata, created_at
                FROM agent_memories
                WHERE (%s::text IS NULL
                    OR metadata->>'slack_channel_id' = %s::text
                    OR metadata->>'slack_channel_id' = '*')
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (channel_id, channel_id, limit),
            ).fetchall()

    def add_memory(self, kind: str, title: str, body: str, metadata: dict[str, Any] | None = None) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_memories (kind, title, body, metadata)
                VALUES (%s, %s, %s, %s::jsonb)
                """,
                (kind, title, body, json.dumps(metadata or {})),
            )
            conn.commit()

    def add_open_loop(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        summary: str,
        kind: str = "commitment",
        owner: str | None = None,
        due_label: str | None = None,
        source_message_ts: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        loop_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO open_loops (
                    id, channel_id, thread_ts, summary, kind, owner, due_label, source_message_ts, metadata
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    loop_id,
                    channel_id,
                    thread_ts,
                    summary,
                    kind,
                    owner,
                    due_label,
                    source_message_ts,
                    json.dumps(metadata or {}),
                ),
            )
            conn.commit()
        return loop_id

    def open_loops(
        self,
        channel_id: str,
        *,
        limit: int = 20,
        status: str | None = "open",
        thread_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT id, channel_id, thread_ts, summary, kind, owner, status, due_label,
                       source_message_ts, created_at, updated_at
                FROM open_loops
                WHERE channel_id = %s
                  AND (%s::text IS NULL OR status = %s::text)
                  AND (%s::text IS NULL OR thread_ts = %s::text)
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (channel_id, status, status, thread_ts, thread_ts, limit),
            ).fetchall()

    def close_open_loop(self, loop_id: str, *, reason: str = "") -> bool:
        try:
            uuid.UUID(str(loop_id))
        except (ValueError, TypeError, AttributeError):
            return False
        with self.connect() as conn:
            row = conn.execute(
                """
                UPDATE open_loops
                SET status = 'closed', closed_reason = %s, updated_at = now()
                WHERE id = %s AND status = 'open'
                RETURNING id
                """,
                (reason, loop_id),
            ).fetchone()
            conn.commit()
        return row is not None

    def add_persona_signal(
        self,
        *,
        channel_id: str,
        persona_id: str,
        score: int,
        source: str = "assessment",
        message_ts: str | None = None,
        note: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO persona_signals (id, channel_id, persona_id, score, source, message_ts, note)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (str(uuid.uuid4()), channel_id, persona_id, int(score), source, message_ts, note),
            )
            conn.commit()

    def persona_usefulness(self, channel_id: str, *, sample: int = 240) -> list[dict[str, Any]]:
        """Average contribution score per persona over the most recent signals in a channel."""
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT persona_id,
                       AVG(score)::float AS avg_score,
                       COUNT(*) AS n
                FROM (
                    SELECT persona_id, score
                    FROM persona_signals
                    WHERE channel_id = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                ) recent
                GROUP BY persona_id
                ORDER BY avg_score DESC
                """,
                (channel_id, sample),
            ).fetchall()

    def team_docs(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT doc_key, title, body, updated_by, metadata, updated_at
                FROM team_docs
                ORDER BY doc_key
                """
            ).fetchall()

    def has_team_doc(self, doc_key: str) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT 1 FROM team_docs WHERE doc_key = %s", (doc_key,)).fetchone()
        return row is not None

    def upsert_team_doc(
        self,
        *,
        doc_key: str,
        title: str,
        body: str,
        updated_by: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO team_docs (doc_key, title, body, updated_by, metadata, updated_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, now())
                ON CONFLICT (doc_key) DO UPDATE SET
                    title = EXCLUDED.title,
                    body = EXCLUDED.body,
                    updated_by = EXCLUDED.updated_by,
                    metadata = EXCLUDED.metadata,
                    updated_at = now()
                """,
                (doc_key, title, body, updated_by, json.dumps(metadata or {})),
            )
            conn.commit()

    def seed_team_doc_once(
        self,
        *,
        doc_key: str,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        with self.connect() as conn:
            result = conn.execute(
                """
                INSERT INTO team_docs (doc_key, title, body, updated_by, metadata)
                VALUES (%s, %s, %s, 'bootstrap', %s::jsonb)
                ON CONFLICT (doc_key) DO NOTHING
                RETURNING doc_key
                """,
                (doc_key, title, body, json.dumps(metadata or {})),
            ).fetchone()
            conn.commit()
            return result is not None

    def create_doc_update_proposal(
        self,
        *,
        proposal_id: str,
        doc_key: str,
        title: str,
        proposed_body: str,
        rationale: str,
        proposed_by: str,
        slack_channel_id: str,
        slack_thread_ts: str | None,
        slack_message_ts: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO proposed_doc_updates (
                    id, doc_key, title, proposed_body, rationale, proposed_by,
                    slack_channel_id, slack_message_ts, slack_thread_ts
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    proposal_id,
                    doc_key,
                    title,
                    proposed_body,
                    rationale,
                    proposed_by,
                    slack_channel_id,
                    slack_message_ts,
                    slack_thread_ts,
                ),
            )
            conn.commit()

    def approve_doc_update(self, proposal_id: str, approved_by: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            proposal = conn.execute(
                """
                UPDATE proposed_doc_updates
                SET status = 'approved', decided_at = now()
                WHERE id = %s AND status = 'pending'
                RETURNING doc_key, title, proposed_body, rationale, proposed_by, slack_channel_id, slack_thread_ts
                """,
                (proposal_id,),
            ).fetchone()
            if not proposal:
                conn.commit()
                return None
            conn.execute(
                """
                INSERT INTO team_docs (doc_key, title, body, updated_by, metadata, updated_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, now())
                ON CONFLICT (doc_key) DO UPDATE SET
                    title = EXCLUDED.title,
                    body = EXCLUDED.body,
                    updated_by = EXCLUDED.updated_by,
                    metadata = EXCLUDED.metadata,
                    updated_at = now()
                """,
                (
                    proposal["doc_key"],
                    proposal["title"],
                    proposal["proposed_body"],
                    approved_by,
                    json.dumps({"proposal_id": proposal_id, "rationale": proposal["rationale"]}),
                ),
            )
            conn.commit()
            return proposal

    def reject_doc_update(self, proposal_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            proposal = conn.execute(
                """
                UPDATE proposed_doc_updates
                SET status = 'rejected', decided_at = now()
                WHERE id = %s AND status = 'pending'
                RETURNING doc_key, title, slack_channel_id, slack_thread_ts
                """,
                (proposal_id,),
            ).fetchone()
            conn.commit()
            return proposal

    def search_repo_chunks(
        self,
        query: str,
        limit: int = 8,
        query_embedding: str | None = None,
        repo_specs: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        repo_scope_sql, repo_scope_params = _repo_scope_sql(repo_specs)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT repo, path, commit_sha, chunk_index, content,
                       ts_rank(search_tsv, plainto_tsquery('simple', %s)) AS rank
                FROM repo_chunks
                WHERE search_tsv @@ plainto_tsquery('simple', %s)
                {repo_scope_sql}
                ORDER BY rank DESC, updated_at DESC
                LIMIT %s
                """,
                (query, query, *repo_scope_params, limit),
            ).fetchall()
            if not query_embedding:
                return rows
            try:
                vector_rows = conn.execute(
                    f"""
                    SELECT repo, path, commit_sha, chunk_index, content,
                           (1 - (embedding <=> %s::vector)) AS rank
                    FROM repo_chunks
                    WHERE embedding IS NOT NULL
                    {repo_scope_sql}
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s
                    """,
                    (query_embedding, *repo_scope_params, query_embedding, limit),
                ).fetchall()
            except Exception:
                return rows
        seen: set[tuple[str, str, str, int]] = set()
        merged: list[dict[str, Any]] = []
        for row in [*rows, *vector_rows]:
            key = (row["repo"], row["path"], row["commit_sha"], int(row["chunk_index"]))
            if key in seen:
                continue
            seen.add(key)
            merged.append(row)
            if len(merged) >= limit:
                break
        return merged

    def record_usage(
        self,
        *,
        model: str,
        persona_id: str | None,
        input_tokens: int,
        output_tokens: int,
        estimated_cost_usd: float,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_events (
                    model, persona_id, input_tokens, output_tokens, estimated_cost_usd, metadata
                )
                VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    model,
                    persona_id,
                    input_tokens,
                    output_tokens,
                    estimated_cost_usd,
                    json.dumps(metadata or {}),
                ),
            )
            conn.commit()

    def usage_today_usd(self, *, local_day: date, timezone_name: str) -> float:
        """Return estimated usage inside one explicit timezone-local calendar day.

        The UTC bounds are computed in Python so the query is independent of the
        PostgreSQL session timezone. Constructing each local midnight separately
        also preserves 23/25-hour days across daylight-saving transitions.
        """
        try:
            zone = ZoneInfo(timezone_name.strip() or "UTC")
        except ZoneInfoNotFoundError:
            zone = ZoneInfo("UTC")
        start_at = datetime.combine(local_day, time.min, tzinfo=zone).astimezone(UTC)
        end_at = datetime.combine(local_day + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost_usd), 0)::float AS total
                FROM usage_events
                WHERE created_at >= %s
                  AND created_at < %s
                """,
                (start_at, end_at),
            ).fetchone()
        return float(row["total"] if row else 0.0)

    def create_automation(
        self,
        *,
        title: str,
        description: str,
        task_prompt: str,
        kind: str,
        schedule_kind: str,
        interval_minutes: int | None,
        time_of_day: str | None,
        timezone: str,
        action_policy: str,
        post_policy: str,
        channel_id: str,
        thread_ts: str | None,
        created_by: str | None,
        source_message_ts: str,
        next_run_at: datetime,
        owner_persona_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "pending",
    ) -> str:
        automation_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO automations (
                    id, title, description, task_prompt, kind, status, schedule_kind,
                    interval_minutes, time_of_day, timezone, action_policy, post_policy,
                    owner_persona_id, channel_id, thread_ts, created_by, source_message_ts,
                    next_run_at, metadata
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s::jsonb
                )
                """,
                (
                    automation_id,
                    title,
                    description,
                    task_prompt,
                    kind,
                    status,
                    schedule_kind,
                    interval_minutes,
                    time_of_day,
                    timezone,
                    action_policy,
                    post_policy,
                    owner_persona_id,
                    channel_id,
                    thread_ts,
                    created_by,
                    source_message_ts,
                    next_run_at,
                    json.dumps(metadata or {}),
                ),
            )
            conn.commit()
        return automation_id

    def find_pending_automation(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        automation_id: str | None = None,
    ) -> dict[str, Any] | None:
        id_filter = "AND id::text LIKE %s" if automation_id else ""
        params: list[Any] = [channel_id, thread_ts, thread_ts]
        if automation_id:
            params.append(f"{automation_id}%")
        with self.connect() as conn:
            row = conn.execute(
                f"""
                SELECT *
                FROM automations
                WHERE channel_id = %s
                  AND status = 'pending'
                  AND (%s::text IS NULL OR COALESCE(thread_ts, source_message_ts) = %s::text)
                  {id_filter}
                ORDER BY created_at DESC
                LIMIT 1
                """,
                tuple(params),
            ).fetchone()
        return dict(row) if row else None

    def set_automation_status(
        self,
        *,
        automation_id: str,
        status: str,
        channel_id: str,
        thread_ts: str | None,
        actor_id: str,
        actor_is_admin: bool = False,
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                UPDATE automations
                SET status = %s,
                    updated_at = now()
                WHERE id = (
                    SELECT candidate.id
                    FROM automations AS candidate
                    WHERE candidate.id::text LIKE %s
                      AND candidate.channel_id = %s
                      AND (
                          %s::text IS NULL
                          OR COALESCE(candidate.thread_ts, candidate.source_message_ts) = %s::text
                      )
                      AND (candidate.created_by = %s OR %s::boolean)
                      AND candidate.status IN ('pending', 'active')
                    ORDER BY candidate.created_at DESC
                    LIMIT 1
                )
                RETURNING *
                """,
                (
                    status,
                    f"{automation_id}%",
                    channel_id,
                    thread_ts,
                    thread_ts,
                    actor_id,
                    actor_is_admin,
                ),
            ).fetchone()
            conn.commit()
        return dict(row) if row else None

    def due_automations(self, *, limit: int) -> list[AutomationRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM automations
                WHERE status = 'active'
                  AND next_run_at IS NOT NULL
                  AND next_run_at <= now()
                ORDER BY next_run_at ASC, created_at ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [_automation_record(row) for row in rows]

    def record_automation_run_start(self, automation: AutomationRecord) -> str:
        run_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO automation_runs (id, automation_id, status, due_at, metadata)
                VALUES (%s, %s, 'running', %s, %s::jsonb)
                """,
                (
                    run_id,
                    automation.id,
                    automation.next_run_at,
                    json.dumps({"title": automation.title, "kind": automation.kind}),
                ),
            )
            conn.commit()
        return run_id

    def complete_automation_run(
        self,
        *,
        run_id: str,
        automation_id: str,
        status: str,
        next_run_at: datetime | None,
        result_hash: str | None = None,
        observed_hash: str | None = None,
        posted_message_ts: str | None = None,
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE automation_runs
                SET status = %s,
                    finished_at = now(),
                    result_hash = %s,
                    observed_hash = %s,
                    posted_message_ts = %s,
                    error = %s,
                    metadata = metadata || %s::jsonb
                WHERE id = %s
                """,
                (
                    status,
                    result_hash,
                    observed_hash,
                    posted_message_ts,
                    error,
                    json.dumps(metadata or {}),
                    run_id,
                ),
            )
            conn.execute(
                """
                UPDATE automations
                SET next_run_at = %s,
                    last_run_at = now(),
                    last_result_hash = COALESCE(%s, last_result_hash),
                    last_observed_hash = COALESCE(%s, last_observed_hash),
                    updated_at = now()
                WHERE id = %s
                """,
                (next_run_at, result_hash, observed_hash, automation_id),
            )
            conn.commit()

    def upsert_repo_chunks(self, repo: str, commit_sha: str, chunks: list[dict[str, Any]], *, replace_repo: bool = False) -> int:
        with self.connect() as conn:
            if replace_repo:
                conn.execute("DELETE FROM repo_chunks WHERE repo = %s", (repo,))
            for chunk in chunks:
                conn.execute(
                    """
                    INSERT INTO repo_chunks (repo, path, commit_sha, chunk_index, content, metadata, embedding, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, now())
                    ON CONFLICT (repo, path, commit_sha, chunk_index) DO UPDATE SET
                        content = EXCLUDED.content,
                        metadata = EXCLUDED.metadata,
                        embedding = EXCLUDED.embedding,
                        updated_at = now()
                    """,
                    (
                        repo,
                        chunk["path"],
                        commit_sha,
                        chunk["chunk_index"],
                        chunk["content"],
                        json.dumps(chunk.get("metadata") or {}),
                        chunk.get("embedding"),
                    ),
                )
            conn.commit()
            return len(chunks)

    def latest_successful_repo_commit(self, repo: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT commit_sha
                FROM repo_ingestion_runs
                WHERE repo = %s AND status = 'ok'
                ORDER BY finished_at DESC NULLS LAST, id DESC
                LIMIT 1
                """,
                (repo,),
            ).fetchone()
        return str(row["commit_sha"]) if row and row["commit_sha"] else None

    def delete_repo_path_chunks(self, repo: str, path: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM repo_chunks WHERE repo = %s AND path = %s", (repo, path))
            conn.commit()

    def record_ingestion_run(
        self,
        *,
        repo: str,
        commit_sha: str,
        status: str,
        files_seen: int,
        chunks_written: int,
        error: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO repo_ingestion_runs (
                    repo, commit_sha, status, files_seen, chunks_written, error, finished_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, now())
                """,
                (repo, commit_sha, status, files_seen, chunks_written, error),
            )
            conn.commit()


AUTOMATION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS automations (
    id uuid PRIMARY KEY,
    title text NOT NULL,
    description text NOT NULL DEFAULT '',
    task_prompt text NOT NULL,
    kind text NOT NULL DEFAULT 'scheduled_task',
    status text NOT NULL DEFAULT 'pending',
    schedule_kind text NOT NULL,
    interval_minutes integer,
    time_of_day text,
    timezone text NOT NULL DEFAULT 'UTC',
    action_policy text NOT NULL DEFAULT 'notify_only',
    post_policy text NOT NULL DEFAULT 'always',
    owner_persona_id text,
    channel_id text NOT NULL,
    thread_ts text,
    created_by text,
    source_message_ts text,
    next_run_at timestamptz,
    last_run_at timestamptz,
    last_result_hash text,
    last_observed_hash text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS automations_due_idx
    ON automations (status, next_run_at)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS automations_channel_thread_idx
    ON automations (channel_id, (COALESCE(thread_ts, source_message_ts)), status);

CREATE TABLE IF NOT EXISTS automation_runs (
    id uuid PRIMARY KEY,
    automation_id uuid NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
    status text NOT NULL,
    due_at timestamptz,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    result_hash text,
    observed_hash text,
    posted_message_ts text,
    error text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS automation_runs_automation_idx
    ON automation_runs (automation_id, started_at DESC);
"""


SECURITY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS slack_interactions (
    interaction_id text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    payload jsonb NOT NULL
);
"""


OPEN_LOOPS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS open_loops (
    id uuid PRIMARY KEY,
    channel_id text NOT NULL,
    thread_ts text,
    summary text NOT NULL,
    kind text NOT NULL DEFAULT 'commitment',
    owner text,
    status text NOT NULL DEFAULT 'open',
    due_label text,
    source_message_ts text,
    closed_reason text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS open_loops_channel_status_idx
    ON open_loops (channel_id, status, created_at DESC);
"""


PERSONA_SIGNALS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS persona_signals (
    id uuid PRIMARY KEY,
    channel_id text NOT NULL,
    persona_id text NOT NULL,
    score smallint NOT NULL DEFAULT 0,
    source text NOT NULL DEFAULT 'assessment',
    message_ts text,
    note text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS persona_signals_channel_idx
    ON persona_signals (channel_id, created_at DESC);
"""


def _automation_record(row: dict[str, Any]) -> AutomationRecord:
    metadata = row.get("metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except json.JSONDecodeError:
            metadata = {}
    return AutomationRecord(
        id=str(row["id"]),
        title=str(row.get("title") or ""),
        description=str(row.get("description") or ""),
        task_prompt=str(row.get("task_prompt") or ""),
        kind=str(row.get("kind") or "scheduled_task"),
        status=str(row.get("status") or ""),
        schedule_kind=str(row.get("schedule_kind") or ""),
        interval_minutes=row.get("interval_minutes"),
        time_of_day=row.get("time_of_day"),
        timezone=str(row.get("timezone") or "UTC"),
        action_policy=str(row.get("action_policy") or "notify_only"),
        post_policy=str(row.get("post_policy") or "always"),
        owner_persona_id=row.get("owner_persona_id"),
        channel_id=str(row.get("channel_id") or ""),
        thread_ts=row.get("thread_ts"),
        created_by=row.get("created_by"),
        source_message_ts=row.get("source_message_ts"),
        next_run_at=row.get("next_run_at"),
        last_run_at=row.get("last_run_at"),
        last_result_hash=row.get("last_result_hash"),
        last_observed_hash=row.get("last_observed_hash"),
        metadata=metadata if isinstance(metadata, dict) else {},
    )
