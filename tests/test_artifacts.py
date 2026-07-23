from __future__ import annotations

from ai_team.artifacts import ArtifactStore


class RecordingDb:
    def __init__(self):
        self.calls = []

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, query, params):
        self.calls.append((query, params))
        return None

    def commit(self):
        return None


def test_artifact_store_can_write_to_local_directory(tmp_path):
    db = RecordingDb()
    store = ArtifactStore(bucket_name="", db=db, artifact_dir=str(tmp_path))

    artifact = store.store(
        content=b"image-bytes",
        filename="screen/shot.png",
        mime_type="image/png",
        channel_id="C1",
        thread_ts="1.0",
        source="browser_screenshot",
    )

    assert artifact.filename == "screen_shot.png"
    assert artifact.gcs_uri.startswith("file://")
    assert (tmp_path / artifact.gcs_uri.removeprefix(f"file://{tmp_path}/")).read_bytes() == b"image-bytes"
    assert db.calls


def test_artifact_store_uses_base_url_for_local_artifacts(tmp_path):
    store = ArtifactStore(
        bucket_name="",
        db=RecordingDb(),
        artifact_dir=str(tmp_path),
        artifact_base_url="https://artifacts.example.test",
    )

    artifact = store.store(
        content=b"data",
        filename="draft.png",
        mime_type="image/png",
        channel_id="C1",
        thread_ts=None,
        source="generated_image",
    )

    assert artifact.gcs_uri.startswith("https://artifacts.example.test/artifacts/")
