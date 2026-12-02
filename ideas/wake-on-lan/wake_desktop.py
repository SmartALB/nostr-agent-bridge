#!/usr/bin/env python3
"""CLI helper to wake the Desktop PC and optionally wait until it is online."""

from __future__ import annotations

import argparse
import sys
import time

from wol_core import DEFAULT_MAC, DESKTOP_NAME, check_desktop_status, send_wol


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="wake_desktop",
        description=f"{DESKTOP_NAME} ({DEFAULT_MAC}) per Wake-on-LAN starten und Status prüfen.",
    )
    parser.add_argument(
        "-s",
        "--status",
        action="store_true",
        help="Nur prüfen, ob der Desktop online ist (kein Magic Packet senden).",
    )
    parser.add_argument(
        "-n",
        "--no-wait",
        action="store_true",
        help="Magic Packet senden und sofort beenden (ohne Online-Check).",
    )
    parser.add_argument(
        "-t",
        "--timeout",
        type=int,
        default=90,
        help="Maximale Wartezeit in Sekunden auf Online-Status (Standard: 90).",
    )
    args = parser.parse_args()

    if args.status:
        status = check_desktop_status(allow_scan=True)
        if status["online"]:
            print(f"ONLINE  | {status['name']} ({status['ip'] or '?'} / {status['mac']}) via {status['method']}")
            return 0
        ip_info = f"letzte IP: {status['ip']}" if status["ip"] else "IP unbekannt"
        print(f"OFFLINE | {status['name']} ({ip_info} / {status['mac']})")
        return 1

    # Check if already online before waking? Still send WoL so behavior is always predictable.
    res = send_wol()
    print(f"Wake-on-LAN gesendet an {DESKTOP_NAME} ({res['mac']}) [{res['method']}].")

    if args.no_wait:
        return 0

    print(f"Warte auf {DESKTOP_NAME} (max. {args.timeout}s, Strg+C zum Abbrechen)...", flush=True)
    start = time.monotonic()
    deadline = start + args.timeout
    attempt = 0

    try:
        while True:
            attempt += 1
            allow_scan = attempt == 1 or attempt % 4 == 0
            status = check_desktop_status(allow_scan=allow_scan)
            elapsed = int(time.monotonic() - start)
            if status["online"]:
                print(
                    f"ONLINE nach {elapsed}s | {status['name']} erreichbar unter "
                    f"{status['ip'] or '?'} ({status['method']})"
                )
                return 0
            if time.monotonic() >= deadline:
                print(f"Noch nicht erreichbar nach {args.timeout}s (ARP-Status: {status['arp_state']}).")
                return 1
            time.sleep(2.5)
    except KeyboardInterrupt:
        print("\nWarten abgebrochen (Magic Packet wurde bereits gesendet).")
        return 0


if __name__ == "__main__":
    sys.exit(main())
