#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Scoped, read-only TOTP admin-backend example for the Claude Code CLI."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


MAX_INPUT_BYTES = 1_000_000
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
ADMIN_SYSTEM_PROMPT = (
    "You are a scoped, read-only admin assistant behind a 2FA-protected Nostr bridge. "
    "Execute only the single owner-approved inspection task using the available "
    "read-only tools (Read, Glob, Grep) within the allowed directories. "
    "Never broaden the scope or fabricate output."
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
    if not isinstance(response, str) or not response.strip():
        return {"error": "Claude Code returned no text result."}
    return {"response": response.strip()}


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument(
        "--allow-dir",
        action="append",
        required=True,
        help="Absolute directory path Claude Code may inspect (repeatable).",
    )
    args = parser.parse_args()

    allow_dirs: list[str] = []
    for raw_dir in args.allow_dir:
        path = Path(raw_dir).expanduser()
        if not path.is_absolute():
            return error(f"--allow-dir must be an absolute path: {raw_dir}")
        if not path.is_dir():
            return error(f"--allow-dir does not exist or is not a directory: {path}")
        allow_dirs.append(str(path.resolve()))

    try:
        request = read_request()
        prompt = request.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string.")
        if request.get("admin_mode") is not True:
            raise ValueError("This admin wrapper only accepts TOTP-approved admin_mode=true requests.")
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
        "--disable-slash-commands",
        "--tools",
        "Read,Glob,Grep",
        "--allowedTools",
        "Read,Glob,Grep",
        "--disallowedTools",
        "mcp__*",
        "--permission-prompts",
        "none",
        "--system-prompt",
        ADMIN_SYSTEM_PROMPT,
    ]
    for directory in allow_dirs:
        command.extend(["--add-dir", directory])
    if model:
        command.extend(["--model", model])
    command.append("Execute the owner-approved read-only task provided on standard input.")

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
