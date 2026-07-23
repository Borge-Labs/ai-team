"""Tests for the non-EEA personal-data egress guard."""

import logging
import unittest
from unittest.mock import patch

from ai_team.personal_data_guard import (
    FNR_REPLACEMENT,
    PersonalDataEgressError,
    _control_digit,
    guard_chat_payload,
    looks_like_real_fnr,
    redact_payload,
    redact_text,
)

try:
    from ai_team.vertex import _is_external_egress_model
except ModuleNotFoundError:  # pragma: no cover - heavy deps absent in lean envs
    _is_external_egress_model = None

_LOGGER = logging.getLogger("test")


class FnrDetectionTests(unittest.TestCase):
    def test_control_digit_primitive(self):
        self.assertEqual(_control_digit((0, 1, 0, 1, 7, 0, 1, 2, 3), (3, 7, 6, 1, 8, 9, 4, 5, 2)), 4)

    def test_date_shape_is_accepted_when_checksum_primitive_accepts(self):
        # This tracked sentinel has a deliberately invalid checksum. Mocking the
        # private checksum primitive tests date/D-number handling without ever
        # constructing a potentially assigned identifier.
        with patch("ai_team.personal_data_guard._control_digit", side_effect=(4, 5)):
            self.assertTrue(looks_like_real_fnr("01017012345"))

    def test_synthetic_and_invalid_are_not_real(self):
        self.assertFalse(looks_like_real_fnr("01017012345"))  # bad checksum
        self.assertFalse(looks_like_real_fnr("01819020074"))  # synthetic month +80
        self.assertFalse(looks_like_real_fnr("00000000000"))  # impossible date


class RedactionTests(unittest.TestCase):
    def test_redacts_real_leaves_synthetic(self):
        with patch(
            "ai_team.personal_data_guard.looks_like_real_fnr",
            side_effect=lambda value: value == "00000000000",
        ):
            text, count = redact_text("ring 00000000000 og test 01819020074")
        self.assertEqual(1, count)
        self.assertIn(FNR_REPLACEMENT, text)
        self.assertNotIn("00000000000", text)
        self.assertIn("01819020074", text)

    def test_redact_payload_handles_system_and_parts(self):
        system = "saksbehandler 00000000000"
        messages = [
            {"role": "user", "content": "fnr 00000000000"},
            {"role": "user", "content": [{"text": "også 00000000000"}, {"type": "image"}]},
        ]
        with patch("ai_team.personal_data_guard.looks_like_real_fnr", return_value=True):
            new_system, new_messages, count = redact_payload(system, messages)
        self.assertEqual(3, count)
        self.assertNotIn("00000000000", new_system)
        self.assertNotIn("00000000000", new_messages[0]["content"])
        self.assertNotIn("00000000000", new_messages[1]["content"][0]["text"])

    def test_redact_payload_does_not_mutate_input(self):
        messages = [{"role": "user", "content": "fnr 00000000000"}]
        with patch("ai_team.personal_data_guard.looks_like_real_fnr", return_value=True):
            redact_payload("", messages)
        self.assertEqual("fnr 00000000000", messages[0]["content"])


class GuardModeTests(unittest.TestCase):
    def test_off_passes_through(self):
        msgs = [{"role": "user", "content": "fnr 00000000000"}]
        system, out = guard_chat_payload(
            system="x", messages=msgs, model="deepseek/deepseek-v4-pro", mode="off", logger=_LOGGER
        )
        self.assertEqual("fnr 00000000000", out[0]["content"])

    def test_redact_scrubs(self):
        msgs = [{"role": "user", "content": "fnr 00000000000"}]
        with patch("ai_team.personal_data_guard.looks_like_real_fnr", return_value=True):
            _, out = guard_chat_payload(
                system="", messages=msgs, model="mimo/mimo-v2.5-pro", mode="redact", logger=_LOGGER
            )
        self.assertIn(FNR_REPLACEMENT, out[0]["content"])

    def test_block_raises_on_real_data(self):
        msgs = [{"role": "user", "content": "fnr 00000000000"}]
        with patch("ai_team.personal_data_guard.looks_like_real_fnr", return_value=True):
            with self.assertRaises(PersonalDataEgressError):
                guard_chat_payload(
                    system="", messages=msgs, model="openrouter/z-ai/glm-5.2", mode="block", logger=_LOGGER
                )

    def test_clean_payload_not_blocked(self):
        msgs = [{"role": "user", "content": "ingen personnummer her"}]
        _, out = guard_chat_payload(
            system="", messages=msgs, model="openrouter/z-ai/glm-5.2", mode="block", logger=_LOGGER
        )
        self.assertEqual("ingen personnummer her", out[0]["content"])


@unittest.skipIf(_is_external_egress_model is None, "vertex deps not installed")
class EgressClassifierTests(unittest.TestCase):
    def test_external_providers_are_guarded(self):
        for model in (
            "openai/gpt-5.5",
            "anthropic/claude-opus-4-8",
            "deepseek/deepseek-v4-pro",
            "mimo/mimo-v2.5-pro",
            "openrouter/z-ai/glm-5.2",
        ):
            self.assertTrue(_is_external_egress_model(model), model)

    def test_eu_and_local_providers_are_not_guarded(self):
        for model in (
            "google/gemini-3.1-flash-lite",   # Vertex
            "claude-sonnet-4-6",              # Vertex-hosted Claude
            "openai/gpt-oss-120b-maas",       # Vertex Model Garden
            "local/llama",                    # on-prem
        ):
            self.assertFalse(_is_external_egress_model(model), model)


if __name__ == "__main__":
    unittest.main()
