#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Command backend for the Antigravity CLI (agy) with strict permission deny rules.

Uses `agy --input-format stream-json --output-format stream-json` so untrusted
DM text is never placed on process argv, paired with `--disable-slash-commands`,
`--sandbox`, and an inline `--settings` profile that sets `toolPermission` to
`strict` and denies file, command, URL, and MCP permission namespaces.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any
import uuid


MAX_INPUT_BYTES = 1_000_000
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
MODEL_SLUG_LINE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,100}\s+\S+", re.MULTILINE)
REQUIRED_FLAGS = (
    "--input-format",
    "--output-format",
    "--disable-slash-commands",
    "--settings",
    "--sandbox",
    "--conversation",
    "--model",
)
REQUIRED_ADMIN_ACTION_FLAGS = ("--json-schema",)

STRICT_SETTINGS: dict[str, Any] = {
    "agentMode": "",
    "toolPermission": "strict",
    "enableTerminalSandbox": True,
    "allowNonWorkspaceAccess": False,
    "disableSlashCommands": True,
    "permissions": {
        "allow": [],
        "ask": [],
        "deny": [
            "read_file(*)",
            "write_file(*)",
            "command(*)",
            "unsandboxed(*)",
            "read_url(*)",
            "execute_url(*)",
            "download_url(*)",
            "mcp(*)",
        ],
    },
}

SAFE_PREAMBLE = (
    "You are a concise chat assistant behind a Nostr bridge. "
    "Local file, command, browser, and MCP tools are denied in this safe mode. "
    "Answer the supplied request directly without attempting tool calls or "
    "pretending to have executed commands."
)


def backend_environment() -> dict[str, str]:
    # Never forward Nostr/TOTP or incidental provider credentials.
    return {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL") if key in os.environ}


def _has_flags(help_text: str, flags: tuple[str, ...]) -> bool:
    return all(
        re.search(re.escape(flag) + r"(?=[\s,=]|$)", help_text)
        for flag in flags
    )


def inspect_backend(binary: str, *, admin_actions: bool = False) -> dict[str, Any]:
    """Check CLI capabilities and authentication without sending a model request."""
    info: dict[str, Any] = {
        "installed": False,
        "binary": None,
        "version": None,
        "stdin_supported": False,
        "json_schema_supported": False,
        "authentication": "unverified",
        "ready": False,
        "admin_available": False,
        "reason": "Antigravity executable not found.",
    }
    located = shutil.which(str(Path(binary).expanduser()))
    if not located or not Path(located).is_file():
        return info
    info.update(installed=True, binary=os.path.abspath(located))
    options = dict(
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        env=backend_environment(),
    )
    try:
        version = subprocess.run([info["binary"], "--version"], **options)
        help_result = subprocess.run([info["binary"], "--help"], **options)
    except (OSError, subprocess.TimeoutExpired):
        info["reason"] = "Antigravity availability check failed or timed out."
        return info

    # Never expose raw CLI output, account identifiers, error text or credentials.
    if version.returncode == 0 and re.fullmatch(r"\d+\.\d+\.\d+", version.stdout.strip()):
        info["version"] = version.stdout.strip()
    if help_result.returncode == 0:
        # agy writes successful --help output to stderr.
        help_text = help_result.stdout + "\n" + help_result.stderr
        info["stdin_supported"] = _has_flags(help_text, REQUIRED_FLAGS)
        info["json_schema_supported"] = _has_flags(help_text, REQUIRED_ADMIN_ACTION_FLAGS)

    if not info["version"]:
        info["reason"] = "Could not check Antigravity CLI version."
        return info
    if not info["stdin_supported"]:
        info["reason"] = "Antigravity lacks required stdin/settings CLI options."
        return info
    if admin_actions and not info["json_schema_supported"]:
        info["reason"] = "Antigravity lacks required --json-schema option for TOTP actions."
        return info

    try:
        models = subprocess.run(
            [info["binary"], "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=25,
            env=backend_environment(),
        )
    except (OSError, subprocess.TimeoutExpired):
        info["reason"] = "Could not check Antigravity authentication."
        return info

    # Strip spinner ANSI/CR fragments before checking for at least one model slug.
    cleaned_stdout = re.sub(r"\r[^\n]*", "", models.stdout or "")
    if models.returncode != 0 or not MODEL_SLUG_LINE_RE.search(cleaned_stdout):
        info["reason"] = "Antigravity is not authenticated. Run agy interactively to log in first."
        return info

    info["authentication"] = "verified"
    info["ready"] = True
    info["admin_available"] = bool(info["json_schema_supported"])
    info["reason"] = (
        "Antigravity CLI ready (strict deny profile; structured action planning options checked)."
        if admin_actions
        else "Antigravity CLI ready (strict deny profile + sandbox)."
    )
    return info


def check_backend(binary: str, *, admin_actions: bool = False) -> str:
    info = inspect_backend(binary, admin_actions=admin_actions)
    if not info["ready"] or (admin_actions and not info["admin_available"]):
        raise ValueError(str(info["reason"]))
    return str(info["binary"])


def session_id(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("conversation_id must be a string or null.")
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise ValueError("conversation_id must be a UUID.") from exc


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
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string.")
    if payload.get("admin_mode") is not False:
        raise ValueError("Antigravity safe backend refuses admin mode.")
    session_id(payload.get("conversation_id"))
    model = payload.get("model")
    if model is not None and (not isinstance(model, str) or MODEL_RE.fullmatch(model) is None):
        raise ValueError("model contains unsupported characters.")
    return payload


def build_command(
    binary: str,
    model: str | None = None,
    conversation_id: str | None = None,
    *,
    json_schema: dict[str, Any] | None = None,
) -> list[str]:
    command = [
        binary,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--sandbox",
        "--settings",
        json.dumps(STRICT_SETTINGS, separators=(",", ":")),
    ]
    if model:
        command.extend(["--model", model])
    if conversation_id:
        command.extend(["--conversation", conversation_id])
    if json_schema is not None:
        command.extend(["--json-schema", json.dumps(json_schema, separators=(",", ":"))])
    return command


def format_stream_input(prompt: str, *, instructions: str | None = None) -> str:
    content = f"{instructions}\n\n{prompt}" if instructions else prompt
    return json.dumps({"event": "user", "message": {"content": content}}) + "\n"


def parse_stream_envelope(stdout: str, stderr: str, returncode: int) -> dict[str, Any]:
    """Extract the terminal `result` payload from `agy --output-format stream-json`."""
    result_obj: dict[str, Any] | None = None
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            payload = event.get("result")
            if isinstance(payload, dict):
                result_obj = payload

    if result_obj is None:
        detail = stderr.strip() or stdout.strip() or f"Antigravity CLI exited with status {returncode}."
        raise ValueError(detail[:1000])

    status = str(result_obj.get("status") or "").upper()
    if returncode != 0 or status != "SUCCESS":
        detail = (
            str(result_obj.get("error") or "").strip()
            or stderr.strip()
            or f"Antigravity CLI failed (status={status or 'UNKNOWN'}, exit={returncode})."
        )
        raise ValueError(detail[:1000])
    return result_obj


def parse_result(stdout: str, stderr: str, returncode: int) -> dict[str, Any]:
    try:
        result_obj = parse_stream_envelope(stdout, stderr, returncode)
    except ValueError as exc:
        return {"error": str(exc)[:1000]}

    response = result_obj.get("response")
    if not isinstance(response, str) or not response.strip():
        return {"error": "Antigravity CLI returned no text result."}
    next_conversation = result_obj.get("conversation_id")
    try:
        validated_session = session_id(next_conversation)
    except ValueError:
        validated_session = None
    return {
        "response": response.strip(),
        "conversation_id": validated_session,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agy-bin", default="agy")
    parser.add_argument("--check", action="store_true", help="Model-free readiness check.")
    parser.add_argument(
        "--check-admin-actions",
        action="store_true",
        help="Also check CLI options required for TOTP-approved structured action planning.",
    )
    parser.add_argument("--diagnose", action="store_true", help="Safe JSON capability report; no model request.")
    args = parser.parse_args()

    if args.check or args.check_admin_actions or args.diagnose:
        info = inspect_backend(args.agy_bin, admin_actions=args.check_admin_actions)
        if args.diagnose:
            print(json.dumps(info))
            return 0 if info["ready"] else 2
        if not info["ready"] or (args.check_admin_actions and not info["admin_available"]):
            print(info["reason"], file=sys.stderr)
            return 2
        print(info["reason"])
        return 0

    try:
        request = read_request()
        conversation_id = session_id(request.get("conversation_id"))
        model = request.get("model")
        binary = str(Path(args.agy_bin).expanduser())
    except ValueError as exc:
        return error(str(exc))

    command = build_command(binary, model, conversation_id)
    stream_input = format_stream_input(
        request["prompt"],
        instructions=None if conversation_id else SAFE_PREAMBLE,
    )
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=backend_environment(),
        )
    except OSError as exc:
        return error(f"Could not start Antigravity CLI: {exc}")

    stdout, stderr = process.communicate(input=stream_input)
    return emit(parse_result(stdout, stderr, process.returncode))


if __name__ == "__main__":
    raise SystemExit(main())
