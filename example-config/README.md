# Example Config

This directory demonstrates the fuller team, workstream and connector contract.
For a first deployment, use [`starter-config/`](../starter-config/) instead: it
uses three teammates and one model provider.

To create a local config:

```bash
cp -R example-config my-config
```

Then edit:

- `team.yaml` for team name, language, channels, connectors, artifact types,
  roster, aliases, models and routing rules.
- `context-pack.md` for the durable seed context your team should know on day one.
- `personas/*.md` for each teammate's role and behavior.

Run a local image with:

```bash
cp .env.example .env
docker compose up --build
```

The compose file mounts `./my-config` into the container as `/app/config`.
