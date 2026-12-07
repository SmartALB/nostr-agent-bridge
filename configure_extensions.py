# SPDX-License-Identifier: AGPL-3.0-only
"""Local menus for installed plugins, exact unit allowlists and new user services."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shlex

from init_bridge import default_xdg_dirs, prompt_value, styled
from plugin_runner import (
    build_installed_plugin_entry, configured_plugin, discover_installed_plugins,
    load_plugins_config_resilient, set_plugin_entry,
)
from service_config import (
    UNIT_RE, activate_unit, available_units, create_units, render_service, require_existing_unit,
)


def _confirm(label: str) -> bool:
    return prompt_value(label + " (y/N)", "N").casefold() in {"y", "yes"}


class ExtensionConfigurator:
    def __init__(self, config_dir: Path, settings: dict, *, install_dir: Path | None = None):
        self.config_dir = config_dir
        self.install_dir = install_dir or Path(__file__).parent
        self.plugin_dirs = [config_dir / "plugins", self.install_dir / "plugins"]
        _, _, state = default_xdg_dirs()
        self.state_dir = Path(settings.get("NOSTR_STATE_DIR") or state).expanduser()
        self.path = Path(settings.get("NOSTR_PLUGINS_FILE") or (config_dir / "plugins.json")).expanduser()
        if not self.path.is_absolute() or not self.state_dir.is_absolute():
            raise ValueError("Plugin configuration and state paths must be absolute.")
        xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        self.unit_dir = xdg_config / "systemd/user"

    def catalog(self):
        return discover_installed_plugins(self.plugin_dirs)

    def show_plugins(self) -> None:
        catalog = self.catalog()
        active, _, warnings = load_plugins_config_resilient(self.path)
        active_names = {spec.name for spec in active}
        print(styled("\nInstalled plugin catalog"))
        for name, manifest in catalog.items():
            current = configured_plugin(self.path, name)
            status = ("enabled" if name in active_names else
                      "invalid/skipped" if current and current.get("enabled", True) is not False else "disabled")
            print(f"  {name}: {status} "
                  f"({manifest.get('_source', 'installed')}) — {manifest.get('description', '')}")
        for name in sorted(active_names - set(catalog)):
            print(f"  {name}: enabled (manual/custom entry; no installed catalog manifest)")
        if warnings:
            print(f"  {len(warnings)} invalid plugin configuration item(s) skipped; review them locally.")
        print("Only already installed, reviewed plugins can be activated here.")
        print("Operator/general members share enabled plugins and always need their own TOTP.")
        print("No plugins are downloaded or executed by this configuration menu.")

    def preview_save(self, name: str, entry: dict | None, current: dict | None) -> bool:
        print(styled(f"\nProposed plugin change: {name}"))
        print("Disable this plugin." if entry is None else json.dumps(entry, indent=2))
        print("Other plugin entries are preserved. No service is started by this change.")
        if not _confirm("Save this exact change?"):
            return False
        set_plugin_entry(name, entry, config_path=self.path, expected_current=current)
        print("Saved. The running bridge reloads plugin changes on its next received command.")
        print("Any pending owner plugin approvals are cancelled on reload; request them again.")
        return True

    def allowed_services(self) -> list[str]:
        current = configured_plugin(self.path, "service-toggle")
        if not current:
            return []
        command = current.get("command")
        if not isinstance(command, list):
            raise ValueError("Invalid service-toggle command; repair it locally.")
        result = []
        index = 1
        while index < len(command):
            arg = command[index]
            if arg == "--allow-service":
                if index + 1 >= len(command):
                    raise ValueError("Incomplete --allow-service setting.")
                result.append(command[index + 1])
                index += 2
            elif arg.startswith("--allow-service="):
                result.append(arg.split("=", 1)[1])
                index += 1
            else:
                index += 1
        if any(not isinstance(unit, str) or UNIT_RE.fullmatch(unit) is None for unit in result):
            raise ValueError("Service menu supports exact .service/.timer names only.")
        return list(dict.fromkeys(result))

    def change_services(self, units: list[str], *, remove: bool = False) -> None:
        current = configured_plugin(self.path, "service-toggle")
        allowed = self.allowed_services()
        if not units:
            raise ValueError("Specify at least one exact unit name.")
        for name in units:
            if UNIT_RE.fullmatch(name) is None:
                raise ValueError("Use exact .service/.timer names.")
            if remove:
                if name not in allowed:
                    raise ValueError(f"{name} is not currently allowlisted.")
            else:
                info = require_existing_unit(name)
                print(f"Grant: {name} — {info['FragmentPath']}")
        updated = [name for name in allowed if name not in units] if remove else list(dict.fromkeys(allowed + units))
        if updated:
            generated = build_installed_plugin_entry(
                "service-toggle", " ".join(updated), plugins_dir=self.plugin_dirs, state_dir=self.state_dir)
            entry = generated
            if current:
                if current["command"][0] != generated["command"][0]:
                    raise ValueError("Existing service-toggle executable differs from the installed catalog; review it locally.")
                entry = copy.deepcopy(current)
                preserved, index = [current["command"][0]], 1
                while index < len(current["command"]):
                    arg = current["command"][index]
                    if arg == "--allow-service":
                        index += 2
                    elif arg.startswith("--allow-service="):
                        index += 1
                    else:
                        preserved.append(arg)
                        index += 1
                for name in updated:
                    preserved += ["--allow-service", name]
                entry["command"] = preserved
                entry["totp_subcommands"] = list(dict.fromkeys(
                    list(entry.get("totp_subcommands", [])) + ["start", "stop", "restart"]))
            if not remove:
                entry["enabled"] = True
        else:
            entry = None
            print("Removing the last unit disables service-toggle, but does not stop or delete any unit.")
        print("Previous allowlist:", ", ".join(allowed) or "(none)")
        print("New allowlist:     ", ", ".join(updated) or "(none)")
        print("This changes only service-toggle, not the AI backend's service allowlist.")
        print("Allowlisting a unit does not sandbox its executable or dependencies.")
        self.preview_save("service-toggle", entry, current)

    def configure_plugin(self, name: str) -> None:
        manifest = self.catalog().get(name)
        if not manifest:
            raise ValueError("Choose a plugin from the installed catalog.")
        if name == "service-toggle":
            units = prompt_value("Existing user units to ADD (space-separated)").split()
            self.change_services(units)
            return
        current = configured_plugin(self.path, name)
        # Existing operator settings and unknown fields survive an edit. Do not
        # silently rebuild an enabled custom command from manifest defaults.
        if current:
            entry = copy.deepcopy(current)
            print("Keeping the current command/arguments unless you explicitly change a supported setting.")
        else:
            extra = ""
            if manifest.get("required_arg_flag"):
                extra = prompt_value(f"Required argument {manifest.get('required_arg_hint', '')}")
            entry = build_installed_plugin_entry(
                name, extra, plugins_dir=self.plugin_dirs, state_dir=self.state_dir)
        entry["enabled"] = True  # Explicit Enable/configure also reactivates disabled entries.
        if name == "inbox-note":
            args = entry["command"]
            if "--file" not in args or args.index("--file") + 1 >= len(args):
                raise ValueError("Inbox-note has no supported --file setting; review it locally.")
            index = args.index("--file") + 1
            target = Path(prompt_value("Absolute Markdown inbox file (notes are appended)", args[index])).expanduser()
            if (not target.is_absolute() or not target.parent.is_dir() or target.is_symlink()
                    or target.suffix.casefold() != ".md" or (target.exists() and not target.is_file())):
                raise ValueError("Use an absolute non-symlink .md file in an existing directory.")
            if target.resolve().is_relative_to(self.config_dir.resolve()) or target.resolve().is_relative_to(self.install_dir.resolve()):
                raise ValueError("Do not use bridge configuration or installed code as the notes file.")
            entry["command"][index] = str(target)
        elif current and manifest.get("required_arg_flag"):
            if manifest.get("required_arg_multiple"):
                raise ValueError("This custom multi-argument plugin requires manual configuration.")
            flag = manifest["required_arg_flag"]
            args = entry["command"]
            if flag not in args or args.index(flag) + 1 >= len(args):
                raise ValueError("Plugin arguments require manual review.")
            index = args.index(flag) + 1
            value = prompt_value(f"Plugin argument {manifest.get('required_arg_hint', flag)}", args[index])
            # Validate the new argument against the installed manifest.
            build_installed_plugin_entry(name, value, plugins_dir=self.plugin_dirs, state_dir=self.state_dir)
            entry["command"][index] = value
        default = "y" if entry.get("requires_totp") else "N"
        entry["requires_totp"] = prompt_value("Require owner TOTP for EVERY invocation? (y/N)", default).casefold() in {"y", "yes"}
        print("Manifest-gated mutating subcommands remain TOTP-protected.")
        self.preview_save(name, entry, current)

    def plugin_menu(self) -> None:
        self.show_plugins()
        print("\n1. Enable/configure installed plugin\n2. Disable plugin\n0. Back")
        choice = prompt_value("Choice", "0")
        if choice == "0":
            return
        name = prompt_value("Plugin name")
        if choice == "1":
            self.configure_plugin(name)
        elif choice == "2":
            current = configured_plugin(self.path, name)
            if current is None:
                raise ValueError("Plugin is not enabled.")
            self.preview_save(name, None, current)
        else:
            raise ValueError("Unknown plugin menu choice.")

    def new_service(self) -> None:
        print(styled("\nCreate a new USER service (not a system/root service)"))
        print("Executable code runs with your user's permissions, outside the bot workspace boundary.")
        print("Do not put passwords/tokens in command arguments. No shell is added automatically.")
        name = prompt_value("Unique service name", "nostr-my-job.service")
        description = prompt_value("Description", name)
        command = prompt_value("Command: absolute executable followed by arguments")
        directory = prompt_value("Existing absolute working directory", str(Path.home()))
        print("1. Run once when started\n2. Long-running program\n3. Periodic job with timer")
        mode = prompt_value("Service mode", "1")
        if mode not in {"1", "2", "3"}:
            raise ValueError("Choose 1, 2 or 3.")
        interval = int(prompt_value("Interval in minutes", "10")) if mode == "3" else None
        files = render_service(name, command, directory, description,
                               kind="simple" if mode == "2" else "oneshot", interval=interval)
        for filename, content in files.items():
            print(styled(f"\n{self.unit_dir / filename}"))
            print(content)
        print("Existing units and drop-ins are never overwritten. Nothing starts or autostarts yet.")
        if not _confirm("Validate and create these unit files?"):
            return
        create_units(files, self.unit_dir)
        print("Created and reloaded the user manager. Units have not been started or enabled.")
        managed_unit = name.removesuffix(".service") + ".timer" if interval is not None else name
        if interval is not None:
            print("Timer: first run about one minute after activation, then the interval after each job finishes.")
        if _confirm(f"Allow the bot to control {managed_unit} via service-toggle?"):
            units = [managed_unit] if interval is None else [name, managed_unit]
            self.change_services(units)
        enable = _confirm(f"Enable {managed_unit} at user-manager startup?")
        start = _confirm(f"Start {managed_unit} NOW?")
        if enable or start:
            activate_unit(managed_unit, enable=enable, start=start)
        print("Created units persist independently of the bridge; uninstalling the bot does not remove them.")
        print("To inspect:", shlex.join(["systemctl", "--user", "status", managed_unit]))
        print("To stop/disable:", shlex.join(["systemctl", "--user", "disable", "--now", managed_unit]))

    def service_menu(self) -> None:
        print(styled("\nUser services and timers"))
        print("1. List existing user units\n2. Show bot service-toggle allowlist")
        print("3. Add existing unit(s) to allowlist\n4. Remove unit(s) from allowlist")
        print("5. Create new service / periodic timer\n0. Back")
        choice = prompt_value("Choice", "0")
        if choice == "0":
            return
        if choice == "1":
            print(available_units())
        elif choice == "2":
            current = configured_plugin(self.path, "service-toggle")
            if current and current.get("enabled", True) is False:
                print("service-toggle is disabled; the following is its saved, inactive allowlist.")
            print("\n".join(self.allowed_services()) or "No units allowlisted.")
        elif choice in {"3", "4"}:
            units = prompt_value("Exact unit names (space-separated)").split()
            self.change_services(units, remove=choice == "4")
        elif choice == "5":
            self.new_service()
        else:
            raise ValueError("Unknown service menu choice.")
