# SPDX-License-Identifier: AGPL-3.0-only
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

WRAPPER = Path(__file__).parent / "examples" / "codex_backend.py"
spec = importlib.util.spec_from_file_location("codex_backend", WRAPPER)
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


def jsonl(*events):
    return "\n".join(json.dumps(event) for event in events)


class CodexBackendTests(unittest.TestCase):
    def request(self, **overrides):
        value = {"prompt": "Hello", "admin_mode": False, "model": None, "conversation_id": None}
        value.update(overrides)
        return value

    def read(self, request):
        stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode()))
        with patch.object(backend.sys, "stdin", stdin):
            return backend.read_request()

    def test_valid_request(self):
        self.assertEqual(self.read(self.request()), self.request())

    def test_invalid_requests(self):
        for request in (
            [], self.request(admin_mode=True), self.request(admin_mode=None),
            self.request(prompt=""), self.request(prompt=3),
            self.request(model="--dangerously-bypass-approvals-and-sandbox"),
            self.request(conversation_id="arbitrary-session"),
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.read(request)

    def test_invalid_json_and_input_limit(self):
        for raw in (b"{", b"\xff", b"x" * (backend.MAX_INPUT_BYTES + 1)):
            with self.subTest(length=len(raw)), patch.object(
                backend.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw))
            ), self.assertRaises(ValueError):
                backend.read_request()

    def test_command_is_readonly_no_approval_no_shell_no_resume(self):
        command = backend.build_command("/usr/bin/codex", "gpt-example")
        self.assertEqual(command[:2], ["/usr/bin/codex", "exec"])
        for flag in backend.REQUIRED_FLAGS:
            if flag not in ("--output-schema", "--output-last-message"):
                self.assertIn(flag, command)
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        self.assertEqual(command[command.index("--model") + 1], "gpt-example")
        self.assertIn('approval_policy="never"', command)
        self.assertIn('web_search="disabled"', command)
        self.assertEqual(command[-1], "-")
        for feature in backend.DISABLED_FEATURES:
            self.assertTrue(any(command[i:i+2] == ["--disable", feature] for i in range(len(command)-1)))
        self.assertNotIn("resume", command)
        self.assertNotIn("--trust", command)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)

    def test_handoff_instructions_are_opt_in_and_need_no_command(self):
        normal = backend.build_command("/usr/bin/codex", None)
        actions = backend.build_command("/usr/bin/codex", None, admin_available=True)
        self.assertFalse(any("[[NEED_ADMIN" in value for value in normal))
        self.assertTrue(any("[[NEED_ADMIN" in value and "TOTP" in value for value in actions))

    def test_environment_never_forwards_bridge_secrets(self):
        with patch.dict(os.environ, {"PATH": "/usr/bin", "HOME": "/tmp/home",
                                    "NOSTR_BOT_NSEC": "secret", "NOSTR_ADMIN_TOTP_SECRET": "secret",
                                    "OPENAI_API_KEY": "incidental", "CODEX_HOME": "/arbitrary"}, clear=True):
            self.assertEqual(backend.backend_environment(), {"PATH": "/usr/bin", "HOME": "/tmp/home"})

    def test_jsonl_returns_messages_in_order_and_no_persisted_session(self):
        result = backend.parse_result(jsonl(
            {"type": "thread.started", "thread_id": "ephemeral-id"},
            {"type": "item.completed", "item": {"type": "reasoning", "text": "not output"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "First"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Second"}},
            {"type": "turn.completed", "usage": {}},
        ), 0)
        self.assertEqual(result, {"response": "First\n\nSecond", "conversation_id": None})

    def test_errors_partial_and_invalid_events_are_not_success(self):
        for output, code in (
            ("", 1), ("not JSON", 0), ("[]", 0),
            (jsonl({"type": "turn.failed", "error": {"message": "failed"}}), 0),
            (jsonl({"type": "error", "message": "failed"}), 0),
            (jsonl({"type": "turn.completed"}), 0),
            (jsonl({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}), 0),
        ):
            with self.subTest(output=output):
                self.assertIn("error", backend.parse_result(output, code))

    def test_preflight_checks_options_and_login_without_model(self):
        with patch.object(backend.shutil, "which", return_value=sys.executable), patch.object(
            backend.subprocess, "run", side_effect=[
                SimpleNamespace(returncode=0, stdout=" ".join(backend.REQUIRED_FLAGS)),
                SimpleNamespace(returncode=0),
            ]
        ) as run:
            self.assertEqual(backend.check_backend("codex"), sys.executable)
        self.assertEqual(run.call_args_list[0].args[0][1:], ["exec", "--help"])
        self.assertEqual(run.call_args_list[1].args[0][1:], ["login", "status"])

    def test_preflight_auth_failure_and_timeout(self):
        for results in (
            [SimpleNamespace(returncode=0, stdout=" ".join(backend.REQUIRED_FLAGS)),
             SimpleNamespace(returncode=1)],
            subprocess.TimeoutExpired("codex", 15),
            [SimpleNamespace(returncode=0, stdout="old CLI")],
        ):
            with patch.object(backend.shutil, "which", return_value=sys.executable), patch.object(
                backend.subprocess, "run", side_effect=results
            ), self.assertRaises(ValueError):
                backend.check_backend("codex")

    def test_main_sends_prompt_only_over_stdin_and_without_shell(self):
        stdout = io.StringIO()
        process = SimpleNamespace(
            communicate=Mock(return_value=(
                jsonl({"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}},
                      {"type": "turn.completed"}), ""
            )), returncode=0,
        )
        with patch.object(sys, "argv", [str(WRAPPER)]), patch.object(
            backend, "read_request", return_value=self.request(prompt="--untrusted prompt")
        ), patch.object(backend, "check_backend", return_value="/usr/bin/codex"), patch.object(
            backend.subprocess, "Popen", return_value=process
        ) as popen, patch.object(sys, "stdout", stdout):
            self.assertEqual(backend.main(), 0)
        self.assertNotIn("--untrusted prompt", popen.call_args.args[0])
        self.assertNotIn("shell", popen.call_args.kwargs)
        process.communicate.assert_called_once_with(input="--untrusted prompt")
        self.assertEqual(json.loads(stdout.getvalue())["response"], "OK")

    def test_subprocess_protocol_roundtrip_without_real_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "codex"
            fake.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "if sys.argv[1:] == ['exec', '--help']:\n"
                f"    print({' '.join(backend.REQUIRED_FLAGS)!r}); sys.exit(0)\n"
                "if sys.argv[1:] == ['login', 'status']:\n"
                "    print('Logged in using ChatGPT'); sys.exit(0)\n"
                "assert sys.argv[1] == 'exec' and sys.argv[-1] == '-'\n"
                "assert sys.argv[sys.argv.index('--sandbox') + 1] == 'read-only'\n"
                "assert 'NOSTR_BOT_NSEC' not in os.environ\n"
                "prompt = sys.stdin.read()\n"
                "print(json.dumps({'type': 'item.completed', 'item': "
                "{'type': 'agent_message', 'text': 'Received: ' + prompt}}))\n"
                "print(json.dumps({'type': 'turn.completed', 'usage': {}}))\n",
                encoding="utf-8",
            )
            fake.chmod(0o700)
            env = dict(os.environ, NOSTR_BOT_NSEC="must-not-reach-codex")
            result = subprocess.run(
                [sys.executable, str(WRAPPER), "--codex-bin", str(fake)],
                input=json.dumps(self.request(prompt="Test prompt")),
                capture_output=True, text=True, timeout=15, env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout),
                             {"response": "Received: Test prompt", "conversation_id": None})


if __name__ == "__main__":
    unittest.main()
