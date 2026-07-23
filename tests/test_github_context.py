from __future__ import annotations

import base64

from ai_team.github_context import (
    GitHubAppClient,
    GitHubInstallation,
    GitHubAppRuntime,
    RepoFile,
    _embedding_literal,
    chunk_file,
    expand_repo_specs,
    expand_repo_specs_for_runtimes,
    should_index_path,
)


class FakeGitHub:
    installation_id = "1"

    def __init__(self, installed_repositories, *, installations=None, installation_tokens=None):
        self.installed_repositories = installed_repositories
        self.installations = installations or []
        self.installation_tokens = installation_tokens or {}
        self.installation_repository_calls = 0

    async def installation_repositories(self, token):
        self.installation_repository_calls += 1
        if isinstance(self.installed_repositories, dict):
            return self.installed_repositories.get(token, [])
        return self.installed_repositories

    async def app_installations(self):
        return self.installations

    async def installation_token(self, installation_id=None):
        if installation_id is None:
            return "installation-token"
        return self.installation_tokens[str(installation_id)]

    async def installation_token_for_repo(self, repo):
        return "installation-token"


def test_should_index_expected_source_files():
    assert should_index_path("src/main.py")
    assert should_index_path("AGENTS.md")
    assert should_index_path("terraform/main.tf")
    assert should_index_path(".env.example")


def test_should_not_index_generated_or_sensitive_files():
    assert not should_index_path("node_modules/pkg/index.js")
    assert not should_index_path(".venv/lib/python.py")
    assert not should_index_path("terraform/.terraform/state")
    assert not should_index_path(".env")
    assert not should_index_path("service-account.json")
    assert not should_index_path("package-lock.json")
    assert not should_index_path("public/mockup.png")


def test_chunk_file_splits_with_metadata():
    content = "a" * 6000
    chunks = chunk_file(RepoFile(path="src/example.py", content=content), max_chars=3000, overlap=100)

    assert len(chunks) == 3
    assert chunks[0]["path"] == "src/example.py"
    assert chunks[0]["chunk_index"] == 0
    assert chunks[0]["metadata"]["start_char"] == 0
    assert chunks[1]["metadata"]["start_char"] == 2900


def test_embedding_literal_can_truncate_to_database_dimensions():
    assert _embedding_literal([1, 2, 3], dimensions=2) == "[1.0,2.0]"
    assert _embedding_literal([1, 2], dimensions=0) == "[1.0,2.0]"


async def test_expand_repo_specs_supports_owner_wildcards_and_dedupes():
    github = FakeGitHub(
        [
            "TransitLabs/open-transit",
            "ExampleOrg/landing",
            "TransitLabs/open-transit-api",
            "Other/repo",
        ]
    )

    repos, results = await expand_repo_specs(
        github,
        "installation-token",
        ["ExampleOrg/*", "TransitLabs/open-transit", "TransitLabs/*"],
    )

    assert [repo.repo for repo in repos] == [
        "ExampleOrg/landing",
        "TransitLabs/open-transit",
        "TransitLabs/open-transit-api",
    ]
    assert results["ExampleOrg/*"] == {
        "status": "expanded",
        "repos": ["ExampleOrg/landing"],
        "count": 1,
    }
    assert results["TransitLabs/*"] == {
        "status": "expanded",
        "repos": ["TransitLabs/open-transit-api"],
        "count": 1,
    }
    assert github.installation_repository_calls == 1


async def test_expand_repo_specs_rejects_unsupported_wildcards():
    github = FakeGitHub(["TransitLabs/open-transit"])

    repos, results = await expand_repo_specs(github, "installation-token", ["TransitLabs/open-*"])

    assert repos == []
    assert results["TransitLabs/open-*"] == {
        "status": "error",
        "error": "repo specs must be owner/repo or owner/*",
    }
    assert github.installation_repository_calls == 0


async def test_expand_repo_specs_finds_matching_app_installation_owner():
    github = FakeGitHub(
        {
            "installation-token": ["TransitLabs/open-transit"],
            "example-token": ["ExampleOrg/landing", "ExampleOrg/ai-team"],
        },
        installations=[GitHubInstallation(installation_id="2", account_login="ExampleOrg")],
        installation_tokens={"2": "example-token"},
    )

    repos, results = await expand_repo_specs(github, "installation-token", ["TransitLabs/*", "ExampleOrg/*"])

    assert [repo.repo for repo in repos] == [
        "TransitLabs/open-transit",
        "ExampleOrg/landing",
        "ExampleOrg/ai-team",
    ]
    assert [repo.token for repo in repos] == ["installation-token", "example-token", "example-token"]
    assert results["ExampleOrg/*"] == {
        "status": "expanded",
        "repos": ["ExampleOrg/landing", "ExampleOrg/ai-team"],
        "count": 2,
    }


async def test_expand_repo_specs_uses_additional_private_app_owner_hint():
    transitlabs = FakeGitHub(["TransitLabs/open-transit"])
    example = FakeGitHub(["ExampleOrg/landing", "ExampleOrg/ai-team"])

    repos, results = await expand_repo_specs_for_runtimes(
        [
            GitHubAppRuntime(owner_hint="", client=transitlabs, token="transit-token"),
            GitHubAppRuntime(owner_hint="ExampleOrg", client=example, token="example-token"),
        ],
        ["TransitLabs/*", "ExampleOrg/*"],
    )

    assert [repo.repo for repo in repos] == [
        "TransitLabs/open-transit",
        "ExampleOrg/landing",
        "ExampleOrg/ai-team",
    ]
    assert [repo.token for repo in repos] == ["transit-token", "example-token", "example-token"]
    assert results["ExampleOrg/*"]["count"] == 2


async def test_repo_archive_fetches_exact_commit_sha(monkeypatch):
    calls = []

    class Response:
        content = b"archive"

        def raise_for_status(self):
            return None

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers=None):
            calls.append(url)
            return Response()

    monkeypatch.setattr("ai_team.github_context.httpx.AsyncClient", Client)
    github = GitHubAppClient(app_id="1", private_key_pem="key", installation_id="2")

    commit_sha, content = await github.repo_archive(
        "TransitLabs/open-transit",
        "token",
        branch="main",
        commit_sha="abc123",
    )

    assert commit_sha == "abc123"
    assert content == b"archive"
    assert calls == ["https://api.github.com/repos/TransitLabs/open-transit/tarball/abc123"]


async def test_text_file_fetches_repository_content_with_branch(monkeypatch):
    encoded = base64.b64encode(b"# Guide\n\nLive content.").decode("ascii")
    calls = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "type": "file",
                "content": encoded,
                "sha": "file-sha",
                "path": "docs/guide.md",
            }

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers=None, params=None):
            calls.append((url, params))
            return Response()

    monkeypatch.setattr("ai_team.github_context.httpx.AsyncClient", Client)
    github = GitHubAppClient(app_id="1", private_key_pem="key", installation_id="2")

    file = await github.text_file("TransitLabs/open-transit", "docs/guide.md", "token", branch="main")

    assert file.path == "docs/guide.md"
    assert file.content == "# Guide\n\nLive content."
    assert file.sha == "file-sha"
    assert file.branch == "main"
    assert calls == [
        (
            "https://api.github.com/repos/TransitLabs/open-transit/contents/docs/guide.md",
            {"ref": "main"},
        )
    ]


async def test_readme_file_fetches_repository_readme(monkeypatch):
    encoded = base64.b64encode(b"# Example Project").decode("ascii")
    calls = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "type": "file",
                "content": encoded,
                "sha": "readme-sha",
                "path": "README.md",
            }

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers=None, params=None):
            calls.append((url, params))
            return Response()

    monkeypatch.setattr("ai_team.github_context.httpx.AsyncClient", Client)
    github = GitHubAppClient(app_id="1", private_key_pem="key", installation_id="2")

    file = await github.readme_file("TransitLabs/open-transit", "token", branch="main")

    assert file.path == "README.md"
    assert file.content == "# Example Project"
    assert file.sha == "readme-sha"
    assert file.branch == "main"
    assert calls == [
        (
            "https://api.github.com/repos/TransitLabs/open-transit/readme",
            {"ref": "main"},
        )
    ]


async def test_markdown_update_uses_original_expected_sha_without_refetch(monkeypatch):
    calls = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"commit": {"sha": "commit-sha", "html_url": "https://github.com/example/repo/commit/commit-sha"}}

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def put(self, url, *, headers, json):
            calls.append((url, json))
            return Response()

        async def get(self, *args, **kwargs):
            raise AssertionError("safe update must not refetch and replace the expected blob sha")

    monkeypatch.setattr("ai_team.github_context.httpx.AsyncClient", Client)
    github = GitHubAppClient(app_id="1", private_key_pem="key", installation_id="2")

    result = await github.update_markdown_file(
        repo="example/repo",
        path="README.md",
        content="# Updated\n",
        token="token",
        message="Update README docs",
        branch="main",
        expected_sha="original-file-sha",
    )

    assert result.commit_sha == "commit-sha"
    assert calls[0][0] == "https://api.github.com/repos/example/repo/contents/README.md"
    assert calls[0][1]["sha"] == "original-file-sha"
    assert calls[0][1]["branch"] == "main"
