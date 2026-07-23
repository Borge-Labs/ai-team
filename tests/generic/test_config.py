from dotenv import dotenv_values

from ai_team.orchestrator import TeamOrchestrator, _format_team_roster, _slackify_model_text
from ai_team.personas import load_personas, load_team_config, resolve_config_path
from ai_team.settings import Settings


def test_default_config_loads_generic_company_context_and_personas():
    config_path = resolve_config_path("config/default")
    personas = load_personas(config_path)
    team = load_team_config(config_path)
    context_pack = (config_path / "context-pack.md").read_text(encoding="utf-8")

    assert team.name == "Example Company AI Staff"
    assert team.context_doc_key == "company_direction"
    assert team.default_channel_id == "C0123456789"
    assert team.channel_profile("C0987654321").name == "customer-ops"  # type: ignore[union-attr]
    assert team.channel_profile("C0987654321").kind == "department"  # type: ignore[union-attr]
    assert team.channel_profile("C0987654321").lead_persona_ids == (  # type: ignore[union-attr]
        "product",
        "craft",
        "legal",
        "business",
        "skeptic",
    )
    assert team.channel_profile("C0987654321").connector_specs == (  # type: ignore[union-attr]
        "company_docs:customer-ops",
        "public_web:public",
    )
    assert team.connector_configs()
    assert "Example Company" in context_pack
    assert {"chair", "product", "craft", "architect", "skeptic", "advisor", "gpt_advisor"} <= set(personas)
    assert "sindre" in personas["architect"].aliases
    assert personas["architect"].model == "openrouter/z-ai/glm-5.2"
    assert all("This is an AI teammate" in persona.prompt for persona in personas.values())


def test_settings_context_pack_uses_config_path():
    settings = Settings(DATABASE_URL="", CONFIG_PATH="config/default")

    assert settings.context_pack().startswith("# Example Company AI Staff Context Pack")


def test_example_config_persona_tool_sets_match_default_template():
    default_personas = load_personas(resolve_config_path("config/default"))
    example_personas = load_personas(resolve_config_path("example-config"))

    assert set(example_personas) == set(default_personas)
    for persona_id, default_persona in default_personas.items():
        assert example_personas[persona_id].tools == default_persona.tools


def test_starter_config_is_a_minimal_single_provider_team():
    personas = load_personas(resolve_config_path("starter-config"))
    team = load_team_config(resolve_config_path("starter-config"))

    assert team.default_roster_ids == ("chair", "product", "architect")
    assert set(personas) == {"chair", "product", "architect"}
    assert {persona.model.split("/", 1)[0] for persona in personas.values()} == {"openai"}
    assert all(set(persona.tools) <= {"slack_context"} for persona in personas.values())

    starter_env = dotenv_values(".env.example")
    assert starter_env["AI_TEAM_CHAIR_ROUTER_MODEL"].startswith("openai/")
    assert starter_env["AI_TEAM_UTILITY_MODEL"].startswith("openai/")
    assert starter_env["AI_TEAM_FALLBACK_MODELS"] == ""
    assert starter_env["AI_TEAM_EMBEDDING_MODEL"] == ""
    assert starter_env["AI_TEAM_CASTING_FEEDBACK_ENABLED"] == "false"

    starter_settings = Settings(_env_file=".env.example", DATABASE_URL="")
    assert starter_settings.utility_model.startswith("openai/")
    assert starter_settings.fallback_model_list == []
    assert starter_settings.ai_team_embedding_model == ""
    assert not starter_settings.ai_team_casting_feedback_enabled


def test_settings_vision_and_image_generation_defaults_are_safe():
    settings = Settings(DATABASE_URL="", CONFIG_PATH="config/default")

    assert settings.vision_model == settings.vertex_vision_model
    assert not settings.ai_team_image_generation_enabled
    assert settings.image_generation_model == settings.vertex_image_model


def test_settings_vision_model_can_use_local_provider():
    settings = Settings(
        DATABASE_URL="",
        CONFIG_PATH="config/default",
        AI_TEAM_VISION_MODEL="local/local-ai",
        AI_TEAM_VISION_FALLBACK_MODEL="mimo/mimo-v2.5",
        AI_TEAM_LOCAL_AI_BASE_URL="http://local-ai.example/v1",
    )

    assert settings.vision_model == "local/local-ai"
    assert settings.vision_fallback_model == "mimo/mimo-v2.5"
    assert settings.ai_team_local_ai_base_url == "http://local-ai.example/v1"


def test_orchestrator_selects_default_personas_for_ui_question():
    orchestrator = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", CONFIG_PATH="config/default"),
        db=object(),
        slack=object(),
        vertex=object(),
        artifacts=object(),
    )

    persona_ids = [persona.id for persona in orchestrator.select_personas("UX review of the route status page")]

    assert persona_ids[0] == "chair"
    assert "craft" in persona_ids


def test_team_roster_and_slack_markdown_are_slack_style():
    orchestrator = TeamOrchestrator(
        settings=Settings(DATABASE_URL="", CONFIG_PATH="config/default"),
        db=object(),
        slack=object(),
        vertex=object(),
        artifacts=object(),
    )

    roster = _format_team_roster(orchestrator)
    text = _slackify_model_text("# Title\n\n- **Point** with [link](https://example.com)")

    assert "@Aksel" in roster
    assert "@Oda" in roster
    assert "*Title*" in text
    assert "• *Point* with <https://example.com|link>" in text
