# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the Antigravity CLI (agy) command backend and init_bridge integration."""
from contextlib import redirect_stdout, redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import init_bridge
import nostr_sdk as ns

spec = importlib.util.spec_from_file_location(
    "agy_backend", Path(__file__).parent / "examples/agy_backend.py")
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)

ALL_FLAGS = " ".join(backend.REQUIRED_FLAGS + backend.REQUIRED_ADMIN_ACTION_FLAGS)
SAMPLE_MODELS = "gemini-4-neon-medium   Gemini 4 Neon (Medium)\ngemini-4-carbon-low   Gemini 4 Carbon (Low)\n"


class AntigravityBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.owner = ns.Keys.generate().public_key().to_bech32()
        self.args = [
            "--owner", self.owner, "--preset", "agy", "--mode", "safe",
            "--install-dir", str(Path(__file__).parent),
            "--config-dir", str(self.root / "config"), "--state-dir", str(self.root / "state"),
        ]

    def inspect(self, results, *, admin_actions=False):
        with patch.object(backend.shutil, "which", return_value="./bin/agy"), patch.object(
            backend.Path, "is_file", return_value=True), patch.object(
                backend.subprocess, "run", side_effect=results) as run:
            info = backend.inspect_backend("agy", admin_actions=admin_actions)
        return info, run

    def test_inspect_ready_when_version_flags_and_models_succeed(self):
        info, run = self.inspect([
            subprocess.CompletedProcess([], 0, "1.5.23\n", ""),
            subprocess.CompletedProcess([], 0, "", ALL_FLAGS),
            subprocess.CompletedProcess([], 0, SAMPLE_MODELS, ""),
        ], admin_actions=True)
        self.assertTrue(info["installed"])
        self.assertTrue(info["stdin_supported"])
        self.assertTrue(info["json_schema_supported"])
        self.assertEqual(info["version"], "1.5.23")
        self.assertTrue(Path(info["binary"]).is_absolute())
        self.assertEqual(info["authentication"], "verified")
        self.assertTrue(info["ready"])
        self.assertTrue(info["admin_available"])
        self.assertEqual(
            [call.args[0][1:] for call in run.call_args_list],
            [["--version"], ["--help"], ["models"]],
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertLessEqual(set(call.kwargs["env"]), {"PATH", "HOME", "LANG", "LC_ALL"})

    def test_missing_cli_is_not_probed(self):
        with patch.object(backend.shutil, "which", return_value=None), patch.object(
            backend.subprocess, "run") as run:
            self.assertFalse(backend.inspect_backend("missing")["installed"])
        run.assert_not_called()

    def test_unauthenticated_models_check_blocks_readiness_without_leaking_output(self):
        info, _ = self.inspect([
            subprocess.CompletedProcess([], 0, "1.5.23\n", ""),
            subprocess.CompletedProcess([], 0, "", ALL_FLAGS + "\nSECRET"),
            subprocess.CompletedProcess([], 1, "SECRET_TOKEN", "authentication required SECRET"),
        ])
        self.assertTrue(info["stdin_supported"])
        self.assertFalse(info["ready"])
        self.assertEqual(info["authentication"], "unverified")
        self.assertIn("not authenticated", info["reason"])
        self.assertNotIn("SECRET", json.dumps(info))

    def test_diagnostics_do_not_leak_cli_output_on_errors(self):
        info, _ = self.inspect([
            subprocess.CompletedProcess([], 1, "SECRET", "SECRET"),
            subprocess.CompletedProcess([], 1, "SECRET", "SECRET"),
        ])
        self.assertNotIn("SECRET", json.dumps(info))
        self.assertFalse(info["stdin_supported"])
        self.assertIsNone(info["version"])
        self.assertFalse(info["ready"])
        for failure in (OSError("SECRET"), subprocess.TimeoutExpired("SECRET", 15)):
            info, _ = self.inspect([failure])
            self.assertNotIn("SECRET", json.dumps(info))
            self.assertFalse(info["ready"])

    def test_wrapper_environment_excludes_bridge_and_provider_credentials(self):
        with patch.dict(os.environ, {"NOSTR_BOT_NSEC": "SECRET", "NOSTR_ADMIN_TOTP_SECRET": "SECRET",
                                    "GEMINI_API_KEY": "SECRET"}, clear=False):
            self.assertLessEqual(set(backend.backend_environment()), {"PATH", "HOME", "LANG", "LC_ALL"})

    def test_build_command_uses_stream_json_sandbox_and_strict_deny_settings(self):
        conv_id = "48dbd811-8070-4857-a442-4591728d9300"
        cmd = backend.build_command("/usr/bin/agy", "gemini-4-neon-medium", conv_id)
        self.assertIn("--input-format", cmd)
        self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
        self.assertIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-medium")
        self.assertIn("--conversation", cmd)
        self.assertEqual(cmd[cmd.index("--conversation") + 1], conv_id)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertEqual(settings["toolPermission"], "strict")
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertFalse(settings["allowNonWorkspaceAccess"])
        for rule in ("read_file(*)", "write_file(*)", "command(*)", "mcp(*)"):
            self.assertIn(rule, settings["permissions"]["deny"])

    def test_runtime_streams_prompt_on_stdin_and_parses_result_event(self):
        conv_id = "48dbd811-8070-4857-a442-4591728d9300"
        stream_out = "\n".join([
            json.dumps({"event": "init", "conversation_id": conv_id, "init": {"permission_mode": "strict"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "Hello"}}),
            json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "Hello from agy\n"}}),
        ]) + "\n"
        captured = {}

        class FakeProc:
            returncode = 0
            def communicate(self, input=None):
                captured["stdin"] = input
                return stream_out, ""

        req = json.dumps({"prompt": "Hi agy", "admin_mode": False, "conversation_id": None, "model": "gemini-4-carbon-low"})
        fake_stdin = SimpleNamespace(buffer=io.BytesIO(req.encode("utf-8")))
        with patch("sys.argv", ["agy_backend.py", "--agy-bin", "/usr/bin/agy"]), patch(
            "sys.stdin", fake_stdin), patch.object(
                backend.subprocess, "Popen", return_value=FakeProc()) as popen, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(backend.main(), 0)

        payload = json.loads(out.getvalue())
        self.assertEqual(payload, {"response": "Hello from agy", "conversation_id": conv_id})
        sent = json.loads(captured["stdin"])
        self.assertEqual(sent["event"], "user")
        self.assertIn("Hi agy", sent["message"]["content"])
        # Untrusted prompt must never appear in argv.
        self.assertNotIn("Hi agy", " ".join(popen.call_args.args[0]))

    def test_runtime_rejects_admin_mode(self):
        req = json.dumps({"prompt": "Do admin", "admin_mode": True, "conversation_id": None, "model": None})
        fake_stdin = SimpleNamespace(buffer=io.BytesIO(req.encode("utf-8")))
        with patch("sys.argv", ["agy_backend.py"]), patch("sys.stdin", fake_stdin), patch.object(
            backend.subprocess, "Popen") as popen, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(backend.main(), 0)
        self.assertIn("error", json.loads(out.getvalue()))
        popen.assert_not_called()

    def test_check_and_diagnose_exit_codes(self):
        ready_info = {"installed": True, "ready": True, "admin_available": True, "reason": "ready"}
        blocked_info = {"installed": True, "ready": False, "admin_available": False, "reason": "not authenticated"}
        for flag, info, expected_rc in (
            ("--check", ready_info, 0),
            ("--check", blocked_info, 2),
            ("--diagnose", ready_info, 0),
            ("--diagnose", blocked_info, 2),
        ):
            with self.subTest(flag=flag, expected_rc=expected_rc), patch(
                "sys.argv", ["wrapper", flag]), patch.object(
                    backend, "inspect_backend", return_value=info), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(backend.main(), expected_rc)
                if flag == "--diagnose":
                    self.assertEqual(json.loads(out.getvalue())["ready"], info["ready"])

    def test_scripted_setup_writes_agy_safe_config(self):
        with patch("sys.stdin.isatty", return_value=False), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(init_bridge.main(self.args + ["--agy-bin", "/usr/bin/agy"]), 0)
        env_text = (self.root / "config/env").read_text(encoding="utf-8")
        self.assertIn("agy_backend.py", env_text)
        self.assertIn("--agy-bin /usr/bin/agy", env_text)
        self.assertIn("NOSTR_ENABLE_ADMIN=0", env_text)

    def test_unsupported_modes_for_agy_are_rejected_without_writes(self):
        for mode in ("safe+admin-ro", "readonly", "readonly+actions", "readonly+general"):
            with self.subTest(mode=mode), patch.object(init_bridge.ns.Keys, "generate") as generate, redirect_stderr(io.StringIO()):
                self.assertEqual(init_bridge.main(self.args + ["--mode", mode]), 2)
            generate.assert_not_called()
            self.assertFalse((self.root / "config").exists())

    def test_interactive_menu_exposes_three_levels_for_agy(self):
        for answer, mode in (("1", "safe"), ("2", "safe+actions"), ("3", "safe+general")):
            with patch("builtins.input", return_value=answer), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(init_bridge.select_access_mode("agy"), mode)
            self.assertNotIn("Unavailable:", output.getvalue())


if __name__ == "__main__":
    unittest.main()
