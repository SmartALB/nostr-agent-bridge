#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""TOTP-approved Codex plans, executed through the shared deterministic action executor."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import action_executor as executor
from action_executor import (
    ACTIONS,
    MAX_CONTENT,
    MAX_LIST_ENTRIES,
    MAX_OPERATIONS,
    PLAN_SCHEMA,
    UNIT_RE,
    build_planner_instructions,
    check_scope_prerequisites,
    check_target,
    execute_plan,
    list_directory_entries,
    open_directory,
    read_action_request as read_request,
    read_regular_file,
    scope_path,
    service_environment,
    systemd_command,
    target_dir,
    target_name,
    unit_search_paths,
    validate_effective_units,
    validate_plan,
    validate_scope,
    validate_unit,
    write_atomic,
)
import codex_backend as codex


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
    parser.add_argument("--codex-bin", default="codex")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        request = None if args.check else read_request()
        workspace, services = validate_scope(args.allow_dir, args.allow_service, args.protect_dir)
        binary = codex.check_backend(args.codex_bin)
        if args.check:
            check_scope_prerequisites(workspace, services)
            print("Codex actions ready: explicit workspace/services, TOTP approval required.")
            return 0
        assert request is not None
        with tempfile.TemporaryDirectory(prefix="nostr-action-plan-") as tmp:
            schema = Path(tmp) / "schema.json"
            schema.write_text(json.dumps(PLAN_SCHEMA), encoding="utf-8")
            final_message = Path(tmp) / "final-message.json"
            command = codex.build_command(binary, request.get("model"))
            command[-1:-1] = ["--output-schema", str(schema), "--output-last-message", str(final_message)]
            instructions = build_planner_instructions(workspace, services)
            for i, value in enumerate(command):
                if value.startswith("developer_instructions="):
                    command[i] = "developer_instructions=" + json.dumps(instructions)
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=codex.backend_environment(),
            )
            stdout, _ = process.communicate(input=request["prompt"])
            result = codex.parse_result(stdout, process.returncode)
            if "error" in result:
                raise ValueError(result["error"])
            with final_message.open(encoding="utf-8") as handle:
                final = handle.read(MAX_CONTENT * MAX_OPERATIONS + 100_001)
            if len(final.encode()) > MAX_CONTENT * MAX_OPERATIONS + 100_000:
                raise ValueError("Action plan exceeds output limit.")
            plan = json.loads(final)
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
