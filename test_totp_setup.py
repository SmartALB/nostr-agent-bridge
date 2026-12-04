# SPDX-License-Identifier: AGPL-3.0-only
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import init_bridge
import totp_util


class TotpSetupTests(unittest.TestCase):
    def test_terminal_style_respects_no_color_and_redirected_output(self):
        for tty, term, no_color, expected in (
            (True, "xterm-256color", False, True),
            (True, "xterm-256color", True, False),
            (False, "xterm-256color", False, False),
            (True, "dumb", False, False),
            (True, "", False, False),
        ):
            with self.subTest(tty=tty, term=term, no_color=no_color):
                env = {"TERM": term}
                if no_color:
                    env["NO_COLOR"] = ""
                with patch.dict(os.environ, env, clear=True), \
                        patch("sys.stdout.isatty", return_value=tty):
                    text = init_bridge.styled("Example")
                self.assertEqual("\033[" in text, expected)
                self.assertIn("Example", text)

    def test_section_is_readable_without_color(self):
        output = io.StringIO()
        with redirect_stdout(output):
            init_bridge.setup_section(2, "Agent & permissions", "Choose safely.")
        self.assertIn("[2/5] Agent & permissions", output.getvalue())
        self.assertIn("Choose safely.", output.getvalue())
        self.assertNotIn("\033", output.getvalue())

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

    def test_workspace_guidance_precedes_prompt_and_does_not_create_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "not-created"
            args = [
                "--owner", init_bridge.ns.Keys.generate().public_key().to_bech32(),
                "--preset", "claude", "--mode", "safe+actions",
                "--config-dir", str(root / "config"),
                "--state-dir", str(root / "state"),
            ]
            output = io.StringIO()

            def answer(prompt):
                text = output.getvalue()
                self.assertIn("mkdir -p --", text)
                self.assertIn("NOT a directory for storing your TOTP secret", text)
                self.assertIn("Chat-only mode needs no action workspace", text)
                self.assertIn("Dedicated existing workspace", prompt)
                return str(workspace)

            with patch("sys.stdin.isatty", return_value=True), \
                    patch.object(init_bridge, "probe_backend", return_value={
                        "ready": True, "binary": "/test/claude", "status": "ready"}), \
                    patch("builtins.input", side_effect=answer), \
                    redirect_stdout(output), patch("sys.stderr", new_callable=io.StringIO):
                result = init_bridge.main(args)
            self.assertEqual(result, 2)
            self.assertFalse(workspace.exists())
            self.assertFalse((root / "config/env").exists())


if __name__ == "__main__":
    unittest.main()
