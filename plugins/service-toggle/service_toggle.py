#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Allowlisted, TOTP-gated systemd --user service controller plugin."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Any


MAX_INPUT_BYTES = 100_000
SERVICE_RE = re.compile(r"^[A-Za-z0-9@._-]{1,128}$")


def emit(payload: dict[str, Any]) -> int:
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


def error(message: str) -> int:
    return emit({"error": message[:1000]})


def help_text(trigger: str, allowed: list[str]) -> str:
    return (
        "⚙️ Service-Toggle commands:\n"
        f"• {trigger} list — list allowlisted user services\n"
        f"• {trigger} status <service> — show active state\n"
        f"• {trigger} start <service> — start service (requires TOTP)\n"
        f"• {trigger} stop <service> — stop service (requires TOTP)\n"
        f"• {trigger} restart <service> — restart service (requires TOTP)\n"
        f"Allowed services: {', '.join(allowed)}"
    )


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-service",
        action="append",
        required=True,
        help="Allowlisted systemd --user unit name (repeatable).",
    )
    parser.add_argument("--systemctl-bin", default="systemctl")
    args = parser.parse_args()

    allowed: list[str] = []
    for raw_svc in args.allow_service:
        svc = raw_svc.strip()
        if SERVICE_RE.fullmatch(svc) is None:
            return error(f"Invalid service name in --allow-service: {svc!r}")
        if svc not in allowed:
            allowed.append(svc)

    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        return error("Request exceeds input limit.")
    try:
        req = json.loads(raw)
    except Exception as exc:
        return error(f"Invalid JSON request: {exc}")
    if not isinstance(req, dict):
        return error("Request must be a JSON object.")

    trigger = str(req.get("trigger") or "svc").strip() or "svc"
    raw_args = str(req.get("args") or "").strip()
    admin_approved = req.get("admin_approved") is True
    parts = raw_args.split()
    action = parts[0].casefold() if parts else "help"

    if action in ("help", "hilfe", "?"):
        return emit({"response": help_text(trigger, allowed)})
    if action in ("list", "liste", "ls"):
        return emit({"response": "⚙️ Allowlisted services:\n" + "\n".join(f"• {s}" for s in allowed)})

    if action not in ("status", "start", "stop", "restart"):
        return error(f"Unsupported action '{action}'. Use: list, status, start, stop, restart.")
    if len(parts) != 2:
        return error(f"Usage: {trigger} {action} <service>")

    service = parts[1].strip()
    if service not in allowed:
        return error(f"Service '{service}' is not allowlisted.")
    if action in ("start", "stop", "restart") and not admin_approved:
        return error(
            f"Action '{action}' requires TOTP approval (configure totp_subcommands or requires_totp=true in plugins.json)."
        )

    cmd = (
        [args.systemctl_bin, "--user", "is-active", service]
        if action == "status"
        else [args.systemctl_bin, "--user", action, service]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    except OSError as exc:
        return error(f"Could not run systemctl: {exc}")

    if action == "status":
        state = (proc.stdout.strip() or proc.stderr.strip() or "unknown")
        return emit({"response": f"⚙️ {service}: {state}"})
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit status {proc.returncode}"
        return error(f"systemctl {action} {service} failed: {detail}")
    return emit({"response": f"✅ {service}: {action} succeeded."})


if __name__ == "__main__":
    raise SystemExit(run())
