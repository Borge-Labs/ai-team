# Architecture

This document is the technical/operator view of AI Team. The product-facing
overview lives in [README.md](../README.md).

## Runtime Flow

![Runtime and trust-boundary diagram](architecture.svg)

AI Team runs as a web service connected to Slack:

1. Slack sends events and interactions to FastAPI.
2. The orchestrator validates channel scope, budget state and message context.
3. Context is assembled from the current thread, recent channel history, live
   team docs, durable memories, repository chunks and optional live reads.
4. The AI team lead decides whether to answer directly, delegate to specialists,
   request a coordinated answer, use tools or stay quiet.
5. Selected teammates call their configured model provider.
6. Replies are converted to Slack-safe formatting and posted back to the thread
   with teammate-specific display names and icons.

The same framework can run many different teams because identity, prompts,
models, channels and repository scopes come from `CONFIG_PATH`.

## Main Components

- `ai_team.main`: FastAPI entrypoint, Slack endpoints and internal maintenance
  endpoints.
- `ai_team.orchestrator`: Slack event handling, routing, tool selection,
  response generation, memory curation, daily kickoff and Markdown updates.
- `ai_team.context`: context assembly for memories, docs, thread history and repo
  chunks.
- `ai_team.personas`: config loading for roster, models, aliases, tool hints and
  live document keys.
- `ai_team.github_context`: GitHub App integration, repo indexing, live file
  reads and guarded Markdown commits.
- `ai_team.browser_capture`: optional Playwright-based public URL screenshot
  capture; the normal runtime image does not install Playwright or Chromium.
- `ai_team.vertex`: model/provider adapter layer for OpenAI-compatible,
  Anthropic, Gemini/Vertex and direct providers.
- `ai_team.db`: Postgres persistence for Slack history, memories, team docs, repo
  chunks, artifacts, usage and ingestion state.

## HTTP Endpoints

- `GET /healthz`: health check.
- `POST /slack/events`: Slack Events API.
- `POST /slack/interactions`: Slack interactive components.
- `POST /internal/daily-kickoff`: run a daily kickoff in the configured primary
  channel.
- `POST /internal/bootstrap-context`: manually seed or refresh bootstrap docs.
- `POST /internal/ingest-repos`: ingest configured GitHub repositories.
- `POST /internal/run-automations`: run due confirmed Slack automations and
  watchers.
- `POST /internal/sync-slack-channels`: dry-run or apply configured public
  channel names, topics and purposes.

Internal endpoints should be protected with `AI_TEAM_INTERNAL_TOKEN`.

AI Dev Team approval interactions use compact, versioned JSON button values.
Approve/deny values contain an exact job and approval UUID plus the intended
action; abort values contain only the job UUID. The interaction parser rejects
legacy raw IDs, malformed or oversized values, extra fields, and cross-action
replay before dispatch. Create/promote responses supply `approval.id`; status
reloads supply `pendingApproval.id` only for a non-action job approval. Direct
job-ID text commands do one reload and one exact decision request, with no
automatic retry after a stale 409.

## Storage

Postgres stores:

- Slack messages and generated replies.
- Durable memories.
- Live team docs seeded from `context-pack.md`.
- Repo chunks and ingestion run metadata.
- Visual artifacts and uploaded/generated media metadata.
- Confirmed scheduled automations and automation run history.
- Model usage and estimated cost.

Numbered schema changes are in [`migrations/`](../migrations/). The container
entrypoint applies them under a Postgres advisory lock before the HTTP service
starts and records their checksums in `ai_team_schema_migrations`.

## Context Sources

The orchestrator can give teammates:

- the current Slack message and full thread context
- recent channel history
- channel-scoped memory
- live team docs
- indexed GitHub repo chunks
- live GitHub reads for configured repositories
- direct public URL reads
- browser screenshots of public pages
- uploaded images or generated image artifacts

Channel-specific repository scopes can be configured so one product/workstream
does not automatically pull unrelated repo context from another.

## Tools And Guardrails

Current tool paths include:

- Web/search and direct public URL reading.
- Browser screenshot capture for public URLs.
- Image analysis for Slack uploads and screenshots.
- Confirmed image generation.
- GitHub live reads and repo refresh.
- Guarded Markdown updates through a GitHub App.
- Opt-in automatic memory curation from ordinary Slack messages; explicit human memory updates remain separate.
- Confirmed scheduled checks and public-URL watchers.
- Daily kickoff routing.

Guardrails include:

- Slack channel allow-lists.
- Best-effort preflight checks against timezone-local estimated runtime-model usage; provider quotas remain separate.
- A 1 MiB streaming response cap for direct public-URL reads and automation watchers, with every redirect target revalidated.
- Fail-closed empty repository scopes and a separate exact per-channel AI Dev Team repository action allowlist.
- Unsafe URL blocking for localhost, private networks and metadata hosts.
- Exact, admin-only GitHub Markdown write targets; repository scopes grant reads only.
- Slack deletion handling for source messages and derived memory/artifacts.
- Slack deletion cancellation for pending/active automations created from the
  deleted source message.
- Slack formatting cleanup to avoid leaking internal citation syntax.

## Model Providers

Personas choose models through config. The framework supports multiple provider
families so teams can mix quality, speed, cost and model diversity per role.

Provider credentials come from environment variables or secret managers, never
from config files.

## Deployment

The default Compose path explicitly builds the Chromium-free Alpine `runtime`
target and starts a bundled Postgres+pgvector service. The opt-in `browser`
target remains on pinned Debian/Trixie for Playwright's glibc-based Chromium.
Research releases publish only the runtime target under a versioned tag such as:

```text
ghcr.io/borge-labs/ai-team:0.1.0-research
```

Only the resolved OCI digest is immutable; a registry tag is a versioned
pointer. Pin the digest for a reproducible deployment. Browser capture requires
an explicit `browser` target build plus `AI_TEAM_WEB_CAPTURE_ENABLED=true`; the
setting defaults false and removes the persona tool from model-facing runtime
declarations as well as blocking execution.

For operator-managed Postgres+pgvector, combine the default Compose file with
`docker-compose.external-db.yml`. That override removes the bundled database
from the app dependency graph. Set `AI_TEAM_RUN_MIGRATIONS=false` only when the
complete schema is applied externally; it suppresses both startup migrations
and runtime compatibility DDL.

The config directory is mounted read-only at `/app/config`. Repository and GHCR
package visibility are separate release controls; neither is changed by Compose.

Deployment is operator-owned: run the local or published image with Docker
Compose (or any container platform) next to Postgres+pgvector you manage.

## Configuration Boundary

Framework code should not know the domain. A deployment should be able to swap:

- config directory
- Slack workspace/channels
- model providers
- GitHub repositories
- team docs and memory scope
- deployment target

without changing source code.

## Possible Research Directions

Future maintainers or forks could explore:

- richer admin/control-plane UX for teammates, channels, tools, budgets and
  memory
- memory inspection, editing, forgetting and export
- stronger source citation UX for repo/docs/web answers
- use-case presets for founder teams, product teams, agencies, research teams
  and public-affairs teams
