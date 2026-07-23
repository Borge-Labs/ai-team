from __future__ import annotations

PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    "google/gemini-3.5-flash": {"input": 1.50, "output": 9.00},
    "gemini-3.5-flash": {"input": 1.50, "output": 9.00},
    "google/gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00},
    "gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00},
    "google/gemini-3.1-flash-lite": {"input": 0.275, "output": 1.65},
    "gemini-3.1-flash-lite": {"input": 0.275, "output": 1.65},
    "google/gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "google/gemini-2.5-flash": {"input": 0.30, "output": 2.50},
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
    "google/gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40},
    "gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40},
    "deepseek-ai/deepseek-v3.2-maas": {"input": 0.56, "output": 1.68},
    "deepseek-v3.2-maas": {"input": 0.56, "output": 1.68},
    "openai/gpt-oss-120b-maas": {"input": 0.09, "output": 0.36},
    "gpt-oss-120b-maas": {"input": 0.09, "output": 0.36},
    "qwen/qwen3-next-80b-a3b-instruct-maas": {"input": 0.15, "output": 1.20},
    "qwen3-next-80b-a3b-instruct-maas": {"input": 0.15, "output": 1.20},
    "openai/gpt-5.5": {"input": 5.00, "output": 30.00},
    "gpt-5.5": {"input": 5.00, "output": 30.00},
    "openai/gpt-5.5-pro": {"input": 30.00, "output": 180.00},
    "gpt-5.5-pro": {"input": 30.00, "output": 180.00},
    "openai/gpt-5.4": {"input": 2.50, "output": 15.00},
    "gpt-5.4": {"input": 2.50, "output": 15.00},
    "openai/gpt-5.4-mini": {"input": 0.75, "output": 4.50},
    "gpt-5.4-mini": {"input": 0.75, "output": 4.50},
    "openai/gpt-5.4-nano": {"input": 0.15, "output": 1.20},
    "gpt-5.4-nano": {"input": 0.15, "output": 1.20},
    "anthropic/claude-haiku-4-5": {"input": 1.0, "output": 5.0},
    "claude-haiku-4-5": {"input": 1.0, "output": 5.0},
    "anthropic/claude-sonnet-4-6": {"input": 3.0, "output": 15.0},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0},
    "anthropic/claude-opus-4-8": {"input": 5.0, "output": 25.0},
    "claude-opus-4-8": {"input": 5.0, "output": 25.0},
    "deepseek/deepseek-v4-pro": {"input": 0.435, "output": 0.87},
    "deepseek-v4-pro": {"input": 0.435, "output": 0.87},
    "deepseek/deepseek-v4-flash": {"input": 0.14, "output": 0.28},
    "deepseek-v4-flash": {"input": 0.14, "output": 0.28},
    "mimo/mimo-v2.5-pro": {"input": 0.435, "output": 0.87},
    "xiaomi/mimo-v2.5-pro": {"input": 0.435, "output": 0.87},
    "mimo-v2.5-pro": {"input": 0.435, "output": 0.87},
    "mimo/mimo-v2.5": {"input": 0.145, "output": 0.29},
    "xiaomi/mimo-v2.5": {"input": 0.145, "output": 0.29},
    "mimo-v2.5": {"input": 0.145, "output": 0.29},
    "openrouter/z-ai/glm-5.2": {"input": 0.60, "output": 2.00},
    "z-ai/glm-5.2": {"input": 0.60, "output": 2.00},
    "glm-5.2": {"input": 0.60, "output": 2.00},
}


def estimate_text_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    key = model.strip().lower()
    if "/" in key and key not in PRICING_USD_PER_1M:
        key = key.rsplit("/", 1)[1]
    pricing = PRICING_USD_PER_1M.get(model) or PRICING_USD_PER_1M.get(key)
    if not pricing:
        return 0.0
    return (input_tokens / 1_000_000 * pricing["input"]) + (output_tokens / 1_000_000 * pricing["output"])
