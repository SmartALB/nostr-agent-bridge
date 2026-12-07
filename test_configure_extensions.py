# SPDX-License-Identifier: AGPL-3.0-only
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import nostr_sdk as ns
import configure_bridge
import configure_extensions as extensions
from configure_extensions import ExtensionConfigurator
import nostr_bot
import plugin_runner
import service_config


SOURCE = Path(__file__).parent


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.units = self.root / "systemd/user"

    def render(self, **changes):
        args = dict(name="nostr-demo.service", command=shlex.join([sys.executable, "-V"]),
                    directory=str(self.root), description="Demo")
        args.update(changes)
        return service_config.render_service(**args)

    def test_service_and_timer_have_no_implicit_start_and_no_privilege_directives(self):
        files = self.render(interval=10)
        self.assertEqual(set(files), {"nostr-demo.service", "nostr-demo.timer"})
        self.assertIn("Type=oneshot", files["nostr-demo.service"])
        self.assertIn("NoNewPrivileges=yes", files["nostr-demo.service"])
        self.assertIn("OnActiveSec=1min", files["nostr-demo.timer"])
        self.assertIn("OnUnitInactiveSec=10min", files["nostr-demo.timer"])
        self.assertNotIn("RemainAfterExit", files["nostr-demo.service"])
        self.assertNotIn("User=", files["nostr-demo.service"])

    def test_command_is_quoted_without_shell_variable_or_specifier_expansion(self):
        command = shlex.join([sys.executable, "a b", "$HOME", "%n", 'a"b'])
        content = self.render(command=command)["nostr-demo.service"]
        self.assertIn('"a b"', content)
        self.assertIn('"$$HOME"', content)
        self.assertIn('"%%n"', content)
        self.assertIn('"a\\"b"', content)
        self.assertNotIn("/bin/sh", content)

    def test_working_directory_uses_path_escaping_not_execstart_quoting(self):
        directory = self.root / "folder with spaces"
        directory.mkdir()
        content = self.render(directory=str(directory))["nostr-demo.service"]
        line = next(line for line in content.splitlines() if line.startswith("WorkingDirectory="))
        self.assertTrue(line.startswith("WorkingDirectory=/"))
        self.assertIn("folder\\x20with\\x20spaces", line)
        self.assertNotIn('WorkingDirectory="', line)

    def test_invalid_names_control_characters_relative_commands_and_intervals_rejected(self):
        for changes in (
            {"name": "../evil.service"}, {"name": "dbus.service"},
            {"name": "nostr-agent-bridge.service"}, {"description": "x\n[Service]\nExecStart=/evil"},
            {"command": "echo hi"}, {"command": "/not/existing"},
            {"directory": "."}, {"interval": 0}, {"interval": 10081},
            {"kind": "simple", "interval": 10},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.render(**changes)

    def test_creation_verifies_then_exclusively_saves_and_reloads_but_never_activates(self):
        files = self.render(interval=10)
        with patch.object(service_config, "_unit_paths", return_value=[self.units]), \
                patch.object(service_config, "inspect_unit", return_value={"LoadState": "not-found"}), \
                patch.object(service_config.shutil, "which", return_value="/usr/bin/tool"), \
                patch.object(service_config.os, "geteuid", return_value=1000), \
                patch.object(service_config, "_run", return_value="") as run:
            service_config.create_units(files, self.units)
        for name, content in files.items():
            self.assertEqual((self.units / name).read_text(), content)
            self.assertEqual((self.units / name).stat().st_mode & 0o777, 0o600)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][:3], ["systemd-analyze", "--user", "verify"])
        self.assertEqual(commands[-1], ["systemctl", "--user", "daemon-reload"])
        self.assertFalse(any("start" in command or "enable" in command for command in commands))

    def test_existing_or_masked_units_are_never_overwritten(self):
        self.units.mkdir(parents=True)
        target = self.units / "nostr-demo.service"
        target.write_text("KEEP")
        with patch.object(service_config, "_unit_paths", return_value=[self.units]), \
                patch.object(service_config, "inspect_unit", return_value={"LoadState": "not-found"}), \
                patch.object(service_config.shutil, "which", return_value="/usr/bin/tool"), \
                self.assertRaises(ValueError):
            service_config.create_units(self.render(), self.units)
        self.assertEqual(target.read_text(), "KEEP")
        target.unlink()
        with patch.object(service_config, "_unit_paths", return_value=[self.units]), \
                patch.object(service_config, "inspect_unit", return_value={"LoadState": "masked"}), \
                patch.object(service_config.shutil, "which", return_value="/usr/bin/tool"), \
                self.assertRaises(ValueError):
            service_config.create_units(self.render(), self.units)
        self.assertFalse(target.exists())

    def test_verify_failure_saves_nothing(self):
        with patch.object(service_config, "_unit_paths", return_value=[self.units]), \
                patch.object(service_config, "inspect_unit", return_value={"LoadState": "not-found"}), \
                patch.object(service_config.shutil, "which", return_value="/usr/bin/tool"), \
                patch.object(service_config, "_run", side_effect=ValueError("verification failed")), \
                self.assertRaises(ValueError):
            service_config.create_units(self.render(), self.units)
        self.assertFalse(self.units.exists())

    def test_alias_transient_and_missing_units_cannot_be_granted(self):
        for info in (
            {"LoadState": "not-found"},
            {"LoadState": "loaded", "Id": "other.service", "Transient": "no", "FragmentPath": "/unit"},
            {"LoadState": "loaded", "Id": "test.service", "Transient": "yes", "FragmentPath": "/unit"},
        ):
            with self.subTest(info=info), patch.object(service_config, "inspect_unit", return_value=info), \
                    self.assertRaises(ValueError):
                service_config.require_existing_unit("test.service")

    def test_activation_occurs_only_when_explicitly_requested(self):
        with patch.object(service_config, "require_existing_unit"), patch.object(service_config, "_run") as run:
            service_config.activate_unit("nostr-demo.service")
            run.assert_not_called()
            service_config.activate_unit("nostr-demo.timer", enable=True, start=True)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["systemctl", "--user", "enable", "nostr-demo.timer"],
            ["systemctl", "--user", "start", "nostr-demo.timer"],
        ])


class PluginWizardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ui = ExtensionConfigurator(self.root, {}, install_dir=SOURCE)

    def save(self, name, args=""):
        entry = plugin_runner.build_installed_plugin_entry(
            name, args, plugins_dir=self.ui.plugin_dirs, state_dir=self.root)
        plugin_runner.set_plugin_entry(name, entry, config_path=self.ui.path)
        return entry

    def test_allowlist_add_and_remove_preserve_existing_services_and_other_plugin_settings(self):
        self.save("inbox-note")
        original = self.save("service-toggle", "first.service")
        original["timeout_seconds"] = 25
        original["custom_metadata"] = "KEEP"
        plugin_runner.set_plugin_entry("service-toggle", original, config_path=self.ui.path)
        with patch.object(extensions, "require_existing_unit", return_value={"FragmentPath": "/test/second.service"}), \
                patch.object(extensions, "_confirm", return_value=True), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.change_services(["second.service"])
            self.assertEqual(self.ui.allowed_services(), ["first.service", "second.service"])
            self.ui.change_services(["first.service"], remove=True)
        self.assertEqual(self.ui.allowed_services(), ["second.service"])
        current = plugin_runner.configured_plugin(self.ui.path, "service-toggle")
        self.assertEqual(current["timeout_seconds"], 25)
        self.assertEqual(current["custom_metadata"], "KEEP")
        self.assertIn("restart", current["totp_subcommands"])
        self.assertIsNotNone(plugin_runner.configured_plugin(self.ui.path, "inbox-note"))

    def test_removing_last_grant_only_disables_plugin_not_service(self):
        self.save("service-toggle", "first.service")
        with patch.object(extensions, "_confirm", return_value=True), \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch.object(service_config.subprocess, "run") as run:
            self.ui.change_services(["first.service"], remove=True)
            run.assert_not_called()
        self.assertIsNone(plugin_runner.configured_plugin(self.ui.path, "service-toggle"))

    def test_declined_preview_does_not_change_config(self):
        original = self.save("service-toggle", "first.service")
        with patch.object(extensions, "require_existing_unit", return_value={"FragmentPath": "/unit"}), \
                patch.object(extensions, "_confirm", return_value=False), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.change_services(["second.service"])
        self.assertEqual(plugin_runner.configured_plugin(self.ui.path, "service-toggle"), original)

    def test_explicit_configure_reactivates_disabled_plugin_and_reports_state_correctly(self):
        entry = self.save("bitaxe", "192.168.1.10")
        entry["enabled"] = False
        plugin_runner.set_plugin_entry("bitaxe", entry, config_path=self.ui.path)
        output = io.StringIO()
        with patch("sys.stdout", output):
            self.ui.show_plugins()
        self.assertIn("bitaxe: disabled", output.getvalue())
        with patch.object(extensions, "prompt_value", side_effect=["192.168.1.10", "N"]), \
                patch.object(extensions, "_confirm", return_value=True), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.configure_plugin("bitaxe")
        self.assertTrue(plugin_runner.configured_plugin(self.ui.path, "bitaxe")["enabled"])

    def test_adding_service_reactivates_disabled_plugin_but_removing_does_not(self):
        entry = self.save("service-toggle", "first.service second.service")
        entry["enabled"] = False
        plugin_runner.set_plugin_entry("service-toggle", entry, config_path=self.ui.path)
        with patch.object(extensions, "_confirm", return_value=True), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.change_services(["second.service"], remove=True)
        self.assertFalse(plugin_runner.configured_plugin(self.ui.path, "service-toggle")["enabled"])
        with patch.object(extensions, "require_existing_unit", return_value={"FragmentPath": "/unit"}), \
                patch.object(extensions, "_confirm", return_value=True), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.change_services(["third.service"])
        self.assertTrue(plugin_runner.configured_plugin(self.ui.path, "service-toggle")["enabled"])
        self.assertEqual(self.ui.allowed_services(), ["first.service", "third.service"])

    def test_concurrent_preview_change_is_rejected_and_unknown_root_fields_preserved(self):
        current = self.save("inbox-note")
        data = json.loads(self.ui.path.read_text())
        data["custom_root"] = {"keep": True}
        self.ui.path.write_text(json.dumps(data))
        changed = dict(current, timeout_seconds=20)
        plugin_runner.set_plugin_entry("inbox-note", changed, config_path=self.ui.path)
        with self.assertRaises(ValueError):
            plugin_runner.set_plugin_entry("inbox-note", current, config_path=self.ui.path,
                                           expected_current=current)
        self.assertEqual(json.loads(self.ui.path.read_text())["custom_root"], {"keep": True})

    def test_locked_updates_do_not_lose_other_plugins(self):
        def add(index):
            entry = dict(name=f"test{index}", triggers=[f"p{index}"], command=[sys.executable],
                         requires_totp=True, timeout_seconds=10)
            plugin_runner.set_plugin_entry(entry["name"], entry, config_path=self.ui.path)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(add, range(10)))
        self.assertEqual(len(json.loads(self.ui.path.read_text())["plugins"]), 10)

    def test_inbox_configuration_preserves_trigger_and_changes_only_supported_values(self):
        current = self.save("inbox-note")
        current["triggers"] = ["memo"]
        plugin_runner.set_plugin_entry("inbox-note", current, config_path=self.ui.path)
        target = self.root.parent / (self.root.name + "-notes.md")
        with patch.object(extensions, "prompt_value", side_effect=[str(target), "y"]), \
                patch.object(extensions, "_confirm", return_value=True), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.configure_plugin("inbox-note")
        updated = plugin_runner.configured_plugin(self.ui.path, "inbox-note")
        self.assertEqual(updated["triggers"], ["memo"])
        self.assertEqual(updated["command"][-1], str(target))
        self.assertTrue(updated["requires_totp"])
        self.assertFalse(target.exists())  # Configuration never invokes the plugin.

    def test_new_service_preview_can_be_cancelled_before_any_system_change(self):
        answers = ["nostr-demo.service", "Demo", shlex.join([sys.executable, "-V"]),
                   str(self.root), "3", "10"]
        with patch.object(extensions, "prompt_value", side_effect=answers), \
                patch.object(extensions, "_confirm", return_value=False), \
                patch.object(extensions, "create_units") as create, \
                patch.object(extensions, "activate_unit") as activate, \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.new_service()
        create.assert_not_called()
        activate.assert_not_called()
        self.assertFalse(self.ui.path.exists())

    def test_new_service_has_separate_creation_grant_enable_and_start_choices(self):
        answers = ["nostr-demo.service", "Demo", shlex.join([sys.executable, "-V"]),
                   str(self.root), "3", "10"]
        with patch.object(extensions, "prompt_value", side_effect=answers), \
                patch.object(extensions, "_confirm", side_effect=[True, False, False, False]), \
                patch.object(extensions, "create_units") as create, \
                patch.object(extensions, "activate_unit") as activate, \
                patch("sys.stdout", new_callable=io.StringIO):
            self.ui.new_service()
        create.assert_called_once()
        self.assertIn("nostr-demo.timer", create.call_args.args[0])
        activate.assert_not_called()

    def test_configurator_exposes_extension_menus_without_touching_keys(self):
        owner = ns.Keys.generate().public_key().to_bech32()
        original = f"NOSTR_BOT_NSEC=PRIVATE_FIXTURE\nNOSTR_OWNER_PUBKEY={owner}\n"
        (self.root / "env").write_text(original)
        with patch("sys.stdin.isatty", return_value=True), \
                patch.object(ExtensionConfigurator, "service_menu") as menu:
            self.assertEqual(configure_bridge.main(["--config-dir", str(self.root), "services"]), 0)
            menu.assert_called_once()
        self.assertEqual((self.root / "env").read_text(), original)


class PluginReloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_plugin_changes_are_loaded_on_next_message_and_pending_approvals_cancelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = ns.Keys.generate().public_key()
            with patch.object(nostr_bot, "PLUGINS_CONFIG_FILE", root / "plugins.json"), \
                    patch.object(nostr_bot, "BOT_STATE_FILE", root / "state.json"), \
                    patch.object(nostr_bot, "IDEMPOTENCY_DB_FILE", root / "idempotency.sqlite3"):
                bot = nostr_bot.NostrAgentBridge(
                    keys=ns.Keys.generate(), allowed_pubkeys={owner.to_hex()}, relays=[],
                    bot_name="test", owner_pubkey=owner.to_hex())
                bot.send_reply = AsyncMock()
                bot._pending_plugin["fixture"] = ("unused",)
                bot._pending_plugin_mgmt["fixture"] = ("unused",)
                plugin_runner.set_plugin_entry(
                    "demo", dict(name="demo", triggers=["demo"], command=[sys.executable],
                                 requires_totp=True, timeout_seconds=10),
                    config_path=root / "plugins.json")
                await bot.handle_command(owner, "plugins", "nip17", "list")
                self.assertIn("demo", bot.plugin_triggers)
                self.assertFalse(bot._pending_plugin)
                self.assertFalse(bot._pending_plugin_mgmt)
                self.assertIn("demo", bot.send_reply.await_args.args[1])


if __name__ == "__main__":
    unittest.main()
