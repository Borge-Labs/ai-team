from ai_team.dev_team import AiDevTeamClient, parse_dev_team_action_value
from ai_team.orchestrator import (
    AI_DEV_TEAM_TOOL_NAME,
    AUTOMATION_TOOL_NAME,
    BROWSER_CAPTURE_TOOL_NAME,
    EXPERT_CONSULT_TOOL_NAME,
    GITHUB_CONTEXT_TOOL_NAME,
    IMAGE_ANALYSIS_TOOL_NAME,
    PERSONA_AI_DEV_TEAM_DECLARATION,
    SLACK_CONTEXT_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
    _ai_dev_team_action_from_request,
    _ai_dev_team_router_rule,
    _ai_dev_team_follow_up_status_from_request,
    _automation_time_of_day,
    _automation_tool_urls,
    _chair_delegation_boundary_rewrite_text,
    _clean_ai_dev_team_prompt,
    _dev_team_approval_blocks,
    _dev_team_completion_report_context,
    _direct_coordination_lead,
    _direct_persona_ids_from_text,
    _ensure_ai_dev_team_tool_owner,
    _format_dev_team_status,
    _format_dev_team_terminal_report_header,
    _format_dev_team_watch_update,
    _persona_ai_dev_team_rule,
    _persona_has_tool,
    _persona_runtime_tool_names,
    _persona_tool_requests,
    _parse_chair_delegation_response,
    _slack_context_action,
    _slack_context_search_terms,
    _split_dev_team_slack_report,
    _visible_tool_call_leak_rewrite_text,
)
from ai_team.personas import Persona, load_personas, resolve_config_path
from ai_team.vertex import ModelResponse


def _persona(*, tools: tuple[str, ...]) -> Persona:
    return Persona(
        id="architect",
        display_name="Sindre",
        role="Technical architect",
        model_kind="standard",
        prompt="Test persona",
        tools=tools,
    )


def _chair() -> Persona:
    return Persona(
        id="chair",
        display_name="Aksel",
        role="Chief of staff",
        model_kind="default",
        prompt="Chair persona",
        tools=(),
    )


def test_persona_runtime_tools_respect_configured_tool_names():
    persona = _persona(
        tools=(
            SLACK_CONTEXT_TOOL_NAME,
            AUTOMATION_TOOL_NAME,
            "expert_consult",
            WEB_SEARCH_TOOL_NAME,
            GITHUB_CONTEXT_TOOL_NAME,
            BROWSER_CAPTURE_TOOL_NAME,
        )
    )

    names = _persona_runtime_tool_names(
        persona,
        dev_team_enabled=True,
        web_search_enabled=True,
        browser_capture_enabled=True,
    )

    assert SLACK_CONTEXT_TOOL_NAME in names
    assert AUTOMATION_TOOL_NAME in names
    assert EXPERT_CONSULT_TOOL_NAME in names
    assert WEB_SEARCH_TOOL_NAME in names
    assert GITHUB_CONTEXT_TOOL_NAME in names
    assert BROWSER_CAPTURE_TOOL_NAME in names
    assert AI_DEV_TEAM_TOOL_NAME not in names


def test_persona_runtime_tools_hide_browser_capture_when_runtime_disables_it():
    persona = _persona(tools=(WEB_SEARCH_TOOL_NAME, BROWSER_CAPTURE_TOOL_NAME))

    names = _persona_runtime_tool_names(persona, web_search_enabled=True, browser_capture_enabled=False)

    assert WEB_SEARCH_TOOL_NAME in names
    assert BROWSER_CAPTURE_TOOL_NAME not in names


def test_persona_runtime_tools_expose_ai_dev_team_only_when_configured():
    persona = _persona(tools=(WEB_SEARCH_TOOL_NAME, AI_DEV_TEAM_TOOL_NAME))

    names = _persona_runtime_tool_names(persona, dev_team_enabled=True, web_search_enabled=True)

    assert WEB_SEARCH_TOOL_NAME in names
    assert AI_DEV_TEAM_TOOL_NAME in names


def test_persona_runtime_tools_hide_ai_dev_team_when_runtime_disables_it():
    persona = _persona(tools=(WEB_SEARCH_TOOL_NAME, AI_DEV_TEAM_TOOL_NAME))

    names = _persona_runtime_tool_names(persona, dev_team_enabled=False, web_search_enabled=True)

    assert WEB_SEARCH_TOOL_NAME in names
    assert AI_DEV_TEAM_TOOL_NAME not in names


def test_persona_runtime_tools_hide_web_search_when_runtime_disables_it():
    persona = _persona(tools=(WEB_SEARCH_TOOL_NAME,))

    assert WEB_SEARCH_TOOL_NAME not in _persona_runtime_tool_names(persona, web_search_enabled=False)
    assert WEB_SEARCH_TOOL_NAME in _persona_runtime_tool_names(persona, web_search_enabled=True)


def test_ai_dev_team_rule_is_only_prompted_when_persona_has_tool():
    without_tool = _persona(tools=(WEB_SEARCH_TOOL_NAME,))
    with_tool = _persona(tools=(WEB_SEARCH_TOOL_NAME, AI_DEV_TEAM_TOOL_NAME))

    assert _persona_ai_dev_team_rule(without_tool, dev_team_enabled=True) == ""
    assert "AI Dev Team rule" in _persona_ai_dev_team_rule(with_tool, dev_team_enabled=True)


def test_default_config_gives_specialists_common_private_tools():
    personas = load_personas(resolve_config_path("config/default"))
    read_only_tools = {
        SLACK_CONTEXT_TOOL_NAME,
        WEB_SEARCH_TOOL_NAME,
        GITHUB_CONTEXT_TOOL_NAME,
        BROWSER_CAPTURE_TOOL_NAME,
    }

    for persona_id in ("product", "architect", "craft", "business", "legal", "skeptic"):
        assert read_only_tools <= set(personas[persona_id].tools)
        assert AUTOMATION_TOOL_NAME in personas[persona_id].tools
        assert EXPERT_CONSULT_TOOL_NAME in _persona_runtime_tool_names(personas[persona_id], dev_team_enabled=True)


def test_image_analysis_is_a_passive_capability_not_a_callable_persona_tool():
    personas = load_personas(resolve_config_path("config/default"))

    assert IMAGE_ANALYSIS_TOOL_NAME in personas["craft"].tools
    assert IMAGE_ANALYSIS_TOOL_NAME not in _persona_runtime_tool_names(personas["craft"], dev_team_enabled=True)


def test_expert_consult_config_alias_maps_to_runtime_tool_name():
    persona = _persona(tools=("expert_consult",))

    assert _persona_has_tool(persona, EXPERT_CONSULT_TOOL_NAME)
    assert _persona_runtime_tool_names(persona, dev_team_enabled=True) == [EXPERT_CONSULT_TOOL_NAME]


def test_default_config_gives_chair_coordination_tools_only():
    personas = load_personas(resolve_config_path("config/default"))

    assert personas["chair"].tools == (SLACK_CONTEXT_TOOL_NAME, AUTOMATION_TOOL_NAME)


def test_automation_tool_helpers_normalize_fields():
    assert _automation_time_of_day("") == "09:00"
    assert _automation_time_of_day("8") == "08:00"
    assert _automation_time_of_day("18:30") == "18:30"
    assert _automation_tool_urls(["https://example.com/a."], "also check https://example.org") == [
        "https://example.com/a",
        "https://example.org",
    ]


def test_direct_mentions_preserve_user_order_for_coordination():
    persona_ids = _direct_persona_ids_from_text("@Nora @Sindre kan dere lage én prompt?")
    personas = load_personas(resolve_config_path("config/default"))

    assert persona_ids[:2] == ["product", "architect"]
    assert _direct_coordination_lead([personas[persona_id] for persona_id in persona_ids]).id == "product"


def test_chair_delegation_parser_accepts_xml_tool_call_payload():
    response = ModelResponse(
        text="""
<tool_call>
<function=delegate_to_team>
<parameter=chair_prompt>Maja and Jonas should look at the live page.</parameter>
<parameter=teammates>[{"person":"design","prompt":"Review screenshots."},{"person":"frontend","prompt":"Check implementation."}]</parameter>
<parameter=use_web_search>false</parameter>
<parameter=use_browser_capture>true</parameter>
<parameter=use_github_live_read>false</parameter>
<parameter=suggest_image_generation>false</parameter>
<parameter=response_mode>independent</parameter>
<parameter=reason>Live UI review</parameter>
</function>
</tool_call>
        """,
        model="mimo/mimo-v2.5-pro",
    )

    parsed = _parse_chair_delegation_response(response)

    assert parsed["chair_prompt"] == "Maja and Jonas should look at the live page."
    assert parsed["teammates"] == [
        {"person": "design", "prompt": "Review screenshots."},
        {"person": "frontend", "prompt": "Check implementation."},
    ]
    assert parsed["use_browser_capture"] is True
    assert parsed["use_web_search"] is False
    assert parsed["reason"] == "Live UI review"


def test_slack_context_tool_helpers_normalize_actions_and_terms():
    assert _slack_context_action("recent-threads") == "recent_threads"
    assert _slack_context_action("not-real") == "recent_messages"
    assert _slack_context_search_terms("basert på de to siste trådene om meny og forside") == [
        "meny",
        "forside",
    ]


def test_default_config_limits_ai_dev_team_to_technical_owners():
    personas = load_personas(resolve_config_path("config/default"))
    ai_dev_team_personas = {persona.id for persona in personas.values() if AI_DEV_TEAM_TOOL_NAME in persona.tools}

    assert ai_dev_team_personas == {"architect"}


def test_ai_dev_team_router_rule_names_only_configured_tool_owners():
    text = _ai_dev_team_router_rule(dev_team_enabled=True)

    assert "Sindre" in text
    assert "Eirik" not in text
    assert "Jonas" not in text
    assert "exactly one visible" in text
    assert "not mini-rounds" in text
    assert "promote an AI Dev Team plan to build" in text
    assert "Nora" not in text
    assert "Liv" not in text


def test_ai_dev_team_action_accepts_promote_aliases():
    assert _ai_dev_team_action_from_request({"action": "promote"}) == "promote"
    assert _ai_dev_team_action_from_request({"action": "build_from_plan"}) == "promote"
    assert _ai_dev_team_action_from_request({"action": "promoter til bygging"}) == "promote"


def test_ai_dev_team_persona_tool_excludes_message_and_forged_aliases_fail_closed():
    actions = PERSONA_AI_DEV_TEAM_DECLARATION["parameters"]["properties"]["action"]["enum"]

    assert "message" not in actions
    assert "message" not in PERSONA_AI_DEV_TEAM_DECLARATION["parameters"]["properties"]
    assert _ai_dev_team_action_from_request({"action": "message", "job_id": "job", "message": "steer"}) == "blocked"
    assert _ai_dev_team_action_from_request({"action": "send_message", "job_id": "job"}) == "blocked"


def test_ai_dev_team_routing_guard_routes_promote_followup_to_single_owner():
    ids, assignments, reason = _ensure_ai_dev_team_tool_owner(
        ["chair", "product"],
        {
            "chair": "Sindre tar denne.",
            "product": "Discuss whether we should build it.",
        },
        "router_selected_nontechnical_persona",
        "promoter til bygging",
        dev_team_enabled=True,
        max_count=6,
        routing_context=(
            "Thread context: Sindre created AI Dev Team plan job 123e4567-e89b-12d3-a456-426614174000 "
            "for example-org/example-app, and it completed."
        ),
    )

    assert ids == ["chair", "architect"]
    assert set(assignments) == {"chair", "architect"}
    assert "action=promote" in assignments["architect"]
    assert "that job_id" in assignments["architect"]
    assert "Do not create a new plan/review job" in assignments["architect"]
    assert "ai_dev_team_single_owner" in reason


def test_ai_dev_team_routing_guard_uses_single_technical_owner_for_smoke_request():
    ids, assignments, reason = _ensure_ai_dev_team_tool_owner(
        ["chair", "product", "skeptic"],
        {
            "product": "Decide what smoke review makes sense.",
            "skeptic": "Check that the smoke has signal.",
        },
        "router_selected_nontechnical_personas",
        "kan dere teste om dere får til å kjøre en smoke med ai-dev-team? "
        "feks en review av example-repoet og sjekke status innimellom",
        dev_team_enabled=True,
        max_count=6,
    )

    assert ids == ["chair", "architect"]
    assert set(assignments) == {"chair", "architect"}
    assert "Post only one short handoff sentence" in assignments["chair"]
    assert "Do not say multiple teammates" in assignments["chair"]
    assert "Do not choose, mention or summarize the repository" in assignments["chair"]
    assert "ai_dev_team_single_owner" in reason
    assert "follow_up_status=true" in assignments["architect"]
    assert "raw Slack message" in assignments["architect"]
    assert "Nora" in assignments["architect"]
    assert "Liv" in assignments["architect"]


def test_ai_dev_team_routing_guard_collapses_extra_personas_to_single_owner():
    ids, assignments, reason = _ensure_ai_dev_team_tool_owner(
        ["chair", "architect", "product"],
        {
            "chair": "Sindre and Nora take this.",
            "architect": "Start a smoke review.",
            "product": "Check product/scope risk.",
        },
        "router_selected_owner_plus_support",
        "run a smoke with ai-dev-team and check status innimellom",
        dev_team_enabled=True,
        max_count=6,
    )

    assert ids == ["chair", "architect"]
    assert set(assignments) == {"chair", "architect"}
    assert "Sindre and Nora" not in assignments["chair"]
    assert "Post only one short handoff sentence" in assignments["chair"]
    assert "review scope" in assignments["chair"]
    assert "Nora" in assignments["architect"]
    assert "separate replies" in assignments["architect"]
    assert "ai_dev_team_single_owner" in reason


def test_ai_dev_team_routing_guard_collapses_refactor_request_to_one_owner():
    ids, assignments, reason = _ensure_ai_dev_team_tool_owner(
        ["chair", "architect", "product"],
        {
            "chair": "Kjører en refactor-review på example-api via AI Dev Team. Sindre setter opp jobben.",
            "architect": "Set up a refactor review.",
            "product": "Also weigh in on scope from a product angle.",
        },
        "router_selected_owner_plus_support",
        "få ai‑dev‑team til å sjekke etter fornuftige refactors i example-api-repoet",
        dev_team_enabled=True,
        max_count=6,
    )

    assert ids == ["chair", "architect"]
    assert set(assignments) == {"chair", "architect"}
    assert "Nora" in assignments["architect"]
    assert "separate replies" in assignments["architect"]
    assert "Sindre setter opp" not in assignments["chair"]
    assert "ai_dev_team_single_owner" in reason


def test_ai_dev_team_routing_guard_uses_full_context_for_architect_owner():
    ids, assignments, reason = _ensure_ai_dev_team_tool_owner(
        ["chair", "architect"],
        {
            "chair": "Sindre takes this.",
            "architect": "Create an AI Dev Team plan for the navigation/header component, mobile drawer, "
            "area selector and responsive frontend implementation details.",
        },
        "router_selected_architect_for_short_dev_team_followup",
        "kan vi få til et forslag fra ai dev team på dette tro?",
        dev_team_enabled=True,
        max_count=6,
    )

    assert ids == ["chair", "architect"]
    assert set(assignments) == {"chair", "architect"}
    assert "Sindre" in assignments["chair"]
    assert "navigation/header component" in assignments["architect"]
    assert "single visible AI Dev Team action owner" in assignments["architect"]
    assert "ai_dev_team_single_owner" in reason


def test_ai_dev_team_routing_guard_uses_thread_context_for_architect_owner():
    ids, assignments, reason = _ensure_ai_dev_team_tool_owner(
        ["chair", "architect"],
        {
            "chair": "Sindre tar denne.",
            "architect": "Set up an AI Dev Team proposal from the discussion.",
        },
        "router_selected_architect_for_referential_request",
        "kan vi få til et forslag fra ai dev team på dette tro?",
        dev_team_enabled=True,
        max_count=6,
        routing_context=(
            "Nora and Liv discussed an Example Site navigation/header proposal: hamburger drawer on mobile, "
            "area selector, logged-in profile dropdown, desktop nav, mobile nav and responsive breakpoints."
        ),
    )

    assert ids == ["chair", "architect"]
    assert "Sindre" in assignments["chair"]
    assert "AI Dev Team proposal" in assignments["architect"]
    assert "ai_dev_team_single_owner" in reason


def test_ai_dev_team_xml_tool_call_is_parsed_but_not_visible_text():
    text = """Vi setter i gang.<tool_call>
<function=ai_dev_team>
<parameter=repo_full_name>example-org/example-app</parameter>
<parameter=mode>review</parameter>
<parameter=prompt>Quick smoke-test review.</parameter>
<parameter=notify_user>True</parameter>
</function>
</tool_call>"""

    requests = _persona_tool_requests(None, text, AI_DEV_TEAM_TOOL_NAME)

    assert requests == [
        {
            "repo_full_name": "example-org/example-app",
            "mode": "review",
            "prompt": "Quick smoke-test review.",
            "notify_user": True,
        }
    ]
    assert _ai_dev_team_follow_up_status_from_request(requests[0]) is True


def test_chair_tool_call_markup_is_rewritten_to_handoff():
    text = "<tool_call><function=ai_dev_team><parameter=prompt>x</parameter></function></tool_call>"

    rewrite = _visible_tool_call_leak_rewrite_text(
        text,
        persona=_chair(),
        routing_visibility_note="The chair plan selected these visible replies in this turn: Sindre (Technical Architect).",
    )

    assert rewrite is not None
    assert "Sindre" in rewrite
    assert "<tool_call" not in rewrite
    assert "ai_dev_team" not in rewrite


def test_chair_slack_ai_dev_team_pseudo_call_is_rewritten_to_handoff():
    text = """Jeg setter opp en AI Dev Team-sesjon som lager et konkret menyforslag :point_down:

<slack_ai_dev_team_call>
 <mode>plan</mode>
 <repository>example-org/example-app</repository>
 <follow_up_status>true</follow_up_status>
 <prompt>Design a navigation menu for Example Site.</prompt>
</slack_ai_dev_team_call>

Jeg har satt opp en plan-sesjon."""

    rewrite = _visible_tool_call_leak_rewrite_text(
        text,
        persona=_chair(),
        routing_visibility_note="The chair plan selected these visible replies in this turn: Sindre (Technical Architect).",
    )

    assert rewrite is not None
    assert "Sindre" in rewrite
    assert "slack_ai_dev_team_call" not in rewrite
    assert "plan-sesjon" not in rewrite
    assert "satt opp" not in rewrite


def test_chair_fake_ai_dev_team_action_is_rewritten_to_handoff():
    text = """Hei! Jeg setter i gang en review av example-repoet via AI Dev Team nå.

Kjører med mode=review på example-org/* og har satt follow_up_status=true så vi kan sjekke status underveis.

AI Dev Team sesjon startet:

Hmm - ser at ai_dev_team-verktøyet ikke er tilgjengelig i denne konfigurasjonen akkurat nå."""

    rewrite = _chair_delegation_boundary_rewrite_text(
        text,
        routing_visibility_note="The chair plan selected these visible replies in this turn: Sindre (Technical Architect).",
    )

    assert rewrite is not None
    assert "Sindre" in rewrite
    assert "mode=review" not in rewrite
    assert "follow_up_status" not in rewrite
    assert "tool" not in rewrite.lower()
    assert "confirmed results" in rewrite


def test_chair_fake_ai_dev_team_plan_session_is_rewritten_to_handoff():
    rewrite = _chair_delegation_boundary_rewrite_text(
        "Jeg har satt opp en plan-sesjon - du får statusoppdateringer her når den kjører.",
        routing_visibility_note="The chair plan selected these visible replies in this turn: Sindre (Technical Architect).",
    )

    assert rewrite is not None
    assert "Sindre" in rewrite
    assert "plan-sesjon" not in rewrite
    assert "statusoppdateringer" not in rewrite


def test_chair_ai_dev_team_owner_handoff_is_not_rewritten():
    rewrite = _chair_delegation_boundary_rewrite_text(
        "Kjører en refactor-review på example-api via AI Dev Team. Sindre setter opp jobben :point_down:",
        routing_visibility_note="The chair plan selected these visible replies in this turn: Sindre (Technical Architect).",
    )

    assert rewrite is None


def test_ai_dev_team_approval_blocks_show_context():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")

    blocks = _dev_team_approval_blocks(
        "123e4567-e89b-12d3-a456-426614174000",
        approval_id="223e4567-e89b-12d3-a456-426614174000",
        client=client,
        title="Smoke review",
        prompt="Run a review-only smoke pass and report refactor recommendations.",
        repository="Borge-Labs/ai-team",
        follow_up_status=True,
    )
    text = repr(blocks)

    assert "AI Dev Team approval requested" in text
    assert "Mode:" not in text
    assert "Repository: `Borge-Labs/ai-team`" in text
    assert "Run a review-only smoke pass" in text
    assert "compact progress" in text
    actions = blocks[-1]["elements"]
    approve = parse_dev_team_action_value("approve", actions[0]["value"])
    deny = parse_dev_team_action_value("deny", actions[1]["value"])
    abort = parse_dev_team_action_value("abort", actions[2]["value"])
    assert approve is not None and approve.approval_id == "223e4567-e89b-12d3-a456-426614174000"
    assert deny is not None and deny.approval_id == "223e4567-e89b-12d3-a456-426614174000"
    assert abort is not None and abort.approval_id == ""


def test_ai_dev_team_approval_blocks_split_long_prompt_without_truncation_marker():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    long_prompt = "Build a frontend plan.\n" + ("Handle mobile navigation and user states. " * 120) + "\nTAIL_MARKER"

    blocks = _dev_team_approval_blocks(
        "123e4567-e89b-12d3-a456-426614174000",
        approval_id="223e4567-e89b-12d3-a456-426614174000",
        client=client,
        title="Long prompt",
        prompt=long_prompt,
        repository="example-org/example-app",
        follow_up_status=False,
    )
    text = repr(blocks)

    assert "Prompt (1/" in text
    assert "TAIL_MARKER" in text
    assert "truncated" not in text
    assert "kortet ned" not in text


def test_clean_ai_dev_team_prompt_preserves_long_markdown_without_truncation_marker():
    prompt = "# Task\n\n" + ("- Handle mobile navigation and user states.\n" * 180) + "\nTAIL_MARKER"

    clean = _clean_ai_dev_team_prompt(prompt)

    assert clean.startswith("# Task\n\n- Handle mobile navigation")
    assert "TAIL_MARKER" in clean
    assert "kortet ned" not in clean
    assert "...[" not in clean


def test_ai_dev_team_status_omits_raw_pi_events():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "running",
        "currentStep": "reviewer",
        "title": "Smoke review",
    }
    text = _format_dev_team_status(job, [{"type": "pi.message_update", "message": "pi.message_update"}], client)

    assert "reviewer" in text
    assert "pi.message_update" not in text


def test_ai_dev_team_status_includes_compact_review_summary():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "completed",
        "title": "Smoke review",
    }
    events = [
        {"type": "pi.message_update", "message": "pi.message_update"},
        {
            "type": "workflow.profile.selected",
            "payload": {
                "profile": "standard",
                "policy": {"tandemBuild": "off", "frontierGate": "off"},
            },
        },
        {
            "type": "pipeline.metrics",
            "payload": {
                "metrics": {
                    "totalCostUsd": 0.37,
                    "inputTokens": 120000,
                    "outputTokens": 8000,
                    "stepCount": 3,
                    "delegateCount": 1,
                    "budgetStatus": "under_soft_cap",
                },
            },
        },
        {
            "type": "review.status",
            "payload": {
                "status": "needs_fix",
                "summary": "## Review report\n\n- Missing CI config.\n- README is absent.\nAI_DEV_TEAM_REVIEW_STATUS: needs_fix",
            },
        },
    ]

    text = _format_dev_team_status(job, events, client)

    assert "Result: `needs_fix`" in text
    assert "Cost: `$0.37`" in text
    assert "profile `standard`" in text
    assert "Missing CI config" in text
    assert "README is absent" in text
    assert "pi.message_update" not in text


def test_ai_dev_team_watch_running_includes_progress_and_cost():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "running",
        "currentStep": "reviewer",
        "title": "Smoke review",
        "mode": "review",
    }
    events = [
        {"type": "pi.turn_start", "message": "pi.turn_start"},
        {
            "type": "step.start",
            "role": "reviewer",
            "message": "reviewer started",
        },
        {
            "type": "pipeline.metrics",
            "payload": {
                "metrics": {
                    "totalCostUsd": 0.046,
                    "inputTokens": 10000,
                    "outputTokens": 1200,
                    "stepCount": 1,
                    "delegateCount": 0,
                    "budgetStatus": "under_soft_cap",
                },
            },
        },
    ]

    text = _format_dev_team_watch_update(job, events, client)

    assert "update" in text
    assert "Cost: `$0.05`" in text
    assert "Latest: `reviewer` start" in text
    assert "pi.turn_start" not in text


def test_ai_dev_team_watch_running_ignores_low_level_mcp_activity():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "running",
        "currentStep": "reviewer-deepseek",
        "title": "Smoke review",
        "mode": "review",
    }
    events = [
        {"type": "step.start", "role": "reviewer-deepseek", "message": "reviewer-deepseek started"},
        {
            "type": "mcp.tool.completed",
            "role": "reviewer-deepseek",
            "message": "web_research:fetch_web_page",
            "payload": {"server": "web_research", "tool": "fetch_web_page"},
        },
    ]

    text = _format_dev_team_watch_update(job, events, client)

    assert "Latest: `reviewer-deepseek` start" in text
    assert "MCP" not in text
    assert "web_research" not in text


def test_ai_dev_team_watch_finished_includes_summary():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "completed",
        "title": "Smoke review",
        "mode": "full",
    }
    events = [
        {
            "type": "workflow.profile.selected",
            "payload": {
                "profile": "standard",
                "policy": {"tandemBuild": "off", "frontierGate": "off"},
            },
        },
        {
            "type": "pipeline.metrics",
            "payload": {
                "metrics": {
                    "totalCostUsd": 0.61,
                    "inputTokens": 220000,
                    "outputTokens": 12000,
                    "stepCount": 5,
                    "delegateCount": 2,
                    "budgetStatus": "under_soft_cap",
                },
            },
        },
        {
            "type": "pipeline.completed",
            "payload": {
                "reviewStatus": "clean",
                "summary": "Synthesized report: no blocking issues.\nAI_DEV_TEAM_REVIEW_STATUS: clean",
            },
        },
        {
            "type": "github.pull_request",
            "message": "Opened GitHub pull request: https://github.example/pr/1",
            "payload": {
                "pullRequestUrl": "https://github.example/pr/1",
                "pullRequestNumber": 1,
            },
        },
    ]

    text = _format_dev_team_watch_update(job, events, client)

    assert "finished" in text
    assert "Cost: `$0.61`" in text
    assert "PR: <https://github.example/pr/1|PR #1>" in text
    assert "Result: `clean`" in text
    assert "no blocking issues" in text


def test_ai_dev_team_watch_finished_extracts_review_table_findings():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "completed",
        "title": "Smoke review",
        "mode": "review",
    }
    events = [
        {
            "type": "pipeline.completed",
            "payload": {
                "reviewStatus": "needs_fix",
                "summary": """### Result
A production-disciplined FastAPI monolith. Both reviewers agree the gaps are developer tooling infrastructure.
---
### Consensus Findings (Independently Verified)
Both reviewers independently confirmed these against the repository:
| # | Finding | Severity | Evidence |
|---|---|---|---|
| 1 | **No CI pipeline** | **HIGH** | No `.github/`, no Cloud Build, no Makefile. |
| 2 | **No top-level README.md** | **HIGH** | Only `evals/README.md` exists. |
| 3 | **No type-checking enforcement** | **MEDIUM** | No `mypy.ini`, `pyrightconfig.json`, or `pyproject.toml`. |
### Positive Signals
Strong runtime guardrails.
AI_DEV_TEAM_REVIEW_STATUS: needs_fix""",
            },
        },
    ]

    text = _format_dev_team_watch_update(job, events, client)

    assert "Result: `needs_fix`" in text
    assert "HIGH: No CI pipeline - No `.github/`, no Cloud Build, no Makefile." in text
    assert "HIGH: No top-level README.md - Only `evals/README.md` exists." in text
    assert "MEDIUM: No type-checking enforcement - No `mypy.ini`, `pyrightconfig.json`, or `pyproject.toml`." in text
    assert "Consensus Findings" not in text
    assert "Positive Signals" not in text


def test_ai_dev_team_watch_finished_compacts_severity_bullet_findings():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "completed",
        "title": "Smoke review",
        "mode": "review",
    }
    events = [
        {
            "type": "pipeline.completed",
            "payload": {
                "reviewStatus": "needs_fix",
                "summary": """Result: needs_fix - no runtime or security blockers.

Key findings:

- No CI pipeline. No .github/workflows/, no Cloud Build, no Makefile. Ruff, pip-audit, and pytest are all manual per docs/development.md. Severity: HIGH. Both reviewers confirmed via direct ls and find.
- No top-level README.md. Only evals/README.md exists - zero project overview, setup instructions, or contributor entry point. Severity: HIGH. Both reviewers confirmed via direct ls of root.
- No type-checking enforcement. No mypy.ini, pyrightconfig.json, or pyproject.toml. Code is extensively type-annotated but never validated against a checker. Severity: MEDIUM. Both reviewers confirmed via direct ls and find.
- getattr(deps, ..., default) at 35 sites across route modules. Silent fallback on typos. Severity: LOW. Both reviewers confirmed via direct grep.

Evidence checked:
- Root directory checked via ls.
AI_DEV_TEAM_REVIEW_STATUS: needs_fix""",
            },
        },
    ]

    text = _format_dev_team_watch_update(job, events, client)

    assert "Result: `needs_fix`" in text
    assert "HIGH: No CI pipeline - No .github/workflows/, no Cloud Build, no Makefile" in text
    assert "HIGH: No top-level README.md - Only evals/README.md exists" in text
    assert "MEDIUM: No type-checking enforcement - No mypy.ini, pyrightconfig.json, or pyproject.toml" in text
    assert "Key findings" not in text
    assert "Both reviewers confirmed" not in text
    assert "...truncated..." not in text
    assert len(text) < 900


def test_ai_dev_team_terminal_report_header_includes_operational_context():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "completed",
        "title": "Smoke review",
        "mode": "review",
    }
    events = [
        {
            "type": "workflow.profile.selected",
            "payload": {"profile": "simple", "policy": {"tandemBuild": "off", "frontierGate": "off"}},
        },
        {
            "type": "pipeline.metrics",
            "payload": {
                "metrics": {
                    "totalCostUsd": 0.031,
                    "inputTokens": 8793,
                    "outputTokens": 13274,
                    "stepCount": 9,
                    "delegateCount": 3,
                    "budgetStatus": "under_soft_cap",
                }
            },
        },
    ]

    text = _format_dev_team_terminal_report_header(job, events, client)

    assert "finished: `completed`" in text
    assert "Workflow: profile `simple`" in text
    assert "Cost: `$0.03`" in text
    assert "Latest:" not in text


def test_ai_dev_team_completion_report_context_prefers_full_report_without_low_level_events():
    client = AiDevTeamClient(base_url="http://ai-dev-team", token="token", web_url="https://ai-dev-team.example")
    job = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "status": "completed",
        "title": "Smoke review",
        "prompt": "Review repo structure.",
        "repository": "example-org/example-api",
        "mode": "review",
    }
    events = [
        {"type": "pi.message_update", "message": "pi.message_update"},
        {
            "type": "pipeline.completed",
            "message": "Review report completed",
            "payload": {
                "reviewStatus": "needs_fix",
                "summary": "Short summary only.",
                "fullReport": "Full report with HIGH: No CI pipeline and MEDIUM: no typecheck.",
            },
        },
    ]

    context = _dev_team_completion_report_context(job, events, client)

    assert "Repository: example-org/example-api" in context
    assert "## Full report" in context
    assert "Full report with HIGH" in context
    assert "## Summary" in context
    assert "Short summary only" in context
    assert "pi.message_update" not in context


def test_split_dev_team_slack_report_splits_on_paragraphs():
    text = "\n\n".join(
        [
            "AI Dev Team job `1` finished: `completed`",
            "Findings:\n" + "\n".join(f"• Finding {index}: " + ("x" * 80) for index in range(18)),
            "Next steps:\n• Add CI\n• Add README",
        ]
    )

    chunks = _split_dev_team_slack_report(text, max_chars=700)

    assert len(chunks) > 1
    assert all(len(chunk) <= 700 for chunk in chunks)
    assert chunks[0].startswith("AI Dev Team job")
    assert "Next steps" in chunks[-1]
