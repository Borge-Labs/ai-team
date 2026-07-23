from __future__ import annotations

from ai_team.orchestrator import _github_live_refs_from_texts


def test_github_live_refs_parse_configured_repo_url():
    refs = _github_live_refs_from_texts(
        ["Please check https://github.com/Borge-Labs/ai-team"],
        ["Borge-Labs/*"],
    )

    assert len(refs) == 1
    assert refs[0].repo == "Borge-Labs/ai-team"
    assert refs[0].path is None
    assert refs[0].url == "https://github.com/Borge-Labs/ai-team"


def test_github_live_refs_parse_blob_file_url():
    refs = _github_live_refs_from_texts(
        ["Read https://github.com/Borge-Labs/ai-team/blob/main/README.md"],
        ["Borge-Labs/*"],
    )

    assert len(refs) == 1
    assert refs[0].repo == "Borge-Labs/ai-team"
    assert refs[0].branch == "main"
    assert refs[0].path == "README.md"


def test_github_live_refs_use_thread_context_for_short_followups():
    refs = _github_live_refs_from_texts(
        [
            "sjekk igjen?",
            "Kan dere se over https://github.com/Borge-Labs/landing?",
        ],
        ["Borge-Labs/*"],
    )

    assert len(refs) == 1
    assert refs[0].repo == "Borge-Labs/landing"


def test_github_live_refs_ignore_unconfigured_repositories():
    refs = _github_live_refs_from_texts(
        ["Please check https://github.com/OtherOrg/private-repo"],
        ["Borge-Labs/*"],
    )

    assert refs == []
