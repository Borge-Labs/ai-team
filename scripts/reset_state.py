#!/usr/bin/env python3
"""Reset AI Team runtime state for a clean slate, with scopes that protect
durable knowledge by default.

Dry-run by default: prints the row counts it WOULD delete and exits. Pass --yes
to actually truncate. Reads DATABASE_URL from the environment.

Scopes
------
conversational (default, recommended)
    Clears chat history, usage logs, screenshots, pending doc proposals, and the
    new open-loops / casting-signal tables. KEEPS team_docs (company direction),
    agent_memories (curated decisions), the repo RAG index, and automations.
    Use this after a behavior change: the team starts fresh but does not forget
    what your company is or how it works.

memory
    conversational + agent_memories + team_docs. Forces the team's durable docs to
    re-seed from your config/context-pack.md on next boot. Use this if your
    team_identity doc still describes the old roster and you'd rather re-seed than
    let the memory curator evolve it. KEEPS the repo index and automations.

full
    Everything above + repo_chunks, repo_ingestion_runs, automations and
    automation_runs. A complete wipe (schema stays). Repo context will re-index on
    next ingestion; scheduled watchers are removed.

Examples
--------
    DATABASE_URL=postgres://... python scripts/reset_state.py            # dry run
    DATABASE_URL=postgres://... python scripts/reset_state.py --yes
    DATABASE_URL=postgres://... python scripts/reset_state.py --scope full --yes
"""

from __future__ import annotations

import argparse
import os
import sys

import psycopg

SCOPES: dict[str, list[str]] = {
    "conversational": [
        "slack_messages",
        "slack_events",
        "slack_interactions",
        "usage_events",
        "visual_artifacts",
        "proposed_doc_updates",
        "open_loops",
        "persona_signals",
    ],
}
SCOPES["memory"] = [*SCOPES["conversational"], "agent_memories", "team_docs"]
SCOPES["full"] = [
    *SCOPES["memory"],
    "repo_chunks",
    "repo_ingestion_runs",
    "automation_runs",
    "automations",
]

KEPT_NOTE = {
    "conversational": "Keeping: team_docs, agent_memories, repo_chunks, automations.",
    "memory": "Keeping: repo_chunks (RAG index), automations.",
    "full": "Keeping: nothing but the schema.",
}


def _row_count(conn: psycopg.Connection, table: str) -> int:
    try:
        row = conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()  # noqa: S608 (fixed allowlist)
        return int(row[0]) if row else 0
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return -1


def main() -> int:
    parser = argparse.ArgumentParser(description="Reset AI Team runtime state.")
    parser.add_argument("--scope", choices=sorted(SCOPES), default="conversational")
    parser.add_argument("--yes", action="store_true", help="Actually truncate (otherwise dry-run).")
    args = parser.parse_args()

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        print("DATABASE_URL is not set.", file=sys.stderr)
        return 2

    tables = SCOPES[args.scope]
    with psycopg.connect(database_url) as conn:
        present = [(table, _row_count(conn, table)) for table in tables]
        existing = [(table, count) for table, count in present if count >= 0]
        missing = [table for table, count in present if count < 0]

        print(f"Scope: {args.scope}")
        print(KEPT_NOTE[args.scope])
        print("Rows that would be deleted:")
        for table, count in existing:
            print(f"  {table:24} {count}")
        if missing:
            print(f"  (not present, skipped: {', '.join(missing)})")

        if not args.yes:
            print("\nDry run. Re-run with --yes to apply.")
            return 0

        target = [table for table, _ in existing]
        if target:
            conn.execute(f"TRUNCATE {', '.join(target)} RESTART IDENTITY CASCADE")
            conn.commit()
        print(f"\nDone. Truncated {len(target)} table(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
