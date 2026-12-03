#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Safe, tool-free command-backend example for the Claude Code CLI."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid
from typing import Any


MAX_INPUT_BYTES = 1_000_000
REQUIRED_FLAGS = (
    "--safe-mode", "--disable-slash-commands", "--tools", "--disallowedTools",
    "--permission-prompts", "--system-prompt", "--output-format", "--resume", "--model",
)


def backend_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL") if key in os.environ}


def check_backend(binary: str, *, admin_readonly: bool = False, admin_actions: bool = False) -> str:
    """Check capabilities and authentication without sending a model request."""
    located = shutil.which(str(Path(binary).expanduser()))
    if not located or not Path(located).is_file():
        raise ValueError("Claude executable not found.")
    resolved = os.path.abspath(located)
    options = dict(stdin=subprocess.DEVNULL, capture_output=True, text=True,
                   env=backend_environment(), timeout=15)
    try:
        help_result = subprocess.run([resolved, "--help"], **options)
        extra_flags = ()
        if admin_readonly:
            extra_flags += ("--allowedTools", "--add-dir")
        if admin_actions:
            extra_flags += ("--json-schema",)
        required_flags = REQUIRED_FLAGS + extra_flags
        if help_result.returncode or any(
            not re.search(re.escape(flag) + r"(?=[\s,=]|$)", help_result.stdout)
            for flag in required_flags
        ):
            raise ValueError("Claude CLI lacks required safe-mode wrapper options.")
        version = subprocess.run([resolved, "--version"], **options)
        if version.returncode or not version.stdout.strip():
            raise ValueError("Could not check Claude CLI version.")
        login = subprocess.run([resolved, "auth", "status", "--json"], **options)
        try:
            status = json.loads(login.stdout)
        except (ValueError, TypeError):
            raise ValueError("Claude CLI returned an invalid authentication status.") from None
        if not isinstance(status, dict) or type(status.get("loggedIn")) is not bool:
            raise ValueError("Claude CLI returned an invalid authentication status.")
        if login.returncode or status["loggedIn"] is not True:
            raise ValueError("Claude is not authenticated. Run claude auth login first.")
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Could not check Claude CLI availability/authentication.") from None
    return resolved


MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
SAFE_SYSTEM_PROMPT = (
    "You are a concise, read-only chat assistant behind a Nostr bridge. "
    "You have no filesystem, shell, MCP, or network tools in this safe mode. "
    "Never simulate tool calls, XML invoke tags, or command output. "
    "If a request requires local machine access or privileged actions, clearly "
    "state that tools are disabled in safe mode."
)


def emit(payload: dict[str, Any]) -> int:
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


def error(message: str) -> int:
    return emit({"error": message[:1000]})


def read_request() -> dict[str, Any]:
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Request exceeds the 1 MB input limit.")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Request is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request must be a JSON object.")
    return payload


def session_id(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("conversation_id must be a string or null.")
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise ValueError("conversation_id must be a UUID.") from exc


def parse_result(stdout: str, stderr: str, returncode: int) -> dict[str, Any]:
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        detail = stderr.strip() or stdout.strip() or f"Claude Code exited with status {returncode}."
        return {"error": detail[:1000]}
    if not isinstance(result, dict):
        return {"error": "Claude Code returned a non-object JSON result."}

    if returncode != 0 or result.get("is_error"):
        details = result.get("errors")
        if isinstance(details, list):
            detail = "; ".join(str(item) for item in details if item)
        else:
            detail = ""
        detail = detail or str(result.get("result") or "").strip() or stderr.strip()
        return {"error": (detail or f"Claude Code exited with status {returncode}.")[:1000]}

    response = result.get("result")
    next_session = result.get("session_id")
    if not isinstance(response, str) or not response.strip():
        return {"error": "Claude Code returned no text result."}
    try:
        validated_session = session_id(next_session)
    except ValueError:
        return {"error": "Claude Code returned an invalid session_id."}
    if validated_session is None:
        return {"error": "Claude Code returned no session_id."}
    return {
        "response": response.strip(),
        "conversation_id": validated_session,
    }


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument("--check", action="store_true",
                        help="Check CLI options and login without invoking a model.")
    parser.add_argument("--check-admin-readonly", action="store_true",
                        help="Also check CLI options required for scoped read-only admin access.")
    parser.add_argument("--check-admin-actions", action="store_true",
                        help="Also check CLI options required for TOTP-approved structured action planning.")
    args = parser.parse_args()
    if args.check or args.check_admin_readonly or args.check_admin_actions:
        try:
            check_backend(
                args.claude_bin,
                admin_readonly=args.check_admin_readonly,
                admin_actions=args.check_admin_actions,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.check_admin_actions:
            print("Claude CLI ready (tool-free chat; structured action planning options checked).")
        elif args.check_admin_readonly:
            print("Claude CLI ready (tool-free chat; scoped read-only admin options checked).")
        else:
            print("Claude CLI ready (tool-free safe mode).")
        return 0

    try:
        request = read_request()
        prompt = request.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string.")
        if request.get("admin_mode") is not False:
            raise ValueError("This example backend refuses admin mode.")
        conversation_id = session_id(request.get("conversation_id"))
        model = request.get("model")
        if model is not None and (
            not isinstance(model, str) or MODEL_RE.fullmatch(model) is None
        ):
            raise ValueError("model contains unsupported characters.")
    except ValueError as exc:
        return error(str(exc))

    command = [
        args.claude_bin,
        "-p",
        "--output-format",
        "json",
        "--safe-mode",
        "--disable-slash-commands",
        "--tools",
        "",
        "--disallowedTools",
        "mcp__*",
        "--permission-prompts",
        "none",
        "--system-prompt",
        SAFE_SYSTEM_PROMPT,
    ]
    if model:
        command.extend(["--model", model])
    if conversation_id:
        command.extend(["--resume", conversation_id])
    command.append("Respond to the request provided on standard input.")

    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        return error(f"Could not start Claude Code: {exc}")

    stdout, stderr = process.communicate(input=prompt)
    return emit(parse_result(stdout, stderr, process.returncode))


if __name__ == "__main__":
    raise SystemExit(run())
