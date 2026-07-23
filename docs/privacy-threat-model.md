# Privacy, Retention and Threat Model

This document describes the framework's behavior, not a legal conclusion or a
complete deployment security assessment. The operator is the controller of the
Slack workspace and chooses the subprocessors, regions, repositories, storage
and retention policy.

## Data stored by AI Team

When enabled for a channel, Postgres can retain:

- complete Slack event and interaction payloads, message text, thread IDs,
  Slack user/bot IDs, file metadata and generated teammate replies
- curated memories, live team documents, proposed document changes, open loops
  and automation definitions/results
- repository paths and source/document chunks, commit identifiers and optional
  vector embeddings
- model names, token counts, estimated costs and diagnostic metadata
- metadata and URIs for uploaded images, browser screenshots and generated
  artifacts

Image and screenshot bytes are stored separately in the configured GCS bucket
or `AI_TEAM_ARTIFACT_DIR`. With the bundled Compose setup they live in the
`artifact-data` Docker volume. Database backups, object-store versions and log
exports are additional copies outside the deletion paths in this repository.

The framework does not provide a default retention period or background TTL.
Absent an operator policy, records and artifacts remain until explicitly
deleted.

## Model and connector egress

For an ordinary answer, the selected model provider may receive the user's
message plus a bounded selection of the current Slack thread, recent same-channel
messages, team docs, durable memories and repository snippets. Depending on the
enabled tool and request, it may also receive public web content, browser
screenshots, uploaded image bytes, tool results and other teammates' draft
responses. The chair/router receives enough of this context to choose teammates.

The starter pins its teammate, router and utility models to OpenAI and leaves
the explicit fallback list empty. It disables casting feedback, web search, browser capture, automations,
expert consultation and automatic memory curation. A richer config can send the
same turn to several providers; every model in `AI_TEAM_FALLBACK_MODELS` may
receive the same payload after an earlier provider fails. Embeddings are also
disabled until `AI_TEAM_EMBEDDING_MODEL` is explicitly set.
`AI_TEAM_PERSONAL_DATA_EGRESS=redact` only detects and
redacts Norwegian national identity-number patterns in textual chat fields; it
cannot inspect identifiers rendered inside image bytes and does not cover custom
embedding or web-gateway requests. It is not a general PII or secret detector and
does not make arbitrary Slack or repository content safe to send externally.

GitHub ingestion sends repository data to an embedding provider only when an
embedding backend is configured; teammate answers can send retrieved snippets
to their selected chat provider. Public web pages and image inputs can likewise
be sent to the selected chat/vision provider. Review each provider's data-use,
retention, residency and subprocessors before enabling it.

## Principal threats and controls

| Threat | Existing control | Operator responsibility / residual risk |
| --- | --- | --- |
| Forged or replayed Slack callback | HMAC verification with the Slack signing secret and timestamp window | Keep the secret out of images/config; preserve the raw body and signature headers at the proxy; rotate after exposure. |
| Cross-workstream context leakage | Channel allow-list, channel-scoped memory, fail-closed empty repository scopes, and optional repository scopes | Use separate channels/configs for stronger isolation and test scopes with non-sensitive data. Legacy/manual memories without a channel marker are excluded; `slack_channel_id="*"` is the explicit global marker. Application scoping is not a hard multi-tenant security boundary. |
| Prompt injection in Slack, repos or web pages | Human approval gates for supported actions; GitHub writes require an exact target and configured Slack admin | Treat all retrieved text as untrusted. Models can still be manipulated into disclosing supplied context or producing unsafe advice. |
| Cross-channel coding-job access or over-broad persona action | Detailed job origin events are checked before status/list/free-text mutation; create/promote require a separate exact per-channel repository action scope; personas cannot message active jobs | A compromised Slack admin or AI Dev Team service remains inside the trusted boundary. These controls are not strong tenant isolation. |
| Replayed or mismatched coding-job approval | Versioned Slack button values bind the intended action, job UUID and immutable approval UUID; stale/malformed values fail closed | A compromised Slack admin or AI Dev Team service remains inside the trusted boundary. |
| SSRF, malicious web pages or oversized responses | URL scheme/credential checks, DNS/IP blocking for non-public targets, per-hop redirect validation, and a shared 1 MiB streaming body cap for direct reads/watchers | DNS rebinding and browser exploits remain possible. Use egress filtering and a separate disposable browser worker for untrusted URLs. |
| Unexpected model spend | Timezone-local preflights stop selected runtime calls once recorded estimates reach the threshold | This is not a billing cap: unknown prices may record zero, provider prices drift, embeddings are outside it, and in-flight/concurrent calls can overshoot. Configure provider quotas and alerts. |
| Browser compromise | Browser capture defaults off; the published/default Alpine runtime omits Playwright and Chromium; the opt-in Debian browser image runs as a non-root UID | Chromium is launched with `--no-sandbox`; the Chromium sandbox is disabled. Do not treat the app container as isolation for hostile pages. Run the browser target in a dedicated, patched container/VM with no secret or private-network access, or leave it disabled. |
| Compromised model/connector provider | Provider credentials stay in environment/secrets; model fallbacks and embeddings require explicit configuration | Minimize context, use restricted provider projects, set budgets, and assume sent data may be retained under the provider contract. Every fallback model and embedding backend expands this boundary. |
| Over-broad GitHub access | Repository allow-lists and Markdown-only write checks | Install the GitHub App only on required repositories. Use Metadata: read and Contents: read for context-only deployments. Contents: read/write is needed only for configured Markdown updates; GitHub cannot grant write access to Markdown alone, so runtime checks are defense in depth. |
| Internal endpoint abuse | Bearer token check | Use a high-entropy `AI_TEAM_INTERNAL_TOKEN`, private ingress and rate limits. The token alone is not a complete perimeter. |
| Database/object-store exposure | No public database/object port in default Compose | Encrypt backups, restrict network/IAM, patch Postgres, rotate credentials and monitor access. The Compose password is a local-development default and must be changed for shared hosts. |

Compose uses a short-lived root `artifact-init` container to set ownership on
the named artifact volume. It has no network-facing port and exits before the
app starts. The long-running AI Team container remains non-root (UID/GID 10001).

## Slack and GitHub least privilege

The sample Slack manifest requests public/private message history and customized
posting, but no file scopes or standalone file event. Remove `groups:history`
and `message.groups` if private channels are out of scope. Add `files:read` only
for attachment analysis in allowed-channel message events, and `files:write`
only for screenshot/artifact uploads. Do not subscribe to `file_shared`; the
runtime intentionally ignores non-message events. Reinstall after scope changes
and invite the bot only to allowed channels.

For GitHub context-only use, grant Metadata read-only and Contents read-only. If
Markdown update targets are deliberately enabled, grant Contents read/write,
install on selected repositories (never an entire organization by convenience),
keep `GITHUB_MARKDOWN_UPDATE_TARGETS` narrow, and configure the permitted Slack
admins. The runtime cannot compensate for a leaked installation key or token.

## Retention and deletion operations

Choose and document a retention period before production. This repository does
not schedule deletion for you. A workable operator routine is:

1. Back up only what policy requires, with a matching backup-expiry policy.
2. Periodically inspect the dry-run counts:

   ```bash
   docker compose exec ai-team python /app/scripts/reset_state.py --scope conversational
   ```

3. Apply the chosen reset scope after review:

   ```bash
   docker compose exec ai-team python /app/scripts/reset_state.py --scope conversational --yes
   docker compose exec ai-team python /app/scripts/reset_state.py --scope memory --yes
   docker compose exec ai-team python /app/scripts/reset_state.py --scope full --yes
   ```

   `conversational` keeps curated memories, team docs, repo chunks and
   automations. `memory` also deletes memories/docs. `full` clears runtime tables
   but leaves schema and database migration history.

4. Purge artifact bytes separately. The reset script deletes database metadata,
   not files or GCS objects. With disposable local Compose data, stop the stack
   and remove both named volumes:

   ```bash
   docker compose down -v
   ```

   This irreversibly removes the bundled database and local artifact volume. For
   GCS, configure lifecycle rules and delete matching objects/versions with your
   cloud tooling. Expire database/object-store backups separately.

Slack `message_deleted` events remove the matching row from `slack_messages`,
related curated memory/docs and artifact metadata, and cancel automations tied
to that source message. They do not erase artifact bytes, historical raw event
envelopes, provider-side copies, logs or backups. Treat Slack deletion as a
useful signal, not as a complete erasure workflow.

For a subject-access or deletion request, identify all applicable channel/user/
message IDs, remove related records under a reviewed SQL/operator procedure,
purge objects and backups according to policy, and account for every configured
provider. Test the procedure before accepting real personal data.

## Deployment baseline

- Terminate TLS at a maintained proxy/ingress and expose only `/healthz`,
  `/slack/events` and `/slack/interactions` publicly.
- Keep Compose's application port bound to `127.0.0.1`; point the HTTPS
  proxy/tunnel at that loopback listener instead of binding plain HTTP globally.
- Keep Postgres, artifact storage and internal endpoints private.
- Replace the Compose database password and use a secret manager outside local
  development.
- Keep browser and web tools disabled until isolated and explicitly needed. The
  browser feature requires both the opt-in image target and its fail-closed
  setting; do not add Chromium to the normal runtime image.
- Pin the application image by immutable digest and patch the base image and,
  when separately enabled, Chromium/browser dependencies.
- Log operational metadata sparingly; do not log full prompts, callbacks,
  credentials or model responses at the proxy.
- Exercise restore, retention and deletion procedures with synthetic data.
