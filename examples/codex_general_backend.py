#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""One-task Codex shell/file agent, opted in separately and gated by bridge TOTP."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

from codex_backend import DISABLED_FEATURES, check_backend as check_chat_backend
from codex_backend import parse_result as parse_chat_result
from general_agent_common import (
    GENERAL_SYSTEM_PROMPT, backend_environment, emit_error, read_request,
    require_unprivileged_user,
)


def check_backend(binary: str) -> str:
    require_unprivileged_user()
    resolved = check_chat_backend(binary)
    try:
        result = subprocess.run(
            [resolved, "exec", "--help"], capture_output=True, text=True,
            env=backend_environment(), timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Could not check Codex general-agent options.") from exc
    if result.returncode or any(flag not in result.stdout for flag in (
        "danger-full-access", "--config", "--disable", "--enable", "--skip-git-repo-check",
        "--model", "--color",
    )):
        raise ValueError("Codex CLI lacks required general-agent options.")
    return resolved


def build_command(binary: str, model: str | None) -> list[str]:
    command = [
        binary, "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
        "--sandbox", "danger-full-access", "--skip-git-repo-check", "--json", "--color", "never",
        "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
        "-c", "agents.enabled=false",
        "-c", "project_doc_max_bytes=0", "-c", "allow_login_shell=false",
        "-c", "developer_instructions=" + json.dumps(GENERAL_SYSTEM_PROMPT),
        "--enable", "shell_tool",
    ]
    for feature in DISABLED_FEATURES:
        if feature != "shell_tool":
            command.extend(["--disable", feature])
    if model:
        command.extend(["--model", model])
    command.append("-")
    return command


def parse_result(stdout: str, returncode: int) -> dict:
    result = parse_chat_result(stdout, returncode)
    return emit_error() if result.get("error") else result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-bin", default="codex")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        require_unprivileged_user()
        request = None if args.check else read_request()
        binary = check_backend(args.codex_bin)
        if args.check:
            print("Codex general agent ready (unsandboxed user shell/files; bridge TOTP required).")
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
