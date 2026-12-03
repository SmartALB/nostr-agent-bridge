#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""TOTP-approved Codex plans, executed through a narrow file/user-service API."""
from __future__ import annotations

from contextlib import ExitStack
import argparse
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

import codex_backend as codex

UNIT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,100}\.service")
ACTIONS = {"start", "stop", "restart", "status", "enable", "disable"}
MAX_CONTENT = 128_000
MAX_OPERATIONS = 24


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


PLAN_SCHEMA = object_schema({
    "version": {"type": "integer", "enum": [1]},
    "summary": {"type": "string"},
    "operations": {"type": "array", "maxItems": MAX_OPERATIONS, "items": {"anyOf": [
        object_schema({"op": {"type": "string", "enum": ["write_file"]},
                       "path": {"type": "string"}, "content": {"type": "string"}}),
        object_schema({"op": {"type": "string", "enum": ["install_user_service"]},
                       "unit": {"type": "string"}, "content": {"type": "string"}}),
        object_schema({"op": {"type": "string", "enum": ["service"]},
                       "unit": {"type": "string"}, "action": {"type": "string", "enum": sorted(ACTIONS)}}),
    ]}},
})


def scope_path(raw: str, protected_dirs=()) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        raise ValueError("Workspace must be an existing absolute, non-symlink directory.")
    resolved = path.resolve()
    home = Path.home().resolve()
    protected = [Path("/"), home, home / ".config", home / ".local",
                 home / ".codex", home / ".ssh", home / ".gnupg", home / "Documents/.envs.d"]
    protected.extend(Path(path).expanduser().resolve() for path in protected_dirs)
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


def open_directory(path: Path, *, create=False) -> int:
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


def target_name(root: Path, relative: str) -> tuple[Path, str]:
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        raise ValueError("Invalid file path.")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts) or relative.startswith("/"):
        raise ValueError("Only relative paths without traversal are allowed.")
    parent = root.joinpath(*parts[:-1])
    fd = open_directory(parent)
    try:
        check_target(fd, parts[-1])
    finally:
        os.close(fd)
    return parent, parts[-1]


def check_target(fd: int, name: str):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("File targets must be regular files, never symlinks or devices.")
    if info.st_uid != os.getuid():
        raise ValueError("Refusing to overwrite a file not owned by the current user.")


def write_atomic(fd: int, name: str, content: str):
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


def validate_unit(content: str):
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
    return dict(codex.backend_environment(), XDG_RUNTIME_DIR=str(runtime),
                DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus")


def systemd_command(args, env, *, accepted=(0,)):
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    if result.returncode not in accepted:
        raise ValueError("systemd operation failed; earlier plan operations may already have completed. No automatic retry.")
    return result.stdout[-4000:]


def unit_search_paths(env) -> list[Path]:
    busctl = shutil.which("busctl")
    if not busctl:
        raise ValueError("busctl is required to inspect the effective user-unit search paths.")
    result = subprocess.run(
        [busctl, "--user", "--json=short", "get-property", "org.freedesktop.systemd1",
         "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "UnitPath"],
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


def validate_effective_units(env, units: set[str], unit_dir: Path):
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


def validate_plan(plan, workspace: Path, services: set[str], unit_dir: Path):
    if not isinstance(plan, dict) or set(plan) != {"version", "summary", "operations"}:
        raise ValueError("Invalid action plan.")
    if type(plan["version"]) is not int or plan["version"] != 1 or not isinstance(plan["summary"], str):
        raise ValueError("Invalid action plan version or summary.")
    ops = plan["operations"]
    if not isinstance(ops, list) or not 1 <= len(ops) <= MAX_OPERATIONS:
        raise ValueError("Plan must contain 1–24 operations.")
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("Invalid operation.")
        kind = op.get("op")
        if not isinstance(kind, str):
            raise ValueError("Invalid operation type.")
        expected = {"write_file": {"op", "path", "content"},
                    "install_user_service": {"op", "unit", "content"},
                    "service": {"op", "unit", "action"}}.get(kind)
        if expected is None or set(op) != expected:
            raise ValueError("Unknown operation or fields.")
        if kind in {"write_file", "install_user_service"}:
            content = op["content"]
            if not isinstance(content, str) or len(content.encode()) > MAX_CONTENT or "\x00" in content:
                raise ValueError("Invalid or oversized file content.")
        if kind == "write_file":
            target_name(workspace, op["path"])
        else:
            if not isinstance(op["unit"], str) or op["unit"] not in services:
                raise ValueError("Service is not explicitly allowlisted.")
            if kind == "service" and (not isinstance(op["action"], str) or op["action"] not in ACTIONS):
                raise ValueError("Service action is not permitted.")
            if kind == "install_user_service":
                validate_unit(op["content"])
    # Existing unit directory ancestors must be symlink-free before any writes.
    ancestor = unit_dir
    while not ancestor.exists() and not ancestor.is_symlink():
        ancestor = ancestor.parent
    fd = open_directory(ancestor)
    os.close(fd)
    fd = open_directory(unit_dir) if unit_dir.exists() else None
    installed = set()
    try:
        for op in ops:
            if op["op"] == "write_file":
                continue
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


def execute_plan(plan, workspace: Path, services: set[str], *, unit_dir: Path | None = None):
    unit_dir = unit_dir or Path.home() / ".config/systemd/user"
    ops = validate_plan(plan, workspace, services, unit_dir)
    service_ops = [op for op in ops if op["op"] != "write_file"]
    env = service_environment() if service_ops else None
    systemctl = shutil.which("systemctl")
    analyze = shutil.which("systemd-analyze")
    if service_ops and (not systemctl or not analyze):
        raise ValueError("systemctl and systemd-analyze are required for service actions.")
    service_names = {op["unit"] for op in service_ops}
    if service_ops:
        validate_effective_units(env, service_names, unit_dir)
    installs = [op for op in ops if op["op"] == "install_user_service"]
    # Verify all generated units before any file/action side effects.
    with tempfile.TemporaryDirectory(prefix="nostr-unit-check-") as tmp:
        for op in installs:
            candidate = Path(tmp) / op["unit"]
            candidate.write_text(op["content"], encoding="utf-8")
            systemd_command([analyze, "--user", "--generators=no", "verify", str(candidate)], env)
    results = []
    with ExitStack() as stack:
        prepared = {}
        # Pin every workspace target before the first write.
        for index, op in enumerate(ops):
            if op["op"] == "write_file":
                parent, name = target_name(workspace, op["path"])
                fd = open_directory(parent)
                stack.callback(os.close, fd)
                prepared[index] = (fd, name, op["content"])
        unit_fd = None
        if installs:
            unit_fd = open_directory(unit_dir, create=True)
            stack.callback(os.close, unit_fd)
        # Refresh even existing units, not only newly installed definitions.
        dirty_units = bool(service_ops)
        for index, op in enumerate(ops):
            if op["op"] == "write_file":
                fd, name, content = prepared[index]
                write_atomic(fd, name, content)
                results.append(f"Wrote {name}")
            elif op["op"] == "install_user_service":
                write_atomic(unit_fd, op["unit"], op["content"])
                results.append(f"Installed {op['unit']}")
                dirty_units = True
            else:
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
            systemd_command([systemctl, "--user", "daemon-reload"], env)
            validate_effective_units(env, service_names, unit_dir)
    return "\n".join(results)


def read_request():
    raw = sys.stdin.buffer.read(codex.MAX_INPUT_BYTES + 1)
    if len(raw) > codex.MAX_INPUT_BYTES:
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
    if model is not None and (not isinstance(model, str) or not codex.MODEL_RE.fullmatch(model)):
        raise ValueError("Invalid model.")
    return request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-dir", required=True)
    parser.add_argument("--allow-service", action="append", default=[])
    parser.add_argument("--protect-dir", action="append", default=[],
                        help="Operator-supplied bridge config/state/install directory to exclude.")
    parser.add_argument("--codex-bin", default="codex")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        request = None if args.check else read_request()
        workspace, services = validate_scope(args.allow_dir, args.allow_service, args.protect_dir)
        binary = codex.check_backend(args.codex_bin)
        if args.check:
            fd = open_directory(workspace)
            os.close(fd)
            if services:
                service_environment()
                if any(not shutil.which(name) for name in ("systemctl", "systemd-analyze", "busctl")):
                    raise ValueError("systemd user tools are required.")
                validate_effective_units(service_environment(), services, Path.home() / ".config/systemd/user")
            print("Codex actions ready: explicit workspace/services, TOTP approval required.")
            return 0
        with tempfile.TemporaryDirectory(prefix="nostr-action-plan-") as tmp:
            schema = Path(tmp) / "schema.json"
            schema.write_text(json.dumps(PLAN_SCHEMA), encoding="utf-8")
            final_message = Path(tmp) / "final-message.json"
            command = codex.build_command(binary, request.get("model"))
            command[-1:-1] = ["--output-schema", str(schema), "--output-last-message", str(final_message)]
            instructions = (
                "Produce only a JSON action plan for the single owner-approved task. "
                "Do not execute tools. Never invent credentials. Do not broaden the task. "
                "Allowed operations: write_file within the workspace using relative paths, "
                "install_user_service and service for explicitly listed unit names only. "
                "File parents must already exist. Preserve necessary stop/write/start ordering. "
                "Services must exist locally or be installed before a control operation. "
                "Service code runs as the real user. "
                "No system services, sudo, arbitrary commands, dependencies or aliases. "
                "If impossible return an empty operations list and explain in summary. "
                f"Workspace: {workspace}. Allowed services: {sorted(services)}."
            )
            for i, value in enumerate(command):
                if value.startswith("developer_instructions="):
                    command[i] = "developer_instructions=" + json.dumps(instructions)
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, env=codex.backend_environment())
            stdout, _ = process.communicate(input=request["prompt"])
            result = codex.parse_result(stdout, process.returncode)
            if "error" in result:
                raise ValueError(result["error"])
            with final_message.open(encoding="utf-8") as handle:
                final = handle.read(MAX_CONTENT * MAX_OPERATIONS + 100_001)
            if len(final.encode()) > MAX_CONTENT * MAX_OPERATIONS + 100_000:
                raise ValueError("Action plan exceeds output limit.")
            plan = json.loads(final)
        response = execute_plan(plan, workspace, services)
        print(json.dumps({"response": response, "conversation_id": None}))
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        if args.check:
            print(str(exc)[:1000], file=sys.stderr)
            return 2
        print(json.dumps({"error": str(exc)[:800] +
                          " No automatic retry; inspect state because earlier operations may have completed."}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
