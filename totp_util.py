#!/usr/bin/env python3
"""Minimal RFC 6238 TOTP (SHA-1, 6 digits, configurable period) using stdlib."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


def generate_base32_secret(num_bytes: int = 20) -> str:
    return base64.b32encode(secrets.token_bytes(num_bytes)).decode("ascii").rstrip("=")


def _normalize_secret(secret_b32: str) -> bytes:
    cleaned = "".join(secret_b32.strip().upper().split())
    pad_len = (-len(cleaned)) % 8
    return base64.b32decode(cleaned + ("=" * pad_len), casefold=True)


def totp_at(secret_b32: str, counter: int, digits: int = 6) -> str:
    key = _normalize_secret(secret_b32)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10**digits)).zfill(digits)


def verify_totp(
    secret_b32: str,
    code: str,
    *,
    last_used_step: int = -1,
    window: int = 1,
    period: int = 30,
    now: float | None = None,
) -> tuple[bool, int]:
    """Verify a 6-digit TOTP code with replay protection.

    Returns (is_valid, matched_step).
    """
    cleaned = code.strip().replace(" ", "").replace("-", "")
    if len(cleaned) != 6 or not cleaned.isdigit():
        return False, -1

    ts = time.time() if now is None else now
    current_step = int(ts // period)
    for delta in range(-window, window + 1):
        step = current_step + delta
        if step < 0:
            continue
        expected = totp_at(secret_b32, step)
        if hmac.compare_digest(expected, cleaned):
            if step <= last_used_step:
                return False, -1
            return True, step
    return False, -1


def build_otpauth_uri(
    secret_b32: str,
    account: str = "admin",
    issuer: str = "Nostr-Agent-Bridge",
    period: int = 30,
) -> str:
    label = quote(f"{issuer}:{account}")
    iss = quote(issuer)
    return f"otpauth://totp/{label}?secret={secret_b32}&issuer={iss}&algorithm=SHA1&digits=6&period={period}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a TOTP secret and otpauth URI for admin mode.")
    parser.add_argument(
        "--generate",
        action="store_true",
        help="Generate a new Base32 TOTP secret and otpauth:// URI.",
    )
    parser.add_argument("--period", type=int, default=30, help="TOTP step period in seconds (default: 30).")
    parser.add_argument("--account", default="admin", help="Account label for the otpauth URI.")
    parser.add_argument("--issuer", default="Nostr-Agent-Bridge", help="Issuer label for the otpauth URI.")
    args = parser.parse_args(argv)
    if not args.generate:
        parser.print_help()
        return 0
    if args.period < 15 or args.period > 300:
        parser.error("--period must be between 15 and 300 seconds.")
    secret = generate_base32_secret()
    uri = build_otpauth_uri(secret, account=args.account, issuer=args.issuer, period=args.period)
    print(f"NOSTR_ADMIN_TOTP_SECRET={secret}")
    print(f"NOSTR_ADMIN_TOTP_PERIOD={args.period}")
    print(f"OTPAUTH_URI={uri}")
    if args.period == 30:
        print(
            "Tip: If 30s feels rushed over mobile Nostr relays, you can use a longer period "
            "(e.g. --period 60) with a flexible authenticator app such as KeePassXC, KeePassDX, or Aegis."
        )
    else:
        print(
            "Note: Custom TOTP periods require a flexible authenticator app such as "
            "KeePassXC, KeePassDX, or Aegis (some apps hardcode 30 seconds)."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
