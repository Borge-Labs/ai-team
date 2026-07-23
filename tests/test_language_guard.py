from __future__ import annotations

from dataclasses import replace

from ai_team import orchestrator
from ai_team.orchestrator import SlackMessageEvent, TeamOrchestrator
from ai_team.settings import Settings
from ai_team.vertex import ModelResponse


class RecordingDb:
    def __init__(self):
        self.usage = []

    def record_usage(self, **kwargs):
        self.usage.append(kwargs)


class RewritingVertex:
    async def chat(self, **kwargs):
        self.kwargs = kwargs
        return ModelResponse(
            text="Jeg tror ikke dette er riktig, men vi kan gjøre en kort vurdering.",
            model=kwargs["model"],
            input_tokens=120,
            output_tokens=40,
        )


def test_bokmal_language_instruction_rejects_nynorsk(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))

    instruction = orchestrator._configured_language_instruction()

    assert "Norwegian Bokmål" in instruction
    assert "Do not use Nynorsk" in instruction
    assert "ikkje" in instruction


def test_nynorsk_detection_requires_clear_signal():
    assert orchestrator._looks_like_nynorsk("Eg trur ikkje dette er rett.")
    assert orchestrator._looks_like_nynorsk("Kva meiner de, og korleis bør vi gjere det?")
    assert not orchestrator._looks_like_nynorsk("Jeg tror ikke dette er riktig.")
    assert not orchestrator._looks_like_nynorsk("Send me the README when it is ready.")


async def test_bokmal_guard_rewrites_clear_nynorsk(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    db = RecordingDb()
    vertex = RewritingVertex()
    team = TeamOrchestrator(
        settings=Settings(DATABASE_URL=""),
        db=db,  # type: ignore[arg-type]
        slack=None,  # type: ignore[arg-type]
        vertex=vertex,  # type: ignore[arg-type]
        artifacts=None,  # type: ignore[arg-type]
    )
    event = SlackMessageEvent(
        channel_id="C1",
        message_ts="100.00",
        thread_ts=None,
        text="Svar kort",
        user_id="U1",
        bot_id=None,
        files=[],
        raw_event={},
    )

    response, reason = await team._ensure_configured_language_response(
        response=ModelResponse(text="Eg trur ikkje dette er rett.", model="mimo/mimo-v2.5-pro"),
        persona=orchestrator.PERSONAS["product"],
        event=event,
        model_used="mimo/mimo-v2.5-pro",
    )

    assert reason == "bokmal_language_rewrite"
    assert response.text.startswith("Jeg tror ikke")
    assert db.usage[0]["metadata"]["kind"] == "bokmal_language_rewrite"
    assert "corrected Bokmål response" in vertex.kwargs["system"]
