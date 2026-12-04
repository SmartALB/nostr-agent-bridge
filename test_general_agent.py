# SPDX-License-Identifier: AGPL-3.0-only
"""General-agent opt-in, CLI policies, onboarding and owner/TOTP boundaries."""
import asyncio
from collections import deque
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import init_bridge
import nostr_bot
from test_natural_actions import Sender

sys.path.insert(0, str(Path(__file__).parent / "examples"))
import claude_general_backend as claude_general
import codex_general_backend as codex_general
import general_agent_common as common
import agy_general_backend as agy_general


class WrapperTests(unittest.TestCase):
    def request(self, **changes):
        request = dict(prompt="Set up the requested timer", admin_mode=True,
                       conversation_id=None, request_id="task-1", model=None)
        request.update(changes)
        return request

    def read(self, request, *, opted_in=True, uid=1000):
        stdin = Mock(buffer=io.BytesIO(json.dumps(request).encode()))
        with patch.object(common.os, "geteuid", return_value=uid), \
                patch.dict(os.environ, {"NOSTR_GENERAL_AGENT_ENABLED": "1" if opted_in else "0"}), \
                patch.object(common.sys, "stdin", stdin):
            return common.read_request()

    def test_requests_fail_closed(self):
        self.assertEqual(self.read(self.request())["request_id"], "task-1")
        for changes in ({"admin_mode": False}, {"admin_mode": "true"},
                        {"conversation_id": "chat-session"}, {"prompt": ""},
                        {"request_id": None}, {"model": "--malicious"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.read(self.request(**changes))
        with self.assertRaises(ValueError):
            self.read(self.request(), opted_in=False)
        with self.assertRaises(ValueError):
            self.read(self.request(), uid=0)

    def test_environment_excludes_secrets_but_supports_user_systemd(self):
        with patch.dict(os.environ, {
            "HOME": "/test", "PATH": "/usr/bin", "NOSTR_BOT_NSEC": "secret",
            "NOSTR_ADMIN_TOTP_SECRET": "secret", "OPENAI_API_KEY": "secret",
            "NOSTR_GENERAL_AGENT_ENABLED": "1",
            "XDG_RUNTIME_DIR": "/run/user/1000", "DBUS_SESSION_BUS_ADDRESS": "testbus",
        }, clear=True):
            env = common.backend_environment()
        self.assertEqual(set(env), {"HOME", "PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"})

    def test_claude_general_tools_are_explicit_and_ephemeral(self):
        command = claude_general.build_command("/cli/claude", "sonnet")
        self.assertEqual(command[command.index("--tools") + 1], "Bash,Read,Write,Edit,Glob,Grep")
        for flag in ("--safe-mode", "--no-session-persistence", "--strict-mcp-config",
                     "--disable-slash-commands", "--permission-prompts"):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(command[command.index("--mcp-config") + 1], '{"mcpServers":{}}')
        self.assertNotIn("--resume", command)

    def test_codex_enables_shell_not_inherited_integrations(self):
        command = codex_general.build_command("/cli/codex", None)
        self.assertEqual(command[command.index("--sandbox") + 1], "danger-full-access")
        disabled = [command[i + 1] for i, part in enumerate(command) if part == "--disable"]
        self.assertNotIn("shell_tool", disabled)
        for feature in ("hooks", "plugins", "apps", "multi_agent", "shell_snapshot"):
            self.assertIn(feature, disabled)
        self.assertIn("--ignore-user-config", command)
        self.assertIn("--ephemeral", command)
        self.assertEqual(command[-1], "-")

    def test_cli_errors_do_not_echo_secret_output_or_session(self):
        result = claude_general.parse_result('{"result":"done","session_id":"do-not-resume"}', 0)
        self.assertEqual(result, {"response": "done", "conversation_id": None})
        self.assertNotIn("SECRET", str(claude_general.parse_result("SECRET", 1)))
        self.assertNotIn("SECRET", str(codex_general.parse_result("SECRET", 1)))
        self.assertNotIn("SECRET", str(agy_general.parse_result("SECRET", 1)))

    def test_preflight_rejects_missing_cli_capabilities(self):
        for module in (claude_general, codex_general):
            with self.subTest(module=module.__name__), \
                    patch.object(common.os, "geteuid", return_value=1000), \
                    patch.object(module, "check_chat_backend", return_value="/cli/tool"), \
                    patch.object(module.subprocess, "run", return_value=Mock(returncode=0, stdout="old help")), \
                    self.assertRaises(ValueError):
                module.check_backend("/cli/tool")

    def test_wrappers_pass_task_only_over_stdin_and_never_request_a_shell(self):
        for module, binary in ((claude_general, "claude"), (codex_general, "codex")):
            process = Mock(returncode=0)
            process.communicate.return_value = ('{"result":"done"}', "")
            with self.subTest(binary=binary), \
                    patch.object(common.os, "geteuid", return_value=1000), \
                    patch.object(module, "read_request", return_value=self.request(prompt="PRIVATE TASK")), \
                    patch.object(module, "check_backend", return_value=f"/bin/{binary}"), \
                    patch.object(module, "parse_result", return_value={"response": "done"}), \
                    patch.object(module.subprocess, "Popen", return_value=process) as launch, \
                    patch.object(sys, "argv", [f"{binary}_general_backend.py"]), \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(module.main(), 0)
            self.assertNotIn("PRIVATE TASK", str(launch.call_args.args[0]))
            self.assertFalse(launch.call_args.kwargs.get("shell", False))
            process.communicate.assert_called_once_with(input="PRIVATE TASK")

    def test_invalid_requests_never_launch_any_cli(self):
        for module in (claude_general, codex_general, agy_general):
            with self.subTest(module=module.__name__), \
                    patch.object(common.os, "geteuid", return_value=1000), \
                    patch.object(module, "read_request", side_effect=ValueError("not approved")), \
                    patch.object(module, "check_backend") as check, \
                    patch.object(module.subprocess, "Popen") as launch, \
                    patch.object(sys, "argv", ["general_backend.py"]), \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(module.main(), 0)
            check.assert_not_called()
            launch.assert_not_called()

    def test_preflight_accepts_required_flags_without_model_call(self):
        for module in (claude_general, codex_general):
            flags = (" ".join(claude_general.REQUIRED_FLAGS) + " bypassPermissions"
                     if module is claude_general else
                     "danger-full-access --config --disable --enable --skip-git-repo-check --model --color")
            with self.subTest(module=module.__name__), \
                    patch.object(common.os, "geteuid", return_value=1000), \
                    patch.object(module, "check_chat_backend", return_value="/cli/tool"), \
                    patch.object(module.subprocess, "run", return_value=Mock(returncode=0, stdout=flags)) as run:
                self.assertEqual(module.check_backend("/cli/tool"), "/cli/tool")
                self.assertIn("--help", run.call_args.args[0])

    def test_agy_general_profile_is_explicit_session_only_and_not_resumed(self):
        command = agy_general.build_command("/cli/agy", "gemini-test")
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(settings["toolPermission"], "always-proceed")
        self.assertEqual(settings["agentMode"], "accept-edits")
        self.assertEqual(settings["artifactReviewPolicy"], "always-proceed")
        self.assertTrue(settings["allowNonWorkspaceAccess"])
        self.assertFalse(settings["enableTerminalSandbox"])
        self.assertIn("command(*)", settings["permissions"]["allow"])
        self.assertIn("write_file(*)", settings["permissions"]["allow"])
        self.assertIn("mcp(*)", settings["permissions"]["deny"])
        self.assertIn("execute_url(*)", settings["permissions"]["deny"])
        for flag in ("--sandbox", "--conversation", "--continue", "--resume",
                     "--dangerously-skip-permissions", "--remote-agent"):
            self.assertNotIn(flag, command)

    def test_agy_task_is_single_stream_input_not_argv(self):
        process = Mock(returncode=0)
        process.communicate.return_value = (json.dumps({
            "event": "result", "result": {
                "status": "SUCCESS", "response": "Done", "conversation_id": "ignore-me",
            },
        }), "")
        with patch.object(common.os, "geteuid", return_value=1000), \
                patch.object(agy_general, "read_request", return_value=self.request(prompt="PRIVATE TASK")), \
                patch.object(agy_general, "check_backend", return_value="/cli/agy"), \
                patch.object(agy_general.subprocess, "Popen", return_value=process) as launch, \
                patch.object(sys, "argv", ["agy_general_backend.py"]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(agy_general.main(), 0)
        self.assertNotIn("PRIVATE TASK", str(launch.call_args.args[0]))
        self.assertFalse(launch.call_args.kwargs.get("shell", False))
        lines = process.communicate.call_args.kwargs["input"].splitlines()
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(event["event"], "user")
        self.assertIn("PRIVATE TASK", event["message"]["content"])
        self.assertIn(common.GENERAL_SYSTEM_PROMPT, event["message"]["content"])
        result = json.loads(output.getvalue())
        self.assertEqual(result, {"response": "Done", "conversation_id": None})

    def test_agy_preflight_requires_version_options_and_login(self):
        ready = dict(ready=True, binary="/cli/agy", version="1.5.24", reason="ready")
        for version, flags, authenticated, expected in (
            ("1.5.24", " ".join(agy_general.REQUIRED_GENERAL_FLAGS), True, True),
            ("1.5.23", " ".join(agy_general.REQUIRED_GENERAL_FLAGS), True, False),
            ("1.5.24", "--help", True, False),
            ("1.5.24", " ".join(agy_general.REQUIRED_GENERAL_FLAGS), False, False),
        ):
            info = dict(ready, ready=authenticated, version=version)
            with self.subTest(version=version, flags=flags, authenticated=authenticated), \
                    patch.object(common.os, "geteuid", return_value=1000), \
                    patch.object(agy_general, "inspect_backend", return_value=info), \
                    patch.object(agy_general.subprocess, "run", return_value=Mock(
                        returncode=0, stdout="", stderr=flags)):
                if expected:
                    self.assertEqual(agy_general.check_backend("agy"), "/cli/agy")
                else:
                    with self.assertRaises(ValueError):
                        agy_general.check_backend("agy")


class SetupTests(unittest.TestCase):
    def test_interactive_agy_general_checks_selected_profile_and_requires_acknowledgement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "tasks"
            workspace.mkdir()
            args = ["--owner", init_bridge.ns.Keys.generate().public_key().to_bech32(),
                    "--preset", "agy", "--mode", "safe+general",
                    "--admin-dir", str(workspace), "--config-dir", str(root / "config"),
                    "--state-dir", str(root / "state"), "--install-dir", str(Path(__file__).parent),
                    "--bot-name", "test", "--relays", "wss://nos.lol", "--totp-period", "30"]
            info = {"ready": True, "binary": "/test/agy", "status": "ready"}
            with patch("sys.stdin.isatty", return_value=True), \
                    patch.object(init_bridge.Path, "home", return_value=root), \
                    patch.object(init_bridge, "probe_backend", return_value=info) as probe, \
                    patch.object(init_bridge.subprocess, "run", return_value=Mock(returncode=0)), \
                    patch("builtins.input", side_effect=["GENERAL", ""]) as ask, \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(init_bridge.main(args), 0)
            self.assertTrue(probe.call_args.kwargs["general_agent"])
            self.assertEqual(ask.call_count, 2)
            self.assertIn("agy_general_backend.py", (root / "config/env").read_text())

    def test_general_mode_is_third_choice_and_default_remains_chat(self):
        for preset, expected in (("claude", "safe+general"), ("codex", "readonly+general"),
                                 ("agy", "safe+general")):
            with patch("builtins.input", return_value="3"), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(init_bridge.select_access_mode(preset), expected)
        with patch("builtins.input", return_value=""), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(init_bridge.select_access_mode("claude"), "safe")

    def test_scripted_setup_requires_explicit_risk_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config"
            args = ["--owner", init_bridge.ns.Keys.generate().public_key().to_bech32(),
                    "--preset", "claude", "--mode", "safe+general", "--config-dir", str(config)]
            with patch("sys.stdin.isatty", return_value=False), \
                    patch("sys.stdout", new_callable=io.StringIO), \
                    patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(init_bridge.main(args), 2)
            self.assertFalse(config.exists())

    def test_general_setup_keeps_chat_separate_and_sets_task_workdir(self):
        for preset, mode in (("claude", "safe+general"), ("codex", "readonly+general"),
                             ("agy", "safe+general")):
            with self.subTest(preset=preset), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                workspace = root / "tasks"
                workspace.mkdir()
                args = ["--owner", init_bridge.ns.Keys.generate().public_key().to_bech32(),
                        "--preset", preset, "--mode", mode, "--accept-general-risk",
                        "--admin-dir", str(workspace), "--config-dir", str(root / "config"),
                        "--state-dir", str(root / "state"), "--install-dir", str(Path(__file__).parent)]
                with patch("sys.stdin.isatty", return_value=False), \
                        patch.object(init_bridge.Path, "home", return_value=root), \
                        patch.object(init_bridge.subprocess, "run", return_value=Mock(returncode=0)), \
                        patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(init_bridge.main(args), 0)
                env = (root / "config/env").read_text()
                self.assertIn("NOSTR_GENERAL_AGENT_ENABLED=1", env)
                self.assertIn(f"AGENT_ADMIN_WORKDIR={workspace}", env)
                self.assertIn(f"{preset}_general_backend.py", env)
                chat_command = next(line for line in env.splitlines() if line.startswith("AGENT_COMMAND="))
                self.assertIn(f"{preset}_backend.py", chat_command)
                self.assertNotIn("_general_", chat_command)
                self.assertIn("NEED_ADMIN", (root / "config/safe-context.txt").read_text())


class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (
            patch.object(nostr_bot, "BOT_STATE_FILE", Path(self.tmp.name) / "state.json"),
            patch.object(nostr_bot, "GENERAL_AGENT_ENABLED", True),
            patch.object(nostr_bot, "ADMIN_ENABLED", True),
            patch.object(nostr_bot, "AGENT_BACKEND", "command"),
            patch.object(nostr_bot, "AGENT_ADMIN_COMMAND", "/test/general-wrapper"),
            patch.object(nostr_bot, "AGENT_ADMIN_WORKDIR", self.tmp.name),
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": "fixture",
                                    "AGENT_ADMIN_CONTEXT_FILE": ""}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.sender = Sender("a" * 64)
        self.bot = object.__new__(nostr_bot.NostrAgentBridge)
        self.bot.owner_pubkey = self.sender.to_hex()
        self.bot._agent_lock = asyncio.Lock()
        self.bot._pending_admin = {}
        self.bot._approval_profile = nostr_bot.admin_approval_profile()
        self.bot._admin_fails = deque()
        self.bot._admin_lockout_until = 0.0
        self.bot.send_reply = AsyncMock()

    async def test_inline_code_only_queues_and_shows_risk_then_standalone_code_runs(self):
        with patch.object(nostr_bot, "verify_totp", return_value=(True, 12345)) as verify, \
                patch.object(self.bot, "handle_agent_prompt", new_callable=AsyncMock) as run:
            await self.bot.handle_admin_command(self.sender, "Create named timer 123456", "nip17", "task-1")
            verify.assert_not_called()
            run.assert_not_called()
            preview = self.bot.send_reply.await_args.args[1]
            self.assertIn("Create named timer", preview)
            self.assertIn("123456", preview)
            self.assertIn("sandbox", preview.lower())
            await self.bot.handle_command(self.sender, "654321", "nip17", "code-1")
            run.assert_awaited_once()
            self.assertTrue(run.await_args.kwargs["admin_mode"])
            self.assertEqual(run.await_args.kwargs["request_id"], "task-1")
            self.assertEqual(run.await_args.args[1], "Create named timer 123456")
            self.assertFalse(self.bot._pending_admin)
            await self.bot.handle_command(self.sender, "654321", "nip17", "code-2")
            self.assertEqual(run.await_count, 1)

    async def test_changed_profile_rejects_pending_approval_before_totp(self):
        self.bot._set_pending_admin("Create timer", self.sender, "nip17", "task")
        with patch.object(nostr_bot, "AGENT_ADMIN_COMMAND", "/different/wrapper"), \
                patch.object(nostr_bot, "verify_totp") as verify, \
                patch.object(self.bot, "handle_agent_prompt", new_callable=AsyncMock) as run:
            self.assertFalse(await self.bot._verify_and_run_admin(
                self.sender, "123456", "Create timer", "nip17", "task"))
            verify.assert_not_called()
            run.assert_not_called()

    def test_profile_change_or_legacy_pending_is_dropped_on_restore(self):
        self.bot._set_pending_admin("Create timer", self.sender, "nip17", "task")
        with patch.object(nostr_bot, "AGENT_ADMIN_COMMAND", "/new/wrapper"):
            self.bot._approval_profile = nostr_bot.admin_approval_profile()
            self.bot._pending_admin = {}
            self.bot._restore_pending_admin()
        self.assertFalse(self.bot._pending_admin)
        nostr_bot.save_bot_state({"pending_admin": {self.sender.to_hex(): {
            "prompt": "Legacy task", "expires_at": nostr_bot.time.time() + 100,
            "request_id": "old", "protocol": "nip17",
        }}})
        self.bot._restore_pending_admin()
        self.assertFalse(self.bot._pending_admin)

    def test_only_admin_process_receives_general_optin_and_systemd_environment(self):
        with patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "bus", "NOSTR_BOT_NSEC": "SECRET"}), \
                patch.object(nostr_bot, "AGENT_COMMAND", "/test/chat-wrapper"), \
                patch.object(nostr_bot.os.path, "isfile", return_value=True), \
                patch.object(nostr_bot.os, "access", return_value=True), \
                patch.object(nostr_bot, "_run_process_group", return_value=(0, '{"response":"ok"}', "", False)) as run:
            nostr_bot.run_command_backend_sync("task", admin_mode=True, request_id="task")
            self.assertEqual(run.call_args.kwargs["cwd"], self.tmp.name)
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["NOSTR_GENERAL_AGENT_ENABLED"], "1")
            self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "bus")
            self.assertNotIn("NOSTR_BOT_NSEC", env)
            nostr_bot.run_command_backend_sync("chat", admin_mode=False)
            self.assertNotIn("NOSTR_GENERAL_AGENT_ENABLED", run.call_args.kwargs["env"])
            self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", run.call_args.kwargs["env"])


if __name__ == "__main__":
    unittest.main()
