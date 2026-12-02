#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Minimal command-backend example. Do not use this as a real AI backend."""

import json
import sys


request = json.load(sys.stdin)
prompt = str(request.get("prompt") or "")
json.dump(
    {
        "response": f"Echo backend received {len(prompt)} characters.",
        "conversation_id": request.get("conversation_id"),
    },
    sys.stdout,
)
sys.stdout.write("\n")
