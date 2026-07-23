# AI Team Framework Agent Notes

This repo is a generic, open-source multi-agent framework for a
Slack-style AI teammate room. Product/domain behavior belongs in pluggable
configuration under `config/<name>/`, not in application code.

Boundaries:

- Do not route production customer data, paid chat history or private user
  profiles through this service by default.
- GitHub writes are limited to explicitly requested Markdown updates in
  configured repositories. Do not let agents edit code, Terraform, migrations,
  deploy config, billing config or public launch gates.
- Slack agents may discuss, summarize, critique and draft. They must not write
  code, deploy, send outreach, change billing or publish public copy
  automatically.
- Public web search is disabled by default and its callable tool must remain
  hidden unless the operator explicitly enables `AI_TEAM_WEB_SEARCH_ENABLED`.
  When enabled, treat it as public-web research only, not access to private or
  logged-in data.
- Automatic model-based memory curation is disabled by default. Explicit human
  remember/update commands may persist channel memory or project docs; ordinary
  human messages may be evaluated only after the operator enables the curator.
- Generated images and uploaded mockups are internal artifacts unless the user
  explicitly decides otherwise.
- Keep domain-specific rules in config packs or deployment environment
  variables.

Verification:

```bash
python -m pip install pip==26.1.2
python -m pip install --require-hashes -r requirements-dev.lock
python -m pip install --no-deps --no-build-isolation -e .
python -m pytest -q
python -m ruff check .
python3 scripts/precommit_scan.py --all
```
