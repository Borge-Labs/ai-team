from __future__ import annotations

from datetime import UTC, datetime

import httpx

from ai_team.artifacts import StoredArtifact
from ai_team.browser_capture import CapturedScreenshot
from ai_team.db import VisualArtifactRecord
from ai_team.orchestrator import SlackMessageEvent, TeamOrchestrator, _browser_capture_cache_key
from ai_team.settings import Settings
from ai_team.vertex import ModelResponse


class FakeDb:
    def __init__(self, artifacts: list[VisualArtifactRecord]):
        self.artifacts = artifacts
        self.usage = []
        self.metadata_updates = []

    def latest_visual_artifacts_for_thread(self, **kwargs):
        self.lookup = kwargs
        return self.artifacts

    def record_usage(self, **kwargs):
        self.usage.append(kwargs)

    def update_visual_artifact_metadata(self, **kwargs):
        self.metadata_updates.append(kwargs)
        return len(kwargs.get("artifact_ids") or [])


class FakeArtifacts:
    def __init__(self):
        self.stored = []

    def store(self, **kwargs):
        artifact = StoredArtifact(
            id=f"artifact-{len(self.stored) + 1}",
            gcs_uri=f"file:///tmp/{kwargs['filename']}",
            filename=kwargs["filename"],
            mime_type=kwargs["mime_type"],
        )
        self.stored.append({"artifact": artifact, "kwargs": kwargs})
        return artifact

    def read_bytes(self, uri: str, *, max_bytes: int | None = None):
        return b"png-bytes"


class FakeVertex:
    def __init__(self):
        self.describe_calls = []

    async def describe_images(self, **kwargs):
        self.describe_calls.append(kwargs)
        return ModelResponse(
            text="Desktop and mobile screenshots show a clearer local-first hero and visible trust signals.",
            model=kwargs["model"],
            input_tokens=100,
            output_tokens=20,
        )


class FailingVisionVertex:
    async def describe_images(self, **kwargs):
        request = httpx.Request("POST", "http://local-ai/v1/chat/completions")
        raise httpx.ConnectError("All connection attempts failed", request=request)


class FallbackVisionVertex:
    def __init__(self):
        self.calls = []

    async def describe_images(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["model"] == "mimo/mimo-v2.5-pro":
            request = httpx.Request("POST", "https://api.xiaomimimo.com/v1/chat/completions")
            raise httpx.HTTPStatusError(
                "Client error '404 Not Found'",
                request=request,
                response=httpx.Response(404, request=request, text="not found"),
            )
        return ModelResponse(
            text="Fallback model sees a clear desktop screenshot.",
            model=kwargs["model"],
            input_tokens=80,
            output_tokens=12,
        )


class FakeSlack:
    def __init__(self):
        self.uploads = []

    async def upload_file(self, **kwargs):
        self.uploads.append(kwargs)
        return {"file": {"id": "F1"}}


async def test_thread_visual_review_context_rehydrates_same_thread_artifacts():
    artifact = VisualArtifactRecord(
        id="9d6cb8bc-792c-4e70-8fa8-df0ee385d19c",
        slack_file_id=None,
        slack_channel_id="C1",
        slack_thread_ts="111.222",
        gcs_uri="file:///data/artifacts/artifacts/9d6/web-desktop.png",
        mime_type="image/png",
        source="browser_screenshot",
        prompt="forsiden bedre nå?",
        model=None,
        metadata={
            "url": "https://example.com",
            "final_url": "https://example.com/",
            "title": "Example Site",
            "viewport": "desktop",
            "width": 1440,
            "height": 7647,
            "capture_mode": "full_page",
            "message_ts": "111.222",
        },
        created_at=datetime.now(UTC),
    )
    db = FakeDb([artifact])
    vertex = FakeVertex()
    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", AI_TEAM_VISION_MODEL="local/local-ai"),
        db=db,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=vertex,  # type: ignore[arg-type]
        artifacts=FakeArtifacts(),  # type: ignore[arg-type]
    )
    event = SlackMessageEvent(
        channel_id="C1",
        message_ts="333.444",
        thread_ts="111.222",
        text="forsiden bedre nå?",
        user_id="U1",
        bot_id=None,
        files=[],
        raw_event={},
    )

    context = await team._thread_visual_review_context(event, "111.222", persona_id="skeptic")

    assert context is not None
    assert "Browser Screenshot Review" in context.prompt_text
    assert "same Slack thread" in context.prompt_text
    assert "clearer local-first hero" in context.prompt_text
    assert context.citations == [artifact.gcs_uri]
    assert db.lookup["channel_id"] == "C1"
    assert db.lookup["thread_ts"] == "111.222"
    assert vertex.describe_calls[0]["images"][0][0] == "desktop 1440x7647"
    assert db.usage[0]["metadata"]["kind"] == "browser_screenshot_review_rehydrated"
    assert db.metadata_updates[0]["artifact_ids"] == [artifact.id]


async def test_browser_capture_review_context_reuses_same_url_artifacts():
    artifact = VisualArtifactRecord(
        id="9d6cb8bc-792c-4e70-8fa8-df0ee385d19d",
        slack_file_id=None,
        slack_channel_id="C1",
        slack_thread_ts="111.222",
        gcs_uri="file:///data/artifacts/artifacts/9d6/web-desktop.png",
        mime_type="image/png",
        source="browser_screenshot",
        prompt="kan dere se på https://example.com igjen?",
        model="mimo/mimo-v2.5",
        metadata={
            "url": "https://example.com",
            "final_url": "https://example.com/",
            "title": "Example Site",
            "viewport": "desktop",
            "width": 1440,
            "height": 7647,
            "capture_mode": "full_page",
            "message_ts": "111.222",
            "analysis_text": "Stored visual analysis says the hero is clear.",
        },
        created_at=datetime.now(UTC),
    )
    db = FakeDb([artifact])
    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", AI_TEAM_VISION_MODEL="mimo/mimo-v2.5"),
        db=db,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=FakeVertex(),  # type: ignore[arg-type]
        artifacts=FakeArtifacts(),  # type: ignore[arg-type]
    )

    async def fail_capture(url: str):  # pragma: no cover - proves the cache path was used
        raise AssertionError(f"should not recapture {url}")

    team._capture_url_screenshots = fail_capture  # type: ignore[method-assign]
    event = SlackMessageEvent(
        channel_id="C1",
        message_ts="333.444",
        thread_ts="111.222",
        text="kan dere se på https://example.com igjen?",
        user_id="U1",
        bot_id=None,
        files=[],
        raw_event={},
    )

    context = await team._browser_capture_review_context(
        event,
        "111.222",
        url="https://example.com/",
        persona_id="frontend",
    )

    assert context is not None
    assert "Stored visual analysis says the hero is clear." in context.prompt_text
    assert context.citations == [artifact.gcs_uri]
    assert db.lookup["url"] == "https://example.com/"
    assert db.usage == []
    assert db.metadata_updates == []


def test_browser_capture_cache_key_keeps_distinct_query_urls():
    assert _browser_capture_cache_key("https://Example.com") == "https://example.com/"
    assert _browser_capture_cache_key("https://example.com/") == "https://example.com/"
    assert _browser_capture_cache_key("https://example.com/path/") == "https://example.com/path"
    assert (
        _browser_capture_cache_key("https://example.com/?region=example")
        == "https://example.com/?region=example"
    )
    assert _browser_capture_cache_key("https://example.com/?region=example") != _browser_capture_cache_key(
        "https://example.com/"
    )


async def test_web_ui_review_context_keeps_captured_artifacts_when_vision_fails():
    db = FakeDb([])
    artifacts = FakeArtifacts()
    slack = FakeSlack()
    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", AI_TEAM_VISION_MODEL="local/local-ai", AI_TEAM_VISION_FALLBACK_MODEL=""),
        db=db,  # type: ignore[arg-type]
        slack=slack,  # type: ignore[arg-type]
        vertex=FailingVisionVertex(),  # type: ignore[arg-type]
        artifacts=artifacts,  # type: ignore[arg-type]
    )

    async def fake_capture(url: str):
        return [
            CapturedScreenshot(
                label="desktop",
                url=url,
                final_url="https://example.com/",
                title="Example",
                width=1440,
                height=2200,
                bytes_data=b"desktop-png",
                page_height=2200,
            )
        ]

    team._capture_url_screenshots = fake_capture  # type: ignore[method-assign]
    event = SlackMessageEvent(
        channel_id="C1",
        message_ts="333.444",
        thread_ts="333.444",
        text="look at https://example.com",
        user_id="U1",
        bot_id=None,
        files=[],
        raw_event={},
    )

    context = await team._web_ui_review_context(event, "333.444", url="https://example.com", persona_id="design")

    assert context is not None
    assert "Screenshots were captured and stored" in context.prompt_text
    assert "vision analysis failed with ConnectError" in context.prompt_text
    assert "desktop 1440x2200" in context.prompt_text
    assert context.citations == ["file:///tmp/web-desktop-333-444.png"]
    assert slack.uploads[0]["filename"] == "web-desktop-333-444.png"
    assert artifacts.stored[0]["artifact"].id == "artifact-1"
    assert db.usage[0]["metadata"]["status"] == "analysis_failed"
    assert db.metadata_updates == []


async def test_web_ui_review_context_uses_configured_vision_fallback():
    db = FakeDb([])
    artifacts = FakeArtifacts()
    slack = FakeSlack()
    vertex = FallbackVisionVertex()
    team = TeamOrchestrator(
        settings=Settings(
            DATABASE_URL="",
            AI_TEAM_VISION_MODEL="mimo/mimo-v2.5-pro",
            AI_TEAM_VISION_FALLBACK_MODEL="local/local-ai",
        ),
        db=db,  # type: ignore[arg-type]
        slack=slack,  # type: ignore[arg-type]
        vertex=vertex,  # type: ignore[arg-type]
        artifacts=artifacts,  # type: ignore[arg-type]
    )

    async def fake_capture(url: str):
        return [
            CapturedScreenshot(
                label="desktop",
                url=url,
                final_url="https://example.com/",
                title="Example",
                width=1440,
                height=2200,
                bytes_data=b"desktop-png",
                page_height=2200,
            )
        ]

    team._capture_url_screenshots = fake_capture  # type: ignore[method-assign]
    event = SlackMessageEvent(
        channel_id="C1",
        message_ts="444.555",
        thread_ts="444.555",
        text="look at https://example.com",
        user_id="U1",
        bot_id=None,
        files=[],
        raw_event={},
    )

    context = await team._web_ui_review_context(event, "444.555", url="https://example.com", persona_id="design")

    assert context is not None
    assert "Fallback model sees" in context.prompt_text
    assert [call["model"] for call in vertex.calls] == ["mimo/mimo-v2.5-pro", "local/local-ai"]
    assert db.usage[0]["model"] == "local/local-ai"
    assert db.usage[0]["metadata"]["primary_model"] == "mimo/mimo-v2.5-pro"
    assert db.usage[0]["metadata"]["fallback_reason"].startswith("vision_fallback:mimo/mimo-v2.5-pro:")
    assert db.metadata_updates[0]["model"] == "local/local-ai"
