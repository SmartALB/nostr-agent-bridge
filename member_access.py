# SPDX-License-Identifier: AGPL-3.0-only
"""Member dispatch separate from the owner's administration surface.

Membership grants application capabilities, not OS/filesystem isolation.
Guest pending tasks are deliberately volatile; TOTP consumption is persistent.
"""
from __future__ import annotations

import hashlib
import json
import re
import time

from user_store import ROLES, UserStore, public_key


class MembershipMixin:
    def _user_store(self) -> UserStore:
        r = self._membership_runtime()
        return UserStore(r.USERS_FILE, self.owner_pubkey)

    def _member(self, sender) -> dict | None:
        try:
            return self._user_store().get(sender.to_hex())
        except (ValueError, OSError):
            return None  # Broken registry never admits members.

    def _transport_allowed(self, sender) -> bool:
        return (sender.to_hex() in self.allowed_pubkeys
                or self._member(sender) is not None)

    def _member_can_admin(self, sender) -> bool:
        if self._is_owner(sender):
            return True
        r = self._membership_runtime()
        entry = self._member(sender)
        if not entry or not entry["enrolled"] or entry["role"] == "chat":
            return False
        # There is only one admin slot. Never let an operator fall through
        # into the general shell wrapper when level 3 is enabled.
        return r.admin_backend_ready() and (
            not r.GENERAL_AGENT_ENABLED or entry["role"] == "general"
            or (r.AGENT_BACKEND == "command" and bool(r.AGENT_SCOPED_COMMAND)))

    def _member_profile(self, sender) -> str:
        r = self._membership_runtime()
        entry = self._member(sender)
        if not entry:
            return ""
        scoped_policy = r.os.environ.get("AGENT_SCOPED_CONTEXT_FILE", "")
        try:
            policy_content = r.Path(scoped_policy).read_text(encoding="utf-8") if scoped_policy else ""
        except OSError:
            policy_content = "<unreadable>"
        return hashlib.sha256(json.dumps([
            r.admin_approval_profile(), entry["role"], entry["revision"],
            r.AGENT_SCOPED_COMMAND, r.AGENT_SCOPED_WORKDIR,
            scoped_policy, policy_content,
        ]).encode()).hexdigest()

    def _member_approval_message(self, sender, message: str) -> str:
        r = self._membership_runtime()
        entry = self._member(sender)
        if entry and entry["role"] == "operator" and r.GENERAL_AGENT_ENABLED:
            return "🔒 Scoped operator backend only; no general-agent access.\n\n" + message
        return r.admin_approval_message(message)

    def _queue_member_task(self, sender, task: str, protocol: str, request_id: str | None,
                           *, kind: str = "backend", plugin=None, trigger: str = "") -> None:
        r = self._membership_runtime()
        entry = self._member(sender)
        if not entry or not entry["enrolled"] or entry["role"] not in {"operator", "general"}:
            raise PermissionError("An enrolled action role is required.")
        if kind == "backend" and not self._member_can_admin(sender):
            raise PermissionError("This role has no configured scoped backend; general access is not allowed.")
        if not hasattr(self, "_pending_member"):
            self._pending_member = {}
        self._pending_member[sender.to_hex()] = {
            "task": task, "protocol": protocol, "request_id": request_id,
            "expires": time.time() + r.ADMIN_PENDING_TTL_SECONDS,
            "revision": entry["revision"], "profile": self._member_profile(sender),
            "kind": kind, "plugin": plugin, "trigger": trigger,
        }

    async def _handle_member_command(self, sender, text: str, protocol: str,
                                      request_id: str | None) -> None:
        r = self._membership_runtime()
        entry = self._member(sender)
        if entry is None:
            await self.send_reply(sender, "🔒 This bridge accepts only the owner and explicitly configured users.", protocol)
            return
        r.log.info("Member message received (sender=%s, role=%s, protocol=%s, request=%s)",
                   sender.to_hex()[:12], entry["role"], protocol, request_id or "-")
        cleaned = text.strip()
        parts = cleaned.split()
        first = parts[0].casefold() if parts else ""
        key = sender.to_hex()
        pending_map = getattr(self, "_pending_member", {})
        pending = pending_map.get(key)
        if pending and pending["protocol"] == protocol:
            if pending["expires"] < time.time() or pending["profile"] != self._member_profile(sender):
                pending_map.pop(key, None)
                await self.send_reply(sender, "🔒 Pending task expired or permissions changed; request it again.", protocol)
                return
            if cleaned.casefold() in {"cancel", "abbruch", "stop"}:
                pending_map.pop(key, None)
                await self.send_reply(sender, "Pending task cancelled.", protocol)
                return
            if re.fullmatch(r"\d{3}[ -]?\d{3}", cleaned):
                if pending["kind"] == "plugin":
                    # Check the currently active specification, not a stale
                    # plugin object captured before owner disable/config edits.
                    current = getattr(self, "plugin_triggers", {}).get(pending["trigger"])
                    if current is None or current != pending["plugin"]:
                        pending_map.pop(key, None)
                        await self.send_reply(sender, "Plugin changed or was disabled; request it again.", protocol)
                        return
                elif not self._member_can_admin(sender):
                    pending_map.pop(key, None)
                    await self.send_reply(sender, "🔒 This role cannot execute that backend.", protocol)
                    return
                ok, message = self._user_store().authenticate(
                    key, cleaned, expected_revision=pending["revision"])
                if not ok:
                    await self.send_reply(sender, "🔒 " + message, protocol)
                    return
                pending_map.pop(key, None)  # Persistent code consumption precedes execution.
                r.log.info("Member action approved (sender=%s, kind=%s, request=%s)",
                           key[:12], pending["kind"], pending["request_id"] or "-")
                current = self._member(sender)
                if not current or current["revision"] != pending["revision"]:
                    await self.send_reply(sender, "Permissions changed; action cancelled.", protocol)
                    return
                if pending["kind"] == "plugin":
                    await self._run_plugin_and_reply(
                        sender, pending["plugin"], pending["trigger"], pending["task"], protocol,
                        request_id=pending["request_id"], admin_approved=True,
                        member_revision=pending["revision"], member_profile=pending["profile"])
                else:
                    if current["role"] == "operator" and r.GENERAL_AGENT_ENABLED:
                        async with self._sender_agent_context(key):
                            live = self._member(sender)
                            if (not live or live["revision"] != pending["revision"]
                                    or pending["profile"] != self._member_profile(sender)
                                    or not self._member_can_admin(sender)):
                                await self.send_reply(sender, "Permissions changed; action cancelled.", protocol)
                                return
                            active_run = self._register_active_run(key)
                            def run_scoped():
                                if active_run.cancelled:
                                    return "", None, "Aborted by user."
                                latest = self._member(sender)
                                if (not latest or latest["revision"] != pending["revision"]
                                        or pending["profile"] != self._member_profile(sender)
                                        or not self._member_can_admin(sender)):
                                    return "", None, "Member authorization changed; no action started."
                                r._CURRENT_ACTIVE_RUN.handle = active_run
                                try:
                                    return r.run_command_backend_sync(
                                        pending["task"], admin_mode=True, scoped=True,
                                        request_id=pending["request_id"])
                                finally:
                                    r._CURRENT_ACTIVE_RUN.handle = None
                            try:
                                response, _, error = await r.asyncio.to_thread(run_scoped)
                            finally:
                                self._clear_active_run(key, active_run)
                        if active_run.cancelled:
                            return
                        await self.send_reply(sender, ("❌ " + error) if error else response, protocol)
                    else:
                        await self.handle_agent_prompt(
                            sender, pending["task"], protocol, admin_mode=True,
                            request_id=pending["request_id"], approved_member_revision=pending["revision"],
                            approved_member_profile=pending["profile"])
                return
            pending_map.pop(key, None)
        if first in {"enroll", "/enroll"}:
            if len(parts) != 2 or not re.fullmatch(r"\d{6}", parts[1]):
                await self.send_reply(sender, "Usage: enroll <current 6-digit code from your own authenticator>", protocol)
                return
            ok, message = self._user_store().authenticate(
                key, parts[1], enroll=True, expected_revision=entry["revision"])
            await self.send_reply(sender, ("✅ " if ok else "🔒 ") + message, protocol)
            return
        if re.fullmatch(r"\d{3}[ -]?\d{3}", cleaned):
            await self.send_reply(sender, "No matching pending task. Codes are never forwarded to the agent.", protocol)
            return
        if first in {"users", "/users", "user", "/user", "plugins", "/plugins", "plugin", "/plugin"}:
            if first.lstrip("/") in {"plugins", "plugin"}:
                if len(parts) == 1:
                    names = [spec.name for spec in getattr(self, "plugins", [])]
                    await self.send_reply(
                        sender,
                        "Enabled plugins: " + (", ".join(names) if names else "(none)"),
                        protocol,
                    )
                    return
                sub_cmd = parts[1].casefold()
                if sub_cmd in r.PLUGIN_COMMANDS_SUBCOMMANDS:
                    target = cleaned.split(None, 2)[2].strip() if len(parts) >= 3 else ""
                    reply = await self._format_plugin_commands_reply(target)
                    await self.send_reply(sender, reply, protocol)
                    return
            await self.send_reply(sender, "🔒 User and plugin management are owner-only.", protocol)
            return
        spec = getattr(self, "plugin_triggers", {}).get(first)
        if spec is not None:
            arguments = cleaned.split(None, 1)[1] if len(parts) > 1 else ""
            if r.plugin_requires_totp(spec, arguments):
                if entry["role"] == "chat" or not entry["enrolled"]:
                    await self.send_reply(
                        sender,
                        "🔒 An enrolled operator/general role is required for this TOTP-protected plugin action.",
                        protocol,
                    )
                    return
                self._queue_member_task(sender, arguments, protocol, request_id,
                                        kind="plugin", plugin=spec, trigger=first)
                await self.send_reply(sender, f"🔐 Plugin task: {first} {arguments}\n"
                                      "Send a fresh code from YOUR authenticator, or cancel.", protocol)
                return
            await self._run_plugin_and_reply(
                sender, spec, first, arguments, protocol,
                request_id=request_id, admin_approved=False,
            )
            return
        if first in {"!admin", "/admin", "!sudo", "/sudo", "admin", "sudo"}:
            if not self._member_can_admin(sender):
                await self.send_reply(sender, "🔒 No backend action rights for this role/profile. "
                                      "Operators cannot use the general backend. Enroll your own TOTP first.", protocol)
                return
            task = cleaned.split(None, 1)[1] if len(parts) > 1 else ""
            if not task:
                await self.send_reply(sender, "Usage: !admin <task>, then send your own TOTP separately.", protocol)
                return
            self._queue_member_task(sender, task, protocol, request_id)
            await self.send_reply(sender, self._member_approval_message(sender,
                f"🔐 Task: {task}\nSend a fresh code from YOUR authenticator, or cancel."), protocol)
            return
        if first in {"abort", "/abort"} and len(parts) == 1:
            if self._abort_active_run(key):
                await self.send_reply(sender, r.t("abort.requested"), protocol)
            else:
                await self.send_reply(sender, r.t("abort.none_active"), protocol)
            return
        if first in {"new", "/new", "reset", "/reset"} and len(parts) == 1:
            r.save_sender_ai_state(key, {"conversation_id": ""})
            await self.send_reply(sender, "Started a new chat session for your key.", protocol)
            return
        if first in {"help", "/help", "?"}:
            await self.send_reply(sender, f"Your role: {entry['role']}. Chat is restricted; "
                                  "action roles use their own TOTP. Management is owner-only. "
                                  "Use plugins commands to list plugin commands; new to reset your chat; "
                                  "enroll <code> to activate your authenticator.", protocol)
            return
        if first in {"model", "/model", "!model", "modell", "/modell"}:
            if len(parts) == 1:
                state = r.sender_ai_state(r.load_bot_state(), key)
                await self.send_reply(sender, r.format_model_status(state.get("model_mode") or "auto"), protocol)
                return
            mode = parts[1].casefold()
            if mode != "auto" and mode not in r.MODEL_PRESETS and not r.RAW_MODEL_ID_RE.fullmatch(mode):
                await self.send_reply(sender, "Unknown model mode.", protocol)
                return
            r.save_sender_ai_state(key, {"model_mode": mode})
            await self.send_reply(sender, f"Your model mode is now {mode}.", protocol)
            return
        # No global inline-code heuristics: numeric task arguments remain intact.
        override, prompt = r.parse_inline_model(cleaned)
        await self.handle_agent_prompt(sender, prompt, protocol, request_id=request_id, model_override=override)

    async def _handle_user_management(self, sender, text: str, protocol: str,
                                       request_id: str | None) -> bool:
        """Only the fixed owner can queue or commit membership mutations."""
        if not self._is_owner(sender):
            return False
        r = self._membership_runtime()
        cleaned = text.strip()
        pending = getattr(self, "_pending_user_mgmt", None)
        if pending and pending["protocol"] == protocol:
            self._pending_user_mgmt = None
            if pending["expires"] < time.time():
                await self.send_reply(sender, "User-management request expired.", protocol)
                return True
            if cleaned.casefold() in {"cancel", "abbruch", "stop"}:
                await self.send_reply(sender, "User-management change cancelled.", protocol)
                return True
            if re.fullmatch(r"\d{3}[ -]?\d{3}", cleaned):
                ok, _ = await self._verify_totp_only(sender, cleaned, protocol)
                if not ok:
                    # Invalid code does not execute; owner may explicitly request again.
                    return True
                try:
                    self._user_store().change(
                        pending["action"], pending["key"], pending["role"],
                        expected_revision=pending["target_revision"])
                except (ValueError, OSError) as exc:
                    await self.send_reply(sender, str(exc), protocol)
                    return True
                r.log.info("User membership %s committed (target=%s, role=%s, request=%s)",
                           pending["action"], pending["key"][:12], pending["role"] or "-",
                           pending["request_id"] or "-")
                if (
                    pending["action"] == "add"
                    and getattr(r, "AUTO_HELLO_ON_FIRST_START", True)
                    and hasattr(self, "maybe_send_initial_hello")
                ):
                    try:
                        await self.maybe_send_initial_hello(pending["key"])
                    except Exception as exc:
                        r.log.warning("Could not send initial welcome DM to new member: %s", exc)
                await self.send_reply(sender, "✅ User change saved; effective immediately. "
                                      "Action users need their own TOTP enrollment via the local "
                                      "configure_bridge.py wizard. No secrets are sent in chat.", protocol)
                return True
        parts = cleaned.split()
        if not parts or parts[0].casefold() not in {"users", "/users", "user", "/user"}:
            return False
        try:
            if len(parts) == 1 or parts[1].casefold() == "list":
                users = self._user_store().list_public()
                lines = [f"{u['npub']} — {u['role']}; TOTP={'ready' if u['enrolled'] else 'not enrolled'}" for u in users]
                await self.send_reply(sender, "\n".join(lines) or "No additional users.", protocol)
                return True
            action = parts[1].casefold()
            if action not in {"add", "remove", "role", "reset-totp"}:
                raise ValueError("Usage: users list | add <npub> <chat/operator/general> | "
                                 "role <npub> <role> | remove <npub> | reset-totp <npub>")
            expected_count = 4 if action in {"add", "role"} else 3
            if len(parts) != expected_count:
                raise ValueError("Use users add/role <npub> <role>, or users remove/reset-totp <npub>.")
            key = public_key(parts[2])
            role = parts[3].casefold() if len(parts) == 4 else None
            if key == self.owner_pubkey:
                raise ValueError("The fixed owner cannot be changed through member management.")
            if role is not None and role not in ROLES:
                raise ValueError("Role must be chat, operator or general.")
            current = self._user_store().get(key)
            if (action == "add") == (current is not None):
                raise ValueError("User already exists." if current else "User does not exist.")
            if not r.os.environ.get("NOSTR_ADMIN_TOTP_SECRET", "").strip():
                raise ValueError("Owner TOTP must be configured locally before remote user management.")
            self._clear_pending_admin()
            getattr(self, "_pending_plugin", {}).clear()
            getattr(self, "_pending_plugin_mgmt", {}).clear()
            self._pending_user_mgmt = dict(
                action=action, key=key, role=role,
                target_revision=current["revision"] if current else None,
                protocol=protocol, request_id=request_id,
                expires=time.time() + r.ADMIN_PENDING_TTL_SECONDS)
            warning = ("\nWARNING: general role has unsandboxed access to this OS user's data "
                       "and bridge secrets when level 3 is enabled." if role == "general" else "")
            await self.send_reply(sender, f"🔐 Confirm: users {action} {parts[2]} {role or ''}{warning}\n"
                                  "Send your OWNER TOTP as a separate message, or cancel.", protocol)
        except (ValueError, OSError) as exc:
            await self.send_reply(sender, str(exc), protocol)
        return True
