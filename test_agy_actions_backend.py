# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for Antigravity TOTP actions (agy_actions_backend.py + init_bridge)."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import nostr_sdk as ns

import init_bridge

sys.path.insert(0, str(Path(__file__).parent / "examples"))
import action_executor as executor
import agy_actions_backend as agy_actions
sys.path.pop(0)


class AgyActionsBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.workspace = self.home / "project"
        self.workspace.mkdir()

    def test_parse_plan_extracts_structured_output_or_json_response(self):
        plan = {"version": 1, "summary": "Write", "operations": [{"op": "write_file", "path": "a.txt", "content": "x"}]}
        stream_structured = json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "structured_output": plan, "response": json.dumps(plan)},
        }) + "\n"
        self.assertEqual(agy_actions.parse_plan(stream_structured, "", 0), plan)

        stream_text = json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": json.dumps(plan)},
        }) + "\n"
        self.assertEqual(agy_actions.parse_plan(stream_text, "", 0), plan)

    def test_parse_plan_rejects_error_or_non_json(self):
        err_stream = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "boom"}}) + "\n"
        with self.assertRaises(ValueError):
            agy_actions.parse_plan(err_stream, "", 1)
        bad_stream = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "not json"}}) + "\n"
        with self.assertRaises(ValueError):
            agy_actions.parse_plan(bad_stream, "", 0)

    def test_end_to_end_executes_structured_plan_in_workspace(self):
        plan = {
            "version": 1,
            "summary": "Create note",
            "operations": [
                {"op": "write_file", "path": "hello.txt", "content": "from agy\n"},
                {"op": "read_file", "path": "hello.txt"},
            ],
        }
        stream_out = json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "structured_output": plan, "response": json.dumps(plan)},
        }) + "\n"

        class FakeProc:
            returncode = 0
            def communicate(self, input=None):
                return stream_out, ""

        req = json.dumps({"prompt": "Create hello.txt", "admin_mode": True, "request_id": "req-1", "model": None})
        fake_stdin = SimpleNamespace(buffer=io.BytesIO(req.encode("utf-8")))
        with patch("sys.argv", ["agy_actions_backend.py", "--allow-dir", str(self.workspace), "--agy-bin", "/usr/bin/agy"]), patch(
            "sys.stdin", fake_stdin), patch.object(
                Path, "home", return_value=self.home), patch.object(
                    agy_actions.agy, "check_backend", return_value="/usr/bin/agy"), patch.object(
                        agy_actions.subprocess, "Popen", return_value=FakeProc()) as popen, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(agy_actions.main(), 0)

        payload = json.loads(out.getvalue())
        self.assertIsNone(payload["conversation_id"])
        self.assertIn("Wrote hello.txt", payload["response"])
        self.assertIn("from agy", payload["response"])
        self.assertEqual((self.workspace / "hello.txt").read_text(encoding="utf-8"), "from agy\n")
        cmd = popen.call_args.args[0]
        self.assertIn("--json-schema", cmd)
        self.assertEqual(json.loads(cmd[cmd.index("--json-schema") + 1]), executor.PLAN_SCHEMA)

    def test_init_bridge_configures_agy_safe_actions(self):
        owner = ns.Keys.generate().public_key().to_bech32()
        config_dir = self.home / "cfg"
        state_dir = self.home / "state"
        with patch("sys.stdin.isatty", return_value=False), patch.object(
            Path, "home", return_value=self.home), patch.object(
                init_bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok\n", "")), redirect_stdout(
                    io.StringIO()), redirect_stderr(io.StringIO()):
            rc = init_bridge.main([
                "--owner", owner,
                "--preset", "agy",
                "--mode", "safe+actions",
                "--admin-dir", str(self.workspace),
                "--allow-service", "demo.service",
                "--agy-bin", "/usr/bin/agy",
                "--install-dir", str(Path(__file__).parent),
                "--config-dir", str(config_dir),
                "--state-dir", str(state_dir),
            ])
        self.assertEqual(rc, 0)
        env_text = (config_dir / "env").read_text(encoding="utf-8")
        self.assertIn("NOSTR_ENABLE_ADMIN=1", env_text)
        self.assertIn("agy_backend.py", env_text)
        self.assertIn("agy_actions_backend.py", env_text)
        self.assertIn("--allow-service demo.service", env_text)


if __name__ == "__main__":
    unittest.main()
