from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from ai_team.db import Database


class RecordingResult:
    rowcount = 0

    def __init__(self, *, row=None, rows=None):
        self.row = row
        self.rows = rows if rows is not None else []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class RecordingConnection:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def commit(self):
        self.calls.append({"query": "COMMIT", "params": None})

    def execute(self, query, params=None):
        self.calls.append({"query": query, "params": params})
        if self.results:
            return self.results.pop(0)
        return RecordingResult()


def test_recent_channel_messages_casts_nullable_thread_filter(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").recent_channel_messages("C1", exclude_thread_ts=None)

    call = conn.calls[0]
    assert "%s::text IS NULL" in call["query"]
    assert "COALESCE(thread_ts, message_ts) <> %s::text" in call["query"]
    assert call["params"][2] is None


def test_latest_visual_artifacts_for_thread_selects_latest_capture_group(monkeypatch):
    conn = RecordingConnection(results=[RecordingResult(rows=[])])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    rows = Database("postgresql://example").latest_visual_artifacts_for_thread(channel_id="C1", thread_ts="123.45")

    assert rows == []
    call = conn.calls[0]
    assert "COALESCE(metadata->>'message_ts', id::text)" in call["query"]
    assert "COALESCE(metadata->>'final_url', metadata->>'url', '') AS capture_key" in call["query"]
    assert "WHERE capture_key = (SELECT capture_key FROM latest)" in call["query"]
    assert call["params"] == ("C1", "123.45", "browser_screenshot", 6)


def test_latest_visual_artifacts_for_thread_can_filter_by_url(monkeypatch):
    conn = RecordingConnection(results=[RecordingResult(rows=[])])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").latest_visual_artifacts_for_thread(
        channel_id="C1",
        thread_ts="123.45",
        url="https://example.com/page",
    )

    call = conn.calls[0]
    assert "metadata->>'url' = %s" in call["query"]
    assert "metadata->>'final_url' = %s" in call["query"]
    assert call["params"] == (
        "C1",
        "123.45",
        "browser_screenshot",
        "https://example.com/page",
        "https://example.com/page",
        6,
    )


def test_update_visual_artifact_metadata_merges_json(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").update_visual_artifact_metadata(
        artifact_ids=["9d6cb8bc-792c-4e70-8fa8-df0ee385d19c"],
        model="local/local-ai",
        metadata={"analysis_text": "visible hero"},
    )

    call = conn.calls[0]
    assert "SET metadata = metadata || %s::jsonb" in call["query"]
    assert "WHERE id = ANY(%s::uuid[])" in call["query"]
    assert call["params"][1] == "local/local-ai"
    assert call["params"][2] == ["9d6cb8bc-792c-4e70-8fa8-df0ee385d19c"]
    assert conn.calls[-1]["query"] == "COMMIT"


def test_previous_thread_messages_casts_nullable_thread_filter(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").previous_thread_messages("C1", exclude_thread_ts=None)

    call = conn.calls[0]
    assert "%s::text IS NULL" in call["query"]
    assert "COALESCE(thread_ts, message_ts) <> %s::text" in call["query"]
    assert "root_thread_ts" in call["query"]
    assert call["params"][2] is None


def test_search_channel_messages_casts_nullable_filters(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").search_channel_messages(
        "C1",
        terms=["pricing"],
        exclude_thread_ts=None,
        older_than_days=None,
    )

    call = conn.calls[0]
    assert "%s::text IS NULL" in call["query"]
    assert "COALESCE(thread_ts, message_ts) <> %s::text" in call["query"]
    assert "%s::int IS NULL" in call["query"]
    assert call["params"][3] is None
    assert call["params"][5] is None


def test_delete_slack_message_and_derived_context_deletes_message_memory_and_generated_replies(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").delete_slack_message_and_derived_context(channel_id="C1", message_ts="123.45")

    queries = "\n".join(call["query"] for call in conn.calls)
    assert "DELETE FROM agent_memories" in queries
    assert "DELETE FROM visual_artifacts" in queries
    assert "UPDATE automations" in queries
    assert "DELETE FROM slack_messages" in queries
    assert "raw_event->>'source_message_ts' = %s" in queries
    assert conn.calls[-2]["params"] == ("C1", "123.45", "123.45")


def test_recent_memories_can_filter_by_channel(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").recent_memories(limit=5, channel_id="C_POL")

    call = conn.calls[0]
    assert "metadata->>'slack_channel_id' = %s::text" in call["query"]
    assert "metadata->>'slack_channel_id' = '*'" in call["query"]
    assert "metadata->>'slack_channel_id' IS NULL" not in call["query"]
    assert call["params"] == ("C_POL", "C_POL", 5)


def test_search_repo_chunks_can_scope_to_channel_repo_specs(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").search_repo_chunks(
        "roadmap",
        limit=4,
        repo_specs=["example-org/*", "SharedLabs/landing"],
    )

    call = conn.calls[0]
    assert "split_part(lower(repo), '/', 1) = ANY(%s::text[])" in call["query"]
    assert "lower(repo) = ANY(%s::text[])" in call["query"]
    assert call["params"] == ("roadmap", "roadmap", ["sharedlabs/landing"], ["example-org"], 4)


def test_search_repo_chunks_empty_scope_matches_no_repositories(monkeypatch):
    conn = RecordingConnection(results=[RecordingResult(rows=[])])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").search_repo_chunks("roadmap", repo_specs=[])

    assert "AND FALSE" in conn.calls[0]["query"]


@pytest.mark.parametrize(
    ("local_day", "expected_start", "expected_end"),
    [
        (
            date(2026, 3, 29),
            datetime(2026, 3, 28, 23, 0, tzinfo=UTC),
            datetime(2026, 3, 29, 22, 0, tzinfo=UTC),
        ),
        (
            date(2026, 10, 25),
            datetime(2026, 10, 24, 22, 0, tzinfo=UTC),
            datetime(2026, 10, 25, 23, 0, tzinfo=UTC),
        ),
    ],
)
def test_usage_today_uses_timezone_local_day_utc_bounds_across_dst(
    monkeypatch,
    local_day,
    expected_start,
    expected_end,
):
    conn = RecordingConnection(results=[RecordingResult(row={"total": 1.25})])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    total = Database("postgresql://example").usage_today_usd(
        local_day=local_day,
        timezone_name="Europe/Oslo",
    )

    assert total == 1.25
    call = conn.calls[0]
    assert "created_at >= %s" in call["query"]
    assert "created_at < %s" in call["query"]
    assert "::date" not in call["query"]
    assert call["params"] == (expected_start, expected_end)


def test_ensure_automation_schema_creates_tables(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").ensure_automation_schema()

    queries = "\n".join(call["query"] for call in conn.calls)
    assert "CREATE TABLE IF NOT EXISTS automations" in queries
    assert "CREATE TABLE IF NOT EXISTS automation_runs" in queries
    assert conn.calls[-1]["query"] == "COMMIT"


def test_daily_kickoff_lock_uses_dedicated_advisory_lock(monkeypatch):
    conn = RecordingConnection(results=[RecordingResult(row={"locked": True})])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    with Database("postgresql://example").daily_kickoff_lock() as locked:
        assert locked

    assert conn.calls[0]["params"] == (Database.DAILY_KICKOFF_LOCK_ID,)
    assert "pg_try_advisory_lock" in conn.calls[0]["query"]
    assert "pg_advisory_unlock" in conn.calls[-2]["query"]


def test_daily_kickoff_exists_checks_scheduler_message_for_channel_and_date(monkeypatch):
    conn = RecordingConnection(results=[RecordingResult(row={"?column?": 1})])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    exists = Database("postgresql://example").daily_kickoff_exists(channel_id="C1", kickoff_date="2026-06-02")

    assert exists
    call = conn.calls[0]
    assert "raw_event->>'kind' = 'daily_kickoff'" in call["query"]
    assert "raw_event->>'date' = %s" in call["query"]
    assert call["params"] == ("C1", "2026-06-02")


def test_find_pending_automation_scopes_by_thread(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").find_pending_automation(channel_id="C1", thread_ts="123.45", automation_id="abc123")

    call = conn.calls[0]
    assert "COALESCE(thread_ts, source_message_ts) = %s::text" in call["query"]
    assert "id::text LIKE %s" in call["query"]
    assert call["params"] == ("C1", "123.45", "123.45", "abc123%")


def test_set_automation_status_scopes_channel_thread_and_actor(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").set_automation_status(
        automation_id="abc123",
        status="active",
        channel_id="C1",
        thread_ts="123.45",
        actor_id="U1",
        actor_is_admin=False,
    )

    call = conn.calls[0]
    assert "candidate.channel_id = %s" in call["query"]
    assert "COALESCE(candidate.thread_ts, candidate.source_message_ts) = %s::text" in call["query"]
    assert "candidate.created_by = %s OR %s::boolean" in call["query"]
    assert "LIMIT 1" in call["query"]
    assert call["params"] == ("active", "abc123%", "C1", "123.45", "123.45", "U1", False)


def test_due_automations_query_only_active_due_rows(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").due_automations(limit=3)

    call = conn.calls[0]
    assert "WHERE status = 'active'" in call["query"]
    assert "next_run_at <= now()" in call["query"]
    assert call["params"] == (3,)
