# SPDX-License-Identifier: AGPL-3.0-only
"""Backend selection must never silently change the requested security model."""
import io
from pathlib import Path
import shlex
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import nostr_sdk as ns
import init_bridge


class BackendSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config"
        self.args = [
            "--owner", ns.Keys.generate().public_key().to_bech32(),
            "--config-dir", str(self.config),
            "--install-dir", str(self.root / "share"),
            "--state-dir", str(self.root / "state"),
        ]
        self.wrapper = self.root / "custom-wrapper"
        self.wrapper.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        self.wrapper.chmod(0o700)
        isatty_patch = patch("sys.stdin.isatty", return_value=False)
        isatty_patch.start()
        self.addCleanup(isatty_patch.stop)

    def invoke(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = init_bridge.main(args)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_codex_rejected_before_key_generation_or_filesystem_changes(self):
        with patch.object(init_bridge.ns.Keys, "generate") as generate:
            result, out, error = self.invoke(self.args + ["--preset", "codex"])
        self.assertEqual(result, 2)
        self.assertIn("not tool-free", error)
        self.assertIn("No configuration was written", error)
        self.assertEqual(out, "")
        generate.assert_not_called()
        self.assertFalse(self.config.exists())
        self.assertFalse((self.root / "state").exists())

    def test_codex_force_does_not_change_existing_config(self):
        self.config.mkdir()
        env = self.config / "env"
        env.write_text("NOSTR_BOT_NSEC=existing\n", encoding="utf-8")
        result, _, _ = self.invoke(self.args + ["--preset", "codex", "--force"])
        self.assertEqual(result, 2)
        self.assertEqual(env.read_text(), "NOSTR_BOT_NSEC=existing\n")

    def test_interactive_codex_selection_is_rejected(self):
        with patch("sys.stdin.isatty", return_value=True), patch(
            "builtins.input",
            side_effect=[ns.Keys.generate().public_key().to_bech32(), "codex", "safe"],
        ):
            result, _, error = self.invoke(self.args[2:])
        self.assertEqual(result, 2)
        self.assertIn("Codex tool-free safe mode is not supported", error)
        self.assertFalse(self.config.exists())

    def test_codex_readonly_preset_binds_checked_wrapper(self):
        examples = self.root / "share" / "examples"
        examples.mkdir(parents=True)
        (examples / "codex_backend.py").write_text("# installed wrapper\n")
        (examples / "codex_backend.py").chmod(0o700)
        with patch.object(init_bridge.subprocess, "run") as run:
            run.return_value.returncode = 0
            result, out, error = self.invoke(
                self.args + ["--preset", "codex", "--mode", "readonly",
                             "--codex-bin", "/usr/bin/codex"]
            )
        self.assertEqual(result, 0, error)
        env = (self.config / "env").read_text()
        self.assertIn(f"AGENT_COMMAND={examples}/codex_backend.py --codex-bin /usr/bin/codex\n", env)
        self.assertIn("NOSTR_ENABLE_ADMIN=0", env)
        self.assertIn("NOT tool-free", out)
        self.assertIn("--check", run.call_args.args[0])

    def test_codex_failed_preflight_does_not_generate_keys_or_write(self):
        examples = self.root / "share" / "examples"
        examples.mkdir(parents=True)
        (examples / "codex_backend.py").write_text("# installed wrapper\n")
        (examples / "codex_backend.py").chmod(0o700)
        with patch.object(init_bridge.subprocess, "run") as run, patch.object(
            init_bridge.ns.Keys, "generate"
        ) as generate:
            run.return_value.returncode = 2
            run.return_value.stderr = "Codex is not authenticated."
            result, _, error = self.invoke(
                self.args + ["--preset", "codex", "--mode", "readonly"]
            )
        self.assertEqual(result, 2)
        self.assertIn("not authenticated", error)
        generate.assert_not_called()
        self.assertFalse(self.config.exists())

    def test_readonly_mode_cannot_silently_change_other_backends(self):
        result, _, error = self.invoke(self.args + ["--preset", "echo", "--mode", "readonly"])
        self.assertEqual(result, 2)
        self.assertIn("only supported with --preset codex", error)
        self.assertFalse(self.config.exists())

    def test_codex_binary_cannot_inject_environment_lines(self):
        examples = self.root / "share" / "examples"
        examples.mkdir(parents=True)
        wrapper = examples / "codex_backend.py"
        wrapper.write_text("# installed wrapper\n")
        wrapper.chmod(0o700)
        with patch.object(init_bridge.subprocess, "run") as run:
            result, _, error = self.invoke(
                self.args + ["--preset", "codex", "--mode", "readonly",
                             "--codex-bin", "/usr/bin/codex\nNOSTR_ENABLE_ADMIN=1"]
            )
        self.assertEqual(result, 2)
        self.assertIn("invalid", error)
        run.assert_not_called()
        self.assertFalse(self.config.exists())

    def test_codex_relative_executable_is_stored_as_absolute(self):
        examples = self.root / "share" / "examples"
        examples.mkdir(parents=True)
        wrapper = examples / "codex_backend.py"
        wrapper.write_text("# installed wrapper\n")
        wrapper.chmod(0o700)
        with patch.object(init_bridge.shutil, "which", return_value="./bin/codex"), patch.object(
            init_bridge.subprocess, "run"
        ) as run:
            run.return_value.returncode = 0
            result, _, error = self.invoke(
                self.args + ["--preset", "codex", "--mode", "readonly", "--codex-bin", "./bin/codex"]
            )
        self.assertEqual(result, 0, error)
        expected = str(Path("./bin/codex").absolute())
        self.assertIn(f"--codex-bin {expected}\n", (self.config / "env").read_text())

    def test_codex_actions_setup_binds_both_wrappers_and_totp(self):
        examples = self.root / "share/examples"
        examples.mkdir(parents=True)
        for name in ("codex_backend.py", "codex_actions_backend.py"):
            wrapper = examples / name
            wrapper.write_text("# installed\n")
            wrapper.chmod(0o700)
        workspace = self.root / "project"
        workspace.mkdir()
        with patch.object(init_bridge.Path, "home", return_value=self.root), patch.object(
            init_bridge.subprocess, "run"
        ) as run:
            run.return_value.returncode = 0
            result, out, error = self.invoke(
                self.args + ["--preset", "codex", "--mode", "readonly+actions",
                             "--admin-dir", str(workspace), "--allow-service", "demo.service",
                             "--codex-bin", "/usr/bin/codex"]
            )
        self.assertEqual(result, 0, error)
        env = (self.config / "env").read_text()
        self.assertIn("NOSTR_ENABLE_ADMIN=1", env)
        self.assertIn("NOSTR_ADMIN_TOTP_SECRET=", env)
        self.assertIn("AGENT_ADMIN_COMMAND=" + str(examples / "codex_actions_backend.py"), env)
        self.assertIn("--allow-service demo.service", env)
        self.assertIn("AGENT_SAFE_CONTEXT_FILE=", env)
        self.assertIn("No !admin needed", out)
        self.assertIn("otpauth://", out)
        self.assertNotIn("nsec1", out)
        context = self.config / "safe-context.txt"
        self.assertIn("demo.service", context.read_text())
        self.assertIn("[[NEED_ADMIN", context.read_text())
        self.assertEqual(context.stat().st_mode & 0o777, 0o600)
        self.assertEqual(run.call_count, 2)

    def test_codex_actions_rejects_broad_workspace_before_key_generation(self):
        examples = self.root / "share/examples"
        examples.mkdir(parents=True)
        wrapper = examples / "codex_backend.py"
        wrapper.write_text("# installed\n")
        wrapper.chmod(0o700)
        with patch.object(init_bridge.Path, "home", return_value=self.root), patch.object(
            init_bridge.subprocess, "run"
        ) as run, patch.object(init_bridge.ns.Keys, "generate") as generate:
            run.return_value.returncode = 0
            result, _, error = self.invoke(
                self.args + ["--preset", "codex", "--mode", "readonly+actions", "--admin-dir", str(self.root)]
            )
        self.assertEqual(result, 2)
        self.assertIn("dedicated workspace", error)
        self.assertFalse(self.config.exists())
        generate.assert_not_called()

    def test_service_allowlist_cannot_be_ignored_in_chat_mode(self):
        result, _, error = self.invoke(self.args + ["--preset", "echo", "--allow-service", "demo.service"])
        self.assertEqual(result, 2)
        self.assertIn("--allow-service requires", error)
        self.assertFalse(self.config.exists())

    def test_custom_bridge_config_is_not_an_actions_workspace(self):
        examples = self.root / "share/examples"
        examples.mkdir(parents=True)
        wrapper = examples / "codex_backend.py"
        wrapper.write_text("# installed\n")
        wrapper.chmod(0o700)
        self.config.mkdir()
        with patch.object(init_bridge.Path, "home", return_value=self.root), patch.object(
            init_bridge.subprocess, "run"
        ) as run:
            run.return_value.returncode = 0
            result, _, error = self.invoke(
                self.args + ["--preset", "codex", "--mode", "readonly+actions",
                             "--admin-dir", str(self.config)]
            )
        self.assertEqual(result, 2)
        self.assertIn("dedicated workspace", error)
        self.assertFalse((self.config / "env").exists())

    def test_custom_wrapper_is_bound_without_running_it(self):
        command = shlex.join([str(self.wrapper), "--label", "two words"])
        result, out, error = self.invoke(
            self.args + ["--preset", "manual", "--agent-command", command]
        )
        self.assertEqual(result, 0, error)
        env = (self.config / "env").read_text()
        self.assertIn(f"AGENT_COMMAND={command}\n", env)
        self.assertIn("NOSTR_ENABLE_ADMIN=0", env)
        self.assertNotIn("Edit AGENT_COMMAND", out)
        self.assertNotIn("nsec1", out)
        self.assertEqual((self.config / "env").stat().st_mode & 0o777, 0o600)

    def test_invalid_wrappers_do_not_write_configuration(self):
        for command in ("", "relative-wrapper", "/does/not/exist", "'unterminated"):
            with self.subTest(command=command):
                result, _, _ = self.invoke(
                    self.args + ["--preset", "manual", "--agent-command", command]
                )
                self.assertEqual(result, 2)
                self.assertFalse(self.config.exists())

    def test_non_executable_wrapper_is_rejected(self):
        self.wrapper.chmod(0o600)
        result, _, _ = self.invoke(
            self.args + ["--preset", "manual", "--agent-command", shlex.quote(str(self.wrapper))]
        )
        self.assertEqual(result, 2)
        self.assertFalse(self.config.exists())

    def test_executable_path_requiring_quotes_is_rejected(self):
        wrapper = self.root / "wrapper with spaces"
        wrapper.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        wrapper.chmod(0o700)
        result, _, error = self.invoke(
            self.args + ["--preset", "manual", "--agent-command", shlex.quote(str(wrapper))]
        )
        self.assertEqual(result, 2)
        self.assertIn("must not require quoting", error)
        self.assertFalse(self.config.exists())

    def test_backslash_arguments_are_rejected(self):
        result, _, error = self.invoke(
            self.args + ["--preset", "manual", "--agent-command",
                         shlex.join([str(self.wrapper), "a\\b"])]
        )
        self.assertEqual(result, 2)
        self.assertIn("backslashes", error)
        self.assertFalse(self.config.exists())

    def test_env_line_injection_is_rejected(self):
        for separator in "\r\n\x00\v\f\x1c\x1d\x1e\x85\u2028\u2029":
            with self.subTest(separator=repr(separator)):
                command = shlex.join([str(self.wrapper), f"hello{separator}NOSTR_ENABLE_ADMIN=1"])
                result, _, _ = self.invoke(
                    self.args + ["--preset", "manual", "--agent-command", command]
                )
                self.assertEqual(result, 2)
                self.assertFalse(self.config.exists())

    def test_command_is_not_silently_ignored_for_other_presets(self):
        result, _, error = self.invoke(
            self.args + ["--preset", "echo", "--agent-command", str(self.wrapper)]
        )
        self.assertEqual(result, 2)
        self.assertIn("only supported with --preset manual", error)
        self.assertFalse(self.config.exists())


if __name__ == "__main__":
    unittest.main()
