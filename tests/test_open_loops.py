from __future__ import annotations

from ai_team.db import Database
from ai_team.orchestrator import (
    SlackMessageEvent,
    TeamOrchestrator,
    _format_open_loops_context,
    _format_open_loops_for_slack,
    _format_open_loops_kickoff_note,
    _looks_like_open_loops_request,
)
from ai_team.settings import Settings
from ai_team.vertex import ModelResponse


class RecordingResult:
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


def test_add_open_loop_inserts_with_generated_uuid(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    loop_id = Database("postgresql://example").add_open_loop(
        channel_id="C1", thread_ts="1.0", summary="Ship pricing page", kind="next_step", owner="Nora"
    )

    call = conn.calls[0]
    assert "INSERT INTO open_loops" in call["query"]
    assert call["params"][0] == loop_id  # generated id round-trips
    assert call["params"][3] == "Ship pricing page"
    assert call["params"][4] == "next_step"
    assert call["params"][5] == "Nora"


def test_open_loops_query_filters_channel_and_status(monkeypatch):
    conn = RecordingConnection(results=[RecordingResult(rows=[])])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").open_loops("C1", status="open", thread_ts=None)

    call = conn.calls[0]
    assert "FROM open_loops" in call["query"]
    assert "%s::text IS NULL OR status = %s::text" in call["query"]
    assert call["params"][0] == "C1"


def test_close_open_loop_rejects_non_uuid_without_touching_db(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    assert Database("postgresql://example").close_open_loop("not-a-uuid") is False
    assert conn.calls == []  # never hit the database with a bad id


def test_open_loops_request_detection():
    assert _looks_like_open_loops_request("what's still open?")
    assert _looks_like_open_loops_request("any open loops?")
    assert _looks_like_open_loops_request("show me the loose ends")
    assert _looks_like_open_loops_request("hva er åpent nå?")
    assert not _looks_like_open_loops_request("can you open the door")
    assert not _looks_like_open_loops_request("great work team")


def test_open_loops_formatters():
    loops = [
        {"kind": "next_step", "summary": "Ship pricing page", "owner": "Nora", "due_label": "Fri"},
        {"kind": "question", "summary": "Do we need GDPR DPA?", "owner": "unassigned", "due_label": ""},
    ]
    slack = _format_open_loops_for_slack(loops)
    assert "Ship pricing page · Nora · due Fri" in slack
    assert "[open question] Do we need GDPR DPA?" in slack
    assert "· unassigned" not in slack  # unassigned owner is hidden

    assert _format_open_loops_for_slack([]).startswith("*Open loops* - nothing tracked")
    assert _format_open_loops_context([], limit=5) == ""
    assert "Ship pricing page" in _format_open_loops_context(loops, limit=5)
    assert _format_open_loops_kickoff_note([]) == ""
    assert "Still open from before" in _format_open_loops_kickoff_note(loops)


class _StubDb:
    def __init__(self, existing):
        self.existing = existing
        self.added: list[dict] = []
        self.closed: list[str] = []

    def thread_messages(self, channel_id, thread_ts, limit=14):
        return [{"slack_user_id": "U1", "text": "we should ship the pricing page this week"}]

    def open_loops(self, channel_id, *, limit=40, status="open", thread_ts=None):
        return self.existing

    def add_open_loop(self, **kwargs):
        self.added.append(kwargs)
        return "new-id"

    def close_open_loop(self, loop_id, *, reason=""):
        self.closed.append(loop_id)
        return True

    def record_usage(self, **kwargs):
        return None


class _StubVertex:
    def __init__(self, text):
        self.text = text
        self.calls = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        return ModelResponse(text=self.text, model=kwargs["model"])


def _event() -> SlackMessageEvent:
    return SlackMessageEvent(
        channel_id="C1", message_ts="9", thread_ts="1", text="ship it", user_id="U1", bot_id=None, files=[], raw_event={}
    )


async def test_update_open_loops_adds_new_closes_resolved_and_dedups():
    existing_id = "11111111-1111-1111-1111-111111111111"
    existing = [{"id": existing_id, "kind": "commitment", "summary": "Existing dup", "owner": None}]
    db = _StubDb(existing)
    vertex = _StubVertex(
        '{"new_loops": ['
        '{"summary": "Ship pricing page", "kind": "next_step", "owner": "Nora"},'
        '{"summary": "Existing dup", "kind": "commitment", "owner": null}'
        '], "closed_loop_ids": ["' + existing_id + '"], "reason": "thread review"}'
    )
    orch = TeamOrchestrator(
        settings=Settings(
            DATABASE_URL="",
            CONFIG_PATH="config/default",
            AI_TEAM_UTILITY_MODEL="openai/gpt-5.4-mini",
        ),
        db=db,
        slack=object(),
        vertex=vertex,
        artifacts=object(),
    )

    await orch.update_open_loops(event=_event(), thread_ts="1")

    # the genuinely new loop is added; the duplicate of an existing open loop is skipped
    assert [a["summary"] for a in db.added] == ["Ship pricing page"]
    assert db.added[0]["kind"] == "next_step"
    assert db.added[0]["owner"] == "Nora"
    # the resolved existing loop is closed
    assert db.closed == [existing_id]
    assert vertex.calls[0]["model"] == "openai/gpt-5.4-mini"


async def test_update_open_loops_respects_disable_flag():
    db = _StubDb([])
    orch = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", CONFIG_PATH="config/default", AI_TEAM_OPEN_LOOPS_ENABLED=False),
        db=db,
        slack=object(),
        vertex=_StubVertex("{}"),
        artifacts=object(),
    )

    await orch.update_open_loops(event=_event(), thread_ts="1")

    assert db.added == []
    assert db.closed == []
