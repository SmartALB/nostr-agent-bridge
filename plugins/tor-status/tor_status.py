#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only local Tor ControlPort / ControlSocket inspection plugin."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
from pathlib import Path
from typing import Any


MAX_INPUT_BYTES = 100_000
MAX_CONTROL_LINE_BYTES = 8192
MAX_CONTROL_LINES = 2000
CONTROL_TIMEOUT_SECONDS = 5.0
MAX_LIST_ITEMS = 12

SAFECOOKIE_SERVER_KEY = b"Tor safe cookie authentication server-to-controller hash"
SAFECOOKIE_CLIENT_KEY = b"Tor safe cookie authentication controller-to-server hash"

ONION_HOST_RE = re.compile(r"\b([a-z2-7]{16,56})\.onion\b", re.IGNORECASE)
BOOTSTRAP_RE = re.compile(r"PROGRESS=(\d+)\s+TAG=([^\s]+)(?:\s+SUMMARY=\"([^\"]+)\")?")


def emit(payload: dict[str, Any]) -> int:
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


def error(message: str) -> int:
    return emit({"error": message[:1000]})


def validate_loopback_host(raw_host: str) -> str:
    cleaned = raw_host.strip()
    if cleaned.lower() == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(f"--host must be a loopback IP address: {raw_host!r}") from exc
    if not addr.is_loopback:
        raise ValueError(f"--host must be a loopback address (got {raw_host!r}).")
    return str(addr)


def validate_port(raw_port: int) -> int:
    if not (1 <= raw_port <= 65535):
        raise ValueError(f"--port must be between 1 and 65535 (got {raw_port}).")
    return raw_port


def redact_onion(text: str) -> str:
    def _mask(match: re.Match[str]) -> str:
        addr = match.group(1)
        return f"{addr[:8]}….onion"

    return ONION_HOST_RE.sub(_mask, text)


def format_bytes(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def format_duration(seconds: int) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


class TorControlError(RuntimeError):
    """Raised when the Tor ControlPort cannot be queried or authenticated."""


class TorControlClient:
    """Minimal read-only Tor ControlPort client (stdlib only)."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 9051,
        unix_socket: str | None = None,
        cookie_file: str | None = None,
        timeout: float = CONTROL_TIMEOUT_SECONDS,
    ) -> None:
        self.host = validate_loopback_host(host)
        self.port = validate_port(port)
        self.unix_socket = unix_socket.strip() if unix_socket else None
        self.cookie_file = cookie_file.strip() if cookie_file else None
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._rfile: Any = None

    def __enter__(self) -> TorControlClient:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def connect(self) -> None:
        try:
            if self.unix_socket:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(self.timeout)
                sock.connect(self.unix_socket)
            else:
                sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                sock.settimeout(self.timeout)
        except OSError as exc:
            target = self.unix_socket or f"{self.host}:{self.port}"
            raise TorControlError(f"Could not connect to Tor ControlPort ({target}): {exc}") from exc
        self._sock = sock
        self._rfile = sock.makefile("rb")
        self._authenticate()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_raw("QUIT\r\n")
            except OSError:
                pass
        if self._rfile is not None:
            try:
                self._rfile.close()
            except OSError:
                pass
            self._rfile = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _send_raw(self, command: str) -> None:
        assert self._sock is not None
        self._sock.sendall(command.encode("ascii"))

    def _readline(self) -> str:
        assert self._rfile is not None
        raw = self._rfile.readline(MAX_CONTROL_LINE_BYTES + 1)
        if not raw:
            raise TorControlError("Tor ControlPort closed the connection unexpectedly.")
        if len(raw) > MAX_CONTROL_LINE_BYTES:
            raise TorControlError("Tor ControlPort response line exceeded size limit.")
        return raw.decode("utf-8", errors="replace").rstrip("\r\n")

    def _command(self, cmd: str) -> tuple[int, list[str]]:
        """Send one read-only control command and collect reply lines."""
        self._send_raw(f"{cmd}\r\n")
        lines: list[str] = []
        status = 0
        for _ in range(MAX_CONTROL_LINES):
            line = self._readline()
            if len(line) < 4 or not line[:3].isdigit():
                raise TorControlError(f"Malformed Tor ControlPort response: {line[:80]!r}")
            status = int(line[:3])
            sep = line[3]
            body = line[4:]
            if sep == "+":
                data_lines: list[str] = []
                for _ in range(MAX_CONTROL_LINES):
                    dline = self._readline()
                    if dline == ".":
                        break
                    if dline.startswith(".."):
                        dline = dline[1:]
                    data_lines.append(dline)
                lines.append(body + "\n" + "\n".join(data_lines) if data_lines else body)
                continue
            lines.append(body)
            if sep == " ":
                return status, lines
            if sep != "-":
                raise TorControlError(f"Unexpected Tor ControlPort separator: {sep!r}")
        raise TorControlError("Tor ControlPort response exceeded maximum line count.")

    def _parse_protocolinfo(self) -> tuple[set[str], str | None]:
        status, lines = self._command("PROTOCOLINFO 1")
        if status != 250:
            raise TorControlError(f"Tor PROTOCOLINFO failed (status {status}).")
        methods: set[str] = set()
        cookie_path: str | None = None
        for line in lines:
            if not line.startswith("AUTH "):
                continue
            m_methods = re.search(r"METHODS=([^\s]+)", line)
            if m_methods:
                methods = {m.strip().upper() for m in m_methods.group(1).split(",") if m.strip()}
            m_cookie = re.search(r'COOKIEFILE="((?:[^"\\]|\\.)*)"', line)
            if m_cookie:
                cookie_path = m_cookie.group(1).replace('\\"', '"').replace("\\\\", "\\")
        return methods, cookie_path

    def _read_cookie(self, detected_path: str | None) -> bytes:
        path_str = self.cookie_file or detected_path
        if not path_str:
            raise TorControlError(
                "Tor requires cookie authentication, but no cookie file path was reported. "
                "Pass --cookie /path/to/control.authcookie."
            )
        path = Path(path_str)
        try:
            data = path.read_bytes()
        except PermissionError as exc:
            raise TorControlError(
                f"Cannot read Tor auth cookie at {path} (permission denied). "
                "Add the bridge user to the Tor group (e.g. debian-tor) or grant read access."
            ) from exc
        except OSError as exc:
            raise TorControlError(f"Cannot read Tor auth cookie at {path}: {exc}") from exc
        if len(data) != 32:
            raise TorControlError(f"Unexpected Tor auth cookie size ({len(data)} bytes) at {path}.")
        return data

    def _authenticate(self) -> None:
        methods, detected_cookie = self._parse_protocolinfo()
        if "SAFECOOKIE" in methods:
            cookie = self._read_cookie(detected_cookie)
            client_nonce = secrets.token_bytes(32)
            status, lines = self._command(f"AUTHCHALLENGE SAFECOOKIE {client_nonce.hex().upper()}")
            if status != 250 or not lines:
                raise TorControlError(f"Tor SAFECOOKIE challenge failed (status {status}).")
            challenge_line = lines[0]
            m_sh = re.search(r"SERVERHASH=([0-9A-Fa-f]{64})", challenge_line)
            m_sn = re.search(r"SERVERNONCE=([0-9A-Fa-f]{64})", challenge_line)
            if not m_sh or not m_sn:
                raise TorControlError("Tor SAFECOOKIE challenge returned invalid parameters.")
            server_hash = bytes.fromhex(m_sh.group(1))
            server_nonce = bytes.fromhex(m_sn.group(1))
            expected_server = hmac.new(
                SAFECOOKIE_SERVER_KEY,
                cookie + client_nonce + server_nonce,
                hashlib.sha256,
            ).digest()
            if not hmac.compare_digest(server_hash, expected_server):
                raise TorControlError("Tor SAFECOOKIE server hash verification failed.")
            client_hash = hmac.new(
                SAFECOOKIE_CLIENT_KEY,
                cookie + client_nonce + server_nonce,
                hashlib.sha256,
            ).hexdigest().upper()
            auth_status, _ = self._command(f"AUTHENTICATE {client_hash}")
            if auth_status != 250:
                raise TorControlError(f"Tor SAFECOOKIE authentication rejected (status {auth_status}).")
            return

        if "COOKIE" in methods:
            cookie = self._read_cookie(detected_cookie)
            auth_status, _ = self._command(f"AUTHENTICATE {cookie.hex().upper()}")
            if auth_status != 250:
                raise TorControlError(f"Tor COOKIE authentication rejected (status {auth_status}).")
            return

        if "NULL" in methods or not methods:
            auth_status, _ = self._command("AUTHENTICATE")
            if auth_status != 250:
                raise TorControlError(f"Tor NULL authentication rejected (status {auth_status}).")
            return

        raise TorControlError(
            f"Unsupported Tor ControlPort auth methods: {', '.join(sorted(methods))}. "
            "Enable CookieAuthentication 1 in torrc."
        )

    def get_info(self, key: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9._/-]+", key):
            raise ValueError(f"Invalid GETINFO key: {key!r}")
        status, lines = self._command(f"GETINFO {key}")
        if status != 250:
            raise TorControlError(f"GETINFO {key} failed (status {status}).")
        prefix = f"{key}="
        for line in lines:
            if line.startswith(prefix):
                return line[len(prefix):].strip()
        return ""


def parse_circuits(raw: str) -> list[dict[str, Any]]:
    circuits: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        circ_id, state = parts[0], parts[1]
        hops: list[str] = []
        purpose = ""
        rest_start = 2
        if len(parts) > 2 and not "=" in parts[2]:
            for raw_hop in parts[2].split(","):
                if "~" in raw_hop:
                    hops.append(raw_hop.split("~", 1)[1])
                elif "=" in raw_hop:
                    hops.append(raw_hop.split("=", 1)[1])
                else:
                    hops.append(raw_hop.lstrip("$")[:8])
            rest_start = 3
        for token in parts[rest_start:]:
            if token.startswith("PURPOSE="):
                purpose = token.split("=", 1)[1]
        circuits.append({"id": circ_id, "state": state, "hops": hops, "purpose": purpose or "GENERAL"})
    return circuits


def parse_streams(raw: str) -> list[dict[str, str]]:
    streams: list[dict[str, str]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        streams.append(
            {
                "id": parts[0],
                "state": parts[1],
                "circuit": parts[2],
                "target": redact_onion(parts[3]),
            }
        )
    return streams


def parse_orconns(raw: str) -> list[dict[str, str]]:
    peers: list[dict[str, str]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        target, state = parts[0], parts[1]
        if "~" in target:
            label = target.split("~", 1)[1]
        elif "=" in target:
            label = target.split("=", 1)[1]
        else:
            label = target.lstrip("$")[:12]
        peers.append({"label": label, "state": state})
    return peers


def format_status(client: TorControlClient) -> str:
    version = client.get_info("version") or "unknown"
    bootstrap_raw = client.get_info("status/bootstrap-phase")
    m_boot = BOOTSTRAP_RE.search(bootstrap_raw)
    if m_boot:
        pct, tag, summary = m_boot.group(1), m_boot.group(2), m_boot.group(3)
        bootstrap = f"{pct}% ({summary or tag})"
    else:
        bootstrap = bootstrap_raw or "unknown"

    uptime_raw = client.get_info("uptime")
    uptime = format_duration(int(uptime_raw)) if uptime_raw.isdigit() else "unknown"
    liveness = client.get_info("network-liveness") or "unknown"
    read_raw = client.get_info("traffic/read")
    written_raw = client.get_info("traffic/written")
    traffic = (
        f"↓ {format_bytes(int(read_raw))} / ↑ {format_bytes(int(written_raw))}"
        if read_raw.isdigit() and written_raw.isdigit()
        else "unknown"
    )

    circuits = parse_circuits(client.get_info("circuit-status"))
    built_circuits = [c for c in circuits if c["state"] == "BUILT"]
    streams = parse_streams(client.get_info("stream-status"))
    peers = parse_orconns(client.get_info("orconn-status"))
    connected_peers = [p for p in peers if p["state"] == "CONNECTED"]

    lines = [
        f"🧅 Tor {version}",
        f"• Bootstrap: {bootstrap}",
        f"• Network: {liveness} | Uptime: {uptime}",
        f"• Traffic: {traffic}",
        f"• Circuits: {len(built_circuits)} built ({len(circuits)} total)",
        f"• Streams: {len(streams)} open",
        f"• Relay peers: {len(connected_peers)} connected ({len(peers)} total)",
    ]
    return "\n".join(lines)


def format_circuits(client: TorControlClient) -> str:
    circuits = parse_circuits(client.get_info("circuit-status"))
    built = [c for c in circuits if c["state"] == "BUILT"]
    if not built:
        return f"🧅 No built Tor circuits right now ({len(circuits)} total)."
    lines = [f"🧅 Active Tor circuits ({len(built)} built):"]
    for circ in built[:MAX_LIST_ITEMS]:
        hop_str = " → ".join(circ["hops"]) if circ["hops"] else "(no hops)"
        lines.append(f"• #{circ['id']} [{circ['purpose']}] {hop_str}")
    if len(built) > MAX_LIST_ITEMS:
        lines.append(f"… and {len(built) - MAX_LIST_ITEMS} more.")
    return "\n".join(lines)


def format_streams(client: TorControlClient) -> str:
    streams = parse_streams(client.get_info("stream-status"))
    if not streams:
        return "🧅 No open Tor streams right now."
    lines = [f"🧅 Open Tor streams ({len(streams)}):"]
    for st in streams[:MAX_LIST_ITEMS]:
        lines.append(f"• #{st['id']} [{st['state']}] circ #{st['circuit']} → {st['target']}")
    if len(streams) > MAX_LIST_ITEMS:
        lines.append(f"… and {len(streams) - MAX_LIST_ITEMS} more.")
    return "\n".join(lines)


def format_peers(client: TorControlClient) -> str:
    peers = parse_orconns(client.get_info("orconn-status"))
    connected = [p for p in peers if p["state"] == "CONNECTED"]
    if not connected:
        return f"🧅 No connected Tor relay peers right now ({len(peers)} total)."
    lines = [f"🧅 Connected Tor relay peers ({len(connected)}):"]
    for peer in connected[:MAX_LIST_ITEMS]:
        lines.append(f"• {peer['label']} ({peer['state']})")
    if len(connected) > MAX_LIST_ITEMS:
        lines.append(f"… and {len(connected) - MAX_LIST_ITEMS} more.")
    return "\n".join(lines)


def format_help(trigger: str) -> str:
    return "\n".join(
        [
            "🧅 Tor status commands (read-only):",
            f"• {trigger} [status] — version, bootstrap, uptime, traffic & counts",
            f"• {trigger} circuits — list active built circuits",
            f"• {trigger} streams — list open streams (onion addresses redacted)",
            f"• {trigger} peers — list connected Tor relay peers",
            f"• {trigger} help — show this help",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only local Tor status plugin for nostr-agent-bridge.")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback Tor ControlPort host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=9051, help="Tor ControlPort TCP port (default: 9051).")
    parser.add_argument("--socket", dest="unix_socket", default=None, help="Optional Tor ControlSocket Unix path.")
    parser.add_argument("--cookie", dest="cookie_file", default=None, help="Optional Tor auth cookie file path.")
    args = parser.parse_args(argv)

    try:
        host = validate_loopback_host(args.host)
        port = validate_port(args.port)
    except ValueError as exc:
        return error(str(exc))

    raw = sys.stdin.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        return error("Plugin input exceeded size limit.")
    try:
        req = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return error("Invalid JSON input.")
    if not isinstance(req, dict):
        return error("Plugin input must be a JSON object.")

    trigger = str(req.get("trigger") or "tor").strip() or "tor"
    plugin_args = str(req.get("args") or "").strip()
    sub = plugin_args.split()[0].casefold() if plugin_args else "status"

    if sub in ("help", "hilfe", "-h", "--help"):
        return emit({"response": format_help(trigger)})

    if sub not in ("status", "circuits", "circuit", "circ", "streams", "stream", "peers", "connections", "conns", "orconn"):
        return emit({"response": f"Unknown subcommand '{sub}'.\n\n{format_help(trigger)}"})

    try:
        with TorControlClient(
            host=host,
            port=port,
            unix_socket=args.unix_socket,
            cookie_file=args.cookie_file,
        ) as client:
            if sub == "status":
                return emit({"response": format_status(client)})
            if sub in ("circuits", "circuit", "circ"):
                return emit({"response": format_circuits(client)})
            if sub in ("streams", "stream"):
                return emit({"response": format_streams(client)})
            return emit({"response": format_peers(client)})
    except TorControlError as exc:
        return error(str(exc))
    except Exception as exc:
        return error(f"Tor status error: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
