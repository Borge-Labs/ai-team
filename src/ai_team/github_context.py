from __future__ import annotations

import asyncio
import base64
import io
import json
import mimetypes
import tarfile
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import httpx
import jwt

from .db import Database
from .settings import get_settings
from .vertex import VertexClient


TEXT_EXTENSIONS = {
    ".astro",
    ".css",
    ".dockerfile",
    ".env.example",
    ".html",
    ".js",
    ".json",
    ".jsx",
    ".md",
    ".mjs",
    ".py",
    ".sql",
    ".tf",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".yaml",
    ".yml",
}

EXCLUDED_PARTS = {
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".terraform",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
}

EXCLUDED_SUFFIXES = {
    ".DS_Store",
    ".lock",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".gz",
    ".tgz",
    ".pyc",
    ".sqlite",
}

SECRET_NAME_MARKERS = {
    ".env",
    "credentials",
    "private-key",
    "secret",
    "service-account",
}


@dataclass(frozen=True)
class RepoFile:
    path: str
    content: str


@dataclass(frozen=True)
class GitHubFileContent:
    path: str
    content: str
    sha: str
    branch: str


@dataclass(frozen=True)
class GitHubCommitResult:
    repo: str
    path: str
    branch: str
    commit_sha: str
    html_url: str


@dataclass(frozen=True)
class GitHubInstallation:
    installation_id: str
    account_login: str


@dataclass(frozen=True)
class ResolvedRepoSpec:
    repo: str
    token: str
    client: GitHubAppClient


@dataclass(frozen=True)
class GitHubAppRuntime:
    owner_hint: str
    client: GitHubAppClient
    token: str


class GitHubAppClient:
    def __init__(self, *, app_id: str, private_key_pem: str, installation_id: str):
        self.app_id = app_id
        self.private_key_pem = private_key_pem.replace("\\n", "\n")
        self.installation_id = installation_id

    def app_jwt(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": self.app_id},
            self.private_key_pem,
            algorithm="RS256",
        )

    async def installation_token(self, installation_id: str | None = None) -> str:
        installation_id = installation_id or self.installation_id
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"https://api.github.com/app/installations/{installation_id}/access_tokens",
                headers=self._headers(self.app_jwt()),
            )
            response.raise_for_status()
            payload = response.json()
        return str(payload["token"])

    async def app_installations(self) -> list[GitHubInstallation]:
        installations: list[GitHubInstallation] = []
        page = 1
        headers = self._headers(self.app_jwt())
        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                response = await client.get(
                    "https://api.github.com/app/installations",
                    headers=headers,
                    params={"per_page": 100, "page": page},
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, list):
                    break
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    account = item.get("account") if isinstance(item.get("account"), dict) else {}
                    installation_id = str(item.get("id") or "").strip()
                    account_login = str((account or {}).get("login") or "").strip()
                    if installation_id and account_login:
                        installations.append(
                            GitHubInstallation(
                                installation_id=installation_id,
                                account_login=account_login,
                            )
                        )
                if len(payload) < 100:
                    break
                page += 1
        return installations

    async def installation_repositories(self, token: str) -> list[str]:
        repos: list[str] = []
        page = 1
        headers = self._headers(token)
        async with httpx.AsyncClient(timeout=30.0) as client:
            while True:
                response = await client.get(
                    "https://api.github.com/installation/repositories",
                    headers=headers,
                    params={"per_page": 100, "page": page},
                )
                response.raise_for_status()
                payload = response.json()
                items = payload.get("repositories") if isinstance(payload, dict) else []
                if not isinstance(items, list):
                    break
                for item in items:
                    if isinstance(item, dict):
                        full_name = str(item.get("full_name") or "").strip()
                        if full_name:
                            repos.append(full_name)
                if len(items) < 100:
                    break
                page += 1
        return repos

    async def installation_token_for_repo(self, repo: str) -> str:
        if not _is_exact_repo_spec(repo):
            return await self.installation_token()
        owner = repo.split("/", 1)[0]
        token = await self.installation_token()
        if _repos_for_owner(await self.installation_repositories(token), owner):
            return token
        installations = {
            installation.account_login.lower(): installation
            for installation in await self.app_installations()
        }
        installation = installations.get(owner.lower())
        if installation is None:
            return token
        return await self.installation_token(installation_id=installation.installation_id)

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def repo_head(self, repo: str, token: str) -> tuple[str, str]:
        headers = self._headers(token)
        async with httpx.AsyncClient(timeout=30.0) as client:
            repo_response = await client.get(f"https://api.github.com/repos/{repo}", headers=headers)
            repo_response.raise_for_status()
            repo_payload = repo_response.json()
            branch = str(repo_payload.get("default_branch") or "main")
            ref_response = await client.get(f"https://api.github.com/repos/{repo}/git/ref/heads/{branch}", headers=headers)
            ref_response.raise_for_status()
            ref_payload = ref_response.json()
            commit_sha = str((ref_payload.get("object") or {}).get("sha") or "")
        return branch, commit_sha

    async def repo_archive(
        self,
        repo: str,
        token: str,
        *,
        branch: str | None = None,
        commit_sha: str | None = None,
    ) -> tuple[str, bytes]:
        if branch is None or commit_sha is None:
            branch, commit_sha = await self.repo_head(repo, token)
        headers = self._headers(token)
        archive_ref = commit_sha or branch
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            archive_response = await client.get(f"https://api.github.com/repos/{repo}/tarball/{archive_ref}", headers=headers)
            archive_response.raise_for_status()
        return commit_sha, archive_response.content

    async def repo_default_branch(self, repo: str, token: str) -> str:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(f"https://api.github.com/repos/{repo}", headers=self._headers(token))
            response.raise_for_status()
            payload = response.json()
        return str(payload.get("default_branch") or "main")

    async def markdown_file(self, repo: str, path: str, token: str, branch: str | None = None) -> GitHubFileContent:
        clean_path = _clean_markdown_path(path)
        return await self.text_file(repo=repo, path=clean_path, token=token, branch=branch)

    async def text_file(self, repo: str, path: str, token: str, branch: str | None = None) -> GitHubFileContent:
        clean_path = _clean_text_path(path)
        branch = branch or await self.repo_default_branch(repo, token)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"https://api.github.com/repos/{repo}/contents/{clean_path}",
                headers=self._headers(token),
                params={"ref": branch},
            )
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict) or payload.get("type") != "file":
            raise ValueError(f"{repo}:{clean_path} is not a file")
        encoded = str(payload.get("content") or "")
        content = base64.b64decode(encoded.replace("\n", "")).decode("utf-8")
        sha = str(payload.get("sha") or "")
        if not sha:
            raise ValueError(f"{repo}:{clean_path} did not include a GitHub blob sha")
        return GitHubFileContent(path=clean_path, content=content, sha=sha, branch=branch)

    async def readme_file(self, repo: str, token: str, branch: str | None = None) -> GitHubFileContent:
        branch = branch or await self.repo_default_branch(repo, token)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"https://api.github.com/repos/{repo}/readme",
                headers=self._headers(token),
                params={"ref": branch},
            )
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict) or payload.get("type") != "file":
            raise ValueError(f"{repo} README is not a file")
        encoded = str(payload.get("content") or "")
        content = base64.b64decode(encoded.replace("\n", "")).decode("utf-8")
        sha = str(payload.get("sha") or "")
        path = str(payload.get("path") or "README.md")
        if not sha:
            raise ValueError(f"{repo}:{path} did not include a GitHub blob sha")
        return GitHubFileContent(path=path, content=content, sha=sha, branch=branch)

    async def update_markdown_file(
        self,
        repo: str,
        path: str,
        content: str,
        token: str,
        message: str,
        branch: str | None = None,
        *,
        expected_sha: str,
    ) -> GitHubCommitResult:
        clean_path = _clean_markdown_path(path)
        clean_sha = expected_sha.strip()
        if not clean_sha:
            raise ValueError("An expected Markdown blob sha is required for a safe update")
        branch = branch or await self.repo_default_branch(repo, token)
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        body = {
            "message": message,
            "content": encoded,
            # Use the sha read before the model drafted its change. GitHub then
            # rejects an intervening edit instead of silently overwriting it.
            "sha": clean_sha,
            "branch": branch,
        }
        async with httpx.AsyncClient(timeout=45.0) as client:
            response = await client.put(
                f"https://api.github.com/repos/{repo}/contents/{clean_path}",
                headers=self._headers(token),
                json=body,
            )
            response.raise_for_status()
            payload = response.json()
        commit = payload.get("commit") if isinstance(payload, dict) else {}
        commit_sha = str((commit or {}).get("sha") or "")
        html_url = str((commit or {}).get("html_url") or "")
        if not commit_sha:
            raise ValueError(f"GitHub did not return a commit sha for {repo}:{clean_path}")
        return GitHubCommitResult(
            repo=repo,
            path=clean_path,
            branch=branch,
            commit_sha=commit_sha,
            html_url=html_url,
        )


def _clean_markdown_path(path: str) -> str:
    clean = path.strip().lstrip("/")
    if not clean.lower().endswith(".md"):
        raise ValueError(f"Only Markdown files can be updated, got {path!r}")
    return _clean_text_path(clean)


def _clean_text_path(path: str) -> str:
    clean = path.strip().lstrip("/")
    if PurePosixPath(clean).is_absolute() or ".." in PurePosixPath(clean).parts:
        raise ValueError(f"Unsafe repository path {path!r}")
    if not should_index_path(clean):
        raise ValueError(f"Repository path is not an indexable text file: {path!r}")
    return clean


def should_index_path(path: str) -> bool:
    clean = path.strip("/")
    if not clean:
        return False
    p = PurePosixPath(clean)
    parts = set(p.parts)
    if parts.intersection(EXCLUDED_PARTS):
        return False
    name = p.name.lower()
    if name in {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "poetry.lock"}:
        return False
    if name == ".env.example":
        return True
    if any(marker in name for marker in SECRET_NAME_MARKERS) and not name.endswith(".example"):
        return False
    if any(name.endswith(suffix) for suffix in EXCLUDED_SUFFIXES):
        return False
    return p.suffix.lower() in TEXT_EXTENSIONS or name in {"dockerfile", "makefile", "agents.md"}


def extract_files_from_tarball(content: bytes) -> list[RepoFile]:
    files: list[RepoFile] = []
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            path_parts = PurePosixPath(member.name).parts
            if len(path_parts) < 2:
                continue
            relative_path = str(PurePosixPath(*path_parts[1:]))
            if not should_index_path(relative_path):
                continue
            if member.size > 250_000:
                continue
            fh = archive.extractfile(member)
            if fh is None:
                continue
            raw = fh.read()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if _looks_like_secret(text):
                continue
            files.append(RepoFile(path=relative_path, content=text))
    return files


def chunk_file(file: RepoFile, *, max_chars: int = 5000, overlap: int = 400) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    text = file.content.strip()
    if not text:
        return chunks
    start = 0
    index = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        chunk_text = text[start:end].strip()
        if chunk_text:
            chunks.append(
                {
                    "path": file.path,
                    "chunk_index": index,
                    "content": chunk_text,
                    "metadata": {
                        "mime_type": mimetypes.guess_type(file.path)[0] or "text/plain",
                        "start_char": start,
                        "end_char": end,
                    },
                }
            )
            index += 1
        if end >= len(text):
            break
        start = max(0, end - overlap)
    return chunks


async def ingest_repos() -> dict[str, Any]:
    settings = get_settings()
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is not configured")
    if not (settings.github_app_id and settings.github_app_private_key_pem and settings.github_app_installation_id):
        raise RuntimeError("GitHub App credentials are not configured")
    db = Database(settings.database_url)
    vertex = VertexClient(
        project_id=settings.project_id,
        location=settings.vertex_location,
        embedding_base_url=settings.ai_team_embedding_base_url,
        embedding_api_key=settings.ai_team_embedding_api_key,
    )
    with db.repo_ingestion_lock() as locked:
        if not locked:
            return {"status": "busy", "reason": "repo ingestion is already running"}
        runtimes = await github_app_runtimes_from_settings(settings)
        repo_list, results = await expand_repo_specs_for_runtimes(runtimes, settings.repo_list)
        for resolved in repo_list:
            repo = resolved.repo
            try:
                results[repo] = await refresh_repo_context(
                    repo=repo,
                    token=resolved.token,
                    client=resolved.client,
                    settings=settings,
                    db=db,
                    vertex=vertex,
                )
            except Exception as exc:
                db.record_ingestion_run(
                    repo=repo,
                    commit_sha="",
                    status="error",
                    files_seen=0,
                    chunks_written=0,
                    error=str(exc),
                )
                results[repo] = {"status": "error", "error": str(exc)}
        return results


async def refresh_repo_context(
    *,
    repo: str,
    settings: Any,
    db: Database,
    vertex: VertexClient,
    token: str | None = None,
    client: GitHubAppClient | None = None,
) -> dict[str, Any]:
    if token is None or client is None:
        runtime = await github_runtime_for_repo(settings, repo)
        token = runtime.token
        client = runtime.client
    branch, commit_sha = await client.repo_head(repo, token)
    if db.latest_successful_repo_commit(repo) == commit_sha:
        db.record_ingestion_run(
            repo=repo,
            commit_sha=commit_sha,
            status="skipped",
            files_seen=0,
            chunks_written=0,
            error="unchanged",
        )
        return {"status": "skipped", "commit_sha": commit_sha, "branch": branch, "reason": "unchanged"}
    commit_sha, archive = await client.repo_archive(
        repo,
        token,
        branch=branch,
        commit_sha=commit_sha,
    )
    files = extract_files_from_tarball(archive)
    chunks = [chunk for file in files for chunk in chunk_file(file)]
    embedding_model = settings.ai_team_embedding_model.strip()
    await _attach_embeddings(
        vertex,
        embedding_model,
        chunks,
        dimensions=settings.ai_team_embedding_vector_dimensions,
    )
    written = db.upsert_repo_chunks(repo, commit_sha, chunks, replace_repo=True)
    db.record_ingestion_run(
        repo=repo,
        commit_sha=commit_sha,
        status="ok",
        files_seen=len(files),
        chunks_written=written,
    )
    return {"status": "ok", "commit_sha": commit_sha, "branch": branch, "files_seen": len(files), "chunks": written}


async def github_app_runtimes_from_settings(settings: Any) -> list[GitHubAppRuntime]:
    primary_client = GitHubAppClient(
        app_id=settings.github_app_id,
        private_key_pem=settings.github_app_private_key_pem,
        installation_id=settings.github_app_installation_id,
    )
    runtimes = [
        GitHubAppRuntime(
            owner_hint="",
            client=primary_client,
            token=await primary_client.installation_token(),
        )
    ]
    for config in settings.additional_github_app_configs:
        client = GitHubAppClient(
            app_id=config["app_id"],
            private_key_pem=config["private_key_pem"],
            installation_id=config["installation_id"],
        )
        runtimes.append(
            GitHubAppRuntime(
                owner_hint=config["owner"],
                client=client,
                token=await client.installation_token(),
            )
        )
    return runtimes


async def github_runtime_for_repo(settings: Any, repo: str) -> GitHubAppRuntime:
    runtimes = await github_app_runtimes_from_settings(settings)
    owner = repo.split("/", 1)[0].lower() if _is_exact_repo_spec(repo) else ""
    for runtime in runtimes:
        if runtime.owner_hint.lower() == owner:
            return runtime
    if len(runtimes) == 1:
        return GitHubAppRuntime(
            owner_hint=runtimes[0].owner_hint,
            client=runtimes[0].client,
            token=await runtimes[0].client.installation_token_for_repo(repo),
        )
    return runtimes[0]


async def expand_repo_specs_for_runtimes(
    runtimes: list[GitHubAppRuntime],
    specs: list[str],
) -> tuple[list[ResolvedRepoSpec], dict[str, Any]]:
    if not runtimes:
        return [], {}
    if len(runtimes) == 1:
        runtime = runtimes[0]
        return await expand_repo_specs(runtime.client, runtime.token, specs)

    repos: list[ResolvedRepoSpec] = []
    seen: set[str] = set()
    results: dict[str, Any] = {}
    repository_cache: dict[int, list[str]] = {}

    async def installed_repositories(runtime: GitHubAppRuntime) -> list[str]:
        key = id(runtime)
        if key not in repository_cache:
            repository_cache[key] = await runtime.client.installation_repositories(runtime.token)
        return repository_cache[key]

    for raw_spec in specs:
        spec = raw_spec.strip()
        if not spec:
            continue
        if _is_repo_wildcard_spec(spec):
            owner = spec[:-2]
            preferred = [runtime for runtime in runtimes if runtime.owner_hint.lower() == owner.lower()]
            candidates = preferred or runtimes
            added: list[str] = []
            for runtime in candidates:
                matched = _repos_for_owner(await installed_repositories(runtime), owner)
                added.extend(_append_unique_repos(repos, seen, matched, runtime.token, runtime.client))
            results[spec] = {
                "status": "expanded",
                "repos": added,
                "count": len(added),
            }
            if not added:
                results[spec]["reason"] = "no installed repositories matched owner"
            continue
        if "*" in spec or not _is_exact_repo_spec(spec):
            results[spec] = {
                "status": "error",
                "error": "repo specs must be owner/repo or owner/*",
            }
            continue
        owner = spec.split("/", 1)[0].lower()
        runtime = next((item for item in runtimes if item.owner_hint.lower() == owner), runtimes[0])
        _append_unique_repos(repos, seen, [spec], runtime.token, runtime.client)

    return repos, results


async def expand_repo_specs(
    github: GitHubAppClient,
    token: str,
    specs: list[str],
) -> tuple[list[ResolvedRepoSpec], dict[str, Any]]:
    repos: list[ResolvedRepoSpec] = []
    seen: set[str] = set()
    results: dict[str, Any] = {}
    default_installed_repositories: list[str] | None = None
    installations_by_owner: dict[str, GitHubInstallation] | None = None
    owner_tokens: dict[str, str] = {}
    owner_repositories: dict[str, list[str]] = {}

    async def repositories_for_owner(owner: str) -> tuple[str, list[str]]:
        nonlocal default_installed_repositories
        owner_key = owner.lower()
        if owner_key in owner_repositories:
            return owner_tokens[owner_key], owner_repositories[owner_key]

        if default_installed_repositories is None:
            default_installed_repositories = await github.installation_repositories(token)
        default_matches = _repos_for_owner(default_installed_repositories, owner)
        if default_matches:
            owner_tokens[owner_key] = token
            owner_repositories[owner_key] = default_installed_repositories
            return token, default_installed_repositories

        nonlocal installations_by_owner
        if installations_by_owner is None:
            installations_by_owner = {
                installation.account_login.lower(): installation
                for installation in await github.app_installations()
            }
        installation = installations_by_owner.get(owner_key)
        if installation is not None and installation.installation_id != github.installation_id:
            owner_token = await github.installation_token(installation_id=installation.installation_id)
            installed_repositories = await github.installation_repositories(owner_token)
            owner_tokens[owner_key] = owner_token
            owner_repositories[owner_key] = installed_repositories
            return owner_token, installed_repositories

        owner_tokens[owner_key] = token
        owner_repositories[owner_key] = default_installed_repositories
        return token, default_installed_repositories

    for raw_spec in specs:
        spec = raw_spec.strip()
        if not spec:
            continue
        if _is_repo_wildcard_spec(spec):
            owner = spec[:-2]
            owner_token, installed_repositories = await repositories_for_owner(owner)
            added = _append_unique_repos(repos, seen, _repos_for_owner(installed_repositories, owner), owner_token, github)
            results[spec] = {
                "status": "expanded",
                "repos": added,
                "count": len(added),
            }
            if not added:
                results[spec]["reason"] = "no installed repositories matched owner"
            continue
        if "*" in spec or not _is_exact_repo_spec(spec):
            results[spec] = {
                "status": "error",
                "error": "repo specs must be owner/repo or owner/*",
            }
            continue
        _append_unique_repos(repos, seen, [spec], await github.installation_token_for_repo(spec), github)

    return repos, results


def _append_unique_repos(
    repos: list[ResolvedRepoSpec],
    seen: set[str],
    candidates: list[str],
    token: str,
    client: GitHubAppClient,
) -> list[str]:
    added: list[str] = []
    for repo in candidates:
        key = repo.lower()
        if key in seen:
            continue
        seen.add(key)
        repos.append(ResolvedRepoSpec(repo=repo, token=token, client=client))
        added.append(repo)
    return added


def _repos_for_owner(repos: list[str], owner: str) -> list[str]:
    owner_key = owner.lower()
    return [repo for repo in repos if repo.split("/", 1)[0].lower() == owner_key and _is_exact_repo_spec(repo)]


def _is_repo_wildcard_spec(spec: str) -> bool:
    return spec.endswith("/*") and _valid_repo_part(spec[:-2])


def _is_exact_repo_spec(spec: str) -> bool:
    if spec.count("/") != 1:
        return False
    owner, name = spec.split("/", 1)
    return _valid_repo_part(owner) and _valid_repo_part(name)


def _valid_repo_part(value: str) -> bool:
    if not value or value in {".", ".."}:
        return False
    return all(char.isalnum() or char in {"-", "_", "."} for char in value)


async def _attach_embeddings(vertex: VertexClient, model: str, chunks: list[dict[str, Any]], *, dimensions: int = 0) -> None:
    if not model:
        return
    batch_size = 8
    for start in range(0, len(chunks), batch_size):
        batch = chunks[start : start + batch_size]
        try:
            vectors = await vertex.embed_texts([item["content"][:8000] for item in batch], model=model)
        except Exception:
            return
        for chunk, vector in zip(batch, vectors, strict=False):
            chunk["embedding"] = _embedding_literal(vector, dimensions=dimensions)


def _embedding_literal(vector: list[float], *, dimensions: int = 0) -> str:
    if dimensions > 0:
        vector = vector[:dimensions]
    return "[" + ",".join(str(float(item)) for item in vector) + "]"


def _looks_like_secret(text: str) -> bool:
    markers = [
        "-----BEGIN PRIVATE KEY-----",
        "xoxb-",
        "sk-",
        "ghp_",
        "BEGIN OPENSSH PRIVATE KEY",
    ]
    if any(marker in text for marker in markers):
        return True
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    if isinstance(payload, dict) and {"type", "private_key", "client_email"}.issubset(payload):
        return True
    return False


def main() -> None:
    print(json.dumps(asyncio.run(ingest_repos()), indent=2, ensure_ascii=False))
