# SPDX-License-Identifier: AGPL-3.0-only
"""Model-free CLI discovery and explicit interactive access selection."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import init_bridge
import nostr_sdk as ns

spec = importlib.util.spec_from_file_location(
    "discovery_claude_backend", Path(__file__).parent / "examples/claude_backend.py")
claude = importlib.util.module_from_spec(spec)
spec.loader.exec_module(claude)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "examples").mkdir()
        for name in ("claude", "codex", "agy", "claude_admin_readonly"):
            wrapper = self.root / "examples" / f"{name}_backend.py"
            wrapper.touch()
            wrapper.chmod(0o700)

    def test_missing_binary_does_not_run_subprocess(self):
        with patch.object(init_bridge.shutil, "which", return_value=None), patch.object(
            init_bridge.subprocess, "run") as run:
            info = init_bridge.probe_backend("claude", self.root, None)
        self.assertFalse(info["ready"])
        self.assertIn("not installed", info["status"])
        run.assert_not_called()

    def test_discovery_checks_both_overrides(self):
        args = argparse.Namespace(install_dir=self.root, claude_bin="/custom/claude", codex_bin=None,
                                  agy_bin="/custom/agy")
        with patch.object(init_bridge, "probe_backend", return_value={"ready": True}) as probe:
            init_bridge.discover_backends(args)
        self.assertEqual(probe.call_args_list[0].args, ("claude", self.root, "/custom/claude"))
        self.assertEqual(probe.call_args_list[1].args, ("codex", self.root, None))
        self.assertEqual(probe.call_args_list[2].args, ("agy", self.root, "/custom/agy"))

    def test_ready_probe_uses_absolute_binary_sanitized_environment_and_no_model(self):
        with patch.object(init_bridge.shutil, "which", return_value="./bin/claude"), patch.object(
            init_bridge.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, "ready", "")) as run, patch.dict(
                os.environ, {"NOSTR_BOT_NSEC": "secret", "OPENAI_API_KEY": "secret"}):
            info = init_bridge.probe_backend("claude", self.root, "~/custom/claude")
        self.assertTrue(info["ready"])
        self.assertTrue(Path(info["binary"]).is_absolute())
        self.assertEqual(run.call_args.args[0][-1], "--check")
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertLessEqual(set(run.call_args.kwargs["env"]), {"PATH", "HOME", "LANG", "LC_ALL"})

    def test_failed_checks_are_not_ready_and_do_not_leak_output(self):
        for failure, expected in (
            (subprocess.CompletedProcess([], 2, "SECRET", "not authenticated SECRET"), "not authenticated"),
            (subprocess.CompletedProcess([], 2, "SECRET", "bad SECRET"), "incompatible"),
            (subprocess.TimeoutExpired("SECRET", 50), "timed out"),
            (OSError("SECRET"), "failed"),
        ):
            with self.subTest(failure=failure), patch.object(
                init_bridge.shutil, "which", return_value="/usr/bin/claude"), patch.object(
                    init_bridge.subprocess, "run") as run:
                if isinstance(failure, Exception):
                    run.side_effect = failure
                else:
                    run.return_value = failure
                info = init_bridge.probe_backend("claude", self.root, None)
                self.assertFalse(info["ready"])
                self.assertIn(expected, info["status"])
                self.assertNotIn("SECRET", info["status"])

    def test_missing_wrapper_does_not_probe(self):
        with patch.object(init_bridge.shutil, "which", return_value="/usr/bin/codex"), patch.object(
            init_bridge.subprocess, "run") as run:
            info = init_bridge.probe_backend("codex", self.root / "missing", None)
        self.assertFalse(info["ready"])
        run.assert_not_called()

    def test_nonexecutable_chat_or_missing_admin_wrapper_cannot_be_ready(self):
        (self.root / "examples/claude_backend.py").chmod(0o600)
        with patch.object(init_bridge.shutil, "which", return_value="/usr/bin/claude"), patch.object(
            init_bridge.subprocess, "run") as run:
            info = init_bridge.probe_backend("claude", self.root, None)
            self.assertFalse(info["ready"])
            self.assertIn("not executable", info["status"])
            (self.root / "examples/claude_backend.py").chmod(0o700)
            (self.root / "examples/claude_admin_readonly_backend.py").chmod(0o600)
            info = init_bridge.probe_backend("claude", self.root, None, admin_readonly=True)
            self.assertFalse(info["ready"])
            self.assertIn("admin wrapper", info["status"])
            run.assert_not_called()

    def test_admin_probe_requests_additional_cli_checks(self):
        with patch.object(init_bridge.shutil, "which", return_value="/usr/bin/claude"), patch.object(
            init_bridge.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, "ready", "")) as run:
            self.assertTrue(init_bridge.probe_backend(
                "claude", self.root, None, admin_readonly=True)["ready"])
        self.assertIn("--check-admin-readonly", run.call_args.args[0])

    def test_numbered_and_named_backend_selection(self):
        backends = {name: {"ready": name == "codex", "status": "test"} for name in ("claude", "codex", "agy")}
        for choice, expected in (("1", "claude"), ("2", "codex"), ("3", "agy"), ("4", "echo"),
                                 ("5", "manual"), ("claude", "claude"), ("", "codex")):
            with self.subTest(choice=choice), patch("builtins.input", return_value=choice):
                self.assertEqual(init_bridge.select_backend(backends), expected)
        for info in backends.values():
            info["ready"] = False
        with patch("builtins.input", return_value=""):
            self.assertEqual(init_bridge.select_backend(backends), "echo")

    def test_access_modes_are_backend_specific_and_descriptive(self):
        for preset, first, second, warning in (
            ("claude", "safe", "safe+actions", "no filesystem"),
            ("codex", "readonly", "readonly+actions", "NOT tool-free"),
        ):
            for answer, expected in (("1", first), ("2", second), ("", first), (second, second)):
                output = io.StringIO()
                with patch("builtins.input", return_value=answer), redirect_stdout(output):
                    self.assertEqual(init_bridge.select_access_mode(preset), expected)
                self.assertIn(warning, output.getvalue())
                self.assertIn("per task", output.getvalue())
                self.assertIn("1. Without admin capabilities [default]", output.getvalue())
                self.assertIn("2. With TOTP-approved additional permissions", output.getvalue())
                self.assertIn("not inside an isolation sandbox", output.getvalue())
                if preset == "claude":
                    self.assertIn("No file changes", output.getvalue())
        with patch("builtins.input", return_value="4"), redirect_stdout(io.StringIO()):
            self.assertEqual(init_bridge.select_access_mode("claude"), "safe+admin-ro")

    def test_tty_owner_and_preset_still_require_access_choice_and_bind_checked_path(self):
        args = [
            "--owner", ns.Keys.generate().public_key().to_bech32(), "--preset", "claude",
            "--install-dir", str(self.root), "--config-dir", str(self.root / "config"),
            "--state-dir", str(self.root / "state"), "--relays", "wss://nos.lol",
            "--bot-name", "Test",
        ]
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="1") as ask, patch.object(
            init_bridge, "probe_backend", return_value={
                "ready": True, "binary": "/checked/bin/claude", "status": "ready"}), redirect_stdout(io.StringIO()):
            result = init_bridge.main(args)
        self.assertEqual(result, 0)
        self.assertEqual(ask.call_count, 1)
        env = (self.root / "config/env").read_text()
        self.assertIn("--claude-bin /checked/bin/claude", env)
        self.assertIn("NOSTR_ENABLE_ADMIN=0", env)

    def test_unready_interactive_selection_never_generates_keys_or_falls_back(self):
        args = ["--owner", ns.Keys.generate().public_key().to_bech32(),
                "--preset", "claude", "--mode", "safe", "--config-dir", str(self.root / "config")]
        with patch("sys.stdin.isatty", return_value=True), patch.object(
            init_bridge, "probe_backend", return_value={
                "ready": False, "binary": None, "status": "not installed"}), patch.object(
                    init_bridge.ns.Keys, "generate") as generate, redirect_stderr(io.StringIO()):
            self.assertEqual(init_bridge.main(args), 2)
        generate.assert_not_called()
        self.assertFalse((self.root / "config").exists())

    def test_interactive_discovery_can_enable_scoped_totp_access(self):
        scope = self.root / "documents"
        scope.mkdir()
        args = [
            "--owner", ns.Keys.generate().public_key().to_bech32(),
            "--install-dir", str(self.root), "--config-dir", str(self.root / "config"),
            "--state-dir", str(self.root / "state"), "--relays", "wss://nos.lol",
            "--bot-name", "Test", "--totp-period", "30",
        ]
        found = {
            "claude": {"ready": True, "binary": "/checked/bin/claude", "status": "ready"},
            "codex": {"ready": False, "binary": None, "status": "not installed"},
            "agy": {"ready": False, "binary": None, "status": "not installed"},
        }
        with patch("sys.stdin.isatty", return_value=True), patch.object(
            init_bridge, "discover_backends", return_value=found), patch.object(
                init_bridge, "probe_backend", return_value=found["claude"]), patch(
                "builtins.input", side_effect=["1", "4", str(scope), ""]) as ask, redirect_stdout(io.StringIO()) as output:
            result = init_bridge.main(args)
        self.assertEqual(result, 0)
        self.assertEqual(ask.call_count, 4)
        self.assertIn("Add this account to your authenticator", ask.call_args.args[0])
        self.assertLess(output.getvalue().index("IMPORTANT:"), output.getvalue().index("Next steps:"))
        env = (self.root / "config/env").read_text()
        self.assertIn("NOSTR_ENABLE_ADMIN=1", env)
        self.assertIn("NOSTR_ADMIN_TOTP_SECRET=", env)
        self.assertIn(f"--allow-dir {scope}", env)
        self.assertIn("--claude-bin /checked/bin/claude", env)

    def test_noninteractive_claude_keeps_existing_contract_without_discovery(self):
        args = ["--owner", ns.Keys.generate().public_key().to_bech32(), "--preset", "claude",
                "--config-dir", str(self.root / "config"), "--state-dir", str(self.root / "state")]
        with patch("sys.stdin.isatty", return_value=False), patch.object(
            init_bridge, "probe_backend") as probe, patch("builtins.input") as ask, redirect_stdout(io.StringIO()):
            self.assertEqual(init_bridge.main(args), 0)
        probe.assert_not_called()
        ask.assert_not_called()


class ClaudePreflightTests(unittest.TestCase):
    def setUp(self):
        self.help = subprocess.CompletedProcess([], 0, " ".join(claude.REQUIRED_FLAGS), "")
        self.version = subprocess.CompletedProcess([], 0, "2.1.334", "")
        self.login = subprocess.CompletedProcess([], 0, json.dumps({"loggedIn": True}), "")

    def check(self, results):
        with patch.object(claude.shutil, "which", return_value="/wrapper/claude"), patch.object(
            claude.Path, "is_file", return_value=True), patch.object(
                claude.subprocess, "run", side_effect=results) as run:
            result = claude.check_backend("claude")
        return result, run

    def test_success_only_checks_help_version_auth_and_preserves_wrapper_path(self):
        result, run = self.check([self.help, self.version, self.login])
        self.assertEqual(result, "/wrapper/claude")
        self.assertEqual([call.args[0][1:] for call in run.call_args_list],
                         [["--help"], ["--version"], ["auth", "status", "--json"]])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertLessEqual(set(call.kwargs["env"]), {"PATH", "HOME", "LANG", "LC_ALL"})

    def test_authentication_fails_closed_without_raw_output(self):
        for status in ({"loggedIn": False}, {"loggedIn": "true"}, {"loggedIn": 1}, {}, [], None):
            with self.subTest(status=status), self.assertRaises(ValueError) as error:
                self.check([self.help, self.version,
                            subprocess.CompletedProcess([], 0, json.dumps(status), "SECRET")])
            self.assertNotIn("SECRET", str(error.exception))
        with self.assertRaisesRegex(ValueError, "invalid authentication"):
            self.check([self.help, self.version, subprocess.CompletedProcess([], 1, "SECRET", "SECRET")])

    def test_missing_options_timeout_and_version_failure(self):
        for results in (
            [subprocess.CompletedProcess([], 0, "--tools-extra SECRET", "")],
            [subprocess.TimeoutExpired("SECRET", 15)],
            [OSError("SECRET")],
            [self.help, subprocess.CompletedProcess([], 1, "", "SECRET")],
        ):
            with self.subTest(results=results), self.assertRaises(ValueError) as error:
                self.check(results)
            self.assertNotIn("SECRET", str(error.exception))

    def test_missing_binary(self):
        with patch.object(claude.shutil, "which", return_value=None), patch.object(
            claude.subprocess, "run") as run, self.assertRaisesRegex(ValueError, "not found"):
            claude.check_backend("missing")
        run.assert_not_called()

    def test_admin_readonly_requires_additional_cli_options(self):
        with patch.object(claude.shutil, "which", return_value="/wrapper/claude"), patch.object(
            claude.Path, "is_file", return_value=True), patch.object(
                claude.subprocess, "run", return_value=self.help), self.assertRaisesRegex(
                    ValueError, "lacks required"):
            claude.check_backend("claude", admin_readonly=True)

    def test_check_does_not_read_stdin_or_invoke_model(self):
        for failure, expected in ((None, 0), (ValueError("not authenticated"), 2)):
            with self.subTest(failure=failure), patch("sys.argv", ["wrapper", "--check"]), patch.object(
                claude, "check_backend", side_effect=failure), patch.object(
                    claude, "read_request", side_effect=AssertionError("stdin read")), patch.object(
                        claude.subprocess, "Popen") as popen, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(claude.run(), expected)
                popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
