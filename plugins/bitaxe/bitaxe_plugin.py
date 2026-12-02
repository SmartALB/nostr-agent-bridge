#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Local Bitaxe (AxeOS REST API) status and TOTP-gated restart plugin."""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
import urllib.error
import urllib.request
from typing import Any


MAX_INPUT_BYTES = 100_000
MAX_HTTP_BYTES = 65_536
HTTP_TIMEOUT_SECONDS = 6


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def emit(payload: dict[str, Any]) -> int:
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


def error(message: str) -> int:
    return emit({"error": message[:1000]})


def validate_lan_ip(raw_host: str) -> str:
    try:
        addr = ipaddress.ip_address(raw_host.strip())
    except ValueError as exc:
        raise ValueError(f"--host must be a valid IPv4 address: {raw_host!r}") from exc
    if addr.version != 4:
        raise ValueError("--host must be an IPv4 address.")
    if not addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast:
        raise ValueError(f"--host must be a private LAN IPv4 address: {raw_host!r}")
    return str(addr)


def http_json(url: str, *, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read(MAX_HTTP_BYTES + 1)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"AxeOS request failed: {exc.reason}") from exc
    except OSError as exc:
        raise RuntimeError(f"AxeOS request failed: {exc}") from exc
    if len(raw) > MAX_HTTP_BYTES:
        raise RuntimeError("AxeOS response exceeded size limit.")
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"AxeOS returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("AxeOS returned a non-object JSON payload.")
    return parsed


def format_hashrate(ghs: float) -> str:
    if ghs >= 1000.0:
        return f"{ghs / 1000.0:.2f} TH/s"
    return f"{ghs:.1f} GH/s"


def format_uptime(seconds: Any) -> str:
    try:
        secs = int(seconds)
    except (TypeError, ValueError):
        return "-"
    if secs < 0:
        return "-"
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def format_status(host: str, info: dict[str, Any]) -> str:
    hostname = str(info.get("hostname") or host)
    model = str(info.get("ASICModel") or "Bitaxe")
    version = str(info.get("version") or "?")
    hr_now = float(info.get("hashRate") or 0.0)
    power = float(info.get("power") or 0.0)
    eff = f"{power / (hr_now / 1000.0):.1f} J/TH" if hr_now > 0 and power > 0 else "-"
    temp = info.get("temp")
    vr_temp = info.get("vrTemp")
    fan_rpm = info.get("fanrpm")
    accepted = info.get("sharesAccepted")
    rejected = info.get("sharesRejected")
    best_diff = info.get("bestDiff") or info.get("bestSessionDiff") or "-"
    uptime = format_uptime(info.get("uptimeSeconds"))

    warnings: list[str] = []
    if isinstance(temp, (int, float)) and temp >= 65:
        warnings.append(f"High ASIC temp: {temp:.1f}°C")
    if isinstance(vr_temp, (int, float)) and vr_temp >= 70:
        warnings.append(f"High VR temp: {vr_temp:.1f}°C")

    temp_str = f"{float(temp):.1f}°C" if isinstance(temp, (int, float)) else "-"
    vr_str = f"{float(vr_temp):.1f}°C" if isinstance(vr_temp, (int, float)) else "-"
    fan_str = f"{int(fan_rpm)} RPM" if isinstance(fan_rpm, (int, float)) else "-"
    shares_str = f"{accepted} / {rejected}" if accepted is not None else "-"

    lines = [
        f"⛏️ {hostname} ({model}, AxeOS {version})",
        f"• Hashrate: {format_hashrate(hr_now)}",
        f"• Power: {power:.1f} W ({eff})",
        f"• Temp: ASIC {temp_str} | VR {vr_str} | Fan {fan_str}",
        f"• Shares (acc/rej): {shares_str} | Best diff: {best_diff}",
        f"• Uptime: {uptime}",
    ]
    if warnings:
        lines.append("⚠️ " + " | ".join(warnings))
    return "\n".join(lines)


def help_text(trigger: str) -> str:
    return (
        "⛏️ Bitaxe commands:\n"
        f"• {trigger} / {trigger} status — show live hashrate, power, temps, and shares\n"
        f"• {trigger} restart — restart the miner (requires requires_totp=true)\n"
        f"• {trigger} help — show this help"
    )


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Private LAN IPv4 address of the Bitaxe.")
    args = parser.parse_args()

    try:
        host = validate_lan_ip(args.host)
    except ValueError as exc:
        return error(str(exc))

    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        return error("Request exceeds input limit.")
    try:
        req = json.loads(raw)
    except Exception as exc:
        return error(f"Invalid JSON request: {exc}")
    if not isinstance(req, dict):
        return error("Request must be a JSON object.")

    trigger = str(req.get("trigger") or "bitaxe").strip() or "bitaxe"
    raw_args = str(req.get("args") or "").strip().casefold()
    admin_approved = req.get("admin_approved") is True

    if raw_args in ("help", "hilfe", "?"):
        return emit({"response": help_text(trigger)})

    if raw_args in ("", "status", "info"):
        try:
            info = http_json(f"http://{host}/api/system/info")
        except RuntimeError as exc:
            return error(str(exc))
        return emit({"response": format_status(host, info)})

    if raw_args in ("restart", "reboot", "neustart"):
        if not admin_approved:
            return error("Action 'restart' requires TOTP approval (set requires_totp=true in plugins.json).")
        try:
            http_json(f"http://{host}/api/system/restart", method="POST", payload={})
        except RuntimeError as exc:
            return error(str(exc))
        return emit({"response": f"🔄 Restart requested for Bitaxe at {host}."})

    return error(f"Unsupported bitaxe command '{raw_args}'. Use: status, restart, help.")


if __name__ == "__main__":
    raise SystemExit(run())
