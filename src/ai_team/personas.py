from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


DEFAULT_CONFIG_PATH = Path("/config/default")
REPO_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "default"

DEFAULT_ROSTER_IDS = (
    "chair",
    "product",
    "architect",
    "craft",
    "business",
    "legal",
    "skeptic",
)


@dataclass(frozen=True)
class Persona:
    id: str
    display_name: str
    role: str
    model_kind: str
    prompt: str
    model: str = ""
    aliases: tuple[str, ...] = ()
    routing_hints: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    daily_focus: str = ""
    summon_policy: str = ""


@dataclass(frozen=True)
class ConfiguredPersona:
    id: str
    display_name: str = ""
    role: str = ""
    model: str = ""
    model_kind: str = ""
    aliases: tuple[str, ...] = ()
    routing_hints: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    daily_focus: str = ""
    summon_policy: str = ""


@dataclass(frozen=True)
class ChannelProfile:
    key: str
    id: str = ""
    name: str = ""
    kind: str = "workstream"
    workstream: str = ""
    subject: str = ""
    product: str = ""
    topic: str = ""
    purpose: str = ""
    focus: str = ""
    lead_persona_ids: tuple[str, ...] = ()
    connector_specs: tuple[str, ...] = ()
    repo_specs: tuple[str, ...] = ()
    artifact_type_ids: tuple[str, ...] = ()
    uses_live_docs: bool | None = None
    uses_project_docs: bool | None = None
    daily_kickoff: bool = False
    memory_scope: str = "channel"
    manage_slack: bool = True

    @property
    def context_label(self) -> str:
        return self.subject or self.product or self.workstream or self.name or self.key


@dataclass(frozen=True)
class ConnectorConfig:
    id: str
    type: str = ""
    name: str = ""
    description: str = ""
    default_scopes: tuple[str, ...] = ()
    enabled: bool = True


@dataclass(frozen=True)
class ArtifactType:
    id: str
    name: str = ""
    description: str = ""
    owner_persona_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class TeamConfig:
    name: str = "AI Team"
    organization: str = ""
    language: str = "en"
    response_style: str = ""
    chair_persona_id: str = "chair"
    default_roster_ids: tuple[str, ...] = DEFAULT_ROSTER_IDS
    routing_roster_ids: tuple[str, ...] = DEFAULT_ROSTER_IDS
    routing_policy: str = ""
    context_doc_key: str = "product_direction"
    context_doc_title: str = "Project direction"
    identity_doc_key: str = "team_identity"
    identity_doc_title: str = "Team identity and operating model"
    live_doc_titles: dict[str, str] | None = None
    default_channel_id: str = ""
    channels: dict[str, ChannelProfile] | None = None
    connectors: dict[str, ConnectorConfig] | None = None
    artifact_types: dict[str, ArtifactType] | None = None
    personas: dict[str, ConfiguredPersona] | None = None

    def persona_config(self, persona_id: str) -> ConfiguredPersona:
        return (self.personas or {}).get(persona_id, ConfiguredPersona(id=persona_id))

    def channel_profile(self, channel_id: str) -> ChannelProfile | None:
        return (self.channels or {}).get(channel_id)

    def channel_profiles(self) -> list[ChannelProfile]:
        return list((self.channels or {}).values())

    def connector_configs(self) -> list[ConnectorConfig]:
        return list((self.connectors or {}).values())

    def artifact_type_configs(self) -> list[ArtifactType]:
        return list((self.artifact_types or {}).values())


def resolve_config_path(config_path: str | os.PathLike[str] | None = None) -> Path:
    raw = str(config_path or os.environ.get("CONFIG_PATH") or DEFAULT_CONFIG_PATH)
    path = Path(raw).expanduser()
    if path.exists():
        return path
    if path == DEFAULT_CONFIG_PATH and REPO_DEFAULT_CONFIG_PATH.exists():
        return REPO_DEFAULT_CONFIG_PATH
    if not path.is_absolute():
        cwd_path = Path.cwd() / path
        if cwd_path.exists():
            return cwd_path
        repo_path = Path(__file__).resolve().parents[2] / path
        if repo_path.exists():
            return repo_path
    return path


def load_personas(config_path: str | os.PathLike[str] | None = None) -> dict[str, Persona]:
    team_config = load_team_config(config_path)
    personas_dir = resolve_config_path(config_path) / "personas"
    personas: dict[str, Persona] = {}
    for path in sorted(personas_dir.glob("*.md")):
        persona = _load_persona_file(path, team_config)
        personas[persona.id] = persona
    if personas:
        return personas
    raise RuntimeError(f"No persona markdown files found in {personas_dir}")


def load_team_config(config_path: str | os.PathLike[str] | None = None) -> TeamConfig:
    config_dir = resolve_config_path(config_path)
    path = config_dir / "team.yaml"
    if not path.exists():
        return TeamConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise RuntimeError(f"Team config {path} must be a YAML mapping")
    team_data = _dict_value(data, "team")
    docs_data = _dict_value(data, "docs")
    channels_data = _dict_value(data, "channels")
    connectors_data = data.get("connectors")
    artifact_types_data = data.get("artifact_types")
    raw_personas = data.get("personas") or {}
    personas = _parse_configured_personas(raw_personas)
    default_roster = _string_tuple(team_data.get("default_roster")) or DEFAULT_ROSTER_IDS
    routing_roster = _string_tuple(team_data.get("routing_roster")) or tuple(
        [*default_roster, *[persona_id for persona_id, item in personas.items() if item.summon_policy and persona_id not in default_roster]]
    )
    return TeamConfig(
        name=str(team_data.get("name") or "AI Team").strip() or "AI Team",
        organization=str(team_data.get("organization") or "").strip(),
        language=str(team_data.get("language") or "en").strip() or "en",
        response_style=str(team_data.get("response_style") or "").strip(),
        chair_persona_id=str(team_data.get("chair_persona_id") or "chair").strip() or "chair",
        default_roster_ids=default_roster,
        routing_roster_ids=routing_roster,
        routing_policy=str(team_data.get("routing_policy") or data.get("routing_policy") or "").strip(),
        context_doc_key=str(docs_data.get("context_doc_key") or "product_direction").strip() or "product_direction",
        context_doc_title=str(docs_data.get("context_doc_title") or "Project direction").strip() or "Project direction",
        identity_doc_key=str(docs_data.get("identity_doc_key") or "team_identity").strip() or "team_identity",
        identity_doc_title=(
            str(docs_data.get("identity_doc_title") or "Team identity and operating model").strip()
            or "Team identity and operating model"
        ),
        live_doc_titles=_string_map(docs_data.get("titles")),
        default_channel_id=str(channels_data.get("default_channel_id") or "").strip(),
        channels=_parse_channel_profiles(channels_data.get("profiles")),
        connectors=_parse_connector_configs(connectors_data),
        artifact_types=_parse_artifact_types(artifact_types_data),
        personas=personas,
    )


def _load_persona_file(path: Path, team_config: TeamConfig) -> Persona:
    text = path.read_text(encoding="utf-8").strip()
    metadata, prompt = _split_frontmatter(text)
    persona_id = metadata.get("id") or path.stem
    configured = team_config.persona_config(persona_id)
    return Persona(
        id=persona_id,
        display_name=metadata.get("display_name") or configured.display_name or _required_metadata(path, metadata, "display_name"),
        role=metadata.get("role") or configured.role or _required_metadata(path, metadata, "role"),
        model_kind=configured.model_kind or metadata.get("model_kind", "default"),
        prompt=prompt.strip(),
        model=configured.model,
        aliases=configured.aliases,
        routing_hints=configured.routing_hints,
        tools=configured.tools,
        daily_focus=configured.daily_focus,
        summon_policy=configured.summon_policy,
    )


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end == -1:
        return {}, text
    raw_metadata = text[4:end]
    body = text[end + len("\n---") :].lstrip("\n")
    metadata: dict[str, str] = {}
    for raw_line in raw_metadata.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        metadata[key.strip()] = value.strip().strip('"').strip("'")
    return metadata, body


def _required_metadata(path: Path, metadata: dict[str, str], key: str) -> str:
    value = metadata.get(key, "").strip()
    if not value:
        raise RuntimeError(f"Persona file {path} is missing required frontmatter field {key!r}")
    return value


def _parse_configured_personas(raw_personas: Any) -> dict[str, ConfiguredPersona]:
    if isinstance(raw_personas, list):
        items = raw_personas
    elif isinstance(raw_personas, dict):
        items = []
        for persona_id, raw in raw_personas.items():
            if isinstance(raw, dict):
                items.append({"id": persona_id, **raw})
    else:
        items = []
    personas: dict[str, ConfiguredPersona] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        persona_id = str(raw.get("id") or "").strip()
        if not persona_id:
            continue
        personas[persona_id] = ConfiguredPersona(
            id=persona_id,
            display_name=str(raw.get("display_name") or "").strip(),
            role=str(raw.get("role") or "").strip(),
            model=str(raw.get("model") or "").strip(),
            model_kind=str(raw.get("model_kind") or "").strip(),
            aliases=_string_tuple(raw.get("aliases")),
            routing_hints=_string_tuple(raw.get("routing_hints")),
            tools=_string_tuple(raw.get("tools")),
            daily_focus=str(raw.get("daily_focus") or "").strip(),
            summon_policy=str(raw.get("summon_policy") or "").strip(),
        )
    return personas


def _parse_channel_profiles(raw_profiles: Any) -> dict[str, ChannelProfile]:
    if isinstance(raw_profiles, list):
        items = raw_profiles
    elif isinstance(raw_profiles, dict):
        items = []
        for key, raw in raw_profiles.items():
            if isinstance(raw, dict):
                items.append({"key": key, **raw})
    else:
        items = []
    profiles: dict[str, ChannelProfile] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or raw.get("id") or raw.get("name") or "").strip()
        channel_id = str(raw.get("id") or "").strip()
        if not channel_id and key.startswith("C"):
            channel_id = key
        if not key:
            key = channel_id
        if not key:
            continue
        profile = ChannelProfile(
            key=key,
            id=channel_id,
            name=_normalize_slack_channel_name(str(raw.get("name") or "").strip()),
            kind=str(raw.get("kind") or raw.get("type") or "workstream").strip() or "workstream",
            workstream=str(raw.get("workstream") or raw.get("area") or "").strip(),
            subject=str(raw.get("subject") or raw.get("context") or raw.get("product") or "").strip(),
            product=str(raw.get("product") or "").strip(),
            topic=str(raw.get("topic") or "").strip(),
            purpose=str(raw.get("purpose") or "").strip(),
            focus=str(raw.get("focus") or "").strip(),
            lead_persona_ids=_string_tuple(raw.get("lead_personas")),
            connector_specs=_string_tuple(raw.get("connector_scopes") or raw.get("connectors")),
            repo_specs=_string_tuple(raw.get("repo_scopes")),
            artifact_type_ids=_string_tuple(raw.get("artifact_types")),
            uses_live_docs=_optional_bool(raw.get("uses_live_docs")),
            uses_project_docs=_optional_bool(raw.get("uses_project_docs")),
            daily_kickoff=bool(_optional_bool(raw.get("daily_kickoff"))),
            memory_scope=str(raw.get("memory_scope") or "channel").strip() or "channel",
            manage_slack=_optional_bool(raw.get("manage_slack")) is not False,
        )
        profiles[channel_id or key] = profile
    return profiles


def _parse_connector_configs(raw_connectors: Any) -> dict[str, ConnectorConfig]:
    if isinstance(raw_connectors, list):
        items = raw_connectors
    elif isinstance(raw_connectors, dict):
        items = []
        for connector_id, raw in raw_connectors.items():
            if isinstance(raw, dict):
                items.append({"id": connector_id, **raw})
    else:
        items = []
    connectors: dict[str, ConnectorConfig] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        connector_id = str(raw.get("id") or "").strip()
        if not connector_id:
            continue
        connectors[connector_id] = ConnectorConfig(
            id=connector_id,
            type=str(raw.get("type") or connector_id).strip() or connector_id,
            name=str(raw.get("name") or connector_id).strip() or connector_id,
            description=str(raw.get("description") or "").strip(),
            default_scopes=_string_tuple(raw.get("default_scopes") or raw.get("scopes")),
            enabled=_optional_bool(raw.get("enabled")) is not False,
        )
    return connectors


def _parse_artifact_types(raw_artifact_types: Any) -> dict[str, ArtifactType]:
    if isinstance(raw_artifact_types, list):
        items = raw_artifact_types
    elif isinstance(raw_artifact_types, dict):
        items = []
        for artifact_id, raw in raw_artifact_types.items():
            if isinstance(raw, dict):
                items.append({"id": artifact_id, **raw})
    else:
        items = []
    artifacts: dict[str, ArtifactType] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        artifact_id = str(raw.get("id") or "").strip()
        if not artifact_id:
            continue
        artifacts[artifact_id] = ArtifactType(
            id=artifact_id,
            name=str(raw.get("name") or artifact_id).strip() or artifact_id,
            description=str(raw.get("description") or "").strip(),
            owner_persona_ids=_string_tuple(raw.get("owner_personas") or raw.get("owners")),
        )
    return artifacts


def _dict_value(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _string_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(item.strip() for item in value.split(",") if item.strip())
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return ()


def _string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for key, raw in value.items():
        clean_key = str(key or "").strip()
        clean_value = str(raw or "").strip()
        if clean_key and clean_value:
            result[clean_key] = clean_value
    return result


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    clean = str(value).strip().lower()
    if clean in {"1", "true", "yes", "y", "on"}:
        return True
    if clean in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _normalize_slack_channel_name(value: str) -> str:
    return value.strip().lstrip("#").lower().replace(" ", "-")


TEAM_CONFIG: TeamConfig = load_team_config()
PERSONAS: dict[str, Persona] = load_personas()


def persona_for_id(persona_id: str) -> Persona:
    return PERSONAS[persona_id]


def default_roster() -> list[Persona]:
    return [PERSONAS[key] for key in TEAM_CONFIG.default_roster_ids if key in PERSONAS]


def routing_roster() -> list[Persona]:
    return [PERSONAS[key] for key in TEAM_CONFIG.routing_roster_ids if key in PERSONAS]


def persona_mention_aliases() -> dict[str, str]:
    aliases: dict[str, str] = {}
    for persona_id, persona in PERSONAS.items():
        names = {persona_id, persona.display_name.split(" (", 1)[0], *persona.aliases}
        for name in names:
            clean = str(name or "").strip().lower()
            if clean:
                aliases[clean] = persona_id
    return aliases


def on_demand_persona_ids() -> set[str]:
    return {
        persona.id
        for persona in PERSONAS.values()
        if persona.model_kind == "premium"
        or any(marker in persona.summon_policy.lower() for marker in ("explicit", "on-demand", "on_demand", "premium"))
    }
