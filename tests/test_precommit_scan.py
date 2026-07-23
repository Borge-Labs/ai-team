import importlib.util
from pathlib import Path
import sys
from unittest.mock import patch


_SPEC = importlib.util.spec_from_file_location(
    "precommit_scan_under_test",
    Path(__file__).parents[1] / "scripts" / "precommit_scan.py",
)
assert _SPEC is not None and _SPEC.loader is not None
precommit_scan = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = precommit_scan
_SPEC.loader.exec_module(precommit_scan)


def test_person_id_scanner_allows_invalid_and_official_synthetic_shapes():
    assert not precommit_scan.looks_like_checksum_valid_real_person_id("00000000000")
    assert not precommit_scan.looks_like_checksum_valid_real_person_id("01819020074")


def test_person_id_scanner_checks_date_shape_after_checksum_validation():
    # Deliberately invalid checksum; mocked primitive avoids constructing a
    # checksum-valid real-format identifier in the test process.
    with patch.object(precommit_scan, "_control_digit", side_effect=(4, 5)):
        assert precommit_scan.looks_like_checksum_valid_real_person_id("01017012345")


def test_scan_file_blocks_person_id_finding(monkeypatch):
    monkeypatch.setattr(precommit_scan, "looks_like_checksum_valid_real_person_id", lambda value: True)

    findings = precommit_scan.scan_file("example.txt", "identifier 00000000000")

    assert [(finding.rule, finding.allowed) for finding in findings] == [("NORWEGIAN_PERSON_ID", False)]


def test_scan_file_blocks_common_private_key_headers():
    headers = [
        "-----BEGIN " + "PRIVATE KEY-----",
        "-----BEGIN RSA " + "PRIVATE KEY-----",
        "-----BEGIN EC " + "PRIVATE KEY-----",
        "-----BEGIN DSA " + "PRIVATE KEY-----",
        "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
    ]

    for header in headers:
        findings = precommit_scan.scan_file("leaked-key.pem", header)
        assert [(finding.rule, finding.allowed) for finding in findings] == [
            ("PRIVATE_KEY_PLACEHOLDER", False)
        ]


def test_docker_context_excludes_every_local_config_pack():
    dockerignore = (Path(__file__).parents[1] / ".dockerignore").read_text()

    assert "config/*" in dockerignore.splitlines()
    assert "!config/default/" in dockerignore.splitlines()
    assert "!config/default/**" in dockerignore.splitlines()


def test_local_company_config_is_ignored_by_git_and_docker():
    root = Path(__file__).parents[1]

    assert "my-config/" in (root / ".gitignore").read_text().splitlines()
    assert "my-config" in (root / ".dockerignore").read_text().splitlines()
