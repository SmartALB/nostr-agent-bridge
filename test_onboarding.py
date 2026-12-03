# SPDX-License-Identifier: AGPL-3.0-only
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nostr_sdk as ns

import init_bridge
import nostr_bot
import totp_util


class FakeBotClient:
    def __init__(
        self,
        *,
        send_success: list[str] | None = None,
        relay_status: str = "CONNECTED",
    ) -> None:
        self.added_relays: list[str] = []
        self.sent_events: list[ns.Event] = []
        self.connected = False
        self.shut_down = False
        self._send_success = ["wss://nos.lol"] if send_success is None else send_success
        self._relay_status = relay_status

    async def add_relay(self, url: ns.RelayUrl) -> None:
        self.added_relays.append(str(url))

    async def connect(self, _timeout: object = None) -> None:
        self.connected = True

    async def relays(self) -> dict[str, object]:
        return {
            url: SimpleNamespace(status=lambda s=self._relay_status: s)
            for url in self.added_relays
        }

    async def send_event(self, event: ns.Event, ok_timeout: object = None) -> object:
        self.sent_events.append(event)
        return SimpleNamespace(success=self._send_success, failed={})

    async def shutdown(self) -> None:
        self.shut_down = True


class BridgeOnboardingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.bot_keys = ns.Keys.generate()
        self.owner_keys = ns.Keys.generate()
        self.stranger_keys = ns.Keys.generate()
        db_path = Path(self.tmpdir.name) / "idempotency.sqlite3"
        state_path = Path(self.tmpdir.name) / "state.json"
        self.patchers = [
            patch.object(nostr_bot, "IDEMPOTENCY_DB_FILE", db_path),
            patch.object(nostr_bot, "BOT_STATE_FILE", state_path),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def _make_bot(
        self,
        *,
        send_success: list[str] | None = None,
        relay_status: str = "CONNECTED",
        bot_keys: ns.Keys | None = None,
    ) -> tuple[nostr_bot.NostrAgentBridge, FakeBotClient]:
        owner_hex = self.owner_keys.public_key().to_hex()
        bot = nostr_bot.NostrAgentBridge(
            keys=bot_keys or self.bot_keys,
            allowed_pubkeys={owner_hex},
            relays=["wss://nos.lol", "wss://relay.damus.io"],
            bot_name="Test Bridge",
            owner_pubkey=owner_hex,
        )
        fake_client = FakeBotClient(send_success=send_success, relay_status=relay_status)
        bot.client = fake_client  # type: ignore[assignment]
        return bot, fake_client

    async def test_publish_dm_relays_only_sends_kind_10050(self) -> None:
        bot, fake_client = self._make_bot()
        await bot.publish_profile_and_relays(publish_profile=False, publish_dm_relays=True)
        kinds = [ev.kind().as_u16() for ev in fake_client.sent_events]
        self.assertEqual(kinds, [10050])

    async def test_publish_profile_sends_kind_0_10002_and_10050(self) -> None:
        bot, fake_client = self._make_bot()
        await bot.publish_profile_and_relays(publish_profile=True, publish_dm_relays=False)
        kinds = [ev.kind().as_u16() for ev in fake_client.sent_events]
        self.assertEqual(kinds, [0, 10002, 10050])

    async def test_publish_disabled_sends_nothing(self) -> None:
        bot, fake_client = self._make_bot()
        await bot.publish_profile_and_relays(publish_profile=False, publish_dm_relays=False)
        self.assertEqual(fake_client.sent_events, [])

    async def test_send_hello_to_owner_delivers_nip17_and_shuts_down(self) -> None:
        bot, fake_client = self._make_bot(send_success=["wss://nos.lol"])
        with (
            patch.object(nostr_bot, "PUBLISH_NOSTR_PROFILE", False),
            patch.object(nostr_bot, "PUBLISH_DM_RELAYS", True),
        ):
            delivered = await bot.send_hello_to_owner("Hello owner!")
        self.assertTrue(delivered)
        self.assertTrue(fake_client.connected)
        self.assertTrue(fake_client.shut_down)
        kinds = [ev.kind().as_u16() for ev in fake_client.sent_events]
        self.assertEqual(kinds, [10050, 1059])
        unwrapped = ns.UnwrappedGift.from_gift_wrap(self.owner_keys, fake_client.sent_events[1])
        self.assertEqual(unwrapped.sender().to_hex(), self.bot_keys.public_key().to_hex())
        self.assertEqual(unwrapped.rumor().content(), "Hello owner!")

    async def test_send_hello_returns_false_when_all_relays_fail(self) -> None:
        bot, fake_client = self._make_bot(send_success=[])
        with (
            patch.object(nostr_bot, "PUBLISH_NOSTR_PROFILE", False),
            patch.object(nostr_bot, "PUBLISH_DM_RELAYS", False),
        ):
            delivered = await bot.send_hello_to_owner()
        self.assertFalse(delivered)
        self.assertTrue(fake_client.shut_down)
        self.assertFalse(bot.has_sent_initial_hello())

    async def test_maybe_send_initial_hello_runs_once_per_pair_without_shutdown(self) -> None:
        bot, fake_client = self._make_bot(send_success=["wss://nos.lol"])
        fake_client.added_relays = ["wss://nos.lol"]

        first = await bot.maybe_send_initial_hello()
        second = await bot.maybe_send_initial_hello()

        self.assertTrue(first)
        self.assertFalse(second)
        self.assertFalse(fake_client.shut_down)
        self.assertEqual([ev.kind().as_u16() for ev in fake_client.sent_events], [1059])
        self.assertTrue(bot.has_sent_initial_hello())

        # A rotated bot keypair gets its own initial hello DM.
        rotated_bot, rotated_client = self._make_bot(
            send_success=["wss://nos.lol"],
            bot_keys=ns.Keys.generate(),
        )
        rotated_client.added_relays = ["wss://nos.lol"]
        self.assertTrue(await rotated_bot.maybe_send_initial_hello())
        self.assertEqual([ev.kind().as_u16() for ev in rotated_client.sent_events], [1059])

    async def test_maybe_send_initial_hello_skips_when_disconnected_and_retries_after_failure(self) -> None:
        bot_offline, offline_client = self._make_bot(
            send_success=["wss://nos.lol"],
            relay_status="DISCONNECTED",
        )
        offline_client.added_relays = ["wss://nos.lol"]
        self.assertFalse(await bot_offline.maybe_send_initial_hello())
        self.assertEqual(offline_client.sent_events, [])
        self.assertFalse(bot_offline.has_sent_initial_hello())

        bot_fail, fail_client = self._make_bot(send_success=[])
        fail_client.added_relays = ["wss://nos.lol"]
        self.assertFalse(await bot_fail.maybe_send_initial_hello())
        self.assertFalse(bot_fail.has_sent_initial_hello())

        # Next attempt succeeds once a relay acknowledges delivery.
        bot_ok, ok_client = self._make_bot(send_success=["wss://nos.lol"])
        ok_client.added_relays = ["wss://nos.lol"]
        self.assertTrue(await bot_ok.maybe_send_initial_hello())
        self.assertTrue(bot_ok.has_sent_initial_hello())

    async def test_post_subscribe_startup_publishes_relays_before_initial_hello(self) -> None:
        bot, fake_client = self._make_bot(send_success=["wss://nos.lol"])
        fake_client.added_relays = ["wss://nos.lol"]
        with (
            patch.object(nostr_bot, "PUBLISH_NOSTR_PROFILE", False),
            patch.object(nostr_bot, "PUBLISH_DM_RELAYS", True),
            patch.object(nostr_bot, "AUTO_HELLO_ON_FIRST_START", True),
        ):
            await bot._post_subscribe_startup()
        self.assertEqual([ev.kind().as_u16() for ev in fake_client.sent_events], [10050, 1059])

    async def test_post_subscribe_startup_respects_auto_hello_disabled(self) -> None:
        bot, fake_client = self._make_bot(send_success=["wss://nos.lol"])
        fake_client.added_relays = ["wss://nos.lol"]
        with (
            patch.object(nostr_bot, "PUBLISH_NOSTR_PROFILE", False),
            patch.object(nostr_bot, "PUBLISH_DM_RELAYS", True),
            patch.object(nostr_bot, "AUTO_HELLO_ON_FIRST_START", False),
        ):
            await bot._post_subscribe_startup()
        self.assertEqual([ev.kind().as_u16() for ev in fake_client.sent_events], [10050])

    async def test_send_notification_delivers_nip17_without_republishing_relays(self) -> None:
        bot, fake_client = self._make_bot(send_success=["wss://nos.lol"])
        delivered = await bot.send_notification_to_owner("Backup completed cleanly.")
        self.assertTrue(delivered)
        self.assertTrue(fake_client.shut_down)
        kinds = [ev.kind().as_u16() for ev in fake_client.sent_events]
        self.assertEqual(kinds, [1059])
        unwrapped = ns.UnwrappedGift.from_gift_wrap(self.owner_keys, fake_client.sent_events[0])
        self.assertEqual(unwrapped.rumor().content(), "Backup completed cleanly.")

    async def test_send_notification_rejects_empty_text(self) -> None:
        bot, fake_client = self._make_bot()
        delivered = await bot.send_notification_to_owner("   ")
        self.assertFalse(delivered)
        self.assertEqual(fake_client.sent_events, [])

    def test_unauthorized_sender_logging_is_rate_limited(self) -> None:
        bot, _ = self._make_bot()
        stranger_pk = self.stranger_keys.public_key()
        with patch.object(nostr_bot.time, "monotonic", side_effect=[100.0, 120.0, 161.0]):
            with self.assertLogs(nostr_bot.log, level="WARNING") as cm:
                bot._log_unauthorized_sender(stranger_pk, "nip17")
                bot._log_unauthorized_sender(stranger_pk, "nip17")
                bot._log_unauthorized_sender(stranger_pk, "nip17")
        self.assertEqual(len(cm.output), 2)
        self.assertIn("unauthorized pubkey", cm.output[0])
        self.assertIn(stranger_pk.to_bech32()[:16], cm.output[0])

    def test_process_event_logs_unauthorized_nip17_without_executing(self) -> None:
        bot, _ = self._make_bot()
        rumor = (
            ns.EventBuilder(ns.Kind(14), "secret-stranger-text")
            .tags([ns.Tag.public_key(self.bot_keys.public_key())])
            .finalize_unsigned(self.stranger_keys.public_key())
        )
        gw = ns.nip59_make_gift_wrap(self.stranger_keys, self.bot_keys.public_key(), rumor)
        with (
            patch.object(bot, "_spawn") as spawn_mock,
            self.assertLogs(nostr_bot.log, level="WARNING") as cm,
        ):
            bot.process_event(gw)
        spawn_mock.assert_not_called()
        self.assertEqual(len(cm.output), 1)
        self.assertNotIn("secret-stranger-text", cm.output[0])

    async def test_admin_lockout_persists_across_restart(self) -> None:
        bot, _ = self._make_bot()
        owner_pk = self.owner_keys.public_key()
        secret = totp_util.generate_base32_secret()
        with (
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": secret}, clear=False),
            patch.object(nostr_bot, "admin_backend_ready", return_value=True),
            patch.object(bot, "send_reply", new_callable=AsyncMock),
        ):
            for _ in range(nostr_bot.ADMIN_MAX_FAILS):
                ok = await bot._verify_and_run_admin(owner_pk, "000000", "restart service", "nip17")
                self.assertFalse(ok)
        self.assertGreater(bot._admin_lockout_until, 0.0)

        # Simulate a service restart using the same state file.
        restarted_bot, _ = self._make_bot()
        self.assertGreater(restarted_bot._admin_lockout_until, 0.0)
        with (
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": secret}, clear=False),
            patch.object(nostr_bot, "admin_backend_ready", return_value=True),
            patch.object(restarted_bot, "send_reply", new_callable=AsyncMock) as reply_mock,
        ):
            ok = await restarted_bot._verify_and_run_admin(owner_pk, "000000", "restart service", "nip17")
        self.assertFalse(ok)
        self.assertIn("temporarily locked", reply_mock.await_args.args[1])

    async def test_need_admin_is_not_queued_when_admin_mode_is_disabled(self) -> None:
        bot, _ = self._make_bot()
        owner_pk = self.owner_keys.public_key()
        with (
            patch.object(nostr_bot, "admin_backend_ready", return_value=False),
            patch.object(nostr_bot, "AGENT_BACKEND", "command"),
            patch.object(
                nostr_bot,
                "run_command_backend_sync",
                return_value=(
                    "Tools are disabled in safe mode.\n[[NEED_ADMIN: list hidden files]]",
                    None,
                    None,
                ),
            ),
            patch.object(bot, "send_reply", new_callable=AsyncMock) as reply_mock,
        ):
            await bot.handle_agent_prompt(owner_pk, "list hidden files", "nip17")
        self.assertEqual(bot._pending_admin, {})
        final_reply = reply_mock.await_args_list[-1].args[1]
        self.assertIn("Tools are disabled in safe mode.", final_reply)
        self.assertNotIn("2FA code", final_reply)
        self.assertNotIn("NEED_ADMIN", final_reply)


class TotpCliTests(unittest.TestCase):
    def test_generate_cli_defaults_to_30s_and_mentions_longer_periods(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = totp_util.main(["--generate", "--account", "owner"])
        self.assertEqual(rc, 0)
        out = stdout.getvalue()
        self.assertIn("NOSTR_ADMIN_TOTP_SECRET=", out)
        self.assertIn("NOSTR_ADMIN_TOTP_PERIOD=30", out)
        self.assertIn("OTPAUTH_URI=otpauth://totp/", out)
        self.assertIn("period=30", out)
        self.assertIn("KeePassXC", out)

    def test_generate_cli_supports_custom_period(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = totp_util.main(["--generate", "--period", "60", "--account", "owner"])
        self.assertEqual(rc, 0)
        out = stdout.getvalue()
        self.assertIn("NOSTR_ADMIN_TOTP_PERIOD=60", out)
        self.assertIn("period=60", out)
        self.assertIn("KeePassXC", out)


class InitBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.owner_npub = ns.Keys.generate().public_key().to_bech32()
        isatty_patch = patch("sys.stdin.isatty", return_value=False)
        isatty_patch.start()
        self.addCleanup(isatty_patch.stop)

    def test_init_claude_preset_writes_0600_config_and_never_prints_nsec(self) -> None:
        install_dir = self.root / "share"
        config_dir = self.root / "config"
        state_dir = self.root / "state"
        # Simulate an unconfigured env template created by install.sh
        config_dir.mkdir(parents=True)
        (config_dir / "env").write_text("NOSTR_BOT_NSEC=\n", encoding="utf-8")

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = init_bridge.main(
                [
                    "--owner",
                    self.owner_npub,
                    "--preset",
                    "claude",
                    "--claude-bin",
                    "/usr/local/bin/claude",
                    "--install-dir",
                    str(install_dir),
                    "--config-dir",
                    str(config_dir),
                    "--state-dir",
                    str(state_dir),
                ]
            )
        self.assertEqual(rc, 0)
        out = stdout.getvalue()
        self.assertIn("Bot npub", out)
        self.assertNotIn("nsec1", out)

        env_path = config_dir / "env"
        routing_path = config_dir / "model-routing.json"
        self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(routing_path.stat().st_mode), 0o600)

        env_text = env_path.read_text(encoding="utf-8")
        self.assertIn(f"NOSTR_OWNER_PUBKEY={self.owner_npub}", env_text)
        self.assertIn("NOSTR_PUBLISH_DM_RELAYS=1", env_text)
        self.assertIn("NOSTR_AUTO_HELLO_ON_FIRST_START=1", env_text)
        self.assertIn("NOSTR_PUBLISH_PROFILE=0", env_text)
        self.assertIn(f"{install_dir}/examples/claude_backend.py --claude-bin /usr/local/bin/claude", env_text)

        routing = json.loads(routing_path.read_text(encoding="utf-8"))
        self.assertEqual(routing["models"]["fast"]["id"], "haiku")
        self.assertEqual(routing["models"]["medium"]["id"], "sonnet")
        self.assertEqual(routing["models"]["high"]["id"], "opus")

    def test_init_refuses_to_overwrite_configured_env_without_force(self) -> None:
        config_dir = self.root / "config"
        install_dir = self.root / "share"
        state_dir = self.root / "state"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            first_rc = init_bridge.main(
                [
                    "--owner",
                    self.owner_npub,
                    "--preset",
                    "echo",
                    "--install-dir",
                    str(install_dir),
                    "--config-dir",
                    str(config_dir),
                    "--state-dir",
                    str(state_dir),
                ]
            )
        self.assertEqual(first_rc, 0)
        original_env = (config_dir / "env").read_text(encoding="utf-8")

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            second_rc = init_bridge.main(
                [
                    "--owner",
                    self.owner_npub,
                    "--preset",
                    "echo",
                    "--install-dir",
                    str(install_dir),
                    "--config-dir",
                    str(config_dir),
                    "--state-dir",
                    str(state_dir),
                ]
            )
        self.assertEqual(second_rc, 1)
        self.assertEqual((config_dir / "env").read_text(encoding="utf-8"), original_env)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            forced_rc = init_bridge.main(
                [
                    "--owner",
                    self.owner_npub,
                    "--preset",
                    "echo",
                    "--install-dir",
                    str(install_dir),
                    "--config-dir",
                    str(config_dir),
                    "--state-dir",
                    str(state_dir),
                    "--force",
                ]
            )
        self.assertEqual(forced_rc, 0)
        self.assertNotEqual((config_dir / "env").read_text(encoding="utf-8"), original_env)

    def test_init_safe_plus_admin_ro_configures_totp_and_readonly_wrapper(self) -> None:
        install_dir = self.root / "share"
        config_dir = self.root / "config"
        state_dir = self.root / "state"
        allowed_dir = self.root / "docs"
        allowed_dir.mkdir(parents=True)

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = init_bridge.main(
                [
                    "--owner",
                    self.owner_npub,
                    "--preset",
                    "claude",
                    "--mode",
                    "safe+admin-ro",
                    "--admin-dir",
                    str(allowed_dir),
                    "--totp-period",
                    "60",
                    "--claude-bin",
                    "/usr/local/bin/claude",
                    "--install-dir",
                    str(install_dir),
                    "--config-dir",
                    str(config_dir),
                    "--state-dir",
                    str(state_dir),
                ]
            )
        self.assertEqual(rc, 0)
        out = stdout.getvalue()
        self.assertIn("otpauth://totp/", out)
        self.assertIn("period=60", out)
        self.assertNotIn("nsec1", out)

        env_text = (config_dir / "env").read_text(encoding="utf-8")
        self.assertIn("NOSTR_ENABLE_ADMIN=1", env_text)
        self.assertIn("NOSTR_ADMIN_TOTP_PERIOD=60", env_text)
        self.assertIn(
            f"AGENT_ADMIN_COMMAND={install_dir}/examples/claude_admin_readonly_backend.py "
            f"--allow-dir {allowed_dir.resolve()} --claude-bin /usr/local/bin/claude",
            env_text,
        )


if __name__ == "__main__":
    unittest.main()
