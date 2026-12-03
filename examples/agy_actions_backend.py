#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""TOTP-approved Antigravity plans, executed through the shared deterministic action executor."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from action_executor import (
    MAX_CONTENT,
    MAX_OPERATIONS,
    PLAN_SCHEMA,
    build_planner_instructions,
    check_scope_prerequisites,
    execute_plan,
    read_action_request,
    validate_scope,
)
import agy_backend as agy


def parse_plan(stdout: str, stderr: str, returncode: int) -> Any:
    if len(stdout.encode("utf-8")) > MAX_CONTENT * MAX_OPERATIONS + 200_000:
        raise ValueError("Action plan exceeds output limit.")
    envelope = agy.parse_stream_envelope(stdout, stderr, returncode)
    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        return structured
    raw_result = envelope.get("response")
    if isinstance(raw_result, str) and raw_result.strip():
        try:
            return json.loads(raw_result)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Antigravity CLI did not return a valid JSON action plan: {exc}") from None
    raise ValueError("Antigravity CLI returned no structured action plan.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-dir", required=True)
    parser.add_argument("--allow-service", action="append", default=[])
    parser.add_argument(
        "--protect-dir",
        action="append",
        default=[],
        help="Operator-supplied bridge config/state/install directory to exclude.",
    )
    parser.add_argument("--agy-bin", default="agy")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        request = None if args.check else read_action_request()
        workspace, services = validate_scope(args.allow_dir, args.allow_service, args.protect_dir)
        binary = agy.check_backend(args.agy_bin, admin_actions=True)
        if args.check:
            check_scope_prerequisites(workspace, services)
            print("Antigravity actions ready: explicit workspace/services, TOTP approval required.")
            return 0
        assert request is not None
        instructions = build_planner_instructions(workspace, services)
        command = agy.build_command(binary, request.get("model"), json_schema=PLAN_SCHEMA)
        stream_input = agy.format_stream_input(request["prompt"], instructions=instructions)
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=agy.backend_environment(),
        )
        stdout, stderr = process.communicate(input=stream_input)
        plan = parse_plan(stdout, stderr, process.returncode)
        response = execute_plan(plan, workspace, services)
        print(json.dumps({"response": response, "conversation_id": None}))
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        if args.check:
            print(str(exc)[:1000], file=sys.stderr)
            return 2
        print(
            json.dumps(
                {
                    "error": str(exc)[:800]
                    + " No automatic retry; inspect state because earlier operations may have completed."
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
