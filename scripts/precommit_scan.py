#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date
from dataclasses import dataclass
from pathlib import Path


SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".terraform",
    ".venv",
    "__pycache__",
    "build",
    "dist",
}

BENIGN_IDENTIFIER_RULES = {
    "DATABASE_URL",
    "POSTGRES",
    "GCP",
}

PLACEHOLDER_ALLOWLIST = {
    ("README.md", "PRIVATE_KEY_PLACEHOLDER"),
    ("scripts/precommit_scan.py", "PRIVATE_KEY_PLACEHOLDER"),
    ("src/ai_team/github_context.py", "PRIVATE_KEY_PLACEHOLDER"),
}


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern[str]


RULES = [
    Rule("POSTGRES", re.compile(r"\bPOSTGRES\b")),
    Rule("DATABASE_URL", re.compile(r"\bDATABASE_URL\b")),
    Rule("GCP", re.compile(r"\bGCP\b")),
    Rule(
        "PRIVATE_KEY_PLACEHOLDER",
        re.compile(r"-----BEGIN (?:(?:RSA|EC|DSA|OPENSSH) )?PRIVATE KEY-----"),
    ),
    Rule("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    Rule("OPENAI_STYLE_KEY", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    Rule("ANTHROPIC_KEY", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b")),
    Rule("GITHUB_TOKEN", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
]

NORWEGIAN_PERSON_ID_CANDIDATE_RE = re.compile(r"(?<![\d.\-])\d[\d .\-]{9,13}\d(?![\d.\-])")
FNR_W1 = (3, 7, 6, 1, 8, 9, 4, 5, 2)
FNR_W2 = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)


@dataclass(frozen=True)
class Finding:
    path: str
    line_number: int
    rule: str
    line: str
    allowed: bool
    reason: str


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan staged files for internal strings and credential-looking values.")
    parser.add_argument("--all", action="store_true", help="Scan the worktree instead of only staged files.")
    args = parser.parse_args()

    paths = worktree_paths() if args.all else staged_paths()
    findings: list[Finding] = []
    for path in paths:
        text = read_worktree_file(path) if args.all else read_staged_file(path)
        if text is None:
            continue
        findings.extend(scan_file(path, text))

    blocking = [finding for finding in findings if not finding.allowed]
    allowed = [finding for finding in findings if finding.allowed]
    if allowed:
        print(f"Allowed findings: {len(allowed)}")
        for finding in allowed[:80]:
            print(f"ALLOW {finding.path}:{finding.line_number} {finding.rule} ({finding.reason})")
        if len(allowed) > 80:
            print(f"... {len(allowed) - 80} more allowed findings omitted")
    if blocking:
        print(f"Blocking findings: {len(blocking)}", file=sys.stderr)
        for finding in blocking:
            print(
                f"BLOCK {finding.path}:{finding.line_number} {finding.rule}: {finding.line}",
                file=sys.stderr,
            )
        return 1
    print("No blocking findings.")
    return 0


def staged_paths() -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        check=True,
        text=True,
        capture_output=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def worktree_paths() -> list[str]:
    root = Path.cwd()
    paths: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative_parts = path.relative_to(root).parts
        if any(part in SKIP_DIRS for part in relative_parts):
            continue
        paths.append(path.relative_to(root).as_posix())
    return sorted(paths)


def read_staged_file(path: str) -> str | None:
    result = subprocess.run(["git", "show", f":{path}"], text=True, capture_output=True)
    if result.returncode != 0:
        return None
    return result.stdout


def read_worktree_file(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def scan_file(path: str, text: str) -> list[Finding]:
    findings: list[Finding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for rule in RULES:
            if rule.pattern.search(line):
                allowed, reason = is_allowed(path, rule.name)
                findings.append(
                    Finding(
                        path=path,
                        line_number=line_number,
                        rule=rule.name,
                        line=line.strip(),
                        allowed=allowed,
                        reason=reason,
                    )
                )
        for match in NORWEGIAN_PERSON_ID_CANDIDATE_RE.finditer(line):
            value = re.sub(r"\D", "", match.group(0))
            if looks_like_checksum_valid_real_person_id(value):
                findings.append(
                    Finding(
                        path=path,
                        line_number=line_number,
                        rule="NORWEGIAN_PERSON_ID",
                        line=line.strip(),
                        allowed=False,
                        reason="",
                    )
                )
    return findings


def looks_like_checksum_valid_real_person_id(value: str) -> bool:
    """Detect a real-format fnr/D-number without claiming registry existence."""
    if not value.isdigit() or len(value) != 11:
        return False
    digits = [int(char) for char in value]
    first = _control_digit(digits[:9], FNR_W1)
    if first is None or first != digits[9]:
        return False
    second = _control_digit(digits[:10], FNR_W2)
    if second is None or second != digits[10]:
        return False

    day = digits[0] * 10 + digits[1]
    month = digits[2] * 10 + digits[3]
    if 81 <= month <= 92:
        # Skatteetaten's synthetic test-number month range is deliberately
        # distinguishable from real-format identifiers.
        return False
    if 41 <= day <= 71:
        day -= 40
    if not (1 <= day <= 31 and 1 <= month <= 12):
        return False
    year = digits[4] * 10 + digits[5]
    return any(_valid_date(century + year, month, day) for century in (1800, 1900, 2000))


def _control_digit(digits: list[int], weights: tuple[int, ...]) -> int | None:
    remainder = sum(digit * weight for digit, weight in zip(digits, weights, strict=False)) % 11
    control = 0 if remainder == 0 else 11 - remainder
    return None if control == 10 else control


def _valid_date(year: int, month: int, day: int) -> bool:
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def is_allowed(path: str, rule_name: str) -> tuple[bool, str]:
    if rule_name in BENIGN_IDENTIFIER_RULES:
        return True, "benign technical identifier allowlist"
    if (path, rule_name) in PLACEHOLDER_ALLOWLIST:
        return True, "documented placeholder/filter string allowlist"
    return False, ""


if __name__ == "__main__":
    raise SystemExit(main())
