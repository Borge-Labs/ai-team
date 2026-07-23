from __future__ import annotations

from dataclasses import replace
from datetime import date

from ai_team import orchestrator


def test_daily_kickoff_fallback_uses_configured_norwegian(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    selected = [orchestrator.PERSONAS["legal"], orchestrator.PERSONAS["product"]]

    text = orchestrator._daily_kickoff_fallback_opening(selected, date(2026, 5, 29))

    assert text.startswith("Daglig innsjekk fredag 2026-05-29")
    assert "today" not in text.lower()
    assert "takes the round" not in text.lower()
    assert "Gi én konkret vurdering" in text


def test_daily_kickoff_question_uses_configured_norwegian(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    selected = [orchestrator.PERSONAS["legal"]]

    text = orchestrator._daily_kickoff_question(selected, date(2026, 5, 29), "personvern")

    assert "Daglig innsjekk for den konfigurerte workspacen fredag 2026-05-29" in text
    assert "Dagens runde:" in text
    chair_name = orchestrator.PERSONAS["chair"].display_name.split(" (", 1)[0]
    assert f"{chair_name}-fokus: personvern" in text
    assert "Reply briefly" not in text


def test_daily_kickoff_assignment_uses_configured_norwegian(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    selected = [orchestrator.PERSONAS["legal"]]

    text = orchestrator._daily_kickoff_assignment(orchestrator.PERSONAS["legal"], selected)

    chair_name = orchestrator.PERSONAS["chair"].display_name.split(" (", 1)[0]
    assert f"Du er en av stemmene {chair_name} har valgt" in text
    assert "Gi én konkret observasjon" in text
    assert "statusrapport" in text


def test_daily_kickoff_routing_opening_rejects_english_for_bokmal(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    selected = [orchestrator.PERSONAS["legal"]]
    routing = orchestrator.RoutingDecision(
        personas=[orchestrator.PERSONAS["chair"], *selected],
        use_web_search=False,
        use_browser_capture=False,
        suggest_image_generation=False,
        assignments={
            "chair": "Daily kickoff 2026-05-29: today Thea (Jurist) takes the round.",
        },
    )

    text = orchestrator._daily_kickoff_opening_from_routing(routing, selected, date(2026, 5, 29))

    assert text.startswith("Daglig innsjekk fredag 2026-05-29")
    assert "Daily kickoff" not in text
    assert "takes the round" not in text


def test_daily_kickoff_routing_opening_rejects_nynorsk_for_bokmal(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    selected = [orchestrator.PERSONAS["legal"]]
    routing = orchestrator.RoutingDecision(
        personas=[orchestrator.PERSONAS["chair"], *selected],
        use_web_search=False,
        use_browser_capture=False,
        suggest_image_generation=False,
        assignments={
            "chair": "Eg gir ordet til Thea, for dette er ikkje noko vi bør ta lett på.",
        },
    )

    text = orchestrator._daily_kickoff_opening_from_routing(routing, selected, date(2026, 5, 29))

    assert text.startswith("Daglig innsjekk fredag 2026-05-29")
    assert "ikkje" not in text


def test_daily_kickoff_routing_opening_rejects_wrong_weekday(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    selected = [orchestrator.PERSONAS["product"]]
    routing = orchestrator.RoutingDecision(
        personas=[orchestrator.PERSONAS["chair"], *selected],
        use_web_search=False,
        use_browser_capture=False,
        suggest_image_generation=False,
        assignments={
            "chair": "God mandag, team! Nora tar runden i dag.",
        },
    )

    text = orchestrator._daily_kickoff_opening_from_routing(routing, selected, date(2026, 6, 2))

    assert text.startswith("Daglig innsjekk tirsdag 2026-06-02")
    assert "mandag" not in text.lower()


def test_daily_kickoff_routing_opening_accepts_correct_weekday(monkeypatch):
    monkeypatch.setattr(orchestrator, "TEAM_CONFIG", replace(orchestrator.TEAM_CONFIG, language="nb-NO"))
    selected = [orchestrator.PERSONAS["product"]]
    routing = orchestrator.RoutingDecision(
        personas=[orchestrator.PERSONAS["chair"], *selected],
        use_web_search=False,
        use_browser_capture=False,
        suggest_image_generation=False,
        assignments={
            "chair": "God tirsdag, team! Nora tar runden i dag.",
        },
    )

    text = orchestrator._daily_kickoff_opening_from_routing(routing, selected, date(2026, 6, 2))

    assert text.startswith("God tirsdag")
