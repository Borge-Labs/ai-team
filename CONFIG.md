# Configuration

AI Team keeps product- and company-specific behavior in `CONFIG_PATH`. The
framework code should stay generic; your config supplies the team identity,
language, roles, models, routing hints, docs and repository scopes.

## Directory Shape

```text
config/<name>/
  team.yaml
  context-pack.md
  personas/
    chair.md
    product.md
    editor.md
    ...
```

Use `starter-config/` for the smallest first deployment. It has three teammates,
one provider and no optional connectors. `example-config/` demonstrates the
fuller roles/workstreams contract, while `config/default/` is the repository's
development/test template.

## team.yaml

`team.yaml` defines the deployable team contract:

- team name, organization, language and response style
- AI team lead persona ID
- default roster and routing roster
- routing policy for the team lead/router
- live document keys and titles
- connector and artifact type metadata
- channel/workstream profiles
- persona aliases, model choices, daily focus, tools and routing hints
- optional channel-specific repository scopes, daily kickoff settings and
  response rules

Use config aliases and routing hints for domain-specific vocabulary. The
application code should not need to know your product's terminology.

Channel `connector_scopes` are descriptive routing/context metadata except for
`github:owner/repo` and `github:owner/*`, which are enforced as repository read
scopes. Entries such as `public_web:public` do not enable network access by
themselves. Public web search and browser capture are controlled by their global
feature flags plus each persona's tool list; both should remain disabled unless
the deployment threat model permits them.

Model-call fallbacks are disabled by default. `AI_TEAM_FALLBACK_MODELS` is an
ordered, explicit list; every configured entry may receive the same Slack and
context payload after an earlier model fails or refuses. Keep it empty for a
single-provider boundary. Background summaries, open-loop tracking and other
utility calls use `AI_TEAM_UTILITY_MODEL`, which defaults to the chair router.

## Persona Tools

Each persona can have a `tools:` list in `team.yaml`. Most names control which
private tools the model may call during its own response. A few names are
passive capability flags used by the framework when assigning work.

Common context tools:

- `web_search`: read public URLs or search the public web.
- `github_context`: refresh/read configured GitHub repository context.
- `browser_capture`: capture public web-page screenshots for UI review. This
  tool is hidden and blocked unless `AI_TEAM_WEB_CAPTURE_ENABLED=true`, and it
  also requires the opt-in Docker `browser` target or Python `browser` extra.
- `expert_consult`: ask a compact private second-opinion model.

Passive capability flags:

- `image_analysis`: marks a persona as a good owner for uploaded image/mockup
  analysis. Uploaded images are analyzed automatically by the service; this is
  not a callable model function. Use `browser_capture` for live URL screenshots.

Action tools should be assigned more narrowly:

- `ai_dev_team`: create, inspect or promote jobs in a connected coding-agent
  runtime. Personas cannot steer an active job. Create/promote also require an
  exact repository in the current channel's independent
  `AI_DEV_TEAM_REPO_CHANNEL_SCOPES`; an empty scope disables those actions.
  Approval, denial and abort controls stay with configured Slack admins.

The default template gives read-only context tools broadly, but limits
`ai_dev_team` to technical implementation owners. Keep that split unless your
deployment has a clear reason to let more personas initiate coding sessions.

Automatic memory curation is separately opt-in with
`AI_TEAM_MEMORY_CURATOR_ENABLED=true`. Enabling it sends ordinary human Slack
messages and short thread excerpts to model calls and may persist selected
decision-grade channel memory or rewrite project-context docs. Explicit human
remember/update commands do not depend on the automatic curator.

## context-pack.md

`context-pack.md` is one-time bootstrap context. At startup the service inserts
it into the configured live team doc only if that doc does not already exist.
After that, runtime memory lives in Postgres. Updating the Markdown bootstrap
file later does not automatically overwrite live memory.

Put stable project context here: mission, constraints, source posture, launch
state, known risks and operating rules. Do not put secrets in this file.

## personas/*.md

Each persona file is Markdown with small frontmatter:

```markdown
---
id: product
display_name: Nora (Product Lead)
role: product leadership, roadmap and positioning
model_kind: default
---
This is an AI teammate.

Persona instructions go here.
```

Keep reusable role behavior in persona prompts. Put project-specific facts,
constraints and terminology in the config copy for that deployment.

## Creating A New Config

```bash
cp -R starter-config my-config
```

Then:

1. Edit `team.yaml` with your team name, aliases, models and routing hints. The
   starter uses only `openai/gpt-5.4-mini`; add provider keys only when you add
   models from another provider.
2. Replace `context-pack.md` with your project briefing.
3. Adjust `personas/*.md` for your domain and tone.
4. Run with `CONFIG_PATH=my-config` locally, or mount it as `/app/config` in
   Docker.

The resulting config should be portable: another deployment can use a different
config directory without changing framework code.

To explore channel profiles, connectors, optional tools and a larger roster,
copy `example-config/` instead after the starter message flow is working.

## What Belongs In Config

Put these in config:

- names, titles, languages, tone and response style
- product/company briefing and operating principles
- persona-specific instructions
- routing hints and aliases
- repository read scopes and exact admin-only Markdown write targets
- channel/workstream rules
- automation policy defaults

Do not put these in config:

- API keys, Slack tokens or private keys
- database connection strings
- provider secrets
- environment-specific URLs that should vary between deploys

Use `.env` locally and a secret manager in production.

## Environment Variables

| Name | Required | Description |
| --- | --- | --- |
| `SLACK_BOT_TOKEN` | Yes | Slack bot token used to post messages. |
| `SLACK_SIGNING_SECRET` | Yes | Verifies every Slack HTTPS event and interaction request. |
| `OPENAI_API_KEY` | For the starter | The starter config's only model-provider credential. |
| `AI_TEAM_UTILITY_MODEL` | Optional | Model for background summaries, open-loop tracking, memory updates, GitHub Markdown drafting and opt-in casting feedback. Defaults to `AI_TEAM_CHAIR_ROUTER_MODEL`; the starter pins both to OpenAI. |
| `AI_TEAM_FALLBACK_MODELS` | Optional | Ordered comma-separated fallback models for failed/refused chat calls. Empty by default. Each entry is an explicit choice to resend the same Slack/context payload to that model/provider. |
| `CONFIG_PATH` | No | Config directory inside the container. Compose sets `/app/config`. |
| `SLACK_BOARDROOM_CHANNEL_ID` | For the starter | Primary Slack channel and the starter's default allow-list. |
| `SLACK_ALLOWED_CHANNEL_IDS` | Optional | Additional comma-separated channels the app may answer in. If no channel IDs are configured anywhere, Slack events fail closed. |
| `SLACK_PROJECT_CONTEXT_CHANNEL_ID` | Optional | Channel that owns shared live team docs. Defaults to the primary channel. |
| `AI_TEAM_ADMIN_SLACK_USER_IDS` | For action approvals | Comma-separated Slack user IDs allowed to approve/deny/abort coding jobs, apply allowlisted GitHub Markdown writes, and administer another user's automation. |
| `DATABASE_URL` | In production | Postgres+pgvector connection string. Compose supplies a local default when empty. |
| `AI_TEAM_RUN_MIGRATIONS` | Optional | Apply numbered migrations and allow runtime compatibility DDL. Defaults to `true`; set `false` only for a complete externally managed schema. |
| `AI_TEAM_INTERNAL_TOKEN` | Optional | Bearer token for protected maintenance endpoints. |
| `ANTHROPIC_API_KEY` | Optional | Enables `anthropic/...` models. |
| `DEEPSEEK_API_KEY` | Optional | Enables `deepseek/...` models. |
| `MIMO_API_KEY` | Optional | Enables `mimo/...` models. |
| `OPENROUTER_API_KEY` | Optional | Enables `openrouter/...` models through the OpenRouter gateway, for example `openrouter/z-ai/glm-5.2`. |
| `GOOGLE_CLOUD_PROJECT` / `VERTEX_PROJECT` | For Vertex/Gemini features | Enables Vertex models, embeddings, web search and image generation. |
| `AI_TEAM_GCS_BUCKET` | For persisted visual artifacts | Stores screenshots and generated images. |
| `AI_TEAM_ARTIFACT_DIR` | Optional | Local/PVC artifact directory for screenshots and generated images when GCS is not used. |
| `AI_TEAM_ARTIFACT_BASE_URL` | Optional | Public or internal URL prefix for locally stored artifacts. |
| `AI_TEAM_LOCAL_AI_BASE_URL` | Optional | OpenAI-compatible `/v1` base URL for local chat or vision models, for example llama.cpp/vLLM. |
| `AI_TEAM_LOCAL_AI_API_KEY` | Optional | Bearer token for the local OpenAI-compatible model endpoint, if required. |
| `AI_TEAM_PERSONAL_DATA_EGRESS` | Optional | Text-payload policy for real Norwegian personal identifiers (fødselsnummer/D-nummer) sent to OpenAI/Anthropic/DeepSeek/MiMo/OpenRouter: `redact` (default), `block`, or `off`. It cannot inspect image bytes or custom embedding/web-gateway calls. Vertex and `local/` models bypass it; verify their actual region/endpoints separately. |
| `AI_TEAM_VISION_MODEL` | Optional | Primary model used for screenshot and uploaded-image analysis. Supports Vertex, OpenAI-compatible MiMo/OpenRouter, and `local/<served-model>` with `AI_TEAM_LOCAL_AI_BASE_URL`. Defaults to `VERTEX_VISION_MODEL` (`google/gemini-3.1-pro-preview`). Long pages are captured as viewport-height tiles so text stays legible. |
| `AI_TEAM_VISION_FALLBACK_MODEL` | Optional | Secondary vision model tried when the primary vision model fails. Defaults to `google/gemini-3.5-flash`. |
| `AI_TEAM_EMBEDDING_BASE_URL` | Optional | OpenAI-compatible `/v1` base URL for repo-context embeddings. |
| `AI_TEAM_EMBEDDING_API_KEY` | Optional | Bearer token for the OpenAI-compatible embedding backend. |
| `AI_TEAM_EMBEDDING_MODEL` | Optional | Embedding model name for repository/context semantic search. Empty disables embedding calls; setting it explicitly uses the configured embedding backend or Vertex project. |
| `AI_TEAM_EMBEDDING_VECTOR_DIMENSIONS` | Optional | Truncate embedding vectors to match the database schema, for example `768`. |
| `AI_TEAM_WEB_RESEARCH_GATEWAY_URL` | Optional | Screened web gateway URL for public web/source context instead of Vertex Google Search grounding. |
| `AI_TEAM_IMAGE_GENERATION_ENABLED` | Optional | Enables the image generation button/action. Defaults to `false`. |
| `AI_TEAM_IMAGE_MODEL` | Optional | Image generation model when image generation is enabled. Defaults to `VERTEX_IMAGE_MODEL`. |
| `AI_TEAM_IMAGE_ESTIMATED_COST_USD` | Optional | Fixed estimated cost recorded after each successful image-generation provider call. Defaults to `0.05`; image APIs do not report token usage here. |
| `GITHUB_APP_ID` | Optional | GitHub App id for repo indexing and Markdown updates. |
| `GITHUB_APP_PRIVATE_KEY_PEM` | Optional | GitHub App private key, supplied only through environment/secrets. |
| `GITHUB_APP_INSTALLATION_ID` | Optional | GitHub App installation id. |
| `GITHUB_ADDITIONAL_APPS` | Optional | Additional `owner=app_id:installation_id:PRIVATE_KEY_ENV` app mappings. |
| `GITHUB_REPOS` | Optional | Comma-separated `owner/repo` or `owner/*` repo specs to index. |
| `GITHUB_REPO_CHANNEL_SCOPES` | Optional | Per-channel repo read/index scopes in `C1=owner/repo|owner/*;C2=` form. An explicit empty assignment denies all indexed-repo retrieval for that channel instead of falling back to `GITHUB_REPOS`. |
| `GITHUB_MARKDOWN_UPDATE_TARGETS` | Optional | Exact admin-only write allowlist in `alias=owner/repo:path.md` form. Repository scopes grant reads only; an empty target list disables Markdown writes. |
| `AI_DEV_TEAM_BASE_URL` | Optional | Internal base URL for a separate AI Dev Team addon service. |
| `AI_DEV_TEAM_INTERNAL_TOKEN` | Optional | Bearer token AI Team uses when calling the AI Dev Team addon. |
| `AI_DEV_TEAM_WEB_URL` | Optional | Public web UI URL included in Slack status messages. |
| `AI_DEV_TEAM_REPO_CHANNEL_SCOPES` | Required for persona create/promote | Separate action allowlist in `C1=owner/repo|owner/other;C2=org/repo` form. Only exact `owner/repo` entries are accepted; wildcards are ignored. Empty disables persona creation and all Slack promotion. It does not inherit GitHub read/index scopes. |
| `AI_TEAM_TIMEZONE` | Optional | Workspace timezone used for local-day estimated-usage boundaries and kickoffs. Defaults to `UTC`; DST days use their real 23/25-hour UTC interval. |
| `AI_TEAM_DAILY_BUDGET_USD` | Optional | Soft estimated runtime-model threshold. Defaults to `3`; this is not a provider billing cap. |
| `AI_TEAM_MAX_PERSONAS_PER_EVENT` | Optional | Max teammates selected per event. Defaults to `5`. |
| `AI_TEAM_WEB_SEARCH_ENABLED` | Optional | Enable public web/source reading. Defaults to `false`. A persona must also have the relevant tool. |
| `AI_TEAM_EXPERT_CONSULT_ENABLED` | Optional | Expose configured expert-consult model calls to eligible personas. Defaults to `false`. |
| `AI_TEAM_BUILD_TARGET` | Compose only | Docker build target: `runtime` (default, no Playwright/Chromium) or opt-in `browser`. |
| `AI_TEAM_WEB_CAPTURE_ENABLED` | Optional | Expose and enable browser screenshot capture. Defaults to `false`; also requires the `browser` image target or Python browser extra. |
| `AI_TEAM_MAX_IMAGE_BYTES` | Optional | Maximum Slack image upload size accepted for vision analysis. Defaults to `10000000`. |
| `AI_TEAM_AUTOMATIONS_ENABLED` | Optional | Enable confirmed scheduled checks/watchers. Defaults to `false`. |
| `AI_TEAM_AUTOMATION_TIMEZONE` | Optional | Default timezone for human schedule parsing. Defaults to `UTC`. |
| `AI_TEAM_MEMORY_CURATOR_ENABLED` | Optional | Let model-based curation inspect ordinary human messages/thread excerpts and persist selected decision-grade channel memory or project docs. Defaults to `false`; explicit remember/update commands remain available when it is off. |
| `AI_TEAM_CASTING_FEEDBACK_ENABLED` | Optional | Send multi-person Slack rounds to `AI_TEAM_UTILITY_MODEL` for contribution scoring. Defaults to `false`. |

Browser capture defaults off in both settings and the supplied `.env.example`;
disabled means its persona tool is neither exposed nor executed. The starter
also pins its router and utility model to OpenAI, leaves the explicit fallback
list empty, and disables casting feedback, web search, automations, expert consultation and
automatic memory curation. Review
and configure each optional feature's provider, storage, network and approval
requirements before enabling it.

### Estimated runtime-model budget

`AI_TEAM_DAILY_BUDGET_USD` is a best-effort preflight threshold over usage that
AI Team has estimated and recorded for the current `AI_TEAM_TIMEZONE` calendar
day. When the recorded estimate is already at or above the threshold, the app
does not start a new normal Slack turn, automation model run, daily-kickoff
model round, AI Dev Team terminal-report draft or image-generation request.

It is deliberately not described as a hard spend cap. A call that starts below
the threshold can finish above it, and concurrent/in-flight turns can overshoot.
Provider billing can drift from the local pricing table; unknown or unpriced
models can record `$0`; and some tool, retry or continuation accounting can be
incomplete. Embedding calls are outside this guardrail, including repository
embeddings started through the protected operator-only `/internal/ingest-repos`
endpoint. Configure provider-side billing alerts/quotas separately.

Successful image generation records zero tokens plus the fixed
`AI_TEAM_IMAGE_ESTIMATED_COST_USD` estimate and explicit estimate metadata.

Never commit real secrets. Use `.env` locally and a secret manager in
production.
