#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Fingerprint-pinned LocalSend routing with LAN-first/Tailscale fallback."""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("LOCALSEND_HOME", str(Path.home())))
CLI = Path(
    os.environ.get("LOCALSEND_PINNED_CLI", "/usr/local/libexec/localsend-cli-pinned")
)
REGISTRY = Path(
    os.environ.get(
        "LOCALSEND_DEVICE_REGISTRY",
        "/etc/nostr-localsend/devices.json",
    )
)
OUTBOX = Path(os.environ.get("LOCALSEND_OUTBOX", str(HOME / "LocalSend-Outbox")))
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
LOCK_FILE = RUNTIME_DIR / "nostr-localsend.lock"
MAX_FILE_BYTES = 1024 * 1024 * 1024
PORT = 53317


class ControlError(RuntimeError):
    pass


def run(
    args: list[str], *, timeout: int = 20
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
        env={**os.environ, "HOME": str(HOME)},
    )


def load_registry() -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ControlError(f"Geräteregistrierung kann nicht gelesen werden: {exc}") from exc
    if not isinstance(raw, dict):
        raise ControlError("Geräteregistrierung muss ein JSON-Objekt sein.")
    if raw.get("schema_version") != 1 or not isinstance(raw.get("devices"), dict):
        raise ControlError("Ungültiges Format der Geräteregistrierung.")
    devices: dict[str, dict[str, Any]] = {}
    for key, item in raw["devices"].items():
        if (
            not isinstance(key, str)
            or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", key) is None
            or not isinstance(item, dict)
            or not isinstance(item.get("display_name"), str)
            or not isinstance(item.get("fingerprint"), str)
            or len(item["fingerprint"]) != 64
            or any(char not in "0123456789abcdefABCDEF" for char in item["fingerprint"])
            or not isinstance(item.get("lan_ips", []), list)
            or not isinstance(item.get("tailscale_hostname", ""), str)
        ):
            raise ControlError(f"Ungültiger Geräteeintrag: {key!r}")
        normalized_key = key.casefold()
        if normalized_key in devices:
            raise ControlError(f"Mehrdeutiger Geräteschlüssel: {key!r}")
        devices[normalized_key] = {
            **item,
            "fingerprint": item["fingerprint"].upper(),
        }
    return devices


def visible_outbox_files() -> list[Path]:
    return sorted(
        (
            item
            for item in OUTBOX.iterdir()
            if item.is_file()
            and not item.is_symlink()
            and not item.name.startswith(".")
            and not any(ord(char) < 32 for char in item.name)
        ),
        key=lambda item: item.name.casefold(),
    )


def list_outbox() -> str:
    entries = visible_outbox_files()
    if not entries:
        return "📤 LocalSend-Ausgang ist leer."
    lines = ["📤 LocalSend-Ausgang:"]
    lines.extend(
        f"• {item.name} ({format_size(item.stat().st_size)})" for item in entries[:20]
    )
    if len(entries) > 20:
        lines.append(f"… und {len(entries) - 20} weitere")
    return "\n".join(lines)


def list_devices() -> str:
    devices = load_registry()
    if not devices:
        return "📱 Keine LocalSend-Geräte registriert."
    lines = ["📱 Registrierte LocalSend-Geräte:"]
    for key, item in sorted(devices.items()):
        fallback = (
            f"Tailscale: {item['tailscale_hostname']}"
            if item.get("tailscale_hostname")
            else "nur LAN"
        )
        lines.append(f"• {key} – {item['display_name']} ({fallback})")
    return "\n".join(lines)


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def open_outbox_file(name: str) -> tuple[int, os.stat_result]:
    name = name.strip()
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or name.startswith(".")
        or len(name) > 200
        or any(ord(char) < 32 for char in name)
    ):
        raise ControlError("Nur ein sichtbarer Dateiname ohne Verzeichnispfad ist erlaubt.")
    directory_fd = os.open(OUTBOX, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    except OSError as exc:
        raise ControlError(f"Datei nicht im LocalSend-Ausgang gefunden: {name}") from exc
    finally:
        os.close(directory_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise ControlError("Nur reguläre Dateien dürfen versendet werden.")
    if info.st_size > MAX_FILE_BYTES:
        os.close(fd)
        raise ControlError("Datei ist größer als das erlaubte Maximum von 1 GiB.")
    return fd, info


def stage_file(
    name: str, expected_sha256: str | None = None
) -> tuple[Path, tempfile.TemporaryDirectory[str]]:
    if expected_sha256 is not None and re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
        raise ControlError("Ungültiger erwarteter SHA-256-Wert.")
    fd, expected = open_outbox_file(name)
    staging_root = RUNTIME_DIR / "nostr-localsend-staging"
    staging_root.mkdir(mode=0o700, exist_ok=True)
    os.chmod(staging_root, 0o700)
    temp = tempfile.TemporaryDirectory(prefix="send-", dir=staging_root)
    target = Path(temp.name) / name
    try:
        digest = hashlib.sha256()
        with os.fdopen(fd, "rb", closefd=True) as source, target.open("xb") as output:
            os.chmod(target, 0o600)
            remaining = expected.st_size
            while remaining:
                chunk = source.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ControlError(
                        "Quelldatei wurde während der Vorbereitung verkürzt."
                    )
                output.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            if source.read(1):
                raise ControlError(
                    "Quelldatei wurde während der Vorbereitung vergrößert."
                )
            after = os.fstat(source.fileno())
        copied = target.stat()
        identity_before = (
            expected.st_dev,
            expected.st_ino,
            expected.st_size,
            expected.st_mtime_ns,
            expected.st_ctime_ns,
        )
        identity_after = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        if copied.st_size != expected.st_size or identity_after != identity_before:
            raise ControlError("Quelldatei wurde während der Vorbereitung verändert.")
        if expected_sha256 is not None and digest.hexdigest() != expected_sha256:
            raise ControlError(
                "Die Versanddatei stimmt nicht mit dem geprüften Medieninhalt überein."
            )
    except Exception:
        temp.cleanup()
        raise
    return target, temp


def local_ipv4_interfaces() -> list[ipaddress.IPv4Interface]:
    result = run(["ip", "-j", "-4", "address", "show", "up"], timeout=5)
    if result.returncode != 0:
        return []
    interfaces: list[ipaddress.IPv4Interface] = []
    try:
        links = json.loads(result.stdout)
    except ValueError:
        return []
    for link in links:
        if link.get("ifname") in {"lo", "tailscale0"}:
            continue
        for address in link.get("addr_info", []):
            if address.get("scope") != "global":
                continue
            try:
                interface = ipaddress.ip_interface(
                    f"{address['local']}/{address['prefixlen']}"
                )
            except (KeyError, ValueError):
                continue
            if isinstance(interface.network, ipaddress.IPv4Network):
                interfaces.append(interface)
    return interfaces


def tcp_open(ip: str, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((ip, PORT), timeout=timeout):
            return True
    except OSError:
        return False


def lan_candidates(configured: list[str]) -> list[str]:
    interfaces = local_ipv4_interfaces()
    own_ips = {interface.ip for interface in interfaces}
    ordered: list[str] = []
    for value in configured:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            continue
        in_local_lan = any(
            address in interface.network
            and address != interface.network.network_address
            and address != interface.network.broadcast_address
            and address != interface.ip
            for interface in interfaces
        )
        if (
            isinstance(address, ipaddress.IPv4Address)
            and in_local_lan
            and not address.is_loopback
            and not address.is_link_local
            and not address.is_multicast
            and not address.is_unspecified
            and not address.is_reserved
        ):
            ordered.append(str(address))

    scan: list[str] = []
    for network in dict.fromkeys(interface.network for interface in interfaces):
        # Never turn a LocalSend lookup into a large network scanner.
        if network.num_addresses > 1024:
            continue
        scan.extend(str(host) for host in network.hosts() if host not in own_ips)
    remaining = [ip for ip in dict.fromkeys(scan) if ip not in ordered]
    with ThreadPoolExecutor(max_workers=64) as pool:
        open_hosts = [
            ip for ip, is_open in zip(remaining, pool.map(tcp_open, remaining)) if is_open
        ]
    return [ip for ip in dict.fromkeys(ordered + open_hosts) if tcp_open(ip)]


def tailscale_candidates(hostname: str) -> list[str]:
    if not hostname:
        return []
    result = run(["tailscale", "status", "--json"], timeout=10)
    if result.returncode != 0:
        return []
    try:
        status_data = json.loads(result.stdout)
    except ValueError:
        return []
    candidates: list[str] = []
    for peer in status_data.get("Peer", {}).values():
        names = {
            str(peer.get("HostName", "")).casefold(),
            str(peer.get("DNSName", "")).rstrip(".").split(".")[0].casefold(),
        }
        if hostname.casefold() not in names or not peer.get("Online", False):
            continue
        for value in peer.get("TailscaleIPs", []):
            try:
                address = ipaddress.ip_address(value)
            except ValueError:
                continue
            if isinstance(address, ipaddress.IPv4Address):
                candidates.append(str(address))
    return [ip for ip in dict.fromkeys(candidates) if tcp_open(ip, timeout=1.0)]


def try_send(path: Path, fingerprint: str, ip: str) -> subprocess.CompletedProcess[str]:
    target = f"fingerprint:{fingerprint}@{ip}"
    return run([str(CLI), "send", "--to", target, str(path)], timeout=900)


def send_file(
    device_key: str, filename: str, expected_sha256: str | None = None
) -> str:
    devices = load_registry()
    device = devices.get(device_key.casefold())
    if device is None:
        raise ControlError(f"Unbekanntes LocalSend-Gerät: {device_key}")

    LOCK_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    with LOCK_FILE.open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        staged, temp = stage_file(filename, expected_sha256)
        try:
            deadline = time.monotonic() + 20
            attempts: list[tuple[str, str]] = []
            while not attempts:
                attempts.extend(
                    ("WLAN", ip) for ip in lan_candidates(device["lan_ips"])
                )
                attempts.extend(
                    ("Tailscale", ip)
                    for ip in tailscale_candidates(
                        device.get("tailscale_hostname", "")
                    )
                    if ip not in {item[1] for item in attempts}
                )
                if attempts or time.monotonic() >= deadline:
                    break
                time.sleep(2)
            if not attempts:
                raise ControlError(
                    f"{device['display_name']} ist weder im WLAN noch über Tailscale erreichbar."
                )

            unavailable: list[str] = []
            for transport, ip in attempts:
                result = try_send(staged, device["fingerprint"], ip)
                stdout = result.stdout or ""
                stderr = result.stderr or ""
                output = f"{stdout}\n{stderr}".strip()
                if result.returncode == 0:
                    return (
                        f"✅ {filename} an {device['display_name']} gesendet "
                        f"({transport})."
                    )
                if "was not discovered" in output or "No dialable address" in output:
                    unavailable.append(f"{transport} {ip}")
                    continue
                detail_source = stderr.strip() or stdout.strip()
                detail = (
                    detail_source.splitlines()[-1]
                    if detail_source
                    else "Transfer fehlgeschlagen"
                )
                raise ControlError(
                    f"Übertragung an {device['display_name']} abgebrochen: {detail}"
                )
            raise ControlError(
                f"{device['display_name']} antwortet nicht mit der registrierten "
                f"LocalSend-Identität ({', '.join(unavailable)})."
            )
        finally:
            temp.cleanup()


def status() -> str:
    devices = load_registry()
    return (
        "📱 LocalSend bereit\n"
        f"Registrierte Geräte: {len(devices)}\n"
        f"Dateien im Ausgang: {len(visible_outbox_files())}\n"
        "Route: WLAN → Tailscale; Fingerprint-Prüfung aktiv"
    )


def main() -> int:
    try:
        if len(sys.argv) == 2 and sys.argv[1] == "status":
            print(status())
        elif len(sys.argv) == 2 and sys.argv[1] == "list":
            print(list_outbox())
        elif len(sys.argv) == 2 and sys.argv[1] == "devices":
            print(list_devices())
        elif len(sys.argv) == 4 and sys.argv[1] == "send":
            print(send_file(sys.argv[2], sys.argv[3]))
        elif len(sys.argv) == 5 and sys.argv[1] == "send-verified":
            print(send_file(sys.argv[2], sys.argv[3], sys.argv[4]))
        else:
            raise ControlError(
                "Nutzung: nostr-localsend-control status|list|devices|send GERÄT DATEI"
            )
    except (ControlError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
