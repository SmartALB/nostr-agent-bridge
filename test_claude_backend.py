# SPDX-License-Identifier: AGPL-3.0-only

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent
WRAPPER = ROOT / "examples" / "claude_backend.py"
ADMIN_WRAPPER = ROOT / "examples" / "claude_admin_readonly_backend.py"
SESSION_ID = "550e8400-e29b-41d4-a716-446655440000"


class ClaudeBackendExampleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        root = Path(self.tempdir.name)
        self.args_file = root / "args.json"
        self.fake_claude = root / "claude"
        self.fake_claude.write_text(
            """#!/usr/bin/env python3
import json
import os
import sys

with open(os.environ["FAKE_ARGS_FILE"], "w", encoding="utf-8") as handle:
    json.dump({"args": sys.argv[1:], "stdin": sys.stdin.read()}, handle)
mode = os.environ.get("FAKE_MODE", "success")
if mode == "error":
    json.dump({"result": "authentication failed", "is_error": True}, sys.stdout)
    raise SystemExit(1)
if mode == "bad-session":
    json.dump({"result": "Wrapper response", "session_id": "not-a-uuid"}, sys.stdout)
    raise SystemExit(0)
json.dump(
    {
        "result": "Wrapper response",
        "session_id": "550e8400-e29b-41d4-a716-446655440000",
        "is_error": False,
    },
    sys.stdout,
)
""",
            encoding="utf-8",
        )
        self.fake_claude.chmod(0o755)

    def invoke(
        self,
        request: dict[str, object],
        *,
        mode: str = "success",
    ) -> tuple[subprocess.CompletedProcess[str], dict]:
        env = os.environ.copy()
        env["FAKE_ARGS_FILE"] = str(self.args_file)
        env["FAKE_MODE"] = mode
        process = subprocess.run(
            [
                sys.executable,
                str(WRAPPER),
                "--claude-bin",
                str(self.fake_claude),
            ],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        return process, json.loads(process.stdout)

    def test_invokes_tool_free_print_mode_and_returns_session(self) -> None:
        process, payload = self.invoke(
            {
                "prompt": "Answer briefly.",
                "conversation_id": None,
                "admin_mode": False,
                "model": "claude-sonnet-5",
                "request_id": "nostr-example",
            }
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(
            payload,
            {
                "response": "Wrapper response",
                "conversation_id": SESSION_ID,
            },
        )
        invocation = json.loads(self.args_file.read_text(encoding="utf-8"))
        args = invocation["args"]
        self.assertIn("-p", args)
        self.assertEqual(args[args.index("--output-format") + 1], "json")
        self.assertIn("--safe-mode", args)
        self.assertIn("--disable-slash-commands", args)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--disallowedTools") + 1], "mcp__*")
        self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
        self.assertIn("no filesystem, shell", args[args.index("--system-prompt") + 1])
        self.assertEqual(args[args.index("--model") + 1], "claude-sonnet-5")
        self.assertEqual(args[-1], "Respond to the request provided on standard input.")
        self.assertEqual(invocation["stdin"], "Answer briefly.")

    def test_resumes_only_a_uuid_conversation(self) -> None:
        process, payload = self.invoke(
            {
                "prompt": "Continue.",
                "conversation_id": SESSION_ID,
                "admin_mode": False,
                "model": None,
            }
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn("error", payload)
        args = json.loads(self.args_file.read_text(encoding="utf-8"))["args"]
        self.assertEqual(args[args.index("--resume") + 1], SESSION_ID)

    def test_rejects_admin_mode_without_starting_claude(self) -> None:
        process, payload = self.invoke(
            {
                "prompt": "Do something privileged.",
                "conversation_id": None,
                "admin_mode": True,
                "model": None,
            }
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("refuses admin mode", payload["error"])
        self.assertFalse(self.args_file.exists())

    def test_rejects_non_uuid_conversation_id(self) -> None:
        process, payload = self.invoke(
            {
                "prompt": "Continue.",
                "conversation_id": "--dangerously-skip-permissions",
                "admin_mode": False,
                "model": None,
            }
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("UUID", payload["error"])
        self.assertFalse(self.args_file.exists())

    def test_rejects_model_option_injection(self) -> None:
        process, payload = self.invoke(
            {
                "prompt": "Hello.",
                "conversation_id": None,
                "admin_mode": False,
                "model": "--dangerously-skip-permissions",
            }
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("unsupported characters", payload["error"])
        self.assertFalse(self.args_file.exists())

    def test_converts_cli_error_to_backend_error(self) -> None:
        process, payload = self.invoke(
            {
                "prompt": "Hello.",
                "conversation_id": None,
                "admin_mode": False,
                "model": None,
            },
            mode="error",
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(payload, {"error": "authentication failed"})

    def test_rejects_invalid_returned_session_id(self) -> None:
        process, payload = self.invoke(
            {
                "prompt": "Hello.",
                "conversation_id": None,
                "admin_mode": False,
                "model": None,
            },
            mode="bad-session",
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("invalid session_id", payload["error"])

    def test_admin_readonly_wrapper_rejects_non_admin_requests(self) -> None:
        env = os.environ.copy()
        env["FAKE_ARGS_FILE"] = str(self.args_file)
        process = subprocess.run(
            [
                sys.executable,
                str(ADMIN_WRAPPER),
                "--claude-bin",
                str(self.fake_claude),
                "--allow-dir",
                self.tempdir.name,
            ],
            input=json.dumps(
                {
                    "prompt": "List files.",
                    "conversation_id": SESSION_ID,
                    "admin_mode": False,
                    "model": "sonnet",
                }
            ),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        payload = json.loads(process.stdout)
        self.assertIn("admin_mode=true", payload["error"])
        self.assertFalse(self.args_file.exists())

    def test_admin_readonly_wrapper_uses_scoped_tools_without_resume(self) -> None:
        env = os.environ.copy()
        env["FAKE_ARGS_FILE"] = str(self.args_file)
        process = subprocess.run(
            [
                sys.executable,
                str(ADMIN_WRAPPER),
                "--claude-bin",
                str(self.fake_claude),
                "--allow-dir",
                self.tempdir.name,
            ],
            input=json.dumps(
                {
                    "prompt": "List hidden files.",
                    "conversation_id": SESSION_ID,
                    "admin_mode": True,
                    "model": "sonnet",
                }
            ),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        payload = json.loads(process.stdout)
        self.assertEqual(payload, {"response": "Wrapper response"})
        invocation = json.loads(self.args_file.read_text(encoding="utf-8"))
        args = invocation["args"]
        self.assertEqual(args[args.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(args[args.index("--allowedTools") + 1], "Read,Glob,Grep")
        self.assertEqual(args[args.index("--disallowedTools") + 1], "mcp__*")
        self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
        self.assertEqual(args[args.index("--add-dir") + 1], str(Path(self.tempdir.name).resolve()))
        self.assertNotIn("--resume", args)

if __name__ == "__main__":
    unittest.main()
