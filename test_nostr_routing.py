#!/usr/bin/env python3
"""Unit tests for the Nostr assistant model router."""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import nostr_bot
from nostr_bot import (
    IdempotencyStore,
    classify_model_error,
    fallback_candidates,
    load_routing_config,
    model_cooldown_seconds,
    order_available_candidates,
    select_preset,
    select_preset_with_reason,
    stable_request_id,
)


class RoutingTests(unittest.TestCase):
    def route(self, prompt: str, *, admin: bool = False) -> str:
        return select_preset(prompt, admin_mode=admin, now=1_000.0)

    def test_simple_question_uses_fast_route(self) -> None:
        self.assertEqual(self.route("Wie spät ist es?"), "fast")
        self.assertEqual(self.route("Warum ist der Himmel blau?"), "fast")
        long_general = (
            "Erkläre mir bitte in verständlichen Worten, weshalb Menschen unterschiedliche "
            "Musikrichtungen bevorzugen und welche Rolle persönliche Erinnerungen, Kultur "
            "und Gewohnheiten dabei spielen. Gehe außerdem darauf ein, warum sich der eigene "
            "Geschmack im Laufe eines Lebens verändern kann."
        )
        self.assertGreater(len(long_general), 180)
        self.assertEqual(self.route(long_general), "fast")

    def test_writing_uses_fast_route(self) -> None:
        self.assertEqual(self.route("Formuliere diese Nachricht freundlicher"), "fast")

    def test_technical_work_uses_balanced_route(self) -> None:
        self.assertEqual(self.route("Analysiere den systemd-Fehler"), "medium")
        self.assertEqual(self.route("Analysiere den Status meines Servers"), "medium")
        self.assertEqual(self.route("Warum hat mein Docker-Container ein Problem?"), "medium")

    def test_deep_work_uses_deep_route(self) -> None:
        self.assertEqual(self.route("Entwirf eine sichere Backup-Architektur"), "high")
        self.assertEqual(self.route("Führe ein Security-Audit durch"), "high")

    def test_admin_deep_work_still_uses_deep_route(self) -> None:
        self.assertEqual(self.route("Entwirf eine sichere Firewall-Architektur", admin=True), "high")
        self.assertEqual(self.route("Prüfe, ob diese Konfiguration sicher ist", admin=True), "high")
        self.assertEqual(self.route("Starte den Docker-Service neu", admin=True), "medium")

    def test_everyday_sicher_does_not_force_deep_routing(self) -> None:
        self.assertEqual(self.route("Bist du sicher?"), "fast")
        self.assertEqual(self.route("Das ist sicher richtig."), "fast")
        self.assertEqual(self.route("Sichere bitte die Datei."), "fast")

    def test_sticky_followup_uses_last_successful_model(self) -> None:
        preset, reason = select_preset_with_reason(
            "Ja, mach das",
            admin_mode=False,
            last_auto_preset="fallback_b",
            last_auto_ts=950.0,
            now=1_000.0,
        )
        self.assertEqual((preset, reason), ("fallback_b", "sticky_followup"))

    def test_expired_sticky_falls_back_to_fast_route(self) -> None:
        preset, reason = select_preset_with_reason(
            "Ja",
            admin_mode=False,
            last_auto_preset="fallback_b",
            last_auto_ts=1.0,
            now=1_000.0,
        )
        self.assertEqual((preset, reason), ("fast", "simple_default"))

    def test_inline_override_wins(self) -> None:
        preset, reason = select_preset_with_reason(
            "Wie spät ist es?",
            admin_mode=False,
            override_preset="high",
            now=1_000.0,
        )
        self.assertEqual((preset, reason), ("high", "inline_override"))


class FallbackTests(unittest.TestCase):
    def test_fallback_order(self) -> None:
        self.assertEqual(
            fallback_candidates("fallback_a"), ["fallback_a", "medium", "fallback_b"]
        )
        self.assertEqual(
            fallback_candidates("medium"), ["medium", "fallback_a", "fallback_b"]
        )
        self.assertEqual(
            fallback_candidates("high"), ["high", "fallback_b", "fallback_a"]
        )
        self.assertEqual(
            fallback_candidates("fallback_b"), ["fallback_b", "high", "fallback_a"]
        )
        self.assertEqual(
            fallback_candidates("fast"),
            ["fast", "fallback_a", "medium", "fallback_b"],
        )

    def test_error_classification(self) -> None:
        self.assertEqual(classify_model_error(None), "none")
        self.assertEqual(classify_model_error("HTTP 429 rate limit reached"), "quota")
        self.assertEqual(classify_model_error("resource_exhausted"), "quota")
        self.assertEqual(classify_model_error("Zeitüberschreitung nach 180s"), "transient")
        self.assertEqual(classify_model_error("Timeout"), "transient")
        self.assertEqual(classify_model_error("TimeoutError"), "transient")
        self.assertEqual(classify_model_error("ETIMEDOUT"), "transient")
        self.assertEqual(classify_model_error("request exceeded deadline"), "transient")
        self.assertEqual(classify_model_error("503 Service Unavailable"), "transient")
        self.assertEqual(classify_model_error("connection reset by peer"), "transient")
        self.assertEqual(
            classify_model_error("permission that headless mode cannot prompt for"),
            "permission",
        )
        self.assertEqual(classify_model_error("conversation not found"), "conversation")
        self.assertEqual(classify_model_error("invalid model identifier"), "fatal")
        self.assertEqual(classify_model_error("context length limit reached"), "fatal")
        self.assertEqual(classify_model_error("all authentication methods exhausted"), "fatal")
        self.assertEqual(classify_model_error("TLS certificate verification failed"), "fatal")
        self.assertEqual(classify_model_error("permission denied by remote provider"), "fatal")

    def test_retry_after_controls_cooldown(self) -> None:
        self.assertEqual(model_cooldown_seconds("quota", "429 Retry-After: 90"), 90)
        self.assertEqual(model_cooldown_seconds("transient", "503 retry after 1"), 30)
        self.assertEqual(model_cooldown_seconds("quota", "Retry-After: 999999"), 86_400)

    def test_cooldown_candidates_are_really_skipped(self) -> None:
        available, skipped = order_available_candidates(
            "fallback_a",
            {"example-fallback-a": 2_000.0},
            {"example-balanced": 2_000.0},
        )
        self.assertEqual(available, ["fallback_b"])
        self.assertEqual(skipped, ["fallback_a", "medium"])

    def test_all_candidates_can_be_in_cooldown(self) -> None:
        available, skipped = order_available_candidates(
            "fallback_a",
            {
                "example-fallback-a": 2_000.0,
                "example-fallback-b": 2_000.0,
            },
            {"example-balanced": 2_000.0},
        )
        self.assertEqual(available, [])
        self.assertEqual(skipped, ["fallback_a", "medium", "fallback_b"])


class ConfigurationTests(unittest.TestCase):
    def test_checked_in_routing_configuration(self) -> None:
        config = load_routing_config(Path(__file__).with_name("model_routing.json"))
        self.assertEqual(config["routes"]["simple"], "fast")
        self.assertEqual(config["routes"]["technical"], "medium")
        self.assertEqual(config["routes"]["deep"], "high")
        self.assertFalse(config["retry_policy"]["transient_fallback"])

    def test_invalid_configuration_is_rejected(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "routing.json"
            path.write_text('{"schema_version": 1, "routes": {}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_routing_config(path)

    def test_transient_fallback_cannot_be_enabled(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "routing.json"
            config = nostr_bot.json.loads(
                Path(__file__).with_name("model_routing.json").read_text(encoding="utf-8")
            )
            config["retry_policy"]["transient_fallback"] = True
            path.write_text(nostr_bot.json.dumps(config), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_routing_config(path)


class IdempotencyTests(unittest.TestCase):
    def test_reservation_survives_store_restart(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "idempotency.sqlite3"
            first = IdempotencyStore(path)
            self.assertTrue(first.reserve("request-1", "nip17"))
            first.finish("request-1", "completed")
            second = IdempotencyStore(path)
            self.assertFalse(second.reserve("request-1", "nip17"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_request_id_does_not_contain_message_text(self) -> None:
        request_id = stable_request_id("nip17:secret message")
        self.assertTrue(request_id.startswith("nostr-"))
        self.assertNotIn("secret", request_id)
        self.assertEqual(request_id, stable_request_id("nip17:secret message"))


class OrchestrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.state_file = Path(self.tempdir.name) / "state.json"
        self.bot = object.__new__(nostr_bot.NostrAgentBridge)
        self.sender = _FakeSender("a" * 64)
        self.bot.owner_pubkey = self.sender.to_hex()
        self.bot._agent_lock = nostr_bot.asyncio.Lock()
        self.bot._pending_admin = {}
        self.bot._approval_profile = nostr_bot.admin_approval_profile()
        self.bot._admin_fails = nostr_bot.deque()
        self.bot._admin_lockout_until = 0.0
        self.bot.send_reply = AsyncMock()

    def state(self, data: dict | None = None) -> None:
        self.state_file.write_text(
            nostr_bot.json.dumps(data or {}, indent=2) + "\n",
            encoding="utf-8",
        )

    async def test_admin_timeout_is_never_retried(self) -> None:
        self.state({})
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("", None, "Zeitüberschreitung nach 180s."),
            ) as run,
        ):
            await self.bot.handle_agent_prompt(
                self.sender,
                "Starte den Docker-Service neu",
                "nip17",
                admin_mode=True,
            )
        self.assertEqual(run.call_count, 1)
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIn("example-balanced", saved["transient_models"])

    async def test_fatal_error_with_conversation_is_not_retried(self) -> None:
        self.state(
            {"agent_users": {"a" * 64: {"conversation_id": "old-conversation"}}}
        )
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("", "old-conversation", "invalid model identifier"),
            ) as run,
        ):
            await self.bot.handle_agent_prompt(self.sender, "Hallo", "nip17")
        self.assertEqual(run.call_count, 1)

    async def test_conversation_error_retries_once_without_conversation(self) -> None:
        self.state(
            {"agent_users": {"a" * 64: {"conversation_id": "old-conversation"}}}
        )
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                side_effect=[
                    ("", "old-conversation", "conversation not found"),
                    ("Erfolg", "new-conversation", None),
                ],
            ) as run,
        ):
            await self.bot.handle_agent_prompt(self.sender, "Hallo", "nip17")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[1], None)

    async def test_conversation_ids_are_strictly_separated_by_sender(self) -> None:
        sender_b = _FakeSender("b" * 64)
        self.state(
            {
                "agent_users": {
                    "a" * 64: {"conversation_id": "conversation-a"},
                    "b" * 64: {"conversation_id": "conversation-b"},
                }
            }
        )
        with (
            patch.object(self.bot, "_member", return_value={"role": "chat", "revision": "test", "enrolled": False}),
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                side_effect=[
                    ("Antwort A", "conversation-a-next", None),
                    ("Antwort B", "conversation-b-next", None),
                ],
            ) as run,
        ):
            await self.bot.handle_agent_prompt(self.sender, "Frage A", "nip17")
            await self.bot.handle_agent_prompt(sender_b, "Frage B", "nip17")
        self.assertEqual(run.call_args_list[0].args[1], "conversation-a")
        self.assertEqual(run.call_args_list[1].args[1], "conversation-b")
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["agent_users"]["a" * 64]["conversation_id"],
            "conversation-a-next",
        )
        self.assertEqual(
            saved["agent_users"]["b" * 64]["conversation_id"],
            "conversation-b-next",
        )

    async def test_model_mode_and_reset_affect_only_current_sender(self) -> None:
        sender_b = _FakeSender("b" * 64)
        self.state(
            {
                "agent_users": {
                    "a" * 64: {
                        "conversation_id": "conversation-a",
                        "model_mode": "auto",
                    },
                    "b" * 64: {
                        "conversation_id": "conversation-b",
                        "model_mode": "fallback_a",
                    },
                }
            }
        )
        with patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file):
            await self.bot.handle_command(self.sender, "model high", "nip17")
            await self.bot.handle_command(self.sender, "new", "nip17")
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["agent_users"]["a" * 64]["model_mode"], "high")
        self.assertEqual(saved["agent_users"]["a" * 64]["conversation_id"], "")
        self.assertEqual(saved["agent_users"]["b" * 64]["model_mode"], "fallback_a")
        self.assertEqual(
            saved["agent_users"]["b" * 64]["conversation_id"], "conversation-b"
        )

    def test_legacy_shared_state_is_migrated_only_to_owner(self) -> None:
        self.state(
            {
                "agy_conversation_id": "owner-old-conversation",
                "agy_model_mode": "high",
            }
        )
        with patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file):
            changed = nostr_bot.migrate_legacy_ai_state("a" * 64)
        self.assertTrue(changed)
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertNotIn("agy_conversation_id", saved)
        self.assertNotIn("agy_model_mode", saved)
        self.assertEqual(
            saved["agent_users"]["a" * 64]["conversation_id"],
            "owner-old-conversation",
        )
        self.assertNotIn("b" * 64, saved["agent_users"])

    def test_legacy_backend_user_map_is_renamed(self) -> None:
        self.state(
            {
                "agy_users": {
                    "a" * 64: {
                        "conversation_id": "legacy-conversation",
                        "model_mode": "high",
                    }
                }
            }
        )
        with patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file):
            changed = nostr_bot.migrate_legacy_ai_state("a" * 64)
        self.assertTrue(changed)
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertNotIn("agy_users", saved)
        self.assertEqual(
            saved["agent_users"]["a" * 64]["conversation_id"],
            "legacy-conversation",
        )

    def test_legacy_and_generic_user_maps_are_merged(self) -> None:
        self.state(
            {
                "agy_users": {
                    "a" * 64: {
                        "conversation_id": "legacy-a",
                        "model_mode": "medium",
                    },
                    "b" * 64: {"conversation_id": "legacy-b"},
                },
                "agent_users": {
                    "a" * 64: {"conversation_id": "generic-a"},
                    "c" * 64: {"conversation_id": "generic-c"},
                },
            }
        )
        with patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file):
            changed = nostr_bot.migrate_legacy_ai_state("a" * 64)
        self.assertTrue(changed)
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        users = saved["agent_users"]
        self.assertNotIn("agy_users", saved)
        self.assertEqual(users["a" * 64]["conversation_id"], "generic-a")
        self.assertEqual(users["a" * 64]["model_mode"], "medium")
        self.assertEqual(users["b" * 64]["conversation_id"], "legacy-b")
        self.assertEqual(users["c" * 64]["conversation_id"], "generic-c")

    async def test_quota_fallback_saves_successful_model_for_sticky(self) -> None:
        self.state({})
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                side_effect=[
                    ("", None, "HTTP 429 rate limit reached"),
                    ("Erfolg", "new-conversation", None),
                ],
            ) as run,
        ):
            await self.bot.handle_agent_prompt(self.sender, "Hallo", "nip17")
        self.assertEqual(run.call_count, 2)
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        user = saved["agent_users"]["a" * 64]
        self.assertEqual(user["auto_last_requested_preset"], "fast")
        self.assertEqual(user["auto_last_used_preset"], "fallback_a")
        self.assertEqual(user["auto_last_preset"], "fallback_a")

    async def test_transient_failure_is_not_retried_due_to_uncertain_side_effects(self) -> None:
        self.state({})
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(
                nostr_bot,
                "run_agent_sync",
                return_value=("", None, "503 Service Unavailable"),
            ) as run,
        ):
            await self.bot.handle_agent_prompt(
                self.sender,
                "Erstelle einen Kalendereintrag",
                "nip17",
                request_id="request-at-most-once",
            )
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["request_id"], "request-at-most-once")
        saved = nostr_bot.json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIn("example-balanced", saved["transient_models"])

    async def test_all_candidates_in_cooldown_makes_no_model_call(self) -> None:
        future = nostr_bot.time.time() + 600
        self.state(
            {
                "exhausted_models": {
                    "example-fast": future,
                    "example-fallback-a": future,
                    "example-fallback-b": future,
                },
                "transient_models": {"example-balanced": future},
            }
        )
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(nostr_bot, "run_agent_sync") as run,
        ):
            await self.bot.handle_agent_prompt(self.sender, "Hallo", "nip17")
        run.assert_not_called()

    async def test_standalone_totp_without_pending_is_never_sent_to_model(self) -> None:
        sender = _FakeSender("a" * 64)
        self.bot.handle_agent_prompt = AsyncMock()
        await self.bot.handle_command(
            sender,
            "123456",
            "nip17",
            request_id="request-totp",
        )
        self.bot.handle_agent_prompt.assert_not_called()
        self.bot.send_reply.assert_awaited()

    async def test_device_like_text_is_forwarded_to_agent_backend(self) -> None:
        self.bot.handle_agent_prompt = AsyncMock()
        for text in ("status", "radio example", "localsend status", "wake"):
            await self.bot.handle_command(
                self.sender,
                text,
                "nip17",
                request_id=f"request-{text.split()[0]}",
            )
        self.assertEqual(self.bot.handle_agent_prompt.await_count, 4)

    async def test_invalid_inline_totp_is_never_logged_as_prompt_or_sent_to_model(self) -> None:
        sender = _FakeSender("a" * 64)
        self.bot.handle_agent_prompt = AsyncMock()
        self.state({})
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(nostr_bot, "verify_totp", return_value=(False, -1)),
        ):
            await self.bot.handle_command(
                sender,
                "Starte den Dienst 123456",
                "nip17",
                request_id="request-inline-totp",
            )
        self.bot.handle_agent_prompt.assert_not_called()
        self.bot.send_reply.assert_awaited()

    async def test_pending_admin_is_bound_to_sender(self) -> None:
        sender_a = _FakeSender("a" * 64)
        sender_b = _FakeSender("b" * 64)
        self.state({})
        with patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file):
            self.bot._set_pending_admin("Admin-Auftrag", sender_a, "nip17", "request-a")
            await self.bot.handle_command(
                sender_b,
                "123456",
                "nip17",
                request_id="request-b",
            )
        self.assertIn(sender_a.to_hex(), self.bot._pending_admin)
        self.assertNotIn(sender_b.to_hex(), self.bot._pending_admin)

    def test_pending_admin_survives_restart(self) -> None:
        sender = _FakeSender("a" * 64)
        self.state({})
        with patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file):
            self.bot._set_pending_admin("Admin-Auftrag", sender, "nip17", "request-a")
            restored = object.__new__(nostr_bot.NostrAgentBridge)
            restored.owner_pubkey = sender.to_hex()
            restored._pending_admin = {}
            restored._approval_profile = nostr_bot.admin_approval_profile()
            restored._restore_pending_admin()
        pending = restored._pending_admin[sender.to_hex()]
        self.assertEqual(pending[0], "Admin-Auftrag")
        self.assertEqual(pending[2], "request-a")

    def test_pending_admin_is_restricted_to_owner(self) -> None:
        sender_a = _FakeSender("a" * 64)
        sender_b = _FakeSender("b" * 64)
        self.state({})
        with patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file):
            self.bot._set_pending_admin("Auftrag A", sender_a, "nip17", "request-a")
            with self.assertRaises(PermissionError):
                self.bot._set_pending_admin("Auftrag B", sender_b, "nip17", "request-b")
        self.assertEqual(len(self.bot._pending_admin), 1)
        self.assertEqual(self.bot._pending_admin[sender_a.to_hex()][0], "Auftrag A")

    def test_totp_consumption_and_pending_removal_use_one_state_write(self) -> None:
        sender = _FakeSender("a" * 64)
        self.state({})
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(
                nostr_bot,
                "save_bot_state",
                wraps=nostr_bot.save_bot_state,
            ) as save,
        ):
            self.bot._set_pending_admin("Admin-Auftrag", sender, "nip17", "request-a")
            save.reset_mock()
            self.bot._consume_totp_step(sender.to_hex(), 123)
        save.assert_called_once()
        update = save.call_args.args[0]
        self.assertEqual(update["last_used_totp_step"], 123)
        self.assertNotIn(sender.to_hex(), update["pending_admin"])

    async def test_keychat_control_message_is_ignored_without_clearing_pending_admin(self) -> None:
        sender = _FakeSender("a" * 64)
        self.state({})
        self.assertTrue(
            nostr_bot.is_keychat_control_message(
                '{"c":"signal","type":45,"msg":"My receiving relays are:\\nwss://nos.lol"}'
            )
        )
        self.assertTrue(
            nostr_bot.is_keychat_control_message(
                '{"c":"signal","type":101,"msg":"Reset signal session"}'
            )
        )
        self.assertFalse(nostr_bot.is_keychat_control_message("hallo?"))
        self.assertFalse(nostr_bot.is_keychat_control_message('{"c":"other","type":45}'))

        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(self.bot, "handle_agent_prompt", new=AsyncMock()) as agent_mock,
        ):
            self.bot._set_pending_admin("Admin-Auftrag", sender, "nip17", "request-a")
            await self.bot.handle_command(
                sender,
                '{"c":"signal","type":45,"msg":"My receiving relays are:\\nwss://nos.lol"}',
                "nip17",
                request_id="req-kc-1",
            )
        agent_mock.assert_not_awaited()
        self.bot.send_reply.assert_not_awaited()
        self.assertIn(sender.to_hex(), self.bot._pending_admin)


class _FakeSender:
    def __init__(self, hex_value: str) -> None:
        self.hex_value = hex_value

    def to_hex(self) -> str:
        return self.hex_value

    def to_bech32(self) -> str:
        return "npub1testsender"


class QuickWinsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = TemporaryDirectory()
        self.state_file = Path(self.tmpdir.name) / "state.json"
        self.state_file.write_text("{}", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_chunk_text_single_and_numbered_multi_chunks(self) -> None:
        self.assertEqual(nostr_bot.chunk_text("hello", limit=50), ["hello"])
        self.assertEqual(nostr_bot.chunk_text("   ", limit=50), ["(Empty response)"])

        long_text = " ".join(f"word{i}" for i in range(40))
        chunks = nostr_bot.chunk_text(long_text, limit=60)
        self.assertGreater(len(chunks), 1)
        total = len(chunks)
        for idx, chunk in enumerate(chunks, 1):
            self.assertLessEqual(len(chunk), 60)
            self.assertTrue(chunk.startswith(f"[{idx}/{total}]\n"), chunk)

        unnumbered = nostr_bot.chunk_text(long_text, limit=60, numbered=False)
        self.assertFalse(unnumbered[0].startswith("[1/"))

    async def test_send_reply_retries_and_preserves_event_identity(self) -> None:
        bot = nostr_bot.NostrAgentBridge.__new__(nostr_bot.NostrAgentBridge)
        bot.keys = nostr_bot.ns.Keys.generate()
        bot.bot_pk = bot.keys.public_key()
        recipient = nostr_bot.ns.Keys.generate().public_key()

        class _SendOut:
            def __init__(self, success: list[str]) -> None:
                self.success = success

        seen_events: list[object] = []

        async def flaky_send(event, ok_timeout=None):
            seen_events.append(event)
            if len(seen_events) == 1:
                return _SendOut([])
            if len(seen_events) == 2:
                raise RuntimeError("transient relay drop")
            return _SendOut(["wss://nos.lol"])

        bot.client = MagicMock()
        bot.client.send_event = AsyncMock(side_effect=flaky_send)

        with (
            patch.object(nostr_bot, "SEND_REPLY_MAX_ATTEMPTS", 3),
            patch.object(nostr_bot, "SEND_REPLY_RETRY_DELAYS", (0.0, 0.0)),
            patch.object(nostr_bot, "SEND_REPLY_CHUNK_DELAY_SECONDS", 0.0),
        ):
            await bot.send_reply(recipient, "short reply", "nip17")

        self.assertEqual(len(seen_events), 3)
        # Same wrapped event reused across retries to avoid duplicate rumors.
        self.assertIs(seen_events[0], seen_events[1])
        self.assertIs(seen_events[1], seen_events[2])

    async def test_send_reply_stops_cleanly_after_max_attempts(self) -> None:
        bot = nostr_bot.NostrAgentBridge.__new__(nostr_bot.NostrAgentBridge)
        bot.keys = nostr_bot.ns.Keys.generate()
        bot.bot_pk = bot.keys.public_key()
        recipient = nostr_bot.ns.Keys.generate().public_key()

        class _SendOut:
            success: list[str] = []

        bot.client = MagicMock()
        bot.client.send_event = AsyncMock(return_value=_SendOut())

        with (
            patch.object(nostr_bot, "SEND_REPLY_MAX_ATTEMPTS", 2),
            patch.object(nostr_bot, "SEND_REPLY_RETRY_DELAYS", (0.0,)),
            patch.object(nostr_bot, "SEND_REPLY_CHUNK_DELAY_SECONDS", 0.0),
        ):
            await bot.send_reply(recipient, "will fail", "nip17")

        self.assertEqual(bot.client.send_event.await_count, 2)

    async def test_owner_status_command_reports_health_and_cooldowns(self) -> None:
        owner = _FakeSender("a" * 64)
        bot = nostr_bot.NostrAgentBridge.__new__(nostr_bot.NostrAgentBridge)
        bot.bot_name = "Test Bridge"
        bot.owner_pubkey = owner.to_hex()
        bot.started_at = int(time.time()) - 3725
        bot.relays = ["wss://nos.lol", "wss://relay.damus.io"]
        bot.plugins = (
            nostr_bot.PluginSpec(
                name="bitaxe",
                triggers=("!bitaxe",),
                command=("/bin/true",),
            ),
        )
        bot.plugin_triggers = {}
        bot._pending_admin = {owner.to_hex(): ("task", time.time() + 60, "req-1", "nip17")}
        bot._pending_plugin = {}
        bot._pending_plugin_mgmt = {}
        bot._pending_member = {}
        bot._refresh_plugins = MagicMock()
        bot.send_reply = AsyncMock()

        class _Relay:
            def __init__(self, status: str) -> None:
                self._status = status

            def status(self) -> str:
                return self._status

        bot.client = MagicMock()
        bot.client.relays = AsyncMock(
            return_value={
                "wss://nos.lol": _Relay("RelayStatus.CONNECTED"),
                "wss://relay.damus.io": _Relay("RelayStatus.DISCONNECTED"),
            }
        )

        future_ts = time.time() + 1800
        self.state_file.write_text(
            json.dumps(
                {
                    "exhausted_models": {"example-fast": future_ts},
                    "senders": {owner.to_hex(): {"model_mode": "auto"}},
                }
            ),
            encoding="utf-8",
        )
        fake_store = MagicMock()
        fake_store.list_public.return_value = [{"key": "b" * 64, "role": "chat"}]

        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(bot, "_user_store", return_value=fake_store),
        ):
            await bot.handle_command(owner, "/status", "nip17", request_id="req-status")

        bot.send_reply.assert_awaited_once()
        reply = bot.send_reply.await_args.args[1]
        self.assertIn("Test Bridge", reply)
        self.assertIn("1/2", reply)
        self.assertIn("wss://relay.damus.io", reply)
        self.assertIn("example-fast", reply)
        self.assertIn("bitaxe", reply)
        self.assertIn("1", reply)

    async def test_per_sender_lock_allows_parallel_senders_and_serializes_same_sender(self) -> None:
        sender_a = _FakeSender("a" * 64)
        sender_b = _FakeSender("b" * 64)
        bot = nostr_bot.NostrAgentBridge.__new__(nostr_bot.NostrAgentBridge)
        bot.owner_pubkey = sender_a.to_hex()
        bot._sender_locks = {}
        bot._agent_semaphore = nostr_bot.asyncio.Semaphore(2)
        bot.send_reply = AsyncMock()
        bot._member = MagicMock(return_value={"role": "chat", "revision": "1", "enrolled": False})
        bot._member_can_admin = MagicMock(return_value=False)
        bot._member_profile = MagicMock(return_value="chat")

        active = 0
        max_active = 0
        both_started = nostr_bot.threading.Event()
        started_count = 0
        lock = nostr_bot.threading.Lock()

        def slow_agent(prompt, conv_id, **kwargs):
            nonlocal active, max_active, started_count
            with lock:
                active += 1
                max_active = max(max_active, active)
                started_count += 1
                if started_count >= 2:
                    both_started.set()
            both_started.wait(timeout=0.5)
            time.sleep(0.05)
            with lock:
                active -= 1
            return f"ok:{prompt}", None, None

        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(nostr_bot, "run_agent_sync", side_effect=slow_agent),
        ):
            await nostr_bot.asyncio.gather(
                bot.handle_agent_prompt(sender_a, "hi a", "nip17"),
                bot.handle_agent_prompt(sender_b, "hi b", "nip17"),
            )
        self.assertEqual(max_active, 2)

        # Now same sender twice: must serialize (max_active == 1).
        active = 0
        max_active = 0

        def serial_agent(prompt, conv_id, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return f"ok:{prompt}", None, None

        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(nostr_bot, "run_agent_sync", side_effect=serial_agent),
        ):
            await nostr_bot.asyncio.gather(
                bot.handle_agent_prompt(sender_a, "first", "nip17"),
                bot.handle_agent_prompt(sender_a, "second", "nip17"),
            )
        self.assertEqual(max_active, 1)

    async def test_abort_without_active_run_and_with_running_subprocess(self) -> None:
        owner = _FakeSender("a" * 64)
        bot = nostr_bot.NostrAgentBridge.__new__(nostr_bot.NostrAgentBridge)
        bot.owner_pubkey = owner.to_hex()
        bot._sender_locks = {}
        bot._agent_semaphore = nostr_bot.asyncio.Semaphore(2)
        bot._active_runs = {}
        bot._pending_admin = {}
        bot._pending_plugin = {}
        bot._pending_plugin_mgmt = {}
        bot.plugins = ()
        bot.plugin_triggers = {}
        bot._refresh_plugins = MagicMock()
        bot.send_reply = AsyncMock()

        # 1. No active run
        await bot.handle_command(owner, "abort", "nip17", request_id="req-abort-idle")
        self.assertIn("No active task", bot.send_reply.await_args.args[1])
        bot.send_reply.reset_mock()

        # 2. Active long-running subprocess gets killed promptly on abort
        sleeper = Path(self.tmpdir.name) / "sleeper.py"
        sleeper.write_text(
            "#!/usr/bin/env python3\nimport sys, time\nsys.stdin.read()\ntime.sleep(30)\n",
            encoding="utf-8",
        )
        sleeper.chmod(0o755)

        started = time.monotonic()
        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(nostr_bot, "AGENT_BACKEND", "command"),
            patch.object(nostr_bot, "AGENT_COMMAND", str(sleeper)),
            patch.object(nostr_bot, "AGENT_WORKDIR", self.tmpdir.name),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 5.0),
        ):
            run_task = nostr_bot.asyncio.create_task(
                bot.handle_agent_prompt(owner, "long task", "nip17", request_id="req-long")
            )
            # Wait briefly until the active run is registered and subprocess started.
            for _ in range(50):
                if owner.to_hex() in bot._active_runs and bot._active_runs[owner.to_hex()]._pid is not None:
                    break
                await nostr_bot.asyncio.sleep(0.02)
            self.assertIn(owner.to_hex(), bot._active_runs)
            await bot.handle_command(owner, "/abort", "nip17", request_id="req-abort-now")
            await run_task

        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0)
        self.assertNotIn(owner.to_hex(), bot._active_runs)
        replies = [call.args[1] for call in bot.send_reply.await_args_list]
        self.assertTrue(any("Aborting" in r for r in replies), replies)
        self.assertFalse(any("Agent error" in r for r in replies), replies)

    async def test_ack_delay_suppresses_fast_ack_and_sends_slow_ack(self) -> None:
        owner = _FakeSender("a" * 64)
        bot = nostr_bot.NostrAgentBridge.__new__(nostr_bot.NostrAgentBridge)
        bot.owner_pubkey = owner.to_hex()
        bot._sender_locks = {}
        bot._agent_semaphore = nostr_bot.asyncio.Semaphore(2)
        bot._active_runs = {}
        bot.send_reply = AsyncMock()

        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 0.3),
            patch.object(nostr_bot, "run_agent_sync", return_value=("fast answer", None, None)),
        ):
            await bot.handle_agent_prompt(owner, "quick", "nip17")
        fast_replies = [call.args[1] for call in bot.send_reply.await_args_list]
        self.assertEqual(len(fast_replies), 1)
        self.assertIn("fast answer", fast_replies[0])
        self.assertFalse(any("One moment" in r for r in fast_replies))

        bot.send_reply.reset_mock()

        def slow_reply(prompt, conv_id, **kwargs):
            time.sleep(0.15)
            return "slow answer", None, None

        with (
            patch.object(nostr_bot, "BOT_STATE_FILE", self.state_file),
            patch.object(nostr_bot, "ACK_DELAY_SECONDS", 0.04),
            patch.object(nostr_bot, "run_agent_sync", side_effect=slow_reply),
        ):
            await bot.handle_agent_prompt(owner, "slow", "nip17")
        slow_replies = [call.args[1] for call in bot.send_reply.await_args_list]
        self.assertEqual(len(slow_replies), 2)
        self.assertIn("One moment", slow_replies[0])
        self.assertIn("slow answer", slow_replies[1])

    def test_systemd_unit_contains_hardening_directives(self) -> None:
        unit_text = (Path(__file__).resolve().parent / "systemd" / "nostr-agent-bridge.service").read_text(
            encoding="utf-8"
        )
        for directive in (
            "NoNewPrivileges=yes",
            "PrivateTmp=yes",
            "RestrictSUIDSGID=yes",
            "LockPersonality=yes",
        ):
            self.assertIn(directive, unit_text)

    def test_socks5_proxy_parsing_and_client_builder(self) -> None:
        self.assertEqual(nostr_bot.parse_socks5_proxy(""), (None, "all"))
        self.assertEqual(nostr_bot.parse_socks5_proxy("127.0.0.1:9050"), ("127.0.0.1:9050", "all"))
        self.assertEqual(
            nostr_bot.parse_socks5_proxy("socks5h://localhost:9050/", "onion"),
            ("127.0.0.1:9050", "onion"),
        )
        self.assertEqual(
            nostr_bot.parse_socks5_proxy("socks5://[::1]:9050", "ALL"),
            ("[::1]:9050", "all"),
        )
        for bad_proxy, bad_target in (
            ("127.0.0.1", "all"),
            ("127.0.0.1:0", "all"),
            ("127.0.0.1:70000", "all"),
            ("example.com:9050", "all"),
            ("127.0.0.1:9050", "invalid"),
        ):
            with self.assertRaises(ValueError):
                nostr_bot.parse_socks5_proxy(bad_proxy, bad_target)

        client_direct, addr_direct, _ = nostr_bot.build_nostr_client("", "all")
        self.assertIsInstance(client_direct, nostr_bot.ns.Client)
        self.assertIsNone(addr_direct)

        client_all, addr_all, target_all = nostr_bot.build_nostr_client("127.0.0.1:9050", "all")
        self.assertIsInstance(client_all, nostr_bot.ns.Client)
        self.assertEqual((addr_all, target_all), ("127.0.0.1:9050", "all"))

        client_onion, addr_onion, target_onion = nostr_bot.build_nostr_client("socks5h://127.0.0.1:9050", "onion")
        self.assertIsInstance(client_onion, nostr_bot.ns.Client)
        self.assertEqual((addr_onion, target_onion), ("127.0.0.1:9050", "onion"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
