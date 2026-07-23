from __future__ import annotations

import mimetypes
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from google.cloud import storage

from .db import Database


@dataclass(frozen=True)
class StoredArtifact:
    id: str
    gcs_uri: str
    filename: str
    mime_type: str


class ArtifactStore:
    def __init__(self, *, bucket_name: str, db: Database, artifact_dir: str = "", artifact_base_url: str = ""):
        self.bucket_name = bucket_name
        self.db = db
        self.artifact_dir = artifact_dir
        self.artifact_base_url = artifact_base_url.rstrip("/")
        self._client: storage.Client | None = None

    @property
    def client(self) -> storage.Client:
        if self._client is None:
            self._client = storage.Client()
        return self._client

    def store(
        self,
        *,
        content: bytes,
        filename: str,
        mime_type: str,
        channel_id: str,
        thread_ts: str | None,
        source: str,
        prompt: str | None = None,
        model: str | None = None,
        slack_file_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> StoredArtifact:
        artifact_id = str(uuid.uuid4())
        extension = mimetypes.guess_extension(mime_type or "") or ""
        safe_name = filename.replace("/", "_") or f"artifact{extension}"
        artifact_uri = self._write_artifact(
            artifact_id=artifact_id,
            safe_name=safe_name,
            content=content,
            mime_type=mime_type,
        )
        self._record_metadata(
            artifact_id=artifact_id,
            slack_file_id=slack_file_id,
            channel_id=channel_id,
            thread_ts=thread_ts,
            gcs_uri=artifact_uri,
            mime_type=mime_type or "application/octet-stream",
            source=source,
            prompt=prompt,
            model=model,
            metadata=metadata or {},
        )
        return StoredArtifact(id=artifact_id, gcs_uri=artifact_uri, filename=safe_name, mime_type=mime_type)

    def _write_artifact(self, *, artifact_id: str, safe_name: str, content: bytes, mime_type: str) -> str:
        blob_name = f"artifacts/{artifact_id}/{safe_name}"
        if self.bucket_name:
            bucket = self.client.bucket(self.bucket_name)
            blob = bucket.blob(blob_name)
            blob.upload_from_string(content, content_type=mime_type or "application/octet-stream")
            return f"gs://{self.bucket_name}/{blob_name}"
        if self.artifact_dir:
            path = Path(self.artifact_dir) / blob_name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            if self.artifact_base_url:
                return f"{self.artifact_base_url}/{blob_name}"
            return f"file://{path}"
        raise RuntimeError("Configure AI_TEAM_GCS_BUCKET or AI_TEAM_ARTIFACT_DIR for artifact storage")

    def read_bytes(self, uri: str, *, max_bytes: int | None = None) -> bytes | None:
        if not uri:
            return None
        parsed = urlparse(uri)
        if parsed.scheme == "file":
            return _read_limited_file(Path(parsed.path), max_bytes=max_bytes)
        if parsed.scheme == "gs" and self.bucket_name and parsed.netloc == self.bucket_name:
            blob_name = parsed.path.lstrip("/")
            if not blob_name:
                return None
            blob = self.client.bucket(parsed.netloc).blob(blob_name)
            data = blob.download_as_bytes()
            return data[:max_bytes] if max_bytes and len(data) > max_bytes else data
        if self.artifact_dir and self.artifact_base_url and uri.startswith(f"{self.artifact_base_url}/"):
            relative = uri.removeprefix(f"{self.artifact_base_url}/")
            return _read_limited_file(Path(self.artifact_dir) / relative, max_bytes=max_bytes)
        return None

    def _record_metadata(
        self,
        *,
        artifact_id: str,
        slack_file_id: str | None,
        channel_id: str,
        thread_ts: str | None,
        gcs_uri: str,
        mime_type: str,
        source: str,
        prompt: str | None,
        model: str | None,
        metadata: dict[str, Any],
    ) -> None:
        import json

        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO visual_artifacts (
                    id, slack_file_id, slack_channel_id, slack_thread_ts, gcs_uri,
                    mime_type, source, prompt, model, metadata
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    artifact_id,
                    slack_file_id,
                    channel_id,
                    thread_ts,
                    gcs_uri,
                    mime_type,
                    source,
                    prompt,
                    model,
                    json.dumps(metadata),
                ),
            )
            conn.commit()


def _read_limited_file(path: Path, *, max_bytes: int | None = None) -> bytes | None:
    try:
        if max_bytes is not None and max_bytes > 0 and path.stat().st_size > max_bytes:
            return None
        return path.read_bytes()
    except OSError:
        return None
