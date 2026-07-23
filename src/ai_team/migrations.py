from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


logger = logging.getLogger(__name__)

MIGRATION_LOCK_ID = 8715143000


def resolve_migrations_path(configured_path: str | os.PathLike[str] | None = None) -> Path:
    """Resolve migrations in both the container image and an editable checkout."""
    if configured_path:
        return Path(configured_path).expanduser().resolve()

    env_path = os.environ.get("MIGRATIONS_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()

    checkout_path = Path(__file__).resolve().parents[2] / "migrations"
    if checkout_path.is_dir():
        return checkout_path
    return Path.cwd() / "migrations"


def apply_migrations(database_url: str, migrations_path: str | os.PathLike[str] | None = None) -> list[str]:
    """Apply each numbered SQL migration exactly once and verify its checksum.

    The transaction-scoped advisory lock serializes concurrent app replicas. A
    changed migration that has already run is rejected instead of silently
    drifting the database away from the checked-in schema.
    """
    if not database_url.strip():
        return []

    root = resolve_migrations_path(migrations_path)
    files = sorted(root.glob("[0-9][0-9][0-9]_*.sql"))
    if not root.is_dir() or not files:
        raise RuntimeError(f"No numbered SQL migrations found in {root}")

    applied_now: list[str] = []
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_team_schema_migrations (
                filename text PRIMARY KEY,
                checksum_sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        rows = conn.execute(
            "SELECT filename, checksum_sha256 FROM ai_team_schema_migrations ORDER BY filename"
        ).fetchall()
        applied = {str(row["filename"]): str(row["checksum_sha256"]) for row in rows}

        for path in files:
            sql = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            previous_checksum = applied.get(path.name)
            if previous_checksum:
                if previous_checksum != checksum:
                    raise RuntimeError(
                        f"Applied migration {path.name} has changed "
                        f"({previous_checksum[:12]} != {checksum[:12]})"
                    )
                continue

            logger.info("Applying database migration %s", path.name)
            conn.execute(sql)
            conn.execute(
                "INSERT INTO ai_team_schema_migrations (filename, checksum_sha256) VALUES (%s, %s)",
                (path.name, checksum),
            )
            applied_now.append(path.name)

        conn.commit()
    return applied_now
