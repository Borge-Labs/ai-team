# v0.1.0-research source release

These are the release notes for the first public research snapshot. Repository,
package and container visibility remain separate release-owner actions; this
document does not change them.

## Included

- Slack-native routing among configurable named AI teammates
- thread/channel context, durable docs/memory and workstream scopes
- Postgres+pgvector persistence with serialized, checksummed migrations
- a local-build Compose path and a three-person, OpenAI-only starter config
- optional GitHub context/Markdown updates, public-web tools, an opt-in local
  browser/screenshot target, automations, image handling and AI Dev Team handoff
- test suite, security reporting, support posture, privacy/threat model and
  qualitative dogfooding case study

## Known limits

- as-is research software with no SLA or committed roadmap
- no admin UI, automatic retention engine or complete erasure workflow
- application-level channel scoping, not hardened multi-tenant isolation
- provider and Slack behavior can change outside this repository
- the published/default Alpine runtime image omits Chromium; the opt-in Debian
  browser target launches it with `--no-sandbox` and must be isolated
- richer provider/connector combinations require operator-owned setup and review

## Release identity

The intended source tag is `v0.1.0-research`; its container tag is
`0.1.0-research`. Both are versioned pointers; only the resolved OCI digest is
immutable. Record that digest in the private release record. Release notes must
state the exact tested commit, dependency audit result and any accepted
advisories. Avoid a mutable `latest` deployment in documentation and examples.

See [the release checklist](../RELEASE.md) for the manual visibility and package
steps that remain intentionally undone.
