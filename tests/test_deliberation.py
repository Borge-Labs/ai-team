from ai_team.orchestrator import (
    PersonaResponseResult,
    PrivatePersonaNote,
    SlackMessageEvent,
    TeamOrchestrator,
    _format_coordination_notes,
    _format_opening_takes,
)
from ai_team.personas import load_personas, resolve_config_path
from ai_team.settings import Settings


class _StubDb:
    def record_usage(self, **kwargs):
        return None


def _event(text: str) -> SlackMessageEvent:
    return SlackMessageEvent(
        channel_id="C1",
        message_ts="1",
        thread_ts="1",
        text=text,
        user_id="U1",
        bot_id=None,
        files=[],
        raw_event={},
    )


def _orchestrator(settings: Settings) -> TeamOrchestrator:
    return TeamOrchestrator(
        settings=settings,
        db=_StubDb(),
        slack=object(),
        vertex=object(),
        artifacts=object(),
    )


def _note(persona, text: str) -> PrivatePersonaNote:
    return PrivatePersonaNote(persona=persona, result=PersonaResponseResult(persona_id=persona.id, model="m", text=text))


def test_format_opening_takes_excludes_nothing_and_labels_speakers():
    personas = load_personas(resolve_config_path("config/default"))
    notes = [_note(personas["business"], "raise prices"), _note(personas["craft"], "soften the copy")]

    text = _format_opening_takes(notes)

    assert "# Opening Takes From The Other Teammates" in text
    assert "Emil (Business Lead)" in text and "raise prices" in text
    assert "Oda (Craft Lead)" in text and "soften the copy" in text


def test_format_coordination_notes_includes_deliberation_block_only_when_present():
    personas = load_personas(resolve_config_path("config/default"))
    opening = [_note(personas["business"], "raise prices")]
    without = _format_coordination_notes(opening, [])
    assert "Deliberation" not in without

    with_delib = _format_coordination_notes(opening, [_note(personas["craft"], "I'd push back on the wording")])
    assert "# Deliberation - Where Teammates Pushed Back Or Built On Each Other" in with_delib
    assert "I'd push back on the wording" in with_delib


async def test_coordinated_round_runs_deliberation_then_reconciled_synthesis(monkeypatch):
    personas_by_id = load_personas(resolve_config_path("config/default"))
    personas = [personas_by_id["product"], personas_by_id["business"], personas_by_id["craft"]]
    orch = _orchestrator(Settings(DATABASE_URL="", CONFIG_PATH="config/default"))

    note_calls: list[tuple[str, bool]] = []

    async def fake_note(persona, *, peer_reply_context=None, **kwargs):
        note_calls.append((persona.id, peer_reply_context is not None))
        text = f"{persona.id} rebuttal" if peer_reply_context else f"{persona.id} opening"
        return _note(persona, text)

    async def fake_visual(*args, **kwargs):
        return None

    captured: dict = {}

    async def fake_respond(persona, *, peer_reply_context=None, assignment_prompt=None, **kwargs):
        captured["lead"] = persona.id
        captured["peer"] = peer_reply_context or ""
        captured["assignment"] = assignment_prompt or ""

    monkeypatch.setattr(orch, "_private_direct_mention_note", fake_note)
    monkeypatch.setattr(orch, "_thread_visual_review_context", fake_visual)
    monkeypatch.setattr(orch, "_respond_as_safely", fake_respond)

    await orch._respond_as_coordinated_direct_mentions(personas, event=_event("should we raise prices?"), thread_ts="1")

    # Lead is the first non-skeptic persona; the other two each contribute twice:
    # one blind opening note and one deliberation note that sees peers.
    assert captured["lead"] == "product"
    openings = [pid for pid, has_peer in note_calls if not has_peer]
    rebuttals = [pid for pid, has_peer in note_calls if has_peer]
    assert sorted(openings) == ["business", "craft"]
    assert sorted(rebuttals) == ["business", "craft"]
    # The lead synthesizes over both opening and deliberation notes and is told to reconcile.
    assert "# Deliberation" in captured["peer"]
    assert "reconciled answer" in captured["assignment"]


async def test_deliberation_disabled_skips_the_extra_pass(monkeypatch):
    personas_by_id = load_personas(resolve_config_path("config/default"))
    personas = [personas_by_id["product"], personas_by_id["business"], personas_by_id["craft"]]
    orch = _orchestrator(Settings(DATABASE_URL="", CONFIG_PATH="config/default", AI_TEAM_DELIBERATION_ENABLED=False))

    note_calls: list[tuple[str, bool]] = []

    async def fake_note(persona, *, peer_reply_context=None, **kwargs):
        note_calls.append((persona.id, peer_reply_context is not None))
        return _note(persona, f"{persona.id} opening")

    async def fake_visual(*args, **kwargs):
        return None

    captured: dict = {}

    async def fake_respond(persona, *, peer_reply_context=None, assignment_prompt=None, **kwargs):
        captured["peer"] = peer_reply_context or ""

    monkeypatch.setattr(orch, "_private_direct_mention_note", fake_note)
    monkeypatch.setattr(orch, "_thread_visual_review_context", fake_visual)
    monkeypatch.setattr(orch, "_respond_as_safely", fake_respond)

    await orch._respond_as_coordinated_direct_mentions(personas, event=_event("should we raise prices?"), thread_ts="1")

    assert all(has_peer is False for _, has_peer in note_calls)
    assert len(note_calls) == 2  # only the two opening notes, no deliberation pass
    assert "# Deliberation" not in captured["peer"]
