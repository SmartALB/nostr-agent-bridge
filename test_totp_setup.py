# SPDX-License-Identifier: AGPL-3.0-only
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import init_bridge
import totp_util


class TotpSetupTests(unittest.TestCase):
    def show(self, *, interactive=False, period=30):
        # Public test fixture, never a deployment secret.
        secret = "JBSWY3DPEHPK3PXP"
        uri = totp_util.build_otpauth_uri(secret, period=period)
        output = io.StringIO()
        with redirect_stdout(output):
            result = init_bridge.show_totp_setup(
                secret, uri, period, Path("/test/config/env"),
                interactive=interactive,
            )
        return result, output.getvalue()

    def test_noninteractive_displays_enrollment_without_prompting(self):
        with patch("builtins.input") as ask:
            result, output = self.show()
        self.assertTrue(result)
        ask.assert_not_called()
        for text in (
            "IMPORTANT:", "JBSWY3DPEHPK3PXP", "otpauth://",
            "SHA-1", "Digits: 6", "Period: 30s", "/test/config/env",
            "NOSTR_ADMIN_TOTP_SECRET", "Do NOT re-run setup with --force",
            "Non-interactive setup:",
        ):
            self.assertIn(text, output)

    def test_interactive_waits_for_acknowledgement(self):
        with patch("builtins.input", return_value="") as ask:
            result, output = self.show(interactive=True)
        self.assertTrue(result)
        ask.assert_called_once()
        self.assertIn("authenticator", ask.call_args.args[0])
        self.assertIn("no TOTP code verification performed", output)

    def test_interrupted_prompt_explains_configuration_is_saved(self):
        for error in (EOFError, KeyboardInterrupt):
            with self.subTest(error=error), patch("builtins.input", side_effect=error):
                result, output = self.show(interactive=True)
            self.assertFalse(result)
            self.assertIn("Configuration is saved", output)
            self.assertIn("Recover the existing secret", output)

    def test_custom_period_includes_compatible_apps(self):
        result, output = self.show(period=60)
        self.assertTrue(result)
        self.assertIn("Period: 60s", output)
        self.assertIn("period=60", output)
        self.assertIn("Aegis", output)


if __name__ == "__main__":
    unittest.main()
