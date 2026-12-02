#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Idempotent Markdown inbox-note plugin for nostr-agent-bridge."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


MAX_INPUT_BYTES = 100_000
MAX_NOTE_CHARS = 2_000


def emit(payload: dict[str, Any]) -> int:
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


def error(message: str) -> int:
    return emit({"error": message[:1000]})


def help_text(trigger: str) -> str:
    return (
        "📝 Inbox-Note commands:\n"
        f"• {trigger} <text> — append a timestamped note (deduplicated by request_id)\n"
        f"• {trigger} list — show the last 5 notes\n"
        f"• {trigger} help — show this help"
    )


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, help="Absolute path to the Markdown inbox file.")
    args = parser.parse_args()

    note_path = Path(args.file).expanduser()
    if not note_path.is_absolute():
        return error("--file must be an absolute path.")
    if note_path.is_symlink():
        return error("--file must not be a symlink.")

    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        return error("Request exceeds input limit.")
    try:
        req = json.loads(raw)
    except Exception as exc:
        return error(f"Invalid JSON request: {exc}")
    if not isinstance(req, dict):
        return error("Request must be a JSON object.")

    trigger = str(req.get("trigger") or "note").strip() or "note"
    text = str(req.get("args") or "").strip()
    request_id = str(req.get("request_id") or "").strip()
    norm = text.casefold()

    if not text or norm in ("help", "hilfe", "?"):
        return emit({"response": help_text(trigger)})

    if norm in ("list", "liste", "ls"):
        if not note_path.exists():
            return emit({"response": "📝 Inbox is empty."})
        lines = [
            line for line in note_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.startswith("- ")
        ]
        if not lines:
            return emit({"response": "📝 Inbox is empty."})
        return emit({"response": "📝 Latest notes:\n" + "\n".join(lines[-5:])})

    if len(text) > MAX_NOTE_CHARS:
        return error(f"Note is too long (max {MAX_NOTE_CHARS} chars).")

    note_path.parent.mkdir(parents=True, exist_ok=True)
    existing = note_path.read_text(encoding="utf-8", errors="replace") if note_path.exists() else ""
    marker = f"<!-- {request_id} -->" if request_id else ""
    if marker and marker in existing:
        return emit({"response": "📝 Note already saved (duplicate request ignored)."})

    single_line = " ".join(text.splitlines()).strip()
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = f"- [{timestamp}] {single_line}"
    if marker:
        entry = f"{entry} {marker}"

    fd = os.open(note_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(entry + "\n")

    return emit({"response": f"📝 Saved to {note_path.name}:\n{single_line}"})


if __name__ == "__main__":
    raise SystemExit(run())
