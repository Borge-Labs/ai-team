# Starter Config

This is the documented starter: three teammates, one Slack channel and one model
provider (OpenAI). It is an onboarding example, not a separately supported
product or promise of support. Copy it to `my-config/`, replace the company
context, and set your channel ID in `.env`.

The accompanying `.env.example` pins routing and utility model calls to OpenAI,
leaves the explicit fallback-model list empty, and disables web search, browser capture,
automations, expert consultation and automatic memory curation. Optional
capabilities are also off in the framework defaults; the explicit entries make
the starter's provider and egress boundary reviewable in one place.

The richer [example config](../example-config/) demonstrates workstream profiles,
additional roles and optional tools after the basic Slack path is working.
