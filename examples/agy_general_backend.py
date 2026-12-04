#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One-task Antigravity user shell/file agent, behind explicit bridge TOTP."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

from agy_backend import _has_flags, format_stream_input, inspect_backend, parse_stream_envelope
from general_agent_common import (
    GENERAL_SYSTEM_PROMPT, backend_environment, emit_error, read_request,
    require_unprivileged_user,
)

# Session-only overrides: never alter ~/.gemini/antigravity-cli/settings.json.
# File/shell permission is intentionally broad; this is NOT a sandbox. Keep
# browser and MCP tool namespaces denied rather than globally bypassing rules.
GENERAL_SETTINGS = {
    "agentMode": "accept-edits",
    "toolPermission": "always-proceed",
    "artifactReviewPolicy": "always-proceed",
    "enableTerminalSandbox": False,
    "allowNonWorkspaceAccess": True,
    "disableSlashCommands": True,
    "permissions": {
        "allow": ["read_file(*)", "write_file(*)", "command(*)", "unsandboxed(*)"],
        "ask": [],
        "deny": ["read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"],
    },
}
REQUIRED_GENERAL_FLAGS = ("--mode", "--settings", "--input-format", "--output-format",
                          "--disable-slash-commands", "--model")


def check_backend(binary: str) -> str:
    require_unprivileged_user()
    info = inspect_backend(binary)
    if not info["ready"]:
        raise ValueError(str(info["reason"]))
    if tuple(int(part) for part in info["version"].split(".")) < (1, 5, 24):
        raise ValueError("General Antigravity access requires agy 1.5.24 or newer.")
    resolved = str(info["binary"])
    try:
        result = subprocess.run(
            [resolved, "--help"], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=15, env=backend_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Could not check Antigravity general-agent options.") from exc
    if result.returncode or not _has_flags(result.stdout + "\n" + result.stderr, REQUIRED_GENERAL_FLAGS):
        raise ValueError("Antigravity CLI lacks required general-agent session options.")
    return resolved


def build_command(binary: str, model: str | None) -> list[str]:
    command = [
        binary, "--input-format", "stream-json", "--output-format", "stream-json",
        "--disable-slash-commands", "--mode", "accept-edits",
        "--settings", json.dumps(GENERAL_SETTINGS, separators=(",", ":")),
    ]
    if model:
        command.extend(["--model", model])
    # No --continue, --conversation, --resume, remote-agent or global bypass.
    return command


def parse_result(stdout: str, returncode: int) -> dict:
    try:
        result = parse_stream_envelope(stdout, "", returncode)
    except ValueError:
        return emit_error()
    response = result.get("response")
    if not isinstance(response, str) or not response.strip():
        return emit_error()
    # agy may persist the session internally, but the bridge must never resume it.
    return {"response": response.strip(), "conversation_id": None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agy-bin", default="agy")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        require_unprivileged_user()
        request = None if args.check else read_request()
        binary = check_backend(args.agy_bin)
        if args.check:
            print("Antigravity general agent ready (unsandboxed user shell/files; bridge TOTP required).")
            return 0
        process = subprocess.Popen(
            build_command(binary, request.get("model")),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=backend_environment(),
        )
        stdout, _stderr = process.communicate(
            input=format_stream_input(request["prompt"], instructions=GENERAL_SYSTEM_PROMPT))
        result = parse_result(stdout, process.returncode)
    except (ValueError, OSError) as exc:
        if args.check:
            print(str(exc), file=sys.stderr)
            return 2
        result = {"error": str(exc)[:1000]}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
