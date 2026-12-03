# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for shared action_executor read/list ops and Claude TOTP actions."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import nostr_sdk as ns

import init_bridge

sys.path.insert(0, str(Path(__file__).parent / "examples"))
import action_executor as executor
import claude_actions_backend as claude_actions
sys.path.pop(0)


class SharedExecutorReadListTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.workspace = self.home / "project"
        self.workspace.mkdir()
        self.units = self.home / ".config/systemd/user"

    def plan(self, *ops):
        return {"version": 1, "summary": "Test", "operations": list(ops)}

    def test_list_and_read_files_in_workspace(self):
        (self.workspace / "notes.txt").write_text("hello world\n", encoding="utf-8")
        sub = self.workspace / "sub"
        sub.mkdir()
        (sub / "data.txt").write_text("nested\n", encoding="utf-8")

        result = executor.execute_plan(
            self.plan(
                {"op": "list_files", "path": "."},
                {"op": "read_file", "path": "notes.txt"},
                {"op": "read_file", "path": "sub/data.txt"},
            ),
            self.workspace,
            set(),
            unit_dir=self.units,
        )
        self.assertIn("notes.txt", result)
        self.assertIn("sub/", result)
        self.assertIn("hello world", result)
        self.assertIn("nested", result)

    def test_write_then_read_in_same_plan(self):
        result = executor.execute_plan(
            self.plan(
                {"op": "write_file", "path": "fresh.txt", "content": "created"},
                {"op": "read_file", "path": "fresh.txt"},
            ),
            self.workspace,
            set(),
            unit_dir=self.units,
        )
        self.assertIn("Wrote fresh.txt", result)
        self.assertIn("Read fresh.txt:\ncreated", result)

    def test_read_and_list_reject_traversal_and_symlinks(self):
        outside = self.home / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("topsecret", encoding="utf-8")
        (self.workspace / "link-file").symlink_to(secret)
        (self.workspace / "link-dir").symlink_to(outside, target_is_directory=True)

        for bad in (
            {"op": "read_file", "path": "../outside/secret.txt"},
            {"op": "read_file", "path": "/etc/passwd"},
            {"op": "read_file", "path": "link-file"},
            {"op": "read_file", "path": "link-dir/secret.txt"},
            {"op": "read_file", "path": "does-not-exist.txt"},
            {"op": "list_files", "path": "../outside"},
            {"op": "list_files", "path": "/etc"},
            {"op": "list_files", "path": "link-dir"},
        ):
            with self.subTest(op=bad), self.assertRaises((ValueError, OSError)):
                executor.execute_plan(self.plan(bad), self.workspace, set(), unit_dir=self.units)


class ClaudeActionsBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.workspace = self.home / "project"
        self.workspace.mkdir()

    def test_build_command_is_tool_free_and_passes_json_schema(self):
        cmd = claude_actions.build_command("/usr/bin/claude", "Plan only.", "sonnet")
        self.assertIn("--safe-mode", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--tools", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--disallowedTools", cmd)
        self.assertIn("--json-schema", cmd)
        schema = json.loads(cmd[cmd.index("--json-schema") + 1])
        self.assertEqual(schema, executor.PLAN_SCHEMA)
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")

    def test_parse_plan_accepts_structured_output_or_json_result(self):
        plan = {"version": 1, "summary": "Write", "operations": [{"op": "write_file", "path": "a.txt", "content": "x"}]}
        self.assertEqual(
            claude_actions.parse_plan(json.dumps({"structured_output": plan, "is_error": False}), "", 0),
            plan,
        )
        self.assertEqual(
            claude_actions.parse_plan(json.dumps({"result": json.dumps(plan), "is_error": False}), "", 0),
            plan,
        )
        with self.assertRaises(ValueError):
            claude_actions.parse_plan(json.dumps({"is_error": True, "result": "failed"}), "", 1)

    def test_main_executes_claude_plan_through_shared_executor(self):
        plan = {
            "version": 1,
            "summary": "Create hello.txt",
            "operations": [{"op": "write_file", "path": "hello.txt", "content": "hi"}],
        }
        request = {"prompt": "Create hello.txt", "admin_mode": True, "request_id": "req-1"}
        stdout_json = json.dumps({"structured_output": plan, "is_error": False})
        fake_proc = SimpleNamespace(communicate=lambda **kw: (stdout_json, ""), returncode=0)
        out = io.StringIO()
        with patch.object(sys, "argv", ["claude_actions_backend.py", "--allow-dir", str(self.workspace)]), \
                patch.object(claude_actions, "read_action_request", return_value=request), \
                patch.object(claude_actions, "validate_scope", return_value=(self.workspace, set())), \
                patch.object(claude_actions.claude, "check_backend", return_value="/usr/bin/claude"), \
                patch.object(claude_actions.subprocess, "Popen", return_value=fake_proc), \
                patch.object(sys, "stdout", out):
            rc = claude_actions.main()
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["response"], "Wrote hello.txt")
        self.assertEqual((self.workspace / "hello.txt").read_text(encoding="utf-8"), "hi")


class ClaudeActionsInitBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.workspace = self.home / "workspace"
        self.workspace.mkdir()
        self.install = self.home / "share"
        examples = self.install / "examples"
        examples.mkdir(parents=True)
        for name in ("claude_backend.py", "claude_actions_backend.py"):
            script = examples / name
            script.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            script.chmod(0o700)
        self.config = self.home / "config"
        self.state = self.home / "state"
        self.owner = ns.Keys.generate().public_key().to_bech32()

    def test_noninteractive_claude_safe_plus_actions_configures_shared_actions(self):
        out, err = io.StringIO(), io.StringIO()
        args = [
            "--owner", self.owner,
            "--preset", "claude",
            "--mode", "safe+actions",
            "--admin-dir", str(self.workspace),
            "--allow-service", "demo.service",
            "--claude-bin", "/usr/bin/claude",
            "--install-dir", str(self.install),
            "--config-dir", str(self.config),
            "--state-dir", str(self.state),
        ]
        with patch("sys.stdin.isatty", return_value=False), \
                patch.object(init_bridge.Path, "home", return_value=self.home), \
                patch.object(init_bridge.subprocess, "run") as run, \
                redirect_stdout(out), redirect_stderr(err):
            run.return_value.returncode = 0
            rc = init_bridge.main(args)
        self.assertEqual(rc, 0, err.getvalue())
        env = (self.config / "env").read_text(encoding="utf-8")
        self.assertIn("NOSTR_ENABLE_ADMIN=1", env)
        self.assertIn("NOSTR_ADMIN_TOTP_SECRET=", env)
        self.assertIn("claude_actions_backend.py", env)
        self.assertIn(f"--allow-dir {self.workspace}", env)
        self.assertIn("--allow-service demo.service", env)
        self.assertIn("AGENT_SAFE_CONTEXT_FILE=", env)
        ctx = (self.config / "safe-context.txt").read_text(encoding="utf-8")
        self.assertIn("[[NEED_ADMIN:", ctx)
        self.assertIn("demo.service", ctx)


if __name__ == "__main__":
    unittest.main()
