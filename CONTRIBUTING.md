# Contributing

Thanks for helping improve AI Team Framework.

Initial public release - no prior commit history: the private history predates the identity and privacy purge, so the public repository is published as a single-commit snapshot.

## Development

1. Fork the repository.
2. Create a branch for your change.
3. Install dev dependencies:

   ```bash
   python -m venv .venv
   . .venv/bin/activate
   python -m pip install pip==26.1.2
   python -m pip install --require-hashes -r requirements-dev.lock
   python -m pip install --no-deps --no-build-isolation -e .
   ```

4. Copy the default config if your change needs a local team setup:

   ```bash
   cp -R config/default config/local
   CONFIG_PATH=config/local uvicorn ai_team.main:app --reload
   ```

5. Keep framework code domain-agnostic. Put product-specific prompts, aliases,
   terminology and operating rules in a config directory.

## Verification

Run before opening a PR:

```bash
python -m pytest -q
python -m ruff check .
python3 scripts/precommit_scan.py --all
python -m pip_audit -r requirements.lock
python -m pip_audit -r requirements-dev.lock
python -m pip_audit -r requirements-browser.lock
```

The default container installs the hashed `requirements.lock`; contributors and
CI use the hashed `requirements-dev.lock`, and the opt-in browser target adds
`requirements-browser.lock`. After intentionally changing dependencies,
regenerate the affected locks with:

```bash
uv pip compile --universal --python-version 3.12 --generate-hashes requirements.txt -o requirements.lock
uv pip compile --universal --python-version 3.12 --generate-hashes requirements-dev.txt -o requirements-dev.lock
uv pip compile --universal --python-version 3.12 --generate-hashes requirements-browser.txt -o requirements-browser.lock
```

## Pull Requests

Submit a PR with:

- a short description of the problem and solution
- any config changes needed to use the feature
- test results
- notes about migration, secrets, Slack scopes or GitHub App permissions if
  relevant

Do not include API keys, Slack tokens, private keys, database URLs or production
project identifiers.
