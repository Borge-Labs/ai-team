"""Text-egress guard for checksum-valid Norwegian personal identifiers.

ai-team forwards working context (Slack threads, repo snippets, web captures) to
several configurable model providers. This module is applied to supported text
model-dispatch paths so checksum-valid fødselsnummer/D-nummer candidates are
redacted (or the call blocked) for provider routes classified as external. It
does not establish provider geography, contractual residency or legal basis.

Detection: an 11-digit value with valid mod-11 control digits *and* a real
calendar date. Skatteetaten synthetic test
numbers (month field + 80) are deliberately left untouched, so test fixtures and
example data flow through unchanged.

Configured via ``AI_TEAM_PERSONAL_DATA_EGRESS`` (``redact`` default | ``block`` |
``off``). This is a text-payload guard: it cannot inspect identifiers rendered
inside image bytes, and it does not cover custom embedding or web-gateway calls.
Vertex and ``local/`` models do not pass through this guard; operators must still
choose and verify the actual provider region and endpoint.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any

FNR_REPLACEMENT = "[fødselsnummer fjernet]"

_FNR_CANDIDATE_RE = re.compile(r"(?<![\d.\-])\d[\d .\-]{9,13}\d(?![\d.\-])")
_FNR_W1 = (3, 7, 6, 1, 8, 9, 4, 5, 2)
_FNR_W2 = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)


class PersonalDataEgressError(RuntimeError):
    """Raised when real personal data is bound for an external provider in block mode."""


def _control_digit(digits: tuple[int, ...], weights: tuple[int, ...]) -> int | None:
    remainder = sum(d * w for d, w in zip(digits, weights)) % 11
    control = 0 if remainder == 0 else 11 - remainder
    return None if control == 10 else control


def looks_like_real_fnr(value: str) -> bool:
    """True for a value shaped like a real Norwegian fnr/D-nummer (not a synthetic vector)."""
    if not value.isdigit() or len(value) != 11:
        return False
    d = [int(c) for c in value]
    k1 = _control_digit(tuple(d[:9]), _FNR_W1)
    if k1 is None or k1 != d[9]:
        return False
    k2 = _control_digit(tuple(d[:10]), _FNR_W2)
    if k2 is None or k2 != d[10]:
        return False
    day = d[0] * 10 + d[1]
    month = d[2] * 10 + d[3]
    if 81 <= month <= 92:        # Skatteetaten synthetic test range
        return False
    if 41 <= day <= 71:          # D-nummer
        day -= 40
    if not (1 <= day <= 31 and 1 <= month <= 12):
        return False
    year = d[4] * 10 + d[5]
    for century in (1800, 1900, 2000):
        try:
            date(century + year, month, day)
        except ValueError:
            continue
        return True
    return False


def redact_text(text: str) -> tuple[str, int]:
    """Return (redacted_text, count) with real fnr/D-nummer replaced."""
    count = 0

    def _sub(match: re.Match[str]) -> str:
        nonlocal count
        raw = match.group(0)
        if looks_like_real_fnr(re.sub(r"\D", "", raw)):
            count += 1
            return FNR_REPLACEMENT
        return raw

    return _FNR_CANDIDATE_RE.sub(_sub, text), count


def _redact_content(content: Any) -> tuple[Any, int]:
    if isinstance(content, str):
        return redact_text(content)
    if isinstance(content, list):
        total = 0
        parts: list[Any] = []
        for part in content:
            if isinstance(part, str):
                new, n = redact_text(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                new_text, n = redact_text(part["text"])
                new = {**part, "text": new_text}
            else:
                new, n = part, 0
            total += n
            parts.append(new)
        return parts, total
    return content, 0


def redact_payload(
    system: str, messages: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]], int]:
    """Redact system prompt + message contents; return (system, messages, total_count)."""
    new_system, count = redact_text(system or "")
    new_messages: list[dict[str, Any]] = []
    for message in messages:
        new_content, n = _redact_content(message.get("content"))
        count += n
        new_messages.append({**message, "content": new_content})
    return new_system, new_messages, count


def guard_chat_payload(
    *,
    system: str,
    messages: list[dict[str, Any]],
    model: str,
    mode: str,
    logger: logging.Logger,
) -> tuple[str, list[dict[str, Any]]]:
    """Enforce the egress policy for one chat() call bound for an external provider.

    ``off`` passes through untouched. ``block`` raises if real personal data is
    present. ``redact`` (default) strips it and logs a warning. The number of
    findings is logged but the values never are.
    """
    normalized = (mode or "redact").strip().lower()
    if normalized == "off":
        return system, messages

    new_system, new_messages, count = redact_payload(system, messages)
    if not count:
        return system, messages

    if normalized == "block":
        raise PersonalDataEgressError(
            f"Blocked {count} real Norwegian identifier(s) from egress to external model '{model}'. "
            "Set AI_TEAM_PERSONAL_DATA_EGRESS=redact to scrub-and-continue instead."
        )

    logger.warning(
        "personal-data egress guard: redacted %d real identifier(s) before sending to external model %s",
        count,
        model,
    )
    return new_system, new_messages
