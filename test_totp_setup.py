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
                self.assertIn("Default:", text)
                self.assertIn("NOT a directory for storing your TOTP secret", text)
                self.assertIn("Chat-only mode needs no action workspace", text)
                if "Create workspace" in prompt:
                    return ""
                self.assertIn("Dedicated workspace", prompt)
                return str(workspace)

            with patch("sys.stdin.isatty", return_value=True), \
                    patch.object(init_bridge.Path, "home", return_value=root), \
                    patch.object(init_bridge, "probe_backend", return_value={
                        "ready": True, "binary": "/test/claude", "status": "ready"}), \
                    patch("builtins.input", side_effect=answer), \
                    redirect_stdout(output), patch("sys.stderr", new_callable=io.StringIO):
                result = init_bridge.main(args)
            self.assertEqual(result, 2)
            self.assertFalse(workspace.exists())
            self.assertFalse((root / "config/env").exists())

    def test_workspace_default_and_custom_creation_require_consent(self):
        for custom in (False, True):
            with self.subTest(custom=custom), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / ("custom" if custom else "nostr-test")
                with patch.object(init_bridge.Path, "home", return_value=root), \
                        patch("builtins.input", side_effect=[str(target) if custom else "", "yes"]), \
                        redirect_stdout(io.StringIO()):
                    result = init_bridge.choose_actions_workspace([])
                self.assertEqual(result, target)
                self.assertTrue(target.is_dir())
                self.assertEqual(target.stat().st_mode & 0o777, 0o700)

    def test_existing_workspace_needs_no_creation_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "existing"
            target.mkdir()
            with patch.object(init_bridge.Path, "home", return_value=root), \
                    patch("builtins.input", return_value=str(target)) as ask:
                self.assertEqual(init_bridge.choose_actions_workspace([]), target)
            ask.assert_called_once()

    def test_protected_missing_workspace_is_rejected_before_creation_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / ".ssh" / "workspace"
            with patch.object(init_bridge.Path, "home", return_value=root), \
                    patch("builtins.input", return_value=str(target)) as ask:
                with self.assertRaises(ValueError):
                    init_bridge.choose_actions_workspace([])
            ask.assert_called_once()
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
