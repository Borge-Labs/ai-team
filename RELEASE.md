# Research Release Checklist

This checklist is deliberately manual. Do not make the repository or GHCR
package public until the release owner reviews every item.

## Verify the candidate

- Confirm the candidate contains no private deployment config, workspace IDs,
  credentials, transcripts, customer data or internal Git history.
- Run `python -m pytest -q` and `python -m ruff check .`.
- Run `python3 scripts/precommit_scan.py --all` and an independent secret scan.
- Run `python -m pip_audit -r requirements.lock` and
  `python -m pip_audit -r requirements-dev.lock` and audit the opt-in
  `requirements-browser.lock`; fix advisories or record a bounded, explicit
  acceptance in the release notes.
- Run `AI_TEAM_ENV_FILE=.env.example docker compose --env-file .env.example config`.
- Render `docker-compose.external-db.yml` with a synthetic external URL; confirm
  the app has no bundled-Postgres dependency and `config --services` omits it.
- Build the explicit Alpine Docker `runtime` target from a clean checkout;
  verify its C CRC32C implementation and confirm it contains neither the
  Playwright Python package nor Chromium. Smoke-test a fresh bundled database,
  migrations, `/healthz`, restart, and retained migration history on that
  target.
- Separately build the opt-in `browser` target, verify a synthetic browser smoke,
  and scan its enlarged Debian/Chromium dependency surface. Do not publish it
  under the normal runtime tag or accept its findings implicitly.
- Start with a fresh `artifact-data` volume; confirm `artifact-init` exits 0 and
  the UID/GID 10001 app can persist a real `ArtifactStore` object and metadata.
- Test Slack URL verification and one synthetic message/deletion flow in a
  non-production workspace.
- Review [privacy and threat model](docs/privacy-threat-model.md),
  [support posture](SUPPORT.md), and [release notes](docs/research-release.md).

## Prepare the release candidate (requires release-owner approval)

1. Record the tested commit SHA.
2. Create and push signed/annotated source tag `v0.1.0-research`.
3. Build and push the Chromium-free Alpine `runtime` target under the versioned tag
   `ghcr.io/borge-labs/ai-team:0.1.0-research` from that source tag. Confirm the
   workflow rejects lightweight, malformed and non-main tags.
4. Record the immutable image digest in the private release record. Do not
   create a public GitHub release at this stage.

## Public launch (separate visibility approval required)

5. Make the fresh source repository public only after rechecking its one-root
   history, tag, README links, license and organization profile. Immediately
   enable private vulnerability reporting, review branch/ruleset settings, and
   verify an anonymous clone plus the complete reachable history.
6. Publish the GitHub source release from `docs/research-release.md`, link the
   case study, and verify the tag and release assets anonymously. Do not promise
   support or a roadmap.
7. Treat GHCR visibility as the final, separately approved launch gate. Recheck
   the image labels, included license, vulnerability scan and recorded digest,
   then make `ghcr.io/borge-labs/ai-team:0.1.0-research` public and verify an
   anonymous pull by digest. Public package visibility is irreversible; do not
   use it as a trial or staging step.

Repository visibility, GHCR package visibility and source/container tags are
separate actions. None are performed by the application or Compose files.
