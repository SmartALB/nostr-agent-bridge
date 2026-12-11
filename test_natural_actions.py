# SPDX-License-Identifier: AGPL-3.0-only
"""Ordinary chat -> owner-bound task -> standalone TOTP -> one action run."""
import asyncio
from collections import deque
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import nostr_bot


class Sender:
    def __init__(self, value):
        self.value = value
    def to_hex(self):
        return self.value
    def to_bech32(self):
        return "npub1testowner"


class NaturalActionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sender = Sender("a" * 64)
        self.bot = object.__new__(nostr_bot.NostrAgentBridge)
        self.bot.owner_pubkey = self.sender.to_hex()
        self.bot._agent_lock = asyncio.Lock()
        self.bot._pending_admin = {}
        self.bot._approval_profile = nostr_bot.admin_approval_profile()
        self.bot._admin_fails = deque()
        self.bot._admin_lockout_until = 0.0
        self.bot.send_reply = AsyncMock()
        for p in (
            patch.object(nostr_bot, "BOT_STATE_FILE", Path(self.tmp.name) / "state.json"),
            patch.object(nostr_bot, "ADMIN_ENABLED", True),
            patch.object(nostr_bot, "AGENT_BACKEND", "command"),
            patch.object(nostr_bot, "AGENT_ADMIN_COMMAND", "/test/actions"),
            patch.dict(os.environ, {"NOSTR_ADMIN_TOTP_SECRET": "test-not-a-real-secret",
                                    "AGENT_SAFE_CONTEXT_FILE": ""}),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def queue(self, run):
        run.return_value = ("Ich werde demo.service starten.\n[[NEED_ADMIN: Start demo.service]]", None, None)
        await self.bot.handle_command(self.sender, "Bitte starte demo.service.", "nip17", request_id="original-task")
        self.assertEqual(run.call_count, 1)
        self.assertFalse(run.call_args.kwargs["admin_mode"])
        self.assertEqual(self.bot._pending_admin[self.sender.to_hex()][0], "Start demo.service")
        replies = " ".join(call.args[1] for call in self.bot.send_reply.await_args_list)
        self.assertIn("Start demo.service", replies)
        self.assertNotIn("[[NEED_ADMIN", replies)

    async def test_plain_request_then_totp_runs_stored_task_once(self):
        with patch.object(nostr_bot, "run_agent_sync") as run:
            await self.queue(run)
            run.return_value = ("Dienst gestartet.", None, None)
            with patch.object(nostr_bot, "verify_totp", return_value=(True, 12345)):
                await self.bot.handle_command(self.sender, "123456", "nip17", request_id="code-event")
            self.assertEqual(run.call_count, 2)
            self.assertTrue(run.call_args.kwargs["admin_mode"])
            self.assertEqual(run.call_args.args[0], "Start demo.service")
            self.assertEqual(run.call_args.kwargs["request_id"], "original-task")
            self.assertNotIn(self.sender.to_hex(), self.bot._pending_admin)
            # A second delivery/code does not open a persistent admin session.
            await self.bot.handle_command(self.sender, "123456", "nip17", request_id="repeated-code")
            self.assertEqual(run.call_count, 2)

    async def test_invalid_totp_and_nonowner_never_run_actions(self):
        with patch.object(nostr_bot, "run_agent_sync") as run:
            await self.queue(run)
            with patch.object(nostr_bot, "verify_totp", return_value=(False, -1)):
                await self.bot.handle_command(self.sender, "123456", "nip17")
            await self.bot.handle_command(Sender("b" * 64), "123456", "nip17")
            self.assertEqual(run.call_count, 1)
            self.assertIn(self.sender.to_hex(), self.bot._pending_admin)

    async def test_cancel_and_expiry_do_not_execute(self):
        with patch.object(nostr_bot, "run_agent_sync") as run:
            await self.queue(run)
            await self.bot.handle_command(self.sender, "abbruch", "nip17")
            self.assertEqual(run.call_count, 1)
            self.assertNotIn(self.sender.to_hex(), self.bot._pending_admin)
            await self.queue_after_reset(run)
            task, _, req, proto = self.bot._pending_admin[self.sender.to_hex()]
            self.bot._pending_admin[self.sender.to_hex()] = (task, 0, req, proto)
            await self.bot.handle_command(self.sender, "123456", "nip17")
            self.assertEqual(run.call_count, 1)

    async def queue_after_reset(self, run):
        run.reset_mock()
        await self.queue(run)

    def test_handoff_prompt_only_when_backend_ready(self):
        self.assertIn("[[NEED_ADMIN", nostr_bot.command_backend_prompt("task", False, "id"))
        with patch.object(nostr_bot, "ADMIN_ENABLED", False):
            self.assertNotIn("[[NEED_ADMIN", nostr_bot.command_backend_prompt("task", False, "id"))

    def test_mobile_chat_format_hint_included_and_configurable(self):
        safe_prompt = nostr_bot.command_backend_prompt("hello", False, "req-1")
        admin_prompt = nostr_bot.command_backend_prompt("check status", True, "req-2")
        self.assertIn("Do NOT use Markdown headings", safe_prompt)
        self.assertIn("Do NOT use Markdown headings", admin_prompt)
        with patch.dict(os.environ, {"NOSTR_CHAT_FORMAT_HINT": ""}, clear=False):
            disabled_prompt = nostr_bot.command_backend_prompt("hello", False, "req-3")
            self.assertNotIn("Do NOT use Markdown headings", disabled_prompt)
        with patch.dict(os.environ, {"NOSTR_CHAT_FORMAT_HINT": "Reply in 3 bullets max."}, clear=False):
            custom_prompt = nostr_bot.command_backend_prompt("hello", False, "req-4")
            self.assertIn("Reply in 3 bullets max.", custom_prompt)

    async def test_admin_turn_never_receives_or_overwrites_chat_conversation_id(self):
        with patch.object(nostr_bot, "run_agent_sync") as run:
            run.return_value = (
                "Ich werde das Verzeichnis auflisten.\n[[NEED_ADMIN: List .]]",
                "chat-conv-123",
                None,
            )
            await self.bot.handle_command(self.sender, "Liste den Workspace auf.", "nip17", request_id="task-1")
            self.assertEqual(
                nostr_bot.sender_ai_state(nostr_bot.load_bot_state(), self.sender.to_hex()).get("conversation_id"),
                "chat-conv-123",
            )

            run.return_value = ("List .: (empty)", "admin-conv-999", None)
            with patch.object(nostr_bot, "verify_totp", return_value=(True, 12345)):
                await self.bot.handle_command(self.sender, "123456", "nip17", request_id="code-1")

            self.assertEqual(run.call_count, 2)
            self.assertTrue(run.call_args.kwargs["admin_mode"])
            self.assertIsNone(run.call_args.args[1])
            self.assertEqual(
                nostr_bot.sender_ai_state(nostr_bot.load_bot_state(), self.sender.to_hex()).get("conversation_id"),
                "chat-conv-123",
            )

    def test_extract_need_admin_preserves_detailed_tasks(self):
        detailed_task = "Create systemd user service and timer for Wake-on-LAN: " + ("x" * 500)
        cleaned, extracted = nostr_bot.extract_need_admin(
            f"Ich richte das ein.\n[[NEED_ADMIN: {detailed_task}]]"
        )
        self.assertEqual(cleaned, "Ich richte das ein.")
        self.assertEqual(extracted, detailed_task)

        oversized = "a" * (nostr_bot.NEED_ADMIN_MAX_CHARS + 250)
        _, capped = nostr_bot.extract_need_admin(f"[[NEED_ADMIN: {oversized}]]")
        self.assertEqual(len(capped), nostr_bot.NEED_ADMIN_MAX_CHARS)
