#!/usr/bin/env python3
"""Core Wake-on-LAN and MAC/ARP online-detection logic for the Desktop PC."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
STATE_FILE = Path(
    os.environ.get("WOL_STATE_FILE", str(STATE_HOME / "nostr-agent-bridge/wol.json"))
)

DEFAULT_MAC = os.environ.get("DESKTOP_MAC", "").strip().lower()
DESKTOP_NAME = os.environ.get("DESKTOP_NAME", "Desktop").strip() or "Desktop"
STATIC_IP = os.environ.get("DESKTOP_IP", "").strip()
CONFIGURED_SUBNET = os.environ.get("LAN_SUBNET", "").strip()
FALLBACK_SUBNET = os.environ.get("LAN_FALLBACK_SUBNET", "192.168.1.0/24").strip()

# Common desktop ports used as fallback liveness probes if ICMP ping is firewalled
TCP_PROBE_PORTS = (445, 3389, 135, 22, 47989, 5900)

_state_lock = threading.Lock()
_scan_lock = threading.Lock()
_last_scan_ts = 0.0
SCAN_COOLDOWN_SECONDS = 12.0


def normalize_mac(mac: str) -> str:
    cleaned = re.sub(r"[^0-9a-fA-F]", "", mac).lower()
    if len(cleaned) != 12:
        raise ValueError(f"Ungültige MAC-Adresse: {mac!r}")
    return ":".join(cleaned[i : i + 2] for i in range(0, 12, 2))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_state() -> dict[str, Any]:
    with _state_lock:
        if not STATE_FILE.exists():
            return {}
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}


def save_state(updates: dict[str, Any]) -> dict[str, Any]:
    with _state_lock:
        STATE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        state: dict[str, Any] = {}
        if STATE_FILE.exists():
            try:
                state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                state = {}
        state.update(updates)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_FILE)
        return state


def send_magic_packet_python(mac: str, broadcast_ip: str = "255.255.255.255", port: int = 9) -> None:
    mac_norm = normalize_mac(mac)
    mac_bytes = bytes.fromhex(mac_norm.replace(":", ""))
    packet = b"\xff" * 6 + mac_bytes * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast_ip, port))


def send_wol(mac: str = DEFAULT_MAC) -> dict[str, Any]:
    mac_norm = normalize_mac(mac)
    wol_bin = shutil.which("wakeonlan")
    method = "wakeonlan"
    output = ""

    if wol_bin:
        proc = subprocess.run(
            [wol_bin, mac_norm],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            send_magic_packet_python(mac_norm)
            method = "python-udp-fallback"
    else:
        send_magic_packet_python(mac_norm)
        method = "python-udp"

    sent_at = utc_now_iso()
    save_state({"last_wake_at": sent_at, "mac": mac_norm})
    return {
        "ok": True,
        "mac": mac_norm,
        "method": method,
        "output": output,
        "sent_at": sent_at,
    }


def get_arp_entries() -> list[dict[str, str]]:
    """Return IPv4 neighbor entries from `ip -4 neigh show` (with /proc/net/arp fallback)."""
    entries: list[dict[str, str]] = []
    seen_ips: set[str] = set()

    ip_bin = shutil.which("ip") or "/usr/sbin/ip"
    if os.path.exists(ip_bin):
        try:
            proc = subprocess.run(
                [ip_bin, "-4", "neigh", "show"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in proc.stdout.splitlines():
                parts = line.split()
                if not parts:
                    continue
                ip_addr = parts[0]
                lladdr = ""
                if "lladdr" in parts:
                    idx = parts.index("lladdr")
                    if idx + 1 < len(parts):
                        lladdr = parts[idx + 1].lower()
                state = parts[-1].upper() if parts else ""
                if lladdr:
                    entries.append({"ip": ip_addr, "mac": lladdr, "state": state})
                    seen_ips.add(ip_addr)
        except OSError:
            pass

    proc_arp = Path("/proc/net/arp")
    if proc_arp.exists():
        try:
            for line in proc_arp.read_text(encoding="utf-8").splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 4:
                    ip_addr = parts[0]
                    flags = parts[2]
                    mac_addr = parts[3].lower()
                    if ip_addr not in seen_ips and mac_addr != "00:00:00:00:00:00":
                        state = "COMPLETE" if flags != "0x0" else "INCOMPLETE"
                        entries.append({"ip": ip_addr, "mac": mac_addr, "state": state})
        except OSError:
            pass

    return entries


def find_arp_by_mac(mac: str) -> dict[str, str] | None:
    mac_norm = normalize_mac(mac)
    matches = [e for e in get_arp_entries() if e["mac"] == mac_norm]
    if not matches:
        return None
    # Prefer REACHABLE/DELAY/PROBE over STALE/FAILED
    priority = {"REACHABLE": 0, "DELAY": 1, "PROBE": 2, "COMPLETE": 3, "STALE": 4, "FAILED": 5}
    matches.sort(key=lambda e: priority.get(e["state"], 9))
    return matches[0]


def find_arp_by_ip(ip_addr: str) -> dict[str, str] | None:
    for entry in get_arp_entries():
        if entry["ip"] == ip_addr:
            return entry
    return None


def detect_lan_network() -> ipaddress.IPv4Network:
    if CONFIGURED_SUBNET:
        return ipaddress.IPv4Network(CONFIGURED_SUBNET, strict=False)

    ip_bin = shutil.which("ip") or "/usr/sbin/ip"
    if os.path.exists(ip_bin):
        try:
            proc = subprocess.run(
                [ip_bin, "-4", "-o", "addr", "show", "scope", "global"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            candidates: list[tuple[int, ipaddress.IPv4Network]] = []
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) < 4:
                    continue
                iface = parts[1]
                cidr = parts[3]
                if iface.startswith(("lo", "docker", "br-", "veth", "wg", "tailscale", "tun")):
                    continue
                net = ipaddress.IPv4Network(cidr, strict=False)
                if net.prefixlen >= 22:
                    # Prefer ethernet/wifi interfaces
                    prio = 0 if iface.startswith(("eth", "en", "wlan", "wl")) else 1
                    candidates.append((prio, net))
            if candidates:
                candidates.sort(key=lambda x: x[0])
                return candidates[0][1]
        except (OSError, ValueError):
            pass

    return ipaddress.IPv4Network(FALLBACK_SUBNET, strict=False)


def sweep_lan_for_arp() -> None:
    """Populate the kernel ARP cache for live LAN hosts without requiring root."""
    global _last_scan_ts
    with _scan_lock:
        now = time.monotonic()
        if now - _last_scan_ts < SCAN_COOLDOWN_SECONDS:
            return
        _last_scan_ts = now

        net = detect_lan_network()
        hosts = list(net.hosts())
        # Cap sweep size to /24 (254 hosts) to stay fast and gentle
        if len(hosts) > 256:
            return

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setblocking(False)
                for idx, host in enumerate(hosts):
                    try:
                        sock.sendto(b"", (str(host), 9))
                    except OSError:
                        pass
                    if idx % 64 == 63:
                        time.sleep(0.06)
            time.sleep(0.35)
        except OSError:
            pass


def ping_ip(ip_addr: str, timeout_sec: int = 1) -> bool:
    ping_bin = shutil.which("ping") or "/usr/bin/ping"
    if not os.path.exists(ping_bin):
        return False
    try:
        proc = subprocess.run(
            [ping_bin, "-c", "1", "-W", str(timeout_sec), ip_addr],
            capture_output=True,
            text=True,
            timeout=timeout_sec + 2,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def tcp_liveness_probe(ip_addr: str, ports: tuple[int, ...] = TCP_PROBE_PORTS) -> bool:
    """Return True if host responds with SYN-ACK or RST (proves IP stack is up even if ICMP is blocked)."""
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.35)
            try:
                sock.connect((ip_addr, port))
                return True
            except ConnectionRefusedError:
                # Active TCP RST proves the host is awake
                return True
            except OSError:
                continue
    return False


def check_desktop_status(mac: str = DEFAULT_MAC, allow_scan: bool = False) -> dict[str, Any]:
    mac_norm = normalize_mac(mac)
    state = load_state()

    arp_entry = find_arp_by_mac(mac_norm)
    ip_addr = STATIC_IP or (arp_entry["ip"] if arp_entry else "") or state.get("last_ip", "")

    if not ip_addr and allow_scan:
        sweep_lan_for_arp()
        arp_entry = find_arp_by_mac(mac_norm)
        if arp_entry:
            ip_addr = arp_entry["ip"]

    online = False
    method = "none"
    arp_state = arp_entry["state"] if arp_entry else "UNKNOWN"

    if ip_addr:
        # 1. Try ICMP ping
        if ping_ip(ip_addr, timeout_sec=1):
            post_arp = find_arp_by_ip(ip_addr)
            if post_arp and post_arp["mac"] != mac_norm and not STATIC_IP:
                # Cached IP was reassigned to another device via DHCP
                ip_addr = ""
                save_state({"last_ip": ""})
            else:
                online = True
                method = "ping"
                arp_state = post_arp["state"] if post_arp else arp_state
        else:
            # 2. Ping failed (could be offline OR Windows firewall blocking ICMP)
            # Check TCP probe + refreshed ARP state
            tcp_alive = tcp_liveness_probe(ip_addr)
            post_arp = find_arp_by_ip(ip_addr)
            if post_arp and post_arp["mac"] != mac_norm and not STATIC_IP:
                ip_addr = ""
                save_state({"last_ip": ""})
            elif post_arp and post_arp["mac"] == mac_norm:
                arp_state = post_arp["state"]
                if tcp_alive:
                    online = True
                    method = "tcp+arp"
                elif arp_state == "REACHABLE":
                    online = True
                    method = "arp-reachable"

        # If cached IP wasn't reachable and scanning is allowed, sweep once in case DHCP changed IP
        if not online and allow_scan and not STATIC_IP:
            sweep_lan_for_arp()
            new_arp = find_arp_by_mac(mac_norm)
            if new_arp and new_arp["ip"] != ip_addr:
                ip_addr = new_arp["ip"]
                arp_state = new_arp["state"]
                if ping_ip(ip_addr, timeout_sec=1):
                    online = True
                    method = "scan+ping"
                elif tcp_liveness_probe(ip_addr) or new_arp["state"] == "REACHABLE":
                    online = True
                    method = "scan+arp"

    checked_at = utc_now_iso()
    if ip_addr and (online or (arp_entry and arp_entry["mac"] == mac_norm)):
        updates: dict[str, Any] = {"last_ip": ip_addr, "mac": mac_norm}
        if online:
            updates["last_seen_online_at"] = checked_at
        state = save_state(updates)

    return {
        "name": DESKTOP_NAME,
        "mac": mac_norm,
        "ip": ip_addr or None,
        "online": online,
        "method": method,
        "arp_state": arp_state,
        "checked_at": checked_at,
        "last_wake_at": state.get("last_wake_at"),
        "last_seen_online_at": state.get("last_seen_online_at"),
    }


def wait_until_online(
    mac: str = DEFAULT_MAC,
    timeout: float = 90.0,
    interval: float = 2.5,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    attempt = 0
    last_status: dict[str, Any] = {}
    while True:
        attempt += 1
        # Allow a LAN ARP sweep on first attempt and every 4th attempt if IP isn't known yet
        allow_scan = attempt == 1 or attempt % 4 == 0
        last_status = check_desktop_status(mac=mac, allow_scan=allow_scan)
        if last_status["online"]:
            return last_status
        if time.monotonic() >= deadline:
            return last_status
        time.sleep(interval)
