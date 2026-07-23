from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx

from .artifacts import ArtifactStore
from .automations import (
    AutomationDraft,
    automation_control_text,
    automation_created_text,
    automation_due_prompt,
    next_run_after,
    observe_urls,
    parse_automation_control,
)
from .browser_capture import CapturedScreenshot, capture_url_screenshots, validate_public_url
from .bounded_http import bounded_public_get
from .context import build_context, format_channel_messages, format_previous_threads
from .db import AutomationRecord, Database, StoredMessage, VisualArtifactRecord
from .dev_team import (
    AiDevTeamClient,
    AiDevTeamError,
    approval_id_from_creation_response,
    encode_dev_team_action_value,
    parse_dev_team_intent,
    pending_job_approval_id,
)
from .github_context import (
    GitHubAppClient,
    GitHubAppRuntime,
    RepoFile,
    chunk_file,
    github_runtime_for_repo,
    refresh_repo_context,
)
from .model_pricing import estimate_text_cost_usd
from .personas import PERSONAS, TEAM_CONFIG, Persona, default_roster, on_demand_persona_ids, persona_mention_aliases, routing_roster
from .settings import Settings
from .slack_client import SlackClient
from .vertex import ModelResponse, VertexClient, WebResearchResponse, WebResearchSource


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeBudgetPreflight:
    local_day: date
    timezone_name: str
    estimated_usage_usd: float
    limit_usd: float

    @property
    def allowed(self) -> bool:
        return self.estimated_usage_usd < self.limit_usd


class DevTeamChannelScopeError(AiDevTeamError):
    """A not-found or cross-channel job, intentionally indistinguishable to callers."""


class EffectContext(str, Enum):
    """Execution provenance used to enforce side-effect policy in code.

    Scheduler-generated messages are intentionally limited to producing their
    Slack report and normal run/usage bookkeeping. They must not inherit the
    action surface of an interactive human Slack message.
    """

    HUMAN_INTERACTIVE = "human_interactive"
    SCHEDULER_NOTIFY_ONLY = "scheduler_notify_only"

PERSONA_RESPONSE_MAX_TOKENS = 3200
PERSONA_CONTINUATION_MAX_TOKENS = 1800
PERSONA_REWRITE_MAX_TOKENS = 1200
EXPERT_CONSULT_MAX_TOKENS = 1200
CHAIR_ROUTER_MAX_TOKENS = 1800
CHAIR_ROUTER_RETRY_MAX_TOKENS = 1800
PERSONA_TOOL_RESULT_MAX_CHARS = 6500
MAX_PERSONA_TOOL_CALLS_PER_RESPONSE = 3
DEV_TEAM_TERMINAL_STATUSES = {"completed", "failed", "aborted", "cancelled", "denied"}
DEV_TEAM_STATUS_WATCH_MAX_POSTS = 72
DEV_TEAM_COMPLETION_REPORT_CONTEXT_CHARS = 18_000
DEV_TEAM_COMPLETION_REPORT_MAX_TOKENS = 2_200
DEV_TEAM_SLACK_REPORT_CHUNK_CHARS = 3_000
DEV_TEAM_LIST_CANDIDATE_LIMIT = 25
DEV_TEAM_LIST_VISIBLE_LIMIT = 5
DEV_TEAM_CHANNEL_UNAVAILABLE = "AI Dev Team job is not available in this Slack channel."
DEV_TEAM_ORIGIN_EVENT_TYPES = {"ai_team.job", "session.promoted"}
DEV_TEAM_PROGRESS_EVENT_TYPES = {
    "workflow.profile.selected",
    "job.mode.selected",
    "workspace.prepared",
    "planning.tandem.started",
    "planning.tandem.reviewed",
    "planning.gate.status",
    "planning.gate.skipped",
    "delegation.requested",
    "subagent.started",
    "subagent.completed",
    "subagent.failed",
    "tandem_build.started",
    "tandem_build.completed",
    "tandem_build.failed",
    "review.scout.started",
    "review.scout.completed",
    "review.tandem.status",
    "review.status",
    "review.synthesis.completed",
    "review.gate.status",
    "review.gate.skipped",
    "step.start",
    "step.completed",
    "step.failed",
    "mcp.tool.started",
    "mcp.tool.completed",
    "mcp.tool.failed",
    "pipeline.metrics",
    "workspace.diff",
    "github.pull_request",
    "github.publish.skipped",
    "github.publish.failed",
    "pipeline.completed",
    "pipeline.failed",
    "pipeline.aborted",
}
TRUNCATED_ENDING_RE = re.compile(
    r"(?:[,;:]\s*|[--]\s*|"
    r"\b(?:and|or|but|that|as|for|to|with|of|in|on|about|when|if|because|from|the|a|an)\s*)$",
    re.IGNORECASE,
)
SLACK_EMOJI_ALIAS_END_RE = re.compile(r":[a-z0-9_+-]+:\s*$", re.IGNORECASE)

PERSONA_MENTION_ALIASES = persona_mention_aliases()
ON_DEMAND_ADVISOR_IDS = on_demand_persona_ids()
_NON_CHAIR_PERSONA_NAMES_RE = "|".join(
    re.escape(persona.display_name.split(" (", 1)[0])
    for persona in PERSONAS.values()
    if persona.id != "chair"
)
CHAIR_TEAMMATE_SECTION_RE = re.compile(
    rf"(?im)(?:^|[\n\r]|[*_`>])\s*(?:{_NON_CHAIR_PERSONA_NAMES_RE})(?:\s*\([^)]+\))?\s*[:：]"
)
CHAIR_DELEGATION_PAYLOAD_RE = re.compile(
    r'(?is)\{\s*"?(?:teammates|persona_ids|delegate_prompts)"?\s*:|'
    r'"(?:use_web_search|use_browser_capture|use_github_live_read|suggest_image_generation)"\s*:|'
    r"\bdelegate_to_team\s*\("
)

DOC_UPDATE_RE = re.compile(
    r"\b("
    r"remember|update (the )?(team )?(context|direction|memory)|direction changed|new direction"
    r")\b",
    re.I,
)
REPO_MARKDOWN_UPDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(update|edit|commit|write|save|sync)(?![A-Za-z0-9_./-])[\s\S]{0,220}"
    r"\b(repo|github|markdown|md file|\.md|docs/|roadmap|readme|agents\.md|product\.md|design\.md|document|documentation)\b",
    re.I,
)
REPO_MARKDOWN_ACTION_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?P<verb>update|edit|commit|write|save|sync)(?![A-Za-z0-9_./-])",
    re.I,
)
REPO_MARKDOWN_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don['’]?t|never|must\s+not|mustn['’]?t|should\s+not|shouldn['’]?t|"
    r"can(?:not|['’]t)|could\s+not|couldn['’]?t|would\s+not|wouldn['’]?t|avoid|no|not|"
    r"ikke|aldri|unngå)\b",
    re.I,
)
REPO_MARKDOWN_CLAUSE_BOUNDARY_RE = re.compile(
    r"[.!?;]",
    re.I,
)
REPO_MARKDOWN_AFFIRMATIVE_PREFIX_RE = re.compile(
    r"(?:please|kindly)|"
    r"(?:instead|rather)|"
    r"(?:can|could|would|will)\s+you(?:\s+(?:please|kindly))?|"
    r"i\s+(?:want|need)\s+you\s+to|"
    r"i(?:['’]d|\s+would)\s+like\s+you\s+to|"
    r"(?:please\s+)?go\s+ahead\s+and|"
    r"let(?:['’]s|\s+us)",
    re.I,
)
REPO_MARKDOWN_CONFIRMATION_RE = re.compile(r"(?:^|\s)CONFIRM\s+GITHUB\s+WRITE\s*$", re.I)
REPO_MARKDOWN_CANCELLATION_RE = re.compile(
    r"\b(?:do\s+not|don['’]?t|no|nope|stop|cancel|never\s*mind|nevermind|"
    r"forget(?:\s+(?:it|that))?|scratch(?:\s+(?:it|that))?|abort(?:\s+(?:it|that))?|"
    r"wait\s*,?\s*no|ikke|nei|stopp|avbryt|glem\s+det)\b",
    re.I,
)
IMAGE_DRAFT_RE = re.compile(
    r"\b(?:create|generate|make|draw|draft|sketch|mock up|lag|lage|generer|tegn|skisser)\b"
    r"[\s\S]{0,90}\b(?:image|picture|illustration|visual draft|mockup|ad creative|bilde|illustrasjon|"
    r"visuelt utkast|annonse|skisse)\b|"
    r"\b(?:image|picture|illustration|visual draft|mockup|ad creative|bilde|illustrasjon|visuelt utkast|annonse|skisse)\b"
    r"[\s\S]{0,90}\b(?:create|generate|make|draw|draft|sketch|lag|lage|generer|tegn|skisser)\b",
    re.I,
)
URL_RE = re.compile(r"https?://[^\s<>()>]+", re.I)
BARE_URL_RE = re.compile(
    r"(?<![@/\w.-])"
    r"((?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
    r"(?:/[^\s<>()]*)?)",
    re.I,
)
PUBLIC_BARE_URL_TLDS = {
    "ai",
    "app",
    "co",
    "com",
    "dev",
    "dk",
    "edu",
    "eu",
    "fi",
    "gov",
    "io",
    "net",
    "no",
    "org",
    "se",
}
MAX_DIRECT_URL_READS = 3
MAX_DIRECT_URL_CHARS = 7000
MAX_GITHUB_LIVE_REFS = 3
MAX_GITHUB_LIVE_FILE_CHARS = 9000
LEGAL_RE = re.compile(
    r"\b("
    r"legal|lawyer|privacy policy|data protection|gdpr|dpa|terms|compliance|contract|liability|consent|"
    r"data processing|processor|controller|data minimization|marketing law|official status"
    r")\b",
    re.I,
)
UI_REVIEW_RE = re.compile(
    r"\b("
    r"ui|ux|frontend|front-end|website|site|webpage|page|homepage|landing|layout|accessibility|"
    r"mobile|desktop|responsive|visual design|design review|conversion|mockup|screenshot"
    r")\b",
    re.I,
)
FRONTEND_ENGINEERING_RE = re.compile(
    r"\b("
    r"jonas|frontend|front-end|ui[-\s]?engineer|css|tailwind|astro|react|"
    r"component|components|stylesheet|breakpoint|breakpoints|responsive rules|"
    r"navigation|nav|header|menu|meny|hamburger|drawer|områdevelger|area selector|context selector|"
    r"profile dropdown|mobile drawer|mobile nav|desktop nav|responsive nav|"
    r"code change|frontend[-\s]?code|ui[-\s]?code|codex[-\s]?prompt|codex prompt|"
    r"frontend[-\s]?implementation|ui[-\s]?implementation|design implementation|visual bug|layout bug"
    r")\b",
    re.I,
)
DESIGN_ROLE_RE = re.compile(
    r"\b("
    r"maja|designer|design critic|design lead|ux[-\s]?person|ux[-\s]?guy|visual critic|visual review"
    r")\b",
    re.I,
)
FRONTEND_ROLE_RE = re.compile(
    r"\b("
    r"jonas|frontend[-\s]?person|frontend[-\s]?guy|ui[-\s]?person|ui[-\s]?guy|ui[-\s]?engineer"
    r")\b",
    re.I,
)
EDITOR_RE = re.compile(
    r"\b("
    r"oda|editor|editorial|content quality|language|text|copy audit|explanation|article|angle|"
    r"neutral|impartial|bias|source use|fact[-\s]?check|misleading|precise wording"
    r")\b",
    re.I,
)
SOURCE_RE = re.compile(
    r"\b("
    r"eirik|source owner|source|sources|data source|rag|corpus|scraper|ingest|ingestion|index|"
    r"embedding|public_read_allowed|corpus freshness|freshness|traceability|citation|evidence base|data quality|"
    r"schedule|schedules|service alert|alerts|gtfs|realtime|open data|api"
    r")\b",
    re.I,
)
USER_INSIGHT_RE = re.compile(
    r"\b("
    r"sara|user insight|user research|citizen|citizens|ordinary users|target group|user journey|"
    r"onboarding|understandable|understands|motivation|trust|friction|beginner"
    r")\b",
    re.I,
)
BUSINESS_RE = re.compile(
    r"\b("
    r"emil|business|business model|revenue|income|pricing|package|packaging|subscription|payment|"
    r"willingness to pay|mrr|arr|cac|ltv|margin|runway|burn|cost|budget|expensive|cheap|profitable|sustainable"
    r")\b",
    re.I,
)
ARCHITECT_RE = re.compile(
    r"\b("
    r"sindre|technical architect|architecture|api|infra|infrastructure|code|deploy|deployment|database|db|"
    r"slack|vertex|pipeline|backfill|schema|migration"
    r")\b",
    re.I,
)
AI_DEV_TEAM_ROUTING_RE = re.compile(
    r"(?:\b(?:ai[-_\s\u2010-\u2015\u2212]?dev[-_\s\u2010-\u2015\u2212]?team|dev[-_\s\u2010-\u2015\u2212]?team|"
    r"coding[-_\s\u2010-\u2015\u2212]?agent)\b|"
    r"\b(?:promote|promoter|promotere|promoterer|promoteres)\b.{0,80}\b(?:build|full|bygg|bygging|byggjobb)\b|"
    r"\b(?:build|bygg|implementer)\b.{0,60}\b(?:planen|the plan|this plan)\b)",
    re.I,
)
ADVISOR_RE = re.compile(
    r"\b("
    r"rakel|senior advisor|senior second opinion|heavy review|extra judgement|opus|consultant|strategic advisor"
    r")\b",
    re.I,
)
GPT_ADVISOR_RE = re.compile(
    r"\b("
    r"vilde|gpt[-\s]?pro|gpt\s*5(?:\.5)?\s*pro|gpt[-\s]?5(?:\.5)?[-\s]?pro|frontier[-\s]?review|"
    r"frontier review|openai[-\s]?pro|openai senior"
    r")\b",
    re.I,
)
ROUND_TABLE_RE = re.compile(
    r"\b("
    r"introduce|team role|team roles|round[-\s]?table|whole team|everyone together|everyone answer|full roster"
    r")\b",
    re.I,
)
LIGHTWEIGHT_CHAIR_ONLY_RE = re.compile(
    r"^\s*(?:"
    r"ok|okay|yes|no|thanks|thx|nice|cool|lol|haha|sounds good|:\+1:"
    r")(?:[.!?]*)\s*$",
    re.I,
)
TEAM_ROSTER_REQUEST_RE = re.compile(
    r"\b("
    r"team roster|roster|who can i tag|who should i tag|who is on the team|which teammates|"
    r"team members and models|their models"
    r")\b",
    re.I,
)
NYNORSK_STRONG_RE = re.compile(
    r"\b(?:eg|ikkje|kva|korleis|kvifor|dykk|frå|vert|vart|vore|vere)\b",
    re.I,
)
NYNORSK_WEAK_RE = re.compile(
    r"\b(?:noko|nokon|berre|gjer|meiner|mogleg|naudsynt|døme|tilrå|tilråding|røynsle)\b",
    re.I,
)
ENGLISH_DAILY_KICKOFF_RE = re.compile(
    r"\b(?:daily kickoff|today|takes the round|give one concrete|configured project|configured workspace|chair focus)\b",
    re.I,
)
PROVIDER_REFUSAL_RE = re.compile(
    r"\brequest (?:was|has been)?\s*rejected\b[\s\S]{0,120}\b(?:high[-\s]?risk|risk)\b|"
    r"\bconsidered high[-\s]?risk\b|"
    r"\bblocked by (?:the )?(?:provider|safety|policy)\b",
    re.I,
)
WEEKDAY_NAMES_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
WEEKDAY_NAMES_NB = ("mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag")
WEEKDAY_NAME_ALIASES = {
    0: ("monday", "mandag"),
    1: ("tuesday", "tirsdag"),
    2: ("wednesday", "onsdag"),
    3: ("thursday", "torsdag"),
    4: ("friday", "fredag"),
    5: ("saturday", "lørdag", "lordag"),
    6: ("sunday", "søndag", "sondag"),
}


def _configured_language_instruction() -> str:
    language = (TEAM_CONFIG.language or "").strip().lower()
    if language.startswith("nb"):
        return (
            "Use Norwegian Bokmål in visible Slack replies. Do not use Nynorsk. Avoid Nynorsk forms like "
            "'eg', 'ikkje', 'kva', 'korleis', 'frå' and 'vert' unless they appear inside a quote or proper name."
        )
    if language.startswith("nn"):
        return "Use Norwegian Nynorsk in visible Slack replies. Do not drift into Bokmål."
    if language.startswith("no"):
        return "Use Norwegian Bokmål in visible Slack replies unless the config explicitly says nn-NO."
    return "Use the configured language variant in visible Slack replies."


LANGUAGE_RULE = (
    f"Language rule: configured team language is {TEAM_CONFIG.language or 'the conversation language'}. "
    f"{_configured_language_instruction()} "
    "Follow the latest explicit user/config language preference, but do not drift away from the configured written "
    "language variant. If none is given, reply in the conversation language. "
    "Use English inside quoted source text, code, commands, URLs, model/API names, repo paths, official product labels "
    "and human-readable source references when appropriate. Never show raw internal source IDs."
)
BREVITY_RULE = (
    "Brevity rule: be as short and concise as possible. Default to 1-3 short bullets or 2-4 short sentences. "
    "Do not restate the user's question, do not add generic wrap-up, and do not include long context summaries unless "
    "the user explicitly asks for a deep dive, full plan, exhaustive review, or detailed comparison."
)
TEAM_CHAT_STYLE_RULE = (
    "Team chat style: sound like a smart, warm, roughly-30-year-old colleague in Slack. Be lively and natural, use "
    "occasional emojis where they help tone, and allow small personal phrasing like 'I would...' or 'my take'. "
    "Avoid corporate report voice, stiff consultant language, hype, and emoji spam. Stay honest that this is an AI team, "
    "not human employees. In visible Slack replies, use normal configured role titles, not internal routing labels. "
    "Do not invent what another "
    "teammate thinks or said; only reference their actual reply when peer replies are included in this prompt."
)
CHAIR_BOUNDARY_RULE = (
    f"Chair rule for {PERSONAS['chair'].display_name}: do not speak on behalf of the other team members, do not "
    "invent their takes, and do not "
    "claim that you have asked them. When the user asks the whole team for introductions, opinions or a round around the "
    "table, give a short opening as the chair and hand off. The orchestrator will post the selected teammates' own replies "
    "separately. The chair is not the domain-answering persona: do not answer technical, legal, design, product, growth, "
    "content, data/source or business questions yourself. Your visible reply should normally be 1-2 short sentences "
    "that frame the question, name who should take it, and hand off. You may answer only lightweight team-process or "
    "routing clarifications directly. If the user asks for a prompt, checklist, plan, questions for Codex, or wording that "
    "depends on architecture, ingestion, privacy, UX, growth, legal, sources or business judgment, do not draft it "
    "yourself; route it to the relevant specialist(s). You may briefly name who you are inviting, but do not summarize "
    "their roles or expected answers. Never format the chair reply with sections, headings or bullets that appear to be "
    "written by other teammates. Never include raw JSON, "
    "delegate_to_team tool calls, teammates arrays, persona_ids, delegate_prompts or tool flags like use_web_search "
    "or use_github_live_read in a visible chair reply. For AI Dev Team requests, you must only hand off to the selected "
    "technical owner. Do not say you are starting, running, configuring, diagnosing, checking status for, or using AI Dev "
    "Team yourself; do not mention mode, repo, prompt, follow_up_status, tool availability, connector scope, or addon config."
)
ACTION_BOUNDARY_RULE = (
    "Capability rule: do not promise or imply that you personally will run tests, set up automation, validate data, "
    "monitor costs, scale infrastructure, ingest rows, deploy, send outreach, edit code, inspect databases, or change "
    "infrastructure. Team replies are advisory unless this service has already performed a specific allowed action "
    "in this turn. Do not promise delayed follow-ups, timers, reminders, or that you will come back in a few minutes "
    "unless a confirmed automation/watch has actually been created by the system. If the user asks for an updated prompt, wording, "
    "checklist or other artifact, write it in the current reply instead of saying you will update it later. Phrase "
    "implementation work as recommendations for the user, Codex, or an engineer."
)
REQUESTED_ARTIFACT_RULE = (
    "Artifact rule: when the user asks you to write, formulate, consolidate, summarize or combine inputs into a concrete "
    "prompt, checklist, question list, message, plan or other deliverable, produce the finished deliverable itself. "
    "Do not merely say it looks good, that it captures the points, or that you will run/send/use it. If the source "
    "inputs are missing from the visible thread/context, say exactly what is missing. For Codex prompts, output one "
    "copy-ready English prompt, preferably in a fenced text block, with at most one short note in the configured "
    "team language."
)
EXPERT_CONSULT_RULE = (
    "Expert consult rule: you normally answer with your own default model. If the question is high-stakes, legally "
    "sensitive, strategically important, technically subtle, launch-critical, or you are materially uncertain, you may "
    "privately call consult_expert once. Pick model_tier by the model perspective you need: gpt = OpenAI GPT-5.5 "
    "for strong OpenAI expert checks; opus = Claude Opus for an Anthropic strategic/qualitative second opinion. "
    "If the issue is legal/privacy, use expertise=legal; that goes to the configured legal GPT expert regardless "
    "of tier. Send the expert a compact case "
    "brief, not the whole thread. Use the expert result as private input and then write your own concise Slack answer. "
    "Do not expose tool JSON. Mention the expert check only if it helps the user understand confidence or risk."
)
AI_DEV_TEAM_RULE = (
    "AI Dev Team rule: if answering would materially benefit from actual repository work, you may call ai_dev_team once. "
    "For create, include an exact owner/repo repository only when it is already known; otherwise omit it and let "
    "AI Dev Team infer the repository or ask a clarification. Do not call it for ordinary advisory answers or when "
    "a short Slack answer is enough. For create, write a fresh compact prompt for the dev-team job; do not pass "
    "through the user's whole Slack message. If the user asks you to "
    "check status occasionally, set follow_up_status=true; the system will post compact progress updates during the run and a final result. "
    "New jobs should normally be approval-gated. After a create result, keep your visible Slack answer to one short "
    "sentence because the approval block already contains the job details and next human action. Do not expose tool JSON."
)
VISIBLE_TOOL_CALL_TEXT_RE = re.compile(
    r"<tool_call\b|</tool_call>|<function=[A-Za-z0-9_ -]+\b|</function>|"
    r"<slack_ai_dev_team_call\b|</slack_ai_dev_team_call>|"
    r"<[A-Za-z0-9_:-]*ai[_-]?dev[_-]?team[A-Za-z0-9_:-]*\b|</[A-Za-z0-9_:-]*ai[_-]?dev[_-]?team[A-Za-z0-9_:-]*>|"
    r'"tool_calls"\s*:|```(?:json)?\s*\{[^`]*(?:"tool_calls"|"\s*name\s*"|"\s*arguments\s*")',
    re.I | re.S,
)
CHAIR_AI_DEV_TEAM_ACTION_LEAK_RE = re.compile(
    r"\bAI Dev Team\s+(?:sesjon|session)?\s*(?:startet|started)\b|"
    r"\b(?:jeg|eg|i)\s+(?:har\s+)?(?:satt\s+opp|setter(?:\s+opp)?|set(?:\s+up)?|start(?:er|ing)?|kjører|run)\b[\s\S]{0,220}\b(?:AI Dev Team|plan[-\s]?sesjon|sesjon|session)\b|"
    r"\b(?:mode|follow_up_status|repo(?:sitory)?|prompt)\s*=\s*[\w/*.-]+|"
    r"\bai_dev_team[-_\s]*(?:verkt[øo]y(?:et)?|tool)\b[\s\S]{0,120}\b(?:ikke\s+tilgjengelig|not\s+available|unavailable|not\s+configured)\b",
    re.I,
)
XML_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call\b[^>]*>(.*?)</tool_call>", re.I | re.S)
XML_FUNCTION_CALL_RE = re.compile(r"<function=([A-Za-z0-9_ -]+)\s*>(.*?)</function>", re.I | re.S)
XML_PARAMETER_RE = re.compile(r"<parameter=([A-Za-z0-9_ -]+)\s*>(.*?)</parameter>", re.I | re.S)
RUNTIME_TEAM_SETUP = (
    "Current runtime setup: this is an internal AI teammate room for the configured company/workspace. Team members, "
    "workstreams, connector scopes and domain posture are loaded from CONFIG_PATH. The team can use live workspace "
    "memory, indexed configured repositories, live GitHub App checks of configured repositories, short recent channel "
    "conversation, public web search when useful, "
    "uploaded image/mockup analysis, browser screenshots "
    "of public URLs for UI/UX review, private GPT/Opus expert consults and confirmed image generation. "
    "It can create user-confirmed scheduled automations and public-URL watchers that report back in Slack. "
    "When configured, personas that explicitly have the ai_dev_team tool can call the connected AI Dev Team addon "
    "to create approval-gated planning, review, test or build sessions for configured repositories. "
    "It can update live team documents or configured "
    "Markdown documents only through explicit system handlers. It cannot run arbitrary code, inspect databases, deploy, "
    "change infrastructure, monitor cloud resources outside configured automations, or pretend AI teammates are "
    "human employees."
)
CHAIR_DELEGATION_TOOL_NAME = "delegate_to_team"
EXPERT_CONSULT_TOOL_NAME = "consult_expert"
AI_DEV_TEAM_TOOL_NAME = "ai_dev_team"
SLACK_CONTEXT_TOOL_NAME = "slack_context"
AUTOMATION_TOOL_NAME = "automation"
WEB_SEARCH_TOOL_NAME = "web_search"
GITHUB_CONTEXT_TOOL_NAME = "github_context"
BROWSER_CAPTURE_TOOL_NAME = "browser_capture"
IMAGE_ANALYSIS_TOOL_NAME = "image_analysis"
IMAGE_GENERATION_TOOL_NAME = "image_generation"
EXPERT_CONSULT_TOOLS: list[dict[str, Any]] = [
    {
        "functionDeclarations": [
            {
                "name": EXPERT_CONSULT_TOOL_NAME,
                "description": (
                    "Privately ask a stronger GPT or Opus model for a compact second opinion. Use this only when "
                    "the answer would materially improve from expert scrutiny."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "expertise": {
                            "type": "STRING",
                            "description": "The expert lane needed for this private check.",
                            "enum": [
                                "legal",
                                "architecture",
                                "product",
                                "growth",
                                "design",
                                "frontend",
                                "sources",
                                "business",
                                "quality",
                                "strategy",
                            ],
                        },
                        "model_tier": {
                            "type": "STRING",
                            "description": (
                                "Which expert model perspective to use: gpt = OpenAI GPT-5.5 for strong checks; "
                                "opus = Claude Opus for Anthropic strategic/qualitative second opinion. "
                                "For expertise=legal, the system uses the configured legal GPT expert."
                            ),
                            "enum": ["gpt", "opus"],
                        },
                        "question": {
                            "type": "STRING",
                            "description": "The precise question for the expert.",
                        },
                        "case_brief": {
                            "type": "STRING",
                            "description": "Compact facts and constraints the expert needs. Do not paste full history.",
                        },
                        "known_constraints": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                            "description": "Short list of constraints, risks or must-follow rules.",
                        },
                        "desired_output": {
                            "type": "STRING",
                            "description": "The output shape wanted from the expert, such as recommendation, risk check or prompt rewrite.",
                        },
                    },
                    "required": ["expertise", "model_tier", "question", "case_brief", "desired_output"],
                },
            }
        ]
    }
]
EXPERT_CONSULT_TOOL_CONFIG = {
    "functionCallingConfig": {
        "mode": "AUTO",
        "allowedFunctionNames": [EXPERT_CONSULT_TOOL_NAME],
    }
}
PERSONA_WEB_SEARCH_DECLARATION: dict[str, Any] = {
    "name": WEB_SEARCH_TOOL_NAME,
    "description": (
        "Search or read public web sources for current facts, public URL content, benchmarks, market sentiment, "
        "documentation or external verification. Use when the answer depends on information outside configured "
        "Slack memory, docs or indexed repositories."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query": {
                "type": "STRING",
                "description": "Specific public web question or source-check request.",
            },
            "url": {
                "type": "STRING",
                "description": "Optional public URL to read directly or prioritize.",
            },
        },
        "required": ["query"],
    },
}
PERSONA_SLACK_CONTEXT_DECLARATION: dict[str, Any] = {
    "name": SLACK_CONTEXT_TOOL_NAME,
    "description": (
        "Read same-channel Slack conversation context on demand. Use this when the user refers to previous/last "
        "threads, earlier messages, what someone said before, recent decisions, or when a short follow-up needs "
        "more Slack history than the base context shows. This tool is read-only and channel-scoped."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "Which Slack context to fetch.",
                "enum": ["current_thread", "recent_threads", "thread", "search_channel_history", "recent_messages"],
            },
            "count": {
                "type": "INTEGER",
                "description": "Approximate number of messages or thread roots to fetch. Keep small unless the user asks for more.",
            },
            "thread_ts": {
                "type": "STRING",
                "description": "Specific Slack thread timestamp when action=thread.",
            },
            "query": {
                "type": "STRING",
                "description": "Search terms or semantic topic when action=search_channel_history.",
            },
            "days": {
                "type": "INTEGER",
                "description": "Lookback window in days for recent_threads or recent_messages.",
            },
        },
        "required": ["action"],
    },
}
PERSONA_AUTOMATION_DECLARATION: dict[str, Any] = {
    "name": AUTOMATION_TOOL_NAME,
    "description": (
        "Create an approval-gated scheduled automation or public URL watcher in the current Slack thread. Use this "
        "when the user asks for recurring monitoring, reminders, daily/hourly checks, or a repeated task. The tool "
        "creates a pending automation only; a human must activate it in Slack before it runs."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "Automation action to perform.",
                "enum": ["create_pending"],
            },
            "title": {
                "type": "STRING",
                "description": "Short human-readable title for the automation.",
            },
            "task_prompt": {
                "type": "STRING",
                "description": "The recurring task the AI team should perform when the automation runs.",
            },
            "schedule_kind": {
                "type": "STRING",
                "description": "daily for a once-per-day task, interval for every N minutes/hours.",
                "enum": ["daily", "interval"],
            },
            "interval_minutes": {
                "type": "INTEGER",
                "description": "Required for interval schedules. The system clamps it to the configured minimum.",
            },
            "time_of_day": {
                "type": "STRING",
                "description": "For daily schedules, HH:MM in the selected timezone. Defaults to 09:00.",
            },
            "timezone": {
                "type": "STRING",
                "description": "IANA timezone. Defaults to the configured automation timezone.",
            },
            "urls": {
                "type": "ARRAY",
                "description": "Public URLs to watch, if this is a URL watcher.",
                "items": {"type": "STRING"},
            },
            "post_policy": {
                "type": "STRING",
                "description": "Use on_change_or_important for URL watchers, always for ordinary scheduled tasks.",
                "enum": ["on_change_or_important", "always"],
            },
        },
        "required": ["action", "title", "task_prompt", "schedule_kind"],
    },
}
PERSONA_GITHUB_CONTEXT_DECLARATION: dict[str, Any] = {
    "name": GITHUB_CONTEXT_TOOL_NAME,
    "description": (
        "Fetch current GitHub context from configured repositories, including latest HEAD, README or a specific file. "
        "Use this when indexed RAG may be stale, the user asks to check again, or a GitHub URL/repo/file matters."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "repo": {
                "type": "STRING",
                "description": "Configured repository in owner/repo form, for example Borge-Labs/ai-team.",
            },
            "path": {
                "type": "STRING",
                "description": "Optional file path to fetch. Leave blank to fetch README/default repo context.",
            },
            "branch": {
                "type": "STRING",
                "description": "Optional branch or ref from an explicit GitHub URL.",
            },
            "url": {
                "type": "STRING",
                "description": "Optional GitHub repository, README, blob or raw URL.",
            },
        },
        "required": ["repo"],
    },
}
PERSONA_BROWSER_CAPTURE_DECLARATION: dict[str, Any] = {
    "name": BROWSER_CAPTURE_TOOL_NAME,
    "description": (
        "Capture and analyze desktop/mobile screenshots of a public URL for UI, UX, frontend, visual, copy or "
        "layout review. Do not use for GitHub/code/content URLs unless visual page layout is the question."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "url": {
                "type": "STRING",
                "description": "Public http(s) URL to capture.",
            },
            "reason": {
                "type": "STRING",
                "description": "Short reason why visual screenshot context is needed.",
            },
        },
        "required": ["url"],
    },
}

PERSONA_AI_DEV_TEAM_DECLARATION: dict[str, Any] = {
    "name": AI_DEV_TEAM_TOOL_NAME,
    "description": (
        "Call the connected AI Dev Team addon for repository planning, review reports, test reports, "
        "approval-gated implementation jobs, plan-to-build promotion and channel-scoped job status."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "The AI Dev Team operation to perform.",
                "enum": ["create", "status", "list", "promote"],
            },
            "prompt": {
                "type": "STRING",
                "description": "The compact task for create, or optional extra build instruction for promote.",
            },
            "repository": {
                "type": "STRING",
                "description": "Required for create. Exact GitHub owner/name from this Slack channel's AI Dev Team action allowlist.",
            },
            "repo": {
                "type": "STRING",
                "description": "Alias for repository.",
            },
            "job_id": {
                "type": "STRING",
                "description": "AI Dev Team job id for status/promote actions. For promote, omit only if the current Slack thread has exactly one recent completed plan job.",
            },
            "jobId": {
                "type": "STRING",
                "description": "Alias for job_id.",
            },
            "instruction": {
                "type": "STRING",
                "description": "Optional extra build instruction when action=promote.",
            },
            "follow_up_status": {
                "type": "BOOLEAN",
                "description": "For create: request a Slack status watch. Posts compact progress updates during the run and a final result.",
            },
            "followUpStatus": {
                "type": "BOOLEAN",
                "description": "Alias for follow_up_status.",
            },
            "reason": {
                "type": "STRING",
                "description": "Short private reason why this tool call is needed.",
            },
        },
        "required": ["action"],
    },
}


def _delegation_teammate_enum() -> list[str]:
    return [persona.id for persona in routing_roster() if persona.id != "chair"]


def _delegation_teammate_description() -> str:
    parts: list[str] = []
    for persona in routing_roster():
        if persona.id == "chair":
            continue
        suffix = "expensive/on-demand" if persona.id in ON_DEMAND_ADVISOR_IDS else persona.role
        tool_names = {str(tool).strip().lower().replace("-", "_") for tool in persona.tools if str(tool).strip()}
        if AI_DEV_TEAM_TOOL_NAME in tool_names:
            suffix = f"{suffix}; can call {AI_DEV_TEAM_TOOL_NAME}"
        parts.append(f"{persona.id} ({persona.display_name}): {suffix}")
    return "One of the configured non-chair teammates: " + "; ".join(parts)


def _router_policy_text() -> str:
    lines: list[str] = []
    if TEAM_CONFIG.routing_policy:
        lines.append(TEAM_CONFIG.routing_policy)
    hints: list[str] = []
    for persona in routing_roster():
        if persona.id == "chair":
            continue
        for hint in persona.routing_hints:
            hints.append(f"- {persona.id} ({persona.display_name}): {hint}")
    if hints:
        lines.append("Configured teammate routing hints:\n" + "\n".join(hints))
    return "\n\n".join(lines).strip()


CHAIR_DELEGATION_TOOLS: list[dict[str, Any]] = [
    {
        "functionDeclarations": [
            {
                "name": CHAIR_DELEGATION_TOOL_NAME,
                "description": (
                    "Delegate this Slack turn as the configured chair. Choose which teammates should reply, give each "
                    "selected teammate a focused prompt, and decide which internal tools the turn needs."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "chair_prompt": {
                            "type": "STRING",
                            "description": (
                                "The chair's visible assignment. Usually a short opening and hand-off. If no specialist "
                                "is needed, say the chair should answer alone and not claim that anyone else is involved."
                            ),
                        },
                        "teammates": {
                            "type": "ARRAY",
                            "description": "Non-chair teammates who should reply after the chair.",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "person": {
                                        "type": "STRING",
                                        "description": _delegation_teammate_description(),
                                        "enum": _delegation_teammate_enum(),
                                    },
                                    "prompt": {
                                        "type": "STRING",
                                        "description": (
                                            "Focused assignment for this teammate in the configured team language. Include "
                                            "the relevant compressed context, concrete target and requested output; do not "
                                            "make up facts."
                                        ),
                                    },
                                },
                                "required": ["person", "prompt"],
                            },
                        },
                        "use_web_search": {
                            "type": "BOOLEAN",
                            "description": "Whether this turn needs current public web search or URL content lookup.",
                        },
                        "use_browser_capture": {
                            "type": "BOOLEAN",
                            "description": "Whether this turn needs browser screenshots of a public URL.",
                        },
                        "use_github_live_read": {
                            "type": "BOOLEAN",
                            "description": (
                                "Whether this turn needs a live GitHub App check of a repository, current HEAD commit, "
                                "README or specific file. Use this for GitHub URLs, repo/file questions, and short "
                                "follow-ups like checking again or asking what changed now."
                            ),
                        },
                        "suggest_image_generation": {
                            "type": "BOOLEAN",
                            "description": "Whether this turn is asking to create/draft a visual image or mockup.",
                        },
                        "response_mode": {
                            "type": "STRING",
                            "description": (
                                "Default to independent: every selected teammate posts their own visible Slack reply, "
                                "so the user sees the whole team weigh in (the quality/second-opinion teammate, if "
                                "selected, still sees the others and reacts). Use coordinated ONLY when the user "
                                "explicitly asks for ONE combined artifact - a single decision memo, customer reply, "
                                "plan, checklist or coding-agent prompt - in which case teammates create private "
                                "notes, deliberate, and one lead posts a single reconciled answer."
                            ),
                            "enum": ["independent", "coordinated"],
                        },
                        "reason": {
                            "type": "STRING",
                            "description": "Short operational reason for this delegation.",
                        },
                    },
                    "required": [
                        "chair_prompt",
                        "teammates",
                        "use_web_search",
                        "use_browser_capture",
                        "use_github_live_read",
                        "suggest_image_generation",
                        "response_mode",
                        "reason",
                    ],
                },
            }
        ]
    }
]
CHAIR_DELEGATION_TOOL_CONFIG = {
    "functionCallingConfig": {
        "mode": "ANY",
        "allowedFunctionNames": [CHAIR_DELEGATION_TOOL_NAME],
    }
}
CONFIG_TOOL_ALIASES: dict[str, set[str]] = {
    EXPERT_CONSULT_TOOL_NAME: {"expert_consult"},
}


def _persona_tool_names(persona: Persona) -> set[str]:
    return {str(tool).strip().lower().replace("-", "_") for tool in persona.tools if str(tool).strip()}


def _persona_has_tool(persona: Persona, tool_name: str) -> bool:
    tools = _persona_tool_names(persona)
    normalized = tool_name.strip().lower().replace("-", "_")
    aliases = CONFIG_TOOL_ALIASES.get(normalized, set())
    return normalized in tools or bool(aliases & tools) or "*" in tools or "all" in tools


def _any_persona_has_tool(personas: list[Persona], tool_name: str) -> bool:
    return any(_persona_has_tool(persona, tool_name) for persona in personas)


def _ai_dev_team_tool_owners() -> list[Persona]:
    return [
        persona
        for persona in routing_roster()
        if persona.id != "chair" and _persona_has_tool(persona, AI_DEV_TEAM_TOOL_NAME)
    ]


def _routing_roster_line(persona: Persona, *, dev_team_enabled: bool = False) -> str:
    labels: list[str] = []
    if dev_team_enabled and persona.id != "chair" and _persona_has_tool(persona, AI_DEV_TEAM_TOOL_NAME):
        labels.append(f"can call {AI_DEV_TEAM_TOOL_NAME}")
    label_text = f" ({'; '.join(labels)})" if labels else ""
    return f"- {persona.id}: {persona.display_name} - {persona.role}{label_text}"


def _ai_dev_team_router_rule(*, dev_team_enabled: bool) -> str:
    if not dev_team_enabled:
        return (
            "AI Dev Team routing rule: the addon is not configured in this deployment. "
            "Do not promise to create, inspect or follow up on AI Dev Team jobs."
        )
    owners = _ai_dev_team_tool_owners()
    if not owners:
        return (
            "AI Dev Team routing rule: no teammate in the routing roster has the ai_dev_team tool. "
            "Do not route coding-agent work as if it can be started from Slack."
        )
    owner_text = ", ".join(f"{persona.id} ({persona.display_name})" for persona in owners)
    return (
        f"AI Dev Team routing rule: only these selected teammates can call ai_dev_team: {owner_text}. "
        "When the newest message asks to create/start/use an AI Dev Team or coding-agent job, run a smoke, "
        "do a repository review/audit/test/plan/build through AI Dev Team, "
        "promote an AI Dev Team plan to build, or check AI Dev Team status, select exactly one visible ai_dev_team tool-owner teammate as the action "
        "owner by default. AI Dev Team turns are not mini-rounds: do not select a second technical owner, quality "
        "reviewer, or support persona to also reply publicly. Non-technical or second technical personas may "
        "contribute scope, acceptance criteria or risk notes only if the user explicitly asks for multiple perspectives; "
        "otherwise fold that context into the single tool-owner prompt or omit it. In the tool-owner prompt, ask them "
        "to craft a compact job prompt and include a repository only when already known; if the user asks for intermittent "
        "status checks, tell them to set follow_up_status=true."
        " For these turns, the chair's visible reply must be only a one-sentence handoff to that owner; "
        "the chair must not choose the repo, scope, cadence or job prompt in visible Slack text, and must not say "
        "an AI Dev Team session started, failed, is unavailable, or needs connector/config changes."
    )


def _looks_like_ai_dev_team_request(text: str) -> bool:
    return AI_DEV_TEAM_ROUTING_RE.search(text or "") is not None


def _looks_like_ai_dev_team_promote_followup(text: str) -> bool:
    clean = text or ""
    return (
        re.search(r"\b(?:promote|promoter|promotere|promoterer|promoteres)\b.{0,80}\b(?:build|full|bygg|bygging|byggjobb)\b", clean, re.I)
        is not None
        or re.search(r"\b(?:build|bygg|implementer)\b.{0,60}\b(?:planen|the plan|this plan)\b", clean, re.I) is not None
    )


def _preferred_ai_dev_team_owner_id(text: str, *, context: str = "") -> str:
    owner_ids = [persona.id for persona in _ai_dev_team_tool_owners()]
    if not owner_ids:
        return ""
    combined_context = "\n".join([text, context]).strip()
    lower = text.lower()
    if "frontend" in owner_ids and (FRONTEND_ENGINEERING_RE.search(text) or FRONTEND_ROLE_RE.search(text)):
        return "frontend"
    if "sources" in owner_ids and re.search(
        r"\b(eirik|rag|source|sources|kilde|kilder|data|corpus|korpus|scraper|ingest|ingestion|index|embedding)\b",
        lower,
        re.I,
    ):
        return "sources"
    if "frontend" in owner_ids and (
        FRONTEND_ENGINEERING_RE.search(combined_context) or FRONTEND_ROLE_RE.search(combined_context)
    ):
        return "frontend"
    if "architect" in owner_ids:
        return "architect"
    return owner_ids[0]


def _ensure_ai_dev_team_tool_owner(
    ids: list[str],
    assignments: dict[str, str],
    reason: str,
    text: str,
    *,
    dev_team_enabled: bool,
    max_count: int,
    routing_context: str = "",
) -> tuple[list[str], dict[str, str], str]:
    del max_count
    combined_request_context = "\n".join([text, reason, *assignments.values()])
    if not dev_team_enabled or not _looks_like_ai_dev_team_request(combined_request_context):
        return ids, assignments, reason
    owner_ids = [persona.id for persona in _ai_dev_team_tool_owners()]
    if not owner_ids:
        return ids, assignments, reason
    owner_id = _preferred_ai_dev_team_owner_id(text, context="\n".join([routing_context, reason, *assignments.values()]))
    if not owner_id:
        return ids, assignments, reason

    updated = ["chair", owner_id] if "chair" in ids else [owner_id]
    owner = PERSONAS[owner_id]
    owner_name = owner.display_name.split(" (", 1)[0]

    support_lines: list[str] = []
    for persona_id in ids:
        if persona_id in {"chair", owner_id}:
            continue
        assignment = str(assignments.get(persona_id) or "").strip()
        if assignment:
            display = PERSONAS.get(persona_id).display_name if persona_id in PERSONAS else persona_id
            support_lines.append(f"- {display}: {assignment}")

    owner_assignment = str(assignments.get(owner_id) or "").strip()
    promote_followup = _looks_like_ai_dev_team_promote_followup(text)
    if not owner_assignment:
        owner_assignment = (
            "Own the AI Dev Team handoff for this request. Decide whether to create, inspect or promote a job; "
            "craft a compact prompt instead of forwarding the raw Slack message; include the repository only when known; "
            "and set follow_up_status=true if "
            "the user asked for intermittent status checks."
        )
    else:
        owner_assignment = (
            f"{owner_assignment}\n\n"
            "You are the single visible AI Dev Team action owner for this turn. Do not ask another teammate "
            "to also reply publicly. Craft a compact prompt instead of forwarding the raw Slack message; include "
            "the repository only when known; and set follow_up_status=true if "
            "the user asked for intermittent status checks."
        )
    if promote_followup:
        owner_assignment += (
            "\n\nThis newest message looks like a request to promote a completed AI Dev Team plan into a build. "
            "If the recent thread context identifies the completed plan job, call ai_dev_team with action=promote "
            "and that job_id. If the job id is not visible but the current Slack thread clearly contains one completed "
            "plan job, call action=promote without job_id so the bridge resolves the current thread. Do not create a "
            "new plan/review job for this follow-up."
        )
    if support_lines:
        owner_assignment += (
            "\n\nFold these router-selected support notes into your job prompt only if useful; do not ask these teammates "
            "to post separate replies:\n" + "\n".join(support_lines)
        )

    updated_assignments = {
        "chair": (
            f"Post only one short handoff sentence saying {owner_name} will handle the AI Dev Team handoff. "
            "Do not say multiple teammates will take it. Do not choose, mention or summarize the repository, "
            "mode, review scope, status cadence, prompt, checklist or specialist work yourself."
        ),
        owner_id: owner_assignment,
    }
    if ids == updated and assignments == updated_assignments:
        return ids, assignments, reason
    updated_reason = f"{reason};ai_dev_team_single_owner" if reason else "ai_dev_team_single_owner"
    return updated, updated_assignments, updated_reason


def _first_persona_with_tool(personas: list[Persona], tool_name: str, *, fallback: str) -> str:
    for persona in personas:
        if _persona_has_tool(persona, tool_name):
            return persona.id
    if fallback in PERSONAS:
        return fallback
    if personas:
        return personas[0].id
    return TEAM_CONFIG.chair_persona_id


def _image_analysis_persona_id(personas: list[Persona]) -> str:
    return _first_persona_with_tool(
        [persona for persona in personas if persona.id != "chair"],
        IMAGE_ANALYSIS_TOOL_NAME,
        fallback="product",
    )


def _persona_runtime_tool_names(
    persona: Persona,
    *,
    dev_team_enabled: bool = False,
    web_search_enabled: bool = False,
    browser_capture_enabled: bool = False,
    effect_context: EffectContext = EffectContext.HUMAN_INTERACTIVE,
) -> list[str]:
    if effect_context is EffectContext.SCHEDULER_NOTIFY_ONLY:
        # Same-channel stored Slack context is the only callable read surface a
        # scheduler report needs. URL observations are collected separately by
        # the automation runner before model dispatch.
        return [SLACK_CONTEXT_TOOL_NAME] if _persona_has_tool(persona, SLACK_CONTEXT_TOOL_NAME) else []
    names: list[str] = []
    if (
        persona.id != "chair"
        and persona.id not in ON_DEMAND_ADVISOR_IDS
        and _persona_has_tool(persona, EXPERT_CONSULT_TOOL_NAME)
    ):
        names.append(EXPERT_CONSULT_TOOL_NAME)
    if _persona_has_tool(persona, SLACK_CONTEXT_TOOL_NAME):
        names.append(SLACK_CONTEXT_TOOL_NAME)
    if _persona_has_tool(persona, AUTOMATION_TOOL_NAME):
        names.append(AUTOMATION_TOOL_NAME)
    if web_search_enabled and _persona_has_tool(persona, WEB_SEARCH_TOOL_NAME):
        names.append(WEB_SEARCH_TOOL_NAME)
    if _persona_has_tool(persona, GITHUB_CONTEXT_TOOL_NAME):
        names.append(GITHUB_CONTEXT_TOOL_NAME)
    if browser_capture_enabled and _persona_has_tool(persona, BROWSER_CAPTURE_TOOL_NAME):
        names.append(BROWSER_CAPTURE_TOOL_NAME)
    if dev_team_enabled and _persona_has_tool(persona, AI_DEV_TEAM_TOOL_NAME):
        names.append(AI_DEV_TEAM_TOOL_NAME)
    return names


def _persona_runtime_tools(
    persona: Persona,
    *,
    dev_team_enabled: bool = False,
    web_search_enabled: bool = False,
    browser_capture_enabled: bool = False,
    effect_context: EffectContext = EffectContext.HUMAN_INTERACTIVE,
) -> list[dict[str, Any]] | None:
    declarations: list[dict[str, Any]] = []
    names = set(
        _persona_runtime_tool_names(
            persona,
            dev_team_enabled=dev_team_enabled,
            web_search_enabled=web_search_enabled,
            browser_capture_enabled=browser_capture_enabled,
            effect_context=effect_context,
        )
    )
    if EXPERT_CONSULT_TOOL_NAME in names:
        declarations.extend(EXPERT_CONSULT_TOOLS[0]["functionDeclarations"])
    if SLACK_CONTEXT_TOOL_NAME in names:
        declarations.append(PERSONA_SLACK_CONTEXT_DECLARATION)
    if AUTOMATION_TOOL_NAME in names:
        declarations.append(PERSONA_AUTOMATION_DECLARATION)
    if WEB_SEARCH_TOOL_NAME in names:
        declarations.append(PERSONA_WEB_SEARCH_DECLARATION)
    if GITHUB_CONTEXT_TOOL_NAME in names:
        declarations.append(PERSONA_GITHUB_CONTEXT_DECLARATION)
    if BROWSER_CAPTURE_TOOL_NAME in names:
        declarations.append(PERSONA_BROWSER_CAPTURE_DECLARATION)
    if AI_DEV_TEAM_TOOL_NAME in names:
        declarations.append(PERSONA_AI_DEV_TEAM_DECLARATION)
    return [{"functionDeclarations": declarations}] if declarations else None


def _persona_runtime_tool_config(
    persona: Persona,
    *,
    dev_team_enabled: bool = False,
    web_search_enabled: bool = False,
    browser_capture_enabled: bool = False,
    effect_context: EffectContext = EffectContext.HUMAN_INTERACTIVE,
) -> dict[str, Any] | None:
    names = _persona_runtime_tool_names(
        persona,
        dev_team_enabled=dev_team_enabled,
        web_search_enabled=web_search_enabled,
        browser_capture_enabled=browser_capture_enabled,
        effect_context=effect_context,
    )
    if not names:
        return None
    return {
        "functionCallingConfig": {
            "mode": "AUTO",
            "allowedFunctionNames": names,
        }
    }


def _truncate_tool_note(text: str, max_chars: int) -> str:
    clean = text.strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 30].rstrip() + "\n\n...truncated tool result..."


def _persona_tool_instruction(
    persona: Persona,
    *,
    dev_team_enabled: bool = False,
    web_search_enabled: bool = False,
    browser_capture_enabled: bool = False,
    effect_context: EffectContext = EffectContext.HUMAN_INTERACTIVE,
) -> str:
    names = _persona_runtime_tool_names(
        persona,
        dev_team_enabled=dev_team_enabled,
        web_search_enabled=web_search_enabled,
        browser_capture_enabled=browser_capture_enabled,
        effect_context=effect_context,
    )
    if not names:
        return "No private callable tools are exposed to this persona in this deployment."
    labels = ", ".join(names)
    return (
        f"Private callable tools available to you: {labels}. Use them yourself when they would materially improve "
        "your answer; you do not need the chair to know or pre-authorize every search, GitHub read or screenshot. "
        "Use tools sparingly and only for the current Slack request."
    )


def _persona_ai_dev_team_rule(persona: Persona, *, dev_team_enabled: bool = False) -> str:
    if dev_team_enabled and _persona_has_tool(persona, AI_DEV_TEAM_TOOL_NAME):
        return AI_DEV_TEAM_RULE
    return ""


VISUAL_CONTEXT_RULE = (
    "Browser screenshot rule: only claim that browser screenshots were captured, analyzed, blocked, or failed if this "
    "turn includes a browser screenshot review section or an explicit browser screenshot failure notice. If that "
    "context is absent, say you do not have live screenshots for this turn. Do not diagnose headless blocking, "
    "browser_capture.py, Playwright, or URL validation from guesswork. If a browser screenshot failure notice is "
    "present, do not ask teammates to inspect the actual live page in this same turn, and do not imply that you can "
    "retry autonomously later. Give caveated feedback from available context, or say the user can ask for a retry."
)
ACTION_OVERCLAIM_RE = re.compile(
    r"\b(?:I|we)\s+(?:will|am going to|are going to)\s+"
    r"(?:set up|setup|create|implement|build|run|validate|verify|test|monitor|scale|deploy|change|update|ingest|"
    r"review|wire|configure|check|harden)\b|"
    r"\b(?:I|we)(?:'|’)ll\s+"
    r"(?:set up|setup|create|implement|build|run|validate|verify|test|monitor|scale|deploy|change|update|ingest|"
    r"review|wire|configure|check|harden)\b|"
    r"\b(?:I|we)\s+(?:will|am going to|are going to)\s+keep\s+.{0,80}"
    r"\b(?:gcp|cloud|infra|infrastructure|cost|budget|compute|scaled|scaling)\b|"
    r"\b(?:I|we)(?:'|’)ll\s+keep\s+.{0,80}"
    r"\b(?:gcp|cloud|infra|infrastructure|cost|budget|compute|scaled|scaling)\b|"
    r"\b(?:I|we)\s+will\s+use\s+.{0,80}\b(?:validate|verify|test|monitor|scale|deploy|ingest)\b",
    re.I,
)
REQUESTED_ARTIFACT_RE = re.compile(
    r"\b("
    r"prompt|codex|checklist|questions?|plan|message|combine|consolidate|summari[sz]e|write|draft|formulate"
    r")\b",
    re.I,
)
MISSING_ARTIFACT_RESPONSE_RE = re.compile(
    r"\b("
    r"looks good|captures all|i'?ll run|i will run|ready to send|send it"
    r")\b",
    re.I,
)
INTERNAL_REPO_SOURCE_RE = re.compile(
    r"\[([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):([A-Za-z0-9_.\-/]+)@[A-Fa-f0-9]{7,40}#\d+\]"
)
INTERNAL_SLACK_SOURCE_RE = re.compile(r"\[slack:[^\]\s]+:[^\]\s]+\]")
DELAYED_FOLLOWUP_OVERCLAIM_RE = re.compile(
    r"\b(?:give me|gimme)\s+(?:a\s+)?(?:minute|sec|second|two minutes|2 min|few minutes)[\s\S]{0,160}"
    r"\b(?:i(?:'|’)ll|i will|i can|let me)\s+(?:update|revise|send|post|follow up|come back)\b|"
    r"\b(?:i(?:'|’)ll|i will|i can|let me)\s+(?:update|revise|send|post|follow up|come back)"
    r"[\s\S]{0,160}\b(?:in|after)\s+(?:a\s+)?(?:minute|sec|second|two minutes|2 min|few minutes)\b",
    re.I,
)
BROWSER_CAPTURE_FAILURE_CLAIM_RE = re.compile(
    r"\b(?:browser|screenshot|capture|playwright|headless|browser_capture\.py|validate_public_url|host validation)"
    r"[\s\S]{0,180}\b(?:fail(?:ed|ing)?|blocked|unable|could(?:n't| not)|can't|cannot|strict|validation|bypass)\b|"
    r"\b(?:fail(?:ed|ing)?|blocked|unable|could(?:n't| not)|can't|cannot|strict|validation|bypass)"
    r"[\s\S]{0,180}\b(?:browser|screenshot|capture|playwright|headless|browser_capture\.py|validate_public_url|host validation)\b",
    re.I,
)
URL_ACCESS_UNAVAILABLE_RE = re.compile(
    r"\b(?:"
    r"(?:paste)\s+(?:the\s+)?(?:readme|repo|content)|"
    r"(?:i|we)\s+(?:do not|don't|did not|haven't|have not)\s+(?:have\s+)?"
    r"(?:access|read|opened|seen)[\s\S]{0,120}(?:repo|readme|github|url|page|content)"
    r")\b",
    re.I,
)

DEFAULT_LIVE_DOCS = {
    "product_direction": "Product direction",
    "roadmap": "Roadmap",
    "launch_strategy": "Launch strategy",
    "positioning": "Positioning",
    "operating_rules": "Operating rules",
    "team_identity": "Team identity and operating model",
    "team_memory": "Team memory",
}


def _live_docs_from_config() -> dict[str, str]:
    titles = dict(DEFAULT_LIVE_DOCS)
    titles[TEAM_CONFIG.context_doc_key] = TEAM_CONFIG.context_doc_title
    titles[TEAM_CONFIG.identity_doc_key] = TEAM_CONFIG.identity_doc_title
    titles.update(TEAM_CONFIG.live_doc_titles or {})
    return titles


LIVE_DOCS = _live_docs_from_config()


@dataclass(frozen=True)
class SlackMessageEvent:
    channel_id: str
    message_ts: str
    thread_ts: str | None
    text: str
    user_id: str | None
    bot_id: str | None
    files: list[dict[str, Any]]
    raw_event: dict[str, Any]


@dataclass(frozen=True)
class WebResearchContext:
    prompt_text: str
    citations: list[str]


@dataclass(frozen=True)
class DirectUrlRead:
    url: str
    title: str
    content: str


@dataclass(frozen=True)
class GitHubLiveRef:
    repo: str
    path: str | None = None
    branch: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class GitHubLiveRead:
    repo: str
    branch: str
    commit_sha: str
    index_status: str
    source_url: str
    path: str | None = None
    title: str | None = None
    content: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class VisualReviewContext:
    prompt_text: str
    citations: list[str]


@dataclass(frozen=True)
class RoutingDecision:
    personas: list[Persona]
    use_web_search: bool
    use_browser_capture: bool
    suggest_image_generation: bool
    use_github_live_read: bool = False
    reason: str = ""
    assignments: dict[str, str] | None = None
    response_mode: str = "independent"


@dataclass(frozen=True)
class MarkdownUpdateTarget:
    repo: str
    path: str
    label: str


@dataclass(frozen=True)
class PersonaResponseResult:
    persona_id: str
    model: str
    text: str


@dataclass(frozen=True)
class PrivatePersonaNote:
    persona: Persona
    result: PersonaResponseResult


@dataclass(frozen=True)
class ExpertConsultRuntime:
    persona: Persona
    event: SlackMessageEvent


@dataclass(frozen=True)
class PersonaToolRuntime:
    persona: Persona
    event: SlackMessageEvent
    thread_ts: str
    dev_team_enabled: bool = False
    effect_context: EffectContext = EffectContext.HUMAN_INTERACTIVE


def _effect_context_for_event(event: SlackMessageEvent) -> EffectContext:
    raw = event.raw_event if isinstance(event.raw_event, dict) else {}
    if raw.get("automation_run") is True:
        return EffectContext.SCHEDULER_NOTIFY_ONLY
    if raw.get("source") == "scheduler" and raw.get("kind") == "daily_kickoff":
        return EffectContext.SCHEDULER_NOTIFY_ONLY
    return EffectContext.HUMAN_INTERACTIVE


def _routing_for_effect_context(routing: RoutingDecision, effect_context: EffectContext) -> RoutingDecision:
    if effect_context is EffectContext.HUMAN_INTERACTIVE:
        return routing
    return RoutingDecision(
        personas=routing.personas,
        use_web_search=False,
        use_browser_capture=False,
        suggest_image_generation=False,
        use_github_live_read=False,
        reason=_join_reasons(routing.reason, "scheduler_notify_only") or "scheduler_notify_only",
        assignments=routing.assignments,
        response_mode=routing.response_mode,
    )


class TeamOrchestrator:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        slack: SlackClient,
        vertex: VertexClient,
        artifacts: ArtifactStore,
    ):
        self.settings = settings
        self.db = db
        self.slack = slack
        self.vertex = vertex
        self._dev_team_watch_tasks: set[asyncio.Task[None]] = set()
        self._browser_capture_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self.dev_team = AiDevTeamClient.from_settings(settings)
        self.artifacts = artifacts

    def _runtime_model_budget_preflight(self, *, local_day: date | None = None) -> RuntimeBudgetPreflight:
        timezone_name = self.settings.ai_team_timezone.strip() or "UTC"
        try:
            ZoneInfo(timezone_name)
        except Exception:
            timezone_name = "UTC"
        budget_day = local_day or _today_in_timezone(timezone_name)
        limit_usd = self.settings.effective_daily_budget_usd(budget_day)
        estimated_usage_usd = self.db.usage_today_usd(
            local_day=budget_day,
            timezone_name=timezone_name,
        )
        return RuntimeBudgetPreflight(
            local_day=budget_day,
            timezone_name=timezone_name,
            estimated_usage_usd=estimated_usage_usd,
            limit_usd=limit_usd,
        )

    async def _get_scoped_dev_team_job(self, job_id: str, *, channel_id: str) -> dict[str, Any]:
        try:
            response = await self.dev_team.get_job(job_id)
        except AiDevTeamError as exc:
            if "HTTP 404" in str(exc):
                raise DevTeamChannelScopeError(DEV_TEAM_CHANNEL_UNAVAILABLE) from exc
            raise
        if not _dev_team_response_matches_channel(response, channel_id=channel_id):
            raise DevTeamChannelScopeError(DEV_TEAM_CHANNEL_UNAVAILABLE)
        return response

    async def _list_scoped_dev_team_jobs(self, *, channel_id: str) -> list[dict[str, Any]]:
        response = await self.dev_team.list_jobs(limit=DEV_TEAM_LIST_CANDIDATE_LIMIT)
        candidates = response.get("jobs") if isinstance(response.get("jobs"), list) else []
        visible: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in candidates[:DEV_TEAM_LIST_CANDIDATE_LIMIT]:
            if not isinstance(raw, dict):
                continue
            job = _dev_team_job_record(raw)
            job_id = str(job.get("id") or "").strip()
            if not job_id or job_id in seen:
                continue
            seen.add(job_id)
            try:
                detailed = await self._get_scoped_dev_team_job(job_id, channel_id=channel_id)
            except DevTeamChannelScopeError:
                continue
            visible.append(_dev_team_job_record(detailed))
            if len(visible) >= DEV_TEAM_LIST_VISIBLE_LIMIT:
                break
        return visible

    def _dev_team_repo_action_allowed(self, *, channel_id: str, repository: str) -> bool:
        checker = getattr(self.settings, "is_ai_dev_team_repo_allowed", None)
        return bool(callable(checker) and checker(channel_id, repository))

    async def handle_message(self, event: SlackMessageEvent) -> None:
        if event.bot_id:
            return
        if not self.settings.is_slack_channel_allowed(event.channel_id):
            return

        effect_context = _effect_context_for_event(event)
        interactive = effect_context is EffectContext.HUMAN_INTERACTIVE
        thread_ts = event.thread_ts or event.message_ts
        self.db.store_message(
            StoredMessage(
                channel_id=event.channel_id,
                message_ts=event.message_ts,
                thread_ts=event.thread_ts,
                text=event.text,
                slack_user_id=event.user_id,
                bot_id=event.bot_id,
                files=event.files,
                raw_event=event.raw_event,
            )
        )

        directly_mentioned_personas = await self._direct_mentioned_personas(event)

        if interactive and await self._handle_dev_team_request(event, thread_ts):
            return

        if interactive and self.settings.ai_team_automations_enabled:
            if await self._handle_automation_control(event, thread_ts):
                return

        if _looks_like_team_roster_request(event.text):
            await self._post_team_roster(event, thread_ts)
            return

        if (
            self.settings.ai_team_open_loops_enabled
            and not directly_mentioned_personas
            and _looks_like_open_loops_request(event.text)
        ):
            await self._post_open_loops(event, thread_ts)
            return

        direct_personas = [persona for persona in directly_mentioned_personas if persona.id != "chair"]

        budget = self._runtime_model_budget_preflight()
        if not budget.allowed:
            await self.slack.post_message(
                persona_id="chair",
                channel=event.channel_id,
                thread_ts=thread_ts,
                text=(
                    f"Daily estimated AI team runtime budget limit reached (${budget.limit_usd:.2f}). "
                    "No new runtime model call was started; try again after the next local budget day or an operator override."
                ),
            )
            return

        if interactive and event.files:
            await self._handle_files(
                event,
                thread_ts,
                persona_id=_image_analysis_persona_id(directly_mentioned_personas),
            )

        if (
            interactive
            and not directly_mentioned_personas
            and REPO_MARKDOWN_UPDATE_RE.search(event.text)
            and _has_affirmative_repo_markdown_update_intent(event.text)
        ):
            await self.apply_repo_markdown_update(event=event, thread_ts=thread_ts)
            return

        if interactive and not directly_mentioned_personas and DOC_UPDATE_RE.search(event.text):
            await self.apply_doc_update(event=event, thread_ts=thread_ts)
            return

        if direct_personas:
            routing = RoutingDecision(
                personas=direct_personas,
                use_web_search=False,
                use_browser_capture=False,
                suggest_image_generation=self.settings.ai_team_image_generation_enabled
                and _should_suggest_image_generation(event.text)
                and _any_persona_has_tool(direct_personas, IMAGE_GENERATION_TOOL_NAME),
                use_github_live_read=False,
                reason="direct_persona_mentions",
                assignments=_direct_mention_assignments(direct_personas, event.text),
                response_mode="coordinated" if len(direct_personas) > 1 else "independent",
            )
            self.db.record_usage(
                model="system/direct-persona-mention",
                persona_id=None,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "direct_persona_mentions",
                    "message_ts": event.message_ts,
                    "mentioned_persona_ids": [persona.id for persona in directly_mentioned_personas],
                    "selected_persona_ids": [persona.id for persona in direct_personas],
                },
            )
        else:
            if interactive:
                try:
                    await self.auto_curate_memory(event=event, thread_ts=thread_ts)
                except Exception:
                    # Memory curation is best-effort; chat responses should still work if it fails.
                    pass

            routing = await self.route_event(event=event, thread_ts=thread_ts)
        routing = _routing_for_effect_context(routing, effect_context)
        routing_assignments = routing.assignments or {}
        routing_visibility_note = (
            _format_direct_mention_visibility_note(routing.personas, routing_assignments)
            if routing.reason == "direct_persona_mentions"
            else _format_routing_visibility_note(routing.personas, routing_assignments)
        )

        initial_peer_results: list[tuple[Persona, PersonaResponseResult]] = []
        chair = next((persona for persona in routing.personas if persona.id == "chair"), None)
        remaining_personas = [persona for persona in routing.personas if persona.id != "chair"]
        web_context: WebResearchContext | None = None
        github_context: WebResearchContext | None = None
        github_owner = _first_persona_with_tool(
            remaining_personas,
            GITHUB_CONTEXT_TOOL_NAME,
            fallback="chair",
        )
        if routing.use_github_live_read and _any_persona_has_tool(routing.personas, GITHUB_CONTEXT_TOOL_NAME):
            try:
                github_context = await self._github_live_read_context(event, thread_ts=thread_ts, persona_id=github_owner)
            except Exception:
                logger.exception("github_live_read_error", extra={"message_ts": event.message_ts, "thread_ts": thread_ts})
        if chair:
            chair_result = await self._respond_as_safely(
                chair,
                event=event,
                thread_ts=thread_ts,
                github_context=github_context,
                routing_visibility_note=routing_visibility_note,
                assignment_prompt=routing_assignments.get("chair"),
            )
            if chair_result:
                initial_peer_results.append((chair, chair_result))

        visual_context: VisualReviewContext | None = None
        visual_failure_notice: str | None = None
        visual_owner = _first_persona_with_tool(
            remaining_personas,
            BROWSER_CAPTURE_TOOL_NAME,
            fallback="design",
        )
        if (
            routing.use_browser_capture
            and self.settings.ai_team_web_capture_enabled
            and _any_persona_has_tool(remaining_personas, BROWSER_CAPTURE_TOOL_NAME)
        ):
            try:
                visual_context = await self._browser_capture_review_context(event, thread_ts, persona_id=visual_owner)
            except Exception as exc:
                visual_failure_notice = (
                    f"Browser screenshot/analysis failed in this turn with {type(exc).__name__}. "
                    "Do not guess the low-level cause unless the error message explicitly says it."
                )
                logger.exception(
                    "browser_screenshot_review_error",
                    extra={
                        "message_ts": event.message_ts,
                        "thread_ts": thread_ts,
                        "error_type": type(exc).__name__,
                    },
                )
                await self._post_web_capture_failure(event, thread_ts, exc, persona_id=visual_owner)
        elif (
            routing.suggest_image_generation
            and self.settings.ai_team_image_generation_enabled
            and _any_persona_has_tool(remaining_personas, IMAGE_GENERATION_TOOL_NAME)
        ):
            await self._post_image_suggestion(event, thread_ts)

        if (
            routing.use_web_search
            and self.settings.ai_team_web_search_enabled
            and _any_persona_has_tool(routing.personas, WEB_SEARCH_TOOL_NAME)
        ):
            try:
                web_owner = _first_persona_with_tool(remaining_personas, WEB_SEARCH_TOOL_NAME, fallback="chair")
                web_context = _merge_web_contexts(
                    web_context,
                    await self._web_research_context(event, thread_ts=thread_ts, persona_id=web_owner),
                )
            except Exception:
                await self._post_web_search_failure(event, thread_ts)

        if (
            len(remaining_personas) > 1
            and (routing.reason == "direct_persona_mentions" or routing.response_mode == "coordinated")
        ):
            await self._respond_as_coordinated_direct_mentions(
                remaining_personas,
                event=event,
                thread_ts=thread_ts,
                web_context=web_context,
                github_context=github_context,
                visual_context=visual_context,
                visual_failure_notice=visual_failure_notice,
                routing_visibility_note=routing_visibility_note,
                routing_assignments=routing_assignments,
            )
            if interactive:
                await self._post_round_housekeeping(event=event, thread_ts=thread_ts, participants=remaining_personas)
            return

        await self._respond_as_team(
            remaining_personas,
            event=event,
            thread_ts=thread_ts,
            web_context=web_context,
            github_context=github_context,
            visual_context=visual_context,
            visual_failure_notice=visual_failure_notice,
            initial_peer_results=initial_peer_results,
            routing_visibility_note=routing_visibility_note,
            routing_assignments=routing_assignments,
        )
        if interactive:
            await self._post_round_housekeeping(event=event, thread_ts=thread_ts, participants=remaining_personas)

    async def _post_round_housekeeping(
        self, *, event: SlackMessageEvent, thread_ts: str, participants: list[Persona]
    ) -> None:
        """Best-effort after a round: distil open loops and score teammate contributions.
        Never let housekeeping break a reply."""
        if _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return
        try:
            await self.update_open_loops(event=event, thread_ts=thread_ts)
        except Exception:
            logger.exception(
                "open_loops_update_error",
                extra={"message_ts": event.message_ts, "thread_ts": thread_ts},
            )
        try:
            await self.assess_round_contributions(event=event, thread_ts=thread_ts, participants=participants)
        except Exception:
            logger.exception(
                "casting_feedback_error",
                extra={"message_ts": event.message_ts, "thread_ts": thread_ts},
            )

    async def _handle_dev_team_request(self, event: SlackMessageEvent, thread_ts: str) -> bool:
        if _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return False
        intent = parse_dev_team_intent(event.text)
        if not intent:
            return False
        if not self.dev_team.configured:
            await self._post_dev_team_text(
                channel_id=event.channel_id,
                thread_ts=thread_ts,
                text="AI Dev Team integration is not configured for this AI Team deployment.",
            )
            return True
        try:
            if intent.action == "status":
                await self._post_dev_team_status(event.channel_id, thread_ts, intent.job_id)
            elif intent.action == "promote":
                await self._post_dev_team_promote(
                    channel_id=event.channel_id,
                    thread_ts=thread_ts,
                    message_ts=event.message_ts,
                    job_id=intent.job_id,
                    requested_by=event.user_id,
                    instruction="",
                    follow_up_status=True,
                    persona_id="architect",
                )
            elif intent.action == "approve":
                await self._resolve_dev_team_job(
                    event.channel_id,
                    thread_ts,
                    intent.job_id,
                    action="approve",
                    actor=event.user_id,
                )
            elif intent.action == "deny":
                await self._resolve_dev_team_job(
                    event.channel_id,
                    thread_ts,
                    intent.job_id,
                    action="deny",
                    actor=event.user_id,
                )
            elif intent.action == "abort":
                await self._resolve_dev_team_job(
                    event.channel_id,
                    thread_ts,
                    intent.job_id,
                    action="abort",
                    actor=event.user_id,
                )
        except AiDevTeamError as exc:
            logger.warning("ai_dev_team_request_failed", extra={"action": intent.action, "error": str(exc)})
            await self._post_dev_team_text(
                channel_id=event.channel_id,
                thread_ts=thread_ts,
                text=f"AI Dev Team request failed: {_truncate_for_slack(str(exc), 500)}",
            )
        return True

    async def handle_dev_team_action(
        self,
        *,
        action_id: str,
        job_id: str,
        approval_id: str | None,
        user_id: str | None,
        channel_id: str,
        thread_ts: str | None,
    ) -> None:
        if not self.settings.is_slack_channel_allowed(channel_id):
            return
        if not self.dev_team.configured:
            await self._post_dev_team_text(
                channel_id=channel_id,
                thread_ts=thread_ts,
                text="AI Dev Team integration is not configured for this AI Team deployment.",
            )
            return
        action = {
            "ai_dev_team_approve_job": "approve",
            "ai_dev_team_deny_job": "deny",
            "ai_dev_team_abort_job": "abort",
        }.get(action_id)
        if not action:
            return
        try:
            await self._resolve_dev_team_job(
                channel_id,
                thread_ts,
                job_id,
                action=action,
                actor=user_id,
                approval_id=approval_id,
            )
        except AiDevTeamError as exc:
            logger.warning("ai_dev_team_action_failed", extra={"action": action, "job_id": job_id, "error": str(exc)})
            error_text = str(exc)
            text = (
                "This AI Dev Team approval button is stale and was not applied. Refresh job status and use the new button."
                if "HTTP 409" in error_text
                else f"AI Dev Team action failed: {_truncate_for_slack(error_text, 500)}"
            )
            await self._post_dev_team_text(
                channel_id=channel_id,
                thread_ts=thread_ts,
                text=text,
            )

    async def handle_invalid_dev_team_action(
        self,
        *,
        action_id: str,
        user_id: str | None,
        channel_id: str,
        thread_ts: str | None,
    ) -> None:
        if not self.settings.is_slack_channel_allowed(channel_id):
            return
        if not self.settings.is_slack_admin_user(user_id):
            text = "Only configured AI Team Slack admins can approve, deny or abort AI Dev Team jobs."
        else:
            action = {
                "ai_dev_team_approve_job": "approval",
                "ai_dev_team_deny_job": "denial",
                "ai_dev_team_abort_job": "abort",
            }.get(action_id, "action")
            text = (
                f"This AI Dev Team {action} button is stale or malformed and was not applied. "
                "Refresh the job status and use the new button."
            )
        await self._post_dev_team_text(channel_id=channel_id, thread_ts=thread_ts, text=text)

    async def _post_dev_team_status(self, channel_id: str, thread_ts: str | None, job_id: str) -> None:
        if not job_id:
            jobs = await self._list_scoped_dev_team_jobs(channel_id=channel_id)
            text = _format_dev_team_job_list(jobs, self.dev_team)
            await self._post_dev_team_text(channel_id=channel_id, thread_ts=thread_ts, text=text)
            return
        response = await self._get_scoped_dev_team_job(job_id, channel_id=channel_id)
        job = _dev_team_job_record(response)
        events = response.get("events") if isinstance(response.get("events"), list) else []
        text = _format_dev_team_status(job, events, self.dev_team)
        approval_id = pending_job_approval_id(response)
        blocks = (
            _dev_team_approval_blocks(
                job_id,
                approval_id=approval_id,
                client=self.dev_team,
                title=str(job.get("title") or ""),
                prompt=str(job.get("prompt") or ""),
                repository=str(job.get("repository") or ""),
            )
            if job.get("status") == "pending_approval" and approval_id
            else None
        )
        await self._post_dev_team_text(channel_id=channel_id, thread_ts=thread_ts, text=text, blocks=blocks)

    async def _post_dev_team_promote(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        message_ts: str | None,
        job_id: str,
        requested_by: str | None,
        instruction: str,
        follow_up_status: bool,
        persona_id: str = "architect",
    ) -> str:
        source_response: dict[str, Any] | None = None
        source_job_id = job_id.strip()
        if not source_job_id:
            source_response = await self._resolve_dev_team_plan_job_from_thread(channel_id=channel_id, thread_ts=thread_ts)
            if not source_response:
                text = (
                    "I could not find a completed AI Dev Team plan job from this Slack thread to promote. "
                    "Include the plan job id, or use the web UI's Promote to build action on the plan job."
                )
                await self._post_dev_team_text(channel_id=channel_id, thread_ts=thread_ts, text=text, persona_id=persona_id)
                return text
            source_job = _dev_team_job_record(source_response)
            source_job_id = str(source_job.get("id") or "").strip()
        if not source_job_id:
            text = "AI Dev Team promote failed: missing source plan job id."
            await self._post_dev_team_text(channel_id=channel_id, thread_ts=thread_ts, text=text, persona_id=persona_id)
            return text
        if source_response is None:
            source_response = await self._get_scoped_dev_team_job(source_job_id, channel_id=channel_id)
        elif not _dev_team_response_matches_channel(source_response, channel_id=channel_id):
            raise DevTeamChannelScopeError(DEV_TEAM_CHANNEL_UNAVAILABLE)
        source_job = _dev_team_job_record(source_response)
        source_events = source_response.get("events") if isinstance(source_response.get("events"), list) else []
        repository = _dev_team_repository_from_job_or_events(source_job, source_events)
        if not repository or not self._dev_team_repo_action_allowed(channel_id=channel_id, repository=repository):
            raise AiDevTeamError(
                "AI Dev Team promotion is disabled for this repository in the current Slack channel. "
                "Configure an exact AI_DEV_TEAM_REPO_CHANNEL_SCOPES entry to enable it."
            )
        response = await self.dev_team.promote_job(
            source_job_id,
            prompt=instruction,
            requested_by=requested_by,
            channel_id=channel_id,
            thread_ts=thread_ts,
            message_ts=message_ts,
            require_approval=True,
        )
        job = _dev_team_job_record(response)
        build_job_id = str(job.get("id") or "").strip()
        status = str(job.get("status") or "unknown").strip()
        approval_id = approval_id_from_creation_response(response)
        build_link = self.dev_team.job_url(build_job_id)
        if response.get("approvalRequired") and build_job_id and not approval_id:
            recovery = (
                f" Open {build_link} or request status for `{build_job_id}` to recover."
                if build_link
                else f" Request status for `{build_job_id}` to recover."
            )
            raise AiDevTeamError(f"AI Dev Team promote response omitted the exact job approval id.{recovery}")
        title = str(job.get("title") or source_job.get("title") or "Promoted build").strip()
        source_link = self.dev_team.job_url(source_job_id)
        source_ref = f"<{source_link}|`{source_job_id}`>" if source_link and source_job_id else f"`{source_job_id}`"
        build_ref = f"<{build_link}|`{build_job_id}`>" if build_link and build_job_id else f"`{build_job_id}`"
        text = (
            f"AI Dev Team build promotion requested: {build_ref} is `{status}`.\n"
            f"Source plan: {source_ref}.\n"
            "Approve the build job to let it run toward the normal build artifacts and PR, if GitHub publishing is available."
        )
        approval_prompt = str(response.get("approvalPrompt") or "").strip() or (
            f"Promote plan job {source_job_id} to a full build."
        )
        blocks = (
            _dev_team_approval_blocks(
                build_job_id,
                approval_id=approval_id,
                client=self.dev_team,
                title=title,
                prompt=approval_prompt,
                repository=repository,
                follow_up_status=follow_up_status,
            )
            if response.get("approvalRequired") and build_job_id and approval_id
            else None
        )
        await self._post_dev_team_text(
            channel_id=channel_id,
            thread_ts=thread_ts,
            text=text,
            blocks=blocks,
            persona_id=persona_id,
        )
        if follow_up_status and build_job_id:
            self._schedule_dev_team_status_watch(
                channel_id=channel_id,
                thread_ts=thread_ts,
                job_id=build_job_id,
                initial_status=status,
                interval_minutes=5,
                persona_id=persona_id,
            )
        return text

    async def _resolve_dev_team_plan_job_from_thread(self, *, channel_id: str, thread_ts: str | None) -> dict[str, Any] | None:
        if not thread_ts:
            return None
        response = await self.dev_team.list_jobs(limit=25)
        jobs = response.get("jobs") if isinstance(response.get("jobs"), list) else []
        for raw in jobs:
            if not isinstance(raw, dict):
                continue
            job = _dev_team_job_record(raw)
            if str(job.get("mode") or "").lower() != "plan":
                continue
            if str(job.get("status") or "").lower() != "completed":
                continue
            candidate_id = str(job.get("id") or "").strip()
            if not candidate_id:
                continue
            try:
                detailed = await self._get_scoped_dev_team_job(candidate_id, channel_id=channel_id)
            except DevTeamChannelScopeError:
                continue
            events = detailed.get("events") if isinstance(detailed.get("events"), list) else []
            if _dev_team_events_match_slack_thread(events, channel_id=channel_id, thread_ts=thread_ts):
                return detailed
        return None

    def _schedule_dev_team_status_watch(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        job_id: str,
        initial_status: str,
        interval_minutes: int,
        persona_id: str = "architect",
    ) -> None:
        if not job_id:
            return
        interval_seconds = max(60, min(60, max(1, interval_minutes)) * 60)
        task = asyncio.create_task(
            self._watch_dev_team_status(
                channel_id=channel_id,
                thread_ts=thread_ts,
                job_id=job_id,
                initial_status=initial_status,
                interval_seconds=interval_seconds,
                persona_id=persona_id,
            )
        )
        self._dev_team_watch_tasks.add(task)
        task.add_done_callback(self._dev_team_watch_tasks.discard)

    async def _watch_dev_team_status(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        job_id: str,
        initial_status: str,
        interval_seconds: int,
        persona_id: str = "architect",
    ) -> None:
        last_signature = (initial_status.lower(), "", "")
        posts = 0
        for _ in range(72):
            await asyncio.sleep(interval_seconds)
            try:
                response = await self._get_scoped_dev_team_job(job_id, channel_id=channel_id)
            except AiDevTeamError as exc:
                logger.warning("ai_dev_team_status_watch_failed", extra={"job_id": job_id, "error": str(exc)})
                continue
            job = _dev_team_job_record(response)
            events = response.get("events") if isinstance(response.get("events"), list) else []
            status = str(job.get("status") or "unknown").lower()
            step = str(job.get("currentStep") or job.get("current_step") or "").strip()
            if status in DEV_TEAM_TERMINAL_STATUSES:
                job, events = await self._dev_team_terminal_events_with_publish_context(
                    job_id,
                    job,
                    events,
                    channel_id=channel_id,
                )
                status = str(job.get("status") or status).lower()
                step = str(job.get("currentStep") or job.get("current_step") or step).strip()
            activity = _latest_dev_team_progress_event(events)
            signature = (status, step, _dev_team_event_signature(activity))
            terminal = status in DEV_TEAM_TERMINAL_STATUSES
            changed = signature != last_signature
            heartbeat = status not in {"pending_approval", "queued"}
            if not (terminal or changed or heartbeat):
                continue
            if terminal:
                text, model_used = await self._dev_team_terminal_watch_report(
                    job=job,
                    events=events,
                    persona_id=persona_id,
                )
                await self._post_dev_team_report_text(
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id=persona_id,
                    model=model_used,
                )
            else:
                await self._post_dev_team_text(
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    text=_format_dev_team_watch_update(job, events, self.dev_team),
                    persona_id=persona_id,
                )
            posts += 1
            last_signature = signature
            if terminal or posts >= DEV_TEAM_STATUS_WATCH_MAX_POSTS:
                return

    async def _dev_team_terminal_watch_report(
        self,
        *,
        job: dict[str, Any],
        events: list[Any],
        persona_id: str,
    ) -> tuple[str, str | None]:
        fallback = _format_dev_team_watch_update(job, events, self.dev_team)
        persona = PERSONAS.get(persona_id) or PERSONAS["architect"]
        context = _dev_team_completion_report_context(job, events, self.dev_team)
        if not context:
            return fallback, None
        budget = self._runtime_model_budget_preflight()
        if not budget.allowed:
            logger.info(
                "ai_dev_team_terminal_report_skipped_budget",
                extra={
                    "job_id": str(job.get("id") or ""),
                    "estimated_usage_usd": budget.estimated_usage_usd,
                    "daily_budget_usd": budget.limit_usd,
                    "budget_local_day": budget.local_day.isoformat(),
                },
            )
            return fallback, None
        model = self.model_for_persona(persona, f"ai-dev-team-terminal-report-{job.get('id') or ''}")
        system = (
            f"You are {persona.display_name}, the AI Team teammate who launched or is watching this "
            "AI Dev Team job. You are posting the terminal Slack report after the job finished. "
            "Use only the completion payload provided by the system; do not invent files, findings, tests, "
            "PRs, costs, or status. Do not mention raw event names, JSON, MCP/tool mechanics, or low-level "
            "streaming details. The bridge will add the job/status/cost/PR header automatically, so do not "
            "repeat that header. Write the useful human report beneath it. For review jobs, include the key "
            "findings, severity/risk where available, evidence, and recommended next actions. For build/full "
            "jobs, include what changed, tests, PR/patch state, risks, and anything needing human follow-up. "
            "For failed or blocked jobs, explain the blocker and next command/action if the payload says so. "
            "Use Slack-friendly bullets and short section headings, not tables. It is fine to be detailed; "
            "the system will split long reports across thread messages. "
            f"{LANGUAGE_RULE}"
        )
        messages = [{"role": "user", "content": context}]
        try:
            response = await self.vertex.chat(
                model=model,
                system=system,
                messages=messages,
                max_tokens=DEV_TEAM_COMPLETION_REPORT_MAX_TOKENS,
                temperature=0.25,
                thinking="low",
            )
            response, _ = await self._continue_if_output_limited(
                response=response,
                model=response.model or model,
                system=system,
                messages=messages,
                requested_max_tokens=DEV_TEAM_COMPLETION_REPORT_MAX_TOKENS,
            )
        except Exception as exc:
            logger.warning(
                "ai_dev_team_terminal_report_draft_failed",
                extra={"job_id": str(job.get("id") or ""), "persona_id": persona.id, "error_type": type(exc).__name__},
            )
            return fallback, None
        text = _slackify_model_text(response.text).strip()
        if not text:
            return fallback, None
        if self.db is not None:
            self.db.record_usage(
                model=response.model,
                persona_id=persona.id,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
                metadata={
                    "kind": "ai_dev_team_terminal_slack_report",
                    "job_id": str(job.get("id") or ""),
                    "status": str(job.get("status") or ""),
                    "mode": str(job.get("mode") or _latest_dev_team_mode(events) or ""),
                },
            )
        header = _format_dev_team_terminal_report_header(job, events, self.dev_team)
        return f"{header}\n\n{text}".strip(), response.model

    async def _dev_team_terminal_events_with_publish_context(
        self,
        job_id: str,
        job: dict[str, Any],
        events: list[Any],
        *,
        channel_id: str,
    ) -> tuple[dict[str, Any], list[Any]]:
        mode = str(job.get("mode") or _latest_dev_team_mode(events) or "").lower()
        status = str(job.get("status") or "").lower()
        if status != "completed" or mode != "full" or _has_dev_team_publish_signal(events):
            return job, events
        for _ in range(6):
            await asyncio.sleep(10)
            try:
                response = await self._get_scoped_dev_team_job(job_id, channel_id=channel_id)
            except AiDevTeamError as exc:
                logger.warning("ai_dev_team_terminal_publish_wait_failed", extra={"job_id": job_id, "error": str(exc)})
                return job, events
            job = _dev_team_job_record(response)
            events = response.get("events") if isinstance(response.get("events"), list) else []
            if _has_dev_team_publish_signal(events):
                return job, events
        return job, events

    async def _resolve_dev_team_job(
        self,
        channel_id: str,
        thread_ts: str | None,
        job_id: str,
        *,
        action: str,
        actor: str | None,
        approval_id: str | None = None,
    ) -> None:
        if action in {"approve", "deny", "abort"} and not self.settings.is_slack_admin_user(actor):
            await self._post_dev_team_text(
                channel_id=channel_id,
                thread_ts=thread_ts,
                text="Only configured AI Team Slack admins can approve, deny or abort AI Dev Team jobs.",
            )
            return
        if not job_id:
            await self._post_dev_team_text(
                channel_id=channel_id,
                thread_ts=thread_ts,
                text=f"Tell me which AI Dev Team job to {action}; include the job id.",
            )
            return
        decision_approval_id = str(approval_id or "").strip()
        if action in {"approve", "deny"} and not decision_approval_id:
            response = await self._get_scoped_dev_team_job(job_id, channel_id=channel_id)
            job = _dev_team_job_record(response)
            decision_approval_id = pending_job_approval_id(response)
            if str(job.get("status") or "") != "pending_approval" or not decision_approval_id:
                await self._post_dev_team_text(
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    text=(
                        f"AI Dev Team job `{job_id}` has no current job approval to {action}. "
                        "The command was not applied; use a fresh approval button or check status."
                    ),
                )
                return
        elif action == "abort":
            # Abort buttons carry a job id but no immutable approval id. Recheck
            # the job's origin channel even for a signed structured interaction
            # so a copied/replayed value cannot broaden mutation scope.
            await self._get_scoped_dev_team_job(job_id, channel_id=channel_id)
        if action == "approve":
            await self.dev_team.approve_job(job_id, approval_id=decision_approval_id, actor=actor)
            text = f"Approved AI Dev Team job `{job_id}`."
        elif action == "deny":
            await self.dev_team.deny_job(job_id, approval_id=decision_approval_id, actor=actor)
            text = f"Denied AI Dev Team job `{job_id}`."
        else:
            await self.dev_team.abort_job(job_id, actor=actor)
            text = f"Aborted AI Dev Team job `{job_id}`."
        await self._post_dev_team_text(channel_id=channel_id, thread_ts=thread_ts, text=text)

    async def _post_dev_team_text(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
        persona_id: str = "architect",
        model: str | None = None,
    ) -> None:
        posted = await self.slack.post_message(
            persona_id=persona_id,
            channel=channel_id,
            thread_ts=thread_ts,
            text=text,
            blocks=blocks,
            model=model,
        )
        output_ts = str(posted.get("ts") or "")
        if output_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=channel_id,
                    message_ts=output_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id=persona_id,
                    raw_event={"source": "ai_dev_team_bridge", "status": "posted", "model": model},
                )
            )

    async def _post_dev_team_report_text(
        self,
        *,
        channel_id: str,
        thread_ts: str | None,
        text: str,
        persona_id: str,
        model: str | None = None,
    ) -> None:
        chunks = _split_dev_team_slack_report(text, max_chars=DEV_TEAM_SLACK_REPORT_CHUNK_CHARS)
        total = len(chunks)
        for index, chunk in enumerate(chunks, start=1):
            suffix = f"\n\n_(AI Dev Team report part {index}/{total})_" if total > 1 else ""
            await self._post_dev_team_text(
                channel_id=channel_id,
                thread_ts=thread_ts,
                text=f"{chunk}{suffix}",
                persona_id=persona_id,
                model=model,
            )

    async def handle_message_deleted(self, *, channel_id: str, message_ts: str) -> None:
        if not self.settings.is_slack_channel_allowed(channel_id):
            return
        if not message_ts:
            return
        result = self.db.delete_slack_message_and_derived_context(channel_id=channel_id, message_ts=message_ts)
        logger.info(
            "slack_message_deleted_context_purged",
            extra={"channel_id": channel_id, "message_ts": message_ts, "result": result},
        )

    def _ensure_automation_schema_if_enabled(self) -> None:
        if self.settings.ai_team_run_migrations:
            self.db.ensure_automation_schema()

    async def _handle_automation_control(self, event: SlackMessageEvent, thread_ts: str) -> bool:
        if _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return False
        control = parse_automation_control(event.text)
        if not control:
            return False
        self._ensure_automation_schema_if_enabled()
        automation = None
        actor_id = (event.user_id or "").strip()
        actor_is_admin = self.settings.is_slack_admin_user(actor_id)
        if control.automation_id:
            if control.action == "activate":
                pending = self.db.find_pending_automation(
                    channel_id=event.channel_id,
                    thread_ts=thread_ts,
                    automation_id=control.automation_id,
                )
                if pending:
                    automation = self.db.set_automation_status(
                        automation_id=str(pending.get("id")),
                        status="active",
                        channel_id=event.channel_id,
                        thread_ts=thread_ts,
                        actor_id=actor_id,
                        actor_is_admin=actor_is_admin,
                    )
            else:
                automation = self.db.set_automation_status(
                    automation_id=control.automation_id,
                    status="cancelled",
                    channel_id=event.channel_id,
                    thread_ts=thread_ts,
                    actor_id=actor_id,
                    actor_is_admin=actor_is_admin,
                )
        else:
            pending = self.db.find_pending_automation(channel_id=event.channel_id, thread_ts=thread_ts)
            if pending:
                automation = self.db.set_automation_status(
                    automation_id=str(pending.get("id")),
                    status="active" if control.action == "activate" else "cancelled",
                    channel_id=event.channel_id,
                    thread_ts=thread_ts,
                    actor_id=actor_id,
                    actor_is_admin=actor_is_admin,
                )
        text = automation_control_text(control.action, automation, language=TEAM_CONFIG.language)
        await self._post_system_message(
            event=event,
            thread_ts=thread_ts,
            text=text,
            status=f"automation_{control.action}",
            metadata={"automation_id": str((automation or {}).get("id") or "")},
        )
        return True

    async def _post_system_message(
        self,
        *,
        event: SlackMessageEvent,
        thread_ts: str,
        text: str,
        status: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        posted = await self.slack.post_message(
            persona_id="chair",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
        )
        output_ts = str(posted.get("ts") or "")
        if output_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=output_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id="chair",
                    raw_event={
                        "generated_by": "system",
                        "status": status,
                        "source_message_ts": event.message_ts,
                        **(metadata or {}),
                    },
                )
            )

    async def run_due_automations(self) -> dict[str, Any]:
        if not self.settings.ai_team_automations_enabled:
            return {"ok": True, "disabled": True, "runs": []}
        self._ensure_automation_schema_if_enabled()
        with self.db.automation_runner_lock() as locked:
            if not locked:
                return {"ok": True, "locked": False, "runs": []}
            due = self.db.due_automations(limit=max(1, self.settings.ai_team_automation_max_due_per_tick))
            runs = []
            for automation in due:
                runs.append(await self._run_automation(automation))
        return {"ok": True, "locked": True, "due": len(due), "runs": runs}

    async def _run_automation(self, automation: AutomationRecord) -> dict[str, Any]:
        run_id = self.db.record_automation_run_start(automation)
        observed_hash = None
        result_hash = None
        try:
            budget = self._runtime_model_budget_preflight()
            if not budget.allowed:
                next_run = next_run_after(
                    schedule_kind=automation.schedule_kind,
                    interval_minutes=automation.interval_minutes,
                    time_of_day=automation.time_of_day,
                    timezone=automation.timezone,
                )
                self.db.complete_automation_run(
                    run_id=run_id,
                    automation_id=automation.id,
                    status="skipped_budget",
                    next_run_at=next_run,
                    metadata={
                        "daily_budget_usd": budget.limit_usd,
                        "estimated_usage_usd": budget.estimated_usage_usd,
                        "budget_local_day": budget.local_day.isoformat(),
                        "budget_timezone": budget.timezone_name,
                    },
                )
                return {"id": automation.id, "status": "skipped_budget", "next_run_at": next_run.isoformat()}
            observation = None
            urls = automation.metadata.get("urls") if isinstance(automation.metadata, dict) else []
            clean_urls = [url for url in urls if isinstance(url, str)]
            if clean_urls:
                observation = await observe_urls(clean_urls)
                observed_hash = observation.digest
                if automation.post_policy == "on_change_or_important" and observed_hash == automation.last_observed_hash:
                    next_run = next_run_after(
                        schedule_kind=automation.schedule_kind,
                        interval_minutes=automation.interval_minutes,
                        time_of_day=automation.time_of_day,
                        timezone=automation.timezone,
                    )
                    self.db.complete_automation_run(
                        run_id=run_id,
                        automation_id=automation.id,
                        status="skipped_unchanged",
                        next_run_at=next_run,
                        observed_hash=observed_hash,
                        metadata={"urls": clean_urls},
                    )
                    return {"id": automation.id, "status": "skipped_unchanged", "next_run_at": next_run.isoformat()}
            prompt = automation_due_prompt(automation, observation)
            result_hash = hashlib.sha256(prompt.encode("utf-8", errors="ignore")).hexdigest()
            event = SlackMessageEvent(
                channel_id=automation.channel_id,
                message_ts=f"automation:{run_id}",
                thread_ts=automation.thread_ts or automation.source_message_ts,
                text=prompt,
                user_id="automation",
                bot_id=None,
                files=[],
                raw_event={
                    "automation_run": True,
                    "automation_id": automation.id,
                    "automation_run_id": run_id,
                    "source": "automation_scheduler",
                },
            )
            await self.handle_message(event)
            next_run = next_run_after(
                schedule_kind=automation.schedule_kind,
                interval_minutes=automation.interval_minutes,
                time_of_day=automation.time_of_day,
                timezone=automation.timezone,
            )
            self.db.complete_automation_run(
                run_id=run_id,
                automation_id=automation.id,
                status="posted",
                next_run_at=next_run,
                result_hash=result_hash,
                observed_hash=observed_hash,
                metadata={"urls": clean_urls},
            )
            return {"id": automation.id, "status": "posted", "next_run_at": next_run.isoformat()}
        except Exception as exc:
            logger.exception("automation_run_error", extra={"automation_id": automation.id, "run_id": run_id})
            next_run = next_run_after(
                schedule_kind=automation.schedule_kind,
                interval_minutes=automation.interval_minutes,
                time_of_day=automation.time_of_day,
                timezone=automation.timezone,
            )
            self.db.complete_automation_run(
                run_id=run_id,
                automation_id=automation.id,
                status="error",
                next_run_at=next_run,
                result_hash=result_hash,
                observed_hash=observed_hash,
                error=f"{type(exc).__name__}: {exc}",
            )
            return {"id": automation.id, "status": "error", "error": type(exc).__name__}

    async def _post_team_roster(self, event: SlackMessageEvent, thread_ts: str) -> None:
        text = _format_team_roster(self)
        posted = await self.slack.post_message(
            persona_id="chair",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
        )
        output_ts = str(posted.get("ts") or "")
        if output_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=output_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id="chair",
                    raw_event={
                        "generated_by": "chair",
                        "status": "team_roster",
                        "source_message_ts": event.message_ts,
                    },
                )
            )

    async def route_event(self, *, event: SlackMessageEvent, thread_ts: str) -> RoutingDecision:
        try:
            selected = await self._chair_route_event(event=event, thread_ts=thread_ts)
        except Exception:
            logger.exception("chair_delegation_tool_error", extra={"message_ts": event.message_ts, "thread_ts": thread_ts})
            return self._fallback_routing_decision(event.text, "chair_delegation_tool_error")
        if not selected.personas:
            return self._fallback_routing_decision(event.text, selected.reason or "empty_chair_delegation")
        if _is_chair_only_routing(selected) and not _should_accept_chair_only_message(event.text):
            try:
                retry = await self._chair_route_event(event=event, thread_ts=thread_ts, quiet_retry=True)
                if retry.personas and not _is_chair_only_routing(retry):
                    return retry
            except Exception:
                logger.exception(
                    "chair_delegation_quiet_retry_error",
                    extra={"message_ts": event.message_ts, "thread_ts": thread_ts},
                )
            return self._fallback_routing_decision(event.text, selected.reason or "quiet_chair_only_delegation")
        return selected

    async def select_personas_for_event(self, *, event: SlackMessageEvent, thread_ts: str) -> list[Persona]:
        return (await self.route_event(event=event, thread_ts=thread_ts)).personas

    async def _direct_mentioned_personas(self, event: SlackMessageEvent) -> list[Persona]:
        persona_user_ids: dict[str, str] = {}
        if "<@" in event.text:
            try:
                persona_user_ids = await self.slack.persona_user_ids()
            except Exception:
                logger.exception("slack_persona_user_id_lookup_error", extra={"message_ts": event.message_ts})
        persona_ids = _direct_persona_ids_from_text(event.text, persona_user_ids=persona_user_ids)
        return [PERSONAS[persona_id] for persona_id in persona_ids]

    def _fallback_routing_decision(self, text: str, reason: str) -> RoutingDecision:
        personas = self.select_personas(text)
        if _should_accept_chair_only_message(text):
            personas = [PERSONAS["chair"]]
        assignments = _fallback_routing_assignments(personas, reason)
        self.db.record_usage(
            model="system/fallback-routing",
            persona_id=None,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=0.0,
            metadata={
                "kind": "fallback_routing",
                "reason": reason,
                "selected_persona_ids": [persona.id for persona in personas],
            },
        )
        return RoutingDecision(
            personas=personas,
            use_web_search=False,
            use_browser_capture=False,
            suggest_image_generation=self.settings.ai_team_image_generation_enabled and _should_suggest_image_generation(text),
            use_github_live_read=False,
            reason=f"fallback_routing:{reason}",
            assignments=assignments,
        )

    def _chair_only_routing_decision(self, reason: str) -> RoutingDecision:
        return RoutingDecision(
            personas=[PERSONAS["chair"]],
            use_web_search=False,
            use_browser_capture=False,
            suggest_image_generation=False,
            use_github_live_read=False,
            reason=reason,
            assignments={
                "chair": (
                    "The delegation tool failed or returned no valid participants. Reply briefly as chair alone, "
                    "be honest that the rest of the team was not involved in this turn, and do not give a deep "
                    "specialist answer on their behalf."
                )
            },
        )

    def select_personas(self, text: str) -> list[Persona]:
        lower = text.lower()
        if ROUND_TABLE_RE.search(text):
            return default_roster()
        selected: list[Persona] = []

        def add(persona_id: str) -> None:
            # Roster-tolerant: the lean roster folds several legacy roles into a
            # parent (growth/user_insight -> product, editor/design -> craft,
            # frontend/sources -> architect). Skip any id that the active config
            # does not define so a slimmer roster never raises.
            persona = PERSONAS.get(persona_id)
            if persona is not None:
                selected.append(persona)

        add("chair")
        if _looks_like_ai_dev_team_request(text):
            owner_id = _preferred_ai_dev_team_owner_id(text)
            if owner_id:
                add(owner_id)
        if any(
            word in lower
            for word in [
                "marketing",
                "growth",
                "market",
                "go-to-market",
                "gtm",
                "sales",
                "acquisition",
                "distribution",
                "launch",
                "copy",
                "landing",
            ]
        ):
            add("growth")
            add("product")
        if EDITOR_RE.search(text):
            add("editor")
            add("craft")
        if SOURCE_RE.search(text):
            add("sources")
            add("architect")
        if USER_INSIGHT_RE.search(text):
            add("user_insight")
            add("product")
        if UI_REVIEW_RE.search(text):
            add("design")
            add("craft")
            if FRONTEND_ENGINEERING_RE.search(text) or FRONTEND_ROLE_RE.search(text):
                add("frontend")
                add("architect")
            add("skeptic")
        elif FRONTEND_ENGINEERING_RE.search(text) or FRONTEND_ROLE_RE.search(text):
            add("frontend")
            add("architect")
        if any(word in lower for word in ["roadmap", "strategy", "pricing", "product"]):
            add("product")
        if ARCHITECT_RE.search(text) or ("codex" in lower and not (FRONTEND_ENGINEERING_RE.search(text) or FRONTEND_ROLE_RE.search(text))):
            add("architect")
        if BUSINESS_RE.search(text):
            add("business")
        if LEGAL_RE.search(text):
            add("legal")
        gpt_advisor_requested = GPT_ADVISOR_RE.search(text)
        if gpt_advisor_requested:
            add("gpt_advisor")
        if ADVISOR_RE.search(text) and not gpt_advisor_requested:
            add("advisor")
        if any(word in lower for word in ["risk", "worry", "skeptic", "privacy", "cost", "problem"]):
            add("skeptic")
        if not any(persona.id != "chair" for persona in selected):
            add("product")
            add("skeptic")
        seen: set[str] = set()
        unique = []
        for persona in selected:
            if persona.id not in seen:
                seen.add(persona.id)
                unique.append(persona)
        return unique

    async def _chair_route_event(
        self,
        *,
        event: SlackMessageEvent,
        thread_ts: str,
        quiet_retry: bool = False,
    ) -> RoutingDecision:
        routing_context = build_context(
            settings=self.settings,
            db=self.db,
            channel_id=event.channel_id,
            thread_ts=thread_ts,
            query=event.text,
            query_embedding=None,
            thread_context_limit=self.settings.ai_team_router_thread_context_limit,
            recent_channel_context_limit=self.settings.ai_team_router_recent_channel_context_limit,
            repo_context_limit=self.settings.ai_team_router_repo_context_limit,
            memory_context_limit=self.settings.ai_team_memory_context_limit,
        )
        roster = "\n".join(
            _routing_roster_line(persona, dev_team_enabled=self.dev_team.configured)
            for persona in routing_roster()
        )
        ai_dev_team_router_rule = _ai_dev_team_router_rule(dev_team_enabled=self.dev_team.configured)
        quiet_retry_instruction = (
            "Important retry: the previous delegation selected only the chair for a non-trivial Slack message. "
            "That makes the room too quiet. Unless the newest message is only a short acknowledgement or pure "
            "team-process clarification, choose at least two non-chair teammates now. "
        ) if quiet_retry else ""
        system_prompt = (
            f"You are {PERSONAS['chair'].display_name} in planning mode for {TEAM_CONFIG.name}. "
            "This planning response is not posted to Slack. You must call the delegate_to_team tool exactly once. "
            f"Response style: {TEAM_CONFIG.response_style or 'lively Slack team'}.\n"
            "That tool call decides the visible Slack turn: which teammates reply, what each selected teammate "
            "should focus on, and which tools this round needs. The system will always post the chair first, then "
            "the selected teammates, with any configured quality/second-opinion teammate last if selected. "
            f"Configured team policy:\n{_router_policy_text()}\n\n"
            f"{ai_dev_team_router_rule}\n\n"
            "You receive routing context including current Slack thread, recent channel conversation, durable "
            "team docs, team memory and repo retrieval. Use that context to understand short follow-ups before "
            "delegating. Selected teammates can call their own private slack_context, automation, github_context, "
            "web_search and browser_capture tools when they need more context or a pending scheduled watcher; tell them to do that in their assignment "
            "instead of guessing or pretending context was already fetched. Compress only the relevant facts into each selected "
            "teammate's prompt so they can answer from a smaller context window. Do not invent context. If "
            "something is an assumption, say so in the teammate prompt. Include exact URLs, repo names, concrete "
            "constraints and requested artefacts when those matter. "
            "Visible replies should use normal role titles, not internal routing labels. "
            "You decide both how many should reply and who they should be: from one focused reply to a full "
            "round-table. Use the configured routing policy and teammate routing hints as the source of truth. "
            "If the AI Dev Team routing rule applies, it overrides the normal multi-person routing defaults: "
            "select exactly one technical tool owner and do not add a second public teammate for support, quality, "
            "information architecture, or status follow-up. "
            "For chair_prompt, write only a short visible framing and hand-off, never the actual specialist "
            "answer, prompt, checklist or plan the user requested. The chair_prompt must never include simulated "
            "teammate sections, raw JSON, delegate_to_team tool calls, teammates arrays, persona_ids, "
            "delegate_prompts or tool flags. Hard tool consistency rule: every teammate you describe as needed, "
            "invited, useful, or assigned in reason/chair_prompt/teammate prompts must also appear in teammates. "
            "If teammates is empty, your reason and chair_prompt must say that no specialist reply is needed. "
            "Round-level shared tool decisions are also your job, but prefer teammate-owned private tools for "
            "specialist context checks. Use use_browser_capture, use_web_search, use_github_live_read and "
            "suggest_image_generation only when shared prefetch for the whole round is clearly useful. "
            f"Image generation is currently {'enabled' if self.settings.ai_team_image_generation_enabled else 'disabled'}; "
            "if disabled, set suggest_image_generation=false. "
            "Set use_github_live_read=true for configured GitHub repositories, GitHub URLs, README/file checks, "
            "current commit/HEAD checks, and short follow-ups like 'check again', 'what about now' or 'sjekk igjen' "
            "when the recent thread identifies the repo. "
            "Call delegate_to_team with: chair_prompt, teammates [{person, prompt}], use_web_search, "
            "use_browser_capture, use_github_live_read, suggest_image_generation, response_mode and reason. If the provider cannot "
            "call tools, return only equivalent JSON using those same field names. "
            f"{quiet_retry_instruction}"
        )
        open_loops_text = ""
        if self.settings.ai_team_open_loops_enabled:
            open_loops_text = _format_open_loops_context(
                self.db.open_loops(
                    event.channel_id, status="open", limit=self.settings.ai_team_open_loops_context_limit
                ),
                limit=self.settings.ai_team_open_loops_context_limit,
            )
        casting_text = ""
        if self.settings.ai_team_casting_feedback_enabled:
            casting_text = _format_persona_usefulness_context(self.db.persona_usefulness(event.channel_id))
        user_message = (
            f"Roster:\n{roster}\n\n"
            f"Routing context:\n{routing_context.prompt_text}\n\n"
            + (f"{open_loops_text}\n\n" if open_loops_text else "")
            + (f"{casting_text}\n\n" if casting_text else "")
            + f"Newest human message:\n{event.text}\n\n"
            "Which team members should reply?"
        )
        response, model_fallback_reason = await self._chat_with_model_fallback(
            requested_model=self.settings.ai_team_chair_router_model.strip() or self.settings.vertex_web_search_model,
            system=system_prompt,
            messages=[
                {
                    "role": "user",
                    "content": user_message,
                }
            ],
            max_tokens=CHAIR_ROUTER_MAX_TOKENS,
            temperature=0.1,
            thinking="minimal",
            tools=CHAIR_DELEGATION_TOOLS,
            tool_config=CHAIR_DELEGATION_TOOL_CONFIG,
        )
        decision = _parse_chair_delegation_response(response)
        raw_ids = _chair_delegation_persona_ids(decision)
        if raw_ids is None:
            self.db.record_usage(
                model=response.model,
                persona_id="chair",
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
                metadata={
                    "kind": "chair_routing",
                    "message_ts": event.message_ts,
                    "status": "invalid_router_json_retrying",
                    "raw_response": response.text[:1000],
                    "fallback_reason": model_fallback_reason,
                },
            )
            retry_response, retry_fallback_reason = await self._chat_with_model_fallback(
                requested_model=self.settings.ai_team_chair_router_model.strip() or self.settings.vertex_web_search_model,
                system=(
                    f"{system_prompt}\n\n"
                    "Repair retry: your previous delegate_to_team payload was invalid, malformed or truncated. "
                    "Retry with only one compact delegate_to_team tool call or one compact JSON object. "
                    "Use 1-4 non-chair teammates unless a full round is truly needed. "
                    "Keep each teammate prompt under 240 characters. No markdown, no explanation."
                ),
                messages=[{"role": "user", "content": user_message}],
                max_tokens=CHAIR_ROUTER_RETRY_MAX_TOKENS,
                temperature=0.0,
                thinking="minimal",
                tools=CHAIR_DELEGATION_TOOLS,
                tool_config=CHAIR_DELEGATION_TOOL_CONFIG,
            )
            response = retry_response
            model_fallback_reason = _join_reasons(model_fallback_reason, retry_fallback_reason, "router_retry")
            decision = _parse_chair_delegation_response(response)
            raw_ids = _chair_delegation_persona_ids(decision)
        if raw_ids is None:
            self.db.record_usage(
                model=response.model,
                persona_id="chair",
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
                metadata={
                    "kind": "chair_routing",
                    "message_ts": event.message_ts,
                    "status": "invalid_router_json",
                    "raw_response": response.text[:1000],
                    "fallback_reason": model_fallback_reason,
                },
            )
            return RoutingDecision(
                personas=[],
                use_web_search=False,
                use_browser_capture=False,
                suggest_image_generation=False,
                use_github_live_read=False,
                reason="invalid_router_json",
                assignments=None,
            )
        max_count = len(routing_roster())
        selected_non_chair: list[str] = []
        selected_skeptic = False
        for raw_id in raw_ids:
            persona_id = _persona_id_from_routing_value(raw_id)
            if persona_id == "skeptic":
                selected_skeptic = True
                continue
            if persona_id in PERSONAS and persona_id != "chair" and persona_id not in selected_non_chair:
                selected_non_chair.append(persona_id)
            if len(selected_non_chair) >= max_count - 1:
                break
        ids = ["chair", *selected_non_chair[: max_count - 1]]
        if selected_skeptic and "skeptic" not in ids:
            ids = [*ids[: max_count - 1], "skeptic"] if len(ids) >= max_count else [*ids, "skeptic"]
        use_web_search = _truthy(decision.get("use_web_search"))
        use_browser_capture = _truthy(decision.get("use_browser_capture"))
        use_github_live_read = _truthy(decision.get("use_github_live_read"))
        suggest_image_generation = (
            self.settings.ai_team_image_generation_enabled
            and _truthy(decision.get("suggest_image_generation"))
            and _should_suggest_image_generation(event.text)
        )
        response_mode = _routing_response_mode(decision)
        reason = str(decision.get("reason") or "").strip()
        assignments = _parse_routing_assignments(decision, ids)
        ids, assignments, reason = _ensure_ai_dev_team_tool_owner(
            ids,
            assignments,
            reason,
            event.text,
            dev_team_enabled=self.dev_team.configured,
            max_count=max_count,
            routing_context=routing_context.prompt_text,
        )
        self.db.record_usage(
            model=response.model,
            persona_id="chair",
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
            metadata={
                "kind": "chair_routing",
                "message_ts": event.message_ts,
                "status": "ok",
                "selected_persona_ids": ids,
                "use_web_search": use_web_search,
                "use_browser_capture": use_browser_capture,
                "use_github_live_read": use_github_live_read,
                "suggest_image_generation": suggest_image_generation,
                "response_mode": response_mode,
                "reason": reason,
                "assignments": assignments,
                "fallback_reason": model_fallback_reason,
            },
        )
        return RoutingDecision(
            personas=[PERSONAS[persona_id] for persona_id in ids],
            use_web_search=use_web_search,
            use_browser_capture=use_browser_capture,
            suggest_image_generation=suggest_image_generation,
            use_github_live_read=use_github_live_read,
            reason=reason,
            assignments=assignments,
            response_mode=response_mode,
        )

    async def _respond_as_team(
        self,
        personas: list[Persona],
        *,
        event: SlackMessageEvent,
        thread_ts: str,
        web_context: WebResearchContext | None = None,
        github_context: WebResearchContext | None = None,
        visual_context: VisualReviewContext | None = None,
        visual_failure_notice: str | None = None,
        initial_peer_results: list[tuple[Persona, PersonaResponseResult]] | None = None,
        routing_visibility_note: str | None = None,
        routing_assignments: dict[str, str] | None = None,
    ) -> None:
        if not personas:
            return
        logger.info(
            "persona_response_team_start",
            extra={
                "message_ts": event.message_ts,
                "thread_ts": thread_ts,
                "persona_ids": [persona.id for persona in personas],
            },
        )
        used_models: list[str] = []
        chair = next((persona for persona in personas if persona.id == "chair"), None)
        remaining_personas = [persona for persona in personas if persona.id != "chair"]
        skeptic_personas = [persona for persona in remaining_personas if persona.id == "skeptic"]
        non_skeptic_personas = [persona for persona in remaining_personas if persona.id != "skeptic"]
        peer_results: list[tuple[Persona, PersonaResponseResult]] = list(initial_peer_results or [])
        if (
            _effect_context_for_event(event) is EffectContext.HUMAN_INTERACTIVE
            and visual_context is None
            and _any_persona_has_tool(remaining_personas, BROWSER_CAPTURE_TOOL_NAME)
        ):
            visual_context = await self._thread_visual_review_context(
                event,
                thread_ts,
                persona_id=_first_persona_with_tool(remaining_personas, BROWSER_CAPTURE_TOOL_NAME, fallback="design"),
            )
        if chair:
            chair_routing_note = routing_visibility_note or _format_routing_visibility_note(personas)
            chair_result = await self._respond_as_safely(
                chair,
                event=event,
                thread_ts=thread_ts,
                web_context=web_context,
                github_context=github_context,
                visual_context=visual_context,
                visual_failure_notice=visual_failure_notice,
                routing_visibility_note=chair_routing_note,
                assignment_prompt=(routing_assignments or {}).get(chair.id),
            )
            if chair_result:
                peer_results.append((chair, chair_result))
        non_skeptic_results = await asyncio.gather(
            *[
                self._respond_as_safely(
                    persona,
                    event=event,
                    thread_ts=thread_ts,
                    web_context=web_context,
                    github_context=github_context,
                    visual_context=visual_context,
                    visual_failure_notice=visual_failure_notice,
                    routing_visibility_note=routing_visibility_note,
                    assignment_prompt=(routing_assignments or {}).get(persona.id),
                )
                for persona in non_skeptic_personas
            ]
        )
        used_models.extend(
            result.model
            for result in non_skeptic_results
            if result and result.persona_id != "chair"
        )
        peer_results.extend(
            (persona, result)
            for persona, result in zip(non_skeptic_personas, non_skeptic_results, strict=False)
            if result
        )
        if (
            _effect_context_for_event(event) is EffectContext.HUMAN_INTERACTIVE
            and visual_context is None
            and skeptic_personas
        ):
            visual_context = await self._thread_visual_review_context(
                event,
                thread_ts,
                persona_id=skeptic_personas[0].id,
            )
        peer_reply_context = _format_peer_reply_context(peer_results)
        for persona in skeptic_personas:
            result = await self._respond_as_safely(
                persona,
                event=event,
                thread_ts=thread_ts,
                web_context=web_context,
                github_context=github_context,
                visual_context=visual_context,
                visual_failure_notice=visual_failure_notice,
                peer_models=used_models,
                peer_reply_context=peer_reply_context,
                routing_visibility_note=routing_visibility_note,
                assignment_prompt=(routing_assignments or {}).get(persona.id),
            )
            if result:
                used_models.append(result.model)

    async def _respond_as_coordinated_direct_mentions(
        self,
        personas: list[Persona],
        *,
        event: SlackMessageEvent,
        thread_ts: str,
        web_context: WebResearchContext | None = None,
        github_context: WebResearchContext | None = None,
        visual_context: VisualReviewContext | None = None,
        visual_failure_notice: str | None = None,
        routing_visibility_note: str | None = None,
        routing_assignments: dict[str, str] | None = None,
    ) -> None:
        if not personas:
            return
        lead = _direct_coordination_lead(personas)
        note_personas = [persona for persona in personas if persona.id != lead.id]
        notes = await asyncio.gather(
            *[
                self._private_direct_mention_note(
                    persona,
                    event=event,
                    thread_ts=thread_ts,
                    web_context=web_context,
                    github_context=github_context,
                    visual_context=visual_context,
                    visual_failure_notice=visual_failure_notice,
                    routing_visibility_note=routing_visibility_note,
                    assignment_prompt=(routing_assignments or {}).get(persona.id),
                )
                for persona in note_personas
            ]
        )
        private_notes = [note for note in notes if note]
        deliberation_notes: list[PrivatePersonaNote] = []
        if self.settings.ai_team_deliberation_enabled and len(private_notes) >= 2:
            # Deliberation pass: each contributor now sees the others' opening takes
            # and reacts (agree / push back / build). Private, not posted to Slack.
            deliberation_results = await asyncio.gather(
                *[
                    self._private_direct_mention_note(
                        note.persona,
                        event=event,
                        thread_ts=thread_ts,
                        web_context=web_context,
                        github_context=github_context,
                        visual_context=visual_context,
                        visual_failure_notice=visual_failure_notice,
                        routing_visibility_note=routing_visibility_note,
                        assignment_prompt=(routing_assignments or {}).get(note.persona.id),
                        peer_reply_context=_format_opening_takes(
                            [other for other in private_notes if other.persona.id != note.persona.id]
                        ),
                    )
                    for note in private_notes
                ]
            )
            deliberation_notes = [note for note in deliberation_results if note]
        if (
            _effect_context_for_event(event) is EffectContext.HUMAN_INTERACTIVE
            and visual_context is None
            and _any_persona_has_tool(personas, BROWSER_CAPTURE_TOOL_NAME)
        ):
            visual_context = await self._thread_visual_review_context(
                event,
                thread_ts,
                persona_id=_first_persona_with_tool(personas, BROWSER_CAPTURE_TOOL_NAME, fallback=lead.id),
            )
        peer_reply_context = _format_coordination_notes(private_notes, deliberation_notes)
        deliberation_clause = (
            " The notes below include a deliberation pass where teammates reacted to each other's opening takes; "
            "your job is to deliver the reconciled answer - resolve genuine disagreement explicitly rather than "
            "averaging it or hiding it."
            if deliberation_notes
            else ""
        )
        assignment = (
            f"{(routing_assignments or {}).get(lead.id, '').strip()}\n\n"
            "Multiple teammates are selected in the same round, but this should be one coordinated Slack answer, not "
            "several independent answers. You are selected as lead for this combined response. Use the private notes "
            "from the other selected teammates below as actual context. Do not claim agreement unless the notes support "
            "it. If there is real disagreement or different emphasis, show that briefly. If the user asks for one "
            f"prompt, message, checklist or plan, deliver one combined copy-ready artifact.{deliberation_clause}"
        ).strip()
        self.db.record_usage(
            model="system/direct-persona-mention-coordination",
            persona_id=None,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=0.0,
            metadata={
                "kind": "direct_persona_mentions_coordination",
                "message_ts": event.message_ts,
                "lead_persona_id": lead.id,
                "note_persona_ids": [note.persona.id for note in private_notes],
                "deliberation_persona_ids": [note.persona.id for note in deliberation_notes],
            },
        )
        await self._respond_as_safely(
            lead,
            event=event,
            thread_ts=thread_ts,
            web_context=web_context,
            github_context=github_context,
            visual_context=visual_context,
            visual_failure_notice=visual_failure_notice,
            peer_reply_context=peer_reply_context,
            routing_visibility_note=routing_visibility_note,
            assignment_prompt=assignment,
        )

    async def _private_direct_mention_note(
        self,
        persona: Persona,
        *,
        event: SlackMessageEvent,
        thread_ts: str,
        web_context: WebResearchContext | None = None,
        github_context: WebResearchContext | None = None,
        visual_context: VisualReviewContext | None = None,
        visual_failure_notice: str | None = None,
        routing_visibility_note: str | None = None,
        assignment_prompt: str | None = None,
        peer_reply_context: str | None = None,
    ) -> PrivatePersonaNote | None:
        try:
            effect_context = _effect_context_for_event(event)
            model = self.model_for_persona(persona, event.message_ts)
            query_embedding = (
                await self._query_embedding(event.text)
                if effect_context is EffectContext.HUMAN_INTERACTIVE
                else None
            )
            retrieved = build_context(
                settings=self.settings,
                db=self.db,
                channel_id=event.channel_id,
                thread_ts=thread_ts,
                query=event.text,
                query_embedding=query_embedding,
                thread_context_limit=self.settings.ai_team_persona_thread_context_limit,
                recent_channel_context_limit=self.settings.ai_team_persona_recent_channel_context_limit,
                repo_context_limit=self.settings.ai_team_persona_repo_context_limit,
                memory_context_limit=self.settings.ai_team_memory_context_limit,
            )
            if peer_reply_context:
                coordination_instruction = (
                    f"You are {persona.display_name}. You already gave your opening take in this round; the other "
                    "teammates' opening takes are included below. This is a private deliberation note, not posted to "
                    "Slack. In 1-4 sentences say where you now AGREE, where you DISAGREE and why, and what you would "
                    "change in the combined answer. Add only signal - if you fully agree, say so briefly. Do not "
                    "repeat your opening take or pretend a conversation that did not happen."
                )
            else:
                coordination_instruction = (
                    f"You are {persona.display_name}. This is a private coordination note for another tagged teammate; "
                    "it will not be posted directly to Slack. Give your concrete contribution, disagreements, caveats "
                    "or preferred wording. Do not pretend you have spoken with the others."
                )
            tool_instruction = _persona_tool_instruction(
                persona,
                dev_team_enabled=False,
                web_search_enabled=self.settings.ai_team_web_search_enabled,
                browser_capture_enabled=self.settings.ai_team_web_capture_enabled,
                effect_context=effect_context,
            )
            system = (
                f"{persona.prompt}\n\n"
                f"{coordination_instruction} "
                f"{BREVITY_RULE} "
                f"{TEAM_CHAT_STYLE_RULE} "
                f"{ACTION_BOUNDARY_RULE} "
                f"{REQUESTED_ARTIFACT_RULE} "
                f"{VISUAL_CONTEXT_RULE} "
                f"{tool_instruction} "
                f"{LANGUAGE_RULE}\n\n"
                f"# Runtime Team Setup\n{RUNTIME_TEAM_SETUP}\n\n"
                f"{retrieved.prompt_text}"
            )
            if peer_reply_context:
                system = f"{system}\n\n{peer_reply_context}"
            if web_context:
                system = f"{system}\n\n{web_context.prompt_text}"
            if github_context:
                system = f"{system}\n\n{github_context.prompt_text}"
            if visual_context:
                system = f"{system}\n\n{visual_context.prompt_text}"
            elif visual_failure_notice:
                system = f"{system}\n\n# Browser Screenshot Failure\n{visual_failure_notice}"
            if routing_visibility_note:
                system = f"{system}\n\n# Actual routing for this turn\n{routing_visibility_note}"
            if assignment_prompt:
                system = f"{system}\n\n# Assignment from the chair for this turn\n{assignment_prompt.strip()}"
            response, model_used, fallback_reason = await self._persona_chat(
                requested_model=model,
                system=system,
                user_text=event.text,
                tool_context=PersonaToolRuntime(
                    persona=persona,
                    event=event,
                    thread_ts=thread_ts,
                    dev_team_enabled=False,
                    effect_context=effect_context,
                ),
            )
            response, language_rewrite_reason = await self._ensure_configured_language_response(
                response=response,
                persona=persona,
                event=event,
                model_used=model_used,
            )
            if language_rewrite_reason:
                fallback_reason = _join_reasons(fallback_reason, language_rewrite_reason)
            text = _slackify_model_text(response.text).strip()
            if not text:
                return None
            cost = estimate_text_cost_usd(model_used, response.input_tokens, response.output_tokens)
            self.db.record_usage(
                model=model_used,
                persona_id=persona.id,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                estimated_cost_usd=cost,
                metadata={
                    "kind": "deliberation_note" if peer_reply_context else "private_direct_mention_note",
                    "message_ts": event.message_ts,
                    "fallback_reason": fallback_reason,
                },
            )
            return PrivatePersonaNote(
                persona=persona,
                result=PersonaResponseResult(persona_id=persona.id, model=model_used, text=text),
            )
        except Exception:
            logger.exception(
                "private_direct_mention_note_error",
                extra={"message_ts": event.message_ts, "thread_ts": thread_ts, "persona_id": persona.id},
            )
            return None

    async def _respond_as_safely(
        self,
        persona: Persona,
        *,
        event: SlackMessageEvent,
        thread_ts: str,
        web_context: WebResearchContext | None = None,
        github_context: WebResearchContext | None = None,
        visual_context: VisualReviewContext | None = None,
        visual_failure_notice: str | None = None,
        peer_models: list[str] | None = None,
        peer_reply_context: str | None = None,
        routing_visibility_note: str | None = None,
        assignment_prompt: str | None = None,
    ) -> PersonaResponseResult | None:
        logger.info(
            "persona_response_start",
            extra={
                "message_ts": event.message_ts,
                "thread_ts": thread_ts,
                "persona_id": persona.id,
            },
        )
        try:
            result = await self._respond_as(
                persona,
                event=event,
                thread_ts=thread_ts,
                web_context=web_context,
                github_context=github_context,
                visual_context=visual_context,
                visual_failure_notice=visual_failure_notice,
                peer_models=peer_models,
                peer_reply_context=peer_reply_context,
                routing_visibility_note=routing_visibility_note,
                assignment_prompt=assignment_prompt,
            )
            logger.info(
                "persona_response_done",
                extra={
                    "message_ts": event.message_ts,
                    "thread_ts": thread_ts,
                    "persona_id": persona.id,
                    "model": result.model,
                },
            )
            return result
        except Exception as exc:
            logger.exception(
                "persona_response_error",
                extra={
                    "message_ts": event.message_ts,
                    "thread_ts": thread_ts,
                    "persona_id": persona.id,
                    "error_type": type(exc).__name__,
                },
            )
            if isinstance(exc, httpx.ConnectError):
                return None
            text = f"I hit an internal error while responding as {persona.display_name} ({type(exc).__name__})."
            try:
                posted = await self.slack.post_message(
                    persona_id=persona.id,
                    channel=event.channel_id,
                    thread_ts=thread_ts,
                    text=text,
                )
                output_ts = str(posted.get("ts") or "")
                if output_ts:
                    self.db.store_message(
                        StoredMessage(
                            channel_id=event.channel_id,
                            message_ts=output_ts,
                            thread_ts=thread_ts,
                            text=text,
                            persona_id=persona.id,
                            raw_event={
                                "generated_by": persona.id,
                                "status": "internal_error",
                                "error_type": type(exc).__name__,
                                "source_message_ts": event.message_ts,
                            },
                        )
                    )
            except Exception:
                return None
            return None

    async def _respond_as(
        self,
        persona: Persona,
        *,
        event: SlackMessageEvent,
        thread_ts: str,
        web_context: WebResearchContext | None = None,
        github_context: WebResearchContext | None = None,
        visual_context: VisualReviewContext | None = None,
        visual_failure_notice: str | None = None,
        peer_models: list[str] | None = None,
        peer_reply_context: str | None = None,
        routing_visibility_note: str | None = None,
        assignment_prompt: str | None = None,
    ) -> PersonaResponseResult:
        effect_context = _effect_context_for_event(event)
        interactive = effect_context is EffectContext.HUMAN_INTERACTIVE
        model = self.model_for_persona(persona, event.message_ts, peer_models=peer_models)
        query_embedding = await self._query_embedding(event.text) if interactive else None
        retrieved = build_context(
            settings=self.settings,
            db=self.db,
            channel_id=event.channel_id,
            thread_ts=thread_ts,
            query=event.text,
            query_embedding=query_embedding,
            thread_context_limit=(
                self.settings.ai_team_chair_thread_context_limit
                if persona.id == "chair"
                else self.settings.ai_team_persona_thread_context_limit
            ),
            recent_channel_context_limit=(
                self.settings.ai_team_chair_recent_channel_context_limit
                if persona.id == "chair"
                else self.settings.ai_team_persona_recent_channel_context_limit
            ),
            repo_context_limit=(
                self.settings.ai_team_chair_repo_context_limit
                if persona.id == "chair"
                else self.settings.ai_team_persona_repo_context_limit
            ),
            memory_context_limit=self.settings.ai_team_memory_context_limit,
            include_team_docs=persona.id != "chair",
        )
        tool_instruction = _persona_tool_instruction(
            persona,
            dev_team_enabled=self.dev_team.configured,
            web_search_enabled=self.settings.ai_team_web_search_enabled,
            browser_capture_enabled=self.settings.ai_team_web_capture_enabled,
            effect_context=effect_context,
        )
        system = (
            f"{persona.prompt}\n\n"
            f"You are posting as {persona.display_name} in a lively Slack team room. "
            f"{BREVITY_RULE} "
            f"{TEAM_CHAT_STYLE_RULE} "
            f"{_persona_ai_dev_team_rule(persona, dev_team_enabled=self.dev_team.configured and interactive)} "
            f"{CHAIR_BOUNDARY_RULE if persona.id == 'chair' else ''} "
            f"{ACTION_BOUNDARY_RULE} "
            f"{REQUESTED_ARTIFACT_RULE} "
            f"{VISUAL_CONTEXT_RULE} "
            f"{tool_instruction} "
            f"{EXPERT_CONSULT_RULE if persona.id != 'chair' and persona.id not in ON_DEMAND_ADVISOR_IDS else ''} "
            "Use Slack-friendly formatting: short paragraphs, bullet lists and *bold* emphasis. "
            "Do not use Markdown tables; rewrite table-like comparisons as bullets. "
            f"{LANGUAGE_RULE}\n\n"
            f"# Runtime Team Setup\n{RUNTIME_TEAM_SETUP}\n\n"
            f"{retrieved.prompt_text}"
        )
        if web_context:
            system = f"{system}\n\n{web_context.prompt_text}"
        if github_context:
            system = f"{system}\n\n{github_context.prompt_text}"
        if visual_context:
            system = f"{system}\n\n{visual_context.prompt_text}"
        elif visual_failure_notice:
            system = f"{system}\n\n# Browser Screenshot Failure\n{visual_failure_notice}"
        if peer_reply_context:
            system = f"{system}\n\n{peer_reply_context}"
        if routing_visibility_note:
            system = f"{system}\n\n# Actual routing for this turn\n{routing_visibility_note}"
        if assignment_prompt:
            system = f"{system}\n\n# Assignment from the chair for this turn\n{assignment_prompt.strip()}"
        response, model_used, fallback_reason = await self._persona_chat(
            requested_model=model,
            system=system,
            user_text=event.text,
            tool_context=PersonaToolRuntime(
                persona=persona,
                event=event,
                thread_ts=thread_ts,
                dev_team_enabled=self.dev_team.configured,
                effect_context=effect_context,
            ),
        )
        response, visual_claim_rewrite_reason = await self._ensure_visual_context_honest_response(
            response=response,
            persona=persona,
            event=event,
            model_used=model_used,
            visual_context=visual_context,
            visual_failure_notice=visual_failure_notice,
        )
        if visual_claim_rewrite_reason:
            fallback_reason = _join_reasons(fallback_reason, visual_claim_rewrite_reason)
        response, url_context_rewrite_reason = await self._ensure_url_context_honest_response(
            response=response,
            persona=persona,
            event=event,
            model_used=model_used,
            web_context=_merge_web_contexts(web_context, github_context),
        )
        if url_context_rewrite_reason:
            fallback_reason = _join_reasons(fallback_reason, url_context_rewrite_reason)
        response, artifact_retry_reason = await self._ensure_requested_artifact_response(
            response=response,
            persona=persona,
            event=event,
            model_used=model_used,
            system=system,
        )
        if artifact_retry_reason:
            fallback_reason = _join_reasons(fallback_reason, artifact_retry_reason)
        response, capability_rewrite_reason = await self._ensure_capability_honest_response(
            response=response,
            persona=persona,
            event=event,
            model_used=model_used,
        )
        if capability_rewrite_reason:
            fallback_reason = _join_reasons(fallback_reason, capability_rewrite_reason)
        response, language_rewrite_reason = await self._ensure_configured_language_response(
            response=response,
            persona=persona,
            event=event,
            model_used=model_used,
        )
        if language_rewrite_reason:
            fallback_reason = _join_reasons(fallback_reason, language_rewrite_reason)
            response, post_language_capability_rewrite_reason = await self._ensure_capability_honest_response(
                response=response,
                persona=persona,
                event=event,
                model_used=model_used,
            )
            if post_language_capability_rewrite_reason:
                fallback_reason = _join_reasons(fallback_reason, post_language_capability_rewrite_reason)
        chair_rewrite_text = _chair_delegation_boundary_rewrite_text(
            response.text,
            routing_visibility_note=routing_visibility_note,
        )
        if persona.id == "chair" and chair_rewrite_text:
            response = ModelResponse(
                text=chair_rewrite_text,
                model=response.model,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                raw=response.raw,
            )
            fallback_reason = _join_reasons(fallback_reason, "chair_delegation_boundary_rewrite")
            self.db.record_usage(
                model="system/chair-delegation-boundary",
                persona_id="chair",
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "chair_delegation_boundary_rewrite",
                    "message_ts": event.message_ts,
                    "source_model": model_used,
                },
            )
        tool_call_leak_rewrite_text = _visible_tool_call_leak_rewrite_text(
            response.text,
            persona=persona,
            routing_visibility_note=routing_visibility_note,
        )
        if tool_call_leak_rewrite_text:
            response = ModelResponse(
                text=tool_call_leak_rewrite_text,
                model=response.model,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                raw=response.raw,
            )
            fallback_reason = _join_reasons(fallback_reason, "visible_tool_call_leak_rewrite")
            self.db.record_usage(
                model="system/visible-tool-call-leak",
                persona_id=persona.id,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "visible_tool_call_leak_rewrite",
                    "message_ts": event.message_ts,
                    "source_model": model_used,
                },
            )
        text = _slackify_model_text(response.text) or "(Ingen respons.)"
        slack_response = await self.slack.post_message(
            persona_id=persona.id,
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
            model=model_used,
        )
        output_ts = str(slack_response.get("ts") or "")
        citations = [
            *retrieved.citations,
            *(web_context.citations if web_context else []),
            *(github_context.citations if github_context else []),
            *(visual_context.citations if visual_context else []),
        ]
        if output_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=output_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id=persona.id,
                    raw_event={
                        "generated_by": persona.id,
                        "model": model_used,
                        "requested_model": model,
                        "fallback_reason": fallback_reason,
                        "citations": citations,
                        "source_message_ts": event.message_ts,
                    },
                )
            )
        cost = estimate_text_cost_usd(model_used, response.input_tokens, response.output_tokens)
        self.db.record_usage(
            model=model_used,
            persona_id=persona.id,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=cost,
            metadata={
                "message_ts": event.message_ts,
                "requested_model": model,
                "fallback_reason": fallback_reason,
                "citations": citations,
            },
        )
        return PersonaResponseResult(persona_id=persona.id, model=model_used, text=text)

    async def _persona_chat(
        self,
        *,
        requested_model: str,
        system: str,
        user_text: str,
        tool_context: PersonaToolRuntime | None = None,
    ) -> tuple[ModelResponse, str, str | None]:
        messages = [{"role": "user", "content": user_text}]
        runtime_tools = (
            _persona_runtime_tools(
                tool_context.persona,
                dev_team_enabled=tool_context.dev_team_enabled,
                web_search_enabled=self.settings.ai_team_web_search_enabled,
                browser_capture_enabled=self.settings.ai_team_web_capture_enabled,
                effect_context=tool_context.effect_context,
            )
            if tool_context
            else None
        )
        runtime_tool_config = (
            _persona_runtime_tool_config(
                tool_context.persona,
                dev_team_enabled=tool_context.dev_team_enabled,
                web_search_enabled=self.settings.ai_team_web_search_enabled,
                browser_capture_enabled=self.settings.ai_team_web_capture_enabled,
                effect_context=tool_context.effect_context,
            )
            if tool_context
            else None
        )
        try:
            response = await self.vertex.chat(
                model=requested_model,
                system=system,
                messages=messages,
                max_tokens=PERSONA_RESPONSE_MAX_TOKENS,
                temperature=0.65,
                thinking="high",
                tools=runtime_tools,
                tool_config=runtime_tool_config,
            )
            tool_note = await self._persona_tool_note_from_response(response, tool_context=tool_context)
            if tool_note:
                messages_with_tool_results = [
                    *messages,
                    {
                        "role": "user",
                        "content": (
                            "# Private Tool Results\n"
                            "Use these private tool results to improve your Slack answer. Do not mention tool-call "
                            "mechanics. Cite URLs, GitHub files or screenshot context when useful. If a tool result "
                            "is insufficient, failed, blocked or unavailable, say that narrowly instead of guessing. "
                            "Never claim a job/check/action started unless the private tool result confirms it with "
                            "a concrete result or job id.\n\n"
                            f"{tool_note}"
                        ),
                    },
                ]
                final_response = await self.vertex.chat(
                    model=requested_model,
                    system=system,
                    messages=messages_with_tool_results,
                    max_tokens=PERSONA_RESPONSE_MAX_TOKENS,
                    temperature=0.6,
                    thinking="high",
                )
                if final_response.text.strip() and not _response_is_provider_refusal(final_response):
                    final_response, continuation_reason = await self._continue_if_output_limited(
                        response=final_response,
                        model=requested_model,
                        system=system,
                        messages=messages_with_tool_results,
                        requested_max_tokens=PERSONA_RESPONSE_MAX_TOKENS,
                    )
                    return final_response, requested_model, _join_reasons("persona_tool_result", continuation_reason)
                fallback = await self._try_persona_fallback_models(
                    requested_model=requested_model,
                    system=system,
                    messages=messages_with_tool_results,
                    fallback_reason=f"provider_refusal_fallback:{requested_model}",
                )
                if fallback:
                    return fallback
            if response.text.strip() and not _response_is_provider_refusal(response):
                response, continuation_reason = await self._continue_if_output_limited(
                    response=response,
                    model=requested_model,
                    system=system,
                    messages=messages,
                    requested_max_tokens=PERSONA_RESPONSE_MAX_TOKENS,
                )
                return response, requested_model, continuation_reason
            if _response_is_provider_refusal(response):
                fallback = await self._try_persona_fallback_models(
                    requested_model=requested_model,
                    system=system,
                    messages=messages,
                    fallback_reason=f"provider_refusal_fallback:{requested_model}",
                )
                if fallback:
                    return fallback
                return _model_failure_response(requested_model, "provider_refusal"), requested_model, "provider_refusal"
            retry = await self.vertex.chat(
                model=requested_model,
                system=system,
                messages=messages,
                max_tokens=_empty_response_retry_max_tokens(requested_model, 1100),
                temperature=0.55,
                thinking=_empty_response_retry_thinking(requested_model),
            )
            if retry.text.strip() and not _response_is_provider_refusal(retry):
                retry, continuation_reason = await self._continue_if_output_limited(
                    response=retry,
                    model=requested_model,
                    system=system,
                    messages=messages,
                    requested_max_tokens=_empty_response_retry_max_tokens(requested_model, 1100),
                )
                return retry, requested_model, _join_reasons("empty_response_retry_lower_thinking", continuation_reason)
            fallback = await self._try_persona_fallback_models(
                requested_model=requested_model,
                system=system,
                messages=messages,
                fallback_reason=f"empty_response_fallback:{requested_model}",
            )
            if fallback:
                return fallback
            return _model_failure_response(requested_model, "empty_response"), requested_model, "empty_response"
        except Exception as exc:
            primary_reason = _provider_error_reason(exc)
            if _is_retryable_provider_error(exc):
                try:
                    retry = await self.vertex.chat(
                        model=requested_model,
                        system=system,
                        messages=messages,
                        max_tokens=PERSONA_RESPONSE_MAX_TOKENS,
                        temperature=0.55,
                        thinking="medium",
                    )
                    if retry.text.strip():
                        retry, continuation_reason = await self._continue_if_output_limited(
                            response=retry,
                            model=requested_model,
                            system=system,
                            messages=messages,
                            requested_max_tokens=PERSONA_RESPONSE_MAX_TOKENS,
                        )
                        return retry, requested_model, _join_reasons(
                            f"provider_retry_after:{primary_reason}",
                            continuation_reason,
                        )
                except Exception as retry_exc:
                    primary_reason = _join_reasons(primary_reason, f"retry_error:{_provider_error_reason(retry_exc)}") or primary_reason
            fallback = await self._try_persona_fallback_models(
                requested_model=requested_model,
                system=system,
                messages=messages,
                fallback_reason=f"provider_error:{primary_reason}",
            )
            if fallback:
                return fallback
            return _model_failure_response(requested_model, primary_reason), requested_model, f"provider_error:{primary_reason}"

    async def _persona_tool_note_from_response(
        self,
        response: ModelResponse,
        *,
        tool_context: PersonaToolRuntime | None,
    ) -> str:
        if not tool_context:
            return ""
        available_tools = set(
            _persona_runtime_tool_names(
                tool_context.persona,
                dev_team_enabled=tool_context.dev_team_enabled,
                web_search_enabled=self.settings.ai_team_web_search_enabled,
                browser_capture_enabled=self.settings.ai_team_web_capture_enabled,
                effect_context=tool_context.effect_context,
            )
        )
        if not available_tools:
            return ""
        notes: list[str] = []
        remaining = MAX_PERSONA_TOOL_CALLS_PER_RESPONSE
        if EXPERT_CONSULT_TOOL_NAME in available_tools and self.settings.ai_team_expert_consult_enabled:
            expert_requests = _persona_tool_requests(response.raw, response.text, EXPERT_CONSULT_TOOL_NAME)
            max_consults = min(max(0, self.settings.ai_team_expert_max_per_response), remaining)
            for request in expert_requests[:max_consults]:
                try:
                    note = await self._consult_expert(
                        request,
                        expert_context=ExpertConsultRuntime(persona=tool_context.persona, event=tool_context.event),
                    )
                except Exception as exc:
                    logger.exception(
                        "expert_consult_error",
                        extra={
                            "message_ts": tool_context.event.message_ts,
                            "persona_id": tool_context.persona.id,
                            "error_type": type(exc).__name__,
                        },
                    )
                    note = (
                        "## Expert consult failed\n"
                        f"The expert check failed with {type(exc).__name__}. Reply with your own judgment and clearly "
                        "flag any uncertainty."
                    )
                if note:
                    notes.append(note)
                    remaining -= 1
                if remaining <= 0:
                    return "\n\n".join(notes).strip()
        if SLACK_CONTEXT_TOOL_NAME in available_tools:
            for request in _persona_tool_requests(response.raw, response.text, SLACK_CONTEXT_TOOL_NAME)[:remaining]:
                note = await self._persona_slack_context_note(request, tool_context=tool_context)
                if note:
                    notes.append(note)
                    remaining -= 1
                if remaining <= 0:
                    return "\n\n".join(notes).strip()
        if AUTOMATION_TOOL_NAME in available_tools:
            for request in _persona_tool_requests(response.raw, response.text, AUTOMATION_TOOL_NAME)[:remaining]:
                note = await self._persona_automation_note(request, tool_context=tool_context)
                if note:
                    notes.append(note)
                    remaining -= 1
                if remaining <= 0:
                    return "\n\n".join(notes).strip()
        if WEB_SEARCH_TOOL_NAME in available_tools and self.settings.ai_team_web_search_enabled:
            for request in _persona_tool_requests(response.raw, response.text, WEB_SEARCH_TOOL_NAME)[:remaining]:
                note = await self._persona_web_search_note(request, tool_context=tool_context)
                if note:
                    notes.append(note)
                    remaining -= 1
                if remaining <= 0:
                    return "\n\n".join(notes).strip()
        if GITHUB_CONTEXT_TOOL_NAME in available_tools:
            for request in _persona_tool_requests(response.raw, response.text, GITHUB_CONTEXT_TOOL_NAME)[:remaining]:
                note = await self._persona_github_context_note(request, tool_context=tool_context)
                if note:
                    notes.append(note)
                    remaining -= 1
                if remaining <= 0:
                    return "\n\n".join(notes).strip()
        if BROWSER_CAPTURE_TOOL_NAME in available_tools and self.settings.ai_team_web_capture_enabled:
            for request in _persona_tool_requests(response.raw, response.text, BROWSER_CAPTURE_TOOL_NAME)[:remaining]:
                note = await self._persona_browser_capture_note(request, tool_context=tool_context)
                if note:
                    notes.append(note)
                    remaining -= 1
                if remaining <= 0:
                    return "\n\n".join(notes).strip()
        if AI_DEV_TEAM_TOOL_NAME in available_tools:
            for request in _persona_tool_requests(response.raw, response.text, AI_DEV_TEAM_TOOL_NAME)[:remaining]:
                note = await self._persona_dev_team_note(request, tool_context=tool_context)
                if note:
                    notes.append(note)
                    remaining -= 1
                if remaining <= 0:
                    return "\n\n".join(notes).strip()

        return "\n\n".join(notes).strip()

    async def _persona_slack_context_note(
        self,
        request: dict[str, Any],
        *,
        tool_context: PersonaToolRuntime,
    ) -> str:
        action = _slack_context_action(request.get("action"))
        count = _bounded_int(request.get("count"), default=12, minimum=1, maximum=40)
        days = _bounded_int(
            request.get("days"),
            default=max(1, self.settings.ai_team_previous_thread_recall_days),
            minimum=1,
            maximum=60,
        )
        channel_id = tool_context.event.channel_id
        thread_ts = tool_context.thread_ts
        try:
            if action == "current_thread":
                messages = self.db.thread_messages(channel_id, thread_ts, limit=count)
                text, citations = format_channel_messages(messages)
                title = "Current Slack thread"
            elif action == "recent_threads":
                thread_limit = _bounded_int(
                    request.get("count"),
                    default=max(1, self.settings.ai_team_previous_thread_recall_limit),
                    minimum=1,
                    maximum=8,
                )
                messages = self.db.previous_thread_messages(
                    channel_id,
                    days=days,
                    thread_limit=thread_limit,
                    messages_per_thread=max(1, self.settings.ai_team_previous_thread_recall_messages_per_thread),
                    exclude_thread_ts=thread_ts,
                )
                text, citations = format_previous_threads(messages)
                title = f"{thread_limit} recent previous Slack thread(s)"
            elif action == "thread":
                requested_thread_ts = _clean_expert_field(request.get("thread_ts"), 80)
                if not requested_thread_ts:
                    return "## Slack context tool failed\nA thread_ts is required for action=thread."
                messages = self.db.thread_messages(channel_id, requested_thread_ts, limit=count)
                text, citations = format_channel_messages(messages)
                title = f"Slack thread {requested_thread_ts}"
            elif action == "search_channel_history":
                query = _clean_expert_field(request.get("query"), 500) or tool_context.event.text[:500]
                terms = _slack_context_search_terms(query)
                if not terms:
                    return "## Slack context tool failed\nNo useful same-channel search terms were provided."
                messages = self.db.search_channel_messages(
                    channel_id,
                    terms=terms,
                    limit=count,
                    exclude_thread_ts=thread_ts,
                    older_than_days=None,
                )
                text, citations = format_channel_messages(messages)
                title = f"Same-channel Slack history search for: {query}"
            else:
                messages = self.db.recent_channel_messages(
                    channel_id,
                    days=days,
                    limit=count,
                    exclude_thread_ts=thread_ts,
                )
                text, citations = format_channel_messages(messages)
                title = f"Recent same-channel Slack messages from the last {days} day(s)"
            self.db.record_usage(
                model="system/persona-slack-context",
                persona_id=tool_context.persona.id,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "persona_slack_context",
                    "message_ts": tool_context.event.message_ts,
                    "action": action,
                    "channel_id": channel_id,
                    "citations": citations[:20],
                },
            )
            if not text.strip():
                return f"## Slack context tool result\n{title}: no matching stored Slack context was found."
            return _truncate_tool_note(
                f"## Slack context tool result\n{title}\n\n{text}",
                PERSONA_TOOL_RESULT_MAX_CHARS,
            )
        except Exception as exc:
            logger.exception(
                "persona_slack_context_error",
                extra={
                    "message_ts": tool_context.event.message_ts,
                    "persona_id": tool_context.persona.id,
                    "action": action,
                    "error_type": type(exc).__name__,
                },
            )
            return f"## Slack context tool failed\nThe Slack context lookup failed with {type(exc).__name__}. Do not guess missing history."

    async def _persona_automation_note(
        self,
        request: dict[str, Any],
        *,
        tool_context: PersonaToolRuntime,
    ) -> str:
        if tool_context.effect_context is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return "## Automation tool blocked\nScheduler reports cannot create nested automations."
        if not self.settings.ai_team_automations_enabled:
            return "## Automation tool failed\nScheduled automations are disabled in this deployment."
        action = str(request.get("action") or "").strip().lower()
        if action != "create_pending":
            return "## Automation tool failed\nUnsupported automation action. Use create_pending."
        title = _clean_expert_field(request.get("title"), 120)
        task_prompt = _clean_expert_field(request.get("task_prompt"), 4000)
        if not title or not task_prompt:
            return "## Automation tool failed\nBoth title and task_prompt are required."
        try:
            draft = _automation_draft_from_tool_request(
                request,
                title=title,
                task_prompt=task_prompt,
                event=tool_context.event,
                thread_ts=tool_context.thread_ts,
                persona_id=tool_context.persona.id,
                default_timezone=self.settings.ai_team_automation_timezone,
                min_interval_minutes=max(1, self.settings.ai_team_automation_min_interval_minutes),
            )
            self._ensure_automation_schema_if_enabled()
            automation_id = self.db.create_automation(
                title=draft.title,
                description=draft.description,
                task_prompt=draft.task_prompt,
                kind=draft.kind,
                schedule_kind=draft.schedule_kind,
                interval_minutes=draft.interval_minutes,
                time_of_day=draft.time_of_day,
                timezone=draft.timezone,
                action_policy=draft.action_policy,
                post_policy=draft.post_policy,
                channel_id=draft.channel_id,
                thread_ts=draft.thread_ts,
                created_by=draft.created_by,
                source_message_ts=draft.source_message_ts,
                next_run_at=draft.next_run_at,
                owner_persona_id=tool_context.persona.id,
                metadata=draft.metadata,
            )
            self.db.record_usage(
                model="system/persona-automation",
                persona_id=tool_context.persona.id,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "persona_automation",
                    "message_ts": tool_context.event.message_ts,
                    "automation_id": automation_id,
                    "schedule_kind": draft.schedule_kind,
                },
            )
            created_text = automation_created_text(automation_id, draft, language=TEAM_CONFIG.language)
            return _truncate_tool_note(
                (
                    "## Automation tool result\n"
                    "Created a pending automation. Tell the user exactly how to activate or cancel it:\n\n"
                    f"{created_text}"
                ),
                PERSONA_TOOL_RESULT_MAX_CHARS,
            )
        except Exception as exc:
            logger.exception(
                "persona_automation_error",
                extra={
                    "message_ts": tool_context.event.message_ts,
                    "persona_id": tool_context.persona.id,
                    "error_type": type(exc).__name__,
                },
            )
            return f"## Automation tool failed\nThe automation could not be created ({type(exc).__name__})."

    async def _persona_web_search_note(
        self,
        request: dict[str, Any],
        *,
        tool_context: PersonaToolRuntime,
    ) -> str:
        if not self.settings.ai_team_web_search_enabled:
            return "## Web/search tool blocked\nPublic web search and URL reading are disabled for this deployment."
        if tool_context.effect_context is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return "## Web/search tool blocked\nScheduler reports use only their pre-collected observation and stored context."
        query = _clean_expert_field(request.get("query"), 1200)
        url = _clean_expert_field(request.get("url"), 1200)
        if url and not query:
            query = f"Read and summarize this public URL for the current Slack question: {url}"
        if not query:
            query = tool_context.event.text[:1200]
        try:
            direct_context = await self._direct_url_read_context(
                tool_context.event,
                urls=[url] if url else None,
                persona_id=tool_context.persona.id,
            ) if url else None
            if direct_context and not _explicit_external_web_search_requested(query):
                return _truncate_tool_note(
                    f"## Web/search tool result\n{direct_context.prompt_text}",
                    PERSONA_TOOL_RESULT_MAX_CHARS,
                )
            response = await self.vertex.web_research(
                model=self.settings.vertex_web_search_model,
                query=f"{query}\n\nCurrent Slack request:\n{tool_context.event.text}",
                preferred_domains=_preferred_web_domains(query),
                max_tokens=900,
            )
            self.db.record_usage(
                model=response.model,
                persona_id=tool_context.persona.id,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
                metadata={
                    "kind": "persona_web_search",
                    "message_ts": tool_context.event.message_ts,
                    "query": query[:500],
                    "source_urls": [source.url for source in response.sources],
                },
            )
            context = _format_web_research(response)
            return _truncate_tool_note(f"## Web/search tool result\n{context}", PERSONA_TOOL_RESULT_MAX_CHARS)
        except Exception as exc:
            logger.exception(
                "persona_web_search_error",
                extra={
                    "message_ts": tool_context.event.message_ts,
                    "persona_id": tool_context.persona.id,
                    "error_type": type(exc).__name__,
                },
            )
            return f"## Web/search tool failed\nThe web/search tool failed with {type(exc).__name__}. Do not claim fresh web access."

    async def _persona_github_context_note(
        self,
        request: dict[str, Any],
        *,
        tool_context: PersonaToolRuntime,
    ) -> str:
        if tool_context.effect_context is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return "## GitHub tool blocked\nScheduler reports cannot refresh or read repositories through persona tools."
        ref = self._github_ref_from_tool_request(request, tool_context=tool_context)
        if not ref:
            return "## GitHub tool failed\nNo configured GitHub repository or URL was identified for this tool call."
        allowed_specs = self.settings.repo_specs_for_channel(tool_context.event.channel_id)
        if not _repo_is_allowed_by_specs(ref.repo, allowed_specs):
            return (
                "## GitHub tool denied\n"
                f"{ref.repo} is not in the configured repository scope for this Slack channel. Do not claim live access."
            )
        if not (self.settings.github_app_id and self.settings.github_app_private_key_pem and self.settings.github_app_installation_id):
            return "## GitHub tool unavailable\nGitHub App credentials are not configured for this deployment."
        try:
            runtime = await self._github_runtime_for_repo(ref.repo)
            refresh = await self._refresh_repo_context_for_live_read(repo=ref.repo, runtime=runtime)
            branch = str(refresh.get("branch") or ref.branch or "").strip()
            commit_sha = str(refresh.get("commit_sha") or "").strip()
            if not branch or not commit_sha:
                branch, commit_sha = await runtime.client.repo_head(ref.repo, runtime.token)
            read = await self._github_live_file_read(
                ref=ref,
                runtime=runtime,
                branch=ref.branch or branch,
                commit_sha=commit_sha,
                index_status=str(refresh.get("status") or "checked"),
            )
            self.db.record_usage(
                model="system/persona-github-context",
                persona_id=tool_context.persona.id,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "persona_github_context",
                    "message_ts": tool_context.event.message_ts,
                    "repo": read.repo,
                    "path": read.path,
                    "commit_sha": read.commit_sha,
                    "status": read.index_status,
                },
            )
            return _truncate_tool_note(
                f"## GitHub tool result\n{_format_github_live_reads([read])}",
                PERSONA_TOOL_RESULT_MAX_CHARS,
            )
        except Exception as exc:
            logger.exception(
                "persona_github_context_error",
                extra={
                    "message_ts": tool_context.event.message_ts,
                    "persona_id": tool_context.persona.id,
                    "repo": ref.repo,
                    "error_type": type(exc).__name__,
                },
            )
            return f"## GitHub tool failed\nThe GitHub tool failed with {type(exc).__name__}. Do not claim live repo access."

    async def _persona_browser_capture_note(
        self,
        request: dict[str, Any],
        *,
        tool_context: PersonaToolRuntime,
    ) -> str:
        if not self.settings.ai_team_web_capture_enabled:
            return "## Browser capture blocked\nBrowser capture is disabled for this deployment."
        if tool_context.effect_context is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return "## Browser capture blocked\nScheduler reports cannot create or rehydrate browser artifacts."
        url = _clean_expert_field(request.get("url"), 1200) or _first_url(tool_context.event.text)
        if not url:
            return "## Browser capture failed\nNo public URL was provided for screenshot capture."
        try:
            visual_context = await self._browser_capture_review_context(
                tool_context.event,
                tool_context.thread_ts,
                url=url,
                persona_id=tool_context.persona.id,
            )
            if not visual_context:
                return "## Browser capture result\nNo screenshots were captured for the URL. Do not claim visual inspection."
            return _truncate_tool_note(
                f"## Browser capture tool result\n{visual_context.prompt_text}",
                PERSONA_TOOL_RESULT_MAX_CHARS,
            )
        except Exception as exc:
            logger.exception(
                "persona_browser_capture_error",
                extra={
                    "message_ts": tool_context.event.message_ts,
                    "persona_id": tool_context.persona.id,
                    "url": url,
                    "error_type": type(exc).__name__,
                },
            )
            return (
                "## Browser capture failed\n"
                f"The screenshot/browser tool failed with {type(exc).__name__}. Do not claim screenshots were reviewed."
            )

    async def _persona_dev_team_note(
        self,
        request: dict[str, Any],
        *,
        tool_context: PersonaToolRuntime,
    ) -> str:
        if tool_context.effect_context is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return "## AI Dev Team blocked\nScheduler reports cannot create, promote or inspect coding jobs."
        if not self.dev_team.configured:
            return "## AI Dev Team unavailable\nThe AI Dev Team bridge is not configured for this deployment."
        action = _ai_dev_team_action_from_request(request)
        job_id = _ai_dev_team_job_id_from_request(request)
        if action == "blocked":
            return "## AI Dev Team action blocked\nThat persona action is not supported; no coding-job request was sent."
        try:
            if action == "list":
                jobs = await self._list_scoped_dev_team_jobs(channel_id=tool_context.event.channel_id)
                return _truncate_tool_note(f"## AI Dev Team jobs\n{_format_dev_team_job_list(jobs, self.dev_team)}", PERSONA_TOOL_RESULT_MAX_CHARS)
            if action == "status":
                if not job_id:
                    jobs = await self._list_scoped_dev_team_jobs(channel_id=tool_context.event.channel_id)
                    return _truncate_tool_note(f"## AI Dev Team jobs\n{_format_dev_team_job_list(jobs, self.dev_team)}", PERSONA_TOOL_RESULT_MAX_CHARS)
                response = await self._get_scoped_dev_team_job(job_id, channel_id=tool_context.event.channel_id)
                job = _dev_team_job_record(response)
                events = response.get("events") if isinstance(response.get("events"), list) else []
                return _truncate_tool_note(f"## AI Dev Team status\n{_format_dev_team_status(job, events, self.dev_team)}", PERSONA_TOOL_RESULT_MAX_CHARS)
            if action == "promote":
                instruction = _clean_ai_dev_team_prompt(request.get("prompt") or request.get("instruction"))
                if len(instruction) > AI_DEV_TEAM_PROMPT_MAX_CHARS:
                    return (
                        "## AI Dev Team promote failed\n"
                        f"The extra build instruction is {len(instruction):,} characters, above the {AI_DEV_TEAM_PROMPT_MAX_CHARS:,} character limit."
                    )
                follow_up_keys = {
                    "follow_up_status",
                    "followUpStatus",
                    "watch_status",
                    "watchStatus",
                    "status_watch",
                    "statusWatch",
                    "status_updates",
                    "statusUpdates",
                    "notify_user",
                    "notifyUser",
                }
                follow_up_status = _ai_dev_team_follow_up_status_from_request(request) or not any(key in request for key in follow_up_keys)
                text = await self._post_dev_team_promote(
                    channel_id=tool_context.event.channel_id,
                    thread_ts=tool_context.thread_ts,
                    message_ts=tool_context.event.message_ts,
                    job_id=job_id,
                    requested_by=tool_context.event.user_id,
                    instruction=instruction,
                    follow_up_status=follow_up_status,
                    persona_id=tool_context.persona.id,
                )
                return _truncate_tool_note(f"## AI Dev Team build promotion\n{text}", PERSONA_TOOL_RESULT_MAX_CHARS)
            if action == "approve":
                return "## AI Dev Team approval blocked\nPersonas cannot approve jobs. A configured Slack admin must approve directly."
            if action == "deny":
                return "## AI Dev Team denial blocked\nPersonas cannot deny jobs. A configured Slack admin must deny directly."
            if action == "abort":
                return "## AI Dev Team abort blocked\nPersonas cannot abort jobs. A configured Slack admin must abort directly."

            prompt = _clean_ai_dev_team_prompt(request.get("prompt") or request.get("task"))
            if not prompt:
                return "## AI Dev Team create failed\nA prompt is required."
            if len(prompt) > AI_DEV_TEAM_PROMPT_MAX_CHARS:
                return (
                    "## AI Dev Team create failed\n"
                    f"The prompt is {len(prompt):,} characters, above the {AI_DEV_TEAM_PROMPT_MAX_CHARS:,} character limit. "
                    "Ask the user or technical owner to split the request instead of silently truncating it."
                )
            repository = _clean_expert_field(
                request.get("repository")
                or request.get("repo")
                or request.get("repo_full_name")
                or request.get("repoFullName"),
                180,
            )
            if not repository or not self._dev_team_repo_action_allowed(
                channel_id=tool_context.event.channel_id,
                repository=repository,
            ):
                return (
                    "## AI Dev Team create blocked\n"
                    "An exact owner/repo is required and must appear in this channel's "
                    "AI_DEV_TEAM_REPO_CHANNEL_SCOPES action allowlist. No job was created."
                )
            follow_up_status = _ai_dev_team_follow_up_status_from_request(request)
            response = await self.dev_team.create_job(
                prompt=prompt,
                repository=repository,
                requested_by=tool_context.event.user_id,
                channel_id=tool_context.event.channel_id,
                thread_ts=tool_context.thread_ts,
                message_ts=tool_context.event.message_ts,
                require_approval=True,
            )
            job = _dev_team_job_record(response)
            job_id = str(job.get("id") or "")
            status = str(job.get("status") or "unknown")
            approval_id = approval_id_from_creation_response(response)
            link = self.dev_team.job_url(job_id)
            if response.get("approvalRequired") and job_id and not approval_id:
                recovery = (
                    f" Open {link} or request status for `{job_id}` to recover."
                    if link
                    else f" Request status for `{job_id}` to recover."
                )
                raise AiDevTeamError(f"AI Dev Team create response omitted the exact job approval id.{recovery}")
            title = str(job.get("title") or prompt).strip()
            job_ref = f"<{link}|`{job_id}`>" if link and job_id else f"`{job_id}`"
            text = f"AI Dev Team job {job_ref} created with status `{status}`.\n{_truncate_for_slack(title, 500)}"
            if follow_up_status:
                text += "\nStatus watch: enabled, compact progress updates plus final result."
            blocks = (
                _dev_team_approval_blocks(
                    job_id,
                    approval_id=approval_id,
                    client=self.dev_team,
                    title=title,
                    prompt=prompt,
                    repository=repository,
                    follow_up_status=follow_up_status,
                )
                if response.get("approvalRequired") and job_id and approval_id
                else None
            )
            await self._post_dev_team_text(
                channel_id=tool_context.event.channel_id,
                thread_ts=tool_context.thread_ts,
                text=text,
                blocks=blocks,
                persona_id=tool_context.persona.id,
            )
            if follow_up_status and job_id:
                self._schedule_dev_team_status_watch(
                    channel_id=tool_context.event.channel_id,
                    thread_ts=tool_context.thread_ts,
                    job_id=job_id,
                    initial_status=status,
                    interval_minutes=5,
                    persona_id=tool_context.persona.id,
                )
            return _truncate_tool_note(f"## AI Dev Team job created\n{text}", PERSONA_TOOL_RESULT_MAX_CHARS)
        except AiDevTeamError as exc:
            logger.warning("persona_ai_dev_team_failed", extra={"action": action, "job_id": job_id, "error": str(exc)})
            return f"## AI Dev Team failed\n{_truncate_for_slack(str(exc), 600)}"

    def _github_ref_from_tool_request(
        self,
        request: dict[str, Any],
        *,
        tool_context: PersonaToolRuntime,
    ) -> GitHubLiveRef | None:
        url = _clean_expert_field(request.get("url"), 1200)
        if url:
            ref = _github_live_ref_from_url(url)
            if ref:
                return ref
        repo = _clean_expert_field(request.get("repo"), 300)
        path = _clean_expert_field(request.get("path"), 1000) or None
        branch = _clean_expert_field(request.get("branch"), 300) or None
        if repo:
            return GitHubLiveRef(repo=repo, path=path, branch=branch, url=url or None)
        allowed_specs = self.settings.repo_specs_for_channel(tool_context.event.channel_id)
        refs = _github_live_refs_from_texts(self._tool_context_texts(tool_context.event, tool_context.thread_ts), allowed_specs)
        return refs[0] if refs else None

    async def _expert_consult_note_from_response(
        self,
        response: ModelResponse,
        *,
        expert_context: ExpertConsultRuntime | None,
    ) -> str:
        if not expert_context:
            return ""
        return await self._persona_tool_note_from_response(
            response,
            tool_context=PersonaToolRuntime(
                persona=expert_context.persona,
                event=expert_context.event,
                thread_ts=expert_context.event.thread_ts or expert_context.event.message_ts,
                dev_team_enabled=False,
                effect_context=_effect_context_for_event(expert_context.event),
            ),
        )

    async def _consult_expert(
        self,
        request: dict[str, Any],
        *,
        expert_context: ExpertConsultRuntime,
    ) -> str:
        expertise = _expertise_from_request(request)
        model_tier = _expert_model_tier_from_request(request)
        model = self._expert_model_for_request(expertise=expertise, model_tier=model_tier)
        question = _clean_expert_field(request.get("question"), 900)
        case_brief = _clean_expert_field(request.get("case_brief"), 2200)
        desired_output = _clean_expert_field(request.get("desired_output"), 500)
        constraints = _clean_expert_constraints(request.get("known_constraints"))
        if not question or not case_brief:
            return ""
        system = (
            "You are a private senior expert consulted by an AI teammate. You are not posting to Slack. "
            "Answer only from the compact case brief and constraints provided here; you do not have the full Slack "
            "thread, repo RAG, screenshots or durable memory. If the brief is insufficient, say what assumption or "
            f"missing fact matters. Be concise, concrete and decision-oriented. {LANGUAGE_RULE}"
        )
        user_text = (
            f"Requesting teammate: {expert_context.persona.display_name}\n"
            f"Expertise lane: {expertise}\n"
            f"Expert model choice requested: {model_tier}\n\n"
            f"Question:\n{question}\n\n"
            f"Compact case brief:\n{case_brief}\n\n"
            f"Known constraints:\n{constraints or '- None provided.'}\n\n"
            f"Desired output:\n{desired_output or 'Short senior second opinion.'}"
        )
        response = await self.vertex.chat(
            model=model,
            system=system,
            messages=[{"role": "user", "content": user_text}],
            max_tokens=EXPERT_CONSULT_MAX_TOKENS,
            temperature=0.25,
            thinking="high",
        )
        text = response.text.strip()
        cost = estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens)
        self.db.record_usage(
            model=response.model,
            persona_id=expert_context.persona.id,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=cost,
            metadata={
                "kind": "expert_consult",
                "message_ts": expert_context.event.message_ts,
                "requesting_persona_id": expert_context.persona.id,
                "expertise": expertise,
                "model_tier": model_tier,
                "requested_model": model,
            },
        )
        if not text:
            return ""
        return (
            f"## Expert consult ({expertise}, {response.model})\n"
            f"{_truncate_for_slack(_slackify_model_text(text), 1800)}"
        )

    def _expert_model_for_request(self, *, expertise: str, model_tier: str) -> str:
        if expertise == "legal":
            return self.settings.ai_team_expert_legal_model
        if model_tier == "opus":
            return self.settings.ai_team_expert_opus_model
        return self.settings.ai_team_expert_senior_model

    async def _continue_if_output_limited(
        self,
        *,
        response: ModelResponse,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        requested_max_tokens: int,
    ) -> tuple[ModelResponse, str | None]:
        hit_output_limit = _response_hit_output_limit(response)
        looks_truncated = _response_looks_probably_truncated(response, requested_max_tokens=requested_max_tokens)
        if not hit_output_limit and not looks_truncated:
            return response, None
        continuation_messages = [
            *messages,
            {"role": "assistant", "content": response.text},
            {
                "role": "user",
                "content": (
                    "Continue exactly where the response was cut off. Do not start over, do not repeat earlier text, "
                    "and end briefly and naturally."
                ),
            },
        ]
        try:
            continuation = await self.vertex.chat(
                model=model,
                system=system,
                messages=continuation_messages,
                max_tokens=PERSONA_CONTINUATION_MAX_TOKENS,
                temperature=0.4,
                thinking=_empty_response_retry_thinking(model),
            )
        except Exception as exc:
            return response, f"output_limit_continuation_failed:{_provider_error_reason(exc)}"
        if not continuation.text.strip():
            return response, "output_limit_continuation_empty"
        return (
            _combine_limited_response_with_continuation(response, continuation),
            "output_limit_continued" if hit_output_limit else "probable_truncation_continued",
        )

    async def _try_persona_fallback_models(
        self,
        *,
        requested_model: str,
        system: str,
        messages: list[dict[str, Any]],
        fallback_reason: str,
    ) -> tuple[ModelResponse, str, str] | None:
        errors: list[str] = []
        for fallback_model in self._fallback_models_for(requested_model):
            try:
                response = await self.vertex.chat(
                    model=fallback_model,
                    system=system,
                    messages=messages,
                    max_tokens=_fallback_max_tokens(fallback_model),
                    temperature=0.55,
                    thinking=_fallback_thinking(fallback_model),
                )
                if response.text.strip() and not _response_is_provider_refusal(response):
                    response, continuation_reason = await self._continue_if_output_limited(
                        response=response,
                        model=fallback_model,
                        system=system,
                        messages=messages,
                        requested_max_tokens=_fallback_max_tokens(fallback_model),
                    )
                    if errors:
                        logger.info(
                            "Persona fallback succeeded after skipped fallback attempts",
                            extra={"requested_model": requested_model, "fallback_model": fallback_model, "errors": errors},
                    )
                    return response, fallback_model, _join_reasons(fallback_reason, continuation_reason) or fallback_reason
                if _response_is_provider_refusal(response):
                    errors.append(f"{fallback_model}:provider_refusal")
                    continue
                errors.append(f"{fallback_model}:empty_response")
            except Exception as exc:
                errors.append(f"{fallback_model}:{_provider_error_reason(exc)}")
        if errors:
            logger.warning(
                "All persona fallback models failed",
                extra={"requested_model": requested_model, "errors": errors},
            )
        return None

    async def _chat_with_model_fallback(
        self,
        *,
        requested_model: str,
        system: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        thinking: str,
        tools: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
    ) -> tuple[ModelResponse, str | None]:
        try:
            response = await self.vertex.chat(
                model=requested_model,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                thinking=thinking,
                tools=tools,
                tool_config=tool_config,
            )
            if _model_response_is_usable(response):
                return response, None
            primary_reason = "provider_refusal" if _response_is_provider_refusal(response) else "empty_response"
        except Exception as exc:
            primary_reason = _provider_error_reason(exc)
        errors: list[str] = []
        for fallback_model in self._fallback_models_for(requested_model):
            try:
                response = await self.vertex.chat(
                    model=fallback_model,
                    system=system,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    thinking=_fallback_thinking(fallback_model, tools=tools),
                    tools=tools,
                    tool_config=tool_config,
                )
                if _model_response_is_usable(response):
                    reason = f"model_fallback:{requested_model}:{primary_reason}->{fallback_model}"
                    if errors:
                        reason = _join_reasons(reason, f"skipped:{'|'.join(errors)}") or reason
                    return response, reason
                if _response_is_provider_refusal(response):
                    errors.append(f"{fallback_model}:provider_refusal")
                    continue
                errors.append(f"{fallback_model}:empty_response")
            except Exception as exc:
                errors.append(f"{fallback_model}:{_provider_error_reason(exc)}")
        raise RuntimeError(
            f"No usable model response for {requested_model} after {primary_reason}; "
            f"fallback errors: {'; '.join(errors) if errors else 'none'}"
        )

    def _persona_fallback_models(self, requested_model: str) -> list[str]:
        return self._fallback_models_for(requested_model)

    def _fallback_models_for(self, requested_model: str) -> list[str]:
        requested = requested_model.strip()
        seen: set[str] = {requested}
        clean_candidates: list[str] = []
        for candidate in self.settings.fallback_model_list:
            model = candidate.strip()
            if not model or model in seen or not _is_supported_chat_model(model):
                continue
            seen.add(model)
            clean_candidates.append(model)
        return clean_candidates

    async def _ensure_configured_language_response(
        self,
        *,
        response: ModelResponse,
        persona: Persona,
        event: SlackMessageEvent,
        model_used: str,
    ) -> tuple[ModelResponse, str | None]:
        if not _team_language_is_bokmal() or not _looks_like_nynorsk(response.text):
            return response, None
        try:
            rewrite = await self.vertex.chat(
                model=model_used,
                system=(
                    f"You are rewriting a Slack response from {persona.display_name}. "
                    "The draft is in, or drifts toward, Norwegian Nynorsk. Rewrite it to natural Norwegian Bokmål. "
                    "Preserve meaning, names, URLs, code, commands, quoted source text, Slack-friendly formatting and "
                    "the original level of detail. Do not add new facts, caveats, citations or section headings. "
                    f"{BREVITY_RULE} Return only the corrected Bokmål response."
                ),
                messages=[{"role": "user", "content": response.text}],
                max_tokens=PERSONA_REWRITE_MAX_TOKENS,
                temperature=0.1,
                thinking="low",
            )
        except Exception:
            return response, None
        self.db.record_usage(
            model=rewrite.model,
            persona_id=persona.id,
            input_tokens=rewrite.input_tokens,
            output_tokens=rewrite.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(rewrite.model, rewrite.input_tokens, rewrite.output_tokens),
            metadata={"kind": "bokmal_language_rewrite", "message_ts": event.message_ts, "source_model": response.model},
        )
        return rewrite if rewrite.text.strip() else response, "bokmal_language_rewrite"

    async def _ensure_visual_context_honest_response(
        self,
        *,
        response: ModelResponse,
        persona: Persona,
        event: SlackMessageEvent,
        model_used: str,
        visual_context: VisualReviewContext | None,
        visual_failure_notice: str | None,
    ) -> tuple[ModelResponse, str | None]:
        if visual_context or visual_failure_notice or not _looks_like_browser_capture_failure_claim(response.text):
            return response, None
        try:
            rewrite = await self.vertex.chat(
                model=model_used,
                system=(
                    f"You are rewriting a Slack response from {persona.display_name}. "
                    "The draft incorrectly claims or implies that automated browser screenshot capture failed, was "
                    "blocked, or was diagnosed. There is no browser screenshot review or browser screenshot failure "
                    "notice for this turn. Remove that claim. Say only that no live screenshots are available in this "
                    "turn, and ask the user for an explicit public URL or uploaded screenshot if visual inspection is "
                    "needed. Do not mention headless blocking, Playwright, browser_capture.py, host validation, or "
                    "manual workarounds unless the user explicitly asks about implementation debugging. "
                    f"{LANGUAGE_RULE} {BREVITY_RULE} Return only the corrected response."
                ),
                messages=[{"role": "user", "content": response.text}],
                max_tokens=PERSONA_REWRITE_MAX_TOKENS,
                temperature=0.1,
                thinking="low",
            )
        except Exception:
            return response, None
        self.db.record_usage(
            model=rewrite.model,
            persona_id=persona.id,
            input_tokens=rewrite.input_tokens,
            output_tokens=rewrite.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(rewrite.model, rewrite.input_tokens, rewrite.output_tokens),
            metadata={"kind": "visual_context_claim_rewrite", "message_ts": event.message_ts, "source_model": response.model},
        )
        return rewrite if rewrite.text.strip() else response, "visual_context_claim_rewrite"

    async def _ensure_url_context_honest_response(
        self,
        *,
        response: ModelResponse,
        persona: Persona,
        event: SlackMessageEvent,
        model_used: str,
        web_context: WebResearchContext | None,
    ) -> tuple[ModelResponse, str | None]:
        if not web_context or (
            "# Direct URL Reading" not in web_context.prompt_text and "# Live GitHub Check" not in web_context.prompt_text
        ):
            return response, None
        if URL_ACCESS_UNAVAILABLE_RE.search(response.text) is None:
            return response, None
        try:
            rewrite = await self.vertex.chat(
                model=model_used,
                system=(
                    f"You are rewriting a Slack response from {persona.display_name}. "
                    "The system already fetched direct public URL content for this turn. The draft incorrectly says "
                    "or implies that the teammate has not seen/read the URL, repo or README, or asks the user to paste "
                    "content that is already available below. Rewrite the answer using the direct URL context. "
                    "If the fetched excerpt is insufficient for a specific detail, say that narrowly, but do not "
                    "claim no access to the URL/repo/page. Do not claim screenshots or visual inspection unless a "
                    "separate browser screenshot section exists. "
                    f"{LANGUAGE_RULE} {BREVITY_RULE} Return only the corrected Slack response.\n\n"
                    f"{web_context.prompt_text}"
                ),
                messages=[{"role": "user", "content": response.text}],
                max_tokens=PERSONA_REWRITE_MAX_TOKENS,
                temperature=0.1,
                thinking="low",
            )
        except Exception:
            return response, None
        self.db.record_usage(
            model=rewrite.model,
            persona_id=persona.id,
            input_tokens=rewrite.input_tokens,
            output_tokens=rewrite.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(rewrite.model, rewrite.input_tokens, rewrite.output_tokens),
            metadata={"kind": "url_context_claim_rewrite", "message_ts": event.message_ts, "source_model": response.model},
        )
        return rewrite if rewrite.text.strip() else response, "url_context_claim_rewrite"

    async def _ensure_requested_artifact_response(
        self,
        *,
        response: ModelResponse,
        persona: Persona,
        event: SlackMessageEvent,
        model_used: str,
        system: str,
    ) -> tuple[ModelResponse, str | None]:
        if not _requested_artifact_appears_missing(event.text, response.text):
            return response, None
        try:
            retry = await self.vertex.chat(
                model=model_used,
                system=(
                    f"{system}\n\n"
                    "# Correction\n"
                    "The previous draft did not produce the requested deliverable. "
                    f"{REQUESTED_ARTIFACT_RULE} "
                    "Return only the corrected Slack response."
                ),
                messages=[{"role": "user", "content": event.text}],
                max_tokens=PERSONA_RESPONSE_MAX_TOKENS,
                temperature=0.2,
                thinking="low",
            )
        except Exception:
            return response, None
        self.db.record_usage(
            model=retry.model,
            persona_id=persona.id,
            input_tokens=retry.input_tokens,
            output_tokens=retry.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(retry.model, retry.input_tokens, retry.output_tokens),
            metadata={"kind": "requested_artifact_retry", "message_ts": event.message_ts, "source_model": response.model},
        )
        return retry if retry.text.strip() else response, "requested_artifact_retry"

    async def _ensure_capability_honest_response(
        self,
        *,
        response: ModelResponse,
        persona: Persona,
        event: SlackMessageEvent,
        model_used: str,
    ) -> tuple[ModelResponse, str | None]:
        if not _looks_like_action_overclaim(response.text):
            return response, None
        try:
            rewrite = await self.vertex.chat(
                model=model_used,
                system=(
                    f"You are rewriting a Slack response from {persona.display_name}. "
                    "Remove misleading claims that the AI team member will personally perform implementation or operations "
                    "work, or that they will post a delayed follow-up later. "
                    f"{ACTION_BOUNDARY_RULE} "
                    f"{LANGUAGE_RULE} Preserve useful technical substance, caveats, human-readable source "
                    "references and Slack-friendly formatting, but do not preserve raw internal repo/source IDs. "
                    f"{BREVITY_RULE} Return only the corrected response."
                ),
                messages=[{"role": "user", "content": response.text}],
                max_tokens=PERSONA_REWRITE_MAX_TOKENS,
                temperature=0.1,
                thinking="low",
            )
        except Exception:
            return response, None
        self.db.record_usage(
            model=rewrite.model,
            persona_id=persona.id,
            input_tokens=rewrite.input_tokens,
            output_tokens=rewrite.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(rewrite.model, rewrite.input_tokens, rewrite.output_tokens),
            metadata={"kind": "capability_boundary_rewrite", "message_ts": event.message_ts, "source_model": response.model},
        )
        return rewrite if rewrite.text.strip() else response, "capability_boundary_rewrite"

    async def _web_research_context(
        self,
        event: SlackMessageEvent,
        *,
        thread_ts: str,
        persona_id: str = "chair",
    ) -> WebResearchContext | None:
        context_urls = self._urls_for_event_context(event, thread_ts)
        direct_context = await self._direct_url_read_context(event, urls=context_urls, persona_id=persona_id)
        if direct_context and context_urls and not _explicit_external_web_search_requested(event.text):
            return direct_context

        query = self._web_research_query(event, thread_ts)
        try:
            response = await self.vertex.web_research(
                model=self.settings.vertex_web_search_model,
                query=query,
                preferred_domains=_preferred_web_domains(event.text),
                max_tokens=900,
            )
        except Exception:
            logger.exception("public_web_research_error", extra={"message_ts": event.message_ts})
            if direct_context:
                return direct_context
            raise
        citations = [_source_citation(source) for source in response.sources]
        self.db.record_usage(
            model=response.model,
            persona_id=persona_id,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
            metadata={
                "kind": "public_web_research",
                "message_ts": event.message_ts,
                "source_urls": [source.url for source in response.sources],
            },
        )
        prompt_text = _format_web_research(response)
        if direct_context and prompt_text.strip():
            return WebResearchContext(
                prompt_text=f"{direct_context.prompt_text}\n\n{prompt_text}",
                citations=[*direct_context.citations, *citations],
            )
        if direct_context:
            return direct_context
        if not prompt_text.strip():
            return None
        return WebResearchContext(prompt_text=prompt_text, citations=citations)

    async def _direct_url_read_context(
        self,
        event: SlackMessageEvent,
        *,
        urls: list[str] | None = None,
        persona_id: str = "chair",
    ) -> WebResearchContext | None:
        urls = list(urls or _urls_in_text(event.text))[:MAX_DIRECT_URL_READS]
        if not urls:
            return None
        reads: list[DirectUrlRead] = []
        async with httpx.AsyncClient(timeout=25.0) as client:
            for url in urls:
                try:
                    read = await _fetch_direct_url_read(client, url)
                except Exception:
                    logger.exception("public_url_read_error", extra={"message_ts": event.message_ts, "url": url})
                    continue
                if read:
                    reads.append(read)
        if not reads:
            return None
        self.db.record_usage(
            model="system/public-url-read",
            persona_id=persona_id,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=0.0,
            metadata={
                "kind": "public_url_read",
                "message_ts": event.message_ts,
                "source_urls": [read.url for read in reads],
            },
        )
        return WebResearchContext(
            prompt_text=_format_direct_url_reads(reads),
            citations=[read.url for read in reads],
        )

    async def _github_live_read_context(
        self,
        event: SlackMessageEvent,
        *,
        thread_ts: str,
        persona_id: str = "chair",
    ) -> WebResearchContext | None:
        allowed_specs = self.settings.repo_specs_for_channel(event.channel_id)
        refs = _github_live_refs_from_texts(self._tool_context_texts(event, thread_ts), allowed_specs)
        if not refs:
            return None
        if not (self.settings.github_app_id and self.settings.github_app_private_key_pem and self.settings.github_app_installation_id):
            return WebResearchContext(
                prompt_text=(
                    "# Live GitHub Check\n"
                    "A live GitHub check was requested, but GitHub App credentials are not configured for this deployment. "
                    "Do not claim fresh repository access in this turn."
                ),
                citations=[],
            )

        reads: list[GitHubLiveRead] = []
        for ref in refs[:MAX_GITHUB_LIVE_REFS]:
            try:
                runtime = await self._github_runtime_for_repo(ref.repo)
                refresh = await self._refresh_repo_context_for_live_read(repo=ref.repo, runtime=runtime)
                branch = str(refresh.get("branch") or ref.branch or "").strip()
                commit_sha = str(refresh.get("commit_sha") or "").strip()
                if not branch or not commit_sha:
                    branch, commit_sha = await runtime.client.repo_head(ref.repo, runtime.token)
                read = await self._github_live_file_read(
                    ref=ref,
                    runtime=runtime,
                    branch=ref.branch or branch,
                    commit_sha=commit_sha,
                    index_status=str(refresh.get("status") or "checked"),
                )
                reads.append(read)
            except Exception as exc:
                logger.exception(
                    "github_live_repo_check_error",
                    extra={"message_ts": event.message_ts, "thread_ts": thread_ts, "repo": ref.repo},
                )
                reads.append(
                    GitHubLiveRead(
                        repo=ref.repo,
                        branch=ref.branch or "",
                        commit_sha="",
                        index_status="error",
                        source_url=ref.url or f"https://github.com/{ref.repo}",
                        path=ref.path,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
        if not reads:
            return None
        self.db.record_usage(
            model="system/github-live-read",
            persona_id=persona_id,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=0.0,
            metadata={
                "kind": "github_live_read",
                "message_ts": event.message_ts,
                "repos": [read.repo for read in reads],
                "commit_shas": [read.commit_sha for read in reads if read.commit_sha],
                "statuses": [read.index_status for read in reads],
            },
        )
        return WebResearchContext(
            prompt_text=_format_github_live_reads(reads),
            citations=[_github_live_citation(read) for read in reads],
        )

    async def _refresh_repo_context_for_live_read(
        self,
        *,
        repo: str,
        runtime: GitHubAppRuntime,
    ) -> dict[str, Any]:
        with self.db.repo_ingestion_lock() as locked:
            if locked:
                return await refresh_repo_context(
                    repo=repo,
                    settings=self.settings,
                    db=self.db,
                    vertex=self.vertex,
                    token=runtime.token,
                    client=runtime.client,
                )
        branch, commit_sha = await runtime.client.repo_head(repo, runtime.token)
        return {
            "status": "busy",
            "branch": branch,
            "commit_sha": commit_sha,
            "reason": "repo ingestion is already running; fetched current HEAD/file without refreshing RAG",
        }

    async def _github_live_file_read(
        self,
        *,
        ref: GitHubLiveRef,
        runtime: GitHubAppRuntime,
        branch: str,
        commit_sha: str,
        index_status: str,
    ) -> GitHubLiveRead:
        try:
            if ref.path:
                file = await runtime.client.text_file(repo=ref.repo, path=ref.path, token=runtime.token, branch=branch)
                title = f"{ref.repo}:{file.path}"
                source_url = ref.url or _github_file_url(ref.repo, file.path, commit_sha)
            else:
                file = await runtime.client.readme_file(repo=ref.repo, token=runtime.token, branch=branch)
                title = f"{ref.repo}:{file.path}"
                source_url = ref.url or f"https://github.com/{ref.repo}/tree/{commit_sha}"
            return GitHubLiveRead(
                repo=ref.repo,
                branch=branch,
                commit_sha=commit_sha,
                index_status=index_status,
                source_url=source_url,
                path=file.path,
                title=title,
                content=_truncate_github_live_text(_normalize_direct_url_text(file.content)),
            )
        except Exception as exc:
            return GitHubLiveRead(
                repo=ref.repo,
                branch=branch,
                commit_sha=commit_sha,
                index_status=index_status,
                source_url=ref.url or f"https://github.com/{ref.repo}/tree/{commit_sha}",
                path=ref.path,
                error=f"Could not fetch {'file ' + ref.path if ref.path else 'README'}: {type(exc).__name__}: {exc}",
            )

    def _urls_for_event_context(self, event: SlackMessageEvent, thread_ts: str) -> list[str]:
        urls: list[str] = []
        for text in self._tool_context_texts(event, thread_ts):
            for url in _urls_in_text(text):
                if url not in urls:
                    urls.append(url)
                if len(urls) >= MAX_DIRECT_URL_READS:
                    return urls
        return urls

    def _web_research_query(self, event: SlackMessageEvent, thread_ts: str) -> str:
        context_lines: list[str] = []
        for text in self._tool_context_texts(event, thread_ts)[1:7]:
            clean = re.sub(r"\s+", " ", text).strip()
            if clean:
                context_lines.append(f"- {clean[:500]}")
        if not context_lines:
            return event.text
        return (
            f"{event.text}\n\n"
            "Recent Slack thread context for this follow-up. Use it only to understand what URL/repo/page the user is asking about:\n"
            + "\n".join(context_lines)
        )

    def _tool_context_texts(self, event: SlackMessageEvent, thread_ts: str) -> list[str]:
        texts = [event.text]
        try:
            messages = self.db.thread_messages(event.channel_id, thread_ts, limit=12)
        except Exception:
            return texts
        for msg in reversed(messages):
            if str(msg.get("message_ts") or "") == event.message_ts:
                continue
            text = str(msg.get("text") or "").strip()
            if text and text not in texts:
                texts.append(text)
        return texts

    async def _post_web_search_failure(self, event: SlackMessageEvent, thread_ts: str) -> None:
        text = (
            "I tried public web search for this message, but the search call failed. "
            "Continuing from live memory and repository context."
        )
        posted = await self.slack.post_message(
            persona_id="chair",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
        )
        output_ts = str(posted.get("ts") or "")
        if output_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=output_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id="chair",
                    raw_event={
                        "source": "public_web_research",
                        "status": "failed",
                        "source_message_ts": event.message_ts,
                    },
                )
            )

    async def _describe_images_with_fallback(
        self,
        *,
        prompt: str,
        images: list[tuple[str, bytes, str]],
    ) -> tuple[ModelResponse, str | None]:
        primary_model = self.settings.vision_model.strip()
        fallback_model = self.settings.vision_fallback_model.strip()
        try:
            response = await self.vertex.describe_images(
                model=primary_model,
                prompt=prompt,
                images=images,
            )
            return response, None
        except Exception as primary_exc:
            if not fallback_model or fallback_model == primary_model:
                raise
            logger.exception(
                "vision_primary_analysis_error",
                extra={
                    "primary_model": primary_model,
                    "fallback_model": fallback_model,
                    "image_count": len(images),
                    "error_type": type(primary_exc).__name__,
                },
            )
            try:
                response = await self.vertex.describe_images(
                    model=fallback_model,
                    prompt=prompt,
                    images=images,
                )
            except Exception as fallback_exc:
                logger.exception(
                    "vision_fallback_analysis_error",
                    extra={
                        "primary_model": primary_model,
                        "fallback_model": fallback_model,
                        "image_count": len(images),
                        "primary_error_type": type(primary_exc).__name__,
                        "fallback_error_type": type(fallback_exc).__name__,
                    },
                )
                raise RuntimeError(
                    f"Vision analysis failed for primary {primary_model} "
                    f"({_provider_error_reason(primary_exc)}) and fallback {fallback_model} "
                    f"({_provider_error_reason(fallback_exc)})"
                ) from fallback_exc
            return response, f"vision_fallback:{primary_model}:{_provider_error_reason(primary_exc)}->{fallback_model}"

    async def _browser_capture_review_context(
        self,
        event: SlackMessageEvent,
        thread_ts: str,
        *,
        url: str | None = None,
        persona_id: str = "design",
    ) -> VisualReviewContext | None:
        target_url = url or _first_url(event.text) or next(iter(self._urls_for_event_context(event, thread_ts)), None)
        if not target_url:
            return None
        lock_key = (event.channel_id, thread_ts, _browser_capture_cache_key(target_url))
        lock = self._browser_capture_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            cached = await self._thread_visual_review_context(
                event,
                thread_ts,
                persona_id=persona_id,
                url=target_url,
            )
            if cached:
                return cached
            return await self._web_ui_review_context(
                event,
                thread_ts,
                url=target_url,
                persona_id=persona_id,
            )

    async def _web_ui_review_context(
        self,
        event: SlackMessageEvent,
        thread_ts: str,
        *,
        url: str | None = None,
        persona_id: str = "design",
    ) -> VisualReviewContext | None:
        url = url or _first_url(event.text) or next(iter(self._urls_for_event_context(event, thread_ts)), None)
        if not url:
            return None
        screenshots = await self._capture_url_screenshots(url)
        if not screenshots:
            return None
        artifacts = []
        upload_failures: list[dict[str, str]] = []
        captured_viewports = {screenshot.label for screenshot in screenshots}
        missing_viewports = [viewport for viewport in ("desktop", "mobile") if viewport not in captured_viewports]
        # Decide which tiles to actually post inline. "summary" keeps one tile per
        # viewport so the thread stays short; "off" posts none; "inline" posts all.
        # Every tile is still stored and analyzed regardless of mode.
        display_mode = (self.settings.ai_team_screenshot_display or "summary").strip().lower()
        if display_mode not in {"summary", "inline", "off"}:
            display_mode = "summary"
        post_indices = _screenshot_post_indices([screenshot.label for screenshot in screenshots], display_mode)
        hidden_count = len(screenshots) - len(post_indices)
        hidden_note_pending = hidden_count > 0
        for idx, screenshot in enumerate(screenshots):
            filename = f"web-{screenshot.label}-{event.message_ts.replace('.', '-')}.png"
            artifact = self.artifacts.store(
                content=screenshot.bytes_data,
                filename=filename,
                mime_type=screenshot.mime_type,
                channel_id=event.channel_id,
                thread_ts=thread_ts,
                source="browser_screenshot",
                prompt=event.text,
                metadata={
                    "url": screenshot.url,
                    "final_url": screenshot.final_url,
                    "title": screenshot.title,
                    "viewport": screenshot.label,
                    "width": screenshot.width,
                    "height": screenshot.height,
                    "scroll_y": screenshot.scroll_y,
                    "page_height": screenshot.page_height,
                    "capture_mode": screenshot.capture_mode,
                    "warning": screenshot.warning,
                    "message_ts": event.message_ts,
                },
            )
            artifacts.append((screenshot, artifact))
            if idx not in post_indices:
                continue
            capture_kind = "full-page" if screenshot.capture_mode == "full_page" else "top"
            warning_suffix = f" ({_truncate_for_slack(screenshot.warning, 120)})" if screenshot.warning else ""
            hidden_suffix = ""
            if hidden_note_pending:
                hidden_suffix = (
                    f" (+{hidden_count} more tile{'s' if hidden_count != 1 else ''} captured for analysis, not shown - "
                    "set AI_TEAM_SCREENSHOT_DISPLAY=inline to show all)"
                )
                hidden_note_pending = False
            try:
                await self.slack.upload_file(
                    persona_id=persona_id,
                    channel=event.channel_id,
                    filename=artifact.filename,
                    content=screenshot.bytes_data,
                    mime_type=screenshot.mime_type,
                    initial_comment=(
                        f"Captured {screenshot.label}-{capture_kind} screenshot "
                        f"({screenshot.width}x{screenshot.height}) for UI review: "
                        f"<{screenshot.final_url}|{_truncate_for_slack(screenshot.title or screenshot.final_url, 80)}>"
                        f"{warning_suffix}{hidden_suffix}"
                    ),
                    thread_ts=thread_ts,
                )
            except Exception as exc:
                logger.exception(
                    "browser_screenshot_upload_error",
                    extra={
                        "message_ts": event.message_ts,
                        "thread_ts": thread_ts,
                        "viewport": screenshot.label,
                        "artifact_uri": artifact.gcs_uri,
                        "error_type": type(exc).__name__,
                    },
                )
                upload_failures.append(
                    {
                        "viewport": screenshot.label,
                        "artifact_uri": artifact.gcs_uri,
                        "error_type": type(exc).__name__,
                        "error": _truncate_for_slack(str(exc), 300),
                    }
                )

        if display_mode == "off" and screenshots and not upload_failures:
            note = (
                f"📸 Captured {len(screenshots)} screenshot{'s' if len(screenshots) != 1 else ''} for analysis "
                "(hidden; set AI_TEAM_SCREENSHOT_DISPLAY=summary or inline to show them)."
            )
            try:
                posted = await self.slack.post_message(
                    persona_id=persona_id, channel=event.channel_id, thread_ts=thread_ts, text=note
                )
                hidden_ts = str(posted.get("ts") or "")
                if hidden_ts:
                    self.db.store_message(
                        StoredMessage(
                            channel_id=event.channel_id,
                            message_ts=hidden_ts,
                            thread_ts=thread_ts,
                            text=note,
                            persona_id=persona_id,
                            raw_event={"source": "browser_screenshot_hidden", "source_message_ts": event.message_ts},
                        )
                    )
            except Exception:
                logger.exception(
                    "browser_screenshot_hidden_note_error",
                    extra={"message_ts": event.message_ts, "thread_ts": thread_ts},
                )

        screenshot_summary = "; ".join(
            f"{screenshot.label} {screenshot.width}x{screenshot.height} ({screenshot.capture_mode})"
            for screenshot in screenshots
        )
        missing_summary = (
            f" Missing viewport captures: {', '.join(missing_viewports)}. Say this explicitly if it limits the review."
            if missing_viewports
            else ""
        )
        fallback_summary = " ".join(screenshot.warning for screenshot in screenshots if screenshot.warning)
        page_text_outline = next(
            (screenshot.text_outline for screenshot in screenshots if screenshot.text_outline),
            "",
        )
        page_text_block = (
            " Ground-truth page text extracted from the DOM (use it for exact wording and labels; do not guess "
            f"copy that is not legible in the image): {_truncate_for_slack(page_text_outline, 1800)}"
            if page_text_outline
            else ""
        )
        try:
            analysis, vision_fallback_reason = await self._describe_images_with_fallback(
                prompt=(
                    "Analyze these live screenshots of a website for the configured workspace. "
                    f"Screenshots actually provided: {screenshot_summary}.{missing_summary} {fallback_summary}{page_text_block} "
                    "Focus only on visible UI/UX: hierarchy, clarity, accessibility, responsive behavior, trust signals, "
                    "visual tone, conversion friction and fit for the product's most important user job. "
                    f"{LANGUAGE_RULE} Be concise: 3-6 concrete points. Do not invent implementation details that are not visible. "
                    f"User request: {event.text}"
                ),
                images=[
                    (f"{screenshot.label} {screenshot.width}x{screenshot.height}", screenshot.bytes_data, screenshot.mime_type)
                    for screenshot in screenshots
                ],
            )
        except Exception as exc:
            logger.exception(
                "browser_screenshot_analysis_error",
                extra={
                    "message_ts": event.message_ts,
                    "thread_ts": thread_ts,
                    "url": url,
                    "artifact_uris": [artifact.gcs_uri for _, artifact in artifacts],
                    "error_type": type(exc).__name__,
                },
            )
            self.db.record_usage(
                model=self.settings.vision_model,
                persona_id=persona_id,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "browser_screenshot_review",
                    "message_ts": event.message_ts,
                    "url": url,
                    "status": "analysis_failed",
                    "error_type": type(exc).__name__,
                    "error": _truncate_for_slack(str(exc), 500),
                    "artifact_uris": [artifact.gcs_uri for _, artifact in artifacts],
                    "slack_upload_failures": upload_failures,
                    "missing_viewports": missing_viewports,
                },
            )
            analysis_text = (
                f"Screenshots were captured and stored, but vision analysis failed with {type(exc).__name__}. "
                "Do not claim detailed visual inspection. Use only the screenshot metadata below, and say a fresh "
                "browser_capture or same-thread retry can re-analyze the stored screenshots once vision is available."
            )
            return VisualReviewContext(
                prompt_text=_format_visual_review(
                    analysis_text,
                    artifacts,
                    upload_failures=upload_failures,
                    missing_viewports=missing_viewports,
                    analysis_available=False,
                ),
                citations=[artifact.gcs_uri for _, artifact in artifacts],
            )
        usage_metadata = {
            "kind": "browser_screenshot_review",
            "message_ts": event.message_ts,
            "url": url,
            "artifact_uris": [artifact.gcs_uri for _, artifact in artifacts],
            "slack_upload_failures": upload_failures,
            "missing_viewports": missing_viewports,
        }
        if vision_fallback_reason:
            usage_metadata["fallback_reason"] = vision_fallback_reason
            usage_metadata["primary_model"] = self.settings.vision_model
        self.db.record_usage(
            model=analysis.model,
            persona_id=persona_id,
            input_tokens=analysis.input_tokens,
            output_tokens=analysis.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(analysis.model, analysis.input_tokens, analysis.output_tokens),
            metadata=usage_metadata,
        )
        try:
            self.db.update_visual_artifact_metadata(
                artifact_ids=[artifact.id for _, artifact in artifacts],
                model=analysis.model,
                metadata={
                    "analysis_text": analysis.text,
                    "analysis_model": analysis.model,
                    "analysis_message_ts": event.message_ts,
                },
            )
        except Exception:
            logger.exception(
                "browser_screenshot_metadata_update_error",
                extra={"message_ts": event.message_ts, "thread_ts": thread_ts},
            )
        if upload_failures:
            try:
                await self._post_web_capture_upload_warning(event, thread_ts, upload_failures, persona_id=persona_id)
            except Exception as exc:
                logger.exception(
                    "browser_screenshot_upload_warning_error",
                    extra={
                        "message_ts": event.message_ts,
                        "thread_ts": thread_ts,
                        "error_type": type(exc).__name__,
                    },
                )
        return VisualReviewContext(
            prompt_text=_format_visual_review(
                analysis.text,
                artifacts,
                upload_failures=upload_failures,
                missing_viewports=missing_viewports,
            ),
            citations=[artifact.gcs_uri for _, artifact in artifacts],
        )

    async def _capture_url_screenshots(self, url: str) -> list[CapturedScreenshot]:
        if not self.settings.ai_team_web_capture_enabled:
            raise RuntimeError("Browser capture is disabled for this deployment")
        return await capture_url_screenshots(url, timeout_ms=self.settings.ai_team_web_capture_timeout_ms)

    async def _thread_visual_review_context(
        self,
        event: SlackMessageEvent,
        thread_ts: str,
        *,
        persona_id: str = "design",
        url: str | None = None,
    ) -> VisualReviewContext | None:
        try:
            artifacts = self.db.latest_visual_artifacts_for_thread(
                channel_id=event.channel_id,
                thread_ts=thread_ts,
                source="browser_screenshot",
                limit=8,
                url=url,
            )
        except Exception:
            logger.exception(
                "thread_visual_artifact_lookup_error",
                extra={"message_ts": event.message_ts, "thread_ts": thread_ts, "persona_id": persona_id},
            )
            return None
        if not artifacts:
            return None
        analysis = _stored_visual_analysis_text(artifacts)
        if not analysis:
            images: list[tuple[str, bytes, str]] = []
            for artifact in artifacts:
                content = self.artifacts.read_bytes(artifact.gcs_uri, max_bytes=self.settings.ai_team_max_image_bytes)
                if content:
                    label = _stored_visual_artifact_label(artifact)
                    images.append((label, content, artifact.mime_type))
            if images:
                try:
                    response, vision_fallback_reason = await self._describe_images_with_fallback(
                        prompt=(
                            "Analyze these previously captured browser screenshots from this same Slack thread. "
                            "Use them as visual context for the newest follow-up only if they refer to the same page or URL. "
                            f"{LANGUAGE_RULE} Be concise: 3-6 concrete UI/UX observations. "
                            f"Newest user request: {event.text}"
                        ),
                        images=images,
                    )
                    analysis = response.text
                    usage_metadata = {
                        "kind": "browser_screenshot_review_rehydrated",
                        "message_ts": event.message_ts,
                        "thread_ts": thread_ts,
                        "artifact_uris": [artifact.gcs_uri for artifact in artifacts],
                    }
                    if vision_fallback_reason:
                        usage_metadata["fallback_reason"] = vision_fallback_reason
                        usage_metadata["primary_model"] = self.settings.vision_model
                    self.db.record_usage(
                        model=response.model,
                        persona_id=persona_id,
                        input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens,
                        estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
                        metadata=usage_metadata,
                    )
                    try:
                        self.db.update_visual_artifact_metadata(
                            artifact_ids=[artifact.id for artifact in artifacts],
                            model=response.model,
                            metadata={
                                "analysis_text": response.text,
                                "analysis_model": response.model,
                                "analysis_message_ts": event.message_ts,
                            },
                        )
                    except Exception:
                        logger.exception(
                            "thread_visual_artifact_metadata_update_error",
                            extra={"message_ts": event.message_ts, "thread_ts": thread_ts},
                        )
                except Exception:
                    logger.exception(
                        "thread_visual_reanalysis_error",
                        extra={"message_ts": event.message_ts, "thread_ts": thread_ts, "persona_id": persona_id},
                    )
        if not analysis:
            analysis = (
                "Stored browser screenshot artifacts exist in this Slack thread, but no vision summary is available. "
                "Use only the screenshot metadata below and avoid detailed visual claims."
            )
        return VisualReviewContext(
            prompt_text=_format_stored_visual_review(analysis, artifacts),
            citations=[artifact.gcs_uri for artifact in artifacts],
        )

    async def _post_web_capture_failure(
        self,
        event: SlackMessageEvent,
        thread_ts: str,
        exc: Exception | None = None,
        *,
        persona_id: str = "design",
    ) -> None:
        error_type = type(exc).__name__ if exc else "UnknownError"
        text = (
            f"Tool status: browser screenshot/analysis for the URL failed ({error_type}). "
            "Continuing from live memory, repository context and any available web search."
        )
        posted = await self.slack.post_message(
            persona_id=persona_id,
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
        )
        output_ts = str(posted.get("ts") or "")
        if output_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=output_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id=persona_id,
                    raw_event={
                        "source": "browser_screenshot",
                        "status": "failed",
                        "error_type": error_type,
                        "error": _truncate_for_slack(str(exc), 500) if exc else "",
                        "source_message_ts": event.message_ts,
                    },
                )
            )

    async def _post_web_capture_upload_warning(
        self,
        event: SlackMessageEvent,
        thread_ts: str,
        upload_failures: list[dict[str, str]],
        *,
        persona_id: str = "design",
    ) -> None:
        labels = ", ".join(failure.get("viewport", "unknown") for failure in upload_failures[:4])
        error_type = upload_failures[0].get("error_type", "UnknownError") if upload_failures else "UnknownError"
        text = (
            f"I captured and analyzed browser screenshots, but Slack file upload failed ({error_type}: {labels}). "
            "The design review still uses the screenshots."
        )
        posted = await self.slack.post_message(
            persona_id=persona_id,
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
        )
        output_ts = str(posted.get("ts") or "")
        if output_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=output_ts,
                    thread_ts=thread_ts,
                            text=text,
                    persona_id=persona_id,
                    raw_event={
                        "source": "browser_screenshot_upload",
                        "status": "failed",
                        "failures": upload_failures,
                        "source_message_ts": event.message_ts,
                    },
                )
            )

    def model_for_persona(self, persona: Persona, seed: str, *, peer_models: list[str] | None = None) -> str:
        override = self.settings.model_override_for_persona(persona.id)
        if override:
            return override
        if persona.model:
            return persona.model
        if persona.model_kind == "architect":
            return self.settings.utility_model
        if persona.model_kind == "skeptic":
            models = [model for model in self.settings.skeptic_model_list if _is_supported_chat_model(model)]
            if models:
                cross_family_model = _cross_family_skeptic_model(
                    candidates=models,
                    peer_models=peer_models or [],
                    seed=seed,
                )
                if cross_family_model:
                    return cross_family_model
                idx = int(hashlib.sha256(seed.encode("utf-8")).hexdigest(), 16) % len(models)
                return models[idx]
        return self.settings.utility_model

    async def _query_embedding(self, text: str) -> str | None:
        model = self.settings.ai_team_embedding_model.strip()
        if not text.strip() or not model:
            return None
        try:
            vectors = await self.vertex.embed_texts(
                [text[:8000]],
                model=model,
                task_type="RETRIEVAL_QUERY",
            )
        except Exception:
            return None
        if not vectors:
            return None
        vector = vectors[0]
        if self.settings.ai_team_embedding_vector_dimensions > 0:
            vector = vector[: self.settings.ai_team_embedding_vector_dimensions]
        return "[" + ",".join(str(float(item)) for item in vector) + "]"

    async def _handle_files(self, event: SlackMessageEvent, thread_ts: str, *, persona_id: str = "product") -> None:
        if _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return
        for raw_file in event.files:
            file_id = str(raw_file.get("id") or "")
            if not file_id:
                continue
            info = await self.slack.get_file_info(file_id)
            if not info.mimetype.startswith("image/"):
                continue
            if info.size and info.size > self.settings.ai_team_max_image_bytes:
                await self.slack.post_message(
                    persona_id=persona_id,
                    channel=event.channel_id,
                    thread_ts=thread_ts,
                    text=(
                        f"I skipped `{info.name}` because it is larger than the configured image limit "
                        f"({self.settings.ai_team_max_image_bytes} bytes)."
                    ),
                )
                continue
            content = await self.slack.download_file(info, max_bytes=self.settings.ai_team_max_image_bytes)
            self.artifacts.store(
                content=content,
                filename=info.name,
                mime_type=info.mimetype,
                channel_id=event.channel_id,
                thread_ts=thread_ts,
                source="slack_upload",
                slack_file_id=info.id,
                metadata={"message_ts": event.message_ts},
            )
            analysis, vision_fallback_reason = await self._describe_images_with_fallback(
                prompt=(
                    "Analyze this internal mockup or screenshot for the configured workspace. "
                    f"{LANGUAGE_RULE} Focus on product clarity, user value, UX issues, "
                    "market implications and concrete improvements."
                ),
                images=[(info.name, content, info.mimetype)],
            )
            await self.slack.post_message(
                persona_id=persona_id,
                channel=event.channel_id,
                thread_ts=thread_ts,
                text=analysis.text or "I received the image, but the model returned no analysis.",
            )
            usage_metadata = {"slack_file_id": file_id, "kind": "image_analysis"}
            if vision_fallback_reason:
                usage_metadata["fallback_reason"] = vision_fallback_reason
                usage_metadata["primary_model"] = self.settings.vision_model
            self.db.record_usage(
                model=analysis.model,
                persona_id=persona_id,
                input_tokens=analysis.input_tokens,
                output_tokens=analysis.output_tokens,
                estimated_cost_usd=estimate_text_cost_usd(
                    analysis.model,
                    analysis.input_tokens,
                    analysis.output_tokens,
                ),
                metadata=usage_metadata,
            )

    async def _post_image_suggestion(self, event: SlackMessageEvent, thread_ts: str) -> None:
        prompt = (
            "Create one internal visual draft for this project discussion. "
            "Prioritize practical UI/marketing clarity and avoid presenting the project as official unless it is. "
            f"User request: {event.text}"
        )
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "I can generate a visual draft for this thread."}},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Generate draft"},
                        "action_id": "generate_image",
                        "value": prompt[:1900],
                    }
                ],
            },
        ]
        await self.slack.post_message(
            persona_id="chair",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text="I can generate a visual draft for this thread.",
            blocks=blocks,
        )

    async def generate_image_from_action(self, *, channel_id: str, thread_ts: str | None, prompt: str) -> None:
        if not channel_id or not self.settings.is_slack_channel_allowed(channel_id):
            logger.warning("image_generation_blocked_channel", extra={"channel_id": channel_id})
            return
        if not self.settings.ai_team_image_generation_enabled:
            await self.slack.post_message(
                persona_id="growth",
                channel=channel_id,
                thread_ts=thread_ts,
                text="Image generation is not configured for this AI team deployment.",
            )
            return
        budget = self._runtime_model_budget_preflight()
        if not budget.allowed:
            await self.slack.post_message(
                persona_id="growth",
                channel=channel_id,
                thread_ts=thread_ts,
                text=(
                    f"Image generation was not started because the estimated runtime-model budget limit "
                    f"of ${budget.limit_usd:.2f} has been reached for {budget.local_day.isoformat()} "
                    f"({budget.timezone_name})."
                ),
            )
            return
        image = await self.vertex.generate_image(model=self.settings.image_generation_model, prompt=prompt)
        self.db.record_usage(
            model=image.model,
            persona_id="growth",
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=self.settings.ai_team_image_estimated_cost_usd,
            metadata={
                "kind": "image_generation_fixed_estimate",
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "estimate_source": "AI_TEAM_IMAGE_ESTIMATED_COST_USD",
                "provider_reported_tokens": False,
                "provider_reported_cost": False,
            },
        )
        artifact = self.artifacts.store(
            content=image.bytes_data,
            filename="ai-team-draft.png",
            mime_type=image.mime_type,
            channel_id=channel_id,
            thread_ts=thread_ts,
            source="vertex_generated",
            prompt=prompt,
            model=image.model,
        )
        await self.slack.upload_file(
            persona_id="growth",
            channel=channel_id,
            filename=artifact.filename,
            content=image.bytes_data,
            mime_type=image.mime_type,
            initial_comment=f"Generated draft saved as `{artifact.gcs_uri}`.",
            thread_ts=thread_ts,
        )

    def _github_client(self) -> GitHubAppClient:
        return GitHubAppClient(
            app_id=self.settings.github_app_id,
            private_key_pem=self.settings.github_app_private_key_pem,
            installation_id=self.settings.github_app_installation_id,
        )

    async def _github_runtime_for_repo(self, repo: str) -> GitHubAppRuntime:
        if self.settings.github_additional_apps.strip():
            return await github_runtime_for_repo(self.settings, repo)
        github = self._github_client()
        token_for_repo = getattr(github, "installation_token_for_repo", None)
        token = (
            await token_for_repo(repo)
            if callable(token_for_repo)
            else await github.installation_token()
        )
        return GitHubAppRuntime(owner_hint="", client=github, token=token)

    async def apply_repo_markdown_update(self, *, event: SlackMessageEvent, thread_ts: str) -> None:
        if _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return
        if not _has_affirmative_repo_markdown_update_intent(event.text):
            await self._post_repo_markdown_failure(
                event=event,
                thread_ts=thread_ts,
                text=(
                    "No GitHub update was applied. Use an affirmative update instruction and finish the message with "
                    "`CONFIRM GITHUB WRITE`."
                ),
            )
            return
        if not self.settings.is_slack_admin_user(event.user_id):
            await self._post_repo_markdown_failure(
                event=event,
                thread_ts=thread_ts,
                text="Only a configured AI Team Slack admin can apply an allowlisted GitHub Markdown update.",
            )
            return
        allowed_specs = self.settings.repo_specs_for_channel(event.channel_id)
        target = _markdown_target_for_text(event.text, self.settings, allowed_specs=allowed_specs)
        if not target:
            await self._post_repo_markdown_failure(
                event=event,
                thread_ts=thread_ts,
                text=(
                    "I can update Markdown in the configured repositories, but I could not find the target file. "
                    f"Use an explicit path like `{_example_markdown_target(self.settings, allowed_specs=allowed_specs)}`, "
                    f"or one of: {_allowed_markdown_aliases_text(self.settings, allowed_specs=allowed_specs)}."
                ),
            )
            return
        if not (self.settings.github_app_id and self.settings.github_app_private_key_pem and self.settings.github_app_installation_id):
            await self._post_repo_markdown_failure(
                event=event,
                thread_ts=thread_ts,
                text="GitHub App credentials are not configured, so I cannot commit Markdown changes yet.",
            )
            return

        try:
            runtime = await self._github_runtime_for_repo(target.repo)
            github = runtime.client
            token = runtime.token
            current = await github.markdown_file(repo=target.repo, path=target.path, token=token)
            docs = self.db.team_docs() if self.settings.uses_project_context_docs(event.channel_id) else []
            docs_text = (
                "\n\n".join(f"## {doc['doc_key']}: {doc['title']}\n{doc['body']}" for doc in docs[:10])
                if docs
                else "No live team_docs are attached to this channel. Use the target file and same-channel thread."
            )
            thread = "\n".join(
                f"{msg.get('persona_id') or msg.get('slack_user_id') or 'user'}: {str(msg.get('text') or '').strip()}"
                for msg in self.db.thread_messages(event.channel_id, thread_ts, limit=20)
                if str(msg.get("text") or "").strip()
            )
            response = await self.vertex.chat(
                model=self.settings.utility_model,
                system=(
                    "You update allowed Markdown planning/context documents after Slack discussions. "
                    "Rewrite exactly the target document. Preserve its structure, tone and durable facts unless the newest "
                    "human instruction clearly changes them. Make the smallest coherent edit that captures the decision. "
                    "Do not add unsupported claims, public launch commitments, legal conclusions or implementation claims. "
                    "Return only the complete updated Markdown document, without preamble or code fences."
                ),
                messages=[
                    {
                        "role": "user",
                        "content": (
                            f"Target: {target.repo}:{current.path}\n\n"
                            f"Current document:\n```markdown\n{current.content}\n```\n\n"
                            f"Live team docs from Postgres:\n{docs_text}\n\n"
                            f"Recent Slack thread:\n{thread}\n\n"
                            f"Newest human request:\n{event.text}\n\n"
                            "Return the complete updated Markdown document."
                        ),
                    }
                ],
                max_tokens=12000,
                temperature=0.2,
                thinking="high",
            )
            updated = _strip_markdown_document_response(response.text)
            self.db.record_usage(
                model=response.model,
                persona_id="architect",
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
                metadata={"kind": "repo_markdown_update_draft", "repo": target.repo, "path": current.path},
            )
            if not updated:
                await self._post_repo_markdown_failure(
                    event=event,
                    thread_ts=thread_ts,
                    text=f"I did not produce any content for `{target.repo}:{current.path}`, so I committed nothing.",
                )
                return
            if updated.strip() == current.content.strip():
                await self._post_repo_markdown_failure(
                    event=event,
                    thread_ts=thread_ts,
                    text=f"No Markdown change was needed for `{target.repo}:{current.path}`.",
                )
                return

            result = await github.update_markdown_file(
                repo=target.repo,
                path=current.path,
                content=updated,
                token=token,
                message=_markdown_commit_message(current.path, event.text),
                branch=current.branch,
                expected_sha=current.sha,
            )
            self.db.delete_repo_path_chunks(result.repo, result.path)
            self.db.upsert_repo_chunks(result.repo, result.commit_sha, chunk_file(RepoFile(path=result.path, content=updated)))
            self.db.add_memory(
                kind="repo_markdown_update",
                title=f"Updated {result.path}",
                body=_truncate_for_slack(event.text, 500),
                metadata={
                    "repo": result.repo,
                    "path": result.path,
                    "commit_sha": result.commit_sha,
                    "html_url": result.html_url,
                    "slack_channel_id": event.channel_id,
                    "slack_thread_ts": thread_ts,
                    "slack_message_ts": event.message_ts,
                },
            )
            short_sha = result.commit_sha[:7]
            link = f"<{result.html_url}|{short_sha}>" if result.html_url else short_sha
            confirmation = f"Updated `{result.repo}:{result.path}` in commit {link}. I refreshed the file in repo context."
            posted = await self.slack.post_message(
                persona_id="architect",
                channel=event.channel_id,
                thread_ts=thread_ts,
                text=confirmation,
            )
            message_ts = str(posted.get("ts") or "")
            if message_ts:
                self.db.store_message(
                    StoredMessage(
                        channel_id=event.channel_id,
                        message_ts=message_ts,
                        thread_ts=thread_ts,
                        text=confirmation,
                        persona_id="architect",
                        raw_event={
                            "source": "repo_markdown_update",
                            "repo": result.repo,
                            "path": result.path,
                            "commit_sha": result.commit_sha,
                            "source_message_ts": event.message_ts,
                        },
                    )
                )
        except httpx.HTTPStatusError as exc:
            await self._post_repo_markdown_failure(
                event=event,
                thread_ts=thread_ts,
                text=_github_markdown_http_error_message(exc, target),
            )
        except Exception as exc:
            await self._post_repo_markdown_failure(
                event=event,
                thread_ts=thread_ts,
                text=f"I could not update `{target.repo}:{target.path}` ({type(exc).__name__}: {exc}).",
            )

    async def _post_repo_markdown_failure(self, *, event: SlackMessageEvent, thread_ts: str, text: str) -> None:
        posted = await self.slack.post_message(
            persona_id="architect",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
        )
        message_ts = str(posted.get("ts") or "")
        if message_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=message_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id="architect",
                    raw_event={
                        "source": "repo_markdown_update",
                        "status": "failed",
                        "source_message_ts": event.message_ts,
                    },
                )
            )

    async def apply_doc_update(self, *, event: SlackMessageEvent, thread_ts: str) -> None:
        if _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return
        doc_key, title = _doc_target_for_text(event.text)
        if not self.settings.uses_project_context_docs(event.channel_id):
            summary = _truncate_for_slack(event.text.strip(), 900)
            self.db.add_memory(
                kind="channel_memory_update",
                title=f"Channel memory: {title}",
                body=summary,
                metadata={
                    "doc_key": doc_key,
                    "slack_channel_id": event.channel_id,
                    "slack_thread_ts": thread_ts,
                    "slack_message_ts": event.message_ts,
                    "raw_request": event.text,
                },
            )
            confirmation = _channel_memory_saved_text(summary)
            posted = await self.slack.post_message(
                persona_id="chair",
                channel=event.channel_id,
                thread_ts=thread_ts,
                text=confirmation,
            )
            message_ts = str(posted.get("ts") or "")
            if message_ts:
                self.db.store_message(
                    StoredMessage(
                        channel_id=event.channel_id,
                        message_ts=message_ts,
                        thread_ts=thread_ts,
                        text=confirmation,
                        persona_id="chair",
                        raw_event={
                            "doc_key": doc_key,
                            "source": "direct_channel_memory_update",
                            "source_message_ts": event.message_ts,
                        },
                    )
                )
            return

        docs = self.db.team_docs()
        existing = next((doc for doc in docs if doc["doc_key"] == doc_key), None)
        current = "\n\n".join(f"## {doc['title']}\n{doc['body']}" for doc in docs)
        organization = TEAM_CONFIG.organization or TEAM_CONFIG.name or "the configured AI team"
        system = (
            f"You maintain {organization}'s live product context docs in Postgres. "
            f"Rewrite the `{doc_key}` doc titled `{title}` after applying the user's memory/context update directly. "
            "The output is canonical memory, not a transcript. Preserve existing durable facts unless the user clearly "
            "corrects or replaces them. Resolve conflicts in favor of the newest user instruction. "
            "Keep it concise and useful for future strategy, product, marketing and architecture discussions. "
            "Do not remove honesty or safety boundaries from team identity/operating rules. "
            "Return only markdown body text, no preamble."
        )
        response = await self.vertex.chat(
            model=self.settings.utility_model,
            system=system,
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Current live docs:\n{current}\n\n"
                        f"Current `{doc_key}` body:\n{str((existing or {}).get('body') or '').strip()}\n\n"
                        f"User requested memory/context update:\n{event.text}\n\n"
                        f"Draft the new `{doc_key}` body."
                    ),
                }
            ],
            max_tokens=1200,
            temperature=0.35,
            thinking="medium",
        )
        body = response.text.strip() or event.text.strip()
        self.db.upsert_team_doc(
            doc_key=doc_key,
            title=title,
            body=body,
            updated_by=event.user_id or "ai-team",
            metadata={
                "source": "slack_memory_update",
                "slack_channel_id": event.channel_id,
                "slack_thread_ts": thread_ts,
                "slack_message_ts": event.message_ts,
                "raw_request": event.text,
                "previous_doc": _previous_doc_state(existing),
            },
        )
        self.db.add_memory(
            kind="team_doc_update",
            title=f"Updated {title}",
            body=_truncate_for_slack(event.text, 500),
            metadata={
                "doc_key": doc_key,
                "slack_channel_id": event.channel_id,
                "slack_thread_ts": thread_ts,
                "slack_message_ts": event.message_ts,
            },
        )
        confirmation = _team_doc_updated_text(doc_key)
        posted = await self.slack.post_message(
            persona_id="chair",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=confirmation,
        )
        self.db.record_usage(
            model=response.model,
            persona_id="chair",
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(
                response.model,
                response.input_tokens,
                response.output_tokens,
            ),
            metadata={"kind": "doc_update_applied", "doc_key": doc_key},
        )
        message_ts = str(posted.get("ts") or "")
        if message_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=message_ts,
                    thread_ts=thread_ts,
                    text=confirmation,
                    persona_id="chair",
                    raw_event={
                        "doc_key": doc_key,
                        "source": "direct_memory_update",
                        "source_message_ts": event.message_ts,
                    },
                )
            )

    async def auto_curate_memory(self, *, event: SlackMessageEvent, thread_ts: str) -> None:
        if _effect_context_for_event(event) is EffectContext.SCHEDULER_NOTIFY_ONLY:
            return
        if not self.settings.ai_team_memory_curator_enabled:
            return
        text = event.text.strip()
        if not text:
            return
        uses_project_docs = self.settings.uses_project_context_docs(event.channel_id)

        thread = "\n".join(
            f"{msg.get('persona_id') or msg.get('slack_user_id') or 'user'}: {str(msg.get('text') or '').strip()}"
            for msg in self.db.thread_messages(event.channel_id, thread_ts, limit=6)
            if str(msg.get("text") or "").strip()
        )
        prefilter = await self.vertex.chat(
            model=self.settings.utility_model,
            system=(
                "You are a cheap first-pass memory filter for the configured internal AI teammate room. "
                "Return candidate=true if the newest human Slack message could plausibly update durable team memory. "
                "Durable memory means company/product/service direction, roadmap, launch strategy, positioning, "
                "customer strategy, operating rules, "
                "team identity corrections, strong preferences, explicit corrections, constraints, open strategic "
                "questions, or settled conclusions. Return candidate=false only for clearly transient chatter, "
                "ordinary questions, debugging status, jokes, acknowledgements, or brainstorming with no decision. "
                "Be conservative: when unsure, candidate=true so the slower curator can decide. "
                f"Return only JSON with keys: candidate boolean, doc_key one of {sorted(LIVE_DOCS)}, reason string."
            ),
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Recent thread context:\n{thread}\n\n"
                        f"Newest human message:\n{text}\n\n"
                        "Could this update durable memory?"
                    ),
                }
            ],
            max_tokens=350,
            temperature=0.1,
            thinking="minimal",
        )
        self.db.record_usage(
            model=prefilter.model,
            persona_id="chair",
            input_tokens=prefilter.input_tokens,
            output_tokens=prefilter.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(prefilter.model, prefilter.input_tokens, prefilter.output_tokens),
            metadata={"kind": "memory_curator_prefilter", "message_ts": event.message_ts},
        )
        prefilter_decision = _parse_json_object(prefilter.text)
        if not prefilter_decision or not (
            _truthy(prefilter_decision.get("candidate")) or _truthy(prefilter_decision.get("should_save"))
        ):
            return
        prefilter_doc_key = str(prefilter_decision.get("doc_key") or "").strip()
        if prefilter_doc_key not in LIVE_DOCS:
            prefilter_doc_key, _ = _doc_target_for_text(text)

        docs = self.db.team_docs() if uses_project_docs else []
        existing = next((doc for doc in docs if doc["doc_key"] == prefilter_doc_key), None)
        if uses_project_docs:
            existing_doc_text = (
                f"## {prefilter_doc_key}: {existing['title']}\n{existing['body']}"
                if existing
                else f"## {prefilter_doc_key}: {LIVE_DOCS[prefilter_doc_key]}\n"
            )
            doc_index = "\n".join(f"- {key}: {title}" for key, title in LIVE_DOCS.items())
            persistence_instruction = (
                "If saving, rewrite exactly the selected live doc as canonical memory. Preserve existing durable facts unless "
                "the newest message clearly corrects them. Resolve conflicts in favor of the newest user instruction. "
                "Return only a JSON object with keys: should_save boolean, confidence number from 0 to 1, doc_key one "
                f"of {sorted(LIVE_DOCS)}, replacement_body string, summary string, reason string."
            )
        else:
            existing_doc_text = (
                "This channel does not write to live team_docs. Save only a concise channel-scoped memory summary "
                "when the newest message is durable for this channel."
            )
            doc_index = "- channel_memory: Channel-scoped durable memory"
            persistence_instruction = (
                "If saving, write a concise canonical channel-memory summary. Do not rewrite or reference live team_docs. "
                "Return only a JSON object with keys: should_save boolean, confidence number from 0 to 1, "
                "summary string, reason string."
            )
        response = await self.vertex.chat(
            model=self.settings.utility_model,
            system=(
                "You are the memory curator for the configured internal AI teammate room. "
                "Decide whether the newest human Slack message should be promoted into durable team memory. "
                "Save only decision-grade or durable context: company/product/service direction, roadmap items, "
                "launch strategy, positioning, customer strategy, operating rules, team identity corrections, strong "
                "preferences, explicit corrections, constraints, open strategic questions, or settled conclusions. "
                "Do not save ordinary questions, brainstorming that is not settled, jokes, acknowledgements, temporary "
                "debug chatter, or bot responses. "
                + persistence_instruction
            ),
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Live doc index:\n{doc_index}\n\n"
                        f"Selected live doc to rewrite if needed:\n{existing_doc_text}\n\n"
                        f"Recent thread context:\n{thread}\n\n"
                        f"Newest human message:\n{text}\n\n"
                        "Should this update durable memory?"
                    ),
                }
            ],
            max_tokens=1400,
            temperature=0.1,
            thinking="low",
        )
        cost = estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens)
        self.db.record_usage(
            model=response.model,
            persona_id="chair",
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=cost,
            metadata={"kind": "memory_curator_decision", "message_ts": event.message_ts},
        )

        decision = _parse_json_object(response.text)
        if not decision or not _truthy(decision.get("should_save")):
            return
        confidence = _float_or_zero(decision.get("confidence"))
        if confidence < self.settings.ai_team_memory_curator_min_confidence:
            return
        doc_key = str(decision.get("doc_key") or "").strip()
        if doc_key not in LIVE_DOCS:
            doc_key, _ = _doc_target_for_text(text)
        title = LIVE_DOCS[doc_key]
        existing = next((doc for doc in docs if doc["doc_key"] == doc_key), None)
        body = str(decision.get("replacement_body") or "").strip()
        summary = str(decision.get("summary") or "").strip()
        reason = str(decision.get("reason") or "").strip()
        if not uses_project_docs:
            memory_body = summary or _truncate_for_slack(text, 500)
            if not memory_body:
                return
            self.db.add_memory(
                kind="auto_channel_memory",
                title="Channel memory",
                body=memory_body,
                metadata={
                    "confidence": confidence,
                    "reason": reason,
                    "slack_channel_id": event.channel_id,
                    "slack_thread_ts": thread_ts,
                    "slack_message_ts": event.message_ts,
                    "raw_request": text,
                },
            )
            if not self.settings.ai_team_memory_curator_post_confirmations:
                return
            confirmation = _channel_memory_saved_text(memory_body)
            posted = await self.slack.post_message(
                persona_id="chair",
                channel=event.channel_id,
                thread_ts=thread_ts,
                text=confirmation,
            )
            message_ts = str(posted.get("ts") or "")
            if message_ts:
                self.db.store_message(
                    StoredMessage(
                        channel_id=event.channel_id,
                        message_ts=message_ts,
                        thread_ts=thread_ts,
                        text=confirmation,
                        persona_id="chair",
                        raw_event={
                            "confidence": confidence,
                            "source": "auto_channel_memory",
                            "source_message_ts": event.message_ts,
                        },
                    )
                )
            return

        if not body:
            return

        self.db.upsert_team_doc(
            doc_key=doc_key,
            title=title,
            body=body,
            updated_by=event.user_id or "ai-team",
            metadata={
                "source": "auto_memory_curator",
                "confidence": confidence,
                "reason": reason,
                "summary": summary,
                "slack_channel_id": event.channel_id,
                "slack_thread_ts": thread_ts,
                "slack_message_ts": event.message_ts,
                "raw_request": text,
                "previous_doc": _previous_doc_state(existing),
            },
        )
        self.db.add_memory(
            kind="auto_team_doc_update",
            title=f"Auto-updated {title}",
            body=summary or _truncate_for_slack(text, 500),
            metadata={
                "doc_key": doc_key,
                "confidence": confidence,
                "reason": reason,
                "slack_channel_id": event.channel_id,
                "slack_thread_ts": thread_ts,
                "slack_message_ts": event.message_ts,
            },
        )
        if not self.settings.ai_team_memory_curator_post_confirmations:
            return
        confirmation = _team_doc_saved_text(doc_key, summary or _truncate_for_slack(text, 220))
        posted = await self.slack.post_message(
            persona_id="chair",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=confirmation,
        )
        message_ts = str(posted.get("ts") or "")
        if message_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=message_ts,
                    thread_ts=thread_ts,
                    text=confirmation,
                    persona_id="chair",
                    raw_event={
                        "doc_key": doc_key,
                        "confidence": confidence,
                        "source": "auto_memory_curator",
                        "source_message_ts": event.message_ts,
                    },
                )
            )

    async def update_open_loops(self, *, event: SlackMessageEvent, thread_ts: str) -> None:
        """Distil commitments/decisions/next steps/open questions from a finished
        round into the durable open-loops ledger, and close any the round resolved.
        Best-effort: never blocks or breaks the chat response."""
        if not self.settings.ai_team_open_loops_enabled:
            return
        thread_messages = self.db.thread_messages(event.channel_id, thread_ts, limit=14)
        thread = "\n".join(
            f"{msg.get('persona_id') or msg.get('slack_user_id') or 'user'}: {str(msg.get('text') or '').strip()}"
            for msg in thread_messages
            if str(msg.get("text") or "").strip()
        )
        if not thread.strip():
            return
        existing = self.db.open_loops(event.channel_id, status="open", limit=40)
        existing_text = (
            "\n".join(
                f"- [{loop['id']}] ({loop['kind']}) {loop['summary']} - owner: {loop.get('owner') or 'unassigned'}"
                for loop in existing
            )
            or "(none)"
        )
        response = await self.vertex.chat(
            model=self.settings.utility_model,
            system=(
                "You maintain a small open-loops ledger for an internal team Slack channel. An open loop is something "
                "the team is on the hook to follow up on: a commitment ('we'll do X'), a decision that implies a next "
                "step, an explicit next step with an owner, or an unresolved question the team said it would return to. "
                "From the recent thread, return any NEW open loops worth tracking, and the ids of EXISTING open loops "
                "that this conversation has now resolved or made obsolete. Be conservative: do not duplicate an existing "
                "open loop, and do not log ordinary chatter, already-answered questions or routine acknowledgements. "
                "Keep each summary to one short line; owner is a teammate display name, a person, or null. "
                'Return only JSON: {"new_loops": [{"summary": str, "kind": '
                '"commitment"|"decision"|"question"|"next_step", "owner": str|null, "due_label": str|null}], '
                '"closed_loop_ids": [str], "reason": str}.'
            ),
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Existing open loops:\n{existing_text}\n\n"
                        f"Recent thread:\n{thread}\n\n"
                        "What should be added or closed?"
                    ),
                }
            ],
            max_tokens=700,
            temperature=0.1,
            thinking="minimal",
        )
        self.db.record_usage(
            model=response.model,
            persona_id="chair",
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
            metadata={"kind": "open_loops_update", "message_ts": event.message_ts},
        )
        decision = _parse_json_object(response.text)
        if not decision:
            return
        existing_ids = {str(loop["id"]) for loop in existing}
        seen_summaries = {str(loop["summary"]).strip().lower() for loop in existing}
        created = 0
        for raw in decision.get("new_loops") or []:
            if not isinstance(raw, dict) or created >= 6:
                continue
            summary = str(raw.get("summary") or "").strip()
            if not summary or summary.lower() in seen_summaries:
                continue
            kind = str(raw.get("kind") or "commitment").strip().lower()
            if kind not in {"commitment", "decision", "question", "next_step"}:
                kind = "commitment"
            owner = str(raw.get("owner") or "").strip() or None
            due_label = str(raw.get("due_label") or "").strip() or None
            self.db.add_open_loop(
                channel_id=event.channel_id,
                thread_ts=thread_ts,
                summary=summary,
                kind=kind,
                owner=owner,
                due_label=due_label,
                source_message_ts=event.message_ts,
                metadata={"reason": str(decision.get("reason") or "")},
            )
            seen_summaries.add(summary.lower())
            created += 1
        for raw_id in decision.get("closed_loop_ids") or []:
            loop_id = str(raw_id).strip()
            if loop_id in existing_ids:
                self.db.close_open_loop(loop_id, reason="resolved in thread")

    async def assess_round_contributions(
        self, *, event: SlackMessageEvent, thread_ts: str, participants: list[Persona]
    ) -> None:
        """Score how much each teammate's reply contributed this round and store the
        signal, so the chair router can learn better casting for this channel."""
        if not self.settings.ai_team_casting_feedback_enabled:
            return
        rated = [persona for persona in participants if persona.id != "chair"]
        if len(rated) < 2:
            # A single-specialist round teaches nothing about casting.
            return
        thread_messages = self.db.thread_messages(event.channel_id, thread_ts, limit=20)
        thread = "\n".join(
            f"{msg.get('persona_id') or msg.get('slack_user_id') or 'user'}: {str(msg.get('text') or '').strip()}"
            for msg in thread_messages
            if str(msg.get("text") or "").strip()
        )
        if not thread.strip():
            return
        roster_line = ", ".join(f"{persona.id} ({persona.display_name})" for persona in rated)
        response = await self.vertex.chat(
            model=self.settings.utility_model,
            system=(
                "You score how much each named teammate's reply contributed to answering the user's latest question "
                "in this Slack thread. For each teammate return value 'high' (a distinct, useful contribution), 'some' "
                "(relevant but minor or partly redundant), or 'low' (redundant, off-target, or added little). Judge "
                "only the listed teammates; ignore the user and the chair. Be willing to mark 'low' when a teammate "
                "did not need to be in this round. "
                'Return only JSON: {"contributions": [{"persona_id": str, "value": "high"|"some"|"low"}]}.'
            ),
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Teammates who replied:\n{roster_line}\n\n"
                        f"Thread:\n{thread}\n\n"
                        "Score each teammate's contribution."
                    ),
                }
            ],
            max_tokens=400,
            temperature=0.1,
            thinking="minimal",
        )
        self.db.record_usage(
            model=response.model,
            persona_id="chair",
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
            metadata={"kind": "casting_feedback", "message_ts": event.message_ts},
        )
        decision = _parse_json_object(response.text)
        if not decision:
            return
        valid_ids = {persona.id for persona in rated}
        score_map = {"high": 1, "some": 0, "low": -1}
        for raw in decision.get("contributions") or []:
            if not isinstance(raw, dict):
                continue
            persona_id = str(raw.get("persona_id") or "").strip()
            value = str(raw.get("value") or "").strip().lower()
            if persona_id not in valid_ids or value not in score_map:
                continue
            self.db.add_persona_signal(
                channel_id=event.channel_id,
                persona_id=persona_id,
                score=score_map[value],
                source="assessment",
                message_ts=event.message_ts,
            )

    async def _post_open_loops(self, event: SlackMessageEvent, thread_ts: str) -> None:
        loops = self.db.open_loops(
            event.channel_id, status="open", limit=max(1, self.settings.ai_team_open_loops_context_limit * 3)
        )
        text = _format_open_loops_for_slack(loops)
        posted = await self.slack.post_message(
            persona_id="chair",
            channel=event.channel_id,
            thread_ts=thread_ts,
            text=text,
        )
        message_ts = str(posted.get("ts") or "")
        if message_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=event.channel_id,
                    message_ts=message_ts,
                    thread_ts=thread_ts,
                    text=text,
                    persona_id="chair",
                    raw_event={"source": "open_loops_digest", "source_message_ts": event.message_ts},
                )
            )

    async def daily_kickoff(self, *, today: date | None = None) -> None:
        channel = self.settings.primary_slack_channel_id
        if not channel:
            raise RuntimeError("SLACK_BOARDROOM_CHANNEL_ID or SLACK_ALLOWED_CHANNEL_IDS is not configured")
        if not self.settings.is_slack_channel_allowed(channel):
            raise RuntimeError("The configured daily-kickoff channel is not in the Slack channel allow-list")
        kickoff_date = today or _today_in_timezone(self.settings.ai_team_timezone)
        kickoff_date_iso = kickoff_date.isoformat()
        with self.db.daily_kickoff_lock() as locked:
            if not locked:
                logger.info("daily_kickoff_skipped_lock_busy", extra={"date": kickoff_date_iso, "channel_id": channel})
                return
            if self.db.daily_kickoff_exists(channel_id=channel, kickoff_date=kickoff_date_iso):
                logger.info("daily_kickoff_skipped_duplicate", extra={"date": kickoff_date_iso, "channel_id": channel})
                return
            budget = self._runtime_model_budget_preflight(local_day=kickoff_date)
            if not budget.allowed:
                text = (
                    f"Daily kickoff skipped: the estimated runtime-model budget limit of ${budget.limit_usd:.2f} "
                    f"has already been reached for {kickoff_date_iso} ({budget.timezone_name}). "
                    "No new model call was started."
                )
                posted = await self.slack.post_message(persona_id="chair", channel=channel, text=text)
                message_ts = str(posted.get("ts") or "")
                if message_ts:
                    self.db.store_message(
                        StoredMessage(
                            channel_id=channel,
                            message_ts=message_ts,
                            thread_ts=None,
                            text=text,
                            persona_id="chair",
                            raw_event={
                                "source": "scheduler",
                                "kind": "daily_kickoff",
                                "date": kickoff_date_iso,
                                "status": "skipped_budget",
                                "estimated_usage_usd": budget.estimated_usage_usd,
                                "daily_budget_usd": budget.limit_usd,
                                "budget_timezone": budget.timezone_name,
                            },
                        )
                    )
                return
            await self._run_daily_kickoff(channel=channel, kickoff_date=kickoff_date)

    async def _run_daily_kickoff(self, *, channel: str, kickoff_date: date) -> None:
        routing = _routing_for_effect_context(
            await self._daily_kickoff_routing(channel=channel, kickoff_date=kickoff_date),
            EffectContext.SCHEDULER_NOTIFY_ONLY,
        )
        selected = [persona for persona in routing.personas if persona.id != "chair"]
        routing_assignments = routing.assignments or {}
        kickoff_text = _daily_kickoff_opening_from_routing(routing, selected, kickoff_date)
        if self.settings.ai_team_open_loops_enabled:
            kickoff_note = _format_open_loops_kickoff_note(
                self.db.open_loops(channel, status="open", limit=self.settings.ai_team_open_loops_context_limit)
            )
            if kickoff_note:
                kickoff_text = f"{kickoff_text}\n\n{kickoff_note}"
        team_question = _daily_kickoff_question(selected, kickoff_date, routing.reason)
        starter = await self.slack.post_message(
            persona_id="chair",
            channel=channel,
            text=kickoff_text,
        )
        thread_ts = str(starter.get("ts") or "")
        if thread_ts:
            self.db.store_message(
                StoredMessage(
                    channel_id=channel,
                    message_ts=thread_ts,
                    thread_ts=None,
                    text=kickoff_text,
                    persona_id="chair",
                    raw_event={
                        "source": "scheduler",
                        "kind": "daily_kickoff",
                        "date": kickoff_date.isoformat(),
                        "selected_persona_ids": [persona.id for persona in selected],
                        "routing_reason": routing.reason,
                    },
                )
            )
        event = SlackMessageEvent(
            channel_id=channel,
            message_ts=thread_ts or "daily-kickoff",
            thread_ts=thread_ts or None,
            text=team_question,
            user_id="scheduler",
            bot_id=None,
            files=[],
            raw_event={
                "source": "scheduler",
                "kind": "daily_kickoff",
                "date": kickoff_date.isoformat(),
                "selected_persona_ids": [persona.id for persona in selected],
                "routing_reason": routing.reason,
            },
        )
        visual_context: VisualReviewContext | None = None
        visual_failure_notice: str | None = None
        if routing.use_browser_capture and self.settings.ai_team_web_capture_enabled:
            try:
                visual_context = await self._browser_capture_review_context(event, event.message_ts)
            except Exception as exc:
                visual_failure_notice = (
                    f"Browser screenshot/analysis failed in the daily with {type(exc).__name__}. "
                    "Do not guess the low-level cause unless the error message explicitly says it."
                )
                logger.exception(
                    "daily_browser_screenshot_review_error",
                    extra={"date": kickoff_date.isoformat(), "error_type": type(exc).__name__},
                )
                await self._post_web_capture_failure(event, event.message_ts, exc)
        elif routing.suggest_image_generation and self.settings.ai_team_image_generation_enabled:
            await self._post_image_suggestion(event, event.message_ts)

        web_context: WebResearchContext | None = None
        if routing.use_github_live_read:
            try:
                web_context = await self._github_live_read_context(event, thread_ts=event.message_ts)
            except Exception:
                logger.exception(
                    "daily_github_live_read_error",
                    extra={"date": kickoff_date.isoformat(), "thread_ts": event.message_ts},
                )
        if routing.use_web_search and self.settings.ai_team_web_search_enabled:
            try:
                web_context = _merge_web_contexts(web_context, await self._web_research_context(event, thread_ts=event.message_ts))
            except Exception:
                await self._post_web_search_failure(event, event.message_ts)
        assignments = {
            persona.id: routing_assignments.get(persona.id) or _daily_kickoff_assignment(persona, selected)
            for persona in selected
        }
        await self._respond_as_team(
            selected,
            event=event,
            thread_ts=event.message_ts,
            web_context=web_context,
            visual_context=visual_context,
            visual_failure_notice=visual_failure_notice,
            routing_assignments=assignments,
        )

    async def _daily_kickoff_routing(self, *, channel: str, kickoff_date: date) -> RoutingDecision:
        fallback = self._fallback_daily_kickoff_routing(kickoff_date, "daily_chair_routing_fallback")
        date_label = _daily_kickoff_date_label(kickoff_date)
        query = (
            f"Daily kickoff for {date_label}. "
            "The chair should choose who in the AI team should answer today, how many are needed, "
            "and what each person should focus on."
        )
        try:
            routing_context = build_context(
                settings=self.settings,
                db=self.db,
                channel_id=channel,
                thread_ts=None,
                query=query,
                query_embedding=None,
                thread_context_limit=0,
                recent_channel_context_limit=self.settings.ai_team_router_recent_channel_context_limit,
                repo_context_limit=self.settings.ai_team_router_repo_context_limit,
                memory_context_limit=self.settings.ai_team_memory_context_limit,
            )
            roster = "\n".join(f"- {persona.id}: {persona.display_name} - {persona.role}" for persona in routing_roster())
            response, model_fallback_reason = await self._chat_with_model_fallback(
                requested_model=self.settings.ai_team_chair_router_model.strip() or self.settings.vertex_web_search_model,
                system=(
                    f"You are {PERSONAS['chair'].display_name} in private daily-kickoff planning mode for "
                    f"{TEAM_CONFIG.name}. This planning response is not posted directly unless you put it in "
                    f"chair_prompt. Response style: {TEAM_CONFIG.response_style or 'lively Slack team'}.\n"
                    f"{LANGUAGE_RULE} All visible chair_prompt and teammate prompts must follow that language. "
                    "You must call the delegate_to_team tool exactly once. If tool calling is "
                    "unavailable, return only equivalent JSON with the same fields. "
                    f"Configured team policy:\n{_router_policy_text()}\n\n"
                    "Your job is to decide today's useful Slack daily: who should answer, how many should answer, "
                    "and what each person should focus on. This must be your judgment, not a random or fixed-size "
                    "rotation. Use recent channel context, team memory and repo context to pick a coherent daily "
                    "theme. Usually choose 2-4 non-chair teammates. It is also valid to choose 1 person for a "
                    "narrow day, 5+ people for a broad round, or no specialists if there is truly nothing useful "
                    "to add. Vary voices across days, but do not force variety over relevance. "
                    f"Today's exact date is {date_label}. If you mention the weekday, it must match this date. "
                    "Use regular cheap teammates freely when useful. Use expensive/on-demand teammates according "
                    "to the configured routing policy. "
                    "chair_prompt is the visible chair opening in Slack. Write it in the configured team language, 1-3 short "
                    "Slack-friendly sentences. It may say who gets the floor and today's theme, but it must not "
                    "answer for the teammates or simulate their replies. Never claim someone will answer unless "
                    "that person is present in teammates. "
                    "Each teammate prompt should be concrete and compact. Tell them the daily theme, why they were "
                    "selected, and ask for one practical observation or recommendation. Do not ask for generic "
                    "status reports. Visible replies must use the configured team language and stay concise. "
                    "For daily kickoff, set use_web_search/use_browser_capture/use_github_live_read/"
                    "suggest_image_generation to false "
                    "unless the recent context makes a fresh external check or visual artifact clearly necessary. "
                    "Set response_mode=independent for normal daily rounds; use coordinated only when the daily "
                    "should intentionally produce one combined answer."
                ),
                messages=[
                    {
                        "role": "user",
                        "content": (
                            f"Roster:\n{roster}\n\n"
                            f"Routing context:\n{routing_context.prompt_text}\n\n"
                            f"Daily kickoff date: {date_label}\n\n"
                            "Plan today's daily kickoff."
                        ),
                    }
                ],
                max_tokens=CHAIR_ROUTER_MAX_TOKENS,
                temperature=0.2,
                thinking="minimal",
                tools=CHAIR_DELEGATION_TOOLS,
                tool_config=CHAIR_DELEGATION_TOOL_CONFIG,
            )
            decision = _parse_chair_delegation_response(response)
            raw_ids = _chair_delegation_persona_ids(decision)
            if raw_ids is None:
                self._record_daily_kickoff_routing_usage(
                    response=response,
                    kickoff_date=kickoff_date,
                    status="invalid_router_json",
                    selected_persona_ids=[persona.id for persona in fallback.personas if persona.id != "chair"],
                    reason="invalid_router_json",
                    assignments=None,
                    raw_response=response.text[:1000],
                    fallback_reason=model_fallback_reason,
                )
                return fallback
            max_count = len(routing_roster())
            selected_non_chair: list[str] = []
            for raw_id in raw_ids:
                persona_id = _persona_id_from_routing_value(raw_id)
                if persona_id in PERSONAS and persona_id != "chair" and persona_id not in selected_non_chair:
                    selected_non_chair.append(persona_id)
                if len(selected_non_chair) >= max_count - 1:
                    break
            ids = ["chair", *selected_non_chair[: max_count - 1]]
            use_web_search = _truthy(decision.get("use_web_search"))
            use_browser_capture = _truthy(decision.get("use_browser_capture"))
            use_github_live_read = _truthy(decision.get("use_github_live_read"))
            suggest_image_generation = (
                self.settings.ai_team_image_generation_enabled
                and _truthy(decision.get("suggest_image_generation"))
                and _should_suggest_image_generation(query)
            )
            response_mode = _routing_response_mode(decision)
            reason = str(decision.get("reason") or "").strip()
            assignments = _parse_routing_assignments(decision, ids)
            routing = RoutingDecision(
                personas=[PERSONAS[persona_id] for persona_id in ids],
                use_web_search=use_web_search,
                use_browser_capture=use_browser_capture,
                suggest_image_generation=suggest_image_generation,
                use_github_live_read=use_github_live_read,
                reason=reason,
                assignments=assignments,
                response_mode=response_mode,
            )
            self._record_daily_kickoff_routing_usage(
                response=response,
                kickoff_date=kickoff_date,
                status="ok",
                selected_persona_ids=selected_non_chair,
                reason=reason,
                assignments=assignments,
                fallback_reason=model_fallback_reason,
            )
            return routing
        except Exception as exc:
            logger.exception("daily_kickoff_routing_failed", extra={"date": kickoff_date.isoformat()})
            self.db.record_usage(
                model="system/daily-kickoff-routing-fallback",
                persona_id=None,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                metadata={
                    "kind": "daily_kickoff_routing",
                    "date": kickoff_date.isoformat(),
                    "status": "exception",
                    "error_type": type(exc).__name__,
                    "selected_persona_ids": [persona.id for persona in fallback.personas if persona.id != "chair"],
                },
            )
            return fallback

    def _fallback_daily_kickoff_routing(self, kickoff_date: date, reason: str) -> RoutingDecision:
        selected = _daily_kickoff_personas_for_date(kickoff_date, self.settings.ai_team_max_personas_per_event)
        return RoutingDecision(
            personas=[PERSONAS["chair"], *selected],
            use_web_search=False,
            use_browser_capture=False,
            suggest_image_generation=False,
            use_github_live_read=False,
            reason=reason,
            assignments={
                "chair": _daily_kickoff_fallback_opening(selected, kickoff_date),
                **{persona.id: _daily_kickoff_assignment(persona, selected) for persona in selected},
            },
            response_mode="independent",
        )

    def _record_daily_kickoff_routing_usage(
        self,
        *,
        response: ModelResponse,
        kickoff_date: date,
        status: str,
        selected_persona_ids: list[str],
        reason: str,
        assignments: dict[str, str] | None,
        raw_response: str | None = None,
        fallback_reason: str | None = None,
    ) -> None:
        metadata: dict[str, Any] = {
            "kind": "daily_kickoff_routing",
            "date": kickoff_date.isoformat(),
            "status": status,
            "selected_persona_ids": selected_persona_ids,
            "reason": reason,
            "assignments": assignments or {},
        }
        if raw_response:
            metadata["raw_response"] = raw_response
        if fallback_reason:
            metadata["fallback_reason"] = fallback_reason
        self.db.record_usage(
            model=response.model,
            persona_id="chair",
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
            metadata=metadata,
        )

    async def _daily_kickoff_opening(self, selected: list[Persona], kickoff_date: date) -> str:
        fallback = _daily_kickoff_fallback_opening(selected, kickoff_date)
        try:
            model = self.model_for_persona(PERSONAS["chair"], f"daily-kickoff-{kickoff_date.isoformat()}")
            response = await self.vertex.chat(
                model=model,
                system=(
                    f"You write today's short kickoff as {PERSONAS['chair'].display_name} in {TEAM_CONFIG.name}. "
                    "Do not answer the domain question yourself. Tune today's theme to the selected participants, "
                    "say who is answering, and ask them for one concrete thing each. "
                    f"{LANGUAGE_RULE} Slack-friendly, 2-4 short sentences."
                ),
                messages=[{"role": "user", "content": _daily_kickoff_question(selected, kickoff_date)}],
                max_tokens=500,
                temperature=0.65,
                thinking="low",
            )
        except Exception as exc:
            logger.warning("daily_kickoff_opening_failed", extra={"error_type": type(exc).__name__})
            return fallback
        text = _slackify_model_text(response.text).strip()
        if not text:
            return fallback
        self.db.record_usage(
            model=response.model,
            persona_id="chair",
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            estimated_cost_usd=estimate_text_cost_usd(response.model, response.input_tokens, response.output_tokens),
            metadata={
                "kind": "daily_kickoff_opening",
                "date": kickoff_date.isoformat(),
                "selected_persona_ids": [persona.id for persona in selected],
            },
        )
        return text


def _daily_kickoff_personas_for_date(kickoff_date: date, max_personas: int) -> list[Persona]:
    roster = _daily_kickoff_roster()
    count = min(max(max_personas, 0), len(roster))
    if count == 0:
        return []
    start = (kickoff_date.toordinal() * count) % len(roster)
    return [roster[(start + offset) % len(roster)] for offset in range(count)]


def _daily_kickoff_roster() -> list[Persona]:
    return [persona for persona in default_roster() if persona.id != "chair"]


def _daily_kickoff_question(selected: list[Persona], kickoff_date: date, chair_reason: str = "") -> str:
    participant_line = _daily_kickoff_participant_line(selected)
    date_label = _daily_kickoff_date_label(kickoff_date)
    focus_lines = "\n".join(f"- {persona.display_name}: {_daily_kickoff_focus_for_persona(persona)}" for persona in selected)
    if not focus_lines:
        focus_lines = (
            f"- {PERSONAS['chair'].display_name}: hold runden kort og pek på ett konkret neste steg."
            if _team_language_is_norwegian()
            else f"- {PERSONAS['chair'].display_name}: keep the round short and point to one concrete next step."
        )
    if _team_language_is_norwegian():
        chair_name = PERSONAS["chair"].display_name.split(" (", 1)[0]
        reason_line = f"\n{chair_name}-fokus: {chair_reason}\n" if chair_reason else ""
        return (
            f"Daglig innsjekk for den konfigurerte workspacen {date_label}.\n"
            f"Dagens runde: {participant_line}.\n\n"
            "Bruk aktiv workspace-kontekst fra CONFIG_PATH, teamminne og tråden. "
            "Hva er én konkret ting vi bør tenke på eller gjøre i dag?\n"
            f"{reason_line}\n"
            f"Vinkle spørsmålet rundt disse ansvarsområdene:\n{focus_lines}\n\n"
            "Svar kort, konkret og som en Slack-kollega."
        )
    reason_line = f"\nChair focus: {chair_reason}\n" if chair_reason else ""
    return (
        f"Daily kickoff for the configured workspace {date_label}.\n"
        f"Today's round: {participant_line}.\n\n"
        "Use active workspace context from CONFIG_PATH, team memory and the thread. "
        "What is one concrete thing we should think about or do today?\n"
        f"{reason_line}\n"
        f"Angle the question around these responsibilities:\n{focus_lines}\n\n"
        "Reply briefly, concretely and like a Slack colleague."
    )


def _daily_kickoff_opening_from_routing(
    routing: RoutingDecision,
    selected: list[Persona],
    kickoff_date: date,
) -> str:
    text = str((routing.assignments or {}).get("chair") or "").strip()
    if text:
        slack_text = _slackify_model_text(text)
        if slack_text and _daily_kickoff_opening_is_usable(slack_text, kickoff_date):
            return slack_text
    return _daily_kickoff_fallback_opening(selected, kickoff_date)


def _daily_kickoff_fallback_opening(selected: list[Persona], kickoff_date: date) -> str:
    participant_line = _daily_kickoff_participant_line(selected)
    date_label = _daily_kickoff_date_label(kickoff_date)
    focus = ", ".join(_daily_kickoff_focus_for_persona(persona) for persona in selected)
    if _team_language_is_norwegian():
        if focus:
            return (
                f"Daglig innsjekk {date_label}: i dag tar {participant_line} runden. "
                f"Gi én konkret vurdering hver om den konfigurerte workspacen. Tema: {focus}. :coffee:"
            )
        return (
            f"Daglig innsjekk {date_label}: hold det kort og konkret. "
            "Hva er én ting vi bør tenke på i dag for den konfigurerte workspacen? :coffee:"
        )
    if focus:
        return (
            f"Daily kickoff {date_label}: today {participant_line} takes the round. "
            f"Give one concrete assessment each for the configured workspace. Focus: {focus}. :coffee:"
        )
    return (
        f"Daily kickoff {date_label}: keep it short and concrete. "
        "What is one thing we should think about today for the configured workspace? :coffee:"
    )


def _daily_kickoff_opening_is_usable(text: str, kickoff_date: date) -> bool:
    return _daily_kickoff_opening_matches_language(text) and _daily_kickoff_opening_matches_date(text, kickoff_date)


def _daily_kickoff_opening_matches_language(text: str) -> bool:
    if _team_language_is_bokmal():
        return not _looks_like_nynorsk(text) and not ENGLISH_DAILY_KICKOFF_RE.search(text)
    return True


def _daily_kickoff_opening_matches_date(text: str, kickoff_date: date) -> bool:
    mentioned = _weekday_mentions(text)
    if not mentioned:
        return True
    return kickoff_date.weekday() in mentioned


def _weekday_mentions(text: str) -> set[int]:
    normalized = text.lower()
    found: set[int] = set()
    for weekday, names in WEEKDAY_NAME_ALIASES.items():
        for name in names:
            if re.search(rf"(?<![\wæøå]){re.escape(name)}(?![\wæøå])", normalized, re.I):
                found.add(weekday)
                break
    return found


def _daily_kickoff_date_label(kickoff_date: date) -> str:
    weekday = (
        WEEKDAY_NAMES_NB[kickoff_date.weekday()]
        if _team_language_is_norwegian()
        else WEEKDAY_NAMES_EN[kickoff_date.weekday()]
    )
    return f"{weekday} {kickoff_date.isoformat()}"


def _daily_kickoff_assignment(persona: Persona, selected: list[Persona]) -> str:
    if _team_language_is_norwegian():
        chair_name = PERSONAS["chair"].display_name.split(" (", 1)[0]
        return (
            f"Du er en av stemmene {chair_name} har valgt til dagens innsjekk, sammen med "
            f"{_daily_kickoff_participant_line(selected)}. "
            f"Bruk ditt ansvarsområde: {_daily_kickoff_focus_for_persona(persona)}. "
            "Gi én konkret observasjon eller anbefaling for i dag, ikke en generisk statusrapport."
        )
    return (
        f"You are one of today's chair-selected kickoff voices together with {_daily_kickoff_participant_line(selected)}. "
        f"Use your own responsibility area: {_daily_kickoff_focus_for_persona(persona)}. "
        "Give one concrete observation or recommendation for today, not a generic status report."
    )


def _daily_kickoff_participant_line(selected: list[Persona]) -> str:
    if not selected:
        return "ingen spesialister" if _team_language_is_norwegian() else "no specialists"
    return ", ".join(persona.display_name for persona in selected)


def _daily_kickoff_focus_for_persona(persona: Persona) -> str:
    if persona.daily_focus:
        return persona.daily_focus
    if _team_language_is_norwegian():
        return {
            "product": "produktretning, posisjonering, roadmap, marked og kundeverdi",
            "craft": "innhold, klarhet, UI/UX og den offentlige historien",
            "architect": "teknisk form, drift, dataflyt, kilder/RAG og implementasjon",
            "business": "kost, prising og bærekraft",
            "legal": "personvern, GDPR og juridisk risiko",
            "skeptic": "svake antakelser, scope og second opinion",
            "advisor": "Opus-basert strategisk seniorvurdering ved eksplisitt behov",
            "gpt_advisor": "OpenAI/GPT-basert high-stakes seniorvurdering ved eksplisitt behov",
        }.get(persona.id, persona.role)
    return {
        "product": "product direction, positioning, roadmap, market and customer value",
        "craft": "content, clarity, UI/UX and the public story",
        "architect": "technical shape, operations, data flow, sources/RAG and implementation",
        "business": "cost, pricing and sustainability",
        "legal": "privacy, GDPR and legal risk",
        "skeptic": "weak assumptions, scope and second opinion",
        "advisor": "Opus-based strategic senior review when explicitly needed",
        "gpt_advisor": "OpenAI GPT-based high-stakes senior review when explicitly needed",
    }.get(persona.id, persona.role)


def _team_language_is_norwegian() -> bool:
    language = (TEAM_CONFIG.language or "").strip().lower()
    return language.startswith(("nb", "nn", "no"))


def _team_language_is_bokmal() -> bool:
    language = (TEAM_CONFIG.language or "").strip().lower()
    return language.startswith("nb") or language.startswith("no")


def _looks_like_nynorsk(text: str) -> bool:
    strong_hits = NYNORSK_STRONG_RE.findall(text)
    weak_hits = NYNORSK_WEAK_RE.findall(text)
    return len(strong_hits) >= 2 or (bool(strong_hits) and len(strong_hits) + len(weak_hits) >= 2)


def _truncate_for_slack(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 20].rstrip() + "\n\n...truncated..."

def _dev_team_job_record(response: dict[str, Any]) -> dict[str, Any]:

    job = response.get("job")
    if isinstance(job, dict):
        nested = job.get("job")
        return nested if isinstance(nested, dict) else job
    return response


def _format_dev_team_status(job: dict[str, Any], events: list[Any], client: AiDevTeamClient) -> str:
    job_id = str(job.get("id") or "")
    status = str(job.get("status") or "unknown")
    step = str(job.get("currentStep") or job.get("current_step") or "").strip()
    title = _truncate_for_slack(str(job.get("title") or job.get("prompt") or "Untitled job"), 500)
    link = client.job_url(job_id)
    job_ref = f"<{link}|`{job_id}`>" if link and job_id else f"`{job_id}`"
    lines = [f"AI Dev Team job {job_ref}: `{status}`", title]
    if step:
        lines.append(f"Current step: `{step}`")
    error = _truncate_for_slack(str(job.get("errorMessage") or job.get("error_message") or ""), 500)
    if error:
        lines.append(f"Error: {error}")
    digest = _format_dev_team_operational_digest(job, events, include_activity=True)
    if digest:
        lines.append(digest)
    summary = _format_dev_team_result_summary(events, max_lines=6, max_chars=1200)
    if summary:
        lines.append(summary)
    return "\n".join(line for line in lines if line)


def _format_dev_team_watch_update(job: dict[str, Any], events: list[Any], client: AiDevTeamClient) -> str:
    job_id = str(job.get("id") or "")
    status = str(job.get("status") or "unknown")
    step = str(job.get("currentStep") or job.get("current_step") or "").strip()
    title = _truncate_for_slack(str(job.get("title") or job.get("prompt") or "Untitled job"), 180)
    link = client.job_url(job_id)
    job_ref = f"<{link}|`{job_id}`>" if link and job_id else f"`{job_id}`"
    label = "finished" if status.lower() in DEV_TEAM_TERMINAL_STATUSES else "update"
    lines = [f"AI Dev Team job {job_ref} {label}: `{status}`", title]
    if step:
        lines.append(f"Step: `{step}`")
    error = _truncate_for_slack(str(job.get("errorMessage") or job.get("error_message") or ""), 300)
    if error:
        lines.append(f"Error: {error}")
    digest = _format_dev_team_operational_digest(job, events, include_activity=True)
    if digest:
        lines.append(digest)
    if status.lower() in DEV_TEAM_TERMINAL_STATUSES:
        summary = _format_dev_team_result_summary(events, max_lines=4, max_chars=900)
        if summary:
            lines.append(summary)
    return "\n".join(line for line in lines if line)


def _format_dev_team_terminal_report_header(job: dict[str, Any], events: list[Any], client: AiDevTeamClient) -> str:
    job_id = str(job.get("id") or "")
    status = str(job.get("status") or "unknown")
    title = _truncate_for_slack(str(job.get("title") or job.get("prompt") or "Untitled job"), 220)
    link = client.job_url(job_id)
    job_ref = f"<{link}|`{job_id}`>" if link and job_id else f"`{job_id}`"
    lines = [f"AI Dev Team job {job_ref} finished: `{status}`", title]
    error = _truncate_for_slack(str(job.get("errorMessage") or job.get("error_message") or ""), 500)
    if error:
        lines.append(f"Error: {error}")
    digest = _format_dev_team_operational_digest(job, events, include_activity=False)
    if digest:
        lines.append(digest)
    return "\n".join(line for line in lines if line)


def _dev_team_completion_report_context(job: dict[str, Any], events: list[Any], client: AiDevTeamClient) -> str:
    job_id = str(job.get("id") or "")
    summary_event = _latest_dev_team_summary_event(events)
    summary_payload = _event_payload(summary_event)
    repository = str(job.get("repository") or job.get("repoFullName") or job.get("repo_full_name") or "").strip()
    mode = str(job.get("mode") or _latest_dev_team_mode(events) or "").strip()
    lines = [
        "# AI Dev Team Completion Payload",
        f"Job ID: {job_id or 'unknown'}",
        f"Job URL: {client.job_url(job_id) or 'unavailable'}",
        f"Status: {str(job.get('status') or 'unknown')}",
        f"Mode: {mode or 'unknown'}",
        f"Repository: {repository or 'unknown'}",
        f"Title: {str(job.get('title') or job.get('prompt') or 'Untitled job')}",
    ]
    prompt = str(job.get("prompt") or "").strip()
    if prompt:
        lines.append(f"Original prompt: {_truncate_for_slack(prompt, 1400)}")
    error = str(job.get("errorMessage") or job.get("error_message") or "").strip()
    if error:
        lines.append(f"Error: {_truncate_for_slack(error, 1000)}")
    digest = _format_dev_team_operational_digest(job, events, include_activity=False)
    if digest:
        lines.extend(["", "# Operational Digest", digest])
    if summary_event:
        lines.extend(
            [
                "",
                "# Terminal Event",
                f"Type: {str(summary_event.get('type') or '')}",
                f"Message: {_truncate_for_slack(str(summary_event.get('message') or ''), 1000)}",
                f"Result status: {str(summary_payload.get('status') or summary_payload.get('reviewStatus') or '')}",
            ]
        )
        report_sections = _dev_team_report_sections(summary_payload)
        if report_sections:
            lines.append("")
            lines.append("# Completion Report Text")
            for label, text in report_sections:
                lines.append(f"## {label}")
                lines.append(_truncate_for_slack(text, 9_000))
    fallback_summary = _dev_team_summary_text(summary_event or {}, summary_payload) if summary_event else ""
    if fallback_summary and "Completion Report Text" not in "\n".join(lines):
        lines.extend(["", "# Completion Report Text", _truncate_for_slack(fallback_summary, 9_000)])
    return _truncate_for_slack("\n".join(lines), DEV_TEAM_COMPLETION_REPORT_CONTEXT_CHARS)


def _dev_team_report_sections(payload: dict[str, Any]) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    seen: set[str] = set()
    labels = {
        "fullReport": "Full report",
        "summary": "Summary",
        "slackSummary": "Slack summary",
    }
    for key in ("fullReport", "summary", "slackSummary"):
        value = str(payload.get(key) or "").strip()
        normalized = re.sub(r"\s+", " ", value)
        if not value or normalized in seen:
            continue
        seen.add(normalized)
        sections.append((labels[key], value))
    return sections


def _split_dev_team_slack_report(text: str, *, max_chars: int = DEV_TEAM_SLACK_REPORT_CHUNK_CHARS) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    chunks: list[str] = []
    current = ""
    for block in re.split(r"\n{2,}", clean):
        block = block.strip()
        if not block:
            continue
        separator = "\n\n" if current else ""
        if len(current) + len(separator) + len(block) <= max_chars:
            current = f"{current}{separator}{block}"
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(block) <= max_chars:
            current = block
            continue
        for piece in _split_long_slack_block(block, max_chars=max_chars):
            if current:
                chunks.append(current)
                current = ""
            chunks.append(piece)
    if current:
        chunks.append(current)
    return chunks or [clean[:max_chars]]


def _split_long_slack_block(text: str, *, max_chars: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        line = line.rstrip()
        separator = "\n" if current else ""
        if len(current) + len(separator) + len(line) <= max_chars:
            current = f"{current}{separator}{line}"
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(line) > max_chars:
            chunks.append(line[:max_chars].rstrip())
            line = line[max_chars:].lstrip()
        current = line
    if current:
        chunks.append(current)
    return chunks


def _format_dev_team_operational_digest(job: dict[str, Any], events: list[Any], *, include_activity: bool) -> str:
    lines = [
        _format_dev_team_workflow(job, events),
        _format_dev_team_cost(events),
        _format_dev_team_test_signal(events),
        _format_dev_team_pull_request(events),
        _format_dev_team_latest_activity(events) if include_activity else "",
    ]
    return "\n".join(line for line in lines if line)


def _format_dev_team_workflow(job: dict[str, Any], events: list[Any]) -> str:
    profile_event = _latest_dev_team_event(events, {"workflow.profile.selected"})
    profile_payload = _event_payload(profile_event)
    profile = str(profile_payload.get("profile") or "").strip()
    policy = profile_payload.get("policy") if isinstance(profile_payload.get("policy"), dict) else {}
    details = []
    if profile:
        details.append(f"profile `{profile}`")
    if isinstance(policy, dict):
        tandem_build = str(policy.get("tandemBuild") or "").strip()
        frontier_gate = str(policy.get("frontierGate") or "").strip()
        if tandem_build:
            details.append(f"tandem build `{tandem_build}`")
        if frontier_gate:
            details.append(f"frontier `{frontier_gate}`")
    return f"Workflow: {', '.join(details)}." if details else ""


def _format_dev_team_cost(events: list[Any]) -> str:
    metrics = _latest_dev_team_metrics(events)
    if not metrics:
        return ""
    total_cost = _float_field(metrics.get("totalCostUsd"))
    input_tokens = _int_field(metrics.get("inputTokens"))
    output_tokens = _int_field(metrics.get("outputTokens"))
    step_count = _int_field(metrics.get("stepCount"))
    delegate_count = _int_field(metrics.get("delegateCount"))
    usage_unavailable = _int_field(metrics.get("usageUnavailableCount"))
    budget_status = str(metrics.get("budgetStatus") or "under_soft_cap").replace("_", " ")
    parts = [f"Cost: `{_format_dev_team_usd(total_cost)}` (`{budget_status}`)"]
    if input_tokens or output_tokens:
        parts.append(f"tokens {input_tokens:,} in / {output_tokens:,} out")
    if step_count or delegate_count:
        parts.append(f"steps {step_count}, delegates {delegate_count}")
    if usage_unavailable:
        parts.append(f"usage unavailable for {usage_unavailable} step(s)")
    return "; ".join(parts) + "."


def _format_dev_team_test_signal(events: list[Any]) -> str:
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type") or "")
        role = str(event.get("role") or "")
        if event_type not in {"step.completed", "step.failed"} or not re.search(r"(test|verify)", role, re.I):
            continue
        status = "failed" if event_type == "step.failed" else "completed"
        return f"Tests: `{role}` {status}."
    return ""


def _format_dev_team_pull_request(events: list[Any]) -> str:
    pr = _latest_dev_team_event(events, {"github.pull_request"})
    if pr:
        payload = _event_payload(pr)
        url = str(payload.get("pullRequestUrl") or "").strip()
        number = payload.get("pullRequestNumber")
        label = f"PR #{number}" if isinstance(number, int) else "PR"
        return f"PR: <{url}|{label}>." if url else "PR: opened."
    publish_failed = _latest_dev_team_event(events, {"github.publish.failed"})
    if publish_failed:
        return f"PR: publish failed - {_truncate_for_slack(str(publish_failed.get('message') or 'unknown error'), 240)}"
    publish_skipped = _latest_dev_team_event(events, {"github.publish.skipped"})
    if publish_skipped:
        return f"PR: not opened - {_truncate_for_slack(str(publish_skipped.get('message') or 'skipped'), 240)}"
    return ""


def _format_dev_team_latest_activity(events: list[Any]) -> str:
    event = _latest_dev_team_progress_event(events)
    if not event:
        return ""
    event_type = str(event.get("type") or "")
    payload = _event_payload(event)
    role = str(event.get("role") or payload.get("role") or payload.get("agent") or "").strip()
    message = _truncate_for_slack(str(event.get("message") or ""), 240)
    if event_type == "workflow.profile.selected":
        profile = str(payload.get("profile") or "").strip()
        return f"Latest: workflow profile `{profile}` selected." if profile else "Latest: workflow profile selected."
    if event_type.startswith("step."):
        verb = event_type.split(".", 1)[1]
        return f"Latest: `{role or 'step'}` {verb}."
    if event_type.startswith("subagent."):
        verb = event_type.split(".", 1)[1]
        agent = str(payload.get("agent") or role or "subagent")
        return f"Latest: subagent `{agent}` {verb}."
    if event_type.startswith("mcp.tool."):
        verb = event_type.rsplit(".", 1)[1]
        server = str(payload.get("server") or "mcp")
        tool = str(payload.get("tool") or "tool")
        return f"Latest: MCP `{server}:{tool}` {verb}."
    if event_type in {"review.status", "review.synthesis.completed", "review.tandem.status"}:
        status = str(payload.get("status") or "").strip()
        return f"Latest: review `{status}`." if status else "Latest: review updated."
    if event_type == "workspace.diff":
        stat = str(payload.get("stat") or "").strip().splitlines()
        return f"Latest: workspace diff captured ({stat[-1] if stat else 'changes recorded'})."
    if event_type == "github.pull_request":
        return "Latest: GitHub PR opened."
    if event_type.startswith("github.publish."):
        return f"Latest: {message}"
    if message:
        return f"Latest: {message}"
    return f"Latest: `{event_type}`."


def _format_dev_team_result_summary(events: list[Any], *, max_lines: int, max_chars: int) -> str:
    event = _latest_dev_team_summary_event(events)
    if not event:
        return ""
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    status = str(payload.get("status") or payload.get("reviewStatus") or "").strip()
    raw_summary = _dev_team_summary_text(event, payload)
    if not raw_summary and event.get("type") in {"pipeline.failed", "pipeline.aborted"}:
        raw_summary = str(event.get("message") or "").strip()
    lines = _compact_dev_team_summary_lines(raw_summary, max_lines=max_lines)
    if not status and not lines:
        return ""
    output = []
    if status:
        output.append(f"Result: `{status}`")
    if lines:
        output.append("Summary:")
        output.extend(f"- {line}" for line in lines)
    return _truncate_for_slack("\n".join(output), max_chars)


def _dev_team_summary_text(event: dict[str, Any], payload: dict[str, Any]) -> str:
    event_type = str(event.get("type") or "")
    if event_type in {"review.status", "review.synthesis.completed", "pipeline.completed"}:
        for key in ("summary", "fullReport", "slackSummary"):
            value = str(payload.get(key) or "").strip()
            if value:
                return value
    return str(payload.get("summary") or payload.get("slackSummary") or payload.get("fullReport") or "").strip()


def _latest_dev_team_summary_event(events: list[Any]) -> dict[str, Any] | None:
    preferred = {"review.status", "review.synthesis.completed", "pipeline.completed", "pipeline.failed", "pipeline.aborted"}
    for raw in reversed(events):
        if isinstance(raw, dict) and str(raw.get("type") or "") in preferred:
            return raw
    return None


def _latest_dev_team_event(events: list[Any], event_types: set[str]) -> dict[str, Any] | None:
    for raw in reversed(events):
        if isinstance(raw, dict) and str(raw.get("type") or "") in event_types:
            return raw
    return None


def _event_payload(event: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(event, dict):
        return {}
    payload = event.get("payload")
    return payload if isinstance(payload, dict) else {}


def _latest_dev_team_metrics(events: list[Any]) -> dict[str, Any] | None:
    for raw in reversed(events):
        if not isinstance(raw, dict):
            continue
        payload = _event_payload(raw)
        metrics = payload.get("metrics")
        if isinstance(metrics, dict):
            return metrics
    return None


def _latest_dev_team_mode(events: list[Any]) -> str:
    for raw in reversed(events):
        if not isinstance(raw, dict):
            continue
        payload = _event_payload(raw)
        mode = str(payload.get("mode") or "").strip()
        if mode:
            return mode
    return ""


def _latest_dev_team_progress_event(events: list[Any]) -> dict[str, Any] | None:
    for raw in reversed(events):
        if not isinstance(raw, dict):
            continue
        event_type = str(raw.get("type") or "")
        if event_type == "pipeline.metrics" or event_type.startswith("mcp.tool."):
            continue
        if event_type in DEV_TEAM_PROGRESS_EVENT_TYPES:
            return raw
    return None


def _dev_team_event_signature(event: dict[str, Any] | None) -> str:
    if not event:
        return ""
    event_id = event.get("id")
    if event_id is not None:
        return str(event_id)
    payload = _event_payload(event)
    parts = [
        str(event.get("type") or ""),
        str(event.get("role") or ""),
        str(event.get("message") or ""),
        str(payload.get("status") or payload.get("agent") or payload.get("server") or ""),
    ]
    return "|".join(parts)


def _has_dev_team_publish_signal(events: list[Any]) -> bool:
    return _latest_dev_team_event(events, {"github.pull_request", "github.publish.skipped", "github.publish.failed"}) is not None


def _float_field(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _int_field(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _format_dev_team_usd(value: float) -> str:
    if value <= 0:
        return "$0"
    if value < 0.01:
        return f"${value:.4f}"
    return f"${value:.2f}"


def _compact_dev_team_summary_lines(summary: str, *, max_lines: int) -> list[str]:
    findings = _extract_dev_team_finding_lines(summary, max_lines=max_lines)
    if findings:
        return findings

    output: list[str] = []
    for raw_line in summary.splitlines():
        line = _clean_dev_team_summary_text(raw_line)
        if not line:
            continue
        if line.startswith("```") or line in {"---", "|"}:
            continue
        if line.startswith("|") and line.endswith("|"):
            continue
        if re.match(r"^AI_DEV_TEAM_(?:REVIEW|GATE)_STATUS:", line, re.I):
            continue
        if re.match(r"^(#+\s*)?(independent|smoke review|review report)\b", line, re.I):
            continue
        if re.match(
            r"^(#+\s*)?(result|summary|key findings|findings|consensus findings|positive signals|evidence checked|recommended next actions|residual risk)\b",
            line,
            re.I,
        ):
            continue
        if re.match(r"^(both reviewers|reviewers?|repository|worktree|reviewed|mode|cost)\b", line, re.I):
            continue
        if re.match(r"^(now i|let me|actually,? let me)\b", line, re.I):
            continue
        line = re.sub(r"^#+\s*", "", line)
        line = re.sub(r"^[-*]\s*", "", line)
        line = re.sub(r"^\d+\.\s*", "", line)
        if len(line) < 8:
            continue
        output.append(_truncate_for_slack(line, 220))
        if len(output) >= max_lines:
            return output
    return output


def _extract_dev_team_finding_lines(summary: str, *, max_lines: int) -> list[str]:
    bullets = _extract_dev_team_bullet_finding_lines(summary, max_lines=max_lines)
    if bullets:
        return bullets

    output: list[str] = []
    for raw_line in summary.splitlines():
        cells = _markdown_table_cells(raw_line)
        if len(cells) < 3:
            continue
        if cells[0] == "#" or any(_is_markdown_table_separator(cell) for cell in cells):
            continue

        finding = ""
        severity = ""
        evidence = ""
        if len(cells) >= 4 and cells[0].isdigit() and cells[1].lower() != "finding":
            finding = cells[1]
            severity = cells[2]
            evidence = cells[3]
        elif cells[0].lower() != "finding":
            finding = cells[0]
            severity = cells[1]
            evidence = cells[2]
        if not finding or finding.lower() in {"finding", "issue", "risk"}:
            continue

        severity_label = severity.upper() if re.match(r"^(critical|high|medium|low|info|warning)\b", severity, re.I) else ""
        finding_text = f"{severity_label}: {finding}" if severity_label else finding
        if evidence and evidence.lower() not in {"evidence", "notes", "assessment"}:
            finding_text = f"{finding_text} - {evidence}"
        output.append(_truncate_for_slack(finding_text, 170))
        if len(output) >= max_lines:
            return output
    return output


def _extract_dev_team_bullet_finding_lines(summary: str, *, max_lines: int) -> list[str]:
    output: list[str] = []
    for raw_line in summary.splitlines():
        line = _clean_dev_team_summary_text(raw_line)
        if not re.match(r"^[-*]\s+", raw_line.strip()) and not re.search(r"\bseverity:\s*(critical|high|medium|low|info|warning)\b", line, re.I):
            continue
        if re.match(r"^(key findings|findings|positive signals|evidence checked)\b", line, re.I):
            continue
        normalized = _compact_dev_team_finding_sentence(line)
        if normalized:
            output.append(normalized)
        if len(output) >= max_lines:
            return output
    return output


def _compact_dev_team_finding_sentence(value: str) -> str:
    line = re.sub(r"^[-*]\s*", "", value).strip()
    severity_match = re.search(r"\bSeverity:\s*(critical|high|medium|low|info|warning)\b\.?", line, re.I)
    severity = severity_match.group(1).upper() if severity_match else ""
    line = re.sub(r"\bSeverity:\s*(critical|high|medium|low|info|warning)\b\.?", "", line, flags=re.I).strip()
    line = re.sub(r"\bBoth reviewers confirmed\b.*$", "", line, flags=re.I).strip()
    line = re.sub(r"\bReviewers? confirmed\b.*$", "", line, flags=re.I).strip()
    line = re.sub(r"\bConfirmed via\b.*$", "", line, flags=re.I).strip()
    line = re.sub(r"\s*[.;:]\s*$", "", line).strip()
    if not line:
        return ""

    sentences = [part.strip(" .;:") for part in re.split(r"(?<=[.!?])\s+", line) if part.strip(" .;:")]
    finding = sentences[0] if sentences else line
    evidence = sentences[1] if len(sentences) > 1 else ""
    if not severity:
        prefix_match = re.match(r"^(critical|high|medium|low|info|warning)\s*[:\-]\s*(.+)$", finding, re.I)
        if prefix_match:
            severity = prefix_match.group(1).upper()
            finding = prefix_match.group(2).strip()
    result = f"{severity}: {finding}" if severity else finding
    if evidence:
        result = f"{result} - {evidence}"
    return _truncate_for_slack(result, 170)


def _markdown_table_cells(line: str) -> list[str]:
    stripped = line.strip()
    if not stripped.startswith("|") or not stripped.endswith("|"):
        return []
    return [_clean_dev_team_summary_text(cell) for cell in stripped.strip("|").split("|")]


def _is_markdown_table_separator(value: str) -> bool:
    return bool(re.fullmatch(r":?-{2,}:?", value.replace(" ", "")))


def _clean_dev_team_summary_text(value: str) -> str:
    line = re.sub(r"\s+", " ", value.strip())
    line = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", line)
    line = re.sub(r"__([^_\n]+)__", r"\1", line)
    line = re.sub(r"^#+\s*", "", line)
    return line.strip()


def _format_dev_team_job_list(jobs: list[Any], client: AiDevTeamClient) -> str:
    if not jobs:
        return "No recent AI Dev Team jobs were returned."
    lines = ["Recent AI Dev Team jobs:"]
    for raw in jobs[:5]:
        if not isinstance(raw, dict):
            continue
        job = _dev_team_job_record(raw)
        job_id = str(job.get("id") or "")
        status = str(job.get("status") or "unknown")
        title = _truncate_for_slack(str(job.get("title") or job.get("prompt") or "Untitled job"), 140)
        link = client.job_url(job_id)
        job_ref = f"<{link}|`{job_id}`>" if link and job_id else f"`{job_id}`"
        lines.append(f"- {job_ref} `{status}` {title}")
    return "\n".join(lines)


def _last_dev_team_event(events: list[Any]) -> dict[str, Any] | None:
    for raw in reversed(events):
        if isinstance(raw, dict):
            return raw
    return None


def _dev_team_response_matches_channel(response: dict[str, Any], *, channel_id: str) -> bool:
    """Fail closed unless every authoritative origin event names this channel."""
    expected = channel_id.strip()
    events = response.get("events") if isinstance(response.get("events"), list) else []
    origin_channels: list[str] = []
    for raw in events:
        if not isinstance(raw, dict) or str(raw.get("type") or "") not in DEV_TEAM_ORIGIN_EVENT_TYPES:
            continue
        origin_channel = str(_event_payload(raw).get("channelId") or "").strip()
        if not origin_channel:
            return False
        origin_channels.append(origin_channel)
    return bool(expected and origin_channels and all(value == expected for value in origin_channels))


def _dev_team_events_match_slack_thread(events: list[Any], *, channel_id: str, thread_ts: str | None) -> bool:
    expected_thread = str(thread_ts or "").strip()
    if not expected_thread:
        return False
    for raw in events:
        if not isinstance(raw, dict):
            continue
        payload = _event_payload(raw)
        if str(payload.get("channelId") or "").strip() != channel_id:
            continue
        if str(payload.get("threadTs") or "").strip() == expected_thread:
            return True
    return False


def _dev_team_repository_from_job_or_events(job: dict[str, Any], events: list[Any]) -> str:
    direct = str(job.get("repository") or job.get("repoFullName") or job.get("repo_full_name") or "").strip()
    if direct:
        return direct
    for raw in reversed(events):
        if not isinstance(raw, dict):
            continue
        payload = _event_payload(raw)
        repository = payload.get("repository")
        if isinstance(repository, dict):
            full_name = str(repository.get("fullName") or repository.get("full_name") or "").strip()
            if full_name:
                return full_name
        elif isinstance(repository, str) and repository.strip():
            return repository.strip()
    return ""


def _dev_team_approval_blocks(
    job_id: str,
    *,
    approval_id: str,
    client: AiDevTeamClient,
    title: str = "",
    prompt: str = "",
    repository: str = "",
    follow_up_status: bool = False,
) -> list[dict[str, Any]]:
    link = client.job_url(job_id)
    job_ref = f"<{link}|`{job_id}`>" if link and job_id else f"`{job_id}`"
    details = ["*AI Dev Team approval requested*"]
    details.append(f"Job: {job_ref}")
    if repository:
        details.append(f"Repository: `{repository}`")
    if title:
        details.append(f"Title: {_truncate_for_slack(title, 220)}")
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(details)},
        }
    ]
    blocks.extend(_dev_team_prompt_blocks(prompt))
    if follow_up_status:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": "Status watch: compact progress updates plus final result.",
                    }
                ],
            }
        )
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Approve"},
                    "style": "primary",
                    "action_id": "ai_dev_team_approve_job",
                    "value": encode_dev_team_action_value("approve", job_id=job_id, approval_id=approval_id),
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Deny"},
                    "style": "danger",
                    "action_id": "ai_dev_team_deny_job",
                    "value": encode_dev_team_action_value("deny", job_id=job_id, approval_id=approval_id),
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Abort"},
                    "action_id": "ai_dev_team_abort_job",
                    "value": encode_dev_team_action_value("abort", job_id=job_id),
                },
            ],
        }
    )
    return blocks


def _dev_team_prompt_blocks(prompt: str) -> list[dict[str, Any]]:
    clean_prompt = prompt.strip()
    if not clean_prompt:
        return []
    safe_prompt = clean_prompt.replace("```", "` ` `")
    chunk_size = 2600
    chunks = [safe_prompt[index : index + chunk_size] for index in range(0, len(safe_prompt), chunk_size)]
    total = len(chunks)
    blocks: list[dict[str, Any]] = []
    for index, chunk in enumerate(chunks, start=1):
        label = "*Prompt*" if total == 1 else f"*Prompt ({index}/{total})*"
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"{label}\n```{chunk}```"},
            }
        )
    return blocks


def _model_failure_response(model: str, reason: str) -> ModelResponse:
    text = (
        f"I did not get a usable response from `{model}` ({reason}). "
        "Provider/quota should be checked, or a different model should be used for this turn."
    )
    return ModelResponse(text=text, model=model, raw={"fallback_reason": reason})


def _response_is_provider_refusal(response: ModelResponse) -> bool:
    text = re.sub(r"\s+", " ", response.text or "").strip()
    if not text:
        return False
    return bool(PROVIDER_REFUSAL_RE.search(text))


def _model_response_is_usable(response: ModelResponse) -> bool:
    if _response_is_provider_refusal(response):
        return False
    if response.text.strip():
        return True
    return _model_response_has_tool_call(response)


def _model_response_has_tool_call(response: ModelResponse) -> bool:
    payload = response.raw
    if not isinstance(payload, dict):
        return False
    if _gemini_function_call_args_list(payload, ""):
        return True
    if _chat_completions_function_call_args_list(payload, ""):
        return True
    return False


def _response_hit_output_limit(response: ModelResponse) -> bool:
    raw = response.raw
    if not isinstance(raw, dict):
        return False
    for candidate in raw.get("candidates") or []:
        if isinstance(candidate, dict) and str(candidate.get("finishReason") or "").upper() == "MAX_TOKENS":
            return True
    if str(raw.get("stop_reason") or "").lower() == "max_tokens":
        return True
    incomplete = raw.get("incomplete_details")
    if isinstance(incomplete, dict) and str(incomplete.get("reason") or "").lower() == "max_output_tokens":
        return True
    if str(raw.get("status") or "").lower() == "incomplete":
        return True
    for item in raw.get("output") or []:
        if isinstance(item, dict) and str(item.get("status") or "").lower() == "incomplete":
            return True
    for choice in raw.get("choices") or []:
        if isinstance(choice, dict) and str(choice.get("finish_reason") or "").lower() in {"length", "max_tokens"}:
            return True
    return False


def _response_looks_probably_truncated(response: ModelResponse, *, requested_max_tokens: int) -> bool:
    text = response.text.strip()
    if not text or not _text_looks_cut_off(text):
        return False
    if response.output_tokens and response.output_tokens >= max(200, int(requested_max_tokens * 0.85)):
        return True
    approximate_tokens = len(text) // 4
    return approximate_tokens >= max(200, int(requested_max_tokens * 0.85))


def _text_looks_cut_off(text: str) -> bool:
    stripped = text.rstrip()
    if not stripped:
        return False
    if stripped.count("```") % 2 == 1:
        return True
    if SLACK_EMOJI_ALIAS_END_RE.search(stripped):
        return False
    if stripped[-1] in ".!?…)]}»”\"'`":
        return False
    return bool(TRUNCATED_ENDING_RE.search(stripped)) or len(stripped) > 1800


def _combine_limited_response_with_continuation(initial: ModelResponse, continuation: ModelResponse) -> ModelResponse:
    text = _join_response_continuation(initial.text, continuation.text)
    return ModelResponse(
        text=text,
        model=continuation.model or initial.model,
        input_tokens=initial.input_tokens + continuation.input_tokens,
        output_tokens=initial.output_tokens + continuation.output_tokens,
        raw={
            "continued_from_output_limit": True,
            "initial": initial.raw,
            "continuation": continuation.raw,
        },
    )


def _join_response_continuation(initial: str, continuation: str) -> str:
    left = initial.rstrip()
    right = continuation.lstrip()
    if not left:
        return right
    if not right:
        return left
    if left.endswith(("-", "-", "/")):
        return f"{left}{right}"
    if left.endswith((".", "!", "?", ":", ";", "\n")):
        return f"{left}\n\n{right}"
    return f"{left} {right}"


def _provider_error_reason(exc: Exception) -> str:
    if not isinstance(exc, httpx.HTTPStatusError):
        return type(exc).__name__
    status = exc.response.status_code
    provider_type = ""
    provider_message = ""
    try:
        payload = exc.response.json()
    except Exception:
        provider_message = exc.response.text
    else:
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                provider_type = str(error.get("type") or error.get("code") or "")
                provider_message = str(error.get("message") or "")
            else:
                provider_type = str(payload.get("type") or payload.get("code") or "")
                provider_message = str(payload.get("message") or "")
    parts = [f"http_{status}"]
    if provider_type.strip():
        parts.append(provider_type.strip())
    if provider_message.strip():
        parts.append(_truncate_for_error_reason(provider_message.strip(), 160))
    return ":".join(parts)


def _truncate_for_error_reason(text: str, max_chars: int) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 3].rstrip() + "..."


def _is_retryable_provider_error(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {408, 409, 429, 500, 502, 503, 504, 529}


def _join_reasons(*reasons: str | None) -> str | None:
    clean = [reason for reason in reasons if reason]
    return ";".join(clean) if clean else None


def _previous_doc_state(existing: dict[str, Any] | None) -> dict[str, Any]:
    if not existing:
        return {"exists": False}
    metadata = existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
    return {
        "exists": True,
        "title": str(existing.get("title") or ""),
        "body": str(existing.get("body") or ""),
        "updated_by": str(existing.get("updated_by") or "system"),
        "metadata": metadata,
    }


def _with_required_topic_personas(selected: list[Persona], text: str) -> list[Persona]:
    required_ids: list[str] = []
    if ROUND_TABLE_RE.search(text):
        return default_roster()
    # Legacy role -> lean-roster parent (editor/design -> craft, user_insight ->
    # product, frontend/sources -> architect). Both ids are appended; the
    # consumption loop below drops any the active config does not define.
    if EDITOR_RE.search(text):
        required_ids.extend(["editor", "craft"])
    if USER_INSIGHT_RE.search(text):
        required_ids.extend(["user_insight", "product"])
    if UI_REVIEW_RE.search(text) or DESIGN_ROLE_RE.search(text):
        required_ids.extend(["design", "craft"])
    if FRONTEND_ENGINEERING_RE.search(text) or FRONTEND_ROLE_RE.search(text):
        required_ids.extend(["frontend", "architect"])
    if SOURCE_RE.search(text):
        required_ids.extend(["sources", "architect"])
    if BUSINESS_RE.search(text):
        required_ids.append("business")
    if LEGAL_RE.search(text):
        required_ids.append("legal")
    gpt_advisor_requested = GPT_ADVISOR_RE.search(text)
    if gpt_advisor_requested:
        required_ids.append("gpt_advisor")
    if ADVISOR_RE.search(text) and not gpt_advisor_requested:
        required_ids.append("advisor")
    if not required_ids:
        return selected

    by_id = {persona.id: persona for persona in selected}
    merged = list(selected)
    if "chair" not in by_id:
        merged.insert(0, PERSONAS["chair"])
        by_id["chair"] = PERSONAS["chair"]
    for persona_id in required_ids:
        persona = PERSONAS.get(persona_id)
        if persona is not None and persona_id not in by_id:
            merged.append(persona)
            by_id[persona_id] = persona
    return merged


def _looks_like_team_roster_request(text: str) -> bool:
    return TEAM_ROSTER_REQUEST_RE.search(text.strip()) is not None


OPEN_LOOPS_REQUEST_RE = re.compile(
    r"(\bopen loops?\b|\bloose ends?\b|\boutstanding (items?|things?|stuff)\b|"
    r"\bwhat'?s (still )?(open|outstanding)\b|"
    r"\b(any|show|list|which)\b[^.?!]{0,30}\b(open )?(loops?|follow[- ]?ups?)\b|"
    r"åpne (tråder|løkker|punkter)|løse tråder|"
    r"hva (er )?(åpent|gjenstår)|hva henger\b|\bvis (åpne|løse))",
    re.I,
)

_OPEN_LOOP_KIND_LABELS = {
    "commitment": "commitment",
    "decision": "decision",
    "question": "open question",
    "next_step": "next step",
}


def _looks_like_open_loops_request(text: str) -> bool:
    clean = (text or "").strip()
    return bool(clean) and OPEN_LOOPS_REQUEST_RE.search(clean) is not None


def _format_open_loops_for_slack(loops: list[dict[str, Any]]) -> str:
    if not loops:
        return (
            "*Open loops* - nothing tracked right now. I'll capture new commitments, decisions and next steps "
            "as they come up, and follow up on them."
        )
    lines = ["*Open loops* - what the team is on the hook to follow up on:"]
    for loop in loops:
        owner = str(loop.get("owner") or "").strip()
        owner_part = f" · {owner}" if owner and owner.lower() != "unassigned" else ""
        due = str(loop.get("due_label") or "").strip()
        due_part = f" · due {due}" if due else ""
        label = _OPEN_LOOP_KIND_LABELS.get(str(loop.get("kind") or ""), str(loop.get("kind") or "item"))
        lines.append(f"• [{label}] {str(loop.get('summary') or '').strip()}{owner_part}{due_part}")
    return "\n".join(lines)


def _format_open_loops_context(
    loops: list[dict[str, Any]],
    *,
    limit: int,
    header: str = "# Open Loops (the team is on the hook to follow up on these)",
) -> str:
    if not loops:
        return ""
    parts = [
        header,
        "Surface a relevant one when it genuinely fits the current message; do not force them in or list them all.",
    ]
    for loop in loops[: max(1, limit)]:
        owner = str(loop.get("owner") or "").strip()
        owner_part = f" - owner: {owner}" if owner and owner.lower() != "unassigned" else ""
        parts.append(f"- ({loop.get('kind')}) {str(loop.get('summary') or '').strip()}{owner_part}")
    return "\n".join(parts)


def _screenshot_post_indices(labels: list[str], mode: str) -> set[int]:
    """Which captured tiles to actually post inline in Slack.

    summary -> the first tile per *viewport* (short thread, still visual);
    inline -> every tile; off -> none. All tiles are analyzed regardless.

    Tile labels are ``{viewport}-{section}`` (e.g. ``desktop-top``,
    ``mobile-bottom``), so summary collapses on the viewport, keeping one tile
    (the first/top) per desktop/mobile instead of every legible section.
    """
    clean = (mode or "summary").strip().lower()
    if clean == "inline":
        return set(range(len(labels)))
    if clean == "off":
        return set()
    seen: set[str] = set()
    indices: set[int] = set()
    for idx, label in enumerate(labels):
        viewport = (label or "").split("-", 1)[0]
        if viewport not in seen:
            seen.add(viewport)
            indices.add(idx)
    return indices


def _format_open_loops_kickoff_note(loops: list[dict[str, Any]], *, limit: int = 8) -> str:
    if not loops:
        return ""
    lines = ["*Still open from before* - let's not drop these:"]
    for loop in loops[: max(1, limit)]:
        owner = str(loop.get("owner") or "").strip()
        owner_part = f" · {owner}" if owner and owner.lower() != "unassigned" else ""
        lines.append(f"• {str(loop.get('summary') or '').strip()}{owner_part}")
    return "\n".join(lines)


def _format_persona_usefulness_context(rows: list[dict[str, Any]], *, min_n: int = 4) -> str:
    """Turn the per-persona contribution aggregate into a soft routing prior.

    Only emits a signal once a persona has enough rated rounds (min_n) so the
    router is not steered by one or two noisy data points.
    """
    rated = [row for row in rows if int(row.get("n") or 0) >= min_n]
    strong = [row for row in rated if float(row.get("avg_score") or 0.0) >= 0.34]
    weak = [row for row in rated if float(row.get("avg_score") or 0.0) <= -0.34]
    if not strong and not weak:
        return ""
    parts = [
        "# Casting Signal (recent contribution on THIS channel - a soft prior, not a rule)",
        "Use it to break ties, not to override a teammate whose remit clearly fits the question.",
    ]
    if strong:
        parts.append("Often added clear value here: " + ", ".join(str(row["persona_id"]) for row in strong) + ".")
    if weak:
        parts.append(
            "Often redundant or off-target here: "
            + ", ".join(str(row["persona_id"]) for row in weak)
            + " - include only with a clear reason."
        )
    return "\n".join(parts)


def _format_team_roster(orchestrator: TeamOrchestrator) -> str:
    lines = [
        "*AI team*",
        "Write `@Name` in the message to get a direct reply from one person. These are text aliases, not real Slack users.",
        "",
    ]
    if orchestrator.settings.ai_team_expert_consult_enabled:
        lines.extend(
            [
                "Default roles use cheap models, but can privately check with experts: "
                + f"gpt `{orchestrator.settings.ai_team_expert_senior_model}`, "
                + f"opus `{orchestrator.settings.ai_team_expert_opus_model}`.",
                "",
            ]
        )
    for persona in routing_roster():
        tag = f"@{persona.display_name.split(' (', 1)[0]}"
        model = orchestrator.model_for_persona(persona, "team-roster")
        model_note = f"{_model_short_label(model)} · `{model}`"
        if persona.id == "chair":
            router = orchestrator.settings.ai_team_chair_router_model.strip()
            if router and router != model:
                model_note = f"{model_note}; router: `{router}`"
        if persona.id in ON_DEMAND_ADVISOR_IDS:
            model_note = f"{model_note} · on-demand/expensive"
        lines.append(f"• `{tag}` - {persona.role} - {model_note}")
    return "\n".join(lines)


def _model_short_label(model: str) -> str:
    clean = model.strip().lower()
    if "mimo" in clean or clean.startswith("xiaomi/"):
        return "mimo"
    if "deepseek" in clean:
        return "ds"
    if "opus" in clean:
        return "opus"
    if "sonnet" in clean:
        return "sonnet"
    if "claude" in clean or clean.startswith("anthropic/"):
        return "claude"
    if "gpt-oss" in clean:
        return "gpt-oss"
    if "gpt" in clean or clean.startswith("openai/"):
        return "gpt-pro" if "pro" in clean else "gpt"
    if "gemini" in clean or clean.startswith("google/"):
        return "gemini"
    if "qwen" in clean:
        return "qwen"
    if "glm" in clean or clean.startswith(("z-ai/", "zhipu/")):
        return "glm"
    if "kimi" in clean or clean.startswith("moonshotai/"):
        return "kimi"
    if "minimax" in clean:
        return "minimax"
    return "model"


def _format_peer_reply_context(peer_replies: list[tuple[Persona, PersonaResponseResult]]) -> str:
    if not peer_replies:
        return ""
    parts = [
        "# Peer Replies From This Round",
        (
            "You are replying after these teammates. Review their actual Slack replies, avoid repeating them, "
            "and focus on the most useful second opinion."
        ),
    ]
    for persona, result in peer_replies:
        parts.append(f"## {persona.display_name} ({result.model})\n{_truncate_for_slack(result.text, 1800)}")
    return "\n\n".join(parts)


def _ui_text(english: str) -> str:
    return english


def _team_doc_updated_text(doc_key: str) -> str:
    if _team_language_is_norwegian():
        return f"Oppdaterte live teamkontekst `{doc_key}`. Fremtidige svar behandler dette som gjeldende minne."
    return f"Updated live team context `{doc_key}`. Future replies will treat this as current memory."


def _team_doc_saved_text(doc_key: str, summary: str) -> str:
    short = _truncate_for_slack(summary, 220)
    if _team_language_is_norwegian():
        return f"Lagret i `{doc_key}`: {short}"
    return f"Saved in `{doc_key}`: {short}"


def _channel_memory_saved_text(summary: str) -> str:
    short = _truncate_for_slack(summary, 220)
    if _team_language_is_norwegian():
        return f"Lagret i kanalminne: {short}"
    return f"Saved in channel memory: {short}"


def _looks_like_action_overclaim(text: str) -> bool:
    return (
        ACTION_OVERCLAIM_RE.search(text) is not None
        or DELAYED_FOLLOWUP_OVERCLAIM_RE.search(text) is not None
    )


def _requested_artifact_appears_missing(request_text: str, response_text: str) -> bool:
    if REQUESTED_ARTIFACT_RE.search(request_text) is None:
        return False
    clean_response = response_text.strip()
    if not clean_response:
        return True
    if len(clean_response) > 700:
        return False
    return MISSING_ARTIFACT_RESPONSE_RE.search(clean_response) is not None


def _requested_artifact_allows_english(request_text: str, response_text: str) -> bool:
    if REQUESTED_ARTIFACT_RE.search(request_text) is None:
        return False
    if not re.search(r"\bcodex|prompt\b", request_text, re.I):
        return False
    return re.search(r"```|^\s*(prompt|please|we need|you are|your task)\b", response_text, re.I) is not None


def _looks_like_browser_capture_failure_claim(text: str) -> bool:
    return BROWSER_CAPTURE_FAILURE_CLAIM_RE.search(text) is not None


def _today_in_timezone(timezone_name: str) -> date:
    try:
        zone = ZoneInfo(timezone_name.strip() or "UTC")
    except Exception:
        zone = ZoneInfo("UTC")
    return datetime.now(zone).date()


def _slackify_model_text(text: str) -> str:
    clean = text.strip()
    if not clean:
        return ""
    clean = _flatten_markdown_tables(clean)
    clean = re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", clean, flags=re.MULTILINE)
    clean = re.sub(r"^\s*[-*]\s+", "• ", clean, flags=re.MULTILINE)
    clean = re.sub(r"\*\*([^*\n]+)\*\*", r"*\1*", clean)
    clean = re.sub(r"__([^_\n]+)__", r"*\1*", clean)
    clean = re.sub(r"(?<!\*)\*{3}([^*\n]+)\*{3}(?!\*)", r"*\1*", clean)
    clean = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<\2|\1>", clean)
    clean = re.sub(r"【([^†】]+)†\d+】", r"[\1]", clean)
    clean = _replace_internal_source_ids(clean)
    return clean.strip()


def _replace_internal_source_ids(text: str) -> str:
    source_paths: list[str] = []

    def repo_replacement(match: re.Match[str]) -> str:
        source_paths.append(match.group(2))
        return ""

    clean = INTERNAL_REPO_SOURCE_RE.sub(repo_replacement, text)
    clean = INTERNAL_SLACK_SOURCE_RE.sub("", clean)
    clean = _clean_removed_source_spacing(clean)
    if source_paths:
        clean = _append_human_source_line(clean, source_paths)
    return clean


def _clean_removed_source_spacing(text: str) -> str:
    clean = re.sub(r"[ \t]+([.,;:!?])", r"\1", text)
    clean = re.sub(r"\(\s*\)", "", clean)
    clean = re.sub(r"[ \t]{2,}", " ", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean)
    return clean.strip()


def _append_human_source_line(text: str, paths: list[str]) -> str:
    labels: list[str] = []
    for path in paths:
        label = _human_source_label(path)
        if label and label not in labels:
            labels.append(label)
    if not labels:
        return text
    visible = labels[:4]
    if len(labels) <= 4:
        suffix = ""
    else:
        suffix = f", +{len(labels) - 4} more"
    source_line = "Sources: " + ", ".join(visible) + suffix
    if re.search(r"(?im)^sources:\s", text):
        return text
    return f"{text}\n\n{source_line}".strip()


def _human_source_label(path: str) -> str:
    clean = path.strip().strip("/")
    if not clean:
        return ""
    if clean.startswith(("docs/", "src/pages/")):
        return clean
    parts = clean.split("/")
    if len(parts) <= 2:
        return clean
    return parts[-1]


def _flatten_markdown_tables(text: str) -> str:
    lines = text.splitlines()
    output: list[str] = []
    idx = 0
    while idx < len(lines):
        if idx + 1 < len(lines) and _is_markdown_table_row(lines[idx]) and _is_markdown_table_separator(lines[idx + 1]):
            headers = _split_markdown_table_row(lines[idx])
            idx += 2
            flattened: list[str] = []
            while idx < len(lines) and _is_markdown_table_row(lines[idx]):
                cells = _split_markdown_table_row(lines[idx])
                if cells:
                    flattened.append(_format_table_row_as_bullet(headers, cells))
                idx += 1
            output.extend(flattened)
            continue
        output.append(lines[idx])
        idx += 1
    return "\n".join(output)


def _is_markdown_table_row(line: str) -> bool:
    return "|" in line and len(_split_markdown_table_row(line)) >= 2


def _is_markdown_table_separator(line: str) -> bool:
    cells = _split_markdown_table_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell.strip()) for cell in cells)


def _split_markdown_table_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _format_table_row_as_bullet(headers: list[str], cells: list[str]) -> str:
    title = _strip_table_cell_formatting(cells[0])
    if not title:
        return "- " + " - ".join(cell for cell in cells if cell)
    details: list[str] = []
    for idx, cell in enumerate(cells[1:], start=1):
        clean_cell = cell.strip()
        if not clean_cell:
            continue
        label = _strip_table_cell_formatting(headers[idx]) if idx < len(headers) else ""
        details.append(f"{label}: {clean_cell}" if label else clean_cell)
    suffix = " ".join(details)
    return f"- **{title}:** {suffix}".rstrip()


def _strip_table_cell_formatting(text: str) -> str:
    clean = text.strip()
    clean = re.sub(r"^\*\*([^*\n]+)\*\*$", r"\1", clean)
    clean = re.sub(r"^__([^_\n]+)__$", r"\1", clean)
    return clean.strip()


def _should_suggest_image_generation(text: str) -> bool:
    return IMAGE_DRAFT_RE.search(text.strip()) is not None


def _first_url(text: str) -> str | None:
    return next(iter(_urls_in_text(text)), None)


def _browser_capture_cache_key(url: str) -> str:
    clean = url.strip()
    parsed = urlparse(clean)
    if not parsed.scheme or not parsed.netloc:
        return clean.rstrip("/")
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def _markdown_target_for_text(
    text: str,
    settings: Settings,
    *,
    allowed_specs: list[str] | None = None,
) -> MarkdownUpdateTarget | None:
    if not _has_affirmative_repo_markdown_update_intent(text):
        return None
    configured_specs = settings.repo_list if allowed_specs is None else allowed_specs
    allowed_specs = [repo.strip() for repo in configured_specs if repo.strip()]
    aliases = {
        key: (repo, path)
        for key, (repo, path) in settings.markdown_update_targets.items()
        if _repo_is_allowed_by_specs(repo, allowed_specs) and _is_safe_markdown_path(path)
    }
    # Repository scope grants reads only. Markdown writes are a separate,
    # explicit allowlist; an empty target map disables every write path.
    if not aliases:
        return None

    lower = text.lower()
    explicit_paths = _explicit_markdown_paths(text)
    # One request maps to one file. Multiple distinct .md paths are ambiguous,
    # even when one of them happens to be allowlisted.
    if len({path.lower() for path in explicit_paths}) > 1:
        return None
    explicit_repo_paths = _explicit_repo_markdown_paths(text)
    if len({(repo.lower(), path.lower()) for repo, path in explicit_repo_paths}) > 1:
        return None
    explicit_repo_mentions = list(dict.fromkeys(repo.lower() for repo in _repo_mentions_in_text(text)))
    if len(explicit_repo_mentions) > 1:
        return None
    if explicit_repo_paths:
        return _only_unique_markdown_target(
            match
            for repo, path in explicit_repo_paths
            if (match := _configured_markdown_target(aliases, repo=repo, path=path)) is not None
        )

    mentioned_repos = _mentioned_update_repos(text, allowed_specs)
    if len(mentioned_repos) > 1:
        return None
    mentioned_repo = mentioned_repos[0] if mentioned_repos else None
    if explicit_repo_mentions and not mentioned_repo:
        return None
    if explicit_paths:
        path_matches: list[MarkdownUpdateTarget] = []
        for path in explicit_paths:
            if mentioned_repo:
                match = _configured_markdown_target(aliases, repo=mentioned_repo, path=path)
                if match:
                    path_matches.append(match)
                continue
            path_matches.extend(
                MarkdownUpdateTarget(repo=repo, path=alias_path, label=key)
                for key, (repo, alias_path) in aliases.items()
                if path.lower() in {alias_path.lower(), PurePosixPath(alias_path).name.lower()}
            )
        return _only_unique_markdown_target(path_matches)

    if mentioned_repo:
        conventional_matches: list[MarkdownUpdateTarget] = []
        for filename in ("README.md", "AGENTS.md"):
            if re.search(rf"\b{re.escape(PurePosixPath(filename).stem)}(?:\.md)?\b", lower):
                match = _configured_markdown_target(aliases, repo=mentioned_repo, path=filename)
                if match:
                    conventional_matches.append(match)
        if conventional_matches:
            return _only_unique_markdown_target(conventional_matches)

    alias_matches = [
        MarkdownUpdateTarget(repo=repo, path=path, label=key)
        for key, (repo, path) in aliases.items()
        if re.search(rf"\b{re.escape(key)}\b", lower)
    ]
    if alias_matches:
        return _only_unique_markdown_target(alias_matches)

    mentioned_targets = [
        MarkdownUpdateTarget(repo=repo, path=path, label=key)
        for key, (repo, path) in aliases.items()
        if path.lower() in lower or PurePosixPath(path).name.lower() in lower
    ]
    return _only_unique_markdown_target(mentioned_targets)


def _only_unique_markdown_target(targets: Iterable[MarkdownUpdateTarget]) -> MarkdownUpdateTarget | None:
    unique: dict[tuple[str, str], MarkdownUpdateTarget] = {}
    for target in targets:
        unique.setdefault((target.repo.lower(), target.path.lower()), target)
    return next(iter(unique.values())) if len(unique) == 1 else None


def _has_affirmative_repo_markdown_update_intent(text: str) -> bool:
    """Require a narrowly anchored, uncancelled write instruction.

    This intentionally rejects ambiguous requests. A user can rephrase with a
    separate affirmative instruction when they genuinely want a repository
    write.
    """
    confirmation = REPO_MARKDOWN_CONFIRMATION_RE.search(text)
    if not confirmation:
        return False
    instruction = text[: confirmation.start()].rstrip()
    for match in REPO_MARKDOWN_ACTION_RE.finditer(instruction):
        prefix = instruction[: match.start("verb")]
        boundaries = list(REPO_MARKDOWN_CLAUSE_BOUNDARY_RE.finditer(prefix))
        clause_prefix = prefix[boundaries[-1].end() :] if boundaries else prefix
        if REPO_MARKDOWN_NEGATION_RE.search(clause_prefix):
            continue
        directive_prefix = clause_prefix.strip(" \t,")
        if directive_prefix and REPO_MARKDOWN_AFFIRMATIVE_PREFIX_RE.fullmatch(directive_prefix) is None:
            continue
        if REPO_MARKDOWN_CANCELLATION_RE.search(instruction[match.end("verb") :]):
            continue
        return True
    return False


def _configured_markdown_target(
    aliases: dict[str, tuple[str, str]],
    *,
    repo: str,
    path: str,
) -> MarkdownUpdateTarget | None:
    clean_repo = repo.strip().lower()
    clean_path = path.strip().lstrip("/").lower()
    for key, (configured_repo, configured_path) in aliases.items():
        if configured_repo.lower() == clean_repo and configured_path.lower() == clean_path:
            return MarkdownUpdateTarget(repo=configured_repo, path=configured_path, label=key)
    return None


def _explicit_repo_markdown_paths(text: str) -> list[tuple[str, str]]:
    return [
        (repo.strip(), path.strip().lstrip("/"))
        for repo, path in re.findall(r"`?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):([A-Za-z0-9_.\-/]+\.md)`?", text, re.I)
    ]


def _explicit_markdown_paths(text: str) -> list[str]:
    paths: list[str] = []
    for raw in re.findall(r"`?([A-Za-z0-9_.\-/]+\.md)`?", text, re.I):
        path = raw.strip().lstrip("/")
        if re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:", path):
            continue
        if path not in paths:
            paths.append(path)
    return paths


def _mentioned_update_repo(text: str, allowed_specs: list[str]) -> str | None:
    repos = _mentioned_update_repos(text, allowed_specs)
    return repos[0] if len(repos) == 1 else None


def _mentioned_update_repos(text: str, allowed_specs: list[str]) -> list[str]:
    lower = text.lower()
    matches: list[str] = []

    def add(repo: str) -> None:
        if not any(existing.lower() == repo.lower() for existing in matches):
            matches.append(repo)

    exact_allowed_repos = {repo for repo in allowed_specs if _looks_like_exact_repo_spec(repo)}
    for repo in _repo_mentions_in_text(text):
        if _repo_is_allowed_by_specs(repo, allowed_specs):
            add(repo)
    for repo in sorted(exact_allowed_repos):
        if repo.lower() in lower:
            add(repo)
    for repo in sorted(exact_allowed_repos, key=lambda item: len(item.split("/", 1)[-1]), reverse=True):
        slug = repo.split("/", 1)[-1].lower()
        if re.search(rf"\b{re.escape(slug)}\b", lower) or slug.replace("-", " ") in lower:
            add(repo)
    return matches


def _repo_mentions_in_text(text: str) -> list[str]:
    repos: list[str] = []
    for repo in re.findall(r"(?<![A-Za-z0-9_.:/-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?![A-Za-z0-9_.-])", text):
        if _looks_like_exact_repo_spec(repo) and repo not in repos:
            repos.append(repo)
    return repos


def _repo_is_allowed_by_specs(repo: str, allowed_specs: list[str]) -> bool:
    if not _looks_like_exact_repo_spec(repo):
        return False
    repo_lower = repo.lower()
    owner = repo.split("/", 1)[0].lower()
    for spec in allowed_specs:
        spec_lower = spec.lower()
        if spec_lower.endswith("/*") and spec_lower[:-2] == owner:
            return True
        if repo_lower == spec_lower:
            return True
    return False


def _looks_like_exact_repo_spec(repo: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) is not None


def _is_safe_markdown_path(path: str) -> bool:
    clean = path.strip().lstrip("/")
    if not clean.lower().endswith(".md"):
        return False
    p = PurePosixPath(clean)
    return not p.is_absolute() and ".." not in p.parts


def _strip_markdown_document_response(text: str) -> str:
    clean = text.strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:markdown|md)?\s*", "", clean, flags=re.I)
        clean = re.sub(r"\s*```$", "", clean)
    return clean.strip() + ("\n" if clean.strip() else "")


def _markdown_commit_message(path: str, text: str) -> str:
    stem = PurePosixPath(path).stem.replace("-", " ").replace("_", " ").strip()
    if not stem:
        stem = "Markdown"
    return f"Update {stem} docs"


def _allowed_markdown_aliases_text(settings: Settings, *, allowed_specs: list[str] | None = None) -> str:
    configured_specs = settings.repo_list if allowed_specs is None else allowed_specs
    scope = [repo.strip() for repo in configured_specs if repo.strip()]
    aliases = sorted(
        key
        for key, (repo, path) in settings.markdown_update_targets.items()
        if _repo_is_allowed_by_specs(repo, scope) and _is_safe_markdown_path(path)
    )
    return ", ".join(f"`{alias}`" for alias in aliases) if aliases else "`repo:path.md`"


def _example_markdown_target(settings: Settings, *, allowed_specs: list[str] | None = None) -> str:
    configured_specs = settings.repo_list if allowed_specs is None else allowed_specs
    scope = [repo.strip() for repo in configured_specs if repo.strip()]
    repo = ""
    for alias_repo, _ in settings.markdown_update_targets.values():
        if _repo_is_allowed_by_specs(alias_repo, scope):
            repo = alias_repo
            break
    if not repo:
        repo = next((item for item in scope if _looks_like_exact_repo_spec(item)), "")
    if not repo:
        wildcard = next((item for item in scope if item.endswith("/*")), "")
        repo = f"{wildcard[:-2]}/example-repo" if wildcard else "owner/repo"
    return f"{repo}:docs/roadmap.md"


def _github_markdown_http_error_message(exc: httpx.HTTPStatusError, target: MarkdownUpdateTarget) -> str:
    status = exc.response.status_code
    if status == 409:
        return (
            f"GitHub rejected the update for `{target.repo}:{target.path}` because the file changed while the draft "
            "was being prepared. Review the latest file and request the update again."
        )
    if status == 403:
        return (
            f"GitHub rejected the update for `{target.repo}:{target.path}` with 403. "
            "The GitHub App likely needs Repository permissions -> Contents -> Read and write, "
            "and the installation change must then be approved."
        )
    if status == 404:
        return (
            f"GitHub could not find `{target.repo}:{target.path}`, or the App is not installed on the repository. "
            "Check repository/path and the App installation's repository access."
        )
    return f"GitHub rejected the update for `{target.repo}:{target.path}` with HTTP {status}."


def _preferred_web_domains(text: str) -> list[str]:
    _ = text
    return []


def _urls_in_text(text: str) -> list[str]:
    urls: list[str] = []
    for match in URL_RE.finditer(text):
        url = match.group(0).split("|", 1)[0].rstrip(".,;:!?)]}'\"")
        if url and url not in urls:
            urls.append(url)
    if urls:
        return urls
    for match in BARE_URL_RE.finditer(text):
        url = _normalize_bare_url(match.group(1))
        if url and url not in urls:
            urls.append(url)
    return urls


def _github_live_refs_from_texts(texts: list[str], allowed_specs: list[str]) -> list[GitHubLiveRef]:
    refs: list[GitHubLiveRef] = []
    seen: set[tuple[str, str, str]] = set()
    for text in texts:
        url_repos: set[str] = set()
        for url in _urls_in_text(text):
            ref = _github_live_ref_from_url(url)
            if ref and _repo_is_allowed_by_specs(ref.repo, allowed_specs):
                url_repos.add(ref.repo.lower())
                _append_github_live_ref(refs, seen, ref)
        for repo in _repo_mentions_in_text(text):
            if repo.lower() in url_repos:
                continue
            if _repo_is_allowed_by_specs(repo, allowed_specs):
                _append_github_live_ref(refs, seen, GitHubLiveRef(repo=repo, url=f"https://github.com/{repo}"))
        mentioned_repo = _mentioned_update_repo(text, allowed_specs)
        if mentioned_repo and mentioned_repo.lower() not in url_repos:
            _append_github_live_ref(
                refs,
                seen,
                GitHubLiveRef(repo=mentioned_repo, url=f"https://github.com/{mentioned_repo}"),
            )
        if len(refs) >= MAX_GITHUB_LIVE_REFS:
            break
    return refs[:MAX_GITHUB_LIVE_REFS]


def _append_github_live_ref(refs: list[GitHubLiveRef], seen: set[tuple[str, str, str]], ref: GitHubLiveRef) -> None:
    key = (ref.repo.lower(), (ref.path or "").lower(), ref.branch or "")
    if key in seen:
        return
    seen.add(key)
    refs.append(ref)


def _github_live_ref_from_url(url: str) -> GitHubLiveRef | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "raw.githubusercontent.com":
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        if len(parts) < 4:
            return None
        owner, repo, branch = parts[0], parts[1].removesuffix(".git"), parts[2]
        path = "/".join(parts[3:])
        if not _looks_like_exact_repo_spec(f"{owner}/{repo}"):
            return None
        return GitHubLiveRef(repo=f"{owner}/{repo}", path=path, branch=branch, url=url)
    if host not in {"github.com", "www.github.com"}:
        return None
    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1].removesuffix(".git")
    full_repo = f"{owner}/{repo}"
    if not _looks_like_exact_repo_spec(full_repo):
        return None
    if len(parts) >= 5 and parts[2] in {"blob", "raw"}:
        branch = parts[3]
        path = "/".join(parts[4:])
        return GitHubLiveRef(repo=full_repo, path=path, branch=branch, url=url)
    if len(parts) >= 4 and parts[2] == "tree":
        return GitHubLiveRef(repo=full_repo, branch=parts[3], url=url)
    return GitHubLiveRef(repo=full_repo, url=url)


def _github_file_url(repo: str, path: str, commit_sha: str) -> str:
    ref = commit_sha or "HEAD"
    return f"https://github.com/{repo}/blob/{ref}/{path}"


def _normalize_bare_url(raw: str) -> str | None:
    clean = raw.strip().split("|", 1)[0].rstrip(".,;:!?)]}'\"")
    if not clean or "://" in clean:
        return None
    host = clean.split("/", 1)[0].lower().rstrip(".")
    if "." not in host:
        return None
    tld = host.rsplit(".", 1)[-1]
    if tld not in PUBLIC_BARE_URL_TLDS:
        return None
    return f"https://{clean}"


def _explicit_external_web_search_requested(text: str) -> bool:
    return (
        re.search(
            r"\b("
            r"web\s*search|google|search the web|look up|latest|current|news|verify externally|external sources"
            r")\b",
            text,
            re.I,
        )
        is not None
    )


async def _fetch_direct_url_read(client: httpx.AsyncClient, url: str) -> DirectUrlRead | None:
    github_read = await _fetch_github_direct_url_read(client, url)
    if github_read:
        return github_read
    response = await _get_public_url(client, url)
    content_type = response.headers.get("content-type", "").lower()
    if not _looks_like_text_response(content_type):
        return None
    raw = response.text
    if "html" in content_type:
        title = _html_title(raw) or str(response.url)
        content = _html_to_text(raw)
    else:
        title = str(response.url)
        content = raw
    content = _normalize_direct_url_text(content)
    if not content:
        return None
    return DirectUrlRead(url=str(response.url), title=title, content=_truncate_direct_url_text(content))


async def _fetch_github_direct_url_read(client: httpx.AsyncClient, url: str) -> DirectUrlRead | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "raw.githubusercontent.com":
        response = await _get_public_url(client, url)
        content = _normalize_direct_url_text(response.text)
        if not content:
            return None
        return DirectUrlRead(url=str(response.url), title=PurePosixPath(parsed.path).name or str(response.url), content=_truncate_direct_url_text(content))
    if host not in {"github.com", "www.github.com"}:
        return None
    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1].removesuffix(".git")
    if len(parts) >= 5 and parts[2] == "blob":
        branch = parts[3]
        path = "/".join(parts[4:])
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"
        response = await _get_public_url(client, raw_url)
        content = _normalize_direct_url_text(response.text)
        if not content:
            return None
        return DirectUrlRead(url=url, title=f"{owner}/{repo}:{path}", content=_truncate_direct_url_text(content))

    api_url = f"https://api.github.com/repos/{owner}/{repo}"
    repo_response = await _get_public_url(
        client,
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "ai-team-framework"},
    )
    repo_response.raise_for_status()
    repo_payload = repo_response.json()
    default_branch = str(repo_payload.get("default_branch") or "main")
    description = str(repo_payload.get("description") or "").strip()
    html_url = str(repo_payload.get("html_url") or f"https://github.com/{owner}/{repo}")
    readme_url = f"https://api.github.com/repos/{owner}/{repo}/readme"
    parts_text = [f"Repository: {owner}/{repo}", f"Default branch: {default_branch}"]
    if description:
        parts_text.append(f"Description: {description}")
    try:
        readme_response = await _get_public_url(
            client,
            readme_url,
            headers={"Accept": "application/vnd.github.raw", "User-Agent": "ai-team-framework"},
        )
    except httpx.HTTPStatusError:
        readme_response = None
    if readme_response is not None and readme_response.status_code < 400:
        readme_text = _normalize_direct_url_text(readme_response.text)
        if readme_text:
            parts_text.append(f"README:\n{readme_text}")
    content = _normalize_direct_url_text("\n\n".join(parts_text))
    if not content:
        return None
    return DirectUrlRead(url=html_url, title=f"GitHub - {owner}/{repo}", content=_truncate_direct_url_text(content))


async def _get_public_url(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_redirects: int = 3,
) -> httpx.Response:
    current = await validate_public_url(url)
    request_headers = {
        "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,application/json,*/*;q=0.2",
        "User-Agent": "ai-team-framework/0.1 public-url-reader",
        **(headers or {}),
    }
    for _ in range(max_redirects + 1):
        response = await bounded_public_get(client, current, headers=request_headers)
        if response.is_redirect and response.headers.get("location"):
            current = await validate_public_url(urljoin(current, response.headers["location"]))
            continue
        response.raise_for_status()
        return response
    raise httpx.TooManyRedirects("Too many redirects while reading public URL")


def _looks_like_text_response(content_type: str) -> bool:
    if not content_type:
        return True
    return any(
        marker in content_type
        for marker in [
            "text/",
            "html",
            "json",
            "xml",
            "markdown",
            "javascript",
        ]
    )


def _html_title(raw: str) -> str:
    match = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
    if not match:
        return ""
    return _normalize_direct_url_text(html.unescape(re.sub(r"<[^>]+>", " ", match.group(1))))


def _html_to_text(raw: str) -> str:
    clean = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    clean = re.sub(r"(?is)<br\s*/?>", "\n", clean)
    clean = re.sub(r"(?is)</(?:p|div|section|article|li|h[1-6]|tr)>", "\n", clean)
    clean = re.sub(r"(?is)<[^>]+>", " ", clean)
    return _normalize_direct_url_text(html.unescape(clean))


def _normalize_direct_url_text(text: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.replace("\r", "\n").split("\n")]
    clean_lines = [line for line in lines if line]
    return "\n".join(clean_lines).strip()


def _truncate_direct_url_text(text: str) -> str:
    if len(text) <= MAX_DIRECT_URL_CHARS:
        return text
    return text[: MAX_DIRECT_URL_CHARS - 30].rstrip() + "\n\n...truncated..."


def _format_direct_url_reads(reads: list[DirectUrlRead]) -> str:
    parts: list[str] = ["# Direct URL Reading"]
    parts.append(
        "The system fetched public URL content directly before the answer. Use this as actually-read URL/repository "
        "context. Do not say you lack access to these URLs or ask the user to paste README/page content already shown "
        "here. If the excerpt does not cover a detail, say narrowly that this exact detail is not shown. "
        "This is not screenshot/visual inspection."
    )
    for idx, read in enumerate(reads, start=1):
        parts.append(f"## URL {idx}: {read.title}\nSource: {read.url}\n\n{read.content}")
    return "\n\n".join(parts).strip()


def _format_github_live_reads(reads: list[GitHubLiveRead]) -> str:
    parts: list[str] = ["# Live GitHub Check"]
    parts.append(
        "The system checked configured GitHub repositories through the GitHub App during this Slack turn. "
        "For each repo, current default-branch HEAD was fetched live. If HEAD differed from the last indexed commit "
        "and the ingestion lock was free, repo RAG was refreshed from a tarball pinned to that exact commit before "
        "the answer. If status is 'skipped', the indexed repo context was already at that HEAD. If status is 'busy', "
        "another ingestion was running, but the HEAD/file below is still live GitHub data. Do not claim lack of GitHub "
        "access for these repos."
    )
    for idx, read in enumerate(reads, start=1):
        meta = [
            f"Repo: {read.repo}",
            f"Branch checked: {read.branch or '(unknown)'}",
            f"Current HEAD: {read.commit_sha[:12] if read.commit_sha else '(unknown)'}",
            f"Repo index status: {read.index_status}",
            f"Source: {read.source_url}",
        ]
        if read.path:
            meta.append(f"Fetched file: {read.path}")
        section = f"## GitHub {idx}: {read.title or read.repo}\n" + "\n".join(meta)
        if read.error:
            section += f"\n\nRead note: {read.error}"
        if read.content:
            section += f"\n\nFetched content excerpt:\n{read.content}"
        parts.append(section)
    return "\n\n".join(parts).strip()


def _github_live_citation(read: GitHubLiveRead) -> str:
    sha = read.commit_sha[:12] if read.commit_sha else "unknown"
    path = read.path or "README"
    return f"github-live:{read.repo}:{path}@{sha}"


def _truncate_github_live_text(text: str) -> str:
    if len(text) <= MAX_GITHUB_LIVE_FILE_CHARS:
        return text
    return text[: MAX_GITHUB_LIVE_FILE_CHARS - 30].rstrip() + "\n\n...truncated..."


def _merge_web_contexts(first: WebResearchContext | None, second: WebResearchContext | None) -> WebResearchContext | None:
    if first and second:
        citations = [*first.citations]
        for citation in second.citations:
            if citation not in citations:
                citations.append(citation)
        return WebResearchContext(
            prompt_text=f"{first.prompt_text}\n\n{second.prompt_text}".strip(),
            citations=citations,
        )
    return first or second


def _format_web_research(response: WebResearchResponse) -> str:
    if not response.text.strip() and not response.sources:
        return ""
    parts: list[str] = ["# Public Web Search"]
    if response.text.strip():
        parts.append(response.text.strip())
    if response.sources:
        source_lines = [f"- [{idx}] {_source_citation(source)}" for idx, source in enumerate(response.sources[:8], start=1)]
        parts.append("Sources:\n" + "\n".join(source_lines))
        parts.append(
            "Use this only as public web context. Cite these source URLs for relevant factual claims. "
            "If the search response and sources do not support a claim, mark it as an assumption."
        )
    return "\n\n".join(parts).strip()


def _format_visual_review(
    analysis: str,
    artifacts: list[tuple[CapturedScreenshot, Any]],
    *,
    upload_failures: list[dict[str, str]] | None = None,
    missing_viewports: list[str] | None = None,
    analysis_available: bool = True,
) -> str:
    parts: list[str] = ["# Browser Screenshot Review"]
    if analysis.strip():
        parts.append(analysis.strip())
    if artifacts:
        lines = []
        for screenshot, artifact in artifacts:
            title = screenshot.title.strip() or screenshot.final_url
            mode_note = "full-page" if screenshot.capture_mode == "full_page" else "top-fallback"
            scroll_note = (
                f", scroll y={screenshot.scroll_y}/{screenshot.page_height}"
                if screenshot.page_height and screenshot.page_height > screenshot.height
                else ""
            )
            warning_note = f", note: {screenshot.warning}" if screenshot.warning else ""
            lines.append(
                f"- {screenshot.label} {screenshot.width}x{screenshot.height}: "
                f"{title} ({mode_note}{scroll_note}{warning_note}) - {screenshot.final_url} - {artifact.gcs_uri}"
            )
        parts.append("Screenshots:\n" + "\n".join(lines))
        parts.append(
            "Use this only as visual context from the public page. The screenshots are full-page captures for desktop "
            "and mobile when both succeed. Do not infer private analytics, backend behavior or implementation details "
            "that are not visible."
        )
    if missing_viewports:
        parts.append(
            "Missing screenshot viewports in this turn: "
            + ", ".join(missing_viewports)
            + ". Do not pretend they were reviewed."
        )
    if upload_failures:
        lines = [
            f"- {failure.get('viewport', 'unknown')}: {failure.get('error_type', 'UnknownError')}"
            for failure in upload_failures[:6]
        ]
        upload_status = (
            "Slack upload of screenshots failed, but the screenshots were stored internally and analyzed:"
            if analysis_available
            else "Slack upload of screenshots failed, but the screenshots were stored internally. They were not vision-analyzed in this turn:"
        )
        parts.append(
            upload_status + "\n" + "\n".join(lines)
        )
    return "\n\n".join(parts).strip()


def _stored_visual_analysis_text(artifacts: list[VisualArtifactRecord]) -> str:
    for artifact in reversed(artifacts):
        analysis = artifact.metadata.get("analysis_text")
        if isinstance(analysis, str) and analysis.strip():
            return analysis.strip()
    return ""


def _stored_visual_artifact_label(artifact: VisualArtifactRecord) -> str:
    metadata = artifact.metadata
    viewport = str(metadata.get("viewport") or "screenshot").strip()
    width = metadata.get("width")
    height = metadata.get("height")
    dimensions = f" {width}x{height}" if width and height else ""
    return f"{viewport}{dimensions}".strip()


def _format_stored_visual_review(analysis: str, artifacts: list[VisualArtifactRecord]) -> str:
    parts: list[str] = ["# Browser Screenshot Review"]
    parts.append(
        "This screenshot review was rehydrated from browser screenshot artifacts already captured in this same Slack "
        "thread. Use it as visual context for the current reply when the newest message is about the same page. If the "
        "user asks whether the page changed after this capture, say a fresh browser_capture call is needed."
    )
    if analysis.strip():
        parts.append(analysis.strip())
    lines = []
    missing_viewports = {"desktop", "mobile"}
    for artifact in artifacts:
        metadata = artifact.metadata
        viewport = str(metadata.get("viewport") or "unknown")
        missing_viewports.discard(viewport)
        title = str(metadata.get("title") or metadata.get("final_url") or artifact.gcs_uri).strip()
        width = metadata.get("width")
        height = metadata.get("height")
        capture_mode = str(metadata.get("capture_mode") or "unknown")
        final_url = str(metadata.get("final_url") or metadata.get("url") or "").strip()
        warning = str(metadata.get("warning") or "").strip()
        warning_note = f", note: {warning}" if warning else ""
        dimension_note = f"{width}x{height}" if width and height else artifact.mime_type
        lines.append(
            f"- {viewport} {dimension_note}: {title} ({capture_mode}{warning_note})"
            + (f" - {final_url}" if final_url else "")
            + f" - {artifact.gcs_uri}"
        )
    if lines:
        parts.append("Screenshots:\n" + "\n".join(lines))
    if missing_viewports != {"desktop", "mobile"} and missing_viewports:
        parts.append("Missing screenshot viewports in this stored capture: " + ", ".join(sorted(missing_viewports)) + ".")
    parts.append(
        "Do not infer private analytics, backend behavior or implementation details that are not visible in the screenshots."
    )
    return "\n\n".join(parts).strip()


def _parse_chair_delegation_response(response: ModelResponse) -> dict[str, Any]:
    tool_args = _gemini_function_call_args(response.raw, CHAIR_DELEGATION_TOOL_NAME)
    if isinstance(tool_args, dict):
        return tool_args
    tool_args = _chat_completions_function_call_args(response.raw, CHAIR_DELEGATION_TOOL_NAME)
    if isinstance(tool_args, dict):
        return tool_args
    xml_args = _xml_function_call_args_list(response.text, CHAIR_DELEGATION_TOOL_NAME)
    if xml_args:
        return _normalize_chair_delegation_args(xml_args[0])
    return _parse_json_object(response.text)


def _normalize_chair_delegation_args(args: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(args)
    teammates = normalized.get("teammates")
    if isinstance(teammates, str):
        parsed = _parse_json_value(teammates)
        if isinstance(parsed, list):
            normalized["teammates"] = parsed
    for key in ("use_web_search", "use_browser_capture", "use_github_live_read", "suggest_image_generation"):
        value = normalized.get(key)
        if isinstance(value, str):
            normalized[key] = _truthy(value)
    return normalized


def _expert_consult_requests(payload: dict[str, Any] | None, text: str) -> list[dict[str, Any]]:
    return _persona_tool_requests(payload, text, EXPERT_CONSULT_TOOL_NAME)


def _persona_tool_requests(payload: dict[str, Any] | None, text: str, tool_name: str) -> list[dict[str, Any]]:
    requests = [
        *_gemini_function_call_args_list(payload, tool_name),
        *_chat_completions_function_call_args_list(payload, tool_name),
        *_xml_function_call_args_list(text, tool_name),
    ]
    if requests:
        return requests
    parsed = _parse_json_object(text)
    if not parsed:
        return []
    if str(parsed.get("name") or parsed.get("tool") or "").strip() == tool_name:
        args = parsed.get("arguments") or parsed.get("args") or parsed
        return [args] if isinstance(args, dict) else []
    if isinstance(parsed.get(tool_name), dict):
        return [parsed[tool_name]]
    return []


def _xml_function_call_args_list(text: str, name: str) -> list[dict[str, Any]]:
    if "<function=" not in text:
        return []
    blocks = XML_TOOL_CALL_BLOCK_RE.findall(text) or [text]
    calls: list[dict[str, Any]] = []
    for block in blocks:
        for raw_name, body in XML_FUNCTION_CALL_RE.findall(block):
            if raw_name.strip() != name:
                continue
            args: dict[str, Any] = {}
            for raw_key, raw_value in XML_PARAMETER_RE.findall(body):
                key = raw_key.strip()
                value = html.unescape(re.sub(r"\s+", " ", raw_value).strip())
                if value.lower() == "true":
                    args[key] = True
                elif value.lower() == "false":
                    args[key] = False
                else:
                    args[key] = value
            if args:
                calls.append(args)
    return calls


def _gemini_function_call_args_list(payload: dict[str, Any] | None, name: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    calls: list[dict[str, Any]] = []
    for candidate in payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content")
        if not isinstance(content, dict):
            continue
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            function_call = part.get("functionCall") or part.get("function_call")
            if not isinstance(function_call, dict):
                continue
            if name and str(function_call.get("name") or "") != name:
                continue
            args = function_call.get("args") or function_call.get("arguments")
            if isinstance(args, dict):
                calls.append(args)
            elif isinstance(args, str):
                parsed = _parse_json_object(args)
                if parsed:
                    calls.append(parsed)
    return calls


def _gemini_function_call_args(payload: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    calls = _gemini_function_call_args_list(payload, name)
    return calls[0] if calls else None


def _chat_completions_function_call_args_list(payload: dict[str, Any] | None, name: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    calls: list[dict[str, Any]] = []
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        for message_key in ("message", "delta"):
            message = choice.get(message_key)
            if not isinstance(message, dict):
                continue
            for tool_call in message.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                if name and str(function.get("name") or "") != name:
                    continue
                parsed = _parse_json_object(str(function.get("arguments") or ""))
                if parsed:
                    calls.append(parsed)
            function_call = message.get("function_call")
            if isinstance(function_call, dict) and str(function_call.get("name") or "") == name:
                parsed = _parse_json_object(str(function_call.get("arguments") or ""))
                if parsed:
                    calls.append(parsed)
    return calls


def _chat_completions_function_call_args(payload: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    calls = _chat_completions_function_call_args_list(payload, name)
    return calls[0] if calls else None


def _chair_delegation_persona_ids(decision: dict[str, Any]) -> list[Any] | None:
    if not isinstance(decision, dict):
        return None
    teammates = decision.get("teammates")
    if isinstance(teammates, list):
        return ["chair", *[_routing_person_from_item(item) for item in teammates]]
    replies = decision.get("replies")
    if isinstance(replies, list):
        return [_routing_person_from_item(item) for item in replies]
    persona_ids = decision.get("persona_ids")
    if isinstance(persona_ids, list):
        return persona_ids
    return None


def _routing_person_from_item(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    return item.get("person") or item.get("persona_id") or item.get("id") or item.get("name")


def _persona_id_from_routing_value(raw: Any) -> str:
    clean = str(raw or "").strip().lower()
    if not clean:
        return ""
    if clean in PERSONAS:
        return clean
    if clean in PERSONA_MENTION_ALIASES:
        return PERSONA_MENTION_ALIASES[clean]
    for persona_id, persona in PERSONAS.items():
        display = persona.display_name.lower()
        if clean == display or clean == display.split("(", 1)[0].strip():
            return persona_id
    return clean


def _parse_routing_assignments(decision: dict[str, Any], persona_ids: list[str]) -> dict[str, str]:
    if isinstance(decision, dict):
        assignments = _parse_tool_routing_assignments(decision, persona_ids)
        if assignments:
            return assignments
    raw_assignments = decision.get("instructions")
    if not isinstance(raw_assignments, dict):
        raw_assignments = decision.get("prompts")
    if not isinstance(raw_assignments, dict):
        raw_assignments = decision.get("delegate_prompts")
    if not isinstance(raw_assignments, dict):
        return {}
    assignments: dict[str, str] = {}
    for persona_id in persona_ids:
        raw = raw_assignments.get(persona_id)
        if raw is None:
            raw = raw_assignments.get(PERSONAS[persona_id].display_name)
        text = str(raw or "").strip()
        if text:
            assignments[persona_id] = text[:1200]
    return assignments


def _routing_response_mode(decision: dict[str, Any]) -> str:
    raw = str(decision.get("response_mode") or decision.get("mode") or "").strip().lower()
    raw = raw.replace("-", "_").replace(" ", "_")
    if raw in {"coordinated", "coordinate", "coordinated_single", "single", "one_answer", "one_reply"}:
        return "coordinated"
    return "independent"


def _parse_tool_routing_assignments(decision: dict[str, Any], persona_ids: list[str]) -> dict[str, str]:
    selected = set(persona_ids)
    assignments: dict[str, str] = {}
    chair_prompt = str(decision.get("chair_prompt") or "").strip()
    if "chair" in selected and chair_prompt:
        assignments["chair"] = chair_prompt[:1200]
    for list_key in ("teammates", "replies"):
        items = decision.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            persona_id = _persona_id_from_routing_value(_routing_person_from_item(item))
            if persona_id not in selected:
                continue
            prompt = str(item.get("prompt") or item.get("instruction") or item.get("assignment") or "").strip()
            if prompt:
                assignments[persona_id] = prompt[:1200]
    return assignments


def _direct_persona_ids_from_text(text: str, *, persona_user_ids: dict[str, str] | None = None) -> list[str]:
    matches: list[tuple[int, str]] = []
    lower = text.lower()
    for name, persona_id in PERSONA_MENTION_ALIASES.items():
        match = re.search(rf"(?<![\w@])@{re.escape(name)}\b", lower)
        if match:
            matches.append((match.start(), persona_id))
    user_to_persona = {user_id: persona_id for persona_id, user_id in (persona_user_ids or {}).items() if user_id}
    for match in re.finditer(r"<@([A-Z0-9]+)>", text):
        persona_id = user_to_persona.get(match.group(1))
        if persona_id:
            matches.append((match.start(), persona_id))
    found: list[str] = []
    for _, persona_id in sorted(matches, key=lambda item: item[0]):
        if persona_id and persona_id not in found:
            found.append(persona_id)
    if "skeptic" in found and len(found) > 1:
        found = [persona_id for persona_id in found if persona_id != "skeptic"] + ["skeptic"]
    return found


def _direct_mention_assignments(personas: list[Persona], text: str) -> dict[str, str]:
    return {
        persona.id: (
            "The user tagged you directly in Slack. Answer only what they ask, briefly and concretely. "
            "Do not involve the rest of the team unless the user explicitly asks for it. If the user asks you to create, "
            "summarize or consolidate a prompt, message, checklist or plan, produce the actual copy-ready artifact "
            "in the reply instead of only commenting that it looks good."
        )
        for persona in personas
    }


def _direct_coordination_lead(personas: list[Persona]) -> Persona:
    for persona in personas:
        if persona.id != "skeptic":
            return persona
    return personas[0]


def _is_chair_only_routing(decision: RoutingDecision) -> bool:
    return [persona.id for persona in decision.personas] == ["chair"]


def _should_accept_chair_only_message(text: str) -> bool:
    clean = re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()
    clean = clean.strip(" \t\r\n.,!?")
    if not clean:
        return True
    if LIGHTWEIGHT_CHAIR_ONLY_RE.search(clean):
        return True
    words = re.findall(r"\w+", clean, flags=re.UNICODE)
    if len(words) <= 2 and not any(char in clean for char in "?/"):
        return True
    return False


def _fallback_routing_assignments(personas: list[Persona], reason: str) -> dict[str, str]:
    if not personas:
        return {}
    names = ", ".join(persona.display_name.split(" (", 1)[0] for persona in personas if persona.id != "chair")
    assignments: dict[str, str] = {}
    if "chair" in {persona.id for persona in personas}:
        if names:
            assignments["chair"] = (
                f"The router was too quiet or failed ({reason}). Open briefly and hand off to {names}. "
                "Do not deliver the specialist work yourself."
            )
        else:
            assignments["chair"] = (
                "This is a short process or acknowledgement message. Reply as chair alone and do not claim that other "
                "teammates are involved."
            )
    for persona in personas:
        if persona.id == "chair":
            continue
        assignments[persona.id] = (
            "Reply briefly and concretely from your responsibility area to the user's latest message. If the user asks "
            "for a prompt, checklist, wording or plan, give an actual directly usable contribution."
        )
    if "skeptic" in assignments:
        assignments["skeptic"] = (
            "Reply last as the constructive quality reviewer. Give a short second opinion on risks, gaps or weak "
            "assumptions without repeating the others."
        )
    return assignments


def _format_private_direct_mention_notes(notes: list[PrivatePersonaNote]) -> str:
    if not notes:
        return (
            "# Private Notes From Mentioned Teammates\n"
            "No private teammate notes were available. Do not claim agreement from other teammates."
        )
    parts = [
        "# Private Notes From Mentioned Teammates\n"
        "These notes are not visible in Slack. Use them as actual peer context for one coordinated answer. "
        "Do not claim agreement beyond what the notes support."
    ]
    for note in notes:
        parts.append(f"## {note.persona.display_name} ({note.result.model})\n{_truncate_for_slack(note.result.text, 1800)}")
    return "\n\n".join(parts)


def _format_opening_takes(notes: list[PrivatePersonaNote]) -> str:
    if not notes:
        return ""
    parts = [
        "# Opening Takes From The Other Teammates",
        "These are the other teammates' first-pass takes this round. React to them: say where you agree, where you "
        "disagree and why, and what you would change. Keep it short and add only signal.",
    ]
    for note in notes:
        parts.append(f"## {note.persona.display_name} ({note.result.model})\n{_truncate_for_slack(note.result.text, 1500)}")
    return "\n\n".join(parts)


def _format_coordination_notes(
    opening_notes: list[PrivatePersonaNote],
    deliberation_notes: list[PrivatePersonaNote],
) -> str:
    block = _format_private_direct_mention_notes(opening_notes)
    if not deliberation_notes:
        return block
    parts = [
        "# Deliberation - Where Teammates Pushed Back Or Built On Each Other",
        "After the opening notes above, each teammate saw the others and added this. Reconcile genuine disagreement "
        "explicitly; do not flatten it into false consensus.",
    ]
    for note in deliberation_notes:
        parts.append(f"## {note.persona.display_name} ({note.result.model})\n{_truncate_for_slack(note.result.text, 1200)}")
    return f"{block}\n\n" + "\n\n".join(parts)


def _format_direct_mention_visibility_note(
    personas: list[Persona],
    assignments: dict[str, str] | None = None,
) -> str:
    names = ", ".join(persona.display_name for persona in personas)
    if len(personas) == 1:
        return (
            f"The user tagged {names} directly. This is a direct clarification, not a chair-led team round. "
            "Do not say that the chair or other teammates are involved."
        )
    return (
        f"The user tagged these teammates directly: {names}. Only the tagged teammates should answer. "
        "This is not a chair-led team round. With multiple tagged teammates, the system should combine this into one "
        "coordinated answer."
    )


def _chair_delegation_boundary_rewrite_text(
    text: str,
    *,
    routing_visibility_note: str | None = None,
) -> str | None:
    if not (
        CHAIR_TEAMMATE_SECTION_RE.search(text)
        or CHAIR_DELEGATION_PAYLOAD_RE.search(text)
        or CHAIR_AI_DEV_TEAM_ACTION_LEAK_RE.search(text)
    ):
        return None
    names = _selected_non_chair_names_from_routing_note(routing_visibility_note)
    if names:
        return (
            f"I will frame this briefly and hand off to {_join_names(names)}. "
            "They will take the action and report confirmed results in their own replies."
        )
    return "I will stay in the chair role here and not answer on behalf of the rest of the team."


def _visible_tool_call_leak_rewrite_text(
    text: str,
    *,
    persona: Persona,
    routing_visibility_note: str | None = None,
) -> str | None:
    if not VISIBLE_TOOL_CALL_TEXT_RE.search(text or ""):
        return None
    if persona.id == "chair":
        names = _selected_non_chair_names_from_routing_note(routing_visibility_note)
        if names:
            return (
                f"I will hand this to {_join_names(names)}. "
                "They will use the private tool themselves and report only confirmed results."
            )
        return "I will stay in the chair role and not expose or simulate private tool calls."
    return (
        "I attempted to use a private tool, but no confirmed tool result is available in this reply. "
        "I will not claim the action started without a confirmed result."
    )


def _selected_non_chair_names_from_routing_note(note: str | None) -> list[str]:
    if not note:
        return []
    names: list[str] = []
    for persona in routing_roster():
        if persona.id == "chair":
            continue
        if persona.display_name in note:
            names.append(persona.display_name.split(" (", 1)[0])
    return names


def _join_names(names: list[str]) -> str:
    if len(names) <= 1:
        return names[0] if names else ""
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{', '.join(names[:-1])}, and {names[-1]}"


def _format_routing_visibility_note(personas: list[Persona], assignments: dict[str, str] | None = None) -> str:
    ids = [persona.id for persona in personas]
    names = ", ".join(persona.display_name for persona in personas)
    if ids == ["chair"] or len(personas) <= 1:
        return (
            "The chair plan selected only the chair as visible reply in this turn. "
            "Do not say that other teammates are invited, triggered, involved or going to answer. "
            "Reply as chair alone."
        )
    assignment_lines = []
    for persona in personas:
        assignment = (assignments or {}).get(persona.id)
        if assignment:
            assignment_lines.append(f"- {persona.display_name}: {assignment}")
    assignment_text = "\nPlan selected by the chair:\n" + "\n".join(assignment_lines) if assignment_lines else ""
    return (
        f"The chair plan selected these visible replies in this turn: {names}. "
        "The chair may briefly say who comes next, but must not summarize what they think before they have actually "
        "answered. The chair must also not deliver the specialist work, prompt, checklist or plan if other specialists "
        "were selected; their own replies should do that."
        f"{assignment_text}"
    )


def _source_citation(source: WebResearchSource) -> str:
    title = source.title.strip() or source.domain.strip() or source.url
    domain = source.domain.strip()
    if domain and domain not in title:
        title = f"{title} ({domain})"
    return f"{title} - {source.url}"


def _cross_family_skeptic_model(*, candidates: list[str], peer_models: list[str], seed: str) -> str | None:
    peer_families = [family for family in (_model_family(model) for model in peer_models) if family]
    if not peer_families:
        return None
    unique_families = set(peer_families)
    if len(unique_families) > 1:
        preferred = _models_for_family(candidates, "google")
        preferred = preferred or [model for model in candidates if _model_family(model) not in unique_families]
        preferred = preferred or candidates
        idx = int(hashlib.sha256(f"{seed}:mixed".encode("utf-8")).hexdigest(), 16) % len(preferred)
        return preferred[idx]

    dominant_family = peer_families[0]
    preferred_order = {
        "mimo": ["deepseek", "google", "openai", "anthropic"],
        "deepseek": ["mimo", "google", "openai", "anthropic"],
        "google": ["deepseek", "mimo", "openai", "anthropic"],
        "openai": ["deepseek", "mimo", "google", "anthropic"],
        "anthropic": ["deepseek", "mimo", "google", "openai"],
    }.get(dominant_family, ["deepseek", "mimo", "google", "openai", "anthropic"])
    preferred: list[str] = []
    for family in preferred_order:
        preferred = _models_for_family(candidates, family)
        if preferred:
            break
    preferred = preferred or [model for model in candidates if _model_family(model) != dominant_family]
    if not preferred:
        return None
    idx = int(hashlib.sha256(f"{seed}:{dominant_family}".encode("utf-8")).hexdigest(), 16) % len(preferred)
    return preferred[idx]


def _models_for_family(models: list[str], family: str) -> list[str]:
    return [model for model in models if _model_family(model) == family]


def _expertise_from_request(request: dict[str, Any]) -> str:
    clean = str(request.get("expertise") or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "privacy": "legal",
        "gdpr": "legal",
        "law": "legal",
        "technical": "architecture",
        "tech": "architecture",
        "architect": "architecture",
        "source": "sources",
        "data": "sources",
        "rag": "sources",
        "marketing": "growth",
        "ux": "design",
        "ui": "design",
        "frontend_engineering": "frontend",
        "cost": "business",
        "finance": "business",
        "review": "quality",
        "skeptic": "quality",
    }
    clean = aliases.get(clean, clean)
    allowed = {"legal", "architecture", "product", "growth", "design", "frontend", "sources", "business", "quality", "strategy"}
    return clean if clean in allowed else "quality"


def _expert_model_tier_from_request(request: dict[str, Any]) -> str:
    clean = str(request.get("model_tier") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if clean in {"opus", "claude_opus", "opus_4_7", "opus_4_8"}:
        return "opus"
    return "gpt"


def _ai_dev_team_action_from_request(request: dict[str, Any]) -> str:
    raw_action = str(request.get("action") or "").strip()
    clean = raw_action.lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "create_job": "create",
        "start": "create",
        "run": "create",
        "get": "status",
        "check": "status",
        "jobs": "list",
        "recent": "list",
        "promote_to_build": "promote",
        "promote_plan": "promote",
        "build_from_plan": "promote",
        "implement_plan": "promote",
        "promoter": "promote",
        "promoter_til_bygging": "promote",
        "cancel": "abort",
        "stop": "abort",
        "reject": "deny",
    }
    clean = aliases.get(clean, clean)
    if clean in {"create", "status", "list", "promote", "approve", "deny", "abort"}:
        return clean
    if clean in {"message", "send_message", "reply", "comment"} or request.get("message"):
        return "blocked"
    if raw_action:
        return "blocked"
    if request.get("job_id") or request.get("jobId"):
        return "status"
    return "create"


def _ai_dev_team_job_id_from_request(request: dict[str, Any]) -> str:
    return _clean_expert_field(request.get("job_id") or request.get("jobId"), 120)


def _ai_dev_team_follow_up_status_from_request(request: dict[str, Any]) -> bool:
    value = request.get("follow_up_status")
    if value is None:
        value = (
            request.get("followUpStatus")
            or request.get("watch_status")
            or request.get("watchStatus")
            or request.get("status_watch")
            or request.get("statusWatch")
            or request.get("status_updates")
            or request.get("statusUpdates")
            or request.get("notify_user")
            or request.get("notifyUser")
        )
    if isinstance(value, bool):
        return value
    clean = str(value or "").strip().lower()
    return clean in {"1", "true", "yes", "y", "on"}


AI_DEV_TEAM_PROMPT_MAX_CHARS = 50_000


def _automation_draft_from_tool_request(
    request: dict[str, Any],
    *,
    title: str,
    task_prompt: str,
    event: SlackMessageEvent,
    thread_ts: str,
    persona_id: str,
    default_timezone: str,
    min_interval_minutes: int,
) -> AutomationDraft:
    schedule_kind = str(request.get("schedule_kind") or "").strip().lower()
    timezone = _clean_expert_field(request.get("timezone"), 80) or default_timezone
    ZoneInfo(timezone)
    urls = _automation_tool_urls(request.get("urls"), task_prompt)
    if schedule_kind == "interval":
        interval_minutes = _bounded_int(
            request.get("interval_minutes"),
            default=max(min_interval_minutes, 60),
            minimum=min_interval_minutes,
            maximum=60 * 24 * 30,
        )
        time_of_day = None
    elif schedule_kind == "daily":
        interval_minutes = None
        time_of_day = _automation_time_of_day(request.get("time_of_day"))
    else:
        raise ValueError("schedule_kind must be daily or interval")
    post_policy = str(request.get("post_policy") or "").strip().lower()
    if post_policy not in {"on_change_or_important", "always"}:
        post_policy = "on_change_or_important" if urls else "always"
    next_run_at = next_run_after(
        schedule_kind=schedule_kind,
        interval_minutes=interval_minutes,
        time_of_day=time_of_day,
        timezone=timezone,
    )
    return AutomationDraft(
        title=title,
        description=task_prompt,
        task_prompt=task_prompt,
        kind="watcher" if urls else "scheduled_task",
        schedule_kind=schedule_kind,
        interval_minutes=interval_minutes,
        time_of_day=time_of_day,
        timezone=timezone,
        action_policy="notify_only",
        post_policy=post_policy,
        channel_id=event.channel_id,
        thread_ts=thread_ts,
        created_by=event.user_id,
        source_message_ts=event.message_ts,
        next_run_at=next_run_at,
        metadata={
            "urls": urls,
            "created_from_tool": True,
            "created_by_persona": persona_id,
        },
    )


def _automation_time_of_day(value: Any) -> str:
    clean = _clean_expert_field(value, 20)
    if not clean:
        return "09:00"
    if match := re.fullmatch(r"(\d{1,2})(?::(\d{1,2}))?", clean):
        hour = min(23, max(0, int(match.group(1))))
        minute = min(59, max(0, int(match.group(2) or "0")))
        return f"{hour:02d}:{minute:02d}"
    raise ValueError("time_of_day must use HH:MM format")


def _automation_tool_urls(value: Any, task_prompt: str) -> list[str]:
    urls: list[str] = []
    raw_items = value if isinstance(value, list) else [value]
    for item in raw_items:
        clean = _clean_expert_field(item, 1200)
        if not clean:
            continue
        for url in _urls_in_text(clean):
            if url not in urls:
                urls.append(url)
    for url in _urls_in_text(task_prompt):
        if url not in urls:
            urls.append(url)
    return urls[:10]


SLACK_CONTEXT_ACTIONS = {
    "current_thread",
    "recent_threads",
    "thread",
    "search_channel_history",
    "recent_messages",
}
SLACK_CONTEXT_SEARCH_STOPWORDS = {
    "about",
    "after",
    "again",
    "basert",
    "before",
    "channel",
    "could",
    "earlier",
    "forrige",
    "history",
    "husker",
    "latest",
    "last",
    "message",
    "messages",
    "previous",
    "recent",
    "said",
    "search",
    "siste",
    "slack",
    "thread",
    "threads",
    "tidligere",
    "tråd",
    "tråden",
    "trådene",
    "tråder",
    "what",
    "when",
}


def _slack_context_action(value: Any) -> str:
    action = str(value or "").strip().lower().replace("-", "_")
    return action if action in SLACK_CONTEXT_ACTIONS else "recent_messages"


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    number = _int_field(value) or default
    return min(max(number, minimum), maximum)


def _slack_context_search_terms(query: str) -> list[str]:
    terms: list[str] = []
    for token in re.findall(r"[a-zA-ZæøåÆØÅ0-9_]{3,}", query.lower()):
        if token in SLACK_CONTEXT_SEARCH_STOPWORDS or token in terms:
            continue
        terms.append(token)
        if len(terms) >= 12:
            break
    return terms


def _clean_ai_dev_team_prompt(value: Any) -> str:
    clean = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    clean = re.sub(r"[ \t]+\n", "\n", clean)
    clean = re.sub(r"\n{5,}", "\n\n\n\n", clean)
    return clean


def _clean_expert_field(value: Any, max_chars: int) -> str:
    clean = str(value or "").strip()
    clean = re.sub(r"\s+", " ", clean)
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 20].rstrip() + " ...[kortet ned]"


def _clean_expert_constraints(value: Any) -> str:
    if not isinstance(value, list):
        clean = _clean_expert_field(value, 800)
        return f"- {clean}" if clean else ""
    lines = []
    for item in value[:8]:
        clean = _clean_expert_field(item, 220)
        if clean:
            lines.append(f"- {clean}")
    return "\n".join(lines)


def _dominant_model_family(models: list[str]) -> str | None:
    counts: dict[str, int] = {}
    last_family: str | None = None
    for model in models:
        family = _model_family(model)
        if not family:
            continue
        counts[family] = counts.get(family, 0) + 1
        last_family = family
    if not counts:
        return None
    top_count = max(counts.values())
    top_families = {family for family, count in counts.items() if count == top_count}
    if last_family in top_families:
        return last_family
    return sorted(top_families)[0]


def _model_family(model: str) -> str | None:
    clean = model.strip().lower()
    if not clean:
        return None
    # OpenRouter is a gateway, not a model family: strip the gateway prefix so
    # the vendor inside (qwen, z-ai/glm, moonshotai/kimi, mistral, ...) is what
    # decides the family. Without this every openrouter/* model collapses to one
    # "openrouter" family and the cross-family skeptic stops being cross-family.
    if clean.startswith("openrouter/"):
        clean = clean.split("/", 1)[1]
    if clean.startswith("openai/") or clean.startswith("gpt-") or re.match(r"o\d", clean):
        return "openai"
    if clean.startswith("anthropic/") or clean.startswith("claude-"):
        return "anthropic"
    if clean.startswith("google/") or clean.startswith("gemini-"):
        return "google"
    if clean.startswith("local/"):
        return "local"
    if clean.startswith(("mimo/", "xiaomi/")) or clean.startswith("mimo-v2"):
        return "mimo"
    if clean.startswith("deepseek/") or clean.startswith("deepseek-v"):
        return "deepseek"
    if "claude" in clean:
        return "anthropic"
    if "gpt" in clean or "openai" in clean:
        return "openai"
    if "gemini" in clean:
        return "google"
    if "mimo" in clean:
        return "mimo"
    if "deepseek" in clean:
        return "deepseek"
    if "glm" in clean or clean.startswith(("z-ai/", "zhipu/")):
        return "glm"
    if "qwen" in clean:
        return "qwen"
    if "kimi" in clean or clean.startswith("moonshotai/"):
        return "kimi"
    if "minimax" in clean:
        return "minimax"
    if "/" in clean:
        return clean.split("/", 1)[0]
    return clean


def _provider_model_id_for_family(model: str) -> str:
    clean = model.strip().lower()
    return clean.split("/", 1)[1] if "/" in clean else clean


def _empty_response_retry_thinking(model: str) -> str:
    clean = model.strip().lower()
    if ("gemini-3" in clean or "/gemini-3" in clean) and "flash" in clean:
        return "minimal"
    if "gemini-3" in clean or "/gemini-3" in clean:
        return "low"
    return "low"


def _empty_response_retry_max_tokens(model: str, requested_max_tokens: int) -> int:
    if _model_family(model) == "google":
        return max(requested_max_tokens, 2200)
    return max(requested_max_tokens, 1400)


def _fallback_thinking(model: str, *, tools: list[dict[str, Any]] | None = None) -> str:
    family = _model_family(model)
    if family in {"deepseek", "local"}:
        return "low"
    if family == "google":
        return _empty_response_retry_thinking(model)
    return "medium"


def _fallback_max_tokens(model: str) -> int:
    if _model_family(model) == "google":
        return 2200
    return 1200


def _is_supported_chat_model(model: str) -> bool:
    clean = model.strip().lower()
    if clean.startswith(("google/", "gemini-", "claude-", "anthropic/", "deepseek/", "mimo/", "xiaomi/", "local/")):
        return True
    if clean in {"deepseek-v4-pro", "deepseek-v4-flash"} or clean.startswith("mimo-v2"):
        return True
    if "/" not in clean:
        return False
    publisher, _ = clean.split("/", 1)
    return publisher in {"deepseek-ai", "openai", "qwen"}


def _doc_target_for_text(text: str) -> tuple[str, str]:
    lower = text.lower()
    if any(word in lower for word in ["roadmap", "milestone", "priorit"]):
        key = "roadmap"
    elif any(word in lower for word in ["launch", "go-to-market", "gtm", "rollout"]):
        key = "launch_strategy"
    elif any(word in lower for word in ["positioning", "copy", "messaging", "marketing"]):
        key = "positioning"
    elif any(word in lower for word in ["persona", "team identity", "ai team", "employee"]):
        key = "team_identity"
    elif any(word in lower for word in ["operating", "workflow", "rule", "policy", "setup", "memory"]):
        key = "operating_rules"
    else:
        key = "product_direction"
    return key, LIVE_DOCS[key]


def _parse_json_object(text: str) -> dict[str, Any] | None:
    clean = text.strip()
    if clean.startswith("```"):
        clean = clean.strip("`").strip()
        if clean.lower().startswith("json"):
            clean = clean[4:].strip()
    start = clean.find("{")
    end = clean.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(clean[start : end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_value(text: str) -> Any:
    clean = text.strip()
    if clean.startswith("```"):
        clean = clean.strip("`").strip()
        if clean.lower().startswith("json"):
            clean = clean[4:].strip()
    try:
        return json.loads(clean)
    except json.JSONDecodeError:
        return None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value)


def _float_or_zero(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
