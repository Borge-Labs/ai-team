from __future__ import annotations

import hashlib
import hmac

from ai_team.slack_security import verify_slack_signature


def test_verify_slack_signature_accepts_valid_signature(monkeypatch):
    monkeypatch.setattr("ai_team.slack_security.time.time", lambda: 1_700_000_000)
    secret = "secret"
    timestamp = "1700000000"
    body = b'{"type":"event_callback"}'
    digest = hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()

    assert verify_slack_signature(
        signing_secret=secret,
        timestamp=timestamp,
        body=body,
        signature=f"v0={digest}",
    )


def test_verify_slack_signature_rejects_stale_timestamp(monkeypatch):
    monkeypatch.setattr("ai_team.slack_security.time.time", lambda: 1_700_001_000)

    assert not verify_slack_signature(
        signing_secret="secret",
        timestamp="1700000000",
        body=b"{}",
        signature="v0=bad",
    )

