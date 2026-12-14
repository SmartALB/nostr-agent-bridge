# SPDX-License-Identifier: AGPL-3.0-only
import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch

import nostr_sdk as ns
import configure_bridge
import nostr_bot as bot_module
from plugin_runner import PluginSpec
from totp_util import totp_at
from user_store import UserStore, public_key

NOW = 1_800_000_000


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.owner = ns.Keys.generate().public_key().to_hex()
        self.member = ns.Keys.generate().public_key().to_hex()
        self.store = UserStore(self.root / "users.json", self.owner)

    def test_owner_identity_is_immutable_and_nsec_rejected(self):
        with self.assertRaises(ValueError):
            self.store.change("add", self.owner, "general")
        with self.assertRaises(ValueError):
            public_key(ns.Keys.generate().secret_key().to_bech32())
        self.assertFalse(self.store.path.exists())

    def test_roles_change_without_rotating_secret_but_require_reenrollment(self):
        self.store.change("add", self.member, "operator")
        entry = self.store.get(self.member)
        code = totp_at(entry["totp_secret"], NOW // 30)
        self.assertFalse(self.store.authenticate(self.member, code, now=NOW)[0])
        self.assertTrue(self.store.authenticate(self.member, code, enroll=True, now=NOW)[0])
        self.store.change("role", self.member, "general", expected_revision=entry["revision"])
        updated = self.store.get(self.member)
        self.assertNotEqual(updated["revision"], entry["revision"])
        self.assertEqual(updated["totp_secret"], entry["totp_secret"])
        self.assertFalse(updated["enrolled"])
        self.assertFalse(self.store.authenticate(self.member, code, enroll=True, now=NOW)[0])
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(entry["totp_secret"], json.dumps(self.store.list_public()))

    def test_replay_and_lockout_persist_independently_per_user(self):
        other = ns.Keys.generate().public_key().to_hex()
        for key in (self.member, other):
            self.store.change("add", key, "general")
        entry = self.store.get(self.member)
        code = totp_at(entry["totp_secret"], NOW // 30)
        self.assertTrue(self.store.authenticate(self.member, code, enroll=True, now=NOW)[0])
        restored = UserStore(self.store.path, self.owner)
        self.assertFalse(restored.authenticate(self.member, code, now=NOW)[0])
        for _ in range(5):
            restored.authenticate(self.member, "bad", now=NOW)
        self.assertGreater(restored.get(self.member)["lockout_until"], NOW)
        other_entry = restored.get(other)
        self.assertTrue(restored.authenticate(
            other, totp_at(other_entry["totp_secret"], NOW // 30), enroll=True, now=NOW)[0])

    def test_remove_readd_and_rotation_invalidate_old_credentials_and_revisions(self):
        self.store.change("add", self.member, "operator")
        old = self.store.get(self.member)
        self.store.change("reset-totp", self.member)
        rotated = self.store.get(self.member)
        self.assertNotEqual(old["totp_secret"], rotated["totp_secret"])
        with self.assertRaises(ValueError):
            self.store.change("remove", self.member, expected_revision=old["revision"])
        self.store.change("remove", self.member)
        self.store.change("add", self.member, "general")
        self.assertNotEqual(rotated["totp_secret"], self.store.get(self.member)["totp_secret"])

    def test_corrupt_store_fails_closed(self):
        self.store.path.write_text('{"users":"invalid"}')
        with self.assertRaises(ValueError):
            self.store.snapshot()
        with self.assertRaises(ValueError):
            self.store.change("add", self.member, "chat")

    def test_interprocess_style_file_locks_prevent_lost_updates_and_double_consume(self):
        keys = [ns.Keys.generate().public_key().to_hex() for _ in range(10)]
        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(lambda key: UserStore(self.store.path, self.owner).change("add", key, "operator"), keys))
        self.assertEqual(len(self.store.snapshot()), 10)
        entry = self.store.get(keys[0])
        code = totp_at(entry["totp_secret"], NOW // 30)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: UserStore(self.store.path, self.owner).authenticate(
                keys[0], code, enroll=True, now=NOW)[0], range(2)))
        self.assertEqual(sum(results), 1)


class ConfigureTests(unittest.TestCase):
    def test_installer_ships_reconfiguration_and_membership_modules_in_isolated_xdg(self):
        source = Path(__file__).parent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, XDG_DATA_HOME=str(root / "data"),
                       XDG_CONFIG_HOME=str(root / "config"), XDG_STATE_HOME=str(root / "state"),
                       NAB_SKIP_VENV="1", NAB_SKIP_SYSTEMD="1")
            result = subprocess.run(
                ["bash", str(source / "install.sh")], cwd=source, env=env,
                capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            installed = root / "data/nostr-agent-bridge"
            for name in ("configure_bridge.py", "member_access.py", "user_store.py"):
                self.assertEqual((installed / name).read_bytes(), (source / name).read_bytes())
            self.assertEqual((installed / "configure_bridge.py").stat().st_mode & 0o777, 0o755)
            check = subprocess.run(
                [sys.executable, str(installed / "configure_bridge.py"), "--help"],
                env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertIn("users", check.stdout)

    def test_settings_and_user_changes_preserve_bot_owner_and_unknown_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = ns.Keys.generate().public_key().to_bech32()
            member = ns.Keys.generate().public_key().to_bech32()
            env = root / "env"
            original = (f"# keep comment\nNOSTR_BOT_NSEC=PRIVATE_FIXTURE\nNOSTR_OWNER_PUBKEY={owner}\n"
                        "NOSTR_ADMIN_TOTP_SECRET=OWNER_FIXTURE\nCUSTOM_UNKNOWN=keep-me\n")
            env.write_text(original)
            configure_bridge.update_settings(env, {"NOSTR_LANGUAGE": "de"})
            updated = env.read_text()
            self.assertTrue(updated.startswith(original))
            self.assertIn("NOSTR_LANGUAGE=de", updated)
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(configure_bridge.main(
                    ["--config-dir", tmp, "--yes", "users", "add", member, "operator"]), 0)
            self.assertEqual(env.read_text(), updated)
            self.assertNotIn("OWNER_FIXTURE", output.getvalue())
            self.assertNotIn("PRIVATE_FIXTURE", output.getvalue())
            self.assertFalse(UserStore(root / "users.json", owner).get(member)["enrolled"])
            with self.assertRaises(ValueError):
                configure_bridge.update_settings(env, {"NOSTR_BOT_NSEC": "replacement"})

    def test_noninteractive_changes_require_confirmation_and_invalid_roles_do_not_mutate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = ns.Keys.generate().public_key().to_bech32()
            member = ns.Keys.generate().public_key().to_bech32()
            (root / "env").write_text(f"NOSTR_BOT_NSEC=fixture\nNOSTR_OWNER_PUBKEY={owner}\n")
            with patch("sys.stdin.isatty", return_value=False), patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(configure_bridge.main(
                    ["--config-dir", tmp, "users", "add", member, "chat"]), 2)
            self.assertFalse((root / "users.json").exists())


class MembershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.owner = ns.Keys.generate().public_key()
        self.member = ns.Keys.generate().public_key()
        self.chat = ns.Keys.generate().public_key()
        for p in (
            patch.object(bot_module, "USERS_FILE", self.root / "users.json"),
            patch.object(bot_module, "BOT_STATE_FILE", self.root / "state.json"),
            patch.object(bot_module, "IDEMPOTENCY_DB_FILE", self.root / "idempotency.sqlite3"),
            patch.object(bot_module, "PLUGINS_CONFIG_FILE", self.root / "plugins.json"),
            patch.object(bot_module, "USER_PLUGINS_DIR", self.root / "user-plugins"),
            patch.object(bot_module, "ADMIN_ENABLED", True),
            patch.object(bot_module, "GENERAL_AGENT_ENABLED", True),
            patch.object(bot_module, "AGENT_BACKEND", "command"),
            patch.object(bot_module, "AGENT_ADMIN_COMMAND", "/test/general-wrapper"),
            patch.object(bot_module, "AGENT_SCOPED_COMMAND", ""),
            patch.object(bot_module.time, "time", return_value=NOW),
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": "OWNER_FIXTURE",
                                    "AGENT_SAFE_CONTEXT_FILE": ""}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.bot = bot_module.NostrAgentBridge(
            keys=ns.Keys.generate(), allowed_pubkeys={self.owner.to_hex()}, relays=[],
            bot_name="test", owner_pubkey=self.owner.to_hex())
        self.bot.send_reply = AsyncMock()
        self.store = self.bot._user_store()
        self.store.change("add", self.member.to_hex(), "general")
        self.store.change("add", self.chat.to_hex(), "chat")
        entry = self.store.get(self.member.to_hex())
        self.store.authenticate(self.member.to_hex(),
                                totp_at(entry["totp_secret"], NOW // 30 - 1),
                                enroll=True, now=NOW - 30)

    def code(self):
        return totp_at(self.store.get(self.member.to_hex())["totp_secret"], NOW // 30)

    async def test_member_chat_allowed_but_old_allowlist_alone_gives_no_command_rights(self):
        with patch.object(bot_module, "run_agent_sync", return_value=("reply", "own-session", None)) as run:
            await self.bot.handle_command(self.chat, "Hello", "nip17", "chat-task")
            run.assert_called_once()
            self.assertFalse(run.call_args.kwargs["admin_mode"])
            run.reset_mock()
            outsider = ns.Keys.generate().public_key()
            self.bot.allowed_pubkeys.add(outsider.to_hex())
            await self.bot.handle_command(outsider, "Hello", "nip17", "outsider")
            run.assert_not_called()

    async def test_chat_cannot_escalate_from_marker_or_explicit_admin(self):
        with patch.object(bot_module, "run_agent_sync", return_value=(
                "Proposed [[NEED_ADMIN: change a file]]", None, None)) as run:
            await self.bot.handle_command(self.chat, "change a file", "nip17", "chat-task")
            self.assertFalse(getattr(self.bot, "_pending_member", {}))
            await self.bot.handle_command(self.chat, "!admin change file", "nip17", "chat-admin")
            self.assertEqual(run.call_count, 1)

    async def test_member_code_runs_exact_stored_task_once_and_not_owner_verifier(self):
        await self.bot.handle_command(self.member, "!admin ping Pi every ten minutes", "nip17", "original")
        with patch.object(bot_module, "verify_totp") as owner_verify, \
                patch.object(bot_module, "run_agent_sync", return_value=("Done", None, None)) as run:
            await self.bot.handle_command(self.member, self.code(), "nip17", "code-event")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], "ping Pi every ten minutes")
            self.assertEqual(run.call_args.kwargs["request_id"], "original")
            self.assertTrue(run.call_args.kwargs["admin_mode"])
            owner_verify.assert_not_called()
            await self.bot.handle_command(self.member, self.code(), "nip17", "second-code")
            self.assertEqual(run.call_count, 1)

    async def test_member_code_cannot_authorize_owners_task_or_manage_users(self):
        with patch.object(self.bot, "_verify_totp_only") as owner_verify:
            await self.bot.handle_command(self.member, f"users remove {self.chat.to_bech32()}", "nip17", "x")
            owner_verify.assert_not_called()
            self.assertIsNotNone(self.store.get(self.chat.to_hex()))
        with patch.object(bot_module, "run_agent_sync") as run:
            await self.bot.handle_admin_command(self.member, "do something", "nip17", "direct")
            run.assert_not_called()

    async def test_role_change_revokes_pending_and_rechecks_after_agent_lock_wait(self):
        await self.bot.handle_command(self.member, "!admin do something", "nip17", "task")
        self.store.change("role", self.member.to_hex(), "chat")
        with patch.object(bot_module, "run_agent_sync") as run:
            await self.bot.handle_command(self.member, self.code(), "nip17", "code")
            run.assert_not_called()
        self.assertFalse(self.bot._pending_member)
        with patch.object(bot_module, "run_agent_sync") as run:
            sender_lock = self.bot._get_sender_lock(self.chat.to_hex())
            await sender_lock.acquire()
            waiting = asyncio.create_task(self.bot.handle_agent_prompt(self.chat, "queued chat", "nip17"))
            await asyncio.sleep(0)
            self.store.change("remove", self.chat.to_hex())
            sender_lock.release()
            await waiting
            run.assert_not_called()

    async def test_revocation_during_relay_status_reply_prevents_backend_start(self):
        await self.bot.handle_command(self.member, "!admin do something", "nip17", "task")

        async def revoke_during_status(recipient, message, protocol):
            if "executing admin task" in message:
                self.store.change("remove", self.member.to_hex())

        self.bot.send_reply.side_effect = revoke_during_status
        with patch.object(bot_module, "run_agent_sync") as run:
            await self.bot.handle_command(self.member, self.code(), "nip17", "code")
            run.assert_not_called()

    async def test_legacy_agy_profile_content_change_invalidates_member_approval(self):
        settings = self.root / "agy-admin.json"
        settings.write_text('{"permissions":{"allow":["read_file(*)"]}}')
        with patch.object(bot_module, "AGENT_BACKEND", "agy"), \
                patch.object(bot_module, "GENERAL_AGENT_ENABLED", False), \
                patch.object(bot_module, "AGY_ADMIN_SETTINGS", settings), \
                patch.object(bot_module, "run_agent_sync") as run:
            await self.bot.handle_command(self.member, "!admin inspect data", "nip17", "task")
            settings.write_text('{"permissions":{"allow":["command(*)"]}}')
            await self.bot.handle_command(self.member, self.code(), "nip17", "code")
            run.assert_not_called()
            self.assertFalse(self.bot._pending_member)

    async def test_operator_never_uses_general_fallback_and_uses_separate_scoped_slot(self):
        self.store.change("role", self.member.to_hex(), "operator")
        entry = self.store.get(self.member.to_hex())
        # Confirm with an unused step (role change preserves replay protection).
        self.store.authenticate(self.member.to_hex(), self.code(), enroll=True, now=NOW)
        with patch.object(bot_module, "run_agent_sync") as general:
            await self.bot.handle_command(self.member, "!admin do something", "nip17", "blocked")
            general.assert_not_called()
            self.assertFalse(getattr(self.bot, "_pending_member", {}))
            with patch.object(bot_module, "AGENT_SCOPED_COMMAND", "/test/scoped-wrapper"), \
                    patch.object(bot_module, "run_command_backend_sync", return_value=("Done", None, None)) as scoped:
                await self.bot.handle_command(self.member, "!admin list workspace", "nip17", "scoped-task")
                with patch.object(self.store.__class__, "authenticate", return_value=(True, "Approved")):
                    await self.bot.handle_command(self.member, "123456", "nip17", "code")
                scoped.assert_called_once()
                self.assertTrue(scoped.call_args.kwargs["scoped"])
                general.assert_not_called()

    async def test_member_plugins_follow_plugin_totp_policy_and_never_manage_plugins(self):
        spec = PluginSpec(
            name="test-miner",
            triggers=("miner",),
            command=("/test/miner",),
            requires_totp=False,
            totp_subcommands=("restart",),
        )
        self.bot.plugins = [spec]
        self.bot.plugin_triggers = {"miner": spec}
        with patch.object(bot_module, "run_plugin_sync", return_value=("ok", None)) as run:
            # Non-TOTP subcommand works directly for any listed member (including chat).
            await self.bot.handle_command(self.chat, "miner status", "nip17", "chat-status")
            self.assertEqual(run.call_count, 1)
            self.assertFalse(run.call_args.kwargs["admin_approved"])

            # TOTP-protected subcommand is denied for chat and requires own TOTP for operator/general.
            await self.bot.handle_command(self.chat, "miner restart", "nip17", "chat-restart")
            self.assertEqual(run.call_count, 1)
            await self.bot.handle_command(self.member, "miner restart", "nip17", "member-restart")
            self.assertEqual(run.call_count, 1)
            await self.bot.handle_command(self.member, self.code(), "nip17", "member-code")
            self.assertEqual(run.call_count, 2)
            self.assertTrue(run.call_args.kwargs["admin_approved"])

            # Plugin management remains strictly owner-only.
            await self.bot.handle_command(self.member, "plugins enable inbox-note", "nip17", "mgmt")
            self.assertFalse(self.bot._pending_plugin_mgmt)

            # Members can list commands of active and catalog plugins without gaining management rights.
            await self.bot.handle_command(self.chat, "plugins commands", "nip17", "chat-cmds")
            self.assertIn("test-miner", self.bot.send_reply.call_args_list[-1].args[1])
            await self.bot.handle_command(self.chat, "plugins befehle alle", "nip17", "chat-cmds-all")
            reply_all = self.bot.send_reply.call_args_list[-1].args[1]
            self.assertIn("test-miner", reply_all)
            self.assertIn("inbox-note", reply_all)
            await self.bot.handle_command(self.member, "plugins commands bitaxe", "nip17", "member-cmd-one")
            self.assertIn("bitaxe restart", self.bot.send_reply.call_args_list[-1].args[1])

    async def test_disabled_plugin_cannot_run_from_pending(self):
        spec = PluginSpec(name="test", triggers=("test",), command=("/test/plugin",), requires_totp=True)
        self.bot.plugin_triggers = {"test": spec}
        await self.bot.handle_command(self.member, "test run", "nip17", "plugin-task")
        self.bot.plugin_triggers = {}
        with patch.object(bot_module, "run_plugin_sync") as run:
            await self.bot.handle_command(self.member, self.code(), "nip17", "plugin-code")
            run.assert_not_called()

    async def test_owner_chat_user_management_requires_owner_totp_and_never_outputs_secrets(self):
        new_user = ns.Keys.generate().public_key()
        with patch.object(self.bot, "_verify_totp_only", new_callable=AsyncMock) as verify:
            verify.return_value = (True, 123)
            await self.bot.handle_command(
                self.owner, f"users add {new_user.to_bech32()} operator", "nip17", "add-task")
            self.assertIsNone(self.store.get(new_user.to_hex()))
            await self.bot.handle_command(self.owner, "123456", "nip17", "owner-code")
            verify.assert_awaited_once()
        entry = self.store.get(new_user.to_hex())
        self.assertEqual(entry["role"], "operator")
        self.assertFalse(entry["enrolled"])
        output = " ".join(call.args[1] for call in self.bot.send_reply.await_args_list)
        self.assertNotIn(entry["totp_secret"], output)
        self.assertNotIn("OWNER_FIXTURE", output)

    def test_transport_membership_is_live_and_revocation_effective(self):
        self.assertTrue(self.bot._transport_allowed(self.member))
        self.store.change("remove", self.member.to_hex())
        self.assertFalse(self.bot._transport_allowed(self.member))

    def test_scoped_backend_never_receives_general_optin(self):
        with patch.object(bot_module, "AGENT_SCOPED_COMMAND", "/test/scoped"), \
                patch.object(bot_module.os.path, "isfile", return_value=True), \
                patch.object(bot_module.os, "access", return_value=True), \
                patch.object(bot_module, "_run_process_group", return_value=(0, '{"response":"ok"}', "", False)) as run:
            bot_module.run_command_backend_sync("task", admin_mode=True, scoped=True, request_id="task")
            self.assertEqual(run.call_args.args[0], ["/test/scoped"])
            self.assertNotIn("NOSTR_GENERAL_AGENT_ENABLED", run.call_args.kwargs["env"])
            self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", run.call_args.kwargs["env"])

    async def test_adding_member_via_chat_sends_initial_welcome_dm(self):
        new_user = ns.Keys.generate().public_key()
        with patch.object(bot_module, "AUTO_HELLO_ON_FIRST_START", True), \
                patch.object(self.bot, "maybe_send_initial_hello", new=AsyncMock(return_value=True)) as hello, \
                patch.object(self.bot, "_verify_totp_only", new=AsyncMock(return_value=(True, 100))):
            await self.bot.handle_command(
                self.owner, f"users add {new_user.to_bech32()} operator", "nip17", "add-1"
            )
            await self.bot.handle_command(self.owner, "123456", "nip17", "add-2")
            hello.assert_awaited_once_with(new_user.to_hex())

    async def test_startup_greets_each_member_once_without_spam(self):
        from types import SimpleNamespace
        with patch.object(self.bot, "_deliver_hello_dm", new=AsyncMock(side_effect=lambda message=None, *, target_hex=None: (self.bot.mark_initial_hello_sent(target_hex), True)[1])) as deliver:
            fake_relay = SimpleNamespace(status=lambda: "CONNECTED")
            self.bot.client.relays = AsyncMock(return_value={"wss://relay.example": fake_relay})
            first = await self.bot.maybe_send_initial_hello_to_members()
            second = await self.bot.maybe_send_initial_hello_to_members()
            self.assertEqual(first, 2)
            self.assertEqual(second, 0)
            greeted = {call.kwargs["target_hex"] for call in deliver.await_args_list}
            self.assertEqual(greeted, {self.member.to_hex(), self.chat.to_hex()})


if __name__ == "__main__":
    unittest.main()
