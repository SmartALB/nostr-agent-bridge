#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Small, fixed-command controller for the headless Bluetooth radio."""

from __future__ import annotations

import os
import json
import re
import subprocess
import sys
import time
from pathlib import Path

BLUETOOTH_MAC = os.environ.get("RADIO_BLUETOOTH_MAC", "").strip().upper()
SPEAKER_NAME = os.environ.get("RADIO_SPEAKER_NAME", "Bluetooth speaker").strip()
SERVICE = os.environ.get("RADIO_SERVICE", "nostr-radio.service").strip()
SINK_MAC_TOKEN = BLUETOOTH_MAC.replace(":", "_")
RUNTIME_DIR = f"/run/user/{os.getuid()}"
CURRENT_STATION_FILE = Path(RUNTIME_DIR) / "nostr-radio-station.json"
USER_ENV = {
    **os.environ,
    "XDG_RUNTIME_DIR": RUNTIME_DIR,
    "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUNTIME_DIR}/bus",
}

STATIONS_FILE = Path(
    os.environ.get(
        "RADIO_STATIONS_FILE",
        str(Path.home() / ".config/nostr-agent-bridge/radio-stations.json"),
    )
)
DEFAULT_STATION = os.environ.get("RADIO_DEFAULT_STATION", "").strip().casefold()


def load_stations(path: Path = STATIONS_FILE) -> dict[str, dict[str, object]]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("stations") if isinstance(raw, dict) else None
    if not isinstance(items, dict) or len(items) > 200:
        raise RuntimeError("Ungültige Radio-Senderkonfiguration.")
    stations: dict[str, dict[str, object]] = {}
    for key, item in items.items():
        if not isinstance(key, str) or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", key) is None:
            raise RuntimeError(f"Ungültiger Sender-Key: {key!r}")
        if not isinstance(item, dict) or set(item) != {"name", "category", "url", "aliases"}:
            raise RuntimeError(f"Ungültige Senderdefinition: {key}")
        name, category, url, aliases = (
            item["name"],
            item["category"],
            item["url"],
            item["aliases"],
        )
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(category, str)
            or not category.strip()
            or not isinstance(url, str)
            or not url.startswith("https://")
            or not isinstance(aliases, list)
            or any(not isinstance(alias, str) or not alias.strip() for alias in aliases)
        ):
            raise RuntimeError(f"Ungültige Senderdefinition: {key}")
        stations[key] = {
            "name": name.strip()[:120],
            "category": category.strip()[:120],
            "url": url.strip(),
            "aliases": [alias.strip()[:120] for alias in aliases[:20]],
        }
    return stations


STATIONS = load_stations()


def normalize_station(value: str) -> str:
    return " ".join(value.casefold().replace("-", " ").replace("_", " ").split())


STATION_ALIASES = {
    normalize_station(alias): key
    for key, station in STATIONS.items()
    for alias in [key, *station["aliases"]]
}


class SpeakerUnavailable(RuntimeError):
    """The configured speaker is switched off, out of range or has no audio sink."""


def require_bluetooth_mac() -> str:
    if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", BLUETOOTH_MAC):
        raise RuntimeError("RADIO_BLUETOOTH_MAC is not configured.")
    return BLUETOOTH_MAC


def resolve_station(value: str) -> str:
    key = STATION_ALIASES.get(normalize_station(value))
    if key is None:
        raise RuntimeError(f"Unbekannter Sender „{value}“. Mit „radio liste“ werden alle Sender angezeigt.")
    return key


def default_station() -> str:
    if not STATIONS:
        raise RuntimeError(f"Keine Sender konfiguriert ({STATIONS_FILE}).")
    if DEFAULT_STATION:
        if DEFAULT_STATION not in STATIONS:
            raise RuntimeError(f"RADIO_DEFAULT_STATION ist unbekannt: {DEFAULT_STATION}")
        return DEFAULT_STATION
    return next(iter(STATIONS))


def selected_station() -> str:
    try:
        key = json.loads(CURRENT_STATION_FILE.read_text(encoding="utf-8"))["station"]
    except (OSError, ValueError, TypeError, KeyError):
        return default_station()
    return key if key in STATIONS else default_station()


def save_selected_station(key: str) -> None:
    tmp = CURRENT_STATION_FILE.with_name(f"{CURRENT_STATION_FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"station": key}) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, CURRENT_STATION_FILE)


def station_list() -> str:
    if not STATIONS:
        return f"📻 Keine Sender konfiguriert ({STATIONS_FILE})."
    categories: dict[str, list[str]] = {}
    for key, station in STATIONS.items():
        categories.setdefault(str(station["category"]), []).append(f"{key} – {station['name']}")
    lines = ["📻 Verfügbare Sender"]
    for category, entries in categories.items():
        lines.append(f"\n{category}:")
        lines.extend(f"• {entry}" for entry in entries)
    lines.append("\nStart: radio <Sender>")
    return "\n".join(lines)


def run(
    args: list[str],
    *,
    timeout: float = 20,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=check,
        env=USER_ENV,
    )


def bluetooth_info() -> str:
    return run(["bluetoothctl", "info", require_bluetooth_mac()], timeout=10).stdout


def is_connected() -> bool:
    return re.search(r"^\s*Connected:\s+yes\s*$", bluetooth_info(), re.MULTILINE) is not None


def find_speaker_sink() -> int | None:
    if not SINK_MAC_TOKEN:
        require_bluetooth_mac()
    output = run(["wpctl", "status"], timeout=10).stdout
    in_sinks = False
    sink_ids: list[int] = []
    for line in output.splitlines():
        if "Sinks:" in line:
            in_sinks = True
            continue
        if in_sinks and "Sink endpoints:" in line:
            break
        if in_sinks:
            match = re.search(r"(\d+)\.\s+", line)
            if match:
                sink_ids.append(int(match.group(1)))
    for sink_id in sink_ids:
        inspected = run(["wpctl", "inspect", str(sink_id)], timeout=5).stdout
        if SINK_MAC_TOKEN.casefold() in inspected.casefold():
            return sink_id
    return None


def prepare() -> str:
    if not is_connected():
        result = run(["bluetoothctl", "connect", require_bluetooth_mac()], timeout=35)
        if result.returncode != 0 or "Connection successful" not in result.stdout:
            raise SpeakerUnavailable(
                f"{SPEAKER_NAME} ist nicht erreichbar. Bitte den Lautsprecher einschalten "
                "und anschließend den Radio-Befehl erneut senden."
            )

    deadline = time.monotonic() + 15
    sink = None
    while time.monotonic() < deadline:
        sink = find_speaker_sink()
        if sink is not None:
            break
        time.sleep(0.5)
    if sink is None:
        raise SpeakerUnavailable(
            f"{SPEAKER_NAME} ist verbunden, aber nicht als Audioausgang verfügbar. "
            "Bitte den Lautsprecher kurz aus- und wieder einschalten."
        )

    run(["wpctl", "set-default", str(sink)], timeout=10, check=True)
    return f"{SPEAKER_NAME} verbunden (Ausgang {sink})"


def service_state() -> str:
    result = run(["systemctl", "--user", "is-active", SERVICE], timeout=10)
    return result.stdout.strip() or "unknown"


def service_pid() -> int:
    value = run(
        ["systemctl", "--user", "show", SERVICE, "-p", "MainPID", "--value"],
        timeout=10,
    ).stdout.strip()
    return int(value or "0")


def start(station_query: str = "") -> str:
    key = resolve_station(station_query) if station_query else default_station()
    previous_key = selected_station()
    was_active = service_state() == "active"
    old_pid = service_pid() if was_active else 0
    # Preflight before systemd: an unavailable speaker must not create a restart loop.
    prepare()
    save_selected_station(key)
    if was_active and previous_key == key:
        return f"📻 {STATIONS[key]['name']} läuft bereits über {SPEAKER_NAME}."

    verb = "restart" if was_active else "start"
    result = run(["systemctl", "--user", verb, "--no-block", SERVICE], timeout=10)
    if result.returncode != 0:
        detail = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "systemd-Fehler"
        raise RuntimeError(f"Radio konnte nicht gestartet werden: {detail}")

    deadline = time.monotonic() + 90
    state = "activating"
    while time.monotonic() < deadline:
        state = service_state()
        if state == "active" and (not was_active or service_pid() != old_pid):
            break
        if state in {"failed", "inactive"}:
            result = run(
                ["systemctl", "--user", "show", SERVICE, "-p", "Result", "--value"],
                timeout=10,
            ).stdout.strip()
            raise RuntimeError(f"Radio-Dienst ist {state} ({result or 'unbekannte Ursache'})")
        time.sleep(0.5)
    else:
        raise RuntimeError(f"Radio-Start dauert zu lange (Zustand: {state})")

    if not was_active:
        sink = find_speaker_sink()
        if sink is not None:
            # Set a safe level only for an explicit user start, never for automatic restarts.
            run(["wpctl", "set-volume", str(sink), "0.25"], timeout=10, check=True)
    return f"📻 {STATIONS[key]['name']} läuft über {SPEAKER_NAME}."


def stop() -> str:
    run(["systemctl", "--user", "stop", SERVICE], timeout=20, check=True)
    return "⏹️ Radio gestoppt."


def status() -> str:
    state = service_state()
    connected = is_connected()
    sink = find_speaker_sink() if connected else None
    state_text = {
        "active": "läuft",
        "activating": "startet",
        "inactive": "gestoppt",
        "failed": "Fehler",
    }.get(state, state)
    connection = "verbunden" if connected else "nicht verbunden"
    sink_text = f", PipeWire-Ausgang {sink}" if sink is not None else ""
    station = STATIONS[selected_station()]["name"]
    return f"📻 Radio: {state_text} ({station})\n🔊 {SPEAKER_NAME}: {connection}{sink_text}"


def change_volume(delta: str) -> str:
    sink = find_speaker_sink()
    if sink is None:
        raise RuntimeError("Kein Bluetooth-Audioausgang verbunden")
    run(["wpctl", "set-volume", "--limit", "1.0", str(sink), delta], timeout=10, check=True)
    value = run(["wpctl", "get-volume", str(sink)], timeout=10, check=True).stdout.strip()
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)", value)
    percent = round(float(match.group(1)) * 100) if match else None
    return f"🔊 Lautstärke: {percent} %" if percent is not None else f"🔊 {value}"


def set_volume(value: str) -> str:
    if not re.fullmatch(r"\d{1,3}", value):
        raise RuntimeError("Die Lautstärke muss als ganze Zahl von 0 bis 100 angegeben werden")
    percent = int(value)
    if not 0 <= percent <= 100:
        raise RuntimeError("Die Lautstärke muss zwischen 0 und 100 Prozent liegen")
    sink = find_speaker_sink()
    if sink is None:
        raise RuntimeError("Kein Bluetooth-Audioausgang verbunden")
    run(
        ["wpctl", "set-volume", "--limit", "1.0", str(sink), f"{percent}%"],
        timeout=10,
        check=True,
    )
    return f"🔊 Lautstärke: {percent} %"


def play() -> str:
    # This is the main service process. SpeakerUnavailable exits with 20, which
    # RestartPreventExitStatus stops from becoming an automatic restart loop.
    prepare()
    station = STATIONS[selected_station()]
    os.execv(
        "/usr/bin/mpv",
        [
            "/usr/bin/mpv",
            "--no-video",
            "--audio-display=no",
            "--cache=yes",
            "--cache-secs=10",
            "--network-timeout=20",
            "--really-quiet",
            str(station["url"]),
        ],
    )
    raise RuntimeError("mpv konnte nicht gestartet werden")


def main() -> int:
    action = sys.argv[1].lower() if len(sys.argv) >= 2 else ""
    station_query = " ".join(sys.argv[2:]).strip()
    actions = {
        "prepare": prepare,
        "start": lambda: start(station_query),
        "stop": stop,
        "status": status,
        "louder": lambda: change_volume("5%+"),
        "quieter": lambda: change_volume("5%-"),
        "volume": lambda: set_volume(station_query),
        "list": station_list,
        "play": play,
    }
    accepts_argument = action in {"start", "volume"}
    if action not in actions or (not accepts_argument and station_query) or (action == "volume" and not station_query):
        print(
            "Nutzung: radio_control.py {start [sender]|stop|status|louder|quieter|volume 0-100|list}",
            file=sys.stderr,
        )
        return 2
    try:
        print(actions[action]())
        return 0
    except SpeakerUnavailable as exc:
        print(f"❌ {exc}")
        return 20
    except (RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"❌ {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
