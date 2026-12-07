# SPDX-License-Identifier: AGPL-3.0-only
"""Local, confirmation-driven creation of namespaced systemd user services."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

NEW_SERVICE_RE = re.compile(r"nostr-[A-Za-z0-9][A-Za-z0-9_-]{0,80}\.service")
UNIT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._-]{0,127}\.(?:service|timer)")
FORBIDDEN_UNITS = {"nostr-agent-bridge.service"}


def _single_line(value: str) -> str:
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Unit values must not contain control characters or newlines.")
    return value


def _quote(value: str, *, command: bool = False) -> str:
    value = _single_line(value).replace("%", "%%")
    if command:
        value = value.replace("$", "$$")
    return json.dumps(value, ensure_ascii=False)


def _path_value(value: str) -> str:
    # WorkingDirectory is a path directive, not an ExecStart word list. Quoting
    # the whole value would make the quote part of the path on systemd.
    value = _single_line(value).replace("%", "%%")
    return "".join(f"\\x{ord(char):02x}" if char in " \\\"'" else char for char in value)


def render_service(name: str, command: str, directory: str, description: str,
                   *, kind: str = "oneshot", interval: int | None = None) -> dict[str, str]:
    if NEW_SERVICE_RE.fullmatch(name) is None or name in FORBIDDEN_UNITS:
        raise ValueError("New services must be named nostr-NAME.service (not the bridge itself).")
    if kind not in {"oneshot", "simple"}:
        raise ValueError("Choose oneshot or simple.")
    if interval is not None and (type(interval) is not int or not 1 <= interval <= 10080 or kind != "oneshot"):
        raise ValueError("Periodic jobs require oneshot and an interval of 1..10080 minutes.")
    args = shlex.split(_single_line(command))
    if not args:
        raise ValueError("An executable command is required.")
    executable = Path(args[0]).expanduser()
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("Command must start with an existing absolute executable path.")
    if executable.resolve().name in {"sudo", "su", "pkexec", "doas"}:
        raise ValueError("Privilege-escalation wrappers are not supported.")
    args[0] = str(executable)
    workdir = Path(_single_line(directory)).expanduser()
    if not workdir.is_absolute() or not workdir.is_dir():
        raise ValueError("Working directory must be an existing absolute directory.")
    service = (
        "# Created by nostr-agent-bridge configure wizard; reviewed local user code.\n"
        "[Unit]\n"
        f"Description={_single_line(description or name).replace('%', '%%')}\n\n"
        "[Service]\n"
        f"Type={kind}\n"
        f"ExecStart={' '.join(_quote(arg, command=True) for arg in args)}\n"
        f"WorkingDirectory={_path_value(str(workdir))}\n"
        "NoNewPrivileges=yes\n"
    )
    if kind == "simple":
        service += "Restart=on-failure\nRestartSec=5\n"
    service += "\n[Install]\nWantedBy=default.target\n"
    files = {name: service}
    if interval is not None:
        timer = name.removesuffix(".service") + ".timer"
        files[timer] = (
            "# Created by nostr-agent-bridge configure wizard.\n"
            "[Unit]\n"
            f"Description=Periodic job for {name}\n\n"
            "[Timer]\n"
            f"Unit={name}\n"
            "OnActiveSec=1min\n"
            f"OnUnitInactiveSec={interval}min\n"
            "AccuracySec=15s\n\n"
            "[Install]\nWantedBy=timers.target\n"
        )
    return files


def _run(arguments: list[str], *, accepted=(0,)) -> str:
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=30)
    if result.returncode not in accepted:
        raise ValueError(f"{arguments[0]} {arguments[1]} failed. Inspect locally; no automatic retry.")
    return result.stdout.strip()


def inspect_unit(name: str) -> dict[str, str]:
    if UNIT_RE.fullmatch(name) is None or name in FORBIDDEN_UNITS:
        raise ValueError("Choose an exact user .service/.timer name, not the bridge itself.")
    text = _run(["systemctl", "--user", "show", "--all", "--no-pager",
                 "--property=Id,Names,LoadState,FragmentPath,Transient", name], accepted=(0, 1, 4))
    values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if "LoadState" not in values:
        raise ValueError("Could not inspect the systemd user manager.")
    return values


def require_existing_unit(name: str) -> dict[str, str]:
    info = inspect_unit(name)
    if (info["LoadState"] != "loaded" or info.get("Id") != name
            or info.get("Transient") != "no" or not info.get("FragmentPath")):
        raise ValueError("Select an existing, canonical, non-transient user unit (no aliases/masked units).")
    return info


def available_units() -> str:
    return _run(["systemctl", "--user", "list-unit-files", "--type=service,timer",
                 "--no-legend", "--no-pager"])


def _unit_paths() -> list[Path]:
    # Query the running manager, not paths inferred from this shell's XDG env.
    result = _run(["busctl", "--user", "--json=short", "get-property",
                   "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                   "org.freedesktop.systemd1.Manager", "UnitPath"])
    try:
        payload = json.loads(result)
        paths = payload["data"]
        if payload["type"] != "as" or not isinstance(paths, list) or not paths or len(paths) > 128:
            raise ValueError()
        if any(not isinstance(path, str) or not Path(path).is_absolute() for path in paths):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise ValueError("Could not determine effective user unit search paths.") from None
    return [Path(path) for path in paths]


def create_units(files: dict[str, str], unit_dir: Path) -> None:
    """Validate all files, then create without replacing any existing unit."""
    if os.geteuid() == 0:
        raise ValueError("Create user services as an unprivileged user, not root.")
    for binary in ("systemctl", "systemd-analyze", "busctl"):
        if shutil.which(binary) is None:
            raise ValueError(f"{binary} is required.")
    unit_dir = Path(unit_dir).expanduser()
    if not unit_dir.is_absolute() or unit_dir.is_symlink():
        raise ValueError("User unit directory must be an absolute non-symlink path.")
    paths = _unit_paths()
    if unit_dir not in paths:
        raise ValueError("Selected XDG directory is not in this user manager's unit search paths.")
    for name in files:
        # Only the rendered service and its optional matching timer.
        if UNIT_RE.fullmatch(name) is None or not name.startswith("nostr-") or name in FORBIDDEN_UNITS:
            raise ValueError("Invalid generated unit name.")
        if inspect_unit(name)["LoadState"] != "not-found":
            raise ValueError(f"Unit {name} already exists or is loaded; nothing will be overwritten.")
        for root in paths:
            candidate = root / name
            if candidate.exists() or candidate.is_symlink() or (root / f"{name}.d").exists():
                raise ValueError(f"A unit/drop-in named {name} already exists; choose a different name.")
    with tempfile.TemporaryDirectory(prefix="nostr-unit-check-") as tmp:
        for name, content in files.items():
            (Path(tmp) / name).write_text(content, encoding="utf-8")
        _run(["systemd-analyze", "--user", "verify", *[str(Path(tmp) / name) for name in files]])
    unit_dir.mkdir(parents=True, exist_ok=True)
    # Exclusive creation also closes the common name-collision race between
    # preview and save. No overwrites, automatic starts or enable operations.
    created = []
    try:
        for name, content in files.items():
            path = unit_dir / name
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            created.append(path)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
    except OSError:
        # Do not silently roll back files: another local actor may have edited
        # them already. Report partial state and let the owner inspect it.
        raise ValueError("Unit creation failed; inspect already created files before retrying: "
                         + (", ".join(str(path) for path in created) or "(none)")) from None
    _run(["systemctl", "--user", "daemon-reload"])


def activate_unit(name: str, *, enable: bool = False, start: bool = False) -> None:
    require_existing_unit(name)
    if enable:
        _run(["systemctl", "--user", "enable", name])
    if start:
        _run(["systemctl", "--user", "start", name])
