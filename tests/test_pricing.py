from __future__ import annotations

import pytest

from ai_team.model_pricing import estimate_text_cost_usd


def test_estimate_text_cost_for_gemini_flash():
    assert estimate_text_cost_usd("google/gemini-3.5-flash", 1_000_000, 1_000_000) == 10.5


def test_estimate_text_cost_for_web_search_model():
    assert estimate_text_cost_usd("google/gemini-2.5-flash", 1_000_000, 1_000_000) == 2.8


def test_estimate_text_cost_for_direct_provider_models():
    assert estimate_text_cost_usd("openai/gpt-5.5", 1_000_000, 1_000_000) == 35.0
    assert estimate_text_cost_usd("openai/gpt-5.5-pro", 1_000_000, 1_000_000) == 210.0
    assert estimate_text_cost_usd("anthropic/claude-opus-4-8", 1_000_000, 1_000_000) == 30.0
    assert estimate_text_cost_usd("deepseek/deepseek-v4-pro", 1_000_000, 1_000_000) == 1.305
    assert estimate_text_cost_usd("mimo/mimo-v2.5-pro", 1_000_000, 1_000_000) == 1.305
    assert estimate_text_cost_usd("mimo/mimo-v2.5", 1_000_000, 1_000_000) == pytest.approx(0.435)
    assert estimate_text_cost_usd("openrouter/z-ai/glm-5.2", 1_000_000, 1_000_000) == pytest.approx(2.6)


def test_unknown_model_cost_is_zero_for_guardrail_accounting():
    assert estimate_text_cost_usd("unknown-model", 10_000, 10_000) == 0.0
