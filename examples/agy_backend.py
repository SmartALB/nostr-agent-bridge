#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Capability-gated Antigravity adapter; no verified execution profile yet.

The legacy AGENT_BACKEND=agy path is deliberately not reused. Help/version
discovery is not proof of effective permissions, authentication or sandboxing.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

BLOCKED_REASON = (
    "Antigravity execution blocked: authentication, inherited customizations "
    "and effective permission/sandbox isolation are not verified. See docs/antigravity.md."
)
REQUIRED_FLAGS = ("--input-format", "--output-format", "--disable-slash-commands", "--settings", "--sandbox")


def backend_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL") if key in os.environ}


def inspect_backend(binary: str) -> dict:
    info = {
        "installed": False, "binary": None, "version": None,
        "stdin_supported": False, "authentication": "unverified",
        "ready": False, "admin_available": False, "reason": BLOCKED_REASON,
    }
    located = shutil.which(str(Path(binary).expanduser()))
    if not located or not Path(located).is_file():
        info["reason"] = "Antigravity executable not found."
        return info
    info.update(installed=True, binary=os.path.abspath(located))
    options = dict(stdin=subprocess.DEVNULL, capture_output=True, text=True,
                   timeout=15, env=backend_environment())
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
        # agy 1.5.22 writes successful --help output to stderr.
        help_text = help_result.stdout + "\n" + help_result.stderr
        info["stdin_supported"] = all(
            re.search(re.escape(flag) + r"(?=[\s,=]|$)", help_text)
            for flag in REQUIRED_FLAGS
        )
    if not info["stdin_supported"]:
        info["reason"] = "Antigravity lacks required stdin/settings CLI options."
    # There is intentionally no version/flag-based shortcut to ready=True.
    # Add an execution profile only after its full security boundary is verified.
    return info


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agy-bin", default="agy")
    parser.add_argument("--check", action="store_true", help="Model-free readiness check.")
    parser.add_argument("--diagnose", action="store_true", help="Safe JSON capability report; no model request.")
    args = parser.parse_args()
    if args.check or args.diagnose:
        info = inspect_backend(args.agy_bin)
        if args.diagnose:
            print(json.dumps(info))
        else:
            print(info["reason"], file=sys.stderr)
        return 2
    # Do not read or forward a DM, run a CLI, or fall back to the legacy path.
    print(json.dumps({"error": BLOCKED_REASON}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
