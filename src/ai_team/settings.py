from __future__ import annotations

import os
import re
from datetime import date
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .personas import ChannelProfile, load_team_config, resolve_config_path


DEFAULT_REPOS: list[str] = []


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field("", alias="DATABASE_URL")
    ai_team_run_migrations: bool = Field(True, alias="AI_TEAM_RUN_MIGRATIONS")
    google_cloud_project: str = Field("", alias="GOOGLE_CLOUD_PROJECT")
    vertex_project: str = Field("", alias="VERTEX_PROJECT")
    vertex_location: str = Field("global", alias="VERTEX_LOCATION")
    vertex_skeptic_models: str = Field(
        "deepseek-ai/deepseek-v3.2-maas,openai/gpt-oss-120b-maas,qwen/qwen3-next-80b-a3b-instruct-maas",
        alias="VERTEX_SKEPTIC_MODELS",
    )
    vertex_vision_model: str = Field("google/gemini-3.1-pro-preview", alias="VERTEX_VISION_MODEL")
    vertex_image_model: str = Field("imagen-4.0-generate-001", alias="VERTEX_IMAGE_MODEL")
    vertex_web_search_model: str = Field("google/gemini-2.5-flash", alias="VERTEX_WEB_SEARCH_MODEL")
    openai_api_key: str = Field("", alias="OPENAI_API_KEY")
    anthropic_api_key: str = Field("", alias="ANTHROPIC_API_KEY")
    deepseek_api_key: str = Field("", alias="DEEPSEEK_API_KEY")
    deepseek_base_url: str = Field("https://api.deepseek.com", alias="DEEPSEEK_BASE_URL")
    mimo_api_key: str = Field("", alias="MIMO_API_KEY")
    mimo_base_url: str = Field("https://api.xiaomimimo.com/v1", alias="MIMO_BASE_URL")
    openrouter_api_key: str = Field("", alias="OPENROUTER_API_KEY")
    openrouter_base_url: str = Field("https://openrouter.ai/api/v1", alias="OPENROUTER_BASE_URL")
    ai_team_local_ai_base_url: str = Field("", alias="AI_TEAM_LOCAL_AI_BASE_URL")
    ai_team_local_ai_api_key: str = Field("", alias="AI_TEAM_LOCAL_AI_API_KEY")
    # Egress guard for real Norwegian personal identifiers sent to non-EEA model
    # providers (OpenAI/Anthropic/DeepSeek/MiMo/OpenRouter): redact | block | off.
    ai_team_personal_data_egress: str = Field("redact", alias="AI_TEAM_PERSONAL_DATA_EGRESS")
    config_path: str = Field("/config/default", alias="CONFIG_PATH")

    ai_team_chair_router_model: str = Field("google/gemini-3.1-flash-lite", alias="AI_TEAM_CHAIR_ROUTER_MODEL")
    ai_team_utility_model: str = Field("", alias="AI_TEAM_UTILITY_MODEL")
    ai_team_fallback_models: str = Field("", alias="AI_TEAM_FALLBACK_MODELS")
    ai_team_model_overrides: str = Field("", alias="AI_TEAM_MODEL_OVERRIDES")
    ai_team_chair_model: str = Field("", alias="AI_TEAM_CHAIR_MODEL")
    ai_team_product_model: str = Field("", alias="AI_TEAM_PRODUCT_MODEL")
    ai_team_craft_model: str = Field("", alias="AI_TEAM_CRAFT_MODEL")
    ai_team_editor_model: str = Field("", alias="AI_TEAM_EDITOR_MODEL")
    ai_team_growth_model: str = Field("", alias="AI_TEAM_GROWTH_MODEL")
    ai_team_user_insight_model: str = Field("", alias="AI_TEAM_USER_INSIGHT_MODEL")
    ai_team_design_model: str = Field("", alias="AI_TEAM_DESIGN_MODEL")
    ai_team_frontend_model: str = Field("", alias="AI_TEAM_FRONTEND_MODEL")
    ai_team_sources_model: str = Field("", alias="AI_TEAM_SOURCES_MODEL")
    ai_team_architect_model: str = Field("", alias="AI_TEAM_ARCHITECT_MODEL")
    ai_team_business_model: str = Field("", alias="AI_TEAM_BUSINESS_MODEL")
    ai_team_legal_model: str = Field("", alias="AI_TEAM_LEGAL_MODEL")
    ai_team_skeptic_models: str = Field("", alias="AI_TEAM_SKEPTIC_MODELS")
    ai_team_advisor_model: str = Field("anthropic/claude-opus-4-8", alias="AI_TEAM_ADVISOR_MODEL")
    ai_team_gpt_advisor_model: str = Field("openai/gpt-5.5", alias="AI_TEAM_GPT_ADVISOR_MODEL")
    ai_team_expert_consult_enabled: bool = Field(False, alias="AI_TEAM_EXPERT_CONSULT_ENABLED")
    ai_team_expert_max_per_response: int = Field(1, alias="AI_TEAM_EXPERT_MAX_PER_RESPONSE")
    ai_team_expert_senior_model: str = Field("openai/gpt-5.5", alias="AI_TEAM_EXPERT_SENIOR_MODEL")
    ai_team_expert_frontier_model: str = Field("openai/gpt-5.5", alias="AI_TEAM_EXPERT_FRONTIER_MODEL")
    ai_team_expert_opus_model: str = Field("anthropic/claude-opus-4-8", alias="AI_TEAM_EXPERT_OPUS_MODEL")
    ai_team_expert_legal_model: str = Field("openai/gpt-5.5", alias="AI_TEAM_EXPERT_LEGAL_MODEL")

    slack_signing_secret: str = Field("", alias="SLACK_SIGNING_SECRET")
    slack_bot_token: str = Field("", alias="SLACK_BOT_TOKEN")
    slack_listener_bot_token: str = Field("", alias="SLACK_LISTENER_BOT_TOKEN")
    slack_boardroom_channel_id: str = Field("", alias="SLACK_BOARDROOM_CHANNEL_ID")
    slack_allowed_channel_ids: str = Field("", alias="SLACK_ALLOWED_CHANNEL_IDS")
    slack_project_context_channel_id: str = Field("", alias="SLACK_PROJECT_CONTEXT_CHANNEL_ID")
    ai_team_admin_slack_user_ids: str = Field("", alias="AI_TEAM_ADMIN_SLACK_USER_IDS")
    slack_bot_token_chair: str = Field("", alias="SLACK_BOT_TOKEN_CHAIR")
    slack_bot_token_product: str = Field("", alias="SLACK_BOT_TOKEN_PRODUCT")
    slack_bot_token_craft: str = Field("", alias="SLACK_BOT_TOKEN_CRAFT")
    slack_bot_token_editor: str = Field("", alias="SLACK_BOT_TOKEN_EDITOR")
    slack_bot_token_growth: str = Field("", alias="SLACK_BOT_TOKEN_GROWTH")
    slack_bot_token_user_insight: str = Field("", alias="SLACK_BOT_TOKEN_USER_INSIGHT")
    slack_bot_token_design: str = Field("", alias="SLACK_BOT_TOKEN_DESIGN")
    slack_bot_token_frontend: str = Field("", alias="SLACK_BOT_TOKEN_FRONTEND")
    slack_bot_token_sources: str = Field("", alias="SLACK_BOT_TOKEN_SOURCES")
    slack_bot_token_architect: str = Field("", alias="SLACK_BOT_TOKEN_ARCHITECT")
    slack_bot_token_business: str = Field("", alias="SLACK_BOT_TOKEN_BUSINESS")
    slack_bot_token_legal: str = Field("", alias="SLACK_BOT_TOKEN_LEGAL")
    slack_bot_token_skeptic: str = Field("", alias="SLACK_BOT_TOKEN_SKEPTIC")
    slack_bot_token_gpt_advisor: str = Field("", alias="SLACK_BOT_TOKEN_GPT_ADVISOR")
    slack_persona_token_envs: str = Field("", alias="SLACK_PERSONA_TOKEN_ENVS")

    ai_team_gcs_bucket: str = Field("", alias="AI_TEAM_GCS_BUCKET")
    ai_team_artifact_dir: str = Field("", alias="AI_TEAM_ARTIFACT_DIR")
    ai_team_artifact_base_url: str = Field("", alias="AI_TEAM_ARTIFACT_BASE_URL")
    ai_team_internal_token: str = Field("", alias="AI_TEAM_INTERNAL_TOKEN")
    ai_dev_team_base_url: str = Field("", alias="AI_DEV_TEAM_BASE_URL")
    ai_dev_team_internal_token: str = Field("", alias="AI_DEV_TEAM_INTERNAL_TOKEN")
    ai_dev_team_web_url: str = Field("", alias="AI_DEV_TEAM_WEB_URL")
    ai_dev_team_repo_channel_scopes: str = Field("", alias="AI_DEV_TEAM_REPO_CHANNEL_SCOPES")
    ai_team_timezone: str = Field("UTC", alias="AI_TEAM_TIMEZONE")
    ai_team_daily_budget_usd: float = Field(3.0, alias="AI_TEAM_DAILY_BUDGET_USD")
    ai_team_daily_budget_override_usd: float = Field(0.0, alias="AI_TEAM_DAILY_BUDGET_OVERRIDE_USD")
    ai_team_daily_budget_override_date: str = Field("", alias="AI_TEAM_DAILY_BUDGET_OVERRIDE_DATE")
    ai_team_image_estimated_cost_usd: float = Field(0.05, ge=0, alias="AI_TEAM_IMAGE_ESTIMATED_COST_USD")
    ai_team_max_personas_per_event: int = Field(5, alias="AI_TEAM_MAX_PERSONAS_PER_EVENT")
    ai_team_context_pack_path: str = Field("", alias="AI_TEAM_CONTEXT_PACK_PATH")
    # Coordinated rounds run an opening -> deliberation -> synthesis loop so the
    # final answer is genuinely reconciled instead of stitched from blind notes.
    ai_team_deliberation_enabled: bool = Field(True, alias="AI_TEAM_DELIBERATION_ENABLED")
    # Open loops: the team tracks commitments/decisions/next steps/open questions
    # and follows up on them across summons (daily kickoff + on request).
    ai_team_open_loops_enabled: bool = Field(True, alias="AI_TEAM_OPEN_LOOPS_ENABLED")
    ai_team_open_loops_context_limit: int = Field(8, alias="AI_TEAM_OPEN_LOOPS_CONTEXT_LIMIT")
    # Casting feedback: after multi-person rounds, score each teammate's contribution
    # and feed the aggregate back into the chair router as a soft prior, so casting
    # improves on this channel's questions over time.
    ai_team_casting_feedback_enabled: bool = Field(False, alias="AI_TEAM_CASTING_FEEDBACK_ENABLED")
    # How browser screenshots are shown in Slack: "summary" posts one tile per
    # viewport (keeps threads short, still visual), "inline" posts every captured
    # tile (verbose), "off" hides them and just notes the capture. All modes still
    # analyze every tile. The model's vision analysis is unaffected.
    ai_team_screenshot_display: str = Field("summary", alias="AI_TEAM_SCREENSHOT_DISPLAY")
    ai_team_memory_curator_enabled: bool = Field(False, alias="AI_TEAM_MEMORY_CURATOR_ENABLED")
    ai_team_memory_curator_min_confidence: float = Field(0.72, alias="AI_TEAM_MEMORY_CURATOR_MIN_CONFIDENCE")
    ai_team_memory_curator_post_confirmations: bool = Field(True, alias="AI_TEAM_MEMORY_CURATOR_POST_CONFIRMATIONS")
    ai_team_thread_context_limit: int = Field(80, alias="AI_TEAM_THREAD_CONTEXT_LIMIT")
    ai_team_recent_channel_context_days: int = Field(2, alias="AI_TEAM_RECENT_CHANNEL_CONTEXT_DAYS")
    ai_team_recent_channel_context_limit: int = Field(48, alias="AI_TEAM_RECENT_CHANNEL_CONTEXT_LIMIT")
    ai_team_channel_recall_search_limit: int = Field(24, alias="AI_TEAM_CHANNEL_RECALL_SEARCH_LIMIT")
    ai_team_previous_thread_recall_days: int = Field(14, alias="AI_TEAM_PREVIOUS_THREAD_RECALL_DAYS")
    ai_team_previous_thread_recall_limit: int = Field(3, alias="AI_TEAM_PREVIOUS_THREAD_RECALL_LIMIT")
    ai_team_previous_thread_recall_messages_per_thread: int = Field(
        18,
        alias="AI_TEAM_PREVIOUS_THREAD_RECALL_MESSAGES_PER_THREAD",
    )
    ai_team_router_thread_context_limit: int = Field(80, alias="AI_TEAM_ROUTER_THREAD_CONTEXT_LIMIT")
    ai_team_router_recent_channel_context_limit: int = Field(24, alias="AI_TEAM_ROUTER_RECENT_CHANNEL_CONTEXT_LIMIT")
    ai_team_router_repo_context_limit: int = Field(8, alias="AI_TEAM_ROUTER_REPO_CONTEXT_LIMIT")
    ai_team_persona_thread_context_limit: int = Field(80, alias="AI_TEAM_PERSONA_THREAD_CONTEXT_LIMIT")
    ai_team_persona_recent_channel_context_limit: int = Field(24, alias="AI_TEAM_PERSONA_RECENT_CHANNEL_CONTEXT_LIMIT")
    ai_team_persona_repo_context_limit: int = Field(8, alias="AI_TEAM_PERSONA_REPO_CONTEXT_LIMIT")
    ai_team_chair_thread_context_limit: int = Field(24, alias="AI_TEAM_CHAIR_THREAD_CONTEXT_LIMIT")
    ai_team_chair_recent_channel_context_limit: int = Field(12, alias="AI_TEAM_CHAIR_RECENT_CHANNEL_CONTEXT_LIMIT")
    ai_team_chair_repo_context_limit: int = Field(3, alias="AI_TEAM_CHAIR_REPO_CONTEXT_LIMIT")
    ai_team_memory_context_limit: int = Field(12, alias="AI_TEAM_MEMORY_CONTEXT_LIMIT")
    ai_team_web_search_enabled: bool = Field(False, alias="AI_TEAM_WEB_SEARCH_ENABLED")
    ai_team_web_research_gateway_url: str = Field("", alias="AI_TEAM_WEB_RESEARCH_GATEWAY_URL")
    ai_team_web_capture_enabled: bool = Field(False, alias="AI_TEAM_WEB_CAPTURE_ENABLED")
    ai_team_web_capture_timeout_ms: int = Field(45_000, alias="AI_TEAM_WEB_CAPTURE_TIMEOUT_MS")
    ai_team_max_image_bytes: int = Field(10_000_000, alias="AI_TEAM_MAX_IMAGE_BYTES")
    ai_team_vision_model: str = Field("", alias="AI_TEAM_VISION_MODEL")
    ai_team_vision_fallback_model: str = Field("google/gemini-3.5-flash", alias="AI_TEAM_VISION_FALLBACK_MODEL")
    ai_team_image_generation_enabled: bool = Field(False, alias="AI_TEAM_IMAGE_GENERATION_ENABLED")
    ai_team_image_model: str = Field("", alias="AI_TEAM_IMAGE_MODEL")
    ai_team_automations_enabled: bool = Field(False, alias="AI_TEAM_AUTOMATIONS_ENABLED")
    ai_team_automation_timezone: str = Field("UTC", alias="AI_TEAM_AUTOMATION_TIMEZONE")
    ai_team_automation_min_interval_minutes: int = Field(5, alias="AI_TEAM_AUTOMATION_MIN_INTERVAL_MINUTES")
    ai_team_automation_max_due_per_tick: int = Field(5, alias="AI_TEAM_AUTOMATION_MAX_DUE_PER_TICK")
    ai_team_embedding_base_url: str = Field("", alias="AI_TEAM_EMBEDDING_BASE_URL")
    ai_team_embedding_api_key: str = Field("", alias="AI_TEAM_EMBEDDING_API_KEY")
    ai_team_embedding_model: str = Field("", alias="AI_TEAM_EMBEDDING_MODEL")
    ai_team_embedding_vector_dimensions: int = Field(0, alias="AI_TEAM_EMBEDDING_VECTOR_DIMENSIONS")

    github_app_id: str = Field("", alias="GITHUB_APP_ID")
    github_app_private_key_pem: str = Field("", alias="GITHUB_APP_PRIVATE_KEY_PEM")
    github_app_installation_id: str = Field("", alias="GITHUB_APP_INSTALLATION_ID")
    github_additional_apps: str = Field("", alias="GITHUB_ADDITIONAL_APPS")
    github_repos: str = Field(",".join(DEFAULT_REPOS), alias="GITHUB_REPOS")
    github_repo_channel_scopes: str = Field("", alias="GITHUB_REPO_CHANNEL_SCOPES")
    github_markdown_update_targets: str = Field("", alias="GITHUB_MARKDOWN_UPDATE_TARGETS")

    log_level: str = Field("INFO", alias="LOG_LEVEL")

    @property
    def project_id(self) -> str:
        return self.vertex_project or self.google_cloud_project

    @property
    def vision_model(self) -> str:
        return self.ai_team_vision_model.strip() or self.vertex_vision_model

    @property
    def utility_model(self) -> str:
        return self.ai_team_utility_model.strip() or self.ai_team_chair_router_model.strip()

    @property
    def fallback_model_list(self) -> list[str]:
        return [item.strip() for item in self.ai_team_fallback_models.split(",") if item.strip()]

    @property
    def vision_fallback_model(self) -> str:
        return self.ai_team_vision_fallback_model.strip()

    @property
    def image_generation_model(self) -> str:
        return self.ai_team_image_model.strip() or self.vertex_image_model

    @property
    def skeptic_model_list(self) -> list[str]:
        models = self.ai_team_skeptic_models or self.vertex_skeptic_models
        return [item.strip() for item in models.split(",") if item.strip()]

    def model_override_for_persona(self, persona_id: str) -> str:
        generic_override = _assignment_map(self.ai_team_model_overrides).get(persona_id, "")
        if generic_override:
            return generic_override
        return {
            "chair": self.ai_team_chair_model,
            "product": self.ai_team_product_model,
            "craft": self.ai_team_craft_model,
            "editor": self.ai_team_editor_model,
            "growth": self.ai_team_growth_model,
            "user_insight": self.ai_team_user_insight_model,
            "design": self.ai_team_design_model,
            "frontend": self.ai_team_frontend_model,
            "sources": self.ai_team_sources_model,
            "architect": self.ai_team_architect_model,
            "business": self.ai_team_business_model,
            "legal": self.ai_team_legal_model,
            "advisor": self.ai_team_advisor_model,
            "gpt_advisor": self.ai_team_gpt_advisor_model,
        }.get(persona_id, "").strip()

    @property
    def repo_list(self) -> list[str]:
        return [item.strip() for item in self.github_repos.split(",") if item.strip()]

    def team_config(self):
        return load_team_config(self.config_path)

    def channel_profile_for(self, channel_id: str) -> ChannelProfile | None:
        return self.team_config().channel_profile(channel_id.strip())

    def configured_channel_profiles(self) -> list[ChannelProfile]:
        return self.team_config().channel_profiles()

    def repo_specs_for_channel(self, channel_id: str) -> list[str]:
        channel_scopes = _channel_assignment_map(self.github_repo_channel_scopes)
        clean_channel_id = channel_id.strip()
        if clean_channel_id in channel_scopes:
            return channel_scopes[clean_channel_id]
        profile = self.channel_profile_for(channel_id)
        if profile:
            scoped = _github_specs_from_connector_specs(profile.connector_specs)
            if scoped:
                return scoped
        if profile and profile.repo_specs:
            return list(profile.repo_specs)
        if profile and profile.connector_specs:
            # An explicit connector list is authoritative. A profile that omits
            # GitHub must not inherit the deployment-wide repository scope. An
            # explicit environment per-channel scope above remains an operator
            # override for legacy deployments.
            return []
        return self.repo_list

    def ai_dev_team_repo_specs_for_channel(self, channel_id: str) -> list[str]:
        """Exact repositories a persona may send to AI Dev Team in a channel.

        This action allowlist is deliberately independent from GitHub read/index
        scopes. Wildcards and malformed values are ignored rather than widened.
        """
        channel_scopes = _channel_assignment_map(self.ai_dev_team_repo_channel_scopes)
        return [
            spec
            for spec in channel_scopes.get(channel_id.strip(), [])
            if _is_exact_github_repository(spec)
        ]

    def is_ai_dev_team_repo_allowed(self, channel_id: str, repository: str) -> bool:
        clean = repository.strip().casefold()
        if not _is_exact_github_repository(repository):
            return False
        return clean in {spec.casefold() for spec in self.ai_dev_team_repo_specs_for_channel(channel_id)}

    @property
    def slack_allowed_channel_list(self) -> list[str]:
        channels = [item.strip() for item in self.slack_allowed_channel_ids.split(",") if item.strip()]
        configured_channels = [profile.id for profile in self.configured_channel_profiles() if profile.id]
        channels = [*channels, *[channel for channel in configured_channels if channel not in channels]]
        boardroom = self.slack_boardroom_channel_id.strip()
        if boardroom and boardroom not in channels:
            channels.append(boardroom)
        if channels:
            return channels
        return [boardroom] if boardroom else []

    @property
    def primary_slack_channel_id(self) -> str:
        configured_default = self.team_config().default_channel_id.strip()
        if configured_default:
            return configured_default
        boardroom = self.slack_boardroom_channel_id.strip()
        if boardroom:
            return boardroom
        channels = self.slack_allowed_channel_list
        return channels[0] if channels else ""

    def is_slack_channel_allowed(self, channel_id: str) -> bool:
        allowed = set(self.slack_allowed_channel_list)
        return bool(allowed and channel_id in allowed)

    def is_slack_admin_user(self, user_id: str | None) -> bool:
        clean_user_id = (user_id or "").strip()
        if not clean_user_id:
            return False
        return clean_user_id in {item.strip() for item in self.ai_team_admin_slack_user_ids.split(",") if item.strip()}

    @property
    def project_context_channel_id(self) -> str:
        configured = self.slack_project_context_channel_id.strip()
        return configured or self.primary_slack_channel_id

    def uses_project_context_docs(self, channel_id: str) -> bool:
        profile = self.channel_profile_for(channel_id)
        if profile and profile.uses_live_docs is not None:
            return profile.uses_live_docs
        if profile and profile.uses_project_docs is not None:
            return profile.uses_project_docs
        project_channel = self.project_context_channel_id
        return bool(project_channel and channel_id == project_channel)

    def effective_daily_budget_usd(self, today: date | None = None) -> float:
        override_date = self.ai_team_daily_budget_override_date.strip()
        if self.ai_team_daily_budget_override_usd > 0 and override_date:
            current_date = today or date.today()
            if override_date == current_date.isoformat():
                return self.ai_team_daily_budget_override_usd
        return self.ai_team_daily_budget_usd

    @property
    def markdown_update_targets(self) -> dict[str, tuple[str, str]]:
        targets: dict[str, tuple[str, str]] = {}
        for item in self.github_markdown_update_targets.split(","):
            if "=" not in item or ":" not in item:
                continue
            key, location = item.split("=", 1)
            repo, path = location.split(":", 1)
            clean_key = key.strip().lower()
            clean_repo = repo.strip()
            clean_path = path.strip().lstrip("/")
            if clean_key and clean_repo and clean_path.endswith(".md"):
                targets[clean_key] = (clean_repo, clean_path)
        return targets

    @property
    def additional_github_app_configs(self) -> list[dict[str, str]]:
        configs: list[dict[str, str]] = []
        for item in self.github_additional_apps.split(","):
            raw = item.strip()
            if not raw or "=" not in raw:
                continue
            owner, rest = raw.split("=", 1)
            parts = [part.strip() for part in rest.split(":")]
            if len(parts) != 3:
                continue
            app_id, installation_id, private_key_env = parts
            private_key = self._github_private_key_from_env_name(private_key_env)
            if owner.strip() and app_id and installation_id and private_key:
                configs.append(
                    {
                        "owner": owner.strip(),
                        "app_id": app_id,
                        "installation_id": installation_id,
                        "private_key_pem": private_key,
                    }
                )
        return configs

    def _github_private_key_from_env_name(self, env_name: str) -> str:
        clean = env_name.strip()
        attr_name = clean.lower()
        private_key = str(getattr(self, attr_name, "") or "")
        return private_key or os.environ.get(clean, "")

    @property
    def persona_tokens(self) -> dict[str, str]:
        tokens = {
            "chair": self.slack_bot_token_chair,
            "product": self.slack_bot_token_product,
            "craft": self.slack_bot_token_craft,
            "editor": self.slack_bot_token_editor,
            "growth": self.slack_bot_token_growth,
            "user_insight": self.slack_bot_token_user_insight,
            "design": self.slack_bot_token_design,
            "frontend": self.slack_bot_token_frontend,
            "sources": self.slack_bot_token_sources,
            "architect": self.slack_bot_token_architect,
            "business": self.slack_bot_token_business,
            "legal": self.slack_bot_token_legal,
            "skeptic": self.slack_bot_token_skeptic,
            "gpt_advisor": self.slack_bot_token_gpt_advisor,
        }
        for persona_id, env_name in _assignment_map(self.slack_persona_token_envs).items():
            value = os.environ.get(env_name, "")
            if value:
                tokens[persona_id] = value
        return tokens

    def context_pack(self) -> str:
        configured_path = self.ai_team_context_pack_path.strip()
        path = Path(configured_path) if configured_path else resolve_config_path(self.config_path) / "context-pack.md"
        if not path.is_absolute():
            path = Path.cwd() / path
        try:
            return path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def _assignment_map(raw: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in raw.split(","):
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        clean_key = key.strip()
        clean_value = value.strip()
        if clean_key and clean_value:
            values[clean_key] = clean_value
    return values


def _github_specs_from_connector_specs(specs: tuple[str, ...]) -> list[str]:
    github_specs: list[str] = []
    for spec in specs:
        clean = spec.strip()
        if not clean:
            continue
        if clean.lower().startswith("github:"):
            github_spec = clean.split(":", 1)[1].strip()
            if github_spec:
                github_specs.append(github_spec)
    return github_specs


def _channel_assignment_map(raw: str) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for item in raw.split(";"):
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        channel_id = key.strip()
        specs = [part.strip() for part in value.split("|") if part.strip()]
        if channel_id:
            values[channel_id] = specs
    return values


def _is_exact_github_repository(value: str) -> bool:
    clean = value.strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", clean) is None:
        return False
    owner, repo = clean.split("/", 1)
    return owner not in {".", ".."} and repo not in {".", ".."}
