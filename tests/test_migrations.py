from __future__ import annotations

import hashlib

import pytest

from ai_team.migrations import MIGRATION_LOCK_ID, apply_migrations


class RecordingResult:
    def __init__(self, rows=None):
        self.rows = rows or []

    def fetchall(self):
        return self.rows


class RecordingConnection:
    def __init__(self, applied=None):
        self.applied = applied or []
        self.calls = []
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        self.calls.append((query, params))
        if "SELECT filename, checksum_sha256" in query:
            return RecordingResult(self.applied)
        return RecordingResult()

    def commit(self):
        self.committed = True


def test_apply_migrations_runs_numbered_files_in_order(monkeypatch, tmp_path):
    (tmp_path / "002_second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "001_first.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "README.md").write_text("ignored", encoding="utf-8")
    conn = RecordingConnection()
    monkeypatch.setattr("ai_team.migrations.psycopg.connect", lambda *args, **kwargs: conn)

    applied = apply_migrations("postgresql://example", tmp_path)

    assert applied == ["001_first.sql", "002_second.sql"]
    assert conn.calls[0][1] == (MIGRATION_LOCK_ID,)
    assert [params[0] for query, params in conn.calls if query.startswith("INSERT INTO ai_team_schema_migrations")] == [
        "001_first.sql",
        "002_second.sql",
    ]
    assert conn.committed


def test_apply_migrations_rejects_changed_applied_file(monkeypatch, tmp_path):
    path = tmp_path / "001_first.sql"
    path.write_text("SELECT 1;", encoding="utf-8")
    stale_checksum = hashlib.sha256(b"SELECT old;").hexdigest()
    conn = RecordingConnection(applied=[{"filename": path.name, "checksum_sha256": stale_checksum}])
    monkeypatch.setattr("ai_team.migrations.psycopg.connect", lambda *args, **kwargs: conn)

    with pytest.raises(RuntimeError, match="has changed"):
        apply_migrations("postgresql://example", tmp_path)
