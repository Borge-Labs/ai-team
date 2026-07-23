from __future__ import annotations

from ai_team.context import build_context, format_previous_threads
from ai_team.settings import Settings


class ContextDb:
    def __init__(self):
        self.search_calls = []
        self.repo_chunks = []
        self.repo_limits = []
        self.repo_queries = []
        self.repo_specs = []
        self.memory_limits = []
        self.memory_channels = []
        self.recent_channel_limits = []
        self.previous_thread_calls = []
        self.team_docs_calls = 0

    def thread_messages(self, channel_id, thread_ts, limit=30):
        return [
            {
                "channel_id": channel_id,
                "message_ts": "100.00",
                "slack_user_id": "U1",
                "text": "Current thread message.",
            }
        ]

    def recent_channel_messages(self, channel_id, *, days=2, limit=24, exclude_thread_ts=None):
        self.recent_channel_limits.append(limit)
        return [
            {
                "channel_id": channel_id,
                "message_ts": "90.00",
                "persona_id": "product",
                "text": "Recent channel strategy note.",
            }
        ]

    def previous_thread_messages(
        self,
        channel_id,
        *,
        days=14,
        thread_limit=3,
        messages_per_thread=18,
        exclude_thread_ts=None,
    ):
        self.previous_thread_calls.append(
            {
                "channel_id": channel_id,
                "days": days,
                "thread_limit": thread_limit,
                "messages_per_thread": messages_per_thread,
                "exclude_thread_ts": exclude_thread_ts,
            }
        )
        return [
            {
                "channel_id": channel_id,
                "root_thread_ts": "80.00",
                "message_ts": "80.00",
                "slack_user_id": "U1",
                "text": "First previous thread root question.",
                "last_message_at": "2026-06-04T10:00:00Z",
            },
            {
                "channel_id": channel_id,
                "root_thread_ts": "80.00",
                "message_ts": "81.00",
                "persona_id": "architect",
                "text": "First previous thread answer.",
                "last_message_at": "2026-06-04T10:00:00Z",
            },
            {
                "channel_id": channel_id,
                "root_thread_ts": "70.00",
                "message_ts": "70.00",
                "slack_user_id": "U1",
                "text": "Second previous thread root question.",
                "last_message_at": "2026-06-04T09:00:00Z",
            },
        ]

    def search_channel_messages(self, channel_id, *, terms, limit=12, exclude_thread_ts=None, older_than_days=None):
        self.search_calls.append(
            {
                "channel_id": channel_id,
                "terms": terms,
                "limit": limit,
                "exclude_thread_ts": exclude_thread_ts,
                "older_than_days": older_than_days,
            }
        )
        return [
            {
                "channel_id": channel_id,
                "message_ts": "10.00",
                "persona_id": "chair",
                "text": "Older pricing discussion.",
            }
        ]

    def search_repo_chunks(self, query, limit=8, query_embedding=None, repo_specs=None):
        self.repo_limits.append(limit)
        self.repo_queries.append(query)
        self.repo_specs.append(repo_specs)
        return self.repo_chunks

    def recent_memories(self, limit=12, channel_id=None):
        self.memory_limits.append(limit)
        self.memory_channels.append(channel_id)
        return []

    def team_docs(self):
        self.team_docs_calls += 1
        return []


def _settings() -> Settings:
    return Settings(
        DATABASE_URL="",
        GITHUB_REPOS="TransitLabs/open-transit",
        AI_TEAM_THREAD_CONTEXT_LIMIT=80,
        AI_TEAM_RECENT_CHANNEL_CONTEXT_DAYS=2,
        AI_TEAM_RECENT_CHANNEL_CONTEXT_LIMIT=24,
        AI_TEAM_CHANNEL_RECALL_SEARCH_LIMIT=12,
    )


def test_build_context_includes_short_recent_channel_memory():
    db = ContextDb()

    context = build_context(
        settings=_settings(),
        db=db,  # type: ignore[arg-type]
        channel_id="C1",
        thread_ts="100.00",
        query="What should we do next?",
    )

    assert "# Recent Channel Conversation" in context.prompt_text
    assert "Recent channel strategy note." in context.prompt_text
    assert db.search_calls == []
    assert db.previous_thread_calls == []


def test_build_context_uses_configured_thread_context_limit():
    class LongThreadDb(ContextDb):
        def __init__(self):
            super().__init__()
            self.thread_limits = []

        def thread_messages(self, channel_id, thread_ts, limit=30):
            self.thread_limits.append(limit)
            return [
                {
                    "channel_id": channel_id,
                    "message_ts": f"{100 + index}.00",
                    "slack_user_id": "U1",
                    "text": f"Thread message {index}.",
                }
                for index in range(limit)
            ]

    db = LongThreadDb()

    context = build_context(
        settings=Settings(
            DATABASE_URL="",
            AI_TEAM_THREAD_CONTEXT_LIMIT=35,
            AI_TEAM_RECENT_CHANNEL_CONTEXT_DAYS=2,
            AI_TEAM_RECENT_CHANNEL_CONTEXT_LIMIT=24,
            AI_TEAM_CHANNEL_RECALL_SEARCH_LIMIT=12,
        ),
        db=db,  # type: ignore[arg-type]
        channel_id="C1",
        thread_ts="100.00",
        query="What should we do next?",
    )

    assert db.thread_limits == [35]
    assert "Thread message 0." in context.prompt_text
    assert "Thread message 34." in context.prompt_text


def test_build_context_accepts_per_call_context_budgets():
    db = ContextDb()

    context = build_context(
        settings=_settings(),
        db=db,  # type: ignore[arg-type]
        channel_id="C1",
        thread_ts="100.00",
        query="roadmap",
        thread_context_limit=0,
        recent_channel_context_limit=0,
        repo_context_limit=3,
        memory_context_limit=2,
    )

    assert "# Current Slack Thread" not in context.prompt_text
    assert "# Recent Channel Conversation" not in context.prompt_text
    assert db.recent_channel_limits == []
    assert db.repo_limits == [3]
    assert db.memory_limits == [2]


def test_build_context_does_not_search_older_channel_history_automatically():
    db = ContextDb()

    context = build_context(
        settings=_settings(),
        db=db,  # type: ignore[arg-type]
        channel_id="C1",
        thread_ts="100.00",
        query="But you said last week something about pricing?",
    )

    assert "# Older Channel Recall Search" not in context.prompt_text
    assert "Older pricing discussion." not in context.prompt_text
    assert db.search_calls == []


def test_build_context_does_not_fetch_previous_threads_automatically():
    db = ContextDb()

    context = build_context(
        settings=_settings(),
        db=db,  # type: ignore[arg-type]
        channel_id="C1",
        thread_ts="100.00",
        query="previous thread about pricing?",
    )

    assert "# Older Channel Recall Search" not in context.prompt_text
    assert "# Previous Channel Threads" not in context.prompt_text
    assert db.search_calls == []
    assert db.previous_thread_calls == []


def test_format_previous_threads_groups_same_thread_messages():
    db = ContextDb()

    text, citations = format_previous_threads(
        db.previous_thread_messages("C1", thread_limit=2, exclude_thread_ts="100.00")
    )

    assert "## Previous thread 80.00" in text
    assert "First previous thread root question." in text
    assert "Second previous thread root question." in text
    assert db.previous_thread_calls[0]["thread_limit"] == 2
    assert db.previous_thread_calls[0]["exclude_thread_ts"] == "100.00"
    assert "slack:C1:80.00" in citations


def test_build_context_tells_models_not_to_show_internal_repo_ids():
    db = ContextDb()
    db.repo_chunks = [
        {
            "repo": "TransitLabs/open-transit",
            "path": "docs/roadmap.md",
            "commit_sha": "abcdef1234567890",
            "chunk_index": 0,
            "content": "Route status roadmap.",
        }
    ]

    context = build_context(
        settings=_settings(),
        db=db,  # type: ignore[arg-type]
        channel_id="C1",
        thread_ts="100.00",
        query="roadmap",
    )

    assert "Source: TransitLabs/open-transit:docs/roadmap.md" in context.prompt_text
    assert "[TransitLabs/open-transit:docs/roadmap.md@abcdef123456#0]" not in context.prompt_text
    assert "do not paste raw internal source IDs" in context.prompt_text
    assert "TransitLabs/open-transit:docs/roadmap.md@abcdef123456#0" in context.citations


def test_build_context_uses_thread_tail_for_short_repo_followups():
    class RepoThreadDb(ContextDb):
        def thread_messages(self, channel_id, thread_ts, limit=30):
            return [
                {
                    "channel_id": channel_id,
                    "message_ts": "100.00",
                    "slack_user_id": "U1",
                    "text": "Please review https://github.com/TransitLabs/open-transit and the launch README.",
                },
                {
                    "channel_id": channel_id,
                    "message_ts": "101.00",
                    "persona_id": "product",
                    "text": "I looked at the repository positioning.",
                },
            ]

    db = RepoThreadDb()

    build_context(
        settings=_settings(),
        db=db,  # type: ignore[arg-type]
        channel_id="C1",
        thread_ts="100.00",
        query="check again?",
    )

    assert db.repo_queries
    assert "check again?" in db.repo_queries[0]
    assert "github.com/TransitLabs/open-transit" in db.repo_queries[0]


def test_build_context_scopes_repo_and_memory_by_channel():
    db = ContextDb()

    build_context(
        settings=Settings(
            DATABASE_URL="",
            SLACK_BOARDROOM_CHANNEL_ID="C_POL",
            GITHUB_REPOS="example-org/*,SharedLabs/*",
            GITHUB_REPO_CHANNEL_SCOPES="C_POL=example-org/*;C_ALL=example-org/*|SharedLabs/*",
            AI_TEAM_THREAD_CONTEXT_LIMIT=0,
            AI_TEAM_RECENT_CHANNEL_CONTEXT_LIMIT=0,
        ),
        db=db,  # type: ignore[arg-type]
        channel_id="C_POL",
        thread_ts="100.00",
        query="roadmap",
    )

    assert db.repo_specs == [["example-org/*"]]
    assert db.memory_channels == ["C_POL"]


def test_build_context_empty_repo_scope_never_queries_global_index():
    db = ContextDb()
    db.repo_chunks = [
        {
            "repo": "private-org/secret",
            "path": "README.md",
            "commit_sha": "abc123",
            "chunk_index": 0,
            "content": "private indexed content",
        }
    ]

    context = build_context(
        settings=Settings(DATABASE_URL="", GITHUB_REPOS=""),
        db=db,  # type: ignore[arg-type]
        channel_id="C_NO_REPOS",
        thread_ts=None,
        query="private indexed content",
    )

    assert db.repo_specs == []
    assert "private indexed content" not in context.prompt_text


def test_explicit_empty_channel_repo_scope_overrides_global_repositories():
    db = ContextDb()

    build_context(
        settings=Settings(
            DATABASE_URL="",
            GITHUB_REPOS="private-org/*",
            GITHUB_REPO_CHANNEL_SCOPES="C_DENY=;C_ALLOWED=public-org/repo",
        ),
        db=db,  # type: ignore[arg-type]
        channel_id="C_DENY",
        thread_ts=None,
        query="roadmap",
    )

    assert db.repo_specs == []


def test_build_context_uses_configured_channel_profile():
    db = ContextDb()

    context = build_context(
        settings=Settings(
            DATABASE_URL="",
            CONFIG_PATH="config/default",
            AI_TEAM_THREAD_CONTEXT_LIMIT=0,
            AI_TEAM_RECENT_CHANNEL_CONTEXT_LIMIT=0,
            AI_TEAM_MEMORY_CONTEXT_LIMIT=0,
        ),
        db=db,  # type: ignore[arg-type]
        channel_id="C0987654321",
        thread_ts=None,
        query="implementation plan",
    )

    assert "# Slack Channel Profile" in context.prompt_text
    assert "Slack channel: #customer-ops" in context.prompt_text
    assert "Workstream: customer operations" in context.prompt_text
    assert "Natural lead teammates in this channel: product, craft, legal, business, skeptic" in context.prompt_text
    assert "Do not bring in other channels" in context.prompt_text
    assert db.repo_specs == []


def test_build_context_excludes_project_docs_outside_project_channel():
    db = ContextDb()

    context = build_context(
        settings=Settings(
            DATABASE_URL="",
            SLACK_BOARDROOM_CHANNEL_ID="C_POL",
            SLACK_PROJECT_CONTEXT_CHANNEL_ID="C_POL",
            AI_TEAM_THREAD_CONTEXT_LIMIT=0,
            AI_TEAM_RECENT_CHANNEL_CONTEXT_LIMIT=0,
            AI_TEAM_MEMORY_CONTEXT_LIMIT=0,
        ),
        db=db,  # type: ignore[arg-type]
        channel_id="C_ALL",
        thread_ts="100.00",
        query="strategy",
    )

    assert db.team_docs_calls == 0
    assert "does not use configured live team_docs" in context.prompt_text
