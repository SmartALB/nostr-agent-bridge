# SPDX-License-Identifier: AGPL-3.0-only
"""Antigravity detection must never enable an unverified execution profile."""
from contextlib import redirect_stdout, redirect_stderr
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
    "agy_backend", Path(__file__).parent / "examples/agy_backend.py")
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.args = [
            "--owner", ns.Keys.generate().public_key().to_bech32(), "--preset", "agy", "--mode", "safe",
            "--config-dir", str(self.root / "config"), "--state-dir", str(self.root / "state"),
        ]

    def inspect(self, results):
        with patch.object(backend.shutil, "which", return_value="./bin/agy"), patch.object(
            backend.Path, "is_file", return_value=True), patch.object(
                backend.subprocess, "run", side_effect=results) as run:
            info = backend.inspect_backend("agy")
        return info, run

    def test_detected_version_and_stdin_never_imply_safe_or_authenticated(self):
        info, run = self.inspect([
            subprocess.CompletedProcess([], 0, "1.5.22\n", ""),
            subprocess.CompletedProcess([], 0, " ".join(backend.REQUIRED_FLAGS), ""),
        ])
        self.assertTrue(info["installed"])
        self.assertTrue(info["stdin_supported"])
        self.assertEqual(info["version"], "1.5.22")
        self.assertTrue(Path(info["binary"]).is_absolute())
        self.assertFalse(info["ready"])
        self.assertFalse(info["admin_available"])
        self.assertEqual(info["authentication"], "unverified")
        self.assertEqual([call.args[0][1:] for call in run.call_args_list], [["--version"], ["--help"]])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertLessEqual(set(call.kwargs["env"]), {"PATH", "HOME", "LANG", "LC_ALL"})

    def test_missing_cli_is_not_probed(self):
        with patch.object(backend.shutil, "which", return_value=None), patch.object(
            backend.subprocess, "run") as run:
            self.assertFalse(backend.inspect_backend("missing")["installed"])
        run.assert_not_called()

    def test_successful_help_on_stderr_is_detected_without_echoing_it(self):
        info, _ = self.inspect([
            subprocess.CompletedProcess([], 0, "1.5.22\n", ""),
            subprocess.CompletedProcess([], 0, "", " ".join(backend.REQUIRED_FLAGS) + "\nSECRET"),
        ])
        self.assertTrue(info["stdin_supported"])
        self.assertFalse(info["ready"])
        self.assertNotIn("SECRET", json.dumps(info))

    def test_interactive_selection_aborts_before_keys_and_writes(self):
        found = {name: {"ready": False, "binary": None, "status": "blocked"}
                 for name in ("claude", "codex", "agy")}
        args = [arg for arg in self.args]
        position = args.index("--preset")
        del args[position:position + 2]
        position = args.index("--mode")
        del args[position:position + 2]
        with patch("sys.stdin.isatty", return_value=True), patch.object(
            init_bridge, "discover_backends", return_value=found), patch(
                "builtins.input", side_effect=["3", "1"]), patch.object(
                    init_bridge.ns.Keys, "generate") as generate, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(init_bridge.main(args), 2)
        generate.assert_not_called()
        self.assertFalse((self.root / "config").exists())

    def test_diagnostics_do_not_leak_cli_output(self):
        info, _ = self.inspect([
            subprocess.CompletedProcess([], 1, "SECRET", "SECRET"),
            subprocess.CompletedProcess([], 1, "SECRET", "SECRET"),
        ])
        self.assertNotIn("SECRET", json.dumps(info))
        self.assertFalse(info["stdin_supported"])
        self.assertIsNone(info["version"])
        for failure in (OSError("SECRET"), subprocess.TimeoutExpired("SECRET", 15)):
            info, _ = self.inspect([failure])
            self.assertNotIn("SECRET", json.dumps(info))
            self.assertFalse(info["ready"])

    def test_runtime_adapter_does_not_read_or_forward_a_message_or_start_cli(self):
        with patch("sys.argv", ["agy_backend.py"]), patch.object(
            backend, "inspect_backend", side_effect=AssertionError("unexpected probe")), patch.object(
                backend.subprocess, "run") as run, patch.object(
                    backend.subprocess, "Popen") as popen, patch(
                        "sys.stdin", new=object()), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(backend.main(), 0)
        self.assertIn("error", json.loads(output.getvalue()))
        run.assert_not_called()
        popen.assert_not_called()

    def test_check_and_json_report_exit_nonzero_without_model(self):
        info = {"installed": True, "ready": False, "reason": backend.BLOCKED_REASON}
        for flag in ("--check", "--diagnose"):
            with self.subTest(flag=flag), patch("sys.argv", ["wrapper", flag]), patch.object(
                backend, "inspect_backend", return_value=info), redirect_stdout(io.StringIO()) as output, redirect_stderr(
                    io.StringIO()):
                self.assertEqual(backend.main(), 2)
                if flag == "--diagnose":
                    self.assertFalse(json.loads(output.getvalue())["ready"])

    def test_wrapper_environment_excludes_bridge_and_provider_credentials(self):
        with patch.dict(os.environ, {"NOSTR_BOT_NSEC": "SECRET", "NOSTR_ADMIN_TOTP_SECRET": "SECRET",
                                    "GEMINI_API_KEY": "SECRET"}, clear=False):
            self.assertLessEqual(set(backend.backend_environment()), {"PATH", "HOME", "LANG", "LC_ALL"})

    def test_scripted_setup_is_always_gated_before_keys_and_writes_even_with_force(self):
        for ready in (False, True):
            with self.subTest(ready=ready), patch("sys.stdin.isatty", return_value=False), patch.object(
                init_bridge, "probe_backend", return_value={
                    "ready": ready, "binary": "/usr/bin/agy", "status": "blocked"}), patch.object(
                        init_bridge.ns.Keys, "generate") as generate, redirect_stderr(io.StringIO()):
                self.assertEqual(init_bridge.main(self.args + ["--force"]), 2)
            generate.assert_not_called()
            self.assertFalse((self.root / "config").exists())
            self.assertFalse((self.root / "state").exists())

    def test_admin_mode_is_rejected_without_probing_or_writes(self):
        for mode in ("safe+admin-ro", "readonly", "readonly+actions"):
            with self.subTest(mode=mode), patch.object(init_bridge, "probe_backend") as probe, patch.object(
                init_bridge.ns.Keys, "generate") as generate, redirect_stderr(io.StringIO()):
                self.assertEqual(init_bridge.main(self.args + ["--mode", mode]), 2)
            probe.assert_not_called()
            generate.assert_not_called()

    def test_interactive_menu_keeps_both_access_levels_explicitly_unavailable(self):
        for answer, mode in (("1", "safe"), ("2", "safe+admin-ro")):
            with patch("builtins.input", return_value=answer), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(init_bridge.select_access_mode("agy"), mode)
            self.assertEqual(output.getvalue().count("Unavailable:"), 2)
            self.assertIn("no permissions granted", output.getvalue())

    def test_probe_preserves_gate_and_does_not_print_raw_error(self):
        for returncode in (0, 2):
            with self.subTest(returncode=returncode), patch.object(
                init_bridge.shutil, "which", return_value="/usr/bin/agy"), patch.object(
                    init_bridge.Path, "is_file", return_value=True), patch.object(
                        init_bridge.os, "access", return_value=True), patch.object(
                            init_bridge.subprocess, "run",
                            return_value=subprocess.CompletedProcess([], returncode, "SECRET", backend.BLOCKED_REASON)):
                info = init_bridge.probe_backend("agy", self.root, None)
            self.assertFalse(info["ready"])
            self.assertIn("execution blocked", info["status"])
            self.assertNotIn("SECRET", info["status"])


if __name__ == "__main__":
    unittest.main()
