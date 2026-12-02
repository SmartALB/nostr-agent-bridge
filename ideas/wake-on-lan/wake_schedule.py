#!/usr/bin/env python3
"""Wake-on-LAN schedule store, evaluator, and CLI (supports recurring rules, date ranges, pauses & skip dates)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
SCHEDULES_FILE = Path(
    os.environ.get(
        "WAKE_SCHEDULE_FILE",
        str(STATE_HOME / "nostr-agent-bridge/schedules.json"),
    )
)

WEEKDAY_MAP = {
    "mon": 0,
    "mo": 0,
    "monday": 0,
    "montag": 0,
    "tue": 1,
    "di": 1,
    "tuesday": 1,
    "dienstag": 1,
    "wed": 2,
    "mi": 2,
    "wednesday": 2,
    "mittwoch": 2,
    "thu": 3,
    "do": 3,
    "thursday": 3,
    "donnerstag": 3,
    "fri": 4,
    "fr": 4,
    "friday": 4,
    "freitag": 4,
    "sat": 5,
    "sa": 5,
    "saturday": 5,
    "samstag": 5,
    "sun": 6,
    "so": 6,
    "sunday": 6,
    "sonntag": 6,
}
CANONICAL_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DE_DAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def empty_store() -> dict[str, Any]:
    return {"schedules": [], "pauses": [], "skip_dates": []}


def normalize_time(raw: str) -> str:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", raw)
    if not m:
        raise ValueError(f"Ungültige Uhrzeit (erwartet HH:MM): {raw!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Uhrzeit außerhalb 00:00–23:59: {raw!r}")
    return f"{hh:02d}:{mm:02d}"


def normalize_date(raw: str) -> str:
    d = date.fromisoformat(raw.strip())
    return d.isoformat()


def normalize_weekdays(raw_days: list[str] | str) -> list[str]:
    if isinstance(raw_days, str):
        tokens = [t.strip() for t in re.split(r"[,;\s]+", raw_days) if t.strip()]
    else:
        tokens = [t.strip() for t in raw_days if t.strip()]
    idxs: list[int] = []
    for tok in tokens:
        key = tok.lower()
        if key not in WEEKDAY_MAP:
            raise ValueError(f"Unbekannter Wochentag: {tok!r}")
        idx = WEEKDAY_MAP[key]
        if idx not in idxs:
            idxs.append(idx)
    idxs.sort()
    return [CANONICAL_DAYS[i] for i in idxs]


def load_schedules(path: Path = SCHEDULES_FILE) -> dict[str, Any]:
    if not path.exists():
        return empty_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return empty_store()
        return {
            "schedules": list(raw.get("schedules") or []),
            "pauses": list(raw.get("pauses") or []),
            "skip_dates": sorted(set(raw.get("skip_dates") or [])),
        }
    except (OSError, json.JSONDecodeError):
        return empty_store()


def save_schedules(data: dict[str, Any], path: Path = SCHEDULES_FILE) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {
        "schedules": data.get("schedules") or [],
        "pauses": data.get("pauses") or [],
        "skip_dates": sorted(set(data.get("skip_dates") or [])),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def is_date_paused(data: dict[str, Any], target_date: date) -> tuple[bool, str | None]:
    iso = target_date.isoformat()
    if iso in (data.get("skip_dates") or []):
        return True, "Übersprungen (skip_date)"
    for p in data.get("pauses") or []:
        try:
            s = date.fromisoformat(p["start_date"])
            e = date.fromisoformat(p["end_date"])
        except (KeyError, ValueError, TypeError):
            continue
        if s <= target_date <= e:
            reason = (p.get("reason") or "Pause").strip()
            return True, f"{reason} ({s.isoformat()} bis {e.isoformat()})"
    return False, None


def schedule_matches_date(sched: dict[str, Any], target_date: date) -> bool:
    if not sched.get("enabled", True):
        return False
    iso = target_date.isoformat()

    start_raw = sched.get("start_date")
    if start_raw:
        if target_date < date.fromisoformat(start_raw):
            return False
    end_raw = sched.get("end_date")
    if end_raw:
        if target_date > date.fromisoformat(end_raw):
            return False

    explicit_dates = sched.get("dates") or []
    weekdays = sched.get("weekdays") or []

    if explicit_dates and iso in explicit_dates:
        return True
    if weekdays:
        day_key = CANONICAL_DAYS[target_date.weekday()]
        if day_key in weekdays:
            return True
    return False


def get_due_schedules(data: dict[str, Any], now_dt: datetime) -> list[dict[str, Any]]:
    today = now_dt.date()
    today_iso = today.isoformat()
    now_hhmm = now_dt.strftime("%H:%M")

    paused, _ = is_date_paused(data, today)
    if paused:
        return []

    due: list[dict[str, Any]] = []
    for sched in data.get("schedules") or []:
        if sched.get("time") != now_hhmm:
            continue
        if sched.get("last_triggered_date") == today_iso:
            continue
        if schedule_matches_date(sched, today):
            due.append(sched)
    return due


def prune_expired(data: dict[str, Any], today: date) -> bool:
    """Remove expired one-shot schedules, pauses, and skip dates. Returns True if anything changed."""
    changed = False
    today_iso = today.isoformat()

    new_schedules = []
    for s in data.get("schedules") or []:
        end_raw = s.get("end_date")
        if end_raw and date.fromisoformat(end_raw) < today:
            changed = True
            continue
        explicit_dates = s.get("dates") or []
        weekdays = s.get("weekdays") or []
        if explicit_dates and not weekdays:
            future_dates = [d for d in explicit_dates if d >= today_iso]
            if not future_dates:
                changed = True
                continue
            if len(future_dates) != len(explicit_dates):
                s = dict(s, dates=future_dates)
                changed = True
        new_schedules.append(s)

    new_pauses = []
    for p in data.get("pauses") or []:
        try:
            e = date.fromisoformat(p["end_date"])
        except (KeyError, ValueError, TypeError):
            changed = True
            continue
        if e < today:
            changed = True
            continue
        new_pauses.append(p)

    old_skips = data.get("skip_dates") or []
    new_skips = [d for d in old_skips if d >= today_iso]
    if len(new_skips) != len(old_skips):
        changed = True

    if changed:
        data["schedules"] = new_schedules
        data["pauses"] = new_pauses
        data["skip_dates"] = new_skips
    return changed


def compute_next_runs(
    data: dict[str, Any],
    now_dt: datetime,
    *,
    count: int = 5,
    horizon_days: int = 90,
) -> list[dict[str, str]]:
    """Return the next upcoming scheduled wakes, respecting pauses and skip dates."""
    results: list[tuple[datetime, dict[str, Any]]] = []
    start_day = now_dt.date()

    for offset in range(horizon_days):
        d = start_day + timedelta(days=offset)
        paused, _ = is_date_paused(data, d)
        if paused:
            continue
        for s in data.get("schedules") or []:
            if not schedule_matches_date(s, d):
                continue
            hh, mm = map(int, s["time"].split(":"))
            run_dt = datetime.combine(d, dtime(hh, mm), tzinfo=now_dt.tzinfo)
            if run_dt < now_dt:
                continue
            if d == start_day and s.get("last_triggered_date") == d.isoformat():
                continue
            results.append((run_dt, s))

    results.sort(key=lambda item: item[0])
    out: list[dict[str, str]] = []
    seen_dt: set[str] = set()
    for run_dt, s in results:
        iso_dt = run_dt.isoformat(timespec="minutes")
        if iso_dt in seen_dt:
            continue
        seen_dt.add(iso_dt)
        day_label = DE_DAYS[run_dt.weekday()]
        out.append(
            {
                "id": s["id"],
                "datetime": iso_dt,
                "label": f"{day_label} {run_dt.strftime('%d.%m. %H:%M')}",
                "note": s.get("note") or "",
            }
        )
        if len(out) >= count:
            break
    return out


def format_summary_text(data: dict[str, Any], now_dt: datetime | None = None) -> str:
    now = now_dt or datetime.now().astimezone()
    lines: list[str] = []
    scheds = data.get("schedules") or []
    pauses = data.get("pauses") or []
    skips = data.get("skip_dates") or []

    if not scheds:
        lines.append("Keine automatischen Startpläne aktiv.")
    else:
        lines.append("📅 Aktive Startpläne:")
        for s in scheds:
            parts = [f"[{s['id']}] {s['time']}"]
            if s.get("weekdays"):
                days_de = ",".join(DE_DAYS[CANONICAL_DAYS.index(w)] for w in s["weekdays"])
                parts.append(days_de)
            if s.get("dates"):
                parts.append("Daten: " + ", ".join(s["dates"]))
            if s.get("start_date") or s.get("end_date"):
                parts.append(f"({s.get('start_date') or '…'} bis {s.get('end_date') or '…'})")
            if s.get("note"):
                parts.append(f"– {s['note']}")
            if not s.get("enabled", True):
                parts.append("[deaktiviert]")
            lines.append("• " + " ".join(parts))

    if pauses:
        lines.append("\n⏸️ Pausen:")
        for p in pauses:
            reason = f" – {p['reason']}" if p.get("reason") else ""
            lines.append(f"• [{p['id']}] {p['start_date']} bis {p['end_date']}{reason}")

    if skips:
        lines.append("\n⏭️ Übersprungene Tage: " + ", ".join(skips))

    next_runs = compute_next_runs(data, now, count=5)
    if next_runs:
        lines.append("\n⏰ Nächste geplante Starts:")
        for r in next_runs:
            note = f" ({r['note']})" if r["note"] else ""
            lines.append(f"• {r['label']}{note}")

    return "\n".join(lines)


def _slug_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wake_schedule", description="Desktop Wake-on-LAN Zeitpläne verwalten.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="Alle Pläne, Pausen und nächsten Starts anzeigen.")
    p_list.add_argument("--json", action="store_true", help="Als JSON ausgeben.")

    p_add = sub.add_parser("add", help="Neuen Startplan hinzufügen.")
    p_add.add_argument("--time", required=True, help="Uhrzeit im Format HH:MM (z. B. 04:50).")
    p_add.add_argument("--weekdays", default="", help="Wochentage kommasepariert (z. B. mon,tue,wed,thu,fri oder Mo,Di,Mi,Do,Fr).")
    p_add.add_argument("--dates", default="", help="Einzelne Daten kommasepariert (YYYY-MM-DD).")
    p_add.add_argument("--start", default=None, help="Optionales Startdatum (YYYY-MM-DD).")
    p_add.add_argument("--end", default=None, help="Optionales Enddatum (YYYY-MM-DD).")
    p_add.add_argument("--note", default="", help="Kurze Beschreibung (z. B. Homeoffice).")
    p_add.add_argument("--id", default=None, help="Optionale ID (sonst automatisch).")

    p_rm = sub.add_parser("remove", help="Startplan per ID löschen.")
    p_rm.add_argument("id", help="ID des Plans.")

    sub.add_parser("clear", help="Alle Startpläne löschen.")

    p_pause = sub.add_parser("pause", help="Automatische Starts für einen Zeitraum pausieren (z. B. Urlaub).")
    p_pause.add_argument("--start", required=True, help="Startdatum (YYYY-MM-DD).")
    p_pause.add_argument("--end", required=True, help="Enddatum inklusiv (YYYY-MM-DD).")
    p_pause.add_argument("--reason", default="Pause", help="Grund (z. B. Urlaub).")
    p_pause.add_argument("--id", default=None, help="Optionale ID.")

    p_unpause = sub.add_parser("unpause", help="Eine oder alle Pausen aufheben.")
    p_unpause.add_argument("--id", default=None, help="Nur bestimmte Pause-ID entfernen.")
    p_unpause.add_argument("--all", action="store_true", help="Alle Pausen entfernen.")

    p_skip = sub.add_parser("skip", help="Einzelne Tage überspringen (YYYY-MM-DD).")
    p_skip.add_argument("dates", nargs="+", help="Datum/Daten (YYYY-MM-DD).")

    p_unskip = sub.add_parser("unskip", help="Übersprungene Tage wieder aktivieren.")
    p_unskip.add_argument("dates", nargs="+", help="Datum/Daten (YYYY-MM-DD).")

    args = parser.parse_args(argv)
    now = datetime.now().astimezone()
    data = load_schedules()
    if prune_expired(data, now.date()):
        save_schedules(data)

    if args.cmd == "list":
        if args.json:
            out = dict(data, next_runs=compute_next_runs(data, now, count=5))
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            print(format_summary_text(data, now))
        return 0

    if args.cmd == "add":
        hhmm = normalize_time(args.time)
        weekdays = normalize_weekdays(args.weekdays) if args.weekdays else []
        dates = sorted({normalize_date(d) for d in args.dates.split(",") if d.strip()}) if args.dates else []
        if not weekdays and not dates:
            parser.error("Bitte mindestens --weekdays oder --dates angeben.")
        start_d = normalize_date(args.start) if args.start else None
        end_d = normalize_date(args.end) if args.end else None
        if start_d and end_d and start_d > end_d:
            parser.error("--start darf nicht nach --end liegen.")

        sched_id = (args.id or _slug_id("wake")).strip()
        # Replace existing schedule with same ID if present
        data["schedules"] = [s for s in data["schedules"] if s.get("id") != sched_id]
        entry = {
            "id": sched_id,
            "time": hhmm,
            "weekdays": weekdays,
            "dates": dates,
            "start_date": start_d,
            "end_date": end_d,
            "note": args.note.strip(),
            "enabled": True,
            "last_triggered_date": None,
        }
        data["schedules"].append(entry)
        save_schedules(data)
        print(f"Plan gespeichert: {sched_id}")
        print(format_summary_text(data, now))
        return 0

    if args.cmd == "remove":
        before = len(data["schedules"])
        data["schedules"] = [s for s in data["schedules"] if s.get("id") != args.id]
        if len(data["schedules"]) == before:
            print(f"Plan nicht gefunden: {args.id}", file=sys.stderr)
            return 1
        save_schedules(data)
        print(f"Plan entfernt: {args.id}")
        return 0

    if args.cmd == "clear":
        data["schedules"] = []
        save_schedules(data)
        print("Alle Startpläne gelöscht.")
        return 0

    if args.cmd == "pause":
        start_d = normalize_date(args.start)
        end_d = normalize_date(args.end)
        if start_d > end_d:
            parser.error("--start darf nicht nach --end liegen.")
        pid = (args.id or _slug_id("pause")).strip()
        data["pauses"] = [p for p in data["pauses"] if p.get("id") != pid]
        data["pauses"].append(
            {
                "id": pid,
                "start_date": start_d,
                "end_date": end_d,
                "reason": args.reason.strip(),
            }
        )
        save_schedules(data)
        print(f"Pause gespeichert: {pid} ({start_d} bis {end_d})")
        print(format_summary_text(data, now))
        return 0

    if args.cmd == "unpause":
        if args.all or not args.id:
            data["pauses"] = []
            save_schedules(data)
            print("Alle Pausen aufgehoben.")
            return 0
        before = len(data["pauses"])
        data["pauses"] = [p for p in data["pauses"] if p.get("id") != args.id]
        if len(data["pauses"]) == before:
            print(f"Pause nicht gefunden: {args.id}", file=sys.stderr)
            return 1
        save_schedules(data)
        print(f"Pause entfernt: {args.id}")
        return 0

    if args.cmd == "skip":
        new_days = [normalize_date(d) for d in args.dates]
        data["skip_dates"] = sorted(set(data["skip_dates"]) | set(new_days))
        save_schedules(data)
        print("Übersprungene Tage gespeichert:", ", ".join(new_days))
        return 0

    if args.cmd == "unskip":
        rm_days = {normalize_date(d) for d in args.dates}
        data["skip_dates"] = [d for d in data["skip_dates"] if d not in rm_days]
        save_schedules(data)
        print("Tage wieder freigegeben:", ", ".join(sorted(rm_days)))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
