from unittest.mock import AsyncMock

from ai_team.orchestrator import (
    SlackMessageEvent,
    TeamOrchestrator,
    _github_live_refs_from_texts,
    _has_affirmative_repo_markdown_update_intent,
    _markdown_target_for_text,
)
from ai_team.settings import Settings


def test_github_live_refs_respect_channel_allowed_specs():
    text = "Can you check https://github.com/example/private-repo and example/public-repo?"

    refs = _github_live_refs_from_texts([text], ["example/public-repo"])

    assert [ref.repo for ref in refs] == ["example/public-repo"]


def test_profile_without_github_connector_does_not_inherit_global_repo_scope():
    settings = Settings(
        DATABASE_URL="",
        CONFIG_PATH="config/default",
        GITHUB_REPOS="private-org/*",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=private-org/private-repo:README.md",
    )
    allowed_specs = settings.repo_specs_for_channel("C0987654321")

    assert allowed_specs == []
    assert _github_live_refs_from_texts(["read private-org/private-repo"], allowed_specs) == []
    assert _markdown_target_for_text(
        "Update private-org/private-repo:README.md.\nCONFIRM GITHUB WRITE",
        settings,
        allowed_specs=allowed_specs,
    ) is None


def test_explicit_environment_channel_scope_overrides_a_profile_without_github_connector():
    settings = Settings(
        DATABASE_URL="",
        CONFIG_PATH="config/default",
        GITHUB_REPOS="private-org/*",
        GITHUB_REPO_CHANNEL_SCOPES="C0987654321=scoped-org/*",
    )

    assert settings.repo_specs_for_channel("C0987654321") == ["scoped-org/*"]


def test_markdown_update_targets_respect_channel_allowed_specs():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/private-repo,example/public-repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS=(
            "private=example/private-repo:README.md,"
            "public=example/public-repo:README.md"
        ),
    )

    assert _markdown_target_for_text(
        "update private\nCONFIRM GITHUB WRITE",
        settings,
        allowed_specs=["example/public-repo"],
    ) is None
    target = _markdown_target_for_text(
        "update public\nCONFIRM GITHUB WRITE",
        settings,
        allowed_specs=["example/public-repo"],
    )

    assert target is not None
    assert target.repo == "example/public-repo"
    assert target.path == "README.md"


def test_empty_markdown_target_allowlist_disables_writes_without_affecting_reads():
    settings = Settings(DATABASE_URL="", GITHUB_REPOS="example/repo", GITHUB_MARKDOWN_UPDATE_TARGETS="")

    assert _markdown_target_for_text("update example/repo:README.md\nCONFIRM GITHUB WRITE", settings) is None
    assert [ref.repo for ref in _github_live_refs_from_texts(["read example/repo"], settings.repo_list)] == [
        "example/repo"
    ]


def test_ai_dev_team_action_scope_is_exact_channel_specific_and_separate_from_read_scope():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="read-org/*",
        GITHUB_REPO_CHANNEL_SCOPES="C1=read-org/*",
        AI_DEV_TEAM_REPO_CHANNEL_SCOPES="C1=action-org/repo|action-org/*;C2=other/repo",
    )

    assert settings.ai_dev_team_repo_specs_for_channel("C1") == ["action-org/repo"]
    assert settings.is_ai_dev_team_repo_allowed("C1", "ACTION-ORG/REPO")
    assert not settings.is_ai_dev_team_repo_allowed("C1", "read-org/repo")
    assert not settings.is_ai_dev_team_repo_allowed("C1", "action-org/another")
    assert not settings.is_ai_dev_team_repo_allowed("C2", "action-org/repo")
    assert not settings.is_ai_dev_team_repo_allowed("C3", "action-org/repo")


def test_ai_dev_team_action_scope_rejects_non_github_repository_syntax():
    settings = Settings(
        DATABASE_URL="",
        AI_DEV_TEAM_REPO_CHANNEL_SCOPES=(
            r"C1=valid-org/valid.repo|owner/repo:branch|owner\repo|owner/repo@revision|../repo"
        ),
    )

    assert settings.ai_dev_team_repo_specs_for_channel("C1") == ["valid-org/valid.repo"]
    assert not settings.is_ai_dev_team_repo_allowed("C1", "owner/repo:branch")
    assert not settings.is_ai_dev_team_repo_allowed("C1", r"owner\repo")


def test_markdown_allowlist_rejects_other_paths_in_allowed_repository():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="roadmap=example/repo:docs/roadmap.md",
    )

    assert _markdown_target_for_text("update example/repo:SECURITY.md\nCONFIRM GITHUB WRITE", settings) is None
    target = _markdown_target_for_text("update example/repo:docs/roadmap.md\nCONFIRM GITHUB WRITE", settings)
    assert target is not None
    assert (target.repo, target.path) == ("example/repo", "docs/roadmap.md")


def test_negated_markdown_update_is_not_write_intent_or_a_resolvable_target():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )

    for instruction in (
        "Do not update the GitHub README.md; just explain it.",
        "Never commit README.md to example/repo.",
        "Please don't edit readme.",
        "Ikke update example/repo:README.md.",
    ):
        text = f"{instruction}\nCONFIRM GITHUB WRITE"
        assert not _has_affirmative_repo_markdown_update_intent(text)
        assert _markdown_target_for_text(text, settings) is None


def test_later_unambiguous_affirmative_clause_can_request_markdown_update():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )
    text = "Do not merely explain the change. Instead, update example/repo:README.md.\nCONFIRM GITHUB WRITE"

    assert _has_affirmative_repo_markdown_update_intent(text)
    assert _markdown_target_for_text(text, settings) is not None


def test_explicit_markdown_path_wins_over_a_conflicting_alias_mention():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS=(
            "roadmap=example/repo:docs/roadmap.md,readme=example/repo:README.md"
        ),
    )

    target = _markdown_target_for_text(
        "Update example/repo:README.md to link to the roadmap.\nCONFIRM GITHUB WRITE",
        settings,
    )

    assert target is not None
    assert (target.repo, target.path) == ("example/repo", "README.md")


def test_ambiguous_natural_alias_mentions_fail_closed():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS=(
            "roadmap=example/repo:docs/roadmap.md,readme=example/repo:README.md"
        ),
    )

    assert _markdown_target_for_text(
        "Update the readme to link to the roadmap.\nCONFIRM GITHUB WRITE",
        settings,
    ) is None


def test_multiple_explicit_markdown_paths_fail_closed():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )

    assert _markdown_target_for_text(
        "Update example/repo:README.md and SECURITY.md.\nCONFIRM GITHUB WRITE",
        settings,
    ) is None


def test_multiple_explicit_repository_targets_fail_closed_even_with_the_same_filename():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )

    assert _markdown_target_for_text(
        "Update example/repo:README.md and other/repo:README.md.\nCONFIRM GITHUB WRITE",
        settings,
    ) is None


def test_action_words_inside_markdown_paths_are_not_write_intent():
    for verb in ("update", "edit", "commit", "write", "save", "sync"):
        settings = Settings(
            DATABASE_URL="",
            GITHUB_REPOS="example/repo",
            GITHUB_MARKDOWN_UPDATE_TARGETS=f"target=example/repo:docs/{verb}.md",
        )
        text = f"Please explain example/repo:docs/{verb}.md without changing it.\nCONFIRM GITHUB WRITE"

        assert not _has_affirmative_repo_markdown_update_intent(text)
        assert _markdown_target_for_text(text, settings) is None


def test_noun_use_of_update_is_not_an_affirmative_write_instruction():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )
    text = "Can you explain the update to the GitHub README.md?\nCONFIRM GITHUB WRITE"

    assert not _has_affirmative_repo_markdown_update_intent(text)
    assert _markdown_target_for_text(text, settings) is None


def test_later_cancellation_blocks_markdown_write_intent():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )
    for instruction in (
        "Update README.md? No, just explain it.",
        "Please update README.md—actually don't; explain it instead.",
        "I was going to update README.md, but do not do that.",
        "Update example/repo:README.md and don't do it.",
        "Update example/repo:README.md, actually don't do that.",
        "Update example/repo:README.md then cancel that.",
        "Update example/repo:README.md — wait, no.",
        "Update README.md, don't.",
        "Update README.md — don't.",
        "Update README.md. Actually, don't.",
        "Update README.md, no.",
        "Update README.md, but don't.",
        "Update README.md; do not proceed.",
        "Update README.md then stop.",
        "Update README.md, forget that.",
    ):
        text = f"{instruction}\nCONFIRM GITHUB WRITE"
        assert not _has_affirmative_repo_markdown_update_intent(text)
        assert _markdown_target_for_text(text, settings) is None


def test_unrelated_prior_negation_does_not_cancel_later_affirmative_instruction():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )
    text = "I do not want a summary. Update example/repo:README.md.\nCONFIRM GITHUB WRITE"

    assert _has_affirmative_repo_markdown_update_intent(text)
    assert _markdown_target_for_text(text, settings) is not None


def test_explanatory_newlines_and_code_examples_are_not_write_instructions():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )
    for instruction in (
        "Can you explain how to\nupdate example/repo:README.md?",
        "Here is an example:\nupdate example/repo:README.md",
        "```text\nupdate example/repo:README.md\n```",
        "We should discuss whether to\nupdate example/repo:README.md.",
    ):
        text = f"{instruction}\nCONFIRM GITHUB WRITE"
        assert not _has_affirmative_repo_markdown_update_intent(text)
        assert _markdown_target_for_text(text, settings) is None


def test_natural_multi_repository_target_is_ambiguous_and_fails_closed():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo,other/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS=(
            "example-readme=example/repo:README.md,other-readme=other/repo:README.md"
        ),
    )

    assert _markdown_target_for_text(
        "Update README.md in example/repo and other/repo.\nCONFIRM GITHUB WRITE",
        settings,
    ) is None


def test_missing_literal_confirmation_disables_github_write():
    settings = Settings(
        DATABASE_URL="",
        GITHUB_REPOS="example/repo",
        GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
    )

    assert not _has_affirmative_repo_markdown_update_intent("Update example/repo:README.md.")
    assert _markdown_target_for_text("Update example/repo:README.md.", settings) is None


async def test_repo_markdown_update_requires_configured_slack_admin(monkeypatch):
    team = TeamOrchestrator(
        settings=Settings(
            DATABASE_URL="",
            CONFIG_PATH="starter-config",
            SLACK_BOARDROOM_CHANNEL_ID="C1",
            GITHUB_REPOS="example/repo",
            GITHUB_MARKDOWN_UPDATE_TARGETS="readme=example/repo:README.md",
            AI_TEAM_ADMIN_SLACK_USER_IDS="U_ADMIN",
        ),
        db=object(),  # type: ignore[arg-type]
        slack=object(),  # type: ignore[arg-type]
        vertex=object(),  # type: ignore[arg-type]
        artifacts=object(),  # type: ignore[arg-type]
    )
    denied = AsyncMock()
    monkeypatch.setattr(team, "_post_repo_markdown_failure", denied)
    event = SlackMessageEvent(
        channel_id="C1",
        message_ts="1.0",
        thread_ts=None,
        text="update example/repo:README.md\nCONFIRM GITHUB WRITE",
        user_id="U_MEMBER",
        bot_id=None,
        files=[],
        raw_event={},
    )

    await team.apply_repo_markdown_update(event=event, thread_ts="1.0")

    denied.assert_awaited_once()
    assert "Slack admin" in denied.await_args.kwargs["text"]
