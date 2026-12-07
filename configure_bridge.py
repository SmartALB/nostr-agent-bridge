#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Reconfigure an existing bridge without regenerating bot keys or owner TOTP."""
from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import sys
import tempfile

from init_bridge import default_xdg_dirs, parse_relays_csv, prompt_value, styled
from totp_util import build_otpauth_uri
from user_store import ROLES, UserStore, public_key
from configure_extensions import ExtensionConfigurator


def read_settings(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("An existing regular env file is required. Run first-time setup first.")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.lstrip().startswith("#"):
            values[key.strip()] = value.strip().strip("\"'")
    if not values.get("NOSTR_BOT_NSEC") or not values.get("NOSTR_OWNER_PUBKEY"):
        raise ValueError("Bridge is not configured. Run first-time setup first.")
    return values


def update_settings(path: Path, changes: dict[str, str]) -> None:
    """Only non-security settings; preserve all keys, comments and other fields."""
    read_settings(path)
    if not set(changes) <= {"NOSTR_BOT_NAME", "NOSTR_LANGUAGE", "NOSTR_RELAYS"}:
        raise ValueError("This editor only changes bot name, reply language and relays.")
    if any(any(c in value for c in "\r\n\x00") for value in changes.values()):
        raise ValueError("Settings must be single-line values.")
    if "NOSTR_RELAYS" in changes:
        changes["NOSTR_RELAYS"] = ",".join(parse_relays_csv(changes["NOSTR_RELAYS"]))
    lines, seen = [], set()
    for line in path.read_text(encoding="utf-8").splitlines():
        key = line.partition("=")[0].strip()
        if key in changes:
            lines.append(f"{key}={changes[key]}")
            seen.add(key)
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in changes.items() if key not in seen)
    fd, temp = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def show_users(store: UserStore) -> None:
    print("Owner remains unchanged and is not part of this member list.")
    users = store.list_public()
    if not users:
        print("No additional users configured.")
    for user in users:
        print(f"  {user['npub']}  role={user['role']}  TOTP={'enrolled' if user['enrolled'] else 'not enrolled'}")


def enroll_user(store: UserStore, key: str) -> None:
    entry = store.get(key)
    if not entry or entry["role"] == "chat":
        raise ValueError("Select an existing operator/general user, not a chat-only user.")
    print(styled("\nPRIVATE: user authenticator enrollment — do not share screenshots/logs.", "1;33"))
    print("Transfer this user's enrollment data through a trusted channel, never the owner's secret.")
    print(f"User: {key}")
    print(f"Secret (Base32): {entry['totp_secret']}")
    print(build_otpauth_uri(entry["totp_secret"], account=public_key(key)[:16],
                            issuer="Nostr-Bridge-User", period=entry["period"]))
    print(f"TOTP / SHA-1 / 6 digits / {entry['period']} seconds")
    print("The user may send 'enroll <code>' privately to the bot after importing.")
    code = getpass.getpass("Or enter their current code locally to enroll (Enter = finish later): ").strip()
    if code:
        ok, message = store.authenticate(key, code, enroll=True, expected_revision=entry["revision"])
        print(message)
        if not ok:
            raise ValueError("Enrollment not completed. Existing bot and owner keys are unchanged.")


def main(argv: list[str] | None = None) -> int:
    _, default_config, _ = default_xdg_dirs()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, default=default_config)
    parser.add_argument("--yes", action="store_true", help="Confirm explicit local membership changes.")
    sub = parser.add_subparsers(dest="command")
    users = sub.add_parser("users", help="List/add/remove users, change roles or enroll their own TOTP.")
    users.add_argument("action", choices=("list", "add", "role", "remove", "enroll", "reset-totp"))
    users.add_argument("npub", nargs="?")
    users.add_argument("role", nargs="?", choices=ROLES)
    sub.add_parser("plugins", help="Interactive installed-plugin configuration.")
    sub.add_parser("services", help="Interactive user-service allowlists and new services/timers.")
    args = parser.parse_args(argv)
    try:
        settings = read_settings(args.config_dir / "env")
        if args.command in {"plugins", "services"}:
            if not sys.stdin.isatty():
                raise ValueError("Plugin/service menus require an interactive terminal.")
            extensions = ExtensionConfigurator(args.config_dir, settings)
            if args.command == "plugins":
                extensions.plugin_menu()
            else:
                extensions.service_menu()
            return 0
        # A custom registry path is not sourced into the process environment.
        registry_path = Path(settings.get("NOSTR_USERS_FILE") or (args.config_dir / "users.json")).expanduser()
        if not registry_path.is_absolute():
            raise ValueError("NOSTR_USERS_FILE must be absolute.")
        store = UserStore(registry_path, settings["NOSTR_OWNER_PUBKEY"])
        action, key, role = getattr(args, "action", None), getattr(args, "npub", None), getattr(args, "role", None)
        if not args.command:
            if not sys.stdin.isatty():
                parser.error("Choose an explicit users operation in non-interactive mode.")
            print(styled("\nNOSTR AGENT BRIDGE — Configure existing installation"))
            print("Bot identity and owner TOTP remain unchanged.")
            print("1. List users\n2. Add user\n3. Change user role\n4. Remove user")
            print("5. Enroll user's TOTP\n6. Reset user's TOTP\n7. Bot name / language / relays")
            print("8. Plugins: list / enable / configure / disable")
            print("9. User services: allowlists / create service or timer\n0. Exit")
            choice = prompt_value("Choice", "1")
            if choice == "0":
                return 0
            if choice in {"8", "9"}:
                extensions = ExtensionConfigurator(args.config_dir, settings)
                if choice == "8":
                    extensions.plugin_menu()
                else:
                    extensions.service_menu()
                return 0
            if choice == "7":
                changes = {
                    "NOSTR_BOT_NAME": prompt_value("Bot name", settings.get("NOSTR_BOT_NAME", "Nostr Agent Bridge")),
                    "NOSTR_LANGUAGE": prompt_value("Reply language (en/de)", settings.get("NOSTR_LANGUAGE", "en")),
                    "NOSTR_RELAYS": prompt_value("Relays (comma-separated wss://)", settings.get("NOSTR_RELAYS", "")),
                }
                if changes["NOSTR_LANGUAGE"] not in {"en", "de"}:
                    raise ValueError("Reply language must be en or de.")
                if prompt_value("Save these settings? (y/N)", "N").casefold() not in {"y", "yes"}:
                    return 0
                update_settings(args.config_dir / "env", changes)
                print("Saved. Apply with: systemctl --user restart nostr-agent-bridge.service")
                return 0
            action = {"1": "list", "2": "add", "3": "role", "4": "remove",
                      "5": "enroll", "6": "reset-totp"}.get(choice)
            if action is None:
                raise ValueError("Unknown menu choice.")
            if action != "list":
                key = prompt_value("User public npub/hex")
            if action in {"add", "role"}:
                print("chat: restricted chat; operator: configured plugins/scoped actions;")
                print("general: global level-3 user agent (NOT a user/file sandbox).")
                role = prompt_value("Role (chat/operator/general)", "chat")
        if action == "list":
            show_users(store)
            return 0
        if not key:
            raise ValueError("A user's public npub/hex is required.")
        canonical = public_key(key)
        if action == "enroll":
            enroll_user(store, canonical)
            return 0
        if action in {"add", "role"} and role not in ROLES:
            raise ValueError("Choose chat, operator or general explicitly.")
        if role == "general":
            print("WARNING: general members can access this OS user's files, credentials and bridge secrets.")
        if not args.yes:
            if not sys.stdin.isatty():
                raise ValueError("Explicit local changes require --yes in non-interactive mode.")
            if prompt_value(f"Confirm {action} {key} {role or ''}? (y/N)", "N").casefold() not in {"y", "yes"}:
                return 0
        store.change(action, canonical, role)
        print("User configuration saved. Membership changes are read live; no restart required.")
        if role in {"operator", "general"} or action == "reset-totp":
            print("Next: select 'Enroll user's TOTP' to show their private enrollment data locally.")
        return 0
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nConfiguration cancelled.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
