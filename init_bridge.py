#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Interactive or CLI-driven first-time setup helper for nostr-agent-bridge."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

import nostr_sdk as ns


DEFAULT_RELAYS = "wss://nos.lol,wss://relay.damus.io"
DEFAULT_BOT_NAME = "Nostr Agent Bridge"


def default_xdg_dirs() -> tuple[Path, Path, Path]:
    home = Path.home()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local" / "share"))
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    state_home = Path(os.environ.get("XDG_STATE_HOME") or (home / ".local" / "state"))
    return (
        data_home / "nostr-agent-bridge",
        config_home / "nostr-agent-bridge",
        state_home / "nostr-agent-bridge",
    )


def has_configured_secret(env_path: Path) -> bool:
    """Return True if env_path already contains a non-empty NOSTR_BOT_NSEC."""
    if not env_path.exists():
        return False
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == "NOSTR_BOT_NSEC" and value.strip().strip('"').strip("'"):
            return True
    return False


def parse_relays_csv(raw: str) -> list[str]:
    relays: list[str] = []
    for item in raw.split(","):
        url = item.strip()
        if not url:
            continue
        if not url.startswith("wss://"):
            raise ValueError(f"Relay URL must start with wss://: {url}")
        ns.RelayUrl.parse(url)
        if url not in relays:
            relays.append(url)
    if not relays:
        raise ValueError("At least one wss:// relay URL is required.")
    return relays


def build_routing_config(preset: str) -> dict[str, Any]:
    if preset == "claude":
        models: dict[str, dict[str, str | None]] = {
            "fast": {"id": "haiku", "label": "Claude Haiku"},
            "low": {"id": "haiku", "label": "Claude Haiku"},
            "medium": {"id": "sonnet", "label": "Claude Sonnet"},
            "high": {"id": "opus", "label": "Claude Opus"},
            "fallback_a": {"id": "sonnet", "label": "Claude Sonnet"},
            "fallback_b": {"id": "haiku", "label": "Claude Haiku"},
            "default": {"id": None, "label": "Backend default"},
        }
    else:
        models = {
            "fast": {"id": None, "label": "Backend default"},
            "low": {"id": None, "label": "Backend default"},
            "medium": {"id": None, "label": "Backend default"},
            "high": {"id": None, "label": "Backend default"},
            "fallback_a": {"id": None, "label": "Backend default"},
            "fallback_b": {"id": None, "label": "Backend default"},
            "default": {"id": None, "label": "Backend default"},
        }
    return {
        "schema_version": 1,
        "models": models,
        "routes": {
            "simple": "fast",
            "technical": "medium",
            "admin": "medium",
            "deep": "high",
        },
        "sticky_seconds": 600,
        "followup_max_chars": 40,
        "quota_cooldown_seconds": 3600,
        "transient_cooldown_seconds": 180,
        "retry_policy": {
            "quota_fallback": True,
            "transient_fallback": False,
            "conversation_retry": True,
        },
        "fallback_chains": {
            "low": ["fallback_a", "fallback_b"],
            "medium": ["fallback_a", "fallback_b"],
            "high": ["fallback_b", "fallback_a"],
            "fast": ["fallback_a", "medium", "fallback_b"],
            "fallback_a": ["medium", "fallback_b"],
            "fallback_b": ["high", "fallback_a"],
            "default": ["fallback_a", "medium", "fallback_b"],
        },
        "raw_model_fallback": ["fallback_a", "medium", "fallback_b"],
    }


def write_private_file(path: Path, content: str) -> None:
    """Create or replace a file with mode 0600 without a world-readable window."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def resolve_agent_command(
    preset: str,
    install_dir: Path,
    claude_bin: str | None,
) -> str:
    examples_dir = install_dir / "examples"
    if preset == "claude":
        wrapper = examples_dir / "claude_backend.py"
        parts = [str(wrapper)]
        resolved_claude = claude_bin or shutil.which("claude")
        if resolved_claude:
            parts.extend(["--claude-bin", resolved_claude])
        return " ".join(shlex.quote(part) for part in parts)
    if preset == "echo":
        return shlex.quote(str(examples_dir / "echo_backend.py"))
    return "/absolute/path/to/your-agent-wrapper"


def build_env_text(
    *,
    nsec: str,
    owner_npub: str,
    relays: list[str],
    bot_name: str,
    agent_command: str,
    state_dir: Path,
) -> str:
    safe_name = " ".join(bot_name.splitlines()).strip() or DEFAULT_BOT_NAME
    return (
        "# Generated by init_bridge.py — keep this file mode 0600 and never commit it.\n"
        f"NOSTR_BOT_NSEC={nsec}\n"
        f"NOSTR_ALLOWED_PUBKEYS={owner_npub}\n"
        f"NOSTR_OWNER_PUBKEY={owner_npub}\n"
        f"NOSTR_RELAYS={','.join(relays)}\n"
        "NOSTR_NIP17_ONLY=1\n"
        f"NOSTR_BOT_NAME={safe_name}\n"
        "NOSTR_PUBLISH_DM_RELAYS=1\n"
        "NOSTR_PUBLISH_PROFILE=0\n"
        "NOSTR_LOG_MESSAGE_CONTENT=0\n"
        "\n"
        "AGENT_BACKEND=command\n"
        f"AGENT_COMMAND={agent_command}\n"
        f"AGENT_WORKDIR={state_dir}\n"
        "AGENT_TIMEOUT_SECONDS=180\n"
        "\n"
        "NOSTR_ENABLE_ADMIN=0\n"
    )


def prompt_value(label: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default is not None else ""
    answer = input(f"{label}{suffix}: ").strip()
    return answer if answer else (default or "")


def build_arg_parser() -> argparse.ArgumentParser:
    default_install, default_config, default_state = default_xdg_dirs()
    parser = argparse.ArgumentParser(
        description="Generate a dedicated bot keypair and initial config for nostr-agent-bridge."
    )
    parser.add_argument("--owner", help="Owner Nostr public key (npub or 64-char hex).")
    parser.add_argument(
        "--preset",
        choices=("claude", "echo", "manual"),
        help="Backend preset to write into env and model-routing.json.",
    )
    parser.add_argument("--relays", help=f"Comma-separated wss:// relays (default: {DEFAULT_RELAYS}).")
    parser.add_argument("--bot-name", help=f"Display name for logs/hello DM (default: {DEFAULT_BOT_NAME}).")
    parser.add_argument("--claude-bin", help="Absolute path to the claude binary (used with --preset claude).")
    parser.add_argument("--install-dir", type=Path, default=default_install)
    parser.add_argument("--config-dir", type=Path, default=default_config)
    parser.add_argument("--state-dir", type=Path, default=default_state)
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an already configured env file (regenerates the bot keypair).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    env_path = args.config_dir / "env"
    routing_path = args.config_dir / "model-routing.json"

    if has_configured_secret(env_path) and not args.force:
        print(
            f"Refusing to overwrite already configured {env_path}. "
            "Pass --force to regenerate the bot keypair and config.",
            file=sys.stderr,
        )
        return 1

    interactive = sys.stdin.isatty() and not (args.owner and args.preset)

    owner_raw = args.owner
    if not owner_raw:
        if not sys.stdin.isatty():
            print("--owner is required in non-interactive mode.", file=sys.stderr)
            return 2
        owner_raw = prompt_value("Owner Nostr pubkey (npub or hex)")
    try:
        owner_npub = ns.PublicKey.parse(owner_raw.strip()).to_bech32()
    except Exception as exc:
        print(f"Invalid owner public key: {exc}", file=sys.stderr)
        return 2

    preset = args.preset
    if not preset:
        if sys.stdin.isatty():
            preset = prompt_value("Backend preset (claude / echo / manual)", "claude").lower()
        else:
            preset = "echo"
    if preset not in {"claude", "echo", "manual"}:
        print(f"Unsupported preset: {preset}", file=sys.stderr)
        return 2

    relays_raw = args.relays
    if relays_raw is None:
        relays_raw = (
            prompt_value("Relays (comma-separated wss://)", DEFAULT_RELAYS)
            if interactive
            else DEFAULT_RELAYS
        )
    try:
        relays = parse_relays_csv(relays_raw)
    except Exception as exc:
        print(f"Invalid relays: {exc}", file=sys.stderr)
        return 2

    bot_name = args.bot_name
    if bot_name is None:
        bot_name = (
            prompt_value("Bot name", DEFAULT_BOT_NAME)
            if interactive
            else DEFAULT_BOT_NAME
        )

    args.state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(args.state_dir, 0o700)

    keys = ns.Keys.generate()
    bot_npub = keys.public_key().to_bech32()
    bot_nsec = keys.secret_key().to_bech32()

    agent_command = resolve_agent_command(preset, args.install_dir, args.claude_bin)
    env_text = build_env_text(
        nsec=bot_nsec,
        owner_npub=owner_npub,
        relays=relays,
        bot_name=bot_name,
        agent_command=agent_command,
        state_dir=args.state_dir,
    )
    routing_text = json.dumps(build_routing_config(preset), indent=2) + "\n"

    write_private_file(env_path, env_text)
    write_private_file(routing_path, routing_text)

    venv_py = args.install_dir / ".venv" / "bin" / "python"
    bot_script = args.install_dir / "nostr_bot.py"
    print(f"Configured {env_path} and {routing_path} (mode 0600).")
    print(f"Bot npub (send NIP-17 DMs here): {bot_npub}")
    print("Next steps:")
    if preset == "manual":
        print(f"  1. Edit AGENT_COMMAND in {env_path}")
    print(f"  - Send an initial hello DM (recommended for Keychat & quick testing):")
    print(f"      {venv_py} {bot_script} --send-hello")
    print("  - Start the background service:")
    print("      systemctl --user enable --now nostr-agent-bridge.service")
    print("      journalctl --user -u nostr-agent-bridge.service -f")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
