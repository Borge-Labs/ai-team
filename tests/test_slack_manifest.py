from pathlib import Path

import yaml


MANIFEST_PATH = Path(__file__).resolve().parents[1] / "slack-app-manifest.yaml"


def test_baseline_slack_manifest_is_https_message_only_and_has_no_file_scopes():
    manifest = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    settings = manifest["settings"]
    subscriptions = settings["event_subscriptions"]
    bot_scopes = set(manifest["oauth_config"]["scopes"]["bot"])

    assert subscriptions["request_url"].startswith("https://")
    assert settings["interactivity"]["request_url"].startswith("https://")
    assert set(subscriptions["bot_events"]) == {"message.channels", "message.groups"}
    assert {"files:read", "files:write"}.isdisjoint(bot_scopes)
    assert not settings["socket_mode_enabled"]
