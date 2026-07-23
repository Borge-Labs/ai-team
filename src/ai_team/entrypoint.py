from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import psycopg

from .migrations import apply_migrations


def main() -> None:
    config_path = os.environ.get("CONFIG_PATH", "").strip()
    if not config_path:
        _exit_config_error("CONFIG_PATH is not set. Mount your team config and set CONFIG_PATH=/app/config.")

    config_dir = Path(config_path)
    if not config_dir.exists():
        _exit_config_error(f"CONFIG_PATH points to missing directory: {config_dir}")
    if not config_dir.is_dir():
        _exit_config_error(f"CONFIG_PATH must point to a directory, got: {config_dir}")
    if not (config_dir / "team.yaml").exists():
        _exit_config_error(f"CONFIG_PATH must contain team.yaml, but none was found in: {config_dir}")

    personas_dir = config_dir / "personas"
    if not personas_dir.is_dir() or not any(personas_dir.glob("*.md")):
        _exit_config_error(f"CONFIG_PATH must contain personas/*.md files, but none were found in: {personas_dir}")

    database_url = os.environ.get("DATABASE_URL", "").strip()
    run_migrations = os.environ.get("AI_TEAM_RUN_MIGRATIONS", "true").strip().lower() in {"1", "true", "yes", "on"}
    if database_url and run_migrations:
        _migrate_with_retry(database_url)

    host = os.environ.get("HOST", "0.0.0.0")
    port = os.environ.get("PORT", "8080")
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "ai_team.main:app",
            "--host",
            host,
            "--port",
            port,
        ],
    )


def _exit_config_error(message: str) -> None:
    print(f"AI Team configuration error: {message}", file=sys.stderr)
    print("Tip: copy starter-config/ to my-config/ and mount it at /app/config.", file=sys.stderr)
    raise SystemExit(2)


def _migrate_with_retry(database_url: str) -> None:
    try:
        max_attempts = max(1, int(os.environ.get("AI_TEAM_MIGRATION_MAX_ATTEMPTS", "30")))
    except ValueError:
        _exit_config_error("AI_TEAM_MIGRATION_MAX_ATTEMPTS must be an integer.")

    for attempt in range(1, max_attempts + 1):
        try:
            applied = apply_migrations(database_url)
            if applied:
                print(f"Applied database migrations: {', '.join(applied)}")
            return
        except psycopg.OperationalError as exc:
            if attempt == max_attempts:
                print(f"AI Team database was unavailable after {max_attempts} attempts: {exc}", file=sys.stderr)
                raise SystemExit(2) from exc
            time.sleep(1)
        except Exception as exc:
            print(f"AI Team database migration failed: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
