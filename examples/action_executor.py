#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Shared deterministic executor for TOTP-approved workspace and user-service plans.

All AI backends (Claude, Codex, and future verified adapters) produce a JSON plan
matching PLAN_SCHEMA without executing host tools directly. This module validates
the full plan up front and executes only allowlisted, symlink-safe operations.
"""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from typing import Any

UNIT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,100}\.service")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
ACTIONS = {"start", "stop", "restart", "status", "enable", "disable"}
MAX_INPUT_BYTES = 1_000_000
MAX_CONTENT = 128_000
MAX_OPERATIONS = 24
MAX_LIST_ENTRIES = 200


def backend_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL") if key in os.environ}


def object_schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


PLAN_SCHEMA = object_schema({
    "version": {"type": "integer", "enum": [1]},
    "summary": {"type": "string"},
    "operations": {
        "type": "array",
        "maxItems": MAX_OPERATIONS,
        "items": {
            "anyOf": [
                object_schema({
                    "op": {"type": "string", "enum": ["list_files"]},
                    "path": {"type": "string"},
                }),
                object_schema({
                    "op": {"type": "string", "enum": ["read_file"]},
                    "path": {"type": "string"},
                }),
                object_schema({
                    "op": {"type": "string", "enum": ["write_file"]},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                }),
                object_schema({
                    "op": {"type": "string", "enum": ["install_user_service"]},
                    "unit": {"type": "string"},
                    "content": {"type": "string"},
                }),
                object_schema({
                    "op": {"type": "string", "enum": ["service"]},
                    "unit": {"type": "string"},
                    "action": {"type": "string", "enum": sorted(ACTIONS)},
                }),
            ]
        },
    },
})


def scope_path(raw: str, protected_dirs=()) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        raise ValueError("Workspace must be an existing absolute, non-symlink directory.")
    resolved = path.resolve()
    home = Path.home().resolve()
    protected = [
        Path("/"),
        home,
        home / ".config",
        home / ".local",
        home / ".codex",
        home / ".claude",
        home / ".gemini",
        home / ".ssh",
        home / ".gnupg",
        home / "Documents/.envs.d",
    ]
    protected.extend(Path(item).expanduser().resolve() for item in protected_dirs)
    protected.append(Path(__file__).resolve().parent.parent)
    # Neither a credential/config directory nor an ancestor containing it.
    if resolved in (Path("/"), home) or any(
        resolved == item or resolved in item.parents or item in resolved.parents
        for item in protected[2:]
    ):
        raise ValueError("Workspace must not include home, credentials, bridge state, or config directories.")
    if not resolved.is_relative_to(home):
        raise ValueError("Workspace must be a dedicated directory below the current user's home.")
    if path.stat().st_uid != os.getuid():
        raise ValueError("Workspace must be owned by the current user.")
    return path


def validate_scope(raw: str, services: list[str], protected_dirs=()) -> tuple[Path, set[str]]:
    workspace = scope_path(raw, protected_dirs)
    if any(not UNIT_RE.fullmatch(unit) for unit in services):
        raise ValueError("Allow only exact simple NAME.service units; no templates, paths, or wildcards.")
    return workspace, set(services)


def open_directory(path: Path, *, create: bool = False) -> int:
    """Pin each component, refusing symlinks even when ancestors are exchanged."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            if part in ("", ".", ".."):
                raise ValueError("Invalid directory component.")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def target_dir(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or "\x00" in relative:
        raise ValueError("Invalid directory path.")
    cleaned = relative.strip()
    if cleaned in ("", "."):
        fd = open_directory(root)
        os.close(fd)
        return root
    if cleaned.startswith("/") or cleaned.endswith("/"):
        cleaned = cleaned.rstrip("/")
        if not cleaned or cleaned.startswith("/"):
            raise ValueError("Only relative paths without traversal are allowed.")
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Only relative paths without traversal are allowed.")
    directory = root.joinpath(*parts)
    fd = open_directory(directory)
    os.close(fd)
    return directory


def target_name(root: Path, relative: str, *, must_exist: bool = False) -> tuple[Path, str]:
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        raise ValueError("Invalid file path.")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts) or relative.startswith("/"):
        raise ValueError("Only relative paths without traversal are allowed.")
    parent = root.joinpath(*parts[:-1])
    fd = open_directory(parent)
    try:
        check_target(fd, parts[-1], must_exist=must_exist)
    finally:
        os.close(fd)
    return parent, parts[-1]


def check_target(fd: int, name: str, *, must_exist: bool = False) -> None:
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        if must_exist:
            raise ValueError("File does not exist.") from None
        return
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("File targets must be regular files, never symlinks or devices.")
    if info.st_uid != os.getuid():
        raise ValueError("Refusing to access a file not owned by the current user.")


def read_regular_file(fd: int, name: str) -> str:
    check_target(fd, name, must_exist=True)
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("File targets must be user-owned regular files.")
        with os.fdopen(file_fd, "rb") as handle:
            file_fd = -1
            raw = handle.read(MAX_CONTENT + 1)
    finally:
        if file_fd >= 0:
            os.close(file_fd)
    if len(raw) > MAX_CONTENT:
        raise ValueError("File exceeds maximum readable size.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("File is not valid UTF-8 text.") from exc


def list_directory_entries(fd: int) -> list[str]:
    entries: list[str] = []
    for name in sorted(os.listdir(fd)):
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            entries.append(name + "/")
        elif stat.S_ISREG(info.st_mode):
            entries.append(name)
        if len(entries) >= MAX_LIST_ENTRIES:
            break
    return entries


def write_atomic(fd: int, name: str, content: str) -> None:
    check_target(fd, name)
    temporary = ".nostr-action-" + uuid.uuid4().hex
    file_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(file_fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass


def validate_unit(content: str) -> None:
    allowed = {
        "Unit": {"Description", "After"},
        "Service": {"Type", "ExecStart", "WorkingDirectory", "Restart", "RestartSec", "Environment"},
        "Install": {"WantedBy"},
    }
    section = None
    seen = set()
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.endswith("\\"):
            raise ValueError("Unit continuation lines are not supported.")
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            if section not in allowed:
                raise ValueError("Unsupported unit section.")
            continue
        if "=" not in line or section not in allowed:
            raise ValueError("Invalid unit directive.")
        key, value = (part.strip() for part in line.split("=", 1))
        if key not in allowed[section] or (section, key) in seen:
            raise ValueError("Unsupported or duplicate unit directive.")
        seen.add((section, key))
        if key == "WantedBy" and value != "default.target":
            raise ValueError("Only WantedBy=default.target is allowed.")
        if key == "After" and any(v not in {"default.target", "network.target", "network-online.target"} for v in value.split()):
            raise ValueError("Unsupported unit dependency.")
        if key == "ExecStart" and not value.startswith("/"):
            raise ValueError("ExecStart must use an absolute executable path.")
    if ("Service", "ExecStart") not in seen:
        raise ValueError("A service requires ExecStart.")


def service_environment() -> dict[str, str]:
    runtime = Path("/run/user") / str(os.getuid())
    info = runtime.lstat()
    bus = (runtime / "bus").lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Trusted systemd user runtime directory is unavailable.")
    if not stat.S_ISSOCK(bus.st_mode) or bus.st_uid != os.getuid():
        raise ValueError("Trusted systemd user bus is unavailable.")
    return dict(
        backend_environment(),
        XDG_RUNTIME_DIR=str(runtime),
        DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus",
    )


def systemd_command(args: list[str], env: dict[str, str], *, accepted=(0,)) -> str:
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    if result.returncode not in accepted:
        raise ValueError("systemd operation failed; earlier plan operations may already have completed. No automatic retry.")
    return result.stdout[-4000:]


def unit_search_paths(env: dict[str, str]) -> list[Path]:
    busctl = shutil.which("busctl")
    if not busctl:
        raise ValueError("busctl is required to inspect the effective user-unit search paths.")
    result = subprocess.run(
        [
            busctl, "--user", "--json=short", "get-property", "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "UnitPath",
        ],
        env=env, capture_output=True, text=True, timeout=15,
    )
    if result.returncode or len(result.stdout) > 128_000:
        raise ValueError("Could not inspect the systemd user manager's unit paths.")
    value = json.loads(result.stdout)
    paths = value.get("data") if isinstance(value, dict) and value.get("type") == "as" else None
    if not isinstance(paths, list) or not paths or len(paths) > 128 or any(
        not isinstance(path, str) or not Path(path).is_absolute() for path in paths
    ):
        raise ValueError("Invalid systemd user-manager unit paths.")
    return [Path(path) for path in paths]


def validate_effective_units(env: dict[str, str], units: set[str], unit_dir: Path) -> None:
    paths = unit_search_paths(env)
    if unit_dir not in paths:
        raise ValueError("Configured local unit directory is not in this user manager's search path.")
    for unit in units:
        dropins = {"service.d", unit + ".d"}
        # systemd applies dashed-prefix drop-ins as well as exact/type drop-ins.
        stem = unit.removesuffix(".service")
        dropins.update(stem[:index + 1] + ".service.d" for index, char in enumerate(stem) if char == "-")
        for root in paths:
            for name in dropins:
                candidate = root / name
                if candidate.exists() or candidate.is_symlink():
                    raise ValueError("Applicable systemd drop-ins are not supported by this action profile.")
            candidate = root / unit
            if root != unit_dir and (candidate.exists() or candidate.is_symlink()):
                raise ValueError("Service is shadowed/duplicated in another systemd unit search directory.")


def validate_plan(plan: Any, workspace: Path, services: set[str], unit_dir: Path) -> list[dict[str, Any]]:
    if not isinstance(plan, dict) or set(plan) != {"version", "summary", "operations"}:
        raise ValueError("Invalid action plan.")
    if type(plan["version"]) is not int or plan["version"] != 1 or not isinstance(plan["summary"], str):
        raise ValueError("Invalid action plan version or summary.")
    ops = plan["operations"]
    if not isinstance(ops, list) or not 1 <= len(ops) <= MAX_OPERATIONS:
        raise ValueError("Plan must contain 1–24 operations.")
    written_paths: set[str] = set()
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("Invalid operation.")
        kind = op.get("op")
        if not isinstance(kind, str):
            raise ValueError("Invalid operation type.")
        expected = {
            "list_files": {"op", "path"},
            "read_file": {"op", "path"},
            "write_file": {"op", "path", "content"},
            "install_user_service": {"op", "unit", "content"},
            "service": {"op", "unit", "action"},
        }.get(kind)
        if expected is None or set(op) != expected:
            raise ValueError("Unknown operation or fields.")
        if kind in {"write_file", "install_user_service"}:
            content = op["content"]
            if not isinstance(content, str) or len(content.encode()) > MAX_CONTENT or "\x00" in content:
                raise ValueError("Invalid or oversized file content.")
        if kind == "list_files":
            target_dir(workspace, op["path"])
        elif kind == "read_file":
            target_name(workspace, op["path"], must_exist=op["path"] not in written_paths)
        elif kind == "write_file":
            target_name(workspace, op["path"])
            written_paths.add(op["path"])
        else:
            if not isinstance(op["unit"], str) or op["unit"] not in services:
                raise ValueError("Service is not explicitly allowlisted.")
            if kind == "service" and (not isinstance(op["action"], str) or op["action"] not in ACTIONS):
                raise ValueError("Service action is not permitted.")
            if kind == "install_user_service":
                validate_unit(op["content"])
    service_ops = [op for op in ops if op["op"] in {"install_user_service", "service"}]
    if service_ops:
        # Existing unit directory ancestors must be symlink-free before any writes.
        ancestor = unit_dir
        while not ancestor.exists() and not ancestor.is_symlink():
            ancestor = ancestor.parent
        fd = open_directory(ancestor)
        os.close(fd)
        fd = open_directory(unit_dir) if unit_dir.exists() else None
        installed: set[str] = set()
        try:
            for op in service_ops:
                unit = op["unit"]
                if fd is not None:
                    check_target(fd, unit)
                dropins = unit_dir / (unit + ".d")
                if dropins.exists() or dropins.is_symlink():
                    raise ValueError("Service drop-ins are not supported by this action profile.")
                if op["op"] == "install_user_service":
                    installed.add(unit)
                elif unit not in installed:
                    if fd is None:
                        raise ValueError("Service must exist locally or be installed before controlling it.")
                    unit_fd = os.open(unit, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                    with os.fdopen(unit_fd, "r", encoding="utf-8") as handle:
                        content = handle.read(MAX_CONTENT + 1)
                    if len(content.encode()) > MAX_CONTENT:
                        raise ValueError("Existing unit is oversized.")
                    validate_unit(content)
        finally:
            if fd is not None:
                os.close(fd)
    return ops


def execute_plan(
    plan: Any,
    workspace: Path,
    services: set[str],
    *,
    unit_dir: Path | None = None,
) -> str:
    unit_dir = unit_dir or Path.home() / ".config/systemd/user"
    ops = validate_plan(plan, workspace, services, unit_dir)
    service_ops = [op for op in ops if op["op"] in {"install_user_service", "service"}]
    env = service_environment() if service_ops else None
    systemctl = shutil.which("systemctl")
    analyze = shutil.which("systemd-analyze")
    if service_ops and (not systemctl or not analyze):
        raise ValueError("systemctl and systemd-analyze are required for service actions.")
    service_names = {op["unit"] for op in service_ops}
    if service_ops:
        assert env is not None
        validate_effective_units(env, service_names, unit_dir)
    installs = [op for op in ops if op["op"] == "install_user_service"]
    # Verify all generated units before any file/action side effects.
    if installs:
        assert env is not None and analyze is not None
        with tempfile.TemporaryDirectory(prefix="nostr-unit-check-") as tmp:
            for op in installs:
                candidate = Path(tmp) / op["unit"]
                candidate.write_text(op["content"], encoding="utf-8")
                systemd_command([analyze, "--user", "--generators=no", "verify", str(candidate)], env)
    results: list[str] = []
    with ExitStack() as stack:
        prepared: dict[int, tuple[int, str, str]] = {}
        prepared_reads: dict[int, tuple[int, str]] = {}
        prepared_lists: dict[int, tuple[int, str]] = {}
        # Pin every workspace target before the first write.
        for index, op in enumerate(ops):
            kind = op["op"]
            if kind == "write_file":
                parent, name = target_name(workspace, op["path"])
                fd = open_directory(parent)
                stack.callback(os.close, fd)
                prepared[index] = (fd, name, op["content"])
            elif kind == "read_file":
                parent, name = target_name(workspace, op["path"], must_exist=False)
                fd = open_directory(parent)
                stack.callback(os.close, fd)
                prepared_reads[index] = (fd, name)
            elif kind == "list_files":
                directory = target_dir(workspace, op["path"])
                fd = open_directory(directory)
                stack.callback(os.close, fd)
                prepared_lists[index] = (fd, op["path"].strip() or ".")
        unit_fd = None
        if installs:
            unit_fd = open_directory(unit_dir, create=True)
            stack.callback(os.close, unit_fd)
        # Refresh even existing units, not only newly installed definitions.
        dirty_units = bool(service_ops)
        for index, op in enumerate(ops):
            kind = op["op"]
            if kind == "list_files":
                fd, label = prepared_lists[index]
                entries = list_directory_entries(fd)
                listing = "\n".join(entries) if entries else "(empty)"
                results.append(f"List {label}:\n{listing}")
            elif kind == "read_file":
                fd, name = prepared_reads[index]
                content = read_regular_file(fd, name)
                results.append(f"Read {op['path']}:\n{content}")
            elif kind == "write_file":
                fd, name, content = prepared[index]
                write_atomic(fd, name, content)
                results.append(f"Wrote {name}")
            elif kind == "install_user_service":
                assert unit_fd is not None
                write_atomic(unit_fd, op["unit"], op["content"])
                results.append(f"Installed {op['unit']}")
                dirty_units = True
            else:
                assert env is not None and systemctl is not None
                if dirty_units:
                    systemd_command([systemctl, "--user", "daemon-reload"], env)
                    validate_effective_units(env, service_names, unit_dir)
                    dirty_units = False
                output = systemd_command(
                    [systemctl, "--user", op["action"], op["unit"]], env,
                    accepted=(0, 3) if op["action"] == "status" else (0,),
                )
                results.append(f"{op['action']} {op['unit']}\n{output}".strip())
        if dirty_units:
            assert env is not None and systemctl is not None
            systemd_command([systemctl, "--user", "daemon-reload"], env)
            validate_effective_units(env, service_names, unit_dir)
    return "\n".join(results)


def read_action_request() -> dict[str, Any]:
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Request exceeds input limit.")
    request = json.loads(raw)
    if not isinstance(request, dict) or request.get("admin_mode") is not True:
        raise ValueError("Action wrapper only accepts TOTP-approved admin_mode=true requests.")
    if not isinstance(request.get("prompt"), str) or not request["prompt"].strip():
        raise ValueError("Missing concrete task.")
    if not isinstance(request.get("request_id"), str) or not 1 <= len(request["request_id"]) <= 200:
        raise ValueError("A stable request_id is required.")
    if request.get("conversation_id") is not None:
        raise ValueError("Action sessions must not be resumed.")
    model = request.get("model")
    if model is not None and (not isinstance(model, str) or not MODEL_RE.fullmatch(model)):
        raise ValueError("Invalid model.")
    return request


def build_planner_instructions(workspace: Path, services: set[str]) -> str:
    return (
        "Produce only a JSON action plan for the single owner-approved task. "
        "Do not execute tools. Never invent credentials. Do not broaden the task. "
        "Allowed operations: list_files, read_file, and write_file within the workspace "
        "using relative paths, plus install_user_service and service for explicitly listed "
        "unit names only. File parents must already exist. Preserve necessary stop/write/start "
        "ordering. Services must exist locally or be installed before a control operation. "
        "Service code runs as the real user. "
        "No system services, sudo, arbitrary commands, dependencies or aliases. "
        "If impossible return an empty operations list and explain in summary. "
        f"Workspace: {workspace}. Allowed services: {sorted(services)}."
    )


def check_scope_prerequisites(workspace: Path, services: set[str]) -> None:
    fd = open_directory(workspace)
    os.close(fd)
    if services:
        env = service_environment()
        if any(not shutil.which(name) for name in ("systemctl", "systemd-analyze", "busctl")):
            raise ValueError("systemd user tools are required.")
        validate_effective_units(env, services, Path.home() / ".config/systemd/user")
