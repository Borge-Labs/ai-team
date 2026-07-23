from __future__ import annotations

from ai_team.db import Database
from ai_team.orchestrator import (
    SlackMessageEvent,
    TeamOrchestrator,
    _format_persona_usefulness_context,
)
from ai_team.personas import load_personas, resolve_config_path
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


def test_add_persona_signal_inserts_score(monkeypatch):
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    Database("postgresql://example").add_persona_signal(
        channel_id="C1", persona_id="product", score=1, message_ts="9"
    )

    call = conn.calls[0]
    assert "INSERT INTO persona_signals" in call["query"]
    assert call["params"][1:5] == ("C1", "product", 1, "assessment")


def test_persona_usefulness_aggregates_recent(monkeypatch):
    conn = RecordingConnection(results=[RecordingResult(rows=[{"persona_id": "product", "avg_score": 0.8, "n": 5}])])
    monkeypatch.setattr("ai_team.db.psycopg.connect", lambda *args, **kwargs: conn)

    rows = Database("postgresql://example").persona_usefulness("C1", sample=100)

    assert rows == [{"persona_id": "product", "avg_score": 0.8, "n": 5}]
    call = conn.calls[0]
    assert "AVG(score)" in call["query"]
    assert call["params"] == ("C1", 100)


def test_usefulness_context_splits_strong_and_weak_above_min_n():
    rows = [
        {"persona_id": "product", "avg_score": 0.7, "n": 6},
        {"persona_id": "craft", "avg_score": -0.6, "n": 5},
        {"persona_id": "legal", "avg_score": 0.9, "n": 2},  # too few rounds -> ignored
    ]
    text = _format_persona_usefulness_context(rows, min_n=4)
    assert "Often added clear value here: product" in text
    assert "Often redundant or off-target here: craft" in text
    assert "legal" not in text


def test_usefulness_context_empty_when_no_strong_signal():
    rows = [{"persona_id": "product", "avg_score": 0.1, "n": 10}]
    assert _format_persona_usefulness_context(rows) == ""


class _StubDb:
    def __init__(self):
        self.signals: list[dict] = []

    def thread_messages(self, channel_id, thread_ts, limit=20):
        return [
            {"slack_user_id": "U1", "text": "how should we price this?"},
            {"persona_id": "business", "text": "tiered pricing, here's the math"},
            {"persona_id": "craft", "text": "looks good, nothing to add"},
        ]

    def add_persona_signal(self, **kwargs):
        self.signals.append(kwargs)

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
        channel_id="C1", message_ts="9", thread_ts="1", text="how should we price this?",
        user_id="U1", bot_id=None, files=[], raw_event={},
    )


def _orchestrator(db, vertex, **settings_kwargs):
    return TeamOrchestrator(
        settings=Settings(DATABASE_URL="", CONFIG_PATH="config/default", **settings_kwargs),
        db=db,
        slack=object(),
        vertex=vertex,
        artifacts=object(),
    )


async def test_assess_round_contributions_scores_and_stores():
    personas = load_personas(resolve_config_path("config/default"))
    db = _StubDb()
    vertex = _StubVertex(
        '{"contributions": ['
        '{"persona_id": "business", "value": "high"},'
        '{"persona_id": "craft", "value": "low"},'
        '{"persona_id": "ghost", "value": "high"}'  # unknown id -> ignored
        "]}"
    )
    orch = _orchestrator(
        db,
        vertex,
        AI_TEAM_CASTING_FEEDBACK_ENABLED=True,
        AI_TEAM_UTILITY_MODEL="openai/gpt-5.4-mini",
    )

    await orch.assess_round_contributions(
        event=_event(), thread_ts="1", participants=[personas["business"], personas["craft"]]
    )

    stored = {s["persona_id"]: s["score"] for s in db.signals}
    assert stored == {"business": 1, "craft": -1}  # high -> +1, low -> -1, unknown dropped
    assert vertex.calls[0]["model"] == "openai/gpt-5.4-mini"


async def test_assess_skips_single_specialist_round():
    personas = load_personas(resolve_config_path("config/default"))
    db = _StubDb()
    orch = _orchestrator(db, _StubVertex("{}"))

    await orch.assess_round_contributions(event=_event(), thread_ts="1", participants=[personas["business"]])

    assert db.signals == []


async def test_assess_respects_disable_flag():
    personas = load_personas(resolve_config_path("config/default"))
    db = _StubDb()
    orch = _orchestrator(db, _StubVertex("{}"), AI_TEAM_CASTING_FEEDBACK_ENABLED=False)

    await orch.assess_round_contributions(
        event=_event(), thread_ts="1", participants=[personas["business"], personas["craft"]]
    )

    assert db.signals == []
