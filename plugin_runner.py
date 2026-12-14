#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Strict opt-in subprocess plugin loader and runner for nostr-agent-bridge."""

from __future__ import annotations

import json
import copy
import fcntl
from contextlib import contextmanager
import os
import re
import signal
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PLUGIN_PROTOCOL_VERSION = 1
PLUGIN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
TRIGGER_RE = re.compile(r"^[!/]?[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED_TRIGGERS = frozenset(
    {
        "status",
        "/status",
        "help",
        "/help",
        "hilfe",
        "/hilfe",
        "model",
        "/model",
        "modell",
        "/modell",
        "route",
        "/route",
        "routing",
        "/routing",
        "new",
        "/new",
        "reset",
        "/reset",
        "cancel",
        "abbruch",
        "stop",
        "abort",
        "/abort",
        "plugin",
        "/plugin",
        "plugins",
        "/plugins",
        "users",
        "/users",
        "user",
        "/user",
        "enroll",
        "/enroll",
        "!admin",
        "/admin",
        "!sudo",
        "/sudo",
    }
)


@dataclass(frozen=True)
class PluginCommandSpec:
    usage: str
    description: str = ""
    requires_totp: bool = False


@dataclass(frozen=True)
class PluginSpec:
    name: str
    triggers: tuple[str, ...]
    command: tuple[str, ...]
    requires_totp: bool = False
    totp_subcommands: tuple[str, ...] = ()
    timeout_seconds: int = 15
    workdir: str | None = None
    commands: tuple[PluginCommandSpec, ...] = ()


def parse_plugin_commands(raw_commands: Any, plugin_name: str) -> tuple[PluginCommandSpec, ...]:
    """Validate and parse an optional list of declarative plugin command entries."""
    if raw_commands is None:
        return ()
    if not isinstance(raw_commands, list):
        raise ValueError(f"Plugin '{plugin_name}' commands must be a list of objects.")
    parsed: list[PluginCommandSpec] = []
    for idx, item in enumerate(raw_commands):
        if not isinstance(item, dict):
            raise ValueError(f"Plugin '{plugin_name}' commands[{idx}] must be a JSON object.")
        usage = item.get("usage")
        if not isinstance(usage, str) or not usage.strip():
            raise ValueError(
                f"Plugin '{plugin_name}' commands[{idx}].usage must be a non-empty string."
            )
        desc = item.get("description", "")
        if desc is None:
            desc = ""
        if not isinstance(desc, str):
            raise ValueError(
                f"Plugin '{plugin_name}' commands[{idx}].description must be a string."
            )
        req_totp = item.get("requires_totp", False)
        if not isinstance(req_totp, bool):
            raise ValueError(
                f"Plugin '{plugin_name}' commands[{idx}].requires_totp must be a boolean."
            )
        parsed.append(
            PluginCommandSpec(
                usage=" ".join(usage.strip().split()),
                description=" ".join(desc.strip().split()),
                requires_totp=req_totp,
            )
        )
    return tuple(parsed)


def resolve_plugin_command_specs(
    spec: PluginSpec | None,
    manifest: dict[str, Any] | None = None,
) -> tuple[PluginCommandSpec, ...]:
    """Return declarative command specs, preferring plugins.json over plugin.json manifest."""
    if spec is not None and spec.commands:
        return spec.commands
    if isinstance(manifest, dict) and manifest.get("commands") is not None:
        name = spec.name if spec is not None else str(manifest.get("name") or "plugin")
        try:
            return parse_plugin_commands(manifest.get("commands"), name)
        except ValueError:
            return ()
    return ()


def format_plugin_command_line(
    cmd: PluginCommandSpec,
    *,
    primary_trigger: str,
    force_totp: bool = False,
    totp_subcommands: Sequence[str] = (),
) -> str:
    """Format one declarative plugin command with trigger substitution and 2FA tag."""
    rendered_usage = cmd.usage.replace("{trigger}", primary_trigger)
    needs_totp = force_totp or cmd.requires_totp
    if not needs_totp and totp_subcommands:
        normalized_totp = {item.strip().casefold() for item in totp_subcommands if item.strip()}
        remainder = rendered_usage
        if remainder.casefold().startswith(primary_trigger.casefold()):
            tail = remainder[len(primary_trigger) :]
            if not tail or tail[0].isspace():
                remainder = tail.strip()
        first_sub = remainder.casefold().split()[0] if remainder.split() else ""
        if first_sub in normalized_totp:
            needs_totp = True
    totp_tag = " (2FA)" if needs_totp else ""
    if cmd.description:
        return f"  - `{rendered_usage}` — {cmd.description}{totp_tag}"
    return f"  - `{rendered_usage}`{totp_tag}"


def plugin_requires_totp(spec: PluginSpec, plugin_args: str) -> bool:
    """Return True if this plugin invocation requires a 6-digit TOTP approval."""
    if spec.requires_totp:
        return True
    if not spec.totp_subcommands:
        return False
    parts = plugin_args.strip().casefold().split()
    first_sub = parts[0] if parts else ""
    return first_sub in spec.totp_subcommands


def _parse_single_plugin(
    entry: Any,
    idx: int,
    *,
    seen_names: set[str],
    trigger_map: dict[str, PluginSpec],
) -> PluginSpec | None:
    if not isinstance(entry, dict):
        raise ValueError(f"plugins[{idx}] must be a JSON object.")
    if entry.get("enabled", True) is False:
        return None

    name = entry.get("name")
    if not isinstance(name, str) or PLUGIN_NAME_RE.fullmatch(name) is None:
        raise ValueError(f"plugins[{idx}].name is invalid: {name!r}")
    if name in seen_names:
        raise ValueError(f"Duplicate plugin name: {name}")

    raw_triggers = entry.get("triggers")
    if not isinstance(raw_triggers, list) or not raw_triggers:
        raise ValueError(f"Plugin '{name}' must define a non-empty triggers list.")
    triggers: list[str] = []
    for raw_trig in raw_triggers:
        if not isinstance(raw_trig, str):
            raise ValueError(f"Plugin '{name}' has a non-string trigger.")
        trig = raw_trig.strip().lower()
        if TRIGGER_RE.fullmatch(trig) is None:
            raise ValueError(f"Plugin '{name}' has an invalid trigger: {raw_trig!r}")
        if trig in RESERVED_TRIGGERS:
            raise ValueError(f"Plugin '{name}' cannot use reserved trigger: {trig!r}")
        if trig in trigger_map or trig in triggers:
            raise ValueError(f"Duplicate trigger across plugins: {trig!r}")
        triggers.append(trig)

    raw_cmd = entry.get("command")
    if (
        not isinstance(raw_cmd, list)
        or not raw_cmd
        or not all(isinstance(part, str) and part for part in raw_cmd)
    ):
        raise ValueError(f"Plugin '{name}' command must be a non-empty list of strings.")
    exe = raw_cmd[0]
    if not os.path.isabs(exe) or not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
        raise ValueError(
            f"Plugin '{name}' executable must be an absolute executable path: {exe}"
        )

    requires_totp = entry.get("requires_totp", False)
    if not isinstance(requires_totp, bool):
        raise ValueError(f"Plugin '{name}' requires_totp must be a boolean.")

    raw_totp_subs = entry.get("totp_subcommands", [])
    if not isinstance(raw_totp_subs, list) or not all(
        isinstance(item, str) and item.strip() and " " not in item.strip()
        for item in raw_totp_subs
    ):
        raise ValueError(
            f"Plugin '{name}' totp_subcommands must be a list of single-word strings."
        )
    totp_subcommands = tuple(dict.fromkeys(item.strip().casefold() for item in raw_totp_subs))

    timeout = entry.get("timeout_seconds", 15)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not (1 <= timeout <= 120):
        raise ValueError(f"Plugin '{name}' timeout_seconds must be an integer between 1 and 120.")

    workdir = entry.get("workdir")
    if workdir is not None:
        if not isinstance(workdir, str) or not os.path.isabs(workdir) or not os.path.isdir(workdir):
            raise ValueError(f"Plugin '{name}' workdir must be an existing absolute directory.")

    commands = parse_plugin_commands(entry.get("commands"), name)

    return PluginSpec(
        name=name,
        triggers=tuple(triggers),
        command=tuple(raw_cmd),
        requires_totp=requires_totp,
        totp_subcommands=totp_subcommands,
        timeout_seconds=timeout,
        workdir=workdir,
        commands=commands,
    )


def _load_entries_resilient(
    entries: list[Any],
) -> tuple[list[PluginSpec], dict[str, PluginSpec], list[str]]:
    specs: list[PluginSpec] = []
    trigger_map: dict[str, PluginSpec] = {}
    seen_names: set[str] = set()
    warnings: list[str] = []

    for idx, entry in enumerate(entries):
        try:
            spec = _parse_single_plugin(
                entry,
                idx,
                seen_names=seen_names,
                trigger_map=trigger_map,
            )
        except ValueError as exc:
            warnings.append(str(exc))
            continue
        if spec is None:
            continue
        seen_names.add(spec.name)
        specs.append(spec)
        for trig in spec.triggers:
            trigger_map[trig] = spec

    return specs, trigger_map, warnings


def load_plugins_config_resilient(
    path: Path,
) -> tuple[list[PluginSpec], dict[str, PluginSpec], list[str]]:
    """Load plugins.json without crashing the core if individual plugin entries are invalid."""
    if not path.exists():
        return [], {}, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], {}, [f"Could not read plugins config {path}: {exc}"]

    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        return [], {}, ["plugins.json must be a JSON object with schema_version=1."]
    entries = raw.get("plugins")
    if not isinstance(entries, list):
        return [], {}, ["plugins.json 'plugins' must be a list."]

    return _load_entries_resilient(entries)


def load_plugins_config(path: Path) -> tuple[list[PluginSpec], dict[str, PluginSpec]]:
    """Load and strictly validate optional plugins.json. Missing file -> no plugins."""
    if not path.exists():
        return [], {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read plugins config {path}: {exc}") from exc

    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise ValueError("plugins.json must be a JSON object with schema_version=1.")
    entries = raw.get("plugins")
    if not isinstance(entries, list):
        raise ValueError("plugins.json 'plugins' must be a list.")

    specs: list[PluginSpec] = []
    trigger_map: dict[str, PluginSpec] = {}
    seen_names: set[str] = set()

    for idx, entry in enumerate(entries):
        spec = _parse_single_plugin(
            entry,
            idx,
            seen_names=seen_names,
            trigger_map=trigger_map,
        )
        if spec is None:
            continue
        seen_names.add(spec.name)
        specs.append(spec)
        for trig in spec.triggers:
            trigger_map[trig] = spec

    return specs, trigger_map


def _minimal_plugin_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", os.environ.get("LANG", "C.UTF-8")),
    }
    if "XDG_RUNTIME_DIR" in os.environ:
        env["XDG_RUNTIME_DIR"] = os.environ["XDG_RUNTIME_DIR"]
    if "DBUS_SESSION_BUS_ADDRESS" in os.environ:
        env["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    return env


def run_plugin_sync(
    spec: PluginSpec,
    *,
    trigger: str,
    args: str,
    request_id: str | None = None,
    admin_approved: bool = False,
) -> tuple[str, str | None]:
    """Execute one plugin subprocess with JSON-over-stdin and strict process-group timeout."""
    envelope = json.dumps(
        {
            "protocol_version": PLUGIN_PROTOCOL_VERSION,
            "plugin": spec.name,
            "trigger": trigger,
            "args": args,
            "request_id": request_id,
            "admin_approved": admin_approved,
        }
    )
    cwd = spec.workdir or str(Path(spec.command[0]).parent)
    proc = subprocess.Popen(
        list(spec.command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        env=_minimal_plugin_env(),
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=envelope, timeout=spec.timeout_seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        return "", f"Plugin '{spec.name}' timed out after {spec.timeout_seconds}s."

    raw_out = stdout.strip()
    if raw_out:
        try:
            parsed = json.loads(raw_out)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("error"):
                return "", str(parsed["error"]).strip()[:1000]
            if isinstance(parsed.get("response"), str):
                if proc.returncode != 0:
                    return "", parsed["response"].strip()[:1000]
                return parsed["response"].strip(), None

    if proc.returncode != 0:
        detail = stderr.strip() or raw_out or f"Plugin '{spec.name}' exited with status {proc.returncode}."
        return "", detail[:1000]
    if not raw_out:
        return "", f"Plugin '{spec.name}' returned no output."
    return raw_out, None


def discover_installed_plugins(plugins_dirs: Path | Sequence[Path]) -> dict[str, dict[str, Any]]:
    """Discover manifest-backed plugins across one or more directories (earlier dirs win)."""
    dirs = [plugins_dirs] if isinstance(plugins_dirs, Path) else list(plugins_dirs)
    catalog: dict[str, dict[str, Any]] = {}
    for dir_index, plugins_dir in enumerate(dirs):
        if not plugins_dir.is_dir():
            continue
        for manifest_path in sorted(plugins_dir.glob("*/plugin.json")):
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict) or raw.get("schema_version") != 1:
                continue
            name = raw.get("name")
            executable = raw.get("executable")
            triggers = raw.get("triggers")
            if (
                not isinstance(name, str)
                or PLUGIN_NAME_RE.fullmatch(name) is None
                or name in catalog
                or not isinstance(executable, str)
                or "/" in executable
                or "\\" in executable
                or ".." in executable
                or not isinstance(triggers, list)
                or not triggers
            ):
                continue
            exe_path = (manifest_path.parent / executable).resolve()
            if exe_path.parent != manifest_path.parent.resolve():
                continue
            if not (exe_path.is_file() and os.access(exe_path, os.X_OK)):
                continue
            entry = dict(raw)
            entry["_exe_path"] = str(exe_path)
            entry["_source"] = "custom" if (len(dirs) > 1 and dir_index == 0) else "bundled"
            catalog[name] = entry
    return catalog


def _write_plugins_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _read_raw_plugins_json(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("Plugins configuration must not be a symlink.")
    if not path.exists():
        return {"schema_version": 1, "plugins": []}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("plugins"), list):
        raise ValueError(f"Invalid plugins config in {path}")
    return raw


@contextmanager
def _plugin_config_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_fd = os.open(path.with_suffix(path.suffix + ".lock"),
                      os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


_UNSET = object()


def configured_plugin(path: Path, name: str) -> dict[str, Any] | None:
    matches = [entry for entry in _read_raw_plugins_json(path)["plugins"]
               if isinstance(entry, dict) and entry.get("name") == name]
    if len(matches) > 1:
        raise ValueError(f"Duplicate plugin name {name}; repair the configuration locally.")
    return copy.deepcopy(matches[0]) if matches else None


def set_plugin_entry(name: str, entry: dict[str, Any] | None, *, config_path: Path,
                     expected_current: Any = _UNSET) -> tuple[list[PluginSpec], dict[str, PluginSpec]]:
    """Atomic targeted update shared by owner-chat and local configuration."""
    with _plugin_config_lock(config_path):
        raw = _read_raw_plugins_json(config_path)
        current = configured_plugin(config_path, name)
        if expected_current is not _UNSET and current != expected_current:
            raise ValueError("Plugin changed since preview; review the new configuration before saving.")
        if entry is None and current is None:
            raise ValueError(f"Plugin '{name}' is not currently enabled.")
        other = [item for item in raw["plugins"]
                 if not (isinstance(item, dict) and item.get("name") == name)]
        if entry is not None:
            if entry.get("name") != name:
                raise ValueError("Plugin name does not match the edited entry.")
            specs, triggers, _ = _load_entries_resilient(other)
            _parse_single_plugin(entry, len(other), seen_names={spec.name for spec in specs},
                                 trigger_map=dict(triggers))
            other.append(copy.deepcopy(entry))
        raw["plugins"] = other
        _write_plugins_json(config_path, raw)
        specs, triggers, _ = load_plugins_config_resilient(config_path)
        return specs, triggers


def build_installed_plugin_entry(
    name: str,
    extra_arg: str,
    *,
    plugins_dir: Path | Sequence[Path],
    state_dir: Path,
) -> dict[str, Any]:
    catalog = discover_installed_plugins(plugins_dir)
    manifest = catalog.get(name)
    if manifest is None:
        raise ValueError(f"Unknown installed plugin '{name}'. Run 'plugins available' to list options.")

    command = [str(manifest["_exe_path"])]
    default_args = manifest.get("default_args")
    if isinstance(default_args, list):
        for item in default_args:
            command.append(str(item).replace("{STATE_DIR}", str(state_dir)))

    req_flag = manifest.get("required_arg_flag")
    if isinstance(req_flag, str) and req_flag:
        arg_val = extra_arg.strip()
        hint = str(manifest.get("required_arg_hint") or "<value>")
        if not arg_val:
            raise ValueError(f"Plugin '{name}' requires an argument: plugins enable {name} {hint}")
        pattern = manifest.get("required_arg_pattern")
        allow_multiple = bool(manifest.get("required_arg_multiple", False))
        values = arg_val.split() if allow_multiple else [arg_val]
        seen_vals: set[str] = set()
        for val in values:
            if isinstance(pattern, str) and re.fullmatch(pattern, val) is None:
                raise ValueError(f"Invalid argument for plugin '{name}': {val!r}")
            if val not in seen_vals:
                seen_vals.add(val)
                command.extend([req_flag, val])
    elif extra_arg.strip():
        raise ValueError(f"Plugin '{name}' does not accept extra arguments via chat.")

    entry: dict[str, Any] = {
        "name": name,
        "triggers": list(manifest["triggers"]),
        "command": command,
        "requires_totp": bool(manifest.get("requires_totp", False)),
        "timeout_seconds": int(manifest.get("timeout_seconds", 15)),
    }
    if isinstance(manifest.get("totp_subcommands"), list) and manifest["totp_subcommands"]:
        entry["totp_subcommands"] = list(manifest["totp_subcommands"])
    return entry


def enable_installed_plugin(
    name: str,
    extra_arg: str,
    *,
    plugins_dir: Path | Sequence[Path],
    config_path: Path,
    state_dir: Path,
) -> tuple[list[PluginSpec], dict[str, PluginSpec]]:
    entry = build_installed_plugin_entry(
        name,
        extra_arg,
        plugins_dir=plugins_dir,
        state_dir=state_dir,
    )
    return set_plugin_entry(name, entry, config_path=config_path)


def disable_plugin(
    name: str,
    *,
    config_path: Path,
) -> tuple[list[PluginSpec], dict[str, PluginSpec]]:
    return set_plugin_entry(name, None, config_path=config_path)
