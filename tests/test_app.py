from __future__ import annotations

from fastapi.testclient import TestClient

from ai_team.main import (
    app,
    _deleted_message_ref,
    _is_dispatchable_slack_message_subtype,
    _message_event,
    _should_ignore_slack_event,
    _slack_interaction_id,
    _sync_slack_channel_profile,
    seed_bootstrap_context,
)
from ai_team.personas import ChannelProfile
from ai_team.settings import Settings


def test_message_event_parses_slack_payload():
    event = _message_event(
        {
            "channel": "C1",
            "ts": "123.45",
            "thread_ts": "100.00",
            "text": "hello",
            "user": "U1",
            "files": [{"id": "F1"}],
        }
    )

    assert event.channel_id == "C1"
    assert event.message_ts == "123.45"
    assert event.thread_ts == "100.00"
    assert event.files == [{"id": "F1"}]


def test_file_share_message_subtype_uses_the_normal_message_path():
    assert _is_dispatchable_slack_message_subtype("")
    assert _is_dispatchable_slack_message_subtype("file_share")
    assert not _is_dispatchable_slack_message_subtype("bot_message")


def test_public_docs_are_disabled_by_default():
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None


def test_security_headers_are_set_on_app_responses():
    response = TestClient(app).get("/healthz")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["permissions-policy"] == "geolocation=(), microphone=(), camera=()"
    assert response.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"


def test_slack_interaction_id_is_body_hash():
    assert _slack_interaction_id(b"payload=one") == _slack_interaction_id(b"payload=one")
    assert _slack_interaction_id(b"payload=one") != _slack_interaction_id(b"payload=two")


def test_deleted_message_ref_prefers_deleted_ts_and_falls_back_to_previous_message():
    assert _deleted_message_ref(
        {
            "channel": "C1",
            "deleted_ts": "123.45",
            "previous_message": {"ts": "111.11"},
        }
    ) == ("C1", "123.45")
    assert _deleted_message_ref({"previous_message": {"channel": "C2", "ts": "222.22"}}) == ("C2", "222.22")


def test_disallowed_slack_message_events_are_ignored_before_dedupe_storage():
    settings = Settings(DATABASE_URL="", SLACK_BOARDROOM_CHANNEL_ID="C_ALLOWED")

    assert not _should_ignore_slack_event(settings, {"type": "message", "channel": "C_ALLOWED", "ts": "1.0"})
    assert _should_ignore_slack_event(settings, {"type": "message", "channel": "D_PRIVATE", "ts": "1.0"})
    assert _should_ignore_slack_event(
        settings,
        {"type": "message", "subtype": "message_deleted", "previous_message": {"channel": "D_PRIVATE", "ts": "1.0"}},
    )
    assert not _should_ignore_slack_event(
        settings,
        {"type": "message", "subtype": "file_share", "channel": "C_ALLOWED", "files": [{"id": "F1"}]},
    )
    assert _should_ignore_slack_event(
        settings,
        {"type": "message", "subtype": "file_share", "channel": "D_PRIVATE", "files": [{"id": "F1"}]},
    )
    assert _should_ignore_slack_event(settings, {"type": "file_shared", "file_id": "F1"})
    assert _should_ignore_slack_event(settings, {"type": "message", "ts": "1.0"})


def test_configured_channels_are_allowed_and_can_be_primary():
    settings = Settings(DATABASE_URL="", CONFIG_PATH="config/default", SLACK_ALLOWED_CHANNEL_IDS="")

    assert settings.primary_slack_channel_id == "C0123456789"
    assert not _should_ignore_slack_event(settings, {"type": "message", "channel": "C0987654321", "ts": "1.0"})


def test_empty_channel_allowlist_fails_closed(tmp_path):
    settings = Settings(
        DATABASE_URL="",
        CONFIG_PATH=str(tmp_path),
        SLACK_ALLOWED_CHANNEL_IDS="",
        SLACK_BOARDROOM_CHANNEL_ID="",
    )

    assert settings.slack_allowed_channel_list == []
    assert not settings.is_slack_channel_allowed("C_ANY")


def test_externally_managed_schema_skips_startup_ddl(monkeypatch):
    calls = []

    class FakeDatabase:
        def __init__(self, database_url):
            calls.append(("init", database_url))

        def ensure_automation_schema(self):
            calls.append(("ddl",))

        def seed_team_doc_once(self, **kwargs):
            calls.append(("seed", kwargs["doc_key"]))

        def upsert_team_doc(self, **kwargs):
            calls.append(("upsert", kwargs["doc_key"]))

    settings = Settings(
        DATABASE_URL="postgresql://external.example/ai_team",
        CONFIG_PATH="starter-config",
        AI_TEAM_RUN_MIGRATIONS=False,
    )
    monkeypatch.setattr("ai_team.main.get_settings", lambda: settings)
    monkeypatch.setattr("ai_team.main.Database", FakeDatabase)

    seed_bootstrap_context()

    assert not any(call[0] == "ddl" for call in calls)
    assert any(call[0] == "seed" for call in calls)


def test_startup_inline_schema_ddl_remains_enabled_by_default(monkeypatch):
    calls = []

    class FakeDatabase:
        def __init__(self, _database_url):
            pass

        def ensure_automation_schema(self):
            calls.append("ddl")

        def seed_team_doc_once(self, **_kwargs):
            pass

        def upsert_team_doc(self, **_kwargs):
            pass

    settings = Settings(DATABASE_URL="postgresql://example/ai_team", CONFIG_PATH="starter-config")
    monkeypatch.setattr("ai_team.main.get_settings", lambda: settings)
    monkeypatch.setattr("ai_team.main.Database", FakeDatabase)

    seed_bootstrap_context()

    assert calls == ["ddl"]


def test_slack_admin_users_are_explicitly_configured():
    settings = Settings(DATABASE_URL="", AI_TEAM_ADMIN_SLACK_USER_IDS="U_ADMIN,U_OTHER")

    assert settings.is_slack_admin_user("U_ADMIN")
    assert not settings.is_slack_admin_user("U_RANDOM")
    assert not settings.is_slack_admin_user(None)


async def test_sync_slack_channel_profile_renames_and_sets_metadata():
    class FakeSlack:
        def __init__(self):
            self.calls = []

        async def channel_info(self, channel_id):
            self.calls.append(("info", channel_id))
            return {"id": channel_id, "name": "old-name"}

        async def rename_channel(self, channel_id, name):
            self.calls.append(("rename", channel_id, name))
            return {"id": channel_id, "name": name}

        async def set_channel_topic(self, channel_id, topic):
            self.calls.append(("topic", channel_id, topic))
            return {"ok": True}

        async def set_channel_purpose(self, channel_id, purpose):
            self.calls.append(("purpose", channel_id, purpose))
            return {"ok": True}

    slack = FakeSlack()

    result = await _sync_slack_channel_profile(
        slack,  # type: ignore[arg-type]
        ChannelProfile(
            key="C1",
            id="C1",
            name="example-tech",
            topic="Tech work",
            purpose="Engineering room",
        ),
        dry_run=False,
    )

    assert result["status"] == "synced"
    assert result["current_name"] == "example-tech"
    assert ("rename", "C1", "example-tech") in slack.calls
    assert ("topic", "C1", "Tech work") in slack.calls
    assert ("purpose", "C1", "Engineering room") in slack.calls


async def test_sync_slack_channel_profile_skips_unmanaged_profiles():
    class FakeSlack:
        def __init__(self):
            self.calls = []

        async def channel_info(self, channel_id):
            self.calls.append(("info", channel_id))
            return {"id": channel_id, "name": "old"}

    slack = FakeSlack()

    result = await _sync_slack_channel_profile(
        slack,  # type: ignore[arg-type]
        ChannelProfile(key="future", name="future-workstream", manage_slack=False),
        dry_run=False,
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "manage_slack is false for this configured workstream"
    assert slack.calls == []
