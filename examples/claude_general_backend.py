#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One-task Claude shell/file agent, opted in separately and gated by bridge TOTP."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

from claude_backend import check_backend as check_chat_backend
from general_agent_common import (
    GENERAL_SYSTEM_PROMPT, backend_environment, emit_error, read_request,
    require_unprivileged_user,
)

TOOLS = "Bash,Read,Write,Edit,Glob,Grep"
REQUIRED_FLAGS = (
    "--safe-mode", "--setting-sources", "--strict-mcp-config", "--mcp-config",
    "--tools", "--disallowedTools", "--permission-mode", "--permission-prompts",
    "--no-session-persistence", "--disable-slash-commands", "--system-prompt",
    "--output-format", "--model",
)


def check_backend(binary: str) -> str:
    require_unprivileged_user()
    resolved = check_chat_backend(binary)
    try:
        result = subprocess.run(
            [resolved, "--help"], capture_output=True, text=True,
            env=backend_environment(), timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Could not check Claude general-agent options.") from exc
    if result.returncode or any(flag not in result.stdout for flag in REQUIRED_FLAGS):
        raise ValueError("Claude CLI lacks required general-agent isolation/permission options.")
    if "bypassPermissions" not in result.stdout:
        raise ValueError("Claude CLI lacks the required explicit permission mode.")
    return resolved


def build_command(binary: str, model: str | None) -> list[str]:
    command = [
        binary, "-p", "--output-format", "json",
        "--safe-mode", "--setting-sources", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands", "--no-session-persistence",
        "--tools", TOOLS, "--disallowedTools", "mcp__*",
        "--permission-mode", "bypassPermissions", "--permission-prompts", "none",
        "--system-prompt", GENERAL_SYSTEM_PROMPT,
    ]
    if model:
        command.extend(["--model", model])
    command.append("Execute only the owner-approved task supplied on standard input.")
    return command


def parse_result(stdout: str, returncode: int) -> dict:
    if returncode:
        return emit_error()
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        return emit_error()
    if not isinstance(result, dict) or result.get("is_error"):
        return emit_error()
    response = result.get("result")
    if not isinstance(response, str) or not response.strip():
        return emit_error()
    return {"response": response.strip(), "conversation_id": None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        require_unprivileged_user()
        request = None if args.check else read_request()
        binary = check_backend(args.claude_bin)
        if args.check:
            print("Claude general agent ready (unsandboxed user shell/files; bridge TOTP required).")
            return 0
        process = subprocess.Popen(
            build_command(binary, request.get("model")),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=backend_environment(),
        )
        stdout, _stderr = process.communicate(input=request["prompt"])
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
